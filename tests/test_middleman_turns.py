"""
#063 MM3 step 1: `MiddlemanTurns` (src/middleman/turns.py), the controller between the HUD and the
middle-man's host. Most tests drive it with a fake host whose listener is called from threads of
their own (the way the real host's are), under a `QApplication` with no windows and a real
`ConversationStore` on a temporary `runs_root`. One test runs the real `MiddlemanHost` and
`MiddlemanSession` against tests/fake_middleman.py.

Run: python -m pytest -q tests/test_middleman_turns.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import conversation_store
from src.cli_session import TurnContext
from src.config import ENGINE_CONFIG, HISTORY_CONFIG, MiddlemanConfig, OrchestrationConfig
from src.conversation import Conversations, exchange_from_store, part_label
from src.middleman.host import MiddlemanHost
from src.middleman.engine_adapters import get_adapter
from src.middleman.instructions import build_deeper_prompt
from src.middleman.turns import (
    CLOSING_TEXT,
    HANDOFF_CANCELLED_TEXT,
    HANDOFF_STATUS_TEXT,
    NO_ANSWER_TEXT,
    RECONCILED_TEXT,
    TOOL_STATUS_TEXT,
    MiddlemanTurns,
    _StagedElevation,
)
from src.pointing import ScreenCapture
from src.transcript import TurnRecord, local_iso


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


MAIN = threading.get_ident()

INFO = {
    "engine": "claude", "model": "claude-sonnet-5-5", "effort": "high", "roots": [], "reads_nothing": False,
    "session_id": "cli-1", "raw_stream_path": "C:/streams/one.jsonl",
}


def pump(app, condition, timeout=15.0):
    """Runs the Qt event loop until `condition()` holds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.003)
    raise AssertionError("timed out waiting for a condition")


def settle(app, seconds=0.08):
    """Runs the event loop for a short while (for 'nothing more happens' checks)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.003)


class Ctx(SimpleNamespace):
    def __init__(self, exchange_id):
        super().__init__(exchange_id=exchange_id)


class FakeHost:
    """The host as the controller sees it. Every call records its thread; `fire` calls the listener
    from a thread of its own, the way the real host's session threads do."""

    def __init__(self, listener, config):
        self.listener = listener
        self.calls = []
        self.engine = config.engine
        self.config = config
        self.submit_result = {"queued": True}
        self.submit_raises = None
        self.on_cancel = None
        self.live = []  # contexts of the exchanges the host holds
        self.state_calls = []
        self.model = None  # overrides what `state` reports
        self.effort = None

    def submit(self, prompt, capture=None, exchange_id=None):
        self.calls.append(("submit", (prompt, capture, exchange_id), threading.get_ident()))
        if self.submit_raises is not None:
            raise self.submit_raises
        if self.submit_result == {"queued": True}:
            self.live.append(Ctx(exchange_id))
        return self.submit_result

    def cancel(self):
        self.calls.append(("cancel", (), threading.get_ident()))
        if self.on_cancel is not None:
            self.on_cancel(self)
        return 0

    def switch_engine(self, engine):
        self.calls.append(("switch_engine", (engine,), threading.get_ident()))
        self.engine = engine
        return {"engine": engine}

    def shutdown(self):
        self.calls.append(("shutdown", (), threading.get_ident()))

    def state(self):
        self.state_calls.append(threading.get_ident())
        adapter = get_adapter(self.engine)
        return {
            "engine": self.engine,
            "model": self.model or adapter.get_model(self.config),
            "effort": self.effort or adapter.get_effort(self.config),
            "running": False, "queued": 0, "context": None, "roots": [], "session": False,
        }

    def named(self, name):
        return [c for c in self.calls if c[0] == name]

    def fire(self, name, *args):
        thread = threading.Thread(target=getattr(self.listener, name), args=args)
        thread.start()
        thread.join()

    def cancel_like_the_real_host(self):
        """What `MiddlemanHost.cancel` reports: the session ends, then each live turn ends."""
        self.listener.on_session_ended("cancelled")
        for ctx in self.live:
            self.listener.on_turn_ended(ctx, None, "Cancelled.")
        self.live = []


class FakeOverlay:
    def __init__(self):
        self.states = []

    def set_cursor_state(self, state, elapsed=None, badge_text=None):
        self.states.append(state)


class FakePool:
    def __init__(self):
        self.busy = False

    def is_busy(self):
        return self.busy


class SpyStore(conversation_store.ConversationStore):
    """The real store, recording which thread each write call came from."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.threads = []
        self.entries = []  # (session_id, exchange_id, kind, agent), in call order
        self.screenshots = []  # (exchange_id, path), in call order

    def set_prompt_screenshot(self, exchange_id, screenshot_path):
        self.threads.append(threading.get_ident())
        self.screenshots.append((exchange_id, screenshot_path))
        return super().set_prompt_screenshot(exchange_id, screenshot_path)

    def begin_session(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        return super().begin_session(*args, **kwargs)

    def end_session(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        return super().end_session(*args, **kwargs)

    def add_entry(self, session_id, exchange_id, kind, **kwargs):
        self.threads.append(threading.get_ident())
        self.entries.append((session_id, exchange_id, kind, kwargs.get("agent")))
        return super().add_entry(session_id, exchange_id, kind, **kwargs)


class Rig:
    def __init__(self, tmp_path, app, *, record=True, use_store=True, **kwargs):
        self.app = app
        self.tmp = tmp_path
        self.history = replace(
            HISTORY_CONFIG, transcripts_dir=str(tmp_path / "transcripts"), archive_dir=str(tmp_path / "archive"),
            record_transcript=record,
        )
        self.config = kwargs.pop("config", None) or MiddlemanConfig(
            enabled=True, engine="claude", read_roots=(),
            workspace_dir=str(tmp_path / "mm" / "workspace"), streams_dir=str(tmp_path / "mm" / "streams"),
        )
        self.store = None
        if use_store:
            self.store = SpyStore(self.history, runs_root=tmp_path)
            self.store.start()
        self.conversations = Conversations()
        self.thread = self.conversations.timeline()
        self.overlay = FakeOverlay()
        self.pool = FakePool()
        self.host = None
        self.state_changes = 0
        self.partials = []  # (exchange_id, agent, text) of every `set_partial`, the streaming updates (MM4)
        original_set_partial = self.thread.set_partial

        def spy_set_partial(exchange_id, agent, text, **kwargs):
            self.partials.append((exchange_id, agent, text))
            return original_set_partial(exchange_id, agent, text, **kwargs)

        self.thread.set_partial = spy_set_partial
        self.updated_threads = []
        self.thread.exchange_updated.connect(lambda _id: self.updated_threads.append(threading.get_ident()))
        self.turns = MiddlemanTurns(
            self.thread, self.store, self.overlay, self.pool, config=self.config, history_config=self.history,
            host_factory=self._factory, settle_ms=30, join_timeout_sec=5.0, **kwargs,
        )
        self.turns.state_changed.connect(self._count_state)

    def _factory(self, listener):
        self.host = FakeHost(listener, self.config)
        return self.host

    def _count_state(self):
        self.state_changes += 1

    def close(self):
        self.turns.shutdown()
        if self.store is not None:
            self.store.stop()

    # ---- driving

    def start_session(self, **info):
        self.host.fire("on_session_started", {**INFO, **info})
        settle(self.app, 0.02)

    def submit(self, prompt="Explain eigenvalues", capture=None):
        """Submits and waits until the worker handed the prompt to the host; returns its exchange id."""
        count = len(self.host.named("submit"))
        assert self.turns.submit(prompt, capture) is True
        exchange_id = self.thread.exchanges[-1].exchange_id
        pump(self.app, lambda: len(self.host.named("submit")) > count)
        settle(self.app, 0.02)
        return exchange_id

    def begin(self, exchange_id):
        self.host.fire("on_turn_started", Ctx(exchange_id))
        pump(self.app, lambda: self.thread.get(exchange_id).state == "running")

    def answer(self, exchange_id, text="The answer."):
        self.host.live = [c for c in self.host.live if c.exchange_id != exchange_id]
        self.host.fire("on_turn_ended", Ctx(exchange_id), text, None)
        pump(self.app, lambda: self.thread.get(exchange_id).state not in ("queued", "running"))

    def run_turn(self, prompt="Explain eigenvalues", text="The answer.", capture=None):
        exchange_id = self.submit(prompt, capture)
        self.begin(exchange_id)
        self.answer(exchange_id, text)
        return exchange_id

    # ---- reading

    def timeline(self):
        assert self.store.flush(10.0)
        return conversation_store.exchanges(timeline=True, runs_root=self.tmp)

    def stored(self, exchange_id):
        found = [e for e in self.timeline() if e.exchange_id == exchange_id]
        assert len(found) == 1, f"{exchange_id} is in the store {len(found)} times"
        return found[0]

    def session(self, session_id):
        return conversation_store.get_session(session_id, runs_root=self.tmp)


def kinds(stored_exchange):
    return [stored_exchange.prompt.kind] + [e.kind for e in stored_exchange.entries]


@pytest.fixture
def make(tmp_path, app):
    rigs = []

    def _make(**kwargs):
        rig = Rig(tmp_path, app, **kwargs)
        rigs.append(rig)
        return rig

    yield _make
    for rig in rigs:
        rig.close()


# ---- a turn from submit to answer ---------------------------------------------------------------------


@pytest.mark.medium
def test_a_turn_from_submit_to_answer(make):
    rig = make()
    exchange_id = rig.submit("Explain eigenvalues")
    ex = rig.thread.get(exchange_id)
    assert (ex.target, ex.surface, ex.state, ex.engine, ex.prompt) == ("middleman", "hud", "queued", "claude",
                                                                      "Explain eigenvalues")
    assert rig.turns.busy is True
    assert rig.host.named("submit")[0][1][0:3:2] == ("Explain eigenvalues", exchange_id)

    rig.start_session()
    rig.begin(exchange_id)
    assert ex.status == "Thinking..." and ex.started_at is not None
    rig.host.fire("on_tool", Ctx(exchange_id), "Read")
    pump(rig.app, lambda: ex.status == TOOL_STATUS_TEXT)
    rig.answer(exchange_id, "It is a scalar.")

    assert ex.state == "answered" and ex.status == ""
    tool, part = ex.parts  # the tool the agent used is a line above the answer (MM4)
    assert (tool.kind, tool.agent, tool.text) == ("tool", "middleman", "Read")
    assert (part.kind, part.agent, part.form, part.shown_on, part.text) == (
        "reply", "middleman", "long", "panel", "It is a scalar.")
    assert part.duration_sec is not None and part.duration_sec >= 0
    assert part_label(part) == "Long \u00b7 Middle-man \u00b7 shown in panel"
    assert rig.turns.busy is False


@pytest.mark.medium
def test_an_empty_prompt_is_not_submitted(make):
    rig = make()
    assert rig.turns.submit("   ") is False
    assert rig.turns.submit("") is False
    assert rig.thread.exchanges == [] and rig.host.named("submit") == []
    assert rig.turns.busy is False


@pytest.mark.medium
def test_the_properties_come_from_the_host_state_and_the_session_info(make):
    rig = make()
    assert (rig.turns.engine, rig.turns.model, rig.turns.effort) == ("claude", "claude-opus-5-5", "high")
    before = rig.state_changes
    rig.host.model, rig.host.effort = "claude-sonnet-9", "medium"
    rig.start_session(model="claude-sonnet-9", effort="medium")
    assert (rig.turns.model, rig.turns.effort) == ("claude-sonnet-9", "medium")
    assert rig.state_changes == before + 1
    rig.submit()
    assert rig.state_changes == before + 2  # busy changed
    assert rig.turns.busy is True


# ---- the store ----------------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_store_has_each_exchange_once_in_order_in_chained_sessions(make):
    rig = make()
    first = rig.submit("one")
    rig.start_session(raw_stream_path="C:/streams/a.jsonl")
    rig.begin(first)
    rig.answer(first, "answer one")
    rig.host.fire("on_session_ended", "idle")
    settle(rig.app, 0.02)

    rig.host.fire("on_notice", "A new session started; it doesn't remember the earlier conversation yet.")
    second = rig.submit("two")
    rig.start_session(model="claude-sonnet-9", effort="low", raw_stream_path="C:/streams/b.jsonl")
    rig.begin(second)
    rig.answer(second, "answer two")

    one, two = rig.stored(first), rig.stored(second)
    assert kinds(one) == ["prompt", "reply"]
    assert kinds(two) == ["prompt", "notice", "reply"]
    assert [e.text for e in [two.prompt] + two.entries] == [
        "two", "A new session started; it doesn't remember the earlier conversation yet.", "answer two"]
    assert one.prompt.surface == "hud" and one.prompt.agent == "middleman"
    reply = one.entries[0]
    assert (reply.agent, reply.form, reply.shown_on, reply.data["outcome"], reply.data["engine"]) == (
        "middleman", "long", "panel", "answered", "claude")

    assert one.role == two.role == "middleman"
    first_session, second_session = rig.session(one.session_id), rig.session(two.session_id)
    assert first_session.session_id != second_session.session_id
    assert (first_session.role, first_session.engine, first_session.model, first_session.effort,
            first_session.raw_stream_path) == ("middleman", "claude", "claude-sonnet-5-5", "high",
                                               "C:/streams/a.jsonl")
    assert (second_session.model, second_session.effort, second_session.raw_stream_path) == (
        "claude-sonnet-9", "low", "C:/streams/b.jsonl")
    assert first_session.previous_session_id is None
    assert second_session.previous_session_id == first_session.session_id
    assert first_session.ended_at is not None  # the idle end was written
    assert second_session.ended_at is None  # still open
    assert len(rig.timeline()) == 2

    rebuilt = exchange_from_store(two)
    assert (rebuilt.target, rebuilt.surface, rebuilt.state, rebuilt.engine) == ("middleman", "hud", "answered",
                                                                              "claude")


@pytest.mark.medium
def test_only_the_prompt_is_written_to_the_store_before_the_turn_ends(make):
    """MM4 decision 1 (this was "nothing is written ... before the turn ends"): the prompt entry
    claims the exchange's place when its turn starts; the reply and the rest wait for the end."""
    rig = make()
    exchange_id = rig.submit("one")
    rig.start_session()
    rig.begin(exchange_id)
    assert rig.store.flush(10.0)
    assert kinds(rig.stored(exchange_id)) == ["prompt"]
    rig.answer(exchange_id)
    assert kinds(rig.stored(exchange_id)) == ["prompt", "reply"]


# ---- exchanges that end without an answer ------------------------------------------------------------


@pytest.mark.medium
def test_a_refusal_ends_the_exchange_with_the_reason_and_is_stored_in_a_session_of_its_own(make):
    rig = make()
    rig.host.submit_result = {"refused": "The middle-man is turned off."}
    exchange_id = rig.submit("hello")
    pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    ex = rig.thread.get(exchange_id)
    [part] = ex.parts
    assert (part.kind, part.agent, part.text) == ("error", "middleman", "The middle-man is turned off.")
    assert rig.turns.busy is False
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "error"] and stored.entries[0].data["outcome"] == "error"
    own = rig.session(stored.session_id)
    assert own.role == "middleman" and own.engine == "claude" and own.ended_at is not None

    # that session isn't part of the chain of engine sessions
    rig.host.submit_result = {"queued": True}
    nxt = rig.submit("again")
    rig.start_session()
    rig.begin(nxt)
    rig.answer(nxt)
    assert rig.session(rig.stored(nxt).session_id).previous_session_id is None


@pytest.mark.medium
def test_a_failed_start_ends_the_exchange_and_is_stored(make):
    rig = make()
    rig.host.submit_raises = OSError("no such folder")
    exchange_id = rig.submit("hello")
    pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    [part] = rig.thread.get(exchange_id).parts
    assert "couldn't start" in part.text and "no such folder" in part.text
    assert kinds(rig.stored(exchange_id)) == ["prompt", "error"]
    # the worker survived: the next prompt goes through
    rig.host.submit_raises = None
    rig.run_turn("again")
    assert len(rig.host.named("submit")) == 2


@pytest.mark.medium
def test_a_lost_session_ends_the_running_turn_inside_its_session(make):
    rig = make()
    exchange_id = rig.submit("hello")
    rig.start_session()
    rig.begin(exchange_id)
    rig.host.live = []
    rig.host.fire("on_session_ended", "exit")
    rig.host.fire("on_turn_ended", Ctx(exchange_id), None, "The middle-man's process exited before it answered.")
    pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "error"]
    assert stored.entries[0].text == "The middle-man's process exited before it answered."
    session = rig.session(stored.session_id)
    assert session.raw_stream_path == "C:/streams/one.jsonl" and session.ended_at is not None


@pytest.mark.medium
def test_a_cancel_while_running_and_while_queued_ends_both_inside_the_session(make):
    rig = make()
    rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    running = rig.submit("one")
    queued = rig.submit("two")
    rig.start_session()
    rig.begin(running)
    assert rig.thread.get(queued).state == "queued"

    assert rig.turns.cancel() is True
    pump(rig.app, lambda: rig.turns.busy is False)
    for exchange_id in (running, queued):
        ex = rig.thread.get(exchange_id)
        assert ex.state == "cancelled" and [p.text for p in ex.parts] == ["Cancelled."]
        assert exchange_from_store(rig.stored(exchange_id)).state == "cancelled"
    one, two = rig.stored(running), rig.stored(queued)
    assert one.session_id == two.session_id  # the queued one is written with the session it waited in
    assert rig.session(one.session_id).ended_at is not None
    assert rig.host.named("cancel")[0][2] != MAIN
    settle(rig.app, 0.1)  # the reconcile has nothing left to do, and nothing is written twice
    assert len(rig.timeline()) == 2

    rig.host.on_cancel = None
    rig.run_turn("three")  # and the next prompt works


@pytest.mark.medium
def test_a_cancel_with_nothing_open_does_nothing(make):
    rig = make()
    assert rig.turns.cancel() is False
    settle(rig.app, 0.05)
    assert rig.host.named("cancel") == []


@pytest.mark.medium
def test_a_cancel_the_host_never_reported_is_reconciled(make):
    rig = make()
    running = rig.submit("one")
    queued = rig.submit("two")
    rig.start_session()
    rig.begin(running)
    assert rig.turns.cancel() is True  # the fake host reports nothing
    pump(rig.app, lambda: rig.turns.busy is False)
    for exchange_id in (running, queued):
        ex = rig.thread.get(exchange_id)
        assert ex.state == "cancelled" and ex.parts[-1].text == RECONCILED_TEXT
        assert kinds(rig.stored(exchange_id)) == ["prompt", "error"]
    # a late report from the host changes nothing
    rig.host.fire("on_turn_ended", Ctx(running), "too late", None)
    settle(rig.app, 0.05)
    assert len(rig.thread.get(running).parts) == 1 and len(rig.timeline()) == 2


@pytest.mark.medium
def test_a_cancel_does_not_touch_a_prompt_submitted_after_it(make):
    rig = make()
    first = rig.submit("one")
    rig.start_session()
    rig.begin(first)
    rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    assert rig.turns.cancel() is True
    later = rig.submit("two")  # queued on the worker behind the cancel
    pump(rig.app, lambda: rig.thread.get(first).state == "cancelled")
    settle(rig.app, 0.1)  # past the reconcile
    assert rig.thread.get(later).state == "queued"


# ---- notices and denials ------------------------------------------------------------------------------


@pytest.mark.medium
def test_notices_and_denials_land_on_the_running_exchange_in_order(make):
    rig = make()
    exchange_id = rig.submit("read it")
    rig.start_session()
    rig.begin(exchange_id)
    rig.host.fire("on_notice", "The engine compacted its context (195,223 to 50,204 tokens).")
    rig.host.fire("on_denial", Ctx(exchange_id), "Read", "C:/outside/secret.txt")
    pump(rig.app, lambda: len(rig.thread.get(exchange_id).parts) == 2)
    rig.answer(exchange_id, "I can't read that file.")

    parts = rig.thread.get(exchange_id).parts
    assert [p.kind for p in parts] == ["notice", "notice", "reply"]
    assert parts[1].text == "Couldn't read C:/outside/secret.txt"
    assert parts[1].data == {"tool": "Read", "detail": "C:/outside/secret.txt"}
    assert all(p.agent == "middleman" for p in parts)

    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "notice", "notice", "reply"]
    assert stored.entries[1].text == "Couldn't read C:/outside/secret.txt"
    assert stored.entries[1].data == {"tool": "Read", "detail": "C:/outside/secret.txt"}
    assert exchange_from_store(stored).state == "answered"


