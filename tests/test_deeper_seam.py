"""
#063 MM9: the seam the phase's unit tests don't cross. The real PromptBarWindow, HudWindow,
MiddlemanTurns, MiddlemanHost (over the fake sessions of tests/test_middleman_host.py), the timeline
Thread and a real ConversationStore, wired the way src/main.py wires them, with a [DEEPER] hand-off
driven through every way it can end.

For each ending: one exchange live and after a restart (rebuilt from the store), the frontline's
prompt and short answer first and the middle-man's one closing part after, the state `answered`,
the target and the engine still the frontline's, no screenshot copy left behind, and the HUD woken
once when the middle-man's part lands (never for a capsule exchange without a hand-off).

No CLI is run, no window takes focus (the Win32 foreground calls are faked), and nothing is written
under the real %LOCALAPPDATA%\\ShadowCursor.
Run: python -m pytest -q tests/test_deeper_seam.py
"""
# QT_QPA_PLATFORM: offscreen-safe (measured 2026-12-23, 21/21 passed; #151).

from __future__ import annotations

import os
import queue
import sys
import tempfile
import threading
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
import win32gui
from PyQt6.QtCore import QRect, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import src.hud as hud_module
import src.prompt_bar as prompt_bar_module
from src import conversation_store
from src.cli_session import EnginePool
from src.config import (
    ENGINE_CONFIG, HISTORY_CONFIG, HudConfig, MiddlemanConfig, OrchestrationConfig,
)
from src.conversation import Conversations, exchange_from_store
from src.hud import HudWindow, format_part_header
from src.hud_presence import HudPresence
from src.middleman.access import ReadAccess
from src.middleman.host import MiddlemanHost
from src.middleman.turns import HANDOFF_STATUS_TEXT, MiddlemanTurns
from src.orchestration import ledger
from src.pointing import ScreenCapture
from src.prompt_bar import DEEPER_HUD_NOTE, PromptBarWindow
from src.transcript import TranscriptRecorder
from src.zorder import WindowStack

from test_middleman_host import FakeClock, FakeSession, FakeTimers  # the project's fakes

pytestmark = pytest.mark.medium

QUESTION = "Why is the square root of 2 irrational?"
SHORT = "Because no fraction squares to 2."
TAGGED = SHORT + " [POINT:none] [DEEPER]"
LONG = "Suppose it were a/b in lowest terms. Then a*a = 2*b*b, so a is even..."
FAILED = "The longer answer failed: "
CANCELLED = "The longer answer was cancelled."
NO_ANSWER = "The middle-man gave no answer."


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def pump(app, condition, timeout=10.0, what="a condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.003)
    raise AssertionError(f"timed out waiting for {what}")


def settle(app, seconds=0.05):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.003)


def on_thread(fn, *args):
    """Calls `fn` from a thread of its own, the way a session's reader thread reports."""
    thread = threading.Thread(target=fn, args=args)
    thread.start()
    thread.join()


class FakeOverlay:
    def __init__(self):
        self.states = []

    def set_cursor_state(self, state, elapsed=None, badge_text=None):
        self.states.append(state)


class FakeScreen:
    def availableGeometry(self):  # noqa: N802
        return QRect(0, 0, 1920, 1080)

    def geometry(self):
        return QRect(0, 0, 1920, 1080)


