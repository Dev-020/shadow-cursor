"""Direct unit tests for `MiddlemanTurns` collaborators (#144)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from src.cli_session import TurnContext
from src.config import ENGINE_CONFIG, HISTORY_CONFIG, MiddlemanConfig
from src.middleman.turns_artifacts import ArtifactCoordinator
from src.middleman.turns_elevation import ElevationCoordinator
from src.middleman.turns_finish import TurnFinisher
from src.middleman.turns_pointing import PointingCoordinator
from src.middleman.turns_stream import StreamCoordinator
from src.middleman.turns_types import _Exchange, _StoreSession
from src.middleman.turns_worker import TurnWorker
from src.pointing import ScreenCapture


class _FakeThread:
    def __init__(self):
        self.exchanges = []
        self.parts = []
        self.elevation_states = []

    def add_part(self, exchange_id, kind, **kwargs):
        self.parts.append((exchange_id, kind, kwargs))

    def set_elevation_state(self, exchange_id, elevation_id, state, result_text=""):
        self.elevation_states.append((exchange_id, elevation_id, state, result_text))


class _FakeStore:
    def __init__(self):
        self.begun = []
        self.entries = []
        self.ended = []

    def begin_session(self, agent, **kwargs):
        sid = f"sid-{len(self.begun) + 1}"
        self.begun.append((sid, agent, kwargs))
        return sid

    def add_entry(self, sid, exchange_id, kind, **kwargs):
        self.entries.append((sid, exchange_id, kind, kwargs))

    def end_session(self, sid):
        self.ended.append(sid)


def _make_exchange(exchange_id="ex-1", prompt="Help me", capture=None):
    ctx = TurnContext(prompt=prompt, capture=capture, surface="hud", exchange_id=exchange_id)
    return _Exchange(
        exchange_id=exchange_id,
        context=ctx,
        engine="claude",
        prompt=prompt,
        capture=capture,
        submitted_at=ctx.submitted_at,
    )


@pytest.mark.usefixtures("orchestrator_on")
def test_elevation_coordinator_stages_and_approves_off_qt_thread(tmp_path):
    thread = _FakeThread()
    store = _FakeStore()
    sent = []
    done = threading.Event()
    handoff_threads = []

    class _FakeRunHost:
        def hand_off(self, text, attachments=()):
            handoff_threads.append(threading.get_ident())
            return {"run_id": "run-42", "goal": text}

    def _send(name, *args):
        sent.append((name, args))
        done.set()

    config = MiddlemanConfig(elevations_dir=str(tmp_path / "elevations"), elevation_context_chars=500)
    shot = tmp_path / "shot.jpg"
    shot.write_bytes(b"jpgdata")
    capture = ScreenCapture(
        path=str(shot), image_width=100, image_height=100,
        monitor_left=0, monitor_top=0, monitor_width=100, monitor_height=100,
    )
    ex = _make_exchange(capture=capture)
    ex.text = "Look here [POINT 10 20]"
    thread.exchanges.append(SimpleNamespace(exchange_id="ex-1", prompt="Help me", parts=[]))

    coord = ElevationCoordinator(
        config=config,
        thread=thread,
        store=store,
        run_host=_FakeRunHost(),
        artifacts_getter=lambda: None,
        send_fn=_send,
        session_getter=lambda: _StoreSession("sid-0"),
        last_session_id_getter=lambda: "sid-0",
        engine_state_getter=lambda: ("claude", "sonnet", "medium"),
        open_exchanges_getter=lambda: {"ex-1": ex},
        session_exchange_ids_getter=lambda: {"ex-1"},
    )

    coord.handle_elevation(ex, "Fix bug", "Check line 10", {"repo": "r"}, artifacts=None)
    assert len(coord.elevations) == 1
    elev_id = next(iter(coord.elevations))
    staged = coord.elevations[elev_id]
    assert staged.sends.get("screenshot") is True
    assert staged.sends.get("exchanges") == 1
    assert thread.parts[-1][1] == "elevation"

    main_tid = threading.get_ident()
    coord.approve("ex-1", elev_id, closed=False)
    assert done.wait(timeout=3.0)
    assert handoff_threads and handoff_threads[0] != main_tid
    assert sent[0][0] == "elevation_approved"

    coord.handle_approved("ex-1", elev_id, sent[0][1][2], closed=False)
    assert elev_id not in coord.elevations
    assert coord.consume_pending_notes()
    assert not coord.pending_notes


@pytest.mark.usefixtures("orchestrator_on")
def test_elevation_coordinator_decline_records_to_store(tmp_path):
    thread = _FakeThread()
    store = _FakeStore()
    config = MiddlemanConfig(elevations_dir=str(tmp_path / "elevations"))
    ex = _make_exchange("ex-2")

    coord = ElevationCoordinator(
        config=config,
        thread=thread,
        store=store,
        run_host=None,
        artifacts_getter=lambda: None,
        send_fn=lambda *a: None,
        session_getter=lambda: None,
        last_session_id_getter=lambda: None,
        engine_state_getter=lambda: ("claude", "sonnet", "medium"),
        open_exchanges_getter=lambda: {},
        session_exchange_ids_getter=lambda: set(),
    )
    coord.handle_elevation(ex, "Refactor", "", {}, artifacts=None)
    elev_id = next(iter(coord.elevations))
    coord.decline("ex-2", elev_id, closed=False)

    assert elev_id not in coord.elevations
    assert thread.elevation_states[-1] == ("ex-2", elev_id, "declined", "")
    assert len(store.entries) == 1
    assert store.entries[0][3]["data"]["elevation_decision"]["decision"] == "declined"


def test_pointing_coordinator_parses_and_warns_without_frame(tmp_path):
    import queue

    q = queue.Queue()
    cards = []
    pointing = PointingCoordinator(
        command_queue=q,
        show_card=cards.append,
        history_config=HISTORY_CONFIG,
        guard_fn=lambda fn, *a, **kw: fn(*a, **kw),
    )

    reply = pointing.parse_reply("Hello [POINT:500,500:save] [CARD:short]", None, "")
    assert reply.text == "Hello"
    assert reply.card == "short"
    assert reply.raw_tags is not None

    ex = _make_exchange("ex-3")
    notices = []
    pointing.warn_if_no_frame(ex, reply.parsed, lambda _ex, n: notices.append(n))
    pointing.apply_pointing(ex, reply.parsed, reply.card)
    assert any(n.data and n.data.get("reason") == "no_screenshot" for n in notices)
    assert cards == ["short"]

    cap = ScreenCapture(
        path=str(tmp_path / "missing.jpg"), image_width=100, image_height=100,
        monitor_left=0, monitor_top=0, monitor_width=100, monitor_height=100,
    )
    pointing.handle_look(ex, cap, None, lambda _ex, n: notices.append(n))
    assert pointing.last_frame is cap
    assert q.empty()

    ex2 = _make_exchange("ex-3b")
    reply2 = pointing.parse_reply("Here [POINT:500,500:save]", None, "")
    notices2 = []
    pointing.warn_if_no_frame(ex2, reply2.parsed, lambda _ex, n: notices2.append(n))
    assert not notices2
    pointing.apply_pointing(ex2, reply2.parsed, reply2.card)
    assert not q.empty()
    from src.overlay.drawing.commands import Owner
    cmd = q.get_nowait()
    assert cmd["owner"] == Owner.MIDDLEMAN.value


def test_stream_coordinator_buffers_and_flushes():
    from PyQt6.QtCore import QObject
    from PyQt6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])

    partials = []
    thread = SimpleNamespace(set_partial=lambda ex_id, agent, text: partials.append((ex_id, agent, text)))
    parent = QObject()
    ex = _make_exchange("ex-stream")
    open_ex = {"ex-stream": ex}

    stream = StreamCoordinator(
        parent=parent,
        thread=thread,
        stream_interval_ms=120,
        guard_fn=lambda fn, *a, **kw: fn(*a, **kw),
        open_exchanges_getter=lambda: open_ex,
        closed_getter=lambda: False,
    )
    activities = []
    ex.after_tool = True
    stream.handle_text(ex, "First", lambda _ex, act: activities.append(act))
    ex.after_tool = True
    stream.handle_text(ex, "Second", lambda _ex, act: activities.append(act))
    assert ex.text == "First\n\nSecond"
    assert stream.timer.isActive()
    stream.flush()
    assert partials == [("ex-stream", "middleman", "First\n\nSecond")]
    stream.stop()
    assert not stream.timer.isActive()


def test_artifact_coordinator_open_and_save_off_qt_thread(tmp_path):
    notices = []
    sent = []
    done = threading.Event()
    worker_threads = []

    def _send(name, *args):
        sent.append((name, args))
        done.set()

    src_file = tmp_path / "doc.md"
    src_file.write_text("# Hello", encoding="utf-8")

    class _FakeArtifactStore:
        folder = tmp_path

        def get(self, artifact_id, version=None):
            return SimpleNamespace(
                artifact_id=artifact_id, version=version or 1, kind="document",
                title="Doc", path=str(src_file), first_line="# Hello", size=7,
            )

        def write_preview(self, artifact_id, version):
            return src_file

    coord = ArtifactCoordinator(
        artifacts_getter=lambda: _FakeArtifactStore(),
        send_fn=_send,
        add_exchange_notice_fn=lambda ex_id, text: notices.append((ex_id, text)),
    )

    ex = _make_exchange("ex-art")
    rec = SimpleNamespace(
        artifact_id="art-1", title="Doc", version=1, kind="document",
        path=str(src_file), first_line="# Hello", size=7,
    )
    attached = []
    coord.handle_artifact(ex, rec, lambda _ex, n: attached.append(n))
    assert attached and attached[0].text == "Document: Doc v1"

    def _failing_opener(path, artifacts_dir=None):
        worker_threads.append(threading.get_ident())
        return {"status": "failed", "reason": "no previewer"}

    main_tid = threading.get_ident()
    coord.open_artifact("ex-art", "art-1", 1, closed=False, opener=_failing_opener)
    assert done.wait(timeout=3.0)
    assert worker_threads and worker_threads[0] != main_tid
    assert sent[0][0] == "artifact_open_failed"
    coord.handle_open_failed(*sent[0][1])
    assert notices and "Couldn't open" in notices[0][1]

    done.clear()
    sent.clear()
    target = tmp_path / "saved.md"
    coord.save_artifact("ex-art", "art-1", 1, str(target), closed=False)
    assert done.wait(timeout=3.0)
    assert sent[0][0] == "artifact_save_result"
    coord.handle_save_result(*sent[0][1])
    assert target.read_text(encoding="utf-8") == "# Hello"
    assert "Saved Doc v1" in notices[-1][1]


def test_turn_finisher_session_lifecycle_and_finish(tmp_path):
    import queue

    thread = _FakeThread()
    thread.parts = []
    thread.states = []
    thread.errors = []
    thread.set_state = lambda ex_id, state, text="": thread.states.append((ex_id, state, text))
    thread.add_error = lambda ctx, err, outcome: thread.errors.append((ctx.exchange_id, err, outcome))

    store = _FakeStore()
    pointing = PointingCoordinator(
        command_queue=queue.Queue(),
        show_card=None,
        history_config=HISTORY_CONFIG,
        guard_fn=lambda fn, *a, **kw: fn(*a, **kw),
    )
    open_ex = {}
    finisher = TurnFinisher(
        thread=thread,
        store=store,
        history_config=HISTORY_CONFIG,
        pointing=pointing,
        guard_fn=lambda fn, *a, **kw: fn(*a, **kw),
        open_exchanges_getter=lambda: open_ex,
        engine_state_getter=lambda: ("claude", "sonnet", "medium"),
        remove_file_fn=lambda p: None,
        attach_notice_fn=lambda ex, n: ex.notices.append(n),
    )

    ex = _make_exchange("ex-fin")
    open_ex["ex-fin"] = ex
    finisher.session_started({"engine": "claude", "model": "sonnet", "effort": "medium"}, "claude")
    assert ex.claimed
    assert finisher.session is not None

    finished_called = []
    finisher.finish(ex, text="All done.", on_finished_fn=lambda: finished_called.append(True))
    assert "ex-fin" not in open_ex
    assert finished_called == [True]
    assert any(e[2] == "reply" and e[3]["text"] == "All done." for e in store.entries)
    finisher.shutdown_sessions()
    assert store.ended == ["sid-1"]


def test_turn_worker_runs_jobs_off_qt_thread_and_cleans_old_copies(tmp_path):
    ws = tmp_path / "ws"
    cws = tmp_path / "cws"
    ws.mkdir()
    cws.mkdir()
    old_copy = ws / "deeper-100.jpg"
    old_copy.write_bytes(b"old")
    fresh_copy = ws / "deeper-9999999999999.jpg"
    fresh_copy.write_bytes(b"new")

    submitted_threads = []
    sent = []
    shutdown_called = []

    class _FakeHost:
        def state(self):
            return {"engine": "claude", "model": "sonnet", "effort": "medium"}

        def submit(self, prompt, capture, exchange_id):
            submitted_threads.append(threading.get_ident())
            return {"queued": True}

        def cancel(self):
            pass

        def switch_engine(self, target):
            return {"ok": True}

        def shutdown(self):
            shutdown_called.append(threading.get_ident())

    eng_cfg = SimpleNamespace(workspace_dir=str(ws), claude_workspace_dir=str(cws))
    worker = TurnWorker(
        host=_FakeHost(),
        engine_config=eng_cfg,
        started_ms=1000,
        join_timeout_sec=2.0,
        guard_fn=lambda fn, *a, **kw: fn(*a, **kw),
        send_fn=lambda name, *args: sent.append((name, args)),
        snapshot_fn=lambda: {"engine": "claude"},
        stopping_getter=lambda: False,
    )
    main_tid = threading.get_ident()
    worker.start()
    worker.enqueue(("submit", "ex-w", "hello", None))
    worker.shutdown()

    assert not old_copy.exists()
    assert fresh_copy.exists()
    assert submitted_threads and submitted_threads[0] != main_tid
    assert shutdown_called and shutdown_called[0] != main_tid
    assert any(name == "state" for name, _ in sent)


def test_turn_finisher_attaches_not_pointed_notice_before_reply_and_answered():
    import queue
    from PyQt6.QtWidgets import QApplication
    from src.conversation import Conversations

    _app = QApplication.instance() or QApplication([])
    convs = Conversations()
    thread = convs.timeline()
    events = []
    orig_add_part = thread.add_part
    orig_set_state = thread.set_state

    def spy_add_part(exchange_id, kind, **kwargs):
        events.append(("add_part", kind))
        return orig_add_part(exchange_id, kind, **kwargs)

    def spy_set_state(exchange_id, state, *args, **kwargs):
        events.append(("set_state", state))
        return orig_set_state(exchange_id, state, *args, **kwargs)

    thread.add_part = spy_add_part
    thread.set_state = spy_set_state

    pointing = PointingCoordinator(
        command_queue=queue.Queue(),
        show_card=None,
        history_config=HISTORY_CONFIG,
        guard_fn=lambda fn, *a, **kw: fn(*a, **kw),
    )
    open_ex = {}
    finisher = TurnFinisher(
        thread=thread,
        store=None,
        history_config=HISTORY_CONFIG,
        pointing=pointing,
        guard_fn=lambda fn, *a, **kw: fn(*a, **kw),
        open_exchanges_getter=lambda: open_ex,
        engine_state_getter=lambda: ("claude", "sonnet", "medium"),
        remove_file_fn=lambda _p: None,
        attach_notice_fn=lambda ex, n: finisher.attach_notice(ex, n),
    )
    ctx = TurnContext(prompt="Where is Save?", capture=None, surface="hud", exchange_id="ex-np")
    thread.add_prompt(ctx, "claude", target="middleman")
    ex = _Exchange(
        exchange_id=ctx.exchange_id,
        context=ctx,
        engine="claude",
        prompt=ctx.prompt,
        capture=None,
        submitted_at=ctx.submitted_at,
    )
    open_ex[ex.exchange_id] = ex

    finisher.finish(ex, text="Click here. [POINT:500,500:save]", on_finished_fn=lambda: None)

    kinds = [p.kind for p in thread.get(ex.exchange_id).parts]
    assert kinds == ["notice", "reply"]
    assert events == [("add_part", "notice"), ("add_part", "reply"), ("set_state", "answered")]