@pytest.mark.medium
def test_a_notice_with_nothing_running_waits_for_the_next_exchange_to_start(make):
    rig = make()
    rig.host.fire("on_notice", "The middle-man has no folder to read files from in this session.")
    settle(rig.app, 0.03)
    exchange_id = rig.submit("hello")
    assert rig.thread.get(exchange_id).parts == []  # queued, not started: not yet
    rig.start_session()
    rig.begin(exchange_id)
    assert [p.text for p in rig.thread.get(exchange_id).parts] == [
        "The middle-man has no folder to read files from in this session."]
    rig.answer(exchange_id)
    assert kinds(rig.stored(exchange_id)) == ["prompt", "notice", "reply"]


@pytest.mark.medium
@pytest.mark.parametrize("text", [None, "", "  \n "])
def test_a_turn_with_no_text_and_no_error_ends_as_an_error_after_its_notices(make, text):
    rig = make()
    exchange_id = rig.submit("read it")
    rig.start_session()
    rig.begin(exchange_id)
    rig.host.fire("on_denial", Ctx(exchange_id), "Read", "C:/outside/secret.txt")
    pump(rig.app, lambda: len(rig.thread.get(exchange_id).parts) == 1)
    rig.host.live = []
    rig.host.fire("on_turn_ended", Ctx(exchange_id), text, None)
    pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    parts = rig.thread.get(exchange_id).parts
    assert [(p.kind, p.text) for p in parts] == [
        ("notice", "Couldn't read C:/outside/secret.txt"), ("error", NO_ANSWER_TEXT)]
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "notice", "error"]
    assert stored.entries[1].text == NO_ANSWER_TEXT and stored.entries[1].data["outcome"] == "error"
    assert exchange_from_store(stored).state == "error"


@pytest.mark.medium
def test_events_for_an_exchange_it_does_not_know_change_nothing(make):
    rig = make()
    rig.start_session()
    rig.host.fire("on_turn_started", Ctx("not-mine"))
    rig.host.fire("on_turn_ended", Ctx("not-mine"), "x", None)
    rig.host.fire("on_denial", Ctx("not-mine"), "Read", "C:/x")
    settle(rig.app, 0.05)
    assert rig.thread.exchanges == [] and len(rig.timeline()) == 0


# ---- the capture --------------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_capture_is_archived_when_the_turn_ends_and_its_path_is_on_the_prompt_entry(make, tmp_path):
    rig = make()
    shot = tmp_path / "captures" / "screen-1.jpg"
    shot.parent.mkdir()
    shot.write_bytes(b"jpeg")
    capture = ScreenCapture(path=str(shot), image_width=10, image_height=10, monitor_left=0, monitor_top=0,
                            monitor_width=10, monitor_height=10)
    exchange_id = rig.submit("what is this", capture)
    assert rig.thread.get(exchange_id).has_screenshot is True
    rig.start_session()
    rig.begin(exchange_id)
    assert shot.exists()  # AGY reads it until the turn ends
    rig.answer(exchange_id)
    assert not shot.exists()
    stored = rig.stored(exchange_id)
    archived = stored.prompt.screenshot_path
    assert archived and os.path.isfile(archived)
    assert os.path.abspath(archived).startswith(os.path.abspath(str(tmp_path / "archive")))


@pytest.mark.medium
def test_a_refused_prompt_still_archives_its_capture(make, tmp_path):
    rig = make()
    shot = tmp_path / "captures" / "screen-2.jpg"
    shot.parent.mkdir()
    shot.write_bytes(b"jpeg")
    rig.host.submit_result = {"refused": "no"}
    capture = ScreenCapture(path=str(shot), image_width=1, image_height=1, monitor_left=0, monitor_top=0,
                            monitor_width=1, monitor_height=1)
    exchange_id = rig.submit("x", capture)
    pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    assert not shot.exists() and os.path.isfile(rig.stored(exchange_id).prompt.screenshot_path)


# ---- recording off ------------------------------------------------------------------------------------


@pytest.mark.medium
def test_with_recording_off_nothing_is_written_and_nothing_fails(make, tmp_path):
    rig = make(record=False)
    shot = tmp_path / "captures" / "screen-3.jpg"
    shot.parent.mkdir()
    shot.write_bytes(b"jpeg")
    capture = ScreenCapture(path=str(shot), image_width=1, image_height=1, monitor_left=0, monitor_top=0,
                            monitor_width=1, monitor_height=1)
    exchange_id = rig.submit("secret", capture)
    rig.start_session()
    rig.begin(exchange_id)
    rig.answer(exchange_id, "hidden")
    rig.host.submit_result = {"refused": "no"}
    refused = rig.submit("also secret")
    pump(rig.app, lambda: rig.thread.get(refused).state == "error")
    assert rig.thread.get(exchange_id).state == "answered"
    assert rig.timeline() == []
    assert not shot.exists()  # captures are archived whatever the switch says


@pytest.mark.medium
def test_without_a_store_a_turn_still_runs(make):
    rig = make(use_store=False)
    exchange_id = rig.run_turn("hello", "hi")
    assert rig.thread.get(exchange_id).state == "answered"


# ---- the engine switch --------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_engine_switch_is_refused_while_busy_and_works_when_idle(make):
    rig = make()
    exchange_id = rig.submit("hello")
    assert rig.turns.switch_engine() is False
    assert rig.turns.engine == "claude" and rig.host.named("switch_engine") == []
    rig.start_session()
    rig.begin(exchange_id)
    rig.answer(exchange_id)

    before = rig.state_changes
    assert rig.turns.switch_engine() is True
    assert (rig.turns.engine, rig.turns.model, rig.turns.effort) == ("agy", rig.config.agy_model, None)
    assert rig.state_changes == before + 1
    pump(rig.app, lambda: rig.host.named("switch_engine") != [])
    assert rig.host.named("switch_engine")[0][1] == ("agy",) and rig.host.named("switch_engine")[0][2] != MAIN
    settle(rig.app, 0.05)
    assert (rig.turns.engine, rig.turns.model) == ("agy", rig.config.agy_model)

    assert rig.turns.switch_engine() is True  # switch to Pi
    pump(rig.app, lambda: len(rig.host.named("switch_engine")) == 2)
    settle(rig.app, 0.05)
    assert (rig.turns.engine, rig.turns.model, rig.turns.effort) == ("pi", rig.config.pi_model, "off")
    assert rig.host.engine == "pi"

    assert rig.turns.switch_engine() is True  # and back to Claude
    pump(rig.app, lambda: len(rig.host.named("switch_engine")) == 3)
    settle(rig.app, 0.05)
    assert (rig.turns.engine, rig.turns.model, rig.turns.effort) == ("claude", "claude-opus-5-5", "high")
    assert rig.host.engine == "claude"


# ---- threads ------------------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_host_is_never_called_on_the_qt_thread_and_the_models_only_on_it(make):
    rig = make()
    first = rig.submit("one")
    rig.start_session()
    rig.begin(first)
    rig.host.fire("on_notice", "n")
    rig.host.fire("on_denial", Ctx(first), "Read", "C:/x")
    rig.host.fire("on_tool", Ctx(first), "Read")
    rig.answer(first)
    second = rig.submit("two")
    rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    rig.begin(second)
    rig.turns.cancel()
    pump(rig.app, lambda: rig.thread.get(second).state == "cancelled")
    rig.turns.switch_engine()
    pump(rig.app, lambda: rig.host.named("switch_engine") != [])
    rig.turns.shutdown()

    names = {name for name, _args, _tid in rig.host.calls}
    assert {"submit", "cancel", "switch_engine", "shutdown"} <= names
    assert all(tid != MAIN for _name, _args, tid in rig.host.calls)
    assert rig.host.state_calls[0] == MAIN  # only the constructor's read, before the worker starts
    assert all(tid != MAIN for tid in rig.host.state_calls[1:])
    assert rig.updated_threads and set(rig.updated_threads) == {MAIN}  # the thread model
    assert rig.store.threads and set(rig.store.threads) == {MAIN}  # the store's writer entry points
    # one worker thread runs submit, cancel and the switch, in order; the shutdown comes from a
    # thread of its own (so it isn't queued behind a submit still in flight), never the Qt thread
    assert len({tid for n, _a, tid in rig.host.calls if n != "shutdown"}) == 1
    assert len(rig.host.named("shutdown")) == 1


@pytest.mark.medium
def test_the_worker_runs_the_host_calls_in_order(make):
    rig = make()
    ids = [rig.submit(f"p{i}") for i in range(3)]
    assert [c[1][2] for c in rig.host.named("submit")] == ids
    assert [c[1][0] for c in rig.host.named("submit")] == ["p0", "p1", "p2"]


# ---- the overlay's cursor -----------------------------------------------------------------------------


@pytest.mark.medium
@pytest.mark.parametrize("ending", ["answered", "error", "cancelled"])
@pytest.mark.parametrize("frontline_busy", [False, True])
def test_the_cursor_thinks_until_the_turn_ends_then_idles_unless_the_frontline_is_busy(make, ending,
                                                                                         frontline_busy):
    rig = make()
    exchange_id = rig.submit("hello")
    assert rig.overlay.states == ["thinking"]
    rig.start_session()
    rig.begin(exchange_id)
    rig.pool.busy = frontline_busy
    rig.host.live = []
    if ending == "answered":
        rig.host.fire("on_turn_ended", Ctx(exchange_id), "ok", None)
    elif ending == "error":
        rig.host.fire("on_turn_ended", Ctx(exchange_id), None, "boom")
    else:
        rig.host.fire("on_turn_ended", Ctx(exchange_id), None, "Cancelled.")
    pump(rig.app, lambda: rig.turns.busy is False)
    assert rig.overlay.states == (["thinking"] if frontline_busy else ["thinking", "idle"])


@pytest.mark.medium
def test_the_cursor_stays_thinking_while_another_middleman_exchange_is_open(make):
    rig = make()
    first = rig.submit("one")
    rig.submit("two")
    rig.start_session()
    rig.begin(first)
    rig.answer(first)
    assert rig.overlay.states == ["thinking", "thinking"]


# ---- shutdown -----------------------------------------------------------------------------------------


@pytest.mark.medium
def test_shutdown_ends_what_is_open_stops_the_host_once_and_silences_the_listener(make):
    rig = make()
    exchange_id = rig.submit("hello")
    rig.start_session()
    rig.begin(exchange_id)
    worker = rig.turns._worker

    rig.turns.shutdown()
    rig.turns.shutdown()  # twice is fine
    ex = rig.thread.get(exchange_id)
    assert ex.state == "cancelled" and ex.parts[-1].text == CLOSING_TEXT
    assert not worker.is_alive()
    assert len(rig.host.named("shutdown")) == 1 and rig.host.named("shutdown")[0][2] != MAIN
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "error"] and exchange_from_store(stored).state == "cancelled"
    assert rig.session(stored.session_id).ended_at is not None

    updates = rig.thread.exchange_updated
    seen = []
    updates.connect(lambda _id: seen.append(_id))
    rig.host.fire("on_turn_ended", Ctx(exchange_id), "late", None)
    rig.host.fire("on_notice", "late")
    rig.host.fire("on_session_started", dict(INFO))
    rig.host.fire("on_turn_started", Ctx(exchange_id))
    settle(rig.app, 0.05)
    assert seen == [] and len(ex.parts) == 1 and ex.state == "cancelled"
    assert len(rig.timeline()) == 1
    assert rig.turns.submit("after") is False and rig.turns.cancel() is False and rig.turns.switch_engine() is False
    assert len(rig.thread.exchanges) == 1


@pytest.mark.medium
def test_shutdown_with_nothing_open_ends_the_open_store_session(make):
    rig = make()
    rig.start_session()
    exchange_id = rig.run_turn("hello")
    sid = rig.stored(exchange_id).session_id
    assert rig.session(sid).ended_at is None
    rig.turns.shutdown()
    rig.store.flush(10.0)
    assert rig.session(sid).ended_at is not None


def release_when_the_host_is_told_to_shut_down(rig, gate):
    """The host's shutdown is called from a thread of its own right after `shutdown()` has set the
    controller's stopping flag, so releasing a held worker from it needs no timer and no sleep."""
    original = rig.host.shutdown

    def shutdown():
        original()
        gate.set()

    rig.host.shutdown = shutdown


@pytest.mark.medium
def test_shutdown_drops_prompts_still_waiting_for_the_worker(make):
    rig = make()
    gate = threading.Event()
    entered = threading.Event()
    original = rig.host.submit

    def slow_submit(*args, **kwargs):
        entered.set()
        gate.wait(10)
        return original(*args, **kwargs)

    rig.host.submit = slow_submit
    release_when_the_host_is_told_to_shut_down(rig, gate)
    assert rig.turns.submit("one") is True
    assert rig.turns.submit("two") is True
    # The first submit is inside the host (the worker may first have to finish its start-up clean-up)
    assert entered.wait(10), "the worker never handed the first prompt to the host"
    rig.turns.shutdown()
    assert [rig.thread.exchanges[0].state, rig.thread.exchanges[1].state] == ["cancelled", "cancelled"]
    assert len(rig.host.named("submit")) == 1  # the second never reached the host
    assert not rig.turns._worker.is_alive()


@pytest.mark.medium
def test_shutdown_before_the_worker_has_picked_up_any_submit_cancels_both_and_the_host_gets_none(
    make, monkeypatch
):
    """The other order: the worker is still in its start-up clean-up (held by the test) when the
    prompts are submitted and the controller is shut down."""
    entered, gate = threading.Event(), threading.Event()

    def held_cleanup(self):
        entered.set()
        gate.wait(10)

    monkeypatch.setattr(MiddlemanTurns, "_clean_leftover_copies", held_cleanup)
    rig = make()
    release_when_the_host_is_told_to_shut_down(rig, gate)
    assert entered.wait(10), "the worker never reached its clean-up"
    assert rig.turns.submit("one") is True
    assert rig.turns.submit("two") is True
    rig.turns.shutdown()
    assert [ex.state for ex in rig.thread.exchanges] == ["cancelled", "cancelled"]
    assert [ex.parts[-1].text for ex in rig.thread.exchanges] == [CLOSING_TEXT, CLOSING_TEXT]
    assert rig.host.named("submit") == []  # the worker found them after the stopping flag, and dropped them
    assert not rig.turns._worker.is_alive()
    assert rig.turns.busy is False


# ---- review fixes (MM3 fix round) ----------------------------------------------------------------------


@pytest.mark.medium
@pytest.mark.parametrize("detail, shown", [
    (r"Permission denied for read_file(C:\work\repo\.env). Matches user-configured deny rule", r"C:\work\repo\.env"),
    (r"Permission denied for read_file(C:\work\a(1).txt). Matches user-configured deny rule", r"C:\work\a(1).txt"),
    ("read_file('C:/work/repo/.env') was denied", "C:/work/repo/.env"),
    ('Denied: read_file "C:/work/repo/.env"', "C:/work/repo/.env"),
    ("C:/outside/secret.txt", "C:/outside/secret.txt"),  # Claude's detail is the path already
    ("something the session said", "something the session said"),
])
def test_a_denial_notice_names_the_path_and_keeps_the_whole_detail_in_its_data(make, detail, shown):
    rig = make()
    exchange_id = rig.submit("read it")
    rig.start_session()
    rig.begin(exchange_id)
    rig.host.fire("on_denial", Ctx(exchange_id), "read_file", detail)
    pump(rig.app, lambda: len(rig.thread.get(exchange_id).parts) == 1)
    [part] = rig.thread.get(exchange_id).parts
    assert part.text == f"Couldn't read {shown}"
    assert part.data == {"tool": "read_file", "detail": detail}
    rig.answer(exchange_id, "done")
    stored = rig.stored(exchange_id)
    assert stored.entries[0].text == f"Couldn't read {shown}"
    assert stored.entries[0].data == {"tool": "read_file", "detail": detail}


@pytest.mark.medium
def test_a_queued_exchange_the_host_drops_with_a_lost_session_is_written_into_it_even_before_the_worker_reports(make):
    rig = make()
    first = rig.submit("one")
    rig.start_session()
    rig.begin(first)
    # the second prompt is still inside host.submit on the worker when the session is lost
    entered, release = threading.Event(), threading.Event()
    original = rig.host.submit

    def slow_submit(*args, **kwargs):
        entered.set()
        release.wait(10)
        return original(*args, **kwargs)

    rig.host.submit = slow_submit
    assert rig.turns.submit("two") is True
    second = rig.thread.exchanges[-1].exchange_id
    assert entered.wait(5)
    rig.host.fire("on_session_ended", "exit")
    rig.host.fire("on_turn_ended", Ctx(first), None, "The middle-man's process exited before it answered.")
    rig.host.fire("on_turn_ended", Ctx(second), None, "The middle-man's process exited before it answered.")
    pump(rig.app, lambda: rig.thread.get(second).state == "error")
    release.set()
    settle(rig.app, 0.05)
    one, two = rig.stored(first), rig.stored(second)
    assert one.session_id == two.session_id  # not a session of its own
    assert rig.session(one.session_id).ended_at is not None


@pytest.mark.medium
def test_an_exchange_submitted_after_the_session_ended_does_not_hold_it_open_or_join_it(make):
    rig = make()
    first = rig.submit("one")
    rig.start_session()
    rig.begin(first)
    rig.host.live = []
    rig.host.fire("on_session_ended", "exit")
    rig.host.fire("on_turn_ended", Ctx(first), None, "The middle-man's process exited before it answered.")
    pump(rig.app, lambda: rig.thread.get(first).state == "error")
    old = rig.stored(first).session_id
    assert rig.session(old).ended_at is not None  # nothing was waiting: it is closed

    rig.host.submit_result = {"refused": "no folder"}
    later = rig.submit("two")  # after the loss, so it belongs to a later session
    pump(rig.app, lambda: rig.thread.get(later).state == "error")
    other = rig.stored(later).session_id
    assert other != old


@pytest.mark.medium
def test_a_session_waits_for_its_dropped_exchanges_but_not_for_a_later_one(make):
    rig = make()
    running = rig.submit("one")
    queued = rig.submit("two")
    rig.start_session()
    rig.begin(running)
    rig.host.live = []
    rig.host.fire("on_session_ended", "exit")  # the host will end both, then...
    pump(rig.app, lambda: rig.turns._closing is not None)
    later = rig.submit("three")  # ...a prompt arrives that belongs to the next session
    rig.host.fire("on_turn_ended", Ctx(running), None, "lost")
    rig.host.fire("on_turn_ended", Ctx(queued), None, "lost")
    pump(rig.app, lambda: rig.thread.get(queued).state == "error")
    assert rig.turns._closing is None  # closed once its two were written; "three" doesn't hold it
    assert rig.stored(running).session_id == rig.stored(queued).session_id
    rig.host.submit_result = {"refused": "no"}
    rig.host.fire("on_turn_ended", Ctx(later), None, "refused")
    pump(rig.app, lambda: rig.thread.get(later).state == "error")
    assert rig.stored(later).session_id != rig.stored(running).session_id