class World:
    """The whole seam. `ask_capsule` and `ask_hud_frontline` start a frontline turn, `answer` delivers
    the engine's reply to the prompt bar, `mm_*` drive the middle-man's fake session."""

    def __init__(self, app, root, monkeypatch, *, auto=True, mm_engine="claude", show_hud=True):
        self.app = app
        self.dir = tempfile.mkdtemp(dir=root)
        self.runs = os.path.join(self.dir, "runs")
        os.makedirs(self.runs)
        self.captures = 0
        self.history = replace(
            HISTORY_CONFIG, transcripts_dir=os.path.join(self.dir, "transcripts"),
            archive_dir=os.path.join(self.dir, "archive"), record_transcript=True)
        self.engine_config = replace(
            ENGINE_CONFIG, workspace_dir=os.path.join(self.dir, "ws", "agy"),
            claude_workspace_dir=os.path.join(self.dir, "ws", "claude"),
            hermes_workspace_dir=os.path.join(self.dir, "ws", "hermes"))
        # where the prompt bar's own capture_for_engine writes, and what it sweeps
        monkeypatch.setattr(prompt_bar_module, "ENGINE_CONFIG", self.engine_config)
        monkeypatch.setattr(prompt_bar_module, "HISTORY_CONFIG", self.history)
        monkeypatch.setattr(prompt_bar_module, "capture_cursor_monitor_to_file", self._capture_to_file)

        self.store = conversation_store.ConversationStore(self.history, runs_root=self.runs)
        self.store.start()
        self.convs = Conversations(runs_root=self.runs, run_async=False)
        self.timeline = self.convs.timeline()
        self.pool = EnginePool()
        self.sent = []
        self.pool.send_prompt = self.sent.append  # no CLI: the tests deliver the engine's signals
        self.overlay = FakeOverlay()
        self.stack = WindowStack(apply=lambda plan: None)
        self.bar = PromptBarWindow(
            self.pool, queue.Queue(), recorder=TranscriptRecorder(self.history, store=self.store),
            stack=self.stack, overlay=self.overlay, conversations=self.convs,
            allow_deeper=True, auto_deeper=auto)
        self.card = self.bar.response_card

        self.mm_config = MiddlemanConfig(
            enabled=True, engine=mm_engine, read_roots=(), idle_stop_sec=100.0,
            workspace_dir=os.path.join(self.dir, "mm", "workspace"),
            streams_dir=os.path.join(self.dir, "mm", "streams"))
        self.sessions = []
        self._readied = 0
        self.clock = FakeClock()
        self.timers = FakeTimers()
        self.fail_factory = None
        self.turns = MiddlemanTurns(
            self.timeline, self.store, self.overlay, self.pool, config=self.mm_config,
            history_config=self.history, engine_config=self.engine_config,
            host_factory=self._host_factory, settle_ms=30, join_timeout_sec=5.0)

        cfg = HudConfig(roll_duration_ms=0, fade_duration_ms=0, state_path=os.path.join(self.dir, "hud.json"))
        self.presence = HudPresence(cfg)
        self.hud = HudWindow(
            self.pool, self.timeline, prompt_bar=self.bar, stack=self.stack, overlay=self.overlay,
            config=cfg, presence=self.presence, state_path=os.path.join(self.dir, "hud.json"),
            screens=[FakeScreen()], turns=self.turns, middleman_config=self.mm_config)
        self.hud.activateWindow = lambda: None  # never take the real desktop's focus
        self.bar.activateWindow = lambda: None
        self.wakes = []
        real_wake = self.presence.answer_arrived

        def answer_arrived():
            self.wakes.append(self.snapshot_last())
            return real_wake()

        self.presence.answer_arrived = answer_arrived
        self.bar.set_hud(self.hud)
        self.bar.set_middleman_turns(self.turns)
        if show_hud:  # a woken HUD is only counted while it is open
            self.hud.show()
            settle(app, 0.02)

    # ---- the middle-man's host, real, over fake sessions ---------------------------------------

    def check_unlocked(self, what):  # FakeSession's owner
        pass

    def _session_factory(self, engine, access, events):
        if self.fail_factory is not None:
            raise self.fail_factory
        session = FakeSession(engine, access, events, self)
        self.sessions.append(session)
        return session

    def _host_factory(self, listener):
        return MiddlemanHost(
            listener, config=self.mm_config, orchestration_config=OrchestrationConfig(target_repo=None),
            engine_config=self.engine_config, session_factory=self._session_factory,
            access_builder=lambda config, orch: ReadAccess(roots=("C:/work/repo",)),
            clock=self.clock, timer_factory=self.timers.create)

    @property
    def session(self):
        return self.sessions[-1]

    def mm_session_ready(self):
        pump(self.app, lambda: len(self.sessions) > self._readied and self.sessions[-1].started,
             what="a middle-man session")
        self._readied = len(self.sessions)
        on_thread(self.session.events.on_started)
        settle(self.app, 0.015)

    def mm_running(self, exchange_id):
        pump(self.app, lambda: any(getattr(c, "exchange_id", None) == exchange_id for c in self.session.submitted),
             what=f"the middle-man's session to be given {exchange_id}")
        settle(self.app, 0.015)

    def mm_end(self, text=LONG, error=None):
        on_thread(self.session.events.on_turn_ended, text, error)
        settle(self.app, 0.05)

    def mm_idle(self):
        pump(self.app, lambda: not self.turns.busy, what="the middle-man to be idle")
        settle(self.app, 0.015)

    # ---- the frontline's turn, through the prompt bar's own handlers --------------------------

    def _capture_to_file(self, out_dir, **_kwargs):
        self.captures += 1
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"screen-{1700000000000 + self.captures}.jpg")
        with open(path, "wb") as f:
            f.write(b"jpeg-bytes-%d" % self.captures)
        return ScreenCapture(path, 1280, 800, 0, 0, 1920, 1200)

    def ask_capsule(self, prompt=QUESTION, engine="claude"):
        self.pool.active_engine_key = engine
        self.bar.show_bar()
        self.bar.input_box.setText(prompt)
        self.bar.submit_prompt()
        context = self.sent[-1]
        self.bar._on_turn_started(engine, context)
        return context

    def ask_hud_frontline(self, prompt=QUESTION, engine="claude"):
        self.pool.active_engine_key = engine
        self.hud.set_target("frontline")
        self.hud.summon()
        self.hud.input_box.setText(prompt)
        assert self.hud.submit() is True
        context = self.sent[-1]
        self.bar._on_turn_started(engine, context)
        return context

    def answer(self, context, reply=TAGGED, engine="claude"):
        self.bar._on_engine_done(engine, reply, context)
        self.bar._on_queue_changed(engine, 0)  # cli_session emits it right after every `done`

    # ---- reading --------------------------------------------------------------------------------

    def ex(self, context_or_id):
        return self.timeline.get(getattr(context_or_id, "exchange_id", context_or_id))

    def snapshot_last(self):
        if not self.timeline.exchanges:
            return None
        ex = self.timeline.exchanges[-1]
        return (ex.exchange_id, ex.state, [(p.kind, p.agent) for p in ex.parts])

    def copies(self):
        found = []
        for folder, _dirs, files in os.walk(os.path.join(self.dir, "ws")):
            found.extend(os.path.join(folder, name) for name in files if name.startswith("deeper-"))
        return sorted(found)

    def stored(self):
        """The timeline as a restart reads it: conversation `Exchange`s rebuilt from the store."""
        assert self.store.flush(10.0), "the store's writer did not drain"
        rows = conversation_store.exchanges(timeline=True, runs_root=self.runs)
        return [exchange_from_store(row, "timeline") for row in rows]

    def close(self):
        try:
            self.card.dismiss()
            self.turns.shutdown()
            self.store.stop()
            self.hud.close()
            self.bar.close()
        finally:
            ledger.close_connections()
            self.app.processEvents()