@pytest.mark.medium
def test_shutdown_tells_the_host_to_stop_while_a_submit_is_still_in_flight(make):
    rig = make()
    rig.turns._join_timeout = 0.3
    entered, release = threading.Event(), threading.Event()
    original = rig.host.submit

    def slow_submit(*args, **kwargs):
        entered.set()
        release.wait(10)
        return original(*args, **kwargs)

    rig.host.submit = slow_submit
    assert rig.turns.submit("one") is True
    assert entered.wait(5)
    try:
        started = time.monotonic()
        rig.turns.shutdown()
        assert time.monotonic() - started < 3.0  # the wait stayed bounded
        # the host was told at once, from a thread that isn't the Qt thread nor the busy worker
        [(_n, _a, tid)] = rig.host.named("shutdown")
        assert tid != MAIN and tid != rig.turns._worker.ident
        assert rig.thread.exchanges[0].state == "cancelled"
        rig.turns.shutdown()
        assert len(rig.host.named("shutdown")) == 1
    finally:
        release.set()
        rig.turns._worker.join(10)
    assert not rig.turns._worker.is_alive()
    assert len(rig.host.named("shutdown")) == 1  # the worker's own stop job didn't repeat it


# ---- the real host and session, end to end -------------------------------------------------------------


@pytest.mark.medium
def test_the_real_host_and_session_against_the_fake_cli(tmp_path, app):
    from test_middleman_session import FakeClaudeMiddleman

    repo = tmp_path / "work" / "repo"
    repo.mkdir(parents=True)
    (repo / "notes.txt").write_text("hello", encoding="utf-8")
    config = MiddlemanConfig(
        enabled=True, engine="claude", read_roots=(str(repo),), idle_stop_sec=1800.0, turn_timeout_sec=30.0,
        workspace_dir=str(tmp_path / "mm" / "workspace"), streams_dir=str(tmp_path / "mm" / "streams"),
    )
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"),
                            workspace_dir=str(tmp_path / "captures"))
    built = []

    def session_factory(engine, access, events):
        session = FakeClaudeMiddleman(engine, access, events, config=config, engine_config=engine_config)
        built.append(session)
        return session

    def host_factory(listener):
        return MiddlemanHost(listener, config=config, orchestration_config=OrchestrationConfig(target_repo=None),
                             engine_config=engine_config, session_factory=session_factory)

    history = replace(HISTORY_CONFIG, transcripts_dir=str(tmp_path / "transcripts"),
                      archive_dir=str(tmp_path / "archive"))
    store = conversation_store.ConversationStore(history, runs_root=tmp_path)
    store.start()
    conversations = Conversations()
    thread = conversations.timeline()
    overlay = FakeOverlay()
    turns = MiddlemanTurns(thread, store, overlay, FakePool(), config=config, history_config=history,
                           host_factory=host_factory, settle_ms=50)
    try:
        assert turns.submit("Explain eigenvalues") is True
        pump(app, lambda: thread.exchanges[-1].state not in ("queued", "running"), timeout=30)
        [ex1] = thread.exchanges
        process = built[0].proc
        assert process is not None and process.poll() is None
        assert ex1.state == "answered"
        assert [(p.kind, p.text, p.form, p.shown_on) for p in ex1.parts] == [
            ("reply", "Hello from the middle-man, in three parts.", "long", "panel")]

        assert turns.submit("READ_DENIED please") is True
        pump(app, lambda: thread.exchanges[-1].state not in ("queued", "running"), timeout=30)
        ex2 = thread.exchanges[-1]
        assert ex2.state == "answered" and [p.kind for p in ex2.parts] == ["tool", "notice", "reply"]
        assert ex2.parts[0].text == "Read"  # a tool line, then the denial's notice
        assert ex2.parts[1].text.startswith("Couldn't read") and ex2.parts[1].data["tool"] == "Read"
        assert ex2.parts[-1].text == "I can't read that file."

        assert turns.submit("HANG forever") is True
        pump(app, lambda: thread.exchanges[-1].state == "running", timeout=30)
        assert turns.cancel() is True
        pump(app, lambda: thread.exchanges[-1].state == "cancelled", timeout=30)
        assert thread.exchanges[-1].parts[-1].text == "Cancelled."
        assert turns.busy is False and overlay.states[-1] == "idle"

        assert store.flush(10.0)
        stored = conversation_store.exchanges(timeline=True, runs_root=tmp_path)
        assert [e.exchange_id for e in stored] == [e.exchange_id for e in thread.exchanges]
        assert [kinds(e) for e in stored] == [
            ["prompt", "reply"], ["prompt", "tool", "notice", "reply"], ["prompt", "error"]]
        assert len({e.session_id for e in stored}) == 1  # the denial didn't end the session; the cancel did
        session = conversation_store.get_session(stored[0].session_id, runs_root=tmp_path)
        assert session.engine == "claude" and session.role == "middleman"
        assert session.raw_stream_path and os.path.isfile(session.raw_stream_path)
        assert session.ended_at is not None  # the cancel ended it, and the cancelled exchange went in first
    finally:
        turns.shutdown()
        store.stop()
    deadline = time.time() + 10
    while process.poll() is None and time.time() < deadline:
        time.sleep(0.05)
    assert process.poll() is not None


# ---- #063 MM9 step 2: a [DEEPER] hand-off, the frontline's exchange written by the middle-man ----------


SHORT = "Because no fraction squares to 2."
QUESTION = "Why is the square root of 2 irrational?"


def _engine_dirs(tmp_path):
    return replace(ENGINE_CONFIG, workspace_dir=str(tmp_path / "ws" / "agy"),
                   claude_workspace_dir=str(tmp_path / "ws" / "claude"))


def _shot(tmp_path, name="front.jpg", data=b"front-jpeg"):
    path = tmp_path / "captures" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return ScreenCapture(path=str(path), image_width=1280, image_height=800, monitor_left=-1920,
                         monitor_top=0, monitor_width=1920, monitor_height=1200)


def frontline_turn(rig, *, prompt=QUESTION, short=SHORT, capture=None, engine="agy", in_store=True):
    """The frontline's own exchange as the prompt bar leaves it: in the thread (prompt and short
    reply, answered) and, with a store, a prompt and a reply entry in a `frontline` session."""
    context = TurnContext(prompt=prompt, capture=capture)
    rig.thread.add_prompt(context, engine)
    rig.thread.mark_started(context)
    rig.thread.add_reply(context, short, shown_on="card")
    if in_store and rig.store is not None:
        sid = rig.store.begin_session("frontline", engine=engine, model="gemini", effort=None)
        rig.store.add_entry(sid, context.exchange_id, "prompt", agent="frontline", text=prompt,
                            surface="capsule", ts=local_iso(context.submitted_at))
        rig.store.add_entry(sid, context.exchange_id, "reply", agent="frontline", text=short, form="short",
                            shown_on="card", data={"engine": engine, "outcome": "answered"})
        rig.store.end_session(sid)
    return context


def hand_off(rig, context, short=SHORT):
    """Starts the hand-off and waits until the worker gave the prompt to the host."""
    count = len(rig.host.named("submit"))
    assert rig.turns.submit_deeper(context, short) is True
    pump(rig.app, lambda: len(rig.host.named("submit")) > count)
    settle(rig.app, 0.02)


def copies(tmp_path):
    folder = tmp_path / "ws"
    return sorted(str(p) for p in folder.rglob("deeper-*.jpg")) if folder.exists() else []