@pytest.fixture
def world(app, tmp_path, monkeypatch):
    """`make(**kwargs)` builds a World; the Win32 foreground and the screen-capture exclusion are faked."""
    foreground = {"hwnd": 0xA11CE}
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: foreground["hwnd"])
    monkeypatch.setattr(win32gui, "SetForegroundWindow", lambda hwnd: foreground.__setitem__("hwnd", int(hwnd)))
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (400, 300))
    monkeypatch.setattr(hud_module, "exclude_from_screen_capture", lambda hwnd: True)
    monkeypatch.setattr(prompt_bar_module, "exclude_from_screen_capture", lambda hwnd: True)
    made = []

    def make(**kwargs):
        built = World(app, str(tmp_path), monkeypatch, **kwargs)
        made.append(built)
        return built

    yield make
    for built in made:
        built.close()


# ---- helpers shared by the endings --------------------------------------------------------------------


def started(w, **ask):
    """A capsule question answered with [DEEPER], the setting on: the hand-off is under way."""
    context = w.ask_capsule(**ask)
    w.answer(context, TAGGED, engine=ask.get("engine", "claude"))
    exchange = w.ex(context)
    # add_reply, then submit_deeper: the short answer is there first, the status is the hand-off's
    assert (exchange.state, exchange.status) == ("running", HANDOFF_STATUS_TEXT)
    assert [(p.agent, p.form, p.text) for p in exchange.parts] == [("frontline", "short", SHORT)]
    assert w.card.body_text() == SHORT and len(w.copies()) == 1
    return context


def running(w, **ask):
    context = started(w, **ask)
    w.mm_session_ready()
    w.mm_running(context.exchange_id)
    return context