@pytest.mark.medium
def test_a_handoff_from_start_to_answer_in_the_same_exchange(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    exchange_id = context.exchange_id
    ex = rig.thread.get(exchange_id)
    assert ex.state == "answered" and [p.text for p in ex.parts] == [SHORT]
    assert rig.turns.busy is False

    assert rig.turns.submit_deeper(context, SHORT) is True
    assert [e.exchange_id for e in rig.thread.exchanges] == [exchange_id]  # no new exchange
    assert (ex.state, ex.status) == ("running", HANDOFF_STATUS_TEXT)
    assert HANDOFF_STATUS_TEXT == "Writing a longer answer\u2026"
    assert rig.turns.busy is True and rig.overlay.states[-1] == "thinking"
    pump(rig.app, lambda: rig.host.named("submit") != [])

    rig.start_session()
    rig.begin(exchange_id)
    assert (ex.state, ex.status) == ("running", HANDOFF_STATUS_TEXT)
    rig.host.fire("on_tool", Ctx(exchange_id), "Read")
    pump(rig.app, lambda: ex.status == TOOL_STATUS_TEXT)
    rig.host.fire("on_status", Ctx(exchange_id), "searching the notes")
    pump(rig.app, lambda: ex.status == "Searching the notes\u2026")
    rig.answer(exchange_id, "Suppose it were a/b in lowest terms...")

    assert [e.exchange_id for e in rig.thread.exchanges] == [exchange_id]
    assert (ex.state, ex.status) == ("answered", "")
    short, tool, long = ex.parts
    assert (short.agent, short.form, short.shown_on) == ("frontline", "short", "card")
    assert (tool.kind, tool.agent, tool.text) == ("tool", "middleman", "Read")
    assert (long.kind, long.agent, long.form, long.shown_on, long.text) == (
        "reply", "middleman", "long", "panel", "Suppose it were a/b in lowest terms...")
    assert long.duration_sec is not None and part_label(long) == "Long \u00b7 Middle-man \u00b7 shown in panel"
    assert ex.visible_parts() == [tool, long]  # the short part collapses
    # the exchange is still the frontline's
    assert (ex.target, ex.engine, ex.surface, ex.prompt) == ("frontline", "agy", "capsule", QUESTION)
    assert rig.turns.busy is False and rig.overlay.states[-1] == "idle"


@pytest.mark.medium
def test_the_host_is_sent_the_question_the_short_answer_and_a_copy_of_the_screenshot(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    original = _shot(tmp_path)
    context = frontline_turn(rig, capture=original)
    hand_off(rig, context)

    [(_name, (prompt, capture, exchange_id), _tid)] = rig.host.named("submit")
    assert exchange_id == context.exchange_id
    assert prompt == build_deeper_prompt(QUESTION, SHORT, True)
    assert QUESTION in prompt and SHORT in prompt and "screenshot" in prompt and len(prompt.split()) < 80
    assert isinstance(capture, ScreenCapture) and capture.path != original.path
    assert os.path.dirname(capture.path) == str(tmp_path / "ws" / "claude")  # the middle-man's engine folder
    assert open(capture.path, "rb").read() == b"front-jpeg"
    assert (capture.image_width, capture.image_height, capture.monitor_left, capture.monitor_top,
            capture.monitor_width, capture.monitor_height) == (1280, 800, -1920, 0, 1920, 1200)
    assert context.capture.path == original.path  # the frontline's own capture is untouched


@pytest.mark.medium
@pytest.mark.parametrize("engine,folder", [("claude", "claude"), ("agy", "agy")])
def test_the_copy_goes_where_a_capture_for_the_middlemans_engine_goes(make, tmp_path, engine, folder):
    rig = make(engine_config=_engine_dirs(tmp_path))
    if engine == "agy":
        assert rig.turns.switch_engine() is True
        pump(rig.app, lambda: rig.host.named("switch_engine") != [])
    context = frontline_turn(rig, capture=_shot(tmp_path), engine="claude")
    hand_off(rig, context)
    [(_n, (_p, capture, _i), _t)] = rig.host.named("submit")
    assert os.path.dirname(capture.path) == str(tmp_path / "ws" / folder)
    assert os.path.isfile(capture.path)


@pytest.mark.medium
def test_the_copy_is_made_before_the_original_moves_and_is_never_archived(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    original = _shot(tmp_path)
    context = frontline_turn(rig, capture=original)
    assert rig.turns.submit_deeper(context, SHORT) is True
    [copy] = copies(tmp_path)  # there at once, before submit_deeper's caller does anything else
    assert open(copy, "rb").read() == b"front-jpeg"
    os.replace(original.path, str(tmp_path / "frontline-archive.jpg"))  # what the frontline's recorder does
    pump(rig.app, lambda: rig.host.named("submit") != [])
    assert rig.host.named("submit")[0][1][1].path == copy and os.path.isfile(copy)

    rig.start_session()
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id, "Long.")
    assert copies(tmp_path) == []  # deleted when the turn ends
    assert not (tmp_path / "archive").exists() or list((tmp_path / "archive").rglob("*.jpg")) == []


def _end_answered(rig, ctx):
    rig.start_session()
    rig.begin(ctx.exchange_id)
    rig.answer(ctx.exchange_id, "Long.")


def _end_error(rig, ctx):
    rig.start_session()
    rig.begin(ctx.exchange_id)
    rig.host.live = []
    rig.host.fire("on_turn_ended", Ctx(ctx.exchange_id), None, "the engine fell over")
    pump(rig.app, lambda: rig.turns.busy is False)


def _end_no_text(rig, ctx):
    rig.start_session()
    rig.begin(ctx.exchange_id)
    rig.host.live = []
    rig.host.fire("on_turn_ended", Ctx(ctx.exchange_id), "  ", None)
    pump(rig.app, lambda: rig.turns.busy is False)


def _end_cancel(rig, ctx):
    rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    rig.start_session()
    rig.begin(ctx.exchange_id)
    assert rig.turns.cancel() is True
    pump(rig.app, lambda: rig.turns.busy is False)


def _end_cancel_unreported(rig, ctx):
    rig.start_session()
    rig.begin(ctx.exchange_id)
    assert rig.turns.cancel() is True
    pump(rig.app, lambda: rig.turns.busy is False)  # the reconcile ends it


def _end_shutdown(rig, ctx):
    rig.start_session()
    rig.begin(ctx.exchange_id)
    rig.turns.shutdown()
    assert rig.turns.busy is False


@pytest.mark.medium
def test_the_copy_is_deleted_on_every_ending(app, tmp_path):
    endings = [_end_answered, _end_error, _end_no_text, _end_cancel, _end_cancel_unreported, _end_shutdown]
    for ending in endings:
        sub = tmp_path / ending.__name__
        sub.mkdir()
        rig = Rig(sub, app, engine_config=_engine_dirs(sub))
        try:
            context = frontline_turn(rig, capture=_shot(sub))
            hand_off(rig, context)
            assert len(copies(sub)) == 1, ending.__name__
            ending(rig, context)
            assert copies(sub) == [], ending.__name__
            assert rig.thread.get(context.exchange_id).state == "answered", ending.__name__
        finally:
            rig.close()


@pytest.mark.medium
def test_the_copy_is_deleted_when_the_host_refuses_or_the_submit_raises(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    rig.host.submit_result = {"refused": "The middle-man is turned off."}
    context = frontline_turn(rig, capture=_shot(tmp_path))
    assert rig.turns.submit_deeper(context, SHORT) is True
    pump(rig.app, lambda: rig.turns.busy is False)
    assert copies(tmp_path) == []
    assert rig.thread.get(context.exchange_id).parts[-1].text == (
        "The longer answer failed: The middle-man is turned off.")

    rig.host.submit_result = {"queued": True}
    rig.host.submit_raises = OSError("no such folder")
    second = frontline_turn(rig, capture=_shot(tmp_path, "two.jpg"))
    assert rig.turns.submit_deeper(second, SHORT) is True
    pump(rig.app, lambda: rig.turns.busy is False)
    assert copies(tmp_path) == []
    last = rig.thread.get(second.exchange_id).parts[-1]
    assert "couldn't start" in last.text and last.text.startswith("The longer answer failed: ")
    assert rig.thread.get(second.exchange_id).state == "answered"


@pytest.mark.medium
def test_a_copy_that_fails_sends_the_prompt_without_a_screenshot(make, tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the folder should be")
    config = replace(ENGINE_CONFIG, workspace_dir=str(blocked), claude_workspace_dir=str(blocked))
    rig = make(engine_config=config)
    context = frontline_turn(rig, capture=_shot(tmp_path))
    hand_off(rig, context)
    [(_n, (prompt, capture, _i), _t)] = rig.host.named("submit")
    assert capture is None and prompt == build_deeper_prompt(QUESTION, SHORT, False)
    assert "screenshot" not in prompt


@pytest.mark.medium
def test_a_missing_or_absent_capture_sends_no_screenshot(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    gone = _shot(tmp_path, "gone.jpg")
    os.remove(gone.path)
    hand_off(rig, frontline_turn(rig, capture=gone))
    hand_off(rig, frontline_turn(rig, capture=None))
    assert [call[1][1] for call in rig.host.named("submit")] == [None, None]
    assert copies(tmp_path) == []


@pytest.mark.medium
@pytest.mark.parametrize("ending,expected", [
    (_end_error, "The longer answer failed: the engine fell over"),
    (_end_cancel, "The longer answer was cancelled."),
    (_end_cancel_unreported, "The longer answer was cancelled."),
    (_end_no_text, NO_ANSWER_TEXT),
    (_end_shutdown, "The longer answer was cancelled."),
])
def test_a_failed_handoff_adds_an_error_part_and_the_exchange_stays_answered(make, tmp_path, ending, expected):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    exchange_id = context.exchange_id
    hand_off(rig, context)
    ending(rig, context)

    ex = rig.thread.get(exchange_id)
    assert ex.state == "answered" and ex.status == ""
    short, error = ex.parts
    assert short.text == SHORT and short.agent == "frontline"
    assert (error.kind, error.agent, error.text, error.shown_on) == ("error", "middleman", expected, "panel")
    assert ex.visible_parts() == [short, error]  # no long reply: the short answer is not collapsed
    assert part_label(error) == "Error \u00b7 Middle-man"
    assert rig.turns.busy is False

    stored = rig.stored(exchange_id)
    assert [e.kind for e in stored.entries] == ["reply", "error"]
    assert stored.entries[1].text == expected and stored.entries[1].data["outcome"] == "answered"
    rebuilt = exchange_from_store(stored)
    assert rebuilt.state == "answered" and rebuilt.target == "frontline"


@pytest.mark.medium
def test_a_refused_handoff_reads_back_answered_after_a_restart(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    rig.host.submit_result = {"refused": "The middle-man is turned off."}
    context = frontline_turn(rig, capture=_shot(tmp_path))
    assert rig.turns.submit_deeper(context, SHORT) is True
    pump(rig.app, lambda: rig.turns.busy is False)
    stored = rig.stored(context.exchange_id)
    assert [e.kind for e in stored.entries] == ["reply", "error"]
    assert stored.entries[1].text == "The longer answer failed: The middle-man is turned off."
    assert exchange_from_store(stored).state == "answered"
    own = rig.session(stored.entries[1].session_id)  # a session of its own, ended at once
    assert own.role == "middleman" and own.ended_at is not None


@pytest.mark.medium
def test_the_store_has_one_exchange_with_both_agents_parts_in_order(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    exchange_id = context.exchange_id
    rig.start_session()
    hand_off(rig, context)
    rig.begin(exchange_id)
    rig.host.fire("on_notice", "The engine compacted its context.")
    rig.host.fire("on_denial", Ctx(exchange_id), "Read", "C:/outside/secret.txt")
    pump(rig.app, lambda: len(rig.thread.get(exchange_id).parts) == 3)
    rig.answer(exchange_id, "The long form.")

    assert len(rig.timeline()) == 1  # one exchange, not two
    stored = rig.stored(exchange_id)
    assert stored.prompt.agent == "frontline" and stored.prompt.text == QUESTION  # the frontline's, written once
    assert [(e.kind, e.agent) for e in stored.entries] == [
        ("reply", "frontline"), ("notice", "middleman"), ("notice", "middleman"), ("reply", "middleman")]
    long = stored.entries[-1]
    assert (long.form, long.shown_on, long.text) == ("long", "panel", "The long form.")
    assert long.data == {"engine": "claude", "outcome": "answered"}  # the middle-man's engine, not the frontline's
    frontline_session = rig.session(stored.prompt.session_id)
    middleman_session = rig.session(long.session_id)
    assert frontline_session.role == "frontline" and middleman_session.role == "middleman"
    assert stored.entries[1].session_id == long.session_id == middleman_session.session_id

    rebuilt = exchange_from_store(stored)
    assert rebuilt.state == "answered" and rebuilt.target == "frontline" and rebuilt.prompt == QUESTION
    assert [(p.kind, p.agent, p.form) for p in rebuilt.parts] == [
        ("reply", "frontline", "short"), ("notice", "middleman", None), ("notice", "middleman", None),
        ("reply", "middleman", "long")]
    assert [p.kind for p in rebuilt.visible_parts()] == ["notice", "notice", "reply"]
    # live and read back agree on the order and the agents of the parts
    live = rig.thread.get(exchange_id)
    assert [(p.kind, p.agent, p.form) for p in live.parts] == [(p.kind, p.agent, p.form) for p in rebuilt.parts]


@pytest.mark.medium
def test_nothing_is_written_to_the_store_before_the_handoff_ends(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    rig.start_session()
    hand_off(rig, context)
    rig.begin(context.exchange_id)
    assert rig.store.flush(10.0)
    assert [e.kind for e in rig.stored(context.exchange_id).entries] == ["reply"]  # still only the frontline's
    rig.answer(context.exchange_id)
    assert [e.kind for e in rig.stored(context.exchange_id).entries] == ["reply", "reply"]


@pytest.mark.medium
def test_with_recording_off_a_handoff_writes_nothing_and_still_cleans_up(make, tmp_path):
    rig = make(record=False, engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    hand_off(rig, context)
    rig.start_session()
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id, "Long.")
    assert rig.timeline() == [] and copies(tmp_path) == []
    assert rig.thread.get(context.exchange_id).parts[-1].text == "Long."


@pytest.mark.medium
def test_a_second_handoff_for_the_same_exchange_is_refused(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    hand_off(rig, context)
    assert rig.turns.submit_deeper(context, SHORT) is False  # while it runs
    assert len(copies(tmp_path)) == 1
    rig.start_session()
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id, "Long.")
    assert rig.turns.submit_deeper(context, SHORT) is False  # and after it ended
    settle(rig.app, 0.05)
    assert len(rig.host.named("submit")) == 1 and copies(tmp_path) == []
    assert [p.agent for p in rig.thread.get(context.exchange_id).parts] == ["frontline", "middleman"]


@pytest.mark.medium
def test_a_handoff_is_refused_after_shutdown_for_an_empty_prompt_and_for_a_hud_exchange(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    empty = frontline_turn(rig, prompt="   ", capture=_shot(tmp_path))
    assert rig.turns.submit_deeper(empty, SHORT) is False
    assert rig.turns.submit_deeper(None, SHORT) is False
    hud_id = rig.submit("a HUD prompt")  # an exchange of the middle-man's own, still open
    assert rig.turns.submit_deeper(Ctx(hud_id), SHORT) is False
    assert rig.turns.submit_deeper(SimpleNamespace(exchange_id=hud_id, prompt="a HUD prompt", capture=None), SHORT) is False
    assert copies(tmp_path) == [] and len(rig.host.named("submit")) == 1
    assert len(rig.thread.exchanges) == 2

    context = frontline_turn(rig, capture=_shot(tmp_path))
    rig.turns.shutdown()
    assert rig.turns.submit_deeper(context, SHORT) is False
    assert copies(tmp_path) == [] and len(rig.host.named("submit")) <= 1
    assert rig.thread.get(context.exchange_id).state == "answered"  # untouched


@pytest.mark.medium
def test_the_engine_switch_is_refused_while_a_handoff_runs(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    hand_off(rig, context)
    assert rig.turns.switch_engine() is False
    assert rig.turns.engine == "claude" and rig.host.named("switch_engine") == []
    rig.start_session()
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id)
    assert rig.turns.switch_engine() is True  # idle again


@pytest.mark.medium
def test_cancel_ends_a_handoff_and_a_late_report_changes_nothing(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    context = frontline_turn(rig, capture=_shot(tmp_path))
    hand_off(rig, context)
    rig.start_session()
    rig.begin(context.exchange_id)
    assert rig.turns.busy is True and rig.turns.cancel() is True
    pump(rig.app, lambda: rig.turns.busy is False)
    ex = rig.thread.get(context.exchange_id)
    assert ex.state == "answered" and ex.parts[-1].text == "The longer answer was cancelled."
    rig.host.fire("on_turn_ended", Ctx(context.exchange_id), "too late", None)
    settle(rig.app, 0.1)
    assert len(ex.parts) == 2 and len(rig.timeline()) == 1
    assert [e.kind for e in rig.stored(context.exchange_id).entries] == ["reply", "error"]


@pytest.mark.medium
def test_shutdown_ends_a_handoff_stores_it_and_deletes_the_copy(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    hand_off(rig, context)
    rig.start_session()
    rig.begin(context.exchange_id)
    rig.turns.shutdown()
    assert copies(tmp_path) == []
    ex = rig.thread.get(context.exchange_id)
    assert ex.state == "answered" and ex.parts[-1].text == "The longer answer was cancelled."
    assert exchange_from_store(rig.stored(context.exchange_id)).state == "answered"
    assert rig.host.named("shutdown") != []


@pytest.mark.medium
def test_a_handoff_and_a_hud_prompt_run_side_by_side_and_end_independently(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    hand_off(rig, context)
    hud_id = rig.submit("a HUD question")
    rig.start_session()
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id, "Long one.")
    hud = rig.thread.get(hud_id)
    assert hud.state == "queued" and hud.target == "middleman" and rig.turns.busy is True
    rig.begin(hud_id)
    rig.answer(hud_id, "HUD answer.")
    assert [p.text for p in hud.parts] == ["HUD answer."]
    assert len(rig.timeline()) == 2
    assert exchange_from_store(rig.stored(hud_id)).target == "middleman"


def test_the_handoff_prompt_is_short_and_mentions_a_screenshot_only_with_one():
    with_shot = build_deeper_prompt("What is {x}?", "A placeholder.", True)
    without = build_deeper_prompt("What is {x}?", "A placeholder.", False)
    assert "What is {x}?" in with_shot and "A placeholder." in with_shot
    assert "screenshot" in with_shot and "screenshot" not in without
    assert "without repeating" in without and len(with_shot.split()) < 80


@pytest.mark.medium
def test_the_capture_keyword_names_where_the_screenshot_is_now(make, tmp_path):
    """The frontline's recorder has moved the file to the archive by the time a hand-off starts, so
    the prompt bar says where it is; `context.capture` still holds the old path."""
    rig = make(engine_config=_engine_dirs(tmp_path))
    original = _shot(tmp_path)
    context = frontline_turn(rig, capture=original)
    archived = tmp_path / "archive" / "front.jpg"
    archived.parent.mkdir(parents=True)
    os.replace(original.path, str(archived))
    assert not os.path.exists(context.capture.path)

    moved = ScreenCapture(path=str(archived), image_width=1280, image_height=800, monitor_left=-1920,
                          monitor_top=0, monitor_width=1920, monitor_height=1200)
    assert rig.turns.submit_deeper(context, SHORT, capture=moved) is True
    [copy] = copies(tmp_path)
    assert open(copy, "rb").read() == b"front-jpeg" and archived.exists()  # the archive keeps its file
    pump(rig.app, lambda: rig.host.named("submit") != [])
    [(_n, (_prompt, sent, _id), _t)] = rig.host.named("submit")
    assert sent.path == copy and (sent.image_width, sent.monitor_left, sent.monitor_height) == (1280, -1920, 1200)
    rig.start_session()
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id, "Long.")
    assert copies(tmp_path) == [] and archived.exists()


@pytest.mark.medium
def test_a_gone_source_sends_no_screenshot_even_when_the_keyword_is_given(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))  # its file still exists...
    gone = _shot(tmp_path, "gone.jpg")
    os.remove(gone.path)
    hand_off_with = rig.turns.submit_deeper(context, SHORT, capture=gone)  # ...but the keyword wins
    assert hand_off_with is True
    pump(rig.app, lambda: rig.host.named("submit") != [])
    assert rig.host.named("submit")[0][1][1] is None and copies(tmp_path) == []


@pytest.mark.medium
def test_a_copy_is_named_outside_the_sweeps_glob_so_a_queued_hand_off_keeps_it(make, tmp_path):
    """S4: the capture folder's sweep archives old `screen-*.jpg` files once ten newer ones exist; a
    hand-off queued behind a long middle-man turn must still find its copy."""
    from src.transcript import sweep_captures
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    assert rig.turns.submit_deeper(context, SHORT) is True
    [copy] = copies(tmp_path)
    assert os.path.basename(copy).startswith("deeper-") and copy.endswith(".jpg")
    assert not os.path.basename(copy).startswith("screen-")
    old = time.time() - 3600
    os.utime(copy, (old, old))
    folder = os.path.dirname(copy)
    for i in range(12):  # the user asked ten and more questions meanwhile
        with open(os.path.join(folder, f"screen-{1790000000000 + i}.jpg"), "wb") as f:
            f.write(b"a later capture")
    sweep_captures(folder, str(tmp_path / "swept"), keep=10, stale_after_sec=300.0)
    assert os.path.isfile(copy) and copies(tmp_path) == [copy]  # the sweep did not take it
    pump(rig.app, lambda: rig.host.named("submit") != [])
    assert rig.host.named("submit")[0][1][1].path == copy
    rig.start_session()
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id, "Long.")
    assert copies(tmp_path) == []  # and it is deleted when the hand-off ends, as before


@pytest.mark.medium
def test_two_copies_made_in_the_same_millisecond_do_not_share_a_file(make, tmp_path, monkeypatch):
    rig = make(engine_config=_engine_dirs(tmp_path))
    frozen = time.time() + 1000.0  # after the controller started, so its start-up clean-up can't take the copies
    monkeypatch.setattr(time, "time", lambda: frozen)
    first = frontline_turn(rig, capture=_shot(tmp_path, "a.jpg", b"first"))
    second = frontline_turn(rig, capture=_shot(tmp_path, "b.jpg", b"second"))
    assert rig.turns.submit_deeper(first, SHORT) is True and rig.turns.submit_deeper(second, SHORT) is True
    one, two = copies(tmp_path)
    assert one != two and {open(one, "rb").read(), open(two, "rb").read()} == {b"first", b"second"}


@pytest.mark.medium
def test_leftover_copies_are_deleted_once_on_the_worker_thread_and_nothing_else(app, tmp_path, monkeypatch):
    """S4: a crash leaves copies behind. The controller deletes them when it starts, off the Qt
    thread, before any submit job, and takes only `deeper-<ms>.jpg` stamped before it started."""
    config = _engine_dirs(tmp_path)
    for folder in (config.workspace_dir, config.claude_workspace_dir):
        os.makedirs(folder)
    now_ms = int(time.time() * 1000)
    leftovers = [os.path.join(config.claude_workspace_dir, "deeper-1700000000000.jpg"),
                 os.path.join(config.workspace_dir, "deeper-1700000000001.jpg")]
    kept = [os.path.join(config.claude_workspace_dir, "screen-1700000000002.jpg"),     # a capture: the sweep's
            os.path.join(config.claude_workspace_dir, "deeper-1700000000003.txt"),      # not a copy
            os.path.join(config.claude_workspace_dir, "notes-deeper-1700000000004.jpg"),
            os.path.join(config.claude_workspace_dir, f"deeper-{now_ms + 3_600_000}.jpg")]  # stamped after the start
    for path in leftovers + kept:
        with open(path, "wb") as f:
            f.write(b"x")
    removed = []
    real_remove = MiddlemanTurns._remove_file

    def spy(path):
        removed.append((path, threading.get_ident()))
        real_remove(path)

    monkeypatch.setattr(MiddlemanTurns, "_remove_file", staticmethod(spy))
    rig = Rig(tmp_path, app, engine_config=config)
    try:
        pump(app, lambda: all(not os.path.exists(path) for path in leftovers))
        assert all(os.path.exists(path) for path in kept)
        assert sorted(path for path, _tid in removed) == sorted(leftovers)
        assert all(tid != MAIN for _path, tid in removed)  # the worker thread, never the Qt thread
        # a hand-off submitted right away keeps its fresh copy, and nothing cleans a second time
        context = frontline_turn(rig, capture=_shot(tmp_path))
        hand_off(rig, context)
        assert len(copies(tmp_path)) == 1 + 1  # its copy, and the one stamped in the future
        assert len(removed) == 2
    finally:
        rig.close()


@pytest.mark.medium
def test_the_status_line_of_a_handoff_counts_from_its_start_not_the_frontlines(make, tmp_path):
    """N1: the exchange's `started_at` is the frontline's; a hand-off restarts it."""
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    ex = rig.thread.get(context.exchange_id)
    ex.started_at = time.time() - 120.0  # the frontline's turn began two minutes ago
    assert rig.turns.submit_deeper(context, SHORT) is True
    assert ex.state == "running" and time.time() - ex.started_at < 5.0
    from src.hud import format_running_status
    assert format_running_status(ex, now=ex.started_at).endswith(" \u00b7 0s")


# ---- #063 MM4 step 1: an exchange claims its place in the store when it has a session -----------------


def entries_of(rig, exchange_id):
    """What the controller handed the store for one exchange, in order: [(kind, agent)]."""
    return [(kind, agent) for _sid, eid, kind, agent in rig.store.entries if eid == exchange_id]


def record_frontline(rig, prompt="where is save", reply="Top left."):
    """A frontline exchange asked and answered at once (the capsule path): the thread and the store."""
    context = TurnContext(prompt=prompt, surface="capsule")
    rig.thread.add_prompt(context, "claude", target="frontline")
    rig.thread.add_reply(context, reply, shown_on="card")
    context.generation = 1
    rig.store.record_turn(
        TurnRecord(engine="claude", prompt=prompt, reply=reply, display_text=reply,
                   submitted_at=context.submitted_at, completed_at=time.time(), id=context.exchange_id),
        context,
    )
    return context


@pytest.mark.medium
def test_the_prompt_is_written_at_submit_when_a_session_is_open_and_the_rest_at_the_end(make):
    rig = make()
    rig.start_session()
    exchange_id = rig.submit("one")
    stored = rig.stored(exchange_id)  # flushes the writer: nothing but the prompt is there
    assert kinds(stored) == ["prompt"] and stored.prompt.text == "one" and stored.prompt.surface == "hud"
    sid = stored.prompt.session_id
    assert rig.session(sid).raw_stream_path == "C:/streams/one.jsonl"

    rig.begin(exchange_id)  # the turn's start doesn't write it again
    rig.host.fire("on_notice", "The engine compacted its context.")
    pump(rig.app, lambda: len(rig.thread.get(exchange_id).parts) == 1)
    assert entries_of(rig, exchange_id) == [("prompt", "middleman")]  # the notice waits for the end
    rig.answer(exchange_id, "It is a scalar.")

    assert entries_of(rig, exchange_id) == [("prompt", "middleman"), ("notice", "middleman"), ("reply", "middleman")]
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "notice", "reply"]
    assert {stored.prompt.session_id, *(e.session_id for e in stored.entries)} == {sid}
    assert stored.entries[-1].text == "It is a scalar."


@pytest.mark.medium
def test_the_prompt_is_written_when_the_session_starts_when_no_session_is_open_at_submit(make):
    rig = make()
    exchange_id = rig.submit("one")
    assert rig.store.flush(10.0) and rig.store.entries == [] and rig.timeline() == []
    rig.start_session()
    assert entries_of(rig, exchange_id) == [("prompt", "middleman")]  # claimed as soon as a session is open (#063 MM4)
    sid = rig.stored(exchange_id).prompt.session_id
    assert rig.session(sid).raw_stream_path == "C:/streams/one.jsonl"
    rig.begin(exchange_id)
    rig.answer(exchange_id)
    assert entries_of(rig, exchange_id) == [("prompt", "middleman"), ("reply", "middleman")]
    assert rig.stored(exchange_id).entries[0].session_id == sid


@pytest.mark.medium
@pytest.mark.parametrize("session_first", [True, False])
def test_a_frontline_exchange_asked_during_a_middleman_turn_comes_after_it_in_a_timeline_read(make, session_first):
    """The prompt is claimed at submit (a session is open) or when its turn starts (none was)."""
    rig = make()
    if session_first:
        rig.start_session()
    slow = rig.submit("long")
    if not session_first:
        rig.start_session()
    rig.begin(slow)
    quick = record_frontline(rig)
    rig.answer(slow, "A long answer.")
    live = [e.exchange_id for e in rig.thread.exchanges]
    assert live == [slow, quick.exchange_id]
    assert [e.exchange_id for e in rig.timeline()] == live


@pytest.mark.medium
def test_with_a_second_middleman_prompt_queued_behind_the_first_the_order_survives_a_restart(make):
    rig = make()
    rig.start_session()
    first = rig.submit("one")
    rig.begin(first)
    second = rig.submit("two")  # queued in the host behind the first
    quick = record_frontline(rig, "where is save")  # asked after both, answered at once
    later = record_frontline(rig, "and open?", "Ctrl+O.")
    rig.answer(first, "answer one")
    rig.begin(second)
    rig.answer(second, "answer two")
    live = [e.exchange_id for e in rig.thread.exchanges]
    assert live == [first, second, quick.exchange_id, later.exchange_id]
    assert [e.exchange_id for e in rig.timeline()] == live
    # and each middle-man exchange has exactly its own entries, once
    assert entries_of(rig, first) == [("prompt", "middleman"), ("reply", "middleman")]
    assert entries_of(rig, second) == [("prompt", "middleman"), ("reply", "middleman")]


@pytest.mark.medium
def test_a_refusal_with_a_session_open_is_written_into_that_session_once(make):
    rig = make()
    rig.start_session()
    rig.host.submit_result = {"refused": "The middle-man is turned off."}
    exchange_id = rig.submit("hello")
    pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "error"]
    assert entries_of(rig, exchange_id) == [("prompt", "middleman"), ("error", "middleman")]
    assert rig.session(stored.prompt.session_id).ended_at is None  # the open session, not one of its own


@pytest.mark.medium
def test_an_exchange_claimed_in_a_session_that_ended_idle_keeps_writing_into_it(make):
    """The host stops an idle session; a prompt submitted just before the stop report arrives is
    already in that session (decision 1), so the rest of the exchange follows it there, though the
    turn runs in the next session."""
    rig = make()
    rig.start_session()
    exchange_id = rig.submit("one")
    first = rig.stored(exchange_id).prompt.session_id
    rig.host.fire("on_session_ended", "idle")
    pump(rig.app, lambda: rig.turns._session is None)
    rig.start_session(raw_stream_path="C:/streams/two.jsonl")
    rig.begin(exchange_id)
    rig.answer(exchange_id)
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "reply"]
    assert stored.prompt.session_id == stored.entries[0].session_id == first
    assert entries_of(rig, exchange_id) == [("prompt", "middleman"), ("reply", "middleman")]


def _capture_file(tmp_path, name):
    shot = tmp_path / "captures" / name
    shot.parent.mkdir(exist_ok=True)
    shot.write_bytes(b"jpeg")
    return shot, ScreenCapture(path=str(shot), image_width=10, image_height=10, monitor_left=0, monitor_top=0,
                               monitor_width=10, monitor_height=10)


@pytest.mark.medium
@pytest.mark.parametrize("ending", ["answered", "error", "cancelled_running", "cancelled_queued",
                                    "cancelled_unreported", "shutdown", "refused"])
def test_the_screenshot_path_is_on_the_prompt_entry_after_every_ending(make, tmp_path, ending):
    rig = make()
    shot, capture = _capture_file(tmp_path, f"screen-{ending}.jpg")
    if ending == "refused":
        rig.host.submit_result = {"refused": "no"}
        exchange_id = rig.submit("what is this", capture)
        pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    else:
        rig.start_session()
        if ending == "cancelled_queued":
            running = rig.submit("busy")
            rig.begin(running)
            exchange_id = rig.submit("what is this", capture)  # queued behind it
        else:
            exchange_id = rig.submit("what is this", capture)
            rig.begin(exchange_id)
        if ending in ("cancelled_running", "cancelled_queued"):
            rig.host.on_cancel = FakeHost.cancel_like_the_real_host
        # the prompt is in the store without a path, and AGY can still read the file
        stored = rig.stored(exchange_id)
        assert kinds(stored) == ["prompt"] and stored.prompt.screenshot_path is None
        assert shot.exists() and rig.store.screenshots == []

        if ending == "answered":
            rig.answer(exchange_id)
        elif ending == "error":
            rig.host.fire("on_turn_ended", Ctx(exchange_id), None, "The middle-man's process exited.")
            pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
        elif ending in ("cancelled_running", "cancelled_queued", "cancelled_unreported"):
            # "cancelled_unreported": the fake host reports nothing, so the reconcile ends the exchange
            assert rig.turns.cancel() is True
            pump(rig.app, lambda: rig.turns.busy is False)
        elif ending == "shutdown":
            rig.turns.shutdown()

    stored = rig.stored(exchange_id)
    archived = stored.prompt.screenshot_path
    assert archived and os.path.isfile(archived)
    assert os.path.abspath(archived).startswith(os.path.abspath(str(tmp_path / "archive")))
    assert not shot.exists()
    assert rig.store.screenshots == [(exchange_id, archived)]  # once
    assert kinds(stored).count("prompt") == 1 and kinds(stored)[-1] in ("reply", "error")
    assert rig.store.threads and all(tid == MAIN for tid in rig.store.threads)


@pytest.mark.medium
def test_a_turn_without_a_capture_never_sets_a_screenshot_path(make):
    rig = make()
    rig.start_session()
    rig.run_turn("no capture")
    assert rig.store.flush(10.0) and rig.store.screenshots == []


@pytest.mark.medium
def test_with_recording_off_the_screenshot_call_writes_nothing(make, tmp_path):
    rig = make(record=False)
    shot, capture = _capture_file(tmp_path, "screen-off.jpg")
    rig.start_session()
    exchange_id = rig.submit("secret", capture)
    rig.begin(exchange_id)
    rig.answer(exchange_id, "hidden")
    assert rig.timeline() == [] and not shot.exists()
    assert conversation_store.list_sessions(runs_root=tmp_path) == []


@pytest.mark.medium
def test_a_handoff_writes_no_prompt_entry_and_never_sets_a_screenshot_path(make, tmp_path):
    rig = make(engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    rig.start_session()
    before = len(rig.store.entries)
    hand_off(rig, context)
    rig.begin(context.exchange_id)
    rig.answer(context.exchange_id, "The long form.")
    added = rig.store.entries[before:]
    assert [(kind, agent) for _sid, _eid, kind, agent in added] == [("reply", "middleman")]
    assert rig.store.screenshots == []
    assert [e.kind for e in rig.stored(context.exchange_id).entries] == ["reply", "reply"]


# ---- #063 MM4 step 2: streaming in the controller ---------------------------------------------------------
#
# The timer is given an interval no test waits for (`stream_interval_ms=600_000`) and a tick is
# `turns._flush_stream()`, so what a tick shows is decided by the events that came before it and never by
# a clock. Two tests use a real, short timer to see that it ticks on its own and stops.

NO_TICKS = 600_000


def stream_rig(make, **kwargs):
    """A rig whose timer never fires by itself, with a session open and one exchange running."""
    rig = make(stream_interval_ms=NO_TICKS, **kwargs)
    rig.start_session()
    exchange_id = rig.submit("Explain eigenvalues")
    rig.begin(exchange_id)
    return rig, exchange_id


def write(rig, exchange_id, *deltas):
    """The host reports text deltas; returns once the controller has taken them all."""
    ex = rig.turns._open[exchange_id]
    wanted = ex.text_version + sum(1 for d in deltas if isinstance(d, str) and d)
    for delta in deltas:
        rig.host.fire("on_text", Ctx(exchange_id), delta)
    pump(rig.app, lambda: ex.text_version >= wanted)


def use_tool(rig, exchange_id, name="Read"):
    count = sum(1 for p in rig.thread.get(exchange_id).parts if p.kind == "tool")
    rig.host.fire("on_tool", Ctx(exchange_id), name)
    pump(rig.app, lambda: sum(1 for p in rig.thread.get(exchange_id).parts if p.kind == "tool") == count + 1)


def tick(rig):
    rig.turns._flush_stream()


def timer_on(rig):
    return rig.turns._stream_timer.isActive()


@pytest.mark.medium
def test_text_reaches_the_panel_only_on_a_tick_and_only_when_the_shown_text_changed(make):
    rig, exchange_id = stream_rig(make)
    assert timer_on(rig) is False  # nothing is streaming yet
    write(rig, exchange_id, "The value ", "$x^2")
    assert rig.partials == [] and timer_on(rig) is True  # deltas alone don't touch the thread model
    assert rig.thread.get(exchange_id).parts == []

    tick(rig)
    assert rig.partials == [(exchange_id, "middleman", "The value ")]  # the open formula is held back
    part = rig.thread.get(exchange_id).parts[-1]
    assert (part.kind, part.agent, part.form, part.partial, part.text) == (
        "reply", "middleman", "long", True, "The value ")

    tick(rig)
    assert len(rig.partials) == 1  # nothing changed since the last tick
    write(rig, exchange_id, " + y")  # more text, still inside the open formula
    tick(rig)
    assert len(rig.partials) == 1  # the text changed but what may be shown didn't
    write(rig, exchange_id, "$ is big.")
    tick(rig)
    assert [p[2] for p in rig.partials] == ["The value ", "The value $x^2 + y$ is big."]
    assert len(rig.thread.get(exchange_id).parts) == 1  # one partial part, updated in place


@pytest.mark.medium
def test_many_deltas_between_two_ticks_make_one_update(make):
    rig, exchange_id = stream_rig(make)
    write(rig, exchange_id, *list("Streaming word by word. "))
    tick(rig)
    assert [p[2] for p in rig.partials] == ["Streaming word by word. "]
    write(rig, exchange_id, "More.")
    write(rig, exchange_id, " And more.")
    tick(rig)
    assert len(rig.partials) == 2 and rig.partials[-1][2] == "Streaming word by word. More. And more."


@pytest.mark.medium
def test_a_real_timer_shows_the_text_on_its_own_and_stops_when_the_answer_ends(make):
    rig = make(stream_interval_ms=5)
    rig.start_session()
    exchange_id = rig.submit("Explain")
    rig.begin(exchange_id)
    assert timer_on(rig) is False
    write(rig, exchange_id, "Streaming ", "text.")
    assert timer_on(rig) is True
    pump(rig.app, lambda: rig.partials and rig.partials[-1][2] == "Streaming text.")
    rig.answer(exchange_id, "ignored")
    assert timer_on(rig) is False
    assert rig.thread.get(exchange_id).parts[-1].text == "Streaming text."


@pytest.mark.medium
def test_the_default_interval_is_120_ms(make):
    from src.middleman.turns import STREAM_INTERVAL_MS

    assert STREAM_INTERVAL_MS == 120
    rig = make()
    assert rig.turns._stream_timer.interval() == 120


@pytest.mark.medium
@pytest.mark.parametrize("ending", ["answered", "error", "cancelled", "reconciled", "shutdown"])
def test_the_flush_timer_stops_on_every_ending_and_nothing_streams_after_it(make, ending):
    rig, exchange_id = stream_rig(make)
    if ending == "cancelled":
        rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    write(rig, exchange_id, "Some text.")
    tick(rig)
    assert timer_on(rig) is True and len(rig.partials) == 1

    if ending == "answered":
        rig.answer(exchange_id, "x")
    elif ending == "error":
        rig.host.fire("on_turn_ended", Ctx(exchange_id), None, "The middle-man's process exited.")
        pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    elif ending in ("cancelled", "reconciled"):
        assert rig.turns.cancel() is True
        pump(rig.app, lambda: rig.turns.busy is False)
    else:
        rig.turns.shutdown()
    assert timer_on(rig) is False

    # a late delta, or a tick that was already due, changes nothing in the thread model or the store
    parts = [(p.kind, p.text, p.partial) for p in rig.thread.get(exchange_id).parts]
    updates = []
    rig.thread.exchange_updated.connect(updates.append)
    rig.host.fire("on_text", Ctx(exchange_id), "late text")
    settle(rig.app, 0.03)
    tick(rig)
    assert updates == [] and len(rig.partials) == 1
    assert [(p.kind, p.text, p.partial) for p in rig.thread.get(exchange_id).parts] == parts
    assert all(not p.partial for p in rig.thread.get(exchange_id).parts)
    assert timer_on(rig) is False


@pytest.mark.medium
def test_the_timer_runs_only_while_an_open_exchange_streams(make):
    rig = make(stream_interval_ms=NO_TICKS)
    rig.start_session()
    first = rig.submit("one")
    second = rig.submit("two")  # queued behind it
    rig.begin(first)
    assert timer_on(rig) is False  # running is not streaming
    write(rig, first, "Text.")
    assert timer_on(rig) is True
    rig.answer(first, "x")
    assert timer_on(rig) is False  # the queued one hasn't streamed
    rig.begin(second)
    assert timer_on(rig) is False
    write(rig, second, "More.")
    assert timer_on(rig) is True
    rig.answer(second, "y")
    assert timer_on(rig) is False


@pytest.mark.medium
@pytest.mark.parametrize("pieces,expected", [
    (["Let me look.", "TOOL", "It says hello."], "Let me look.\n\nIt says hello."),
    (["A\n", "TOOL", "B"], "A\n\nB"),
    (["A\n\n", "TOOL", "B"], "A\n\nB"),
    (["A", "TOOL", "\n\nB"], "A\n\nB"),
    (["A", "TOOL", "\nB"], "A\n\nB"),
    (["A", "TOOL", "TOOL", "B"], "A\n\nB"),
    (["A", "TOOL", "B", "TOOL", "C"], "A\n\nB\n\nC"),
    (["A", "B", "C"], "ABC"),
    (["TOOL", "A"], "A"),
    (["A", "TOOL"], "A"),
])
def test_a_blank_line_joins_text_that_arrives_after_a_tool_call_and_the_reply_is_the_running_text(
        make, pieces, expected):
    rig, exchange_id = stream_rig(make)
    for piece in pieces:
        if piece == "TOOL":
            use_tool(rig, exchange_id)
        else:
            write(rig, exchange_id, piece)
        tick(rig)
    rig.answer(exchange_id, "the host's final text holds only the last message")
    parts = rig.thread.get(exchange_id).parts
    assert [p.text for p in parts if p.kind == "reply"] == [expected]
    assert [p.kind for p in parts].count("tool") == pieces.count("TOOL")
    assert rig.stored(exchange_id).entries[-1].text == expected
    assert all(not p.partial for p in parts)


@pytest.mark.medium
def test_the_finished_reply_replaces_the_partial_in_place_and_is_the_running_text(make):
    rig, exchange_id = stream_rig(make)
    write(rig, exchange_id, "First part. ")
    tick(rig)
    use_tool(rig, exchange_id, "Grep")
    write(rig, exchange_id, "Second part.")
    tick(rig)
    ex = rig.thread.get(exchange_id)
    assert [(p.kind, p.partial) for p in ex.parts] == [("tool", False), ("reply", True)]  # the tool is above
    partial = ex.parts[1]
    rig.answer(exchange_id, "Second part.")  # what the engine's own result holds: the last message only
    assert [(p.kind, p.partial) for p in ex.parts] == [("tool", False), ("reply", False)]
    final = ex.parts[1]
    assert final is not partial and final.text == "First part. \n\nSecond part."
    assert (final.agent, final.form, final.shown_on, final.note) == ("middleman", "long", "panel", "")
    assert final.duration_sec is not None


@pytest.mark.medium
def test_with_nothing_streamed_the_reply_is_the_hosts_text_as_before(make):
    rig, exchange_id = stream_rig(make)
    rig.answer(exchange_id, "From the host.")
    assert [(p.kind, p.text, p.partial) for p in rig.thread.get(exchange_id).parts] == [
        ("reply", "From the host.", False)]
    assert rig.partials == [] and timer_on(rig) is False


@pytest.mark.medium
def test_text_of_only_blanks_is_no_answer_and_never_a_partial(make):
    rig, exchange_id = stream_rig(make)
    write(rig, exchange_id, "  ", "\n")
    tick(rig)
    assert rig.partials == [] and rig.thread.get(exchange_id).parts == []
    rig.answer(exchange_id, "")
    ex = rig.thread.get(exchange_id)
    assert ex.state == "error" and [(p.kind, p.text) for p in ex.parts] == [("error", NO_ANSWER_TEXT)]


@pytest.mark.medium
def test_a_held_formula_that_never_closes_is_shown_in_the_finished_reply(make):
    rig, exchange_id = stream_rig(make)
    write(rig, exchange_id, "So $x^2 + y")
    tick(rig)
    assert rig.partials[-1][2] == "So "
    rig.answer(exchange_id, "x")
    assert rig.thread.get(exchange_id).parts[-1].text == "So $x^2 + y"  # nothing is held back at the end


@pytest.mark.medium
def test_tools_and_notices_are_parts_and_entries_in_arrival_order_with_their_status(make):
    from src.middleman.turns import WRITING_STATUS_TEXT

    rig, exchange_id = stream_rig(make)
    ex = rig.thread.get(exchange_id)
    rig.host.fire("on_notice", "The engine compacted its context.")
    pump(rig.app, lambda: len(ex.parts) == 1)
    use_tool(rig, exchange_id, "Read")
    assert ex.status == TOOL_STATUS_TEXT
    use_tool(rig, exchange_id, "Grep")
    write(rig, exchange_id, "Hello")
    assert ex.status == WRITING_STATUS_TEXT == "Writing\u2026"
    write(rig, exchange_id, " there.")
    assert ex.status == WRITING_STATUS_TEXT
    tick(rig)
    use_tool(rig, exchange_id, "Read")  # a tool while the answer is on screen goes above it
    assert ex.status == TOOL_STATUS_TEXT
    rig.host.fire("on_denial", Ctx(exchange_id), "Read", "C:/outside/secret.txt")
    pump(rig.app, lambda: len([p for p in ex.parts if p.kind == "notice"]) == 2)
    write(rig, exchange_id, " More.")
    assert ex.status == WRITING_STATUS_TEXT
    tick(rig)
    assert [(p.kind, p.text) for p in ex.parts[:-1]] == [
        ("notice", "The engine compacted its context."), ("tool", "Read"), ("tool", "Grep"), ("tool", "Read"),
        ("notice", "Couldn't read C:/outside/secret.txt")]
    assert (ex.parts[-1].kind, ex.parts[-1].partial) == ("reply", True)
    rig.answer(exchange_id, "x")
    assert ex.status == "" and ex.state == "answered"
    assert [p.kind for p in ex.parts] == ["notice", "tool", "tool", "tool", "notice", "reply"]

    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "notice", "tool", "tool", "tool", "notice", "reply"]
    assert [e.text for e in stored.entries[:5]] == [
        "The engine compacted its context.", "Read", "Grep", "Read", "Couldn't read C:/outside/secret.txt"]
    assert all(e.agent == "middleman" for e in stored.entries)
    assert stored.entries[-1].text == "Hello there.\n\n More."  # a blank line, then the delta as it came
    # read back after a restart, the exchange has the same parts in the same order
    rebuilt = exchange_from_store(stored)
    assert [(p.kind, p.text) for p in rebuilt.parts] == [(p.kind, p.text) for p in ex.parts]
    assert rebuilt.state == "answered"


@pytest.mark.medium
@pytest.mark.parametrize("flushed", [True, False])
@pytest.mark.parametrize("ending,state,error_text", [
    ("error", "error", "The middle-man's process exited before it answered."),
    ("cancelled", "cancelled", "Cancelled."),
    ("reconciled", "cancelled", RECONCILED_TEXT),
    ("shutdown", "cancelled", CLOSING_TEXT),
])
def test_an_error_or_a_cancel_after_some_text_keeps_the_text_as_an_incomplete_reply(
        make, ending, state, error_text, flushed):
    from src.middleman.turns import STOPPED_NOTE

    rig, exchange_id = stream_rig(make)
    if ending == "cancelled":
        rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    write(rig, exchange_id, "So the answer is ", "$x^2 + ")
    if flushed:
        tick(rig)
        assert rig.partials[-1][2] == "So the answer is "
    use_tool(rig, exchange_id, "Read")
    kept = "So the answer is $x^2 +"

    if ending == "error":
        rig.host.fire("on_turn_ended", Ctx(exchange_id), None, error_text)
        pump(rig.app, lambda: rig.thread.get(exchange_id).state == "error")
    elif ending in ("cancelled", "reconciled"):
        assert rig.turns.cancel() is True
        pump(rig.app, lambda: rig.turns.busy is False)
    else:
        rig.turns.shutdown()

    ex = rig.thread.get(exchange_id)
    assert ex.state == state
    assert [p.kind for p in ex.parts] == ["tool", "reply", "error"]
    reply, error = ex.parts[1], ex.parts[2]
    assert (reply.text, reply.partial, reply.note, reply.form, reply.shown_on, reply.agent) == (
        kept, False, STOPPED_NOTE, "long", "panel", "middleman")
    assert reply.data == {"incomplete": True} and error.text == error_text and STOPPED_NOTE == "Stopped before it finished."

    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "tool", "reply", "error"]
    stored_reply, stored_error = stored.entries[1], stored.entries[2]
    assert (stored_reply.text, stored_reply.form, stored_reply.shown_on) == (kept, "long", "panel")
    assert stored_reply.data["incomplete"] is True and stored_reply.data["note"] == STOPPED_NOTE
    assert stored_reply.data["outcome"] == stored_error.data["outcome"] == state
    assert stored_error.text == error_text and "incomplete" not in stored_error.data
    rebuilt = exchange_from_store(stored)
    assert rebuilt.state == state
    assert [(p.kind, p.text, p.note) for p in rebuilt.parts] == [(p.kind, p.text, p.note) for p in ex.parts]


@pytest.mark.medium
def test_no_partial_text_reaches_the_store_while_an_answer_streams(make):
    rig, exchange_id = stream_rig(make)
    write(rig, exchange_id, "A first sentence. ")
    tick(rig)
    use_tool(rig, exchange_id)
    write(rig, exchange_id, "And a second one.")
    tick(rig)
    assert rig.store.flush(10.0)
    assert kinds(rig.stored(exchange_id)) == ["prompt"]  # the prompt claimed its place; nothing else yet
    assert [(e[2], e[3]) for e in rig.store.entries if e[1] == exchange_id] == [("prompt", "middleman")]
    rig.answer(exchange_id, "x")
    assert [e.text for e in rig.stored(exchange_id).entries] == ["Read", "A first sentence. \n\nAnd a second one."]


@pytest.mark.medium
def test_events_for_an_unknown_exchange_add_no_text_and_no_tool_line(make):
    rig, exchange_id = stream_rig(make)
    rig.host.fire("on_text", Ctx("nobody"), "stray")
    rig.host.fire("on_tool", Ctx("nobody"), "Read")
    rig.host.fire("on_text", Ctx(exchange_id), "")
    rig.host.fire("on_text", Ctx(exchange_id), None)
    settle(rig.app, 0.03)
    assert rig.thread.get(exchange_id).parts == [] and timer_on(rig) is False


@pytest.mark.medium
def test_a_handoff_streams_keeps_its_text_after_a_cancel_and_writes_no_prompt_entry(make, tmp_path):
    from src.middleman.turns import STOPPED_NOTE

    rig = make(stream_interval_ms=NO_TICKS, engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    exchange_id = context.exchange_id
    ex = rig.thread.get(exchange_id)
    rig.start_session()
    before = len(rig.store.entries)
    hand_off(rig, context)
    rig.begin(exchange_id)
    assert ex.status == HANDOFF_STATUS_TEXT

    write(rig, exchange_id, "Suppose it were a/b. ")
    assert ex.status == HANDOFF_STATUS_TEXT  # a hand-off's status is the hand-off's, set by id
    use_tool(rig, exchange_id, "Read")
    assert ex.status == TOOL_STATUS_TEXT
    write(rig, exchange_id, "Then a^2 = 2b^2.")
    assert ex.status == HANDOFF_STATUS_TEXT
    tick(rig)
    assert rig.partials == [(exchange_id, "middleman", "Suppose it were a/b. \n\nThen a^2 = 2b^2.")]
    assert [(p.kind, p.agent, p.partial) for p in ex.parts] == [
        ("reply", "frontline", False), ("tool", "middleman", False), ("reply", "middleman", True)]

    rig.host.on_cancel = FakeHost.cancel_like_the_real_host
    assert rig.turns.cancel() is True
    pump(rig.app, lambda: rig.turns.busy is False)
    assert ex.state == "answered" and timer_on(rig) is False
    assert [(p.kind, p.agent, p.text, p.note) for p in ex.parts] == [
        ("reply", "frontline", SHORT, ""),
        ("tool", "middleman", "Read", ""),
        ("reply", "middleman", "Suppose it were a/b. \n\nThen a^2 = 2b^2.", STOPPED_NOTE),
        ("error", "middleman", HANDOFF_CANCELLED_TEXT, ""),
    ]
    added = rig.store.entries[before:]
    assert [(kind, agent) for _sid, _eid, kind, agent in added] == [
        ("tool", "middleman"), ("reply", "middleman"), ("error", "middleman")]  # no middle-man prompt entry
    assert rig.store.screenshots == []
    stored = rig.stored(exchange_id)
    assert stored.prompt.agent == "frontline"
    assert [(e.kind, e.agent) for e in stored.entries] == [
        ("reply", "frontline"), ("tool", "middleman"), ("reply", "middleman"), ("error", "middleman")]
    assert stored.entries[2].data["incomplete"] is True and stored.entries[2].data["outcome"] == "answered"
    rebuilt = exchange_from_store(stored)
    assert rebuilt.state == "answered"
    assert [(p.kind, p.agent) for p in rebuilt.parts] == [(p.kind, p.agent) for p in ex.parts]


@pytest.mark.medium
def test_a_handoff_that_finishes_replaces_its_partial_with_the_running_text(make, tmp_path):
    rig = make(stream_interval_ms=NO_TICKS, engine_config=_engine_dirs(tmp_path))
    context = frontline_turn(rig, capture=_shot(tmp_path))
    exchange_id = context.exchange_id
    rig.start_session()
    hand_off(rig, context)
    rig.begin(exchange_id)
    write(rig, exchange_id, "The long ", "form.")
    tick(rig)
    ex = rig.thread.get(exchange_id)
    assert (ex.parts[-1].kind, ex.parts[-1].partial) == ("reply", True)
    rig.answer(exchange_id, "form.")
    assert ex.state == "answered" and [(p.agent, p.partial) for p in ex.parts] == [
        ("frontline", False), ("middleman", False)]
    assert ex.parts[-1].text == "The long form." and ex.parts[-1].form == "long"


# ---- the real host and session against the fake CLIs --------------------------------------------------


def _run_real(tmp_path, app, engine, prompt, session_class):
    """The real controller, host and session against a fake CLI; returns (thread, store reading, deltas)."""
    repo = tmp_path / "work" / "repo"
    repo.mkdir(parents=True)
    config = MiddlemanConfig(
        enabled=True, engine=engine, read_roots=(str(repo),), idle_stop_sec=1800.0, turn_timeout_sec=30.0,
        workspace_dir=str(tmp_path / "mm" / "workspace"), streams_dir=str(tmp_path / "mm" / "streams"),
    )
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"),
                            workspace_dir=str(tmp_path / "captures"))

    def session_factory(engine_name, access, events):
        return session_class(engine_name, access, events, config=config, engine_config=engine_config)

    def host_factory(listener):
        return MiddlemanHost(listener, config=config, orchestration_config=OrchestrationConfig(target_repo=None),
                             engine_config=engine_config, session_factory=session_factory)

    history = replace(HISTORY_CONFIG, transcripts_dir=str(tmp_path / "transcripts"),
                      archive_dir=str(tmp_path / "archive"))
    store = conversation_store.ConversationStore(history, runs_root=tmp_path)
    store.start()
    conversations = Conversations()  # kept: the timeline thread is deleted with it
    thread = conversations.timeline()
    turns = MiddlemanTurns(thread, store, FakeOverlay(), FakePool(), config=config, history_config=history,
                           host_factory=host_factory, settle_ms=50, stream_interval_ms=5)
    deltas = []
    original = turns._h_text
    turns._h_text = lambda context, delta: (deltas.append(delta), original(context, delta))
    try:
        assert turns.submit(prompt) is True
        pump(app, lambda: thread.exchanges[-1].state not in ("queued", "running"), timeout=30)
        assert store.flush(10.0)
        stored = conversation_store.exchanges(timeline=True, runs_root=tmp_path)
        assert not turns._stream_timer.isActive()
        return thread, stored, deltas
    finally:
        turns.shutdown()
        store.stop()


@pytest.mark.medium
def test_the_real_host_and_claude_session_stream_text_a_tool_then_more_text_and_read_back_in_order(tmp_path, app):
    from test_middleman_session import FakeClaudeMiddleman

    thread, stored, deltas = _run_real(tmp_path, app, "claude", "TWO_MESSAGES please", FakeClaudeMiddleman)
    assert deltas == ["Let me ", "look.", "It says ", "hello."]  # each delta reached the controller once
    [ex] = thread.exchanges
    final = "Let me look.\n\nIt says hello."  # the engine's own result holds "Let me look. It says hello."
    assert ex.state == "answered"
    assert [(p.kind, p.agent, p.text, p.partial) for p in ex.parts] == [
        ("tool", "middleman", "Read", False), ("reply", "middleman", final, False)]
    [one] = stored
    assert kinds(one) == ["prompt", "tool", "reply"] and one.entries[-1].text == final
    rebuilt = exchange_from_store(one)
    assert rebuilt.state == "answered"
    assert [(p.kind, p.agent, p.text) for p in rebuilt.parts] == [(p.kind, p.agent, p.text) for p in ex.parts]


@pytest.mark.medium
def test_the_real_host_and_agy_session_stream_text_a_tool_then_more_text_and_read_back_in_order(tmp_path, app):
    from test_middleman_session import FakeAgyMiddleman

    thread, stored, deltas = _run_real(tmp_path, app, "agy", "Explain eigenvalues", FakeAgyMiddleman)
    assert deltas == ["Hello ", "from AGY, ", "done."]
    [ex] = thread.exchanges
    final = "Hello from AGY, \n\ndone."
    assert ex.state == "answered"
    assert [(p.kind, p.text) for p in ex.parts] == [("tool", "list_dir"), ("reply", final)]
    [one] = stored
    assert kinds(one) == ["prompt", "tool", "reply"] and one.entries[-1].text == final
    assert [(p.kind, p.text) for p in exchange_from_store(one).parts] == [(p.kind, p.text) for p in ex.parts]


@pytest.mark.medium
def test_text_after_a_tool_is_a_new_paragraph_even_when_its_first_delta_is_a_line_break(make):
    """S6: A text block after a tool call starts with a blank line separating it from previous text,
    even when the first delta after the tool is a line break (#063 MM4 S6)."""
    rig = make()
    rig.start_session()
    exchange_id = rig.submit("What does the config do?")
    rig.begin(exchange_id)
    rig.host.fire("on_text", Ctx(exchange_id), "Let me check the file.")
    rig.host.fire("on_tool", Ctx(exchange_id), "Read")
    rig.host.fire("on_text", Ctx(exchange_id), "\n")
    rig.host.fire("on_text", Ctx(exchange_id), "It sets the timeout.")
    rig.answer(exchange_id, "It sets the timeout.")
    [reply] = [p for p in rig.thread.get(exchange_id).parts if p.kind == "reply"]
    assert reply.text == "Let me check the file.\n\nIt sets the timeout.", repr(reply.text)


@pytest.mark.medium
def test_a_second_prompt_sent_during_startup_keeps_its_place_after_a_restart(make):
    """N1: Exchanges queued while the engine is starting claim their place in the store when
    the store session starts (#063 MM4 N1)."""
    rig = make()
    first = rig.submit("Explain eigenvalues at length")  # the engine is starting: no session yet
    second = rig.submit("And eigenvectors?")
    rig.start_session()
    rig.begin(first)

    # while the first answer is written, the user asks the frontline something quick
    time.sleep(0.01)
    quick = TurnContext(prompt="where is save", surface="capsule")
    rig.thread.add_prompt(quick, "claude", target="frontline")
    rig.thread.add_reply(quick, "Top left.", shown_on="card")
    quick.generation = 1
    rig.store.record_turn(
        TurnRecord(engine="claude", prompt=quick.prompt, reply="Top left.", display_text="Top left.",
                   submitted_at=quick.submitted_at, completed_at=time.time(), id=quick.exchange_id),
        quick,
    )

    rig.answer(first, "A long answer.")
    rig.begin(second)
    rig.answer(second, "Another answer.")

    live = [e.exchange_id for e in rig.thread.exchanges]
    assert live == [first, second, quick.exchange_id]
    after_restart = [e.exchange_id for e in rig.timeline()]
    assert after_restart == live, "after a restart the frontline exchange comes before the second prompt"


# ---- Look, pointing and the card (#063 MM5b) ----------------------------------------------------


@pytest.mark.medium
def test_look_notice_and_refused_look_notice_in_arrival_order_with_tools_and_notices(make, tmp_path):
    rig = make()
    exchange_id = rig.submit("inspect the window")
    rig.start_session()
    rig.begin(exchange_id)

    shot = tmp_path / "captures" / "look-1.jpg"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"jpeg")
    cap = ScreenCapture(path=str(shot), image_width=800, image_height=600, monitor_left=0, monitor_top=0,
                        monitor_width=800, monitor_height=600)

    rig.host.fire("on_notice", "Notice 1")
    rig.host.fire("on_tool", Ctx(exchange_id), "Read")
    rig.host.fire("on_look", Ctx(exchange_id), cap, None)
    # The engine's own tool line for look is ignored:
    rig.host.fire("on_tool", Ctx(exchange_id), "look")
    rig.host.fire("on_tool", Ctx(exchange_id), "mcp__shadow-cursor__look")
    rig.host.fire("on_look", Ctx(exchange_id), None, "Camera off")
    pump(rig.app, lambda: len(rig.thread.get(exchange_id).parts) == 4)

    rig.answer(exchange_id, "The window is open.")

    parts = rig.thread.get(exchange_id).parts
    assert [(p.kind, p.text) for p in parts] == [
        ("notice", "Notice 1"),
        ("tool", "Read"),
        ("notice", "Looked at the screen"),
        ("notice", "Didn't look at the screen: Camera off"),
        ("reply", "The window is open."),
    ]
    look_part = parts[2]
    assert look_part.data["tool"] == "look"
    assert look_part.data["width"] == 800 and look_part.data["height"] == 600
    refused_part = parts[3]
    assert refused_part.data == {"tool": "look", "refused": "Camera off"}

    # Store entries
    stored = rig.stored(exchange_id)
    assert kinds(stored) == ["prompt", "notice", "tool", "notice", "notice", "reply"]
    stored_look = stored.entries[2]
    assert stored_look.text == "Looked at the screen"
    assert stored_look.data["tool"] == "look"
    assert stored_look.data["width"] == 800 and stored_look.data["height"] == 600
    assert "screenshot" in stored_look.data
    assert os.path.isfile(stored_look.data["screenshot"])
    assert not shot.exists()  # Archived and moved out of original folder

    stored_refused = stored.entries[3]
    assert stored_refused.text == "Didn't look at the screen: Camera off"
    assert stored_refused.data == {"tool": "look", "refused": "Camera off"}


@pytest.mark.medium
def test_pointing_against_prompts_capture_and_overridden_by_look(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)

    # 1. Without look: points against prompt's capture
    shot1 = tmp_path / "captures" / "screen-prompt.jpg"
    shot1.parent.mkdir(parents=True, exist_ok=True)
    shot1.write_bytes(b"jpeg")
    cap1 = ScreenCapture(path=str(shot1), image_width=1000, image_height=1000, monitor_left=100, monitor_top=200,
                         monitor_width=1000, monitor_height=1000)

    ex1 = rig.submit("where is save", cap1)
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, "Click here. [POINT:500,500:save]")
    assert not cmd_q.empty()
    cmd1 = cmd_q.get_nowait()
    assert cmd1["action"] == "cursor"
    assert (cmd1["x"], cmd1["y"]) == (600, 700)

    # 2. With look: points against look capture
    shot2 = tmp_path / "captures" / "look-new.jpg"
    shot2.write_bytes(b"jpeg")
    cap2 = ScreenCapture(path=str(shot2), image_width=2000, image_height=2000, monitor_left=0, monitor_top=0,
                         monitor_width=2000, monitor_height=2000)

    ex2 = rig.submit("where is save now", cap1)
    rig.begin(ex2)
    rig.host.fire("on_look", Ctx(ex2), cap2, None)
    rig.answer(ex2, "Click here. [POINT:500,500:save]")
    cmd2 = cmd_q.get_nowait()
    assert (cmd2["x"], cmd2["y"]) == (500, 500)

    # 3. Refused look: does not change capture
    ex3 = rig.submit("where is save again", cap1)
    rig.begin(ex3)
    rig.host.fire("on_look", Ctx(ex3), None, "failed")
    rig.answer(ex3, "Click here. [POINT:500,500:save]")
    cmd3 = cmd_q.get_nowait()
    assert (cmd3["x"], cmd3["y"]) == (600, 700)


@pytest.mark.medium
def test_the_middlemans_overlay_commands_carry_the_middleman_owner(make, tmp_path):
    """#081 A1b: every command the middle-man queues for the overlay is stamped `middleman`."""
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    shot = tmp_path / "captures" / "screen-owner.jpg"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"jpeg")
    cap = ScreenCapture(path=str(shot), image_width=1000, image_height=1000, monitor_left=0, monitor_top=0,
                        monitor_width=1000, monitor_height=1000)

    ex = rig.submit("show me", cap)
    rig.start_session()
    rig.begin(ex)
    rig.answer(ex, "Here. [MARKER:100,100:a] [CAPTION:Open the File menu, then Save] [POINT:500,500:save]")
    sent = []
    while not cmd_q.empty():
        sent.append(cmd_q.get_nowait())
    assert [c["action"] for c in sent] == ["shapes", "caption", "cursor"]
    assert [c["owner"] for c in sent] == ["middleman"] * 3


@pytest.mark.medium
def test_pointing_uses_engines_coordinate_grid(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    cfg = MiddlemanConfig(
        enabled=True, engine="agy", read_roots=(),
        workspace_dir=str(tmp_path / "mm" / "workspace"), streams_dir=str(tmp_path / "mm" / "streams"),
    )
    rig = make(command_queue=cmd_q, config=cfg)

    shot = tmp_path / "captures" / "screen-grid.jpg"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"jpeg")
    cap = ScreenCapture(path=str(shot), image_width=2000, image_height=1000, monitor_left=0, monitor_top=0,
                        monitor_width=2000, monitor_height=1000)

    ex = rig.submit("show center", cap)
    rig.start_session(engine="agy")
    rig.begin(ex)
    rig.answer(ex, "At center. [POINT:500,500:mid]")
    cmd = cmd_q.get_nowait()
    assert (cmd["x"], cmd["y"]) == (1000, 500)


@pytest.mark.medium
def test_pointing_and_card_never_run_on_error_cancel_or_blank(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    cards = []
    rig = make(command_queue=cmd_q, show_card=cards.append)

    # 1. Error with text and tags: tags stripped from incomplete reply, no pointing, no card
    ex1 = rig.submit("test error")
    rig.start_session()
    rig.begin(ex1)
    rig.host.fire("on_text", Ctx(ex1), "Partial answer. [CARD:Never shown] [POINT:10,20:btn]")
    rig.host.live = []
    rig.host.fire("on_turn_ended", Ctx(ex1), None, "Fatal error")
    pump(rig.app, lambda: rig.thread.get(ex1).state == "error")

    assert cmd_q.empty()
    assert cards == []
    parts1 = rig.thread.get(ex1).parts
    assert len(parts1) == 2
    assert parts1[0].kind == "reply" and parts1[0].text == "Partial answer."
    assert parts1[1].kind == "error"

    # 2. Cancel: no pointing, no card
    ex2 = rig.submit("test cancel")
    rig.begin(ex2)
    rig.host.fire("on_text", Ctx(ex2), "Writing... [CARD:Skip] [POINT:10,20:btn]")
    rig.host.live = []
    rig.host.fire("on_turn_ended", Ctx(ex2), None, "Cancelled.")
    pump(rig.app, lambda: rig.thread.get(ex2).state == "cancelled")

    assert cmd_q.empty()
    assert cards == []
    parts2 = rig.thread.get(ex2).parts
    assert parts2[0].text == "Writing..."

    # 3. Blank / tags-only answer: ends in error, no pointing, no card
    ex3 = rig.submit("test blank")
    rig.begin(ex3)
    rig.answer(ex3, "[CARD:Only tag] [POINT:10,20:btn]")
    assert cmd_q.empty()
    assert cards == []
    assert rig.thread.get(ex3).state == "error"


@pytest.mark.medium
def test_card_tag_adds_short_part_before_long_part_and_calls_show_card(make):
    cards = []
    rig = make(show_card=cards.append)

    ex = rig.submit("explain concept")
    rig.start_session()
    rig.begin(ex)
    rig.answer(ex, "Here is the comprehensive explanation.\n\n[CARD:Key takeaway sentence.]")

    parts = rig.thread.get(ex).parts
    assert len(parts) == 2
    short_part, long_part = parts
    assert (short_part.kind, short_part.form, short_part.shown_on, short_part.text, short_part.agent) == (
        "reply", "short", "card", "Key takeaway sentence.", "middleman"
    )
    assert (long_part.kind, long_part.form, long_part.shown_on, long_part.text, long_part.agent) == (
        "reply", "long", "panel", "Here is the comprehensive explanation.", "middleman"
    )
    assert cards == ["Key takeaway sentence."]

    stored = rig.stored(ex)
    assert kinds(stored) == ["prompt", "reply", "reply"]
    stored_short, stored_long = stored.entries
    assert (stored_short.form, stored_short.shown_on, stored_short.text) == ("short", "card", "Key takeaway sentence.")
    assert (stored_long.form, stored_long.shown_on, stored_long.text) == (
        "long", "panel", "Here is the comprehensive explanation."
    )
    assert stored_long.data.get("tags") == "[CARD:Key takeaway sentence.]"


@pytest.mark.medium
def test_handoff_strips_tags_but_never_points_or_shows_card(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    cards = []
    rig = make(engine_config=_engine_dirs(tmp_path), command_queue=cmd_q, show_card=cards.append)

    context = frontline_turn(rig, capture=_shot(tmp_path))
    exchange_id = context.exchange_id
    assert rig.turns.submit_deeper(context, SHORT, capture=context.capture) is True
    pump(rig.app, lambda: len(rig.host.named("submit")) > 0)

    rig.start_session()
    rig.begin(exchange_id)

    look_shot = tmp_path / "captures" / "look-deeper.jpg"
    look_shot.write_bytes(b"jpeg")
    look_cap = ScreenCapture(path=str(look_shot), image_width=800, image_height=600, monitor_left=0, monitor_top=0,
                             monitor_width=800, monitor_height=600)
    rig.host.fire("on_look", Ctx(exchange_id), look_cap, None)

    rig.answer(exchange_id, "Full explanation.\n\n[CARD:Takeaway] [POINT:10,20:lbl]")

    assert cmd_q.empty()  # No pointing commands queued
    assert cards == []    # No card shown

    ex = rig.thread.get(exchange_id)
    assert ex.state == "answered"
    # Frontline short reply was part 0; then notice for look, then middleman long reply
    parts = ex.parts
    assert any(p.kind == "notice" and p.text == "Looked at the screen" for p in parts)
    mm_reply = [p for p in parts if p.kind == "reply" and p.agent == "middleman"][0]
    assert mm_reply.form == "long" and mm_reply.text == "Full explanation."
    assert mm_reply.data.get("tags") == "[CARD:Takeaway] [POINT:10,20:lbl]"

    # Look capture was archived
    assert not look_shot.exists()
    stored = rig.stored(exchange_id)
    stored_look = [e for e in stored.entries if e.kind == "notice" and e.data.get("tool") == "look"][0]
    assert "screenshot" in stored_look.data and os.path.isfile(stored_look.data["screenshot"])


@pytest.mark.medium
def test_every_look_capture_archived_on_every_ending_path(make, tmp_path):
    for outcome_case in ("normal", "error", "cancel", "shutdown"):
        rig = make()
        ex_id = rig.submit(f"test {outcome_case}")
        rig.start_session()
        rig.begin(ex_id)

        shot = tmp_path / f"look-{outcome_case}.jpg"
        shot.write_bytes(b"jpeg")
        cap = ScreenCapture(path=str(shot), image_width=500, image_height=500, monitor_left=0, monitor_top=0,
                            monitor_width=500, monitor_height=500)
        rig.host.fire("on_look", Ctx(ex_id), cap, None)
        pump(rig.app, lambda: len(rig.thread.get(ex_id).parts) == 1)

        if outcome_case == "normal":
            rig.answer(ex_id, "done")
        elif outcome_case == "error":
            rig.host.live = []
            rig.host.fire("on_turn_ended", Ctx(ex_id), None, "engine crash")
            pump(rig.app, lambda: rig.thread.get(ex_id).state == "error")
        elif outcome_case == "cancel":
            rig.turns.cancel()
            pump(rig.app, lambda: rig.turns.busy is False)
        elif outcome_case == "shutdown":
            rig.turns.shutdown()

        assert not shot.exists(), f"Capture was not archived on {outcome_case}"
        stored = rig.stored(ex_id)
        look_entry = [e for e in stored.entries if e.kind == "notice" and e.data.get("tool") == "look"][0]
        archived_path = look_entry.data.get("screenshot")
        assert archived_path and os.path.isfile(archived_path), f"Archived path missing on {outcome_case}"


@pytest.mark.medium
def test_stale_look_does_not_attach_to_running_exchange_and_archives_immediately(make, tmp_path):
    rig = make()
    ex1 = rig.submit("prompt 1")
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, "answer 1")

    shot2 = tmp_path / "shot2.jpg"
    shot2.write_bytes(b"shot2_data")
    cap2 = ScreenCapture(str(shot2), 1920, 1080, 0, 0, 1920, 1080)
    ex2 = rig.submit("prompt 2", capture=cap2)
    rig.begin(ex2)

    shot1 = tmp_path / "shot1.jpg"
    shot1.write_bytes(b"shot1_data")
    cap1 = ScreenCapture(str(shot1), 800, 600, 0, 0, 800, 600)
    rig.host.fire("on_look", Ctx(ex1), cap1, None)
    settle(rig.app, 0.05)

    ex2_obj = rig.turns._open.get(ex2)
    assert ex2_obj is not None
    assert ex2_obj.capture is cap2
    parts = rig.thread.get(ex2).parts
    assert not any(p.kind == "notice" and p.text == "Looked at the screen" for p in parts)
    assert len(rig.turns._waiting_notices) == 0
    assert not shot1.exists()


@pytest.mark.medium
def test_reply_with_leading_whitespace_preserves_raw_tags(make, tmp_path):
    rig = make()
    ex = rig.submit("where is save")
    rig.start_session()
    rig.begin(ex)
    rig.answer(ex, "\n\nClick the button. [POINT:10,20:btn]")
    settle(rig.app, 0.05)

    stored = rig.stored(ex)
    long_entries = [e for e in stored.entries if e.kind == "reply" and e.form == "long"]
    assert len(long_entries) == 1
    assert long_entries[0].data.get("tags") == "[POINT:10,20:btn]"


# ---- #063 MM10: Elevation proposal, approve, decline, staging, context budgeting --------------------


class FakeRunHost:
    def __init__(self, result=None):
        self.result = result if result is not None else {"started": True, "run_id": "run-99"}
        self.calls = []
        self.threads = []

    def hand_off(self, text, attachments=None):
        self.calls.append((text, attachments))
        self.threads.append(threading.get_ident())
        return self.result

    def elevation_target(self):
        return {"repo": "C:/fake/repo", "live_run_id": None}


@pytest.mark.medium
def test_elevation_proposal_creates_card_and_stages_files(make, tmp_path):
    shot = tmp_path / "shot.jpg"
    shot.write_bytes(b"image_bytes")
    cap = ScreenCapture(str(shot), 800, 600, 0, 0, 800, 600)
    elev_dir = tmp_path / "elevations"
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))
    rig = make(config=config)
    ex = rig.submit("Explain code", capture=cap)
    rig.start_session()
    rig.begin(ex)
    target = {"repo": "C:/fake/repo", "live_run_id": None}
    rig.host.fire("on_elevation", Ctx(ex), "Refactor parser", "Use PEG grammar", target)
    settle(rig.app, 0.05)

    thread_ex = rig.thread.get(ex)
    elev_parts = [p for p in thread_ex.parts if p.kind == "elevation"]
    assert len(elev_parts) == 1
    part = elev_parts[0]
    assert part.state == "pending"
    assert part.text == "Refactor parser"
    assert part.note == "Use PEG grammar"
    elev_id = part.data["elevation"]["id"]
    sends = part.data["elevation"]["sends"]
    assert sends.get("exchanges") == 1
    assert sends.get("screenshot") is True

    staged_folder = elev_dir / elev_id
    assert staged_folder.is_dir()
    conv_file = staged_folder / "conversation.md"
    assert conv_file.is_file()
    assert "User: Explain code" in conv_file.read_text(encoding="utf-8")
    shot_file = staged_folder / "screenshot.jpg"
    assert shot_file.is_file()
    assert shot_file.read_bytes() == b"image_bytes"

    # End turn and verify notice is written to store
    rig.answer(ex, "Here is the explanation.")
    settle(rig.app, 0.05)
    stored = rig.stored(ex)
    notice_entries = [e for e in stored.entries if e.kind == "notice" and "elevation" in (e.data or {})]
    assert len(notice_entries) == 1
    assert notice_entries[0].data["elevation"]["id"] == elev_id