def check_ended(w, context, last, *, wakes=1, engine="claude", before=0):
    """The exchange after any ending. `last` is (kind, text prefix) of the middle-man's closing part."""
    w.mm_idle()
    live = w.ex(context)
    assert (live.state, live.status, live.target, live.engine, live.surface) == (
        "answered", "", "frontline", engine, "capsule"), (live.state, live.status, live.target, live.engine)
    assert w.copies() == [] and w.turns.busy is False
    assert len(w.wakes) == wakes, f"{len(w.wakes)} wake(s), expected {wakes}"

    stored = w.stored()
    mine = [e for e in stored if e.prompt == context.prompt]
    assert len(mine) == 1, f"{len(mine)} exchanges in the store for one prompt"
    assert len(stored) == 1 + before
    rebuilt = mine[0]
    assert (rebuilt.state, rebuilt.target, rebuilt.engine, rebuilt.surface) == (
        "answered", "frontline", engine, "capsule")
    for parts in (live.parts, rebuilt.parts):
        assert (parts[0].kind, parts[0].agent, parts[0].form, parts[0].text) == ("reply", "frontline", "short", SHORT)
        assert all(p.agent == "middleman" for p in parts[1:])
        assert (parts[-1].kind, parts[-1].agent) == (last[0], "middleman")
        assert parts[-1].text.startswith(last[1]), (parts[-1].kind, parts[-1].text)
        assert sum(1 for p in parts if p.agent == "middleman" and p.kind in ("reply", "error")) == 1
    assert [(p.kind, p.agent) for p in live.parts] == [(p.kind, p.agent) for p in rebuilt.parts]
    return live


# ---- every way a hand-off ends ------------------------------------------------------------------------


def test_answered_the_long_form_joins_the_exchange_and_the_short_one_collapses(world):
    w = world()
    context = running(w)
    w.mm_end(LONG)
    live = check_ended(w, context, ("reply", LONG[:20]))
    assert [format_part_header(p).rsplit(" \u00b7 ", 1)[0] for p in live.visible_parts()] == [
        "Long \u00b7 Middle-man \u00b7 shown in panel"]
    view = w.hud.reading_panel.view_for(context.exchange_id)
    assert view.surface_chip.text() == "Capsule \u00b7 claude" and len(view.part_views) == 1
    assert w.card.body_text() == SHORT  # the card keeps what the frontline said


def test_an_engine_error_adds_an_error_part_and_the_exchange_stays_answered(world):
    w = world()
    context = running(w)
    w.mm_end(None, "the engine fell over")
    check_ended(w, context, ("error", FAILED + "the engine fell over"))


def test_an_answer_with_no_text_adds_the_no_answer_part(world):
    w = world()
    context = running(w)
    w.mm_end("   ", None)
    check_ended(w, context, ("error", NO_ANSWER))


def test_a_session_that_cannot_start_ends_the_hand_off_with_the_reason(world):
    w = world()
    w.fail_factory = OSError("claude not found")
    context = started(w)
    check_ended(w, context, ("error", FAILED))


def test_a_cancel_while_the_hand_off_runs(world):
    w = world()
    context = running(w)
    assert w.turns.cancel() is True
    check_ended(w, context, ("error", CANCELLED))


def test_a_cancel_while_the_hand_off_waits_behind_a_hud_turn_ends_both_their_own_ways(world):
    w = world()
    assert w.turns.submit("a HUD question") is True
    hud_id = w.timeline.exchanges[-1].exchange_id
    w.mm_session_ready()
    w.mm_running(hud_id)
    context = started(w)  # queued in the host behind the HUD turn
    assert w.turns.switch_engine() is False  # refused while anything is open
    assert w.turns.cancel() is True
    check_ended(w, context, ("error", CANCELLED), before=1)
    assert w.ex(hud_id).state == "cancelled"


def test_a_lost_session_ends_the_hand_off(world):
    w = world()
    context = running(w)
    on_thread(w.session.events.on_process_exit, "exit")
    check_ended(w, context, ("error", FAILED))


def test_an_idle_stop_before_the_hand_off_starts_a_new_chained_session(world):
    w = world()
    assert w.turns.submit("a HUD question") is True
    hud_id = w.timeline.exchanges[-1].exchange_id
    w.mm_session_ready()
    w.mm_running(hud_id)
    w.mm_end("The HUD answer.")
    w.mm_idle()
    w.clock.advance(200.0)
    on_thread(w.timers.idle[-1].fire)  # the idle timer fires: the session stops
    settle(w.app, 0.1)
    context = running(w)
    w.mm_end(LONG)
    check_ended(w, context, ("reply", LONG[:20]), wakes=2, before=1)  # one wake for the HUD answer, one here
    sessions = [s for s in conversation_store.list_sessions(runs_root=w.runs) if s.role == "middleman"]
    assert len(sessions) == 2
    newer, older = sorted(sessions, key=lambda s: s.started_at, reverse=True)
    assert newer.previous_session_id == older.session_id and older.ended_at is not None


def test_shutdown_ends_the_hand_off_and_stores_it(world):
    w = world()
    context = running(w)
    w.turns.shutdown()
    check_ended(w, context, ("error", CANCELLED))


# ---- engines and surfaces -----------------------------------------------------------------------------


def test_a_frontline_on_agy_with_the_middleman_on_agy_copies_into_agys_folder(world):
    w = world()
    assert w.turns.switch_engine() is True
    settle(w.app, 0.1)
    context = started(w, engine="agy")
    assert w.copies()[0].startswith(w.engine_config.workspace_dir)
    w.mm_session_ready()
    w.mm_running(context.exchange_id)
    assert w.session.engine == "agy"
    w.mm_end(LONG)
    check_ended(w, context, ("reply", LONG[:20]), engine="agy")


def test_a_hud_frontline_turn_wakes_the_hud_for_the_short_answer_and_again_for_the_long_one(world):
    w = world()
    context = w.ask_hud_frontline()
    w.answer(context, TAGGED)
    assert len(w.wakes) == 1 and not w.card.isVisible()  # a HUD turn has no card
    w.mm_session_ready()
    w.mm_running(context.exchange_id)
    w.mm_end(LONG)
    w.mm_idle()
    assert len(w.wakes) == 2
    live = w.ex(context)
    assert live.state == "answered" and live.surface == "hud" and live.target == "frontline"
    [stored] = w.stored()
    assert [(p.agent, p.form) for p in stored.parts] == [("frontline", "short"), ("middleman", "long")]


def test_a_capsule_answer_without_the_tag_starts_nothing_and_wakes_nothing(world):
    w = world()
    context = w.ask_capsule()
    w.answer(context, "Click Save. [POINT:10,20:Save]")
    settle(w.app, 0.1)
    assert w.turns.busy is False and w.sessions == [] and w.wakes == [] and w.copies() == []
    assert w.card._on_action is None and not w.card.action_label.isVisible()
    [stored] = w.stored()
    assert stored.prompt == QUESTION and [(p.agent, p.form) for p in stored.parts] == [("frontline", "short")]


# ---- a tagged reply while another prompt is queued ----------------------------------------------------


def test_a_tagged_reply_with_a_prompt_queued_starts_the_hand_off_with_the_setting_on(world):
    w = world(auto=True)
    first = w.ask_capsule()
    w.ask_capsule("and a second question")  # queued behind the first
    w.bar._on_queue_changed("claude", 1)
    w.bar._on_engine_done("claude", TAGGED, first)  # the card is the progress card, not the answer card
    exchange = w.ex(first)
    assert (exchange.state, exchange.status) == ("running", HANDOFF_STATUS_TEXT)
    assert [p.note for p in exchange.parts] == [""] and w.card._on_action is None
    w.mm_session_ready()
    w.mm_running(first.exchange_id)
    w.mm_end(LONG)
    w.mm_idle()
    live = w.ex(first)
    assert live.state == "answered" and [(p.agent, p.form) for p in live.parts] == [
        ("frontline", "short"), ("middleman", "long")]
    assert len(w.wakes) >= 1 and w.copies() == []


def test_a_tagged_reply_with_a_prompt_queued_offers_it_in_the_note_with_the_setting_off(world):
    w = world(auto=False)
    first = w.ask_capsule()
    w.ask_capsule("and a second question")
    w.bar._on_queue_changed("claude", 1)
    w.bar._on_engine_done("claude", TAGGED, first)
    assert w.turns.busy is False and w.sessions == [] and w.copies() == []
    [part] = w.ex(first).parts
    assert part.text == SHORT and part.note == DEEPER_HUD_NOTE
    [stored] = [e for e in w.stored() if e.prompt == QUESTION]
    assert stored.parts[0].text == SHORT  # the short answer is stored as always


# ---- the card, through the real controller -------------------------------------------------------------