@pytest.mark.medium
def test_conversation_file_budget_and_filters_to_this_session(make, tmp_path):
    elev_dir = tmp_path / "elevations"
    # Small budget to test truncation / dropping older exchanges
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir), elevation_context_chars=120)
    rig = make(config=config)

    # Session 1: E1
    ex1 = rig.submit("S1 prompt")
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, "S1 reply")
    settle(rig.app, 0.05)

    # Session 2: E2 and E3
    rig.start_session()
    ex2 = rig.submit("S2 prompt 2")
    rig.begin(ex2)
    rig.answer(ex2, "S2 reply 2")
    settle(rig.app, 0.05)

    ex3 = rig.submit("S2 prompt 3")
    rig.begin(ex3)
    # Stream partial text
    rig.host.fire("on_text", Ctx(ex3), "Streamed so far...")
    settle(rig.app, 0.05)

    target = {"repo": "C:/fake/repo", "live_run_id": None}
    rig.host.fire("on_elevation", Ctx(ex3), "Goal 3", "", target)
    settle(rig.app, 0.05)

    thread_ex = rig.thread.get(ex3)
    part = [p for p in thread_ex.parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]
    conv_file = elev_dir / elev_id / "conversation.md"
    assert conv_file.is_file()
    content = conv_file.read_text(encoding="utf-8")

    # E1 from Session 1 must NOT be in the conversation file
    assert "S1 prompt" not in content
    # E3 should be in content and reflect streamed text
    assert "S2 prompt 3" in content
    assert "Streamed so far..." in content
    # Total chars within budget
    assert len(content) <= 120