def test_the_cards_click_with_the_setting_off_starts_one_hand_off_and_opens_the_hud(world):
    w = world(auto=False, show_hud=False)
    context = w.ask_capsule()
    w.answer(context, TAGGED)
    assert w.turns.busy is False and w.sessions == []
    QTest.mouseDClick(w.card, Qt.MouseButton.LeftButton)  # a double click is one click on a dismissed card
    settle(w.app, 0.2)
    assert w.turns.busy is True and len(w.copies()) == 1 and not w.card.isVisible() and w.hud.isVisible()
    w.mm_session_ready()
    w.mm_running(context.exchange_id)
    assert len(w.session.submitted) == 1 and len(w.sessions) == 1
    w.mm_end()
    w.mm_idle()
    assert [p.agent for p in w.ex(context).parts] == ["frontline", "middleman"]


@pytest.mark.parametrize("button", [Qt.MouseButton.RightButton, Qt.MouseButton.MiddleButton])
def test_a_right_or_middle_click_dismisses_the_card_and_starts_nothing(world, button):
    w = world(auto=False, show_hud=False)
    context = w.ask_capsule()
    w.answer(context, TAGGED)
    QTest.mouseClick(w.card, button)
    settle(w.app, 0.1)
    assert not w.card.isVisible() and w.turns.busy is False and not w.hud.isVisible()


def test_a_card_click_after_the_controller_shut_down_changes_nothing(world):
    w = world(auto=False, show_hud=False)
    context = w.ask_capsule()
    w.answer(context, TAGGED)
    w.turns.shutdown()
    QTest.mouseClick(w.card, Qt.MouseButton.LeftButton)
    settle(w.app, 0.1)
    assert w.ex(context).state == "answered" and len(w.ex(context).parts) == 1 and w.copies() == []


def test_the_click_opens_the_hud_for_the_window_in_front_at_the_click_not_at_the_question(world, monkeypatch):
    """B1 through the real HUD: it returns focus to where the user was when they clicked."""
    asked_in, clicked_in = 0xA11CE, 0xB0B
    foreground = {"hwnd": asked_in}
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: foreground["hwnd"])
    given_back = []
    monkeypatch.setattr(win32gui, "SetForegroundWindow", lambda hwnd: given_back.append(int(hwnd)))
    for auto in (True, False):
        w = world(auto=auto, show_hud=False)
        foreground["hwnd"] = asked_in
        context = w.ask_capsule()
        w.answer(context, TAGGED)
        foreground["hwnd"] = clicked_in  # the user moved on to another application
        QTest.mouseClick(w.card, Qt.MouseButton.LeftButton)
        settle(w.app, 0.1)
        assert w.hud.isVisible() and w.hud.previous_hwnd == clicked_in, auto
        given_back.clear()
        w.hud.on_escape()
        assert given_back == [clicked_in], auto


def test_a_hovered_card_keeps_its_click_through_the_real_controller(world):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QEnterEvent
    w = world(auto=False, show_hud=False)
    context = w.ask_capsule()
    w.answer(context, TAGGED)
    point = QPointF(10, 10)
    w.card.enterEvent(QEnterEvent(point, point, point))  # the pointer rests on the card: its hold pauses
    w.bar._on_queue_changed("claude", 0)
    assert w.card._on_action is not None
    QTest.mouseClick(w.card, Qt.MouseButton.LeftButton)
    settle(w.app, 0.1)
    assert w.hud.isVisible() and w.turns.busy is True


def test_a_queued_hand_off_keeps_its_screenshot_through_the_capture_folders_sweep(world):
    """S4 through the real controller: queued behind a HUD turn for over five minutes, ten captures later."""
    from src.transcript import sweep_captures
    w = world(auto=True)
    assert w.turns.submit("a long question from the HUD") is True
    hud_id = w.timeline.exchanges[-1].exchange_id
    w.mm_session_ready()
    w.mm_running(hud_id)
    context = w.ask_capsule()
    w.answer(context, TAGGED)  # queued behind the HUD turn
    settle(w.app, 0.1)
    [copy] = w.copies()
    old = time.time() - 400.0
    os.utime(copy, (old, old))
    folder = os.path.dirname(copy)
    for i in range(w.engine_config.screenshots_to_keep):
        with open(os.path.join(folder, f"screen-{int(time.time() * 1000) + 1 + i}.jpg"), "wb") as f:
            f.write(b"a later capture")
    sweep_captures(folder, w.history.archive_dir, keep=w.engine_config.screenshots_to_keep,
                   stale_after_sec=w.history.capture_stale_after_sec)
    w.mm_end("The HUD answer.")
    w.mm_running(context.exchange_id)
    sent = w.session.submitted[-1]
    assert sent.capture is not None and os.path.isfile(sent.capture.path)
    w.mm_end()
    w.mm_idle()
    assert w.copies() == []