@pytest.mark.medium
def test_approve_elevation_calls_run_host_off_qt_thread_and_cleans_up(make, tmp_path):
    elev_dir = tmp_path / "elevations"
    run_host = FakeRunHost(result={"started": True, "run_id": "run-42"})
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))
    rig = make(config=config, run_host=run_host)

    ex = rig.submit("Fix the code")
    rig.start_session()
    rig.begin(ex)
    target = {"repo": "C:/fake/repo", "live_run_id": None}
    rig.host.fire("on_elevation", Ctx(ex), "Fix bug", "Detail note", target)
    settle(rig.app, 0.05)

    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]
    staged_folder = elev_dir / elev_id
    assert staged_folder.is_dir()

    qt_thread = threading.get_ident()
    rig.turns.approve_elevation(ex, elev_id)
    # Wait for hand-off thread to complete and signal to be delivered
    pump(rig.app, lambda: part.state == "approved", timeout=5.0)

    assert len(run_host.calls) == 1
    call_text, call_attachments = run_host.calls[0]
    assert "Fix bug" in call_text
    assert "Detail note" in call_text
    assert "The middle-man's conversation is attached." in call_text
    assert run_host.threads[0] != qt_thread
    assert part.state == "approved"
    assert part.result_text == "Handed to the orchestrator: run run-42."
    assert not staged_folder.exists()

    # Second approve does nothing
    rig.turns.approve_elevation(ex, elev_id)
    assert len(run_host.calls) == 1


@pytest.mark.medium
def test_approve_elevation_with_refused_handoff(make, tmp_path):
    elev_dir = tmp_path / "elevations"
    run_host = FakeRunHost(result={"refused": "worktree dirty"})
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))
    rig = make(config=config, run_host=run_host)

    ex = rig.submit("Fix the code")
    rig.start_session()
    rig.begin(ex)
    rig.host.fire("on_elevation", Ctx(ex), "Goal", "", {"repo": "C:/fake/repo", "live_run_id": None})
    settle(rig.app, 0.05)

    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]

    rig.turns.approve_elevation(ex, elev_id)
    pump(rig.app, lambda: part.state == "refused", timeout=5.0)
    assert part.state == "refused"
    assert part.result_text == "Not handed off: worktree dirty"
    assert part.data["elevation"]["state"] == "refused"
    assert not (elev_dir / elev_id).exists()


@pytest.mark.medium
def test_refused_handoff_records_approved_decision_and_tells_the_next_turn(make, tmp_path):
    run_host = FakeRunHost(result={"refused": "can't start a run in C:/tools/test: not a repository"})
    config = MiddlemanConfig(enabled=True, elevations_dir=str(tmp_path / "elevations"))
    rig = make(config=config, run_host=run_host)

    ex = rig.submit("Fix the code")
    rig.start_session()
    rig.begin(ex)
    rig.host.fire("on_elevation", Ctx(ex), "Fix bug", "", {"repo": "C:/tools/test", "live_run_id": None})
    settle(rig.app, 0.05)
    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]
    rig.answer(ex)

    rig.turns.approve_elevation(ex, elev_id)
    pump(rig.app, lambda: part.state == "refused", timeout=5.0)

    # the store still records that the user approved, with the result
    stored = rig.stored(ex)
    decision = [e for e in stored.entries if e.kind == "notice" and "elevation_decision" in (e.data or {})]
    assert len(decision) == 1
    assert decision[0].data["elevation_decision"]["decision"] == "approved"
    assert decision[0].data["elevation_decision"]["result"] == {
        "refused": "can't start a run in C:/tools/test: not a repository"
    }
    # and reads back as a refused card with the same line
    restored = [p for p in exchange_from_store(stored).parts if p.kind == "elevation"][0]
    assert restored.state == "refused"
    assert restored.result_text == "Not handed off: can't start a run in C:/tools/test: not a repository"

    # the next turn is told it couldn't be handed over
    rig.submit("What happened?")
    settle(rig.app, 0.05)
    prompt_sent = rig.host.named("submit")[-1][1][0]
    assert prompt_sent == (
        '(The user approved your proposal "Fix bug", but it couldn\'t be handed over: '
        "Not handed off: can't start a run in C:/tools/test: not a repository)\n\nWhat happened?"
    )


@pytest.mark.medium
def test_decline_elevation_cleans_folder_and_records_decision(make, tmp_path):
    elev_dir = tmp_path / "elevations"
    run_host = FakeRunHost()
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))
    rig = make(config=config, run_host=run_host)

    ex = rig.submit("Fix the code")
    rig.start_session()
    rig.begin(ex)
    rig.host.fire("on_elevation", Ctx(ex), "Declined goal", "", {"repo": "C:/fake/repo", "live_run_id": None})
    settle(rig.app, 0.05)

    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]
    staged_folder = elev_dir / elev_id
    assert staged_folder.is_dir()

    rig.turns.decline_elevation(ex, elev_id)
    settle(rig.app, 0.05)
    assert part.state == "declined"
    assert not staged_folder.exists()

    # Approve after decline does nothing
    rig.turns.approve_elevation(ex, elev_id)
    assert len(run_host.calls) == 0


@pytest.mark.medium
def test_decisions_prefixed_to_next_prompt_in_order_and_once(make, tmp_path):
    run_host = FakeRunHost(result={"started": True, "run_id": "r-1"})
    config = MiddlemanConfig(enabled=True, elevations_dir=str(tmp_path / "elevations"))
    rig = make(config=config, run_host=run_host)

    ex = rig.submit("Prompt 1")
    rig.start_session()
    rig.begin(ex)
    rig.host.fire("on_elevation", Ctx(ex), "Goal 1", "", {"repo": "C:/repo", "live_run_id": None})
    settle(rig.app, 0.05)
    part1 = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id1 = part1.data["elevation"]["id"]
    rig.answer(ex)

    # Second proposal in same session
    ex2 = rig.submit("Prompt 2")
    rig.begin(ex2)
    rig.host.fire("on_elevation", Ctx(ex2), "Goal 2", "", {"repo": "C:/repo", "live_run_id": None})
    settle(rig.app, 0.05)
    part2 = [p for p in rig.thread.get(ex2).parts if p.kind == "elevation"][0]
    elev_id2 = part2.data["elevation"]["id"]
    rig.answer(ex2)

    # Decide both before next prompt
    rig.turns.approve_elevation(ex, elev_id1)
    pump(rig.app, lambda: part1.state == "approved", timeout=5.0)
    rig.turns.decline_elevation(ex2, elev_id2)
    settle(rig.app, 0.05)

    # Next prompt: should have both decisions prefixed in order
    ex3 = rig.submit("User next question")
    settle(rig.app, 0.05)

    # Check prompt handed to host
    submits = rig.host.named("submit")
    last_submit = submits[-1]
    prompt_sent = last_submit[1][0]
    expected_line1 = '(The user approved your proposal "Goal 1": Handed to the orchestrator: run r-1.)'
    expected_line2 = '(The user declined your proposal "Goal 2".)'
    assert f"{expected_line1}\n{expected_line2}\n\nUser next question" == prompt_sent

    # User's thread shows only what user typed
    assert rig.thread.get(ex3).prompt == "User next question"

    # Store entry has elevation_notes in data
    rig.begin(ex3)
    rig.answer(ex3)
    settle(rig.app, 0.05)
    stored_ex3 = rig.stored(ex3)
    assert stored_ex3.prompt.text == "User next question"
    assert stored_ex3.prompt.data.get("elevation_notes") == [expected_line1, expected_line2]

    # Another prompt: no prefix
    ex4 = rig.submit("Follow up")
    settle(rig.app, 0.05)
    assert rig.host.named("submit")[-1][1][0] == "Follow up"


@pytest.mark.medium
def test_decision_after_exchange_ended_lands_under_exchange_id(make, tmp_path):
    run_host = FakeRunHost(result={"started": True, "run_id": "r-restart"})
    config = MiddlemanConfig(enabled=True, elevations_dir=str(tmp_path / "elevations"))
    rig = make(config=config, run_host=run_host)

    ex = rig.submit("Q")
    rig.start_session()
    rig.begin(ex)
    rig.host.fire("on_elevation", Ctx(ex), "Goal", "", {"repo": "C:/repo", "live_run_id": None})
    settle(rig.app, 0.05)
    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]

    # Exchange ends while card is still pending
    rig.answer(ex, "Answer.")
    settle(rig.app, 0.05)
    assert ex not in rig.turns._open

    # Now approve after exchange ended
    rig.turns.approve_elevation(ex, elev_id)
    pump(rig.app, lambda: part.state == "approved", timeout=5.0)

    # Decision notice written in store under same exchange id
    stored = rig.stored(ex)
    decision_entry = [e for e in stored.entries if e.kind == "notice" and "elevation_decision" in (e.data or {})]
    assert len(decision_entry) == 1
    assert decision_entry[0].data["elevation_decision"]["decision"] == "approved"

    # Reading back from store (restart) restores approved state
    restored = exchange_from_store(stored)
    restored_elev = [p for p in restored.parts if p.kind == "elevation"][0]
    assert restored_elev.state == "approved"
    assert restored_elev.result_text == "Handed to the orchestrator: run r-restart."


@pytest.mark.medium
def test_shutdown_cleans_pending_and_leaves_approving_and_startup_cleans_leftovers(make, tmp_path):
    elev_dir = tmp_path / "elevations"
    run_host = FakeRunHost()
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))

    rig = make(config=config, run_host=run_host)
    ex = rig.submit("Q")
    rig.start_session()
    rig.begin(ex)
    rig.host.fire("on_elevation", Ctx(ex), "Goal 1", "", {"repo": "C:/repo", "live_run_id": None})
    settle(rig.app, 0.05)
    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]
    folder1 = elev_dir / elev_id
    assert folder1.is_dir()

    # Another proposal that is set to approving
    folder2 = elev_dir / "elev-approving"
    folder2.mkdir(parents=True, exist_ok=True)
    rig.turns._elevations["elev-approving"] = _StagedElevation(
        elevation_id="elev-approving", exchange_id=ex, goal="Goal 2", notes="", repo="C:/repo",
        mode="start", live_run_id=None, folder=str(folder2), attachments=[], sends={}, staged_at=time.time(),
        _state="approving",
    )

    rig.turns.shutdown()
    assert not folder1.exists()  # pending cleaned up
    assert folder2.exists()      # approving remains

    # Next controller startup cleans up leftover folders
    rig2 = make(config=config, run_host=run_host)
    assert not folder2.exists()


@pytest.mark.medium
def test_approve_expired_card_does_nothing(make, tmp_path):
    run_host = FakeRunHost()
    rig = make(run_host=run_host)
    rig.turns.approve_elevation("ex-none", "elev-none")
    assert len(run_host.calls) == 0


def test_middleman_instructions_hold_elevation_paragraph_on_both_engines():
    from src.middleman.instructions import MIDDLEMAN_ELEVATION_PARAGRAPH, middleman_instructions
    for eng in ("claude", "agy"):
        assert MIDDLEMAN_ELEVATION_PARAGRAPH.strip() in middleman_instructions(eng)


def test_middleman_instructions_hold_artifacts_paragraph_on_both_engines():
    from src.middleman.instructions import MIDDLEMAN_ARTIFACTS_PARAGRAPH, middleman_instructions
    for eng in ("claude", "agy"):
        assert MIDDLEMAN_ARTIFACTS_PARAGRAPH.strip() in middleman_instructions(eng)


def test_middleman_instructions_hold_figures_paragraph_on_both_engines():
    from src.middleman.instructions import MIDDLEMAN_FIGURES_PARAGRAPH, middleman_instructions
    for eng in ("claude", "agy"):
        assert MIDDLEMAN_FIGURES_PARAGRAPH.strip() in middleman_instructions(eng)



@pytest.mark.medium
def test_artifact_created_becomes_artifact_part_and_persists_in_store(make):
    rig = make()
    ex = rig.submit("Write design doc")
    rig.start_session()
    rig.begin(ex)

    record = SimpleNamespace(
        artifact_id="art-test-1",
        title="Design Document",
        version=1,
        path="C:/artifacts/2026-10-08/design-document-art-test/v1.md",
    )
    rig.host.fire("on_artifact", Ctx(ex), record)
    settle(rig.app, 0.05)

    exchange = rig.thread.get(ex)
    art_parts = [p for p in exchange.parts if p.kind == "artifact"]
    assert len(art_parts) == 1
    assert art_parts[0].text == "Design Document"
    assert part_label(art_parts[0]) == "Document"

    # Reply and completion
    rig.answer(ex, "Here is your document.")
    settle(rig.app, 0.05)

    assert [p.kind for p in rig.thread.get(ex).parts] == ["artifact", "reply"]

    # Store persistence
    stored = rig.stored(ex)
    artifact_entries = [e for e in stored.entries if e.kind == "notice" and "artifact" in (e.data or {})]
    assert len(artifact_entries) == 1
    assert artifact_entries[0].data["artifact"]["title"] == "Design Document"
    assert artifact_entries[0].data["artifact"]["version"] == 1

    # Restoration from store
    restored = exchange_from_store(stored)
    restored_art = [p for p in restored.parts if p.kind == "artifact"]
    assert len(restored_art) == 1
    assert restored_art[0].text == "Design Document"
    assert [p.kind for p in restored.parts] == ["artifact", "reply"]


@pytest.mark.medium
def test_figure_created_becomes_figure_artifact_part_and_persists_in_store(make):
    rig = make()
    ex = rig.submit("Plot sine wave")
    rig.start_session()
    rig.begin(ex)

    record = SimpleNamespace(
        artifact_id="fig-test-1",
        title="Sine Wave",
        version=1,
        kind="figure",
        path="C:/artifacts/2026-10-09/sine-wave-fig-test/v1.png",
    )
    rig.host.fire("on_artifact", Ctx(ex), record)
    settle(rig.app, 0.05)

    exchange = rig.thread.get(ex)
    art_parts = [p for p in exchange.parts if p.kind == "artifact"]
    assert len(art_parts) == 1
    assert art_parts[0].text == "Sine Wave"
    assert part_label(art_parts[0]) == "Figure"

    # Reply and completion
    rig.answer(ex, "Here is your plot.")
    settle(rig.app, 0.05)

    # Notice text in store
    stored = rig.stored(ex)
    fig_entries = [e for e in stored.entries if e.kind == "notice" and "artifact" in (e.data or {})]
    assert len(fig_entries) == 1
    assert fig_entries[0].text == "Figure: Sine Wave v1"
    assert fig_entries[0].data["artifact"]["kind"] == "figure"




@pytest.mark.medium
def test_elevation_proposal_with_artifacts_stages_copies_and_formats_sends(make, tmp_path):
    elev_dir = tmp_path / "elevations"
    art_file = tmp_path / "original_v1.md"
    art_file.write_text("# Quadratic Formula\n\nax^2+bx+c=0", encoding="utf-8")
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))
    rig = make(config=config)
    ex = rig.submit("Help derive formula")
    rig.start_session()
    rig.begin(ex)

    target = {"repo": "C:/fake/repo", "live_run_id": None}
    rec = SimpleNamespace(
        artifact_id="art-elev-1",
        title="Quadratic Formula",
        version=1,
        path=str(art_file),
    )
    rig.host.fire("on_elevation", Ctx(ex), "Derive formula", "Notes here", target, None, [rec])
    settle(rig.app, 0.05)

    thread_ex = rig.thread.get(ex)
    elev_parts = [p for p in thread_ex.parts if p.kind == "elevation"]
    assert len(elev_parts) == 1
    part = elev_parts[0]
    elev_id = part.data["elevation"]["id"]
    sends = part.data["elevation"]["sends"]

    assert "artifacts" in sends
    assert len(sends["artifacts"]) == 1
    assert sends["artifacts"][0]["title"] == "Quadratic Formula"

    folder = elev_dir / elev_id
    assert folder.is_dir()
    staged_copy = folder / "quadratic-formula-v1.md"
    assert staged_copy.is_file()
    assert staged_copy.read_text(encoding="utf-8") == "# Quadratic Formula\n\nax^2+bx+c=0"


@pytest.mark.medium
def test_approve_elevation_with_artifacts_passes_attachments_and_formats_prompt(make, tmp_path):
    elev_dir = tmp_path / "elevations"
    art_file = tmp_path / "original_v1.md"
    art_file.write_text("Artifact content", encoding="utf-8")
    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))
    run_host = FakeRunHost()
    rig = make(config=config, run_host=run_host)
    ex = rig.submit("Elevation with doc")
    rig.start_session()
    rig.begin(ex)

    target = {"repo": "C:/fake/repo", "live_run_id": None}
    rec = SimpleNamespace(
        artifact_id="art-elev-1",
        title="Doc Title",
        version=1,
        path=str(art_file),
    )
    rig.host.fire("on_elevation", Ctx(ex), "Goal with doc", "", target, None, [rec])
    settle(rig.app, 0.05)

    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_id = part.data["elevation"]["id"]

    rig.turns.approve_elevation(ex, elev_id)
    deadline = time.time() + 2.0
    while len(run_host.calls) == 0 and time.time() < deadline:
        settle(rig.app, 0.05)

    assert len(run_host.calls) == 1
    text, attachments = run_host.calls[0]
    assert "Doc Title" in text or "Goal with doc" in text
    assert "attached" in text
    assert any(a.endswith("conversation.md") for a in attachments)
    assert any(a.endswith("doc-title-v1.md") for a in attachments)


@pytest.mark.medium
def test_open_artifact_runs_off_qt_thread_and_reports_failure(make, tmp_path, monkeypatch):
    from src.middleman.artifacts import ArtifactStore
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path)
    store.create("Notes", "Content here", exchange_id="ex-1", session_id="s1")
    rec = store.list()[0]

    rig = make()
    rig.turns._artifacts = store

    threads_seen = []
    def fake_open(preview_path, **kwargs):
        threads_seen.append(threading.current_thread().name)
        return {"status": "failed", "path": str(preview_path), "reason": "QuickLook crashed"}

    monkeypatch.setattr("src.middleman.turns.open_artifact", fake_open)

    ex = rig.submit("Open test")
    rig.start_session()
    rig.begin(ex)

    rig.turns.open_artifact(ex, rec.artifact_id, 1)
    deadline = time.time() + 2.0
    while not threads_seen and time.time() < deadline:
        settle(rig.app, 0.05)

    settle(rig.app, 0.1)
    assert len(threads_seen) == 1
    assert threads_seen[0] == "ShadowCursorMiddlemanOpenArtifact"

    thread_ex = rig.thread.get(ex)
    notices = [p for p in thread_ex.parts if p.kind == "notice"]
    assert any("Couldn't open Notes: QuickLook crashed" in p.text for p in notices)


@pytest.mark.medium
def test_save_artifact_runs_off_qt_thread_copies_source_and_reports_result(make, tmp_path):
    from src.middleman.artifacts import ArtifactStore
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path)
    store.create("Notes", "Source markdown content", exchange_id="ex-1", session_id="s1")
    rec = store.list()[0]

    rig = make()
    rig.turns._artifacts = store

    ex = rig.submit("Save test")
    rig.start_session()
    rig.begin(ex)

    dest_file = tmp_path / "saved_notes.md"
    rig.turns.save_artifact(ex, rec.artifact_id, 1, str(dest_file))

    deadline = time.time() + 2.0
    while not dest_file.exists() and time.time() < deadline:
        settle(rig.app, 0.05)

    settle(rig.app, 0.1)
    assert dest_file.is_file()
    assert dest_file.read_text(encoding="utf-8") == "Source markdown content"

    thread_ex = rig.thread.get(ex)
    notices = [p for p in thread_ex.parts if p.kind == "notice"]
    assert any(f"Saved Notes v1 to {dest_file}" in p.text for p in notices)


@pytest.mark.medium
def test_open_artifact_for_figure_opens_png_directly_without_preview(make, tmp_path, monkeypatch):
    """Opening a figure artifact runs on the version's PNG directly with no preview copy (#063 MM12)."""
    from src.middleman.artifacts import ArtifactStore

    def _fake_draw(spec, png_p, thumb_p):
        with open(png_p, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake-png")
        with open(thumb_p, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake-thumb")
        return {"ok": True}

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rec = store.create_figure(
        "Loss Curve",
        {"x": {"min": -10, "max": 10}, "functions": [{"expr": "sin(x)"}]},
        exchange_id="ex-1",
        session_id="s1",
        _drawer=_fake_draw,
    )

    rig = make()
    rig.turns._artifacts = store

    preview_called = []
    original_write_preview = store.write_preview
    def fail_write_preview(*args, **kwargs):
        preview_called.append(True)
        return original_write_preview(*args, **kwargs)
    monkeypatch.setattr(store, "write_preview", fail_write_preview)

    paths_opened = []
    def fake_open(target_path, **kwargs):
        paths_opened.append(str(target_path))
        return {"status": "default_app", "path": str(target_path)}
    monkeypatch.setattr("src.middleman.turns.open_artifact", fake_open)

    ex = rig.submit("Open figure test")
    rig.start_session()
    rig.begin(ex)

    rig.turns.open_artifact(ex, rec.artifact_id, 1)
    deadline = time.time() + 2.0
    while not paths_opened and time.time() < deadline:
        settle(rig.app, 0.05)

    settle(rig.app, 0.1)
    assert len(paths_opened) == 1
    assert paths_opened[0] == rec.path
    assert rec.path.endswith(".png")
    assert not preview_called  # No preview copy written for figure


@pytest.mark.medium
def test_elevation_stages_figure_png_and_counts_in_sends(make, tmp_path):
    """An elevation naming a figure stages its PNG as <slug>-v<N>.png and counts figure in sends (#063 MM12)."""
    from src.middleman.artifacts import ArtifactStore
    from src.hud import format_elevation_sends

    def _fake_draw(spec, png_p, thumb_p):
        with open(png_p, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake-figure-png")
        with open(thumb_p, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake-thumb-png")
        return {"ok": True}

    art_dir = tmp_path / "artifacts"
    elev_dir = tmp_path / "elevations"
    store = ArtifactStore(art_dir, runs_root=tmp_path)
    fig_rec = store.create_figure(
        "Phase Portrait",
        {"x": {"min": -5, "max": 5}, "functions": [{"expr": "cos(x)"}]},
        exchange_id="ex-1",
        session_id="s1",
        _drawer=_fake_draw,
    )

    config = MiddlemanConfig(enabled=True, elevations_dir=str(elev_dir))
    run_host = FakeRunHost()
    rig = make(config=config, run_host=run_host)
    ex = rig.submit("Elevation with figure")
    rig.start_session()
    rig.begin(ex)

    target = {"repo": "C:/fake/repo", "live_run_id": None}
    rig.host.fire("on_elevation", Ctx(ex), "Goal with figure", "", target, None, [fig_rec])
    settle(rig.app, 0.05)

    part = [p for p in rig.thread.get(ex).parts if p.kind == "elevation"][0]
    elev_data = part.data["elevation"]
    elev_id = elev_data["id"]

    # Verify sends structure and formatting
    sends = elev_data["sends"]
    assert "artifacts" in sends
    assert len(sends["artifacts"]) == 1
    assert sends["artifacts"][0]["title"] == "Phase Portrait"
    assert sends["artifacts"][0]["kind"] == "figure"
    assert sends["artifacts"][0]["path"].endswith(".png")

    sends_text = format_elevation_sends(sends)
    assert "1 figure: Phase Portrait" in sends_text

    # Approve and check attachments sent to run host
    rig.turns.approve_elevation(ex, elev_id)
    deadline = time.time() + 2.0
    while len(run_host.calls) == 0 and time.time() < deadline:
        settle(rig.app, 0.05)

    assert len(run_host.calls) == 1
    text, attachments = run_host.calls[0]
    assert any(a.endswith("conversation.md") for a in attachments)
    assert any(a.endswith("phase-portrait-v1.png") for a in attachments)


# ---- #070 Phase B fix round 3 (H1, H3): tags drawn on latest screenshot --------------------------

def _cap_helper(tmp_path, name, size, left, top):
    path = tmp_path / "captures" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"jpeg")
    return ScreenCapture(path=str(path), image_width=size, image_height=size, monitor_left=left, monitor_top=top,
                         monitor_width=size, monitor_height=size)


def _cursor_helper(cmd_q):
    found = []
    while not cmd_q.empty():
        cmd = cmd_q.get_nowait()
        if cmd.get("action") == "cursor":
            found.append((cmd["x"], cmd["y"]))
    return found


@pytest.mark.medium
def test_question_without_screenshot_draws_on_previous_questions_screenshot(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex1 = rig.submit("where is save", _cap_helper(tmp_path, "q1.jpg", 1000, 100, 200))
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, "Here. [POINT:500,500:save]")
    assert _cursor_helper(cmd_q) == [(600, 700)]

    ex2 = rig.submit("and now?", None)
    rig.begin(ex2)
    rig.answer(ex2, "Still here. [POINT:500,500:save]")
    assert _cursor_helper(cmd_q) == [(600, 700)]


@pytest.mark.medium
def test_draws_on_latest_look_of_earlier_question(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex1 = rig.submit("what's on screen", None)
    rig.start_session()
    rig.begin(ex1)
    rig.host.fire("on_look", Ctx(ex1), _cap_helper(tmp_path, "look1.jpg", 2000, 0, 0), None)
    rig.answer(ex1, "A window.")
    _cursor_helper(cmd_q)

    ex2 = rig.submit("point at it", None)
    rig.begin(ex2)
    rig.answer(ex2, "There. [POINT:500,500:it]")
    assert _cursor_helper(cmd_q) == [(500, 500)]


@pytest.mark.medium
def test_newer_screenshot_wins(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex1 = rig.submit("one", _cap_helper(tmp_path, "q1.jpg", 1000, 100, 200))
    rig.start_session()
    rig.begin(ex1)
    rig.host.fire("on_look", Ctx(ex1), _cap_helper(tmp_path, "look1.jpg", 2000, 0, 0), None)
    rig.answer(ex1, "ok")
    ex2 = rig.submit("two", None)
    rig.begin(ex2)
    rig.answer(ex2, "There. [POINT:500,500:it]")
    assert _cursor_helper(cmd_q) == [(500, 500)]


@pytest.mark.medium
def test_refused_look_keeps_previous_frame(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex1 = rig.submit("one", _cap_helper(tmp_path, "q1.jpg", 1000, 100, 200))
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, "ok")
    ex2 = rig.submit("two", None)
    rig.begin(ex2)
    rig.host.fire("on_look", Ctx(ex2), None, "failed")
    rig.answer(ex2, "There. [POINT:500,500:it]")
    assert _cursor_helper(cmd_q) == [(600, 700)]


@pytest.mark.medium
def test_question_with_own_screenshot_wins(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex1 = rig.submit("one", _cap_helper(tmp_path, "q1.jpg", 2000, 0, 0))
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, "ok")
    ex2 = rig.submit("two", _cap_helper(tmp_path, "q2.jpg", 1000, 100, 200))
    rig.begin(ex2)
    rig.answer(ex2, "There. [POINT:500,500:it]")
    assert _cursor_helper(cmd_q) == [(600, 700)]


@pytest.mark.medium
def test_no_screenshot_at_all_draws_nothing_and_notices(make, tmp_path):
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex1 = rig.submit("where is save", None)
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, "Here. [POINT:500,500:save]")
    assert _cursor_helper(cmd_q) == []
    texts = [e.text for e in rig.stored(ex1).entries if e.kind == "notice"]
    assert any("Not pointed" in t for t in texts), f"notices in store: {texts}"
    thread_texts = [p.text for p in rig.thread.get(ex1).parts if p.kind == "notice"]
    assert any("Not pointed" in t for t in thread_texts), f"notices in thread: {thread_texts}"


@pytest.mark.medium
def test_arrow_only_answer_without_screenshot_draws_nothing_and_notices(make):
    """#068 P3 fix round F2: an arrow without a screenshot adds the notice and queues no shapes command."""
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex = rig.submit("where is save", None)
    rig.start_session()
    rig.begin(ex)
    rig.answer(ex, 'Here. [ARROW from=100,200 to=300,400 label="save"]')
    sent = []
    while not cmd_q.empty():
        sent.append(cmd_q.get_nowait())
    assert not any(c.get("action") == "shapes" for c in sent)
    assert len(sent) == 0
    texts = [e.text for e in rig.stored(ex).entries if e.kind == "notice"]
    assert any("Not pointed" in t for t in texts), f"notices in store: {texts}"
    thread_texts = [p.text for p in rig.thread.get(ex).parts if p.kind == "notice"]
    assert any("Not pointed" in t for t in thread_texts), f"notices in thread: {thread_texts}"


@pytest.mark.medium
def test_path_only_answer_without_screenshot_draws_nothing_and_notices(make):
    """#068 P3 fix round F2: a path without a screenshot adds the notice and queues no shapes command."""
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex = rig.submit("where is save", None)
    rig.start_session()
    rig.begin(ex)
    rig.answer(ex, 'Here. [PATH points=100,200;300,400 label="save"]')
    sent = []
    while not cmd_q.empty():
        sent.append(cmd_q.get_nowait())
    assert not any(c.get("action") == "shapes" for c in sent)
    assert len(sent) == 0
    texts = [e.text for e in rig.stored(ex).entries if e.kind == "notice"]
    assert any("Not pointed" in t for t in texts), f"notices in store: {texts}"
    thread_texts = [p.text for p in rig.thread.get(ex).parts if p.kind == "notice"]
    assert any("Not pointed" in t for t in thread_texts), f"notices in thread: {thread_texts}"







@pytest.mark.medium
def test_the_middlemans_drawings_are_one_owned_shapes_command_per_lifetime(make, tmp_path):
    """#082 P2: markers, highlights and notes from a middle-man reply are shapes commands stamped `middleman`."""
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    shot = tmp_path / "captures" / "screen-shapes.jpg"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"jpeg")
    cap = ScreenCapture(path=str(shot), image_width=1000, image_height=1000, monitor_left=0, monitor_top=0,
                        monitor_width=1000, monitor_height=1000)

    ex = rig.submit("show me", cap)
    rig.start_session()
    rig.begin(ex)
    rig.answer(ex, 'Here. [MARKER:100,100:a] [NOTE at=200,300 text="Open ] this" for=40] '
                   '[HIGHLIGHT box=0,0,50,60 label="box"] [POINT:500,500:save]')
    sent = []
    while not cmd_q.empty():
        sent.append(cmd_q.get_nowait())
    assert [c["action"] for c in sent] == ["shapes", "shapes", "cursor"]
    assert [c["owner"] for c in sent] == ["middleman"] * 3
    assert [s["kind"] for s in sent[0]["shapes"]] == ["marker", "highlight"] and sent[0]["clear_existing"] is True
    assert sent[1]["shapes"][0]["text"] == "Open ] this" and sent[1]["duration"] == 40


@pytest.mark.medium
def test_a_note_only_reply_without_a_screenshot_draws_nothing_and_notices(make, tmp_path):
    """#082 P2 review S3: a [NOTE] needs a screenshot like a marker, so its absence gets the same notice."""
    import queue
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    ex1 = rig.submit("note it", None)
    rig.start_session()
    rig.begin(ex1)
    rig.answer(ex1, 'Here. [NOTE at=500,500 text="look"]')
    assert cmd_q.empty()
    texts = [e.text for e in rig.stored(ex1).entries if e.kind == "notice"]
    assert any("Not pointed" in t for t in texts), f"notices in store: {texts}"



@pytest.mark.medium
def test_an_arrow_in_middleman_answer_produces_a_shapes_command(make, tmp_path):
    """#068 P3: an arrow tag produces a shapes command with draw-on in the middle-man pipeline."""
    import queue
    from src.pointing import ScreenCapture
    cmd_q = queue.Queue()
    rig = make(command_queue=cmd_q)
    cap = ScreenCapture(path=str(tmp_path / "shot.png"), image_width=1000, image_height=1000,
                        monitor_left=0, monitor_top=0,
                        monitor_width=1000, monitor_height=1000)
    ex = rig.submit("show me", cap)
    rig.start_session()
    rig.begin(ex)
    rig.answer(ex, 'Follow this. [ARROW from=100,200 to=300,400 label="leads"]')
    sent = []
    while not cmd_q.empty():
        sent.append(cmd_q.get_nowait())
    assert [c["action"] for c in sent] == ["shapes"]
    assert sent[0]["owner"] == "middleman"
    assert sent[0]["clear_existing"] is True
    assert sent[0]["shapes"] == [{"kind": "arrow", "from": [100, 200], "to": [300, 400], "label": "leads"}]
    assert sent[0].get("effects") == [{"type": "draw_on"}]
