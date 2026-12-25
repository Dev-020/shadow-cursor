"""Pin tests for PromptBarWindow._on_engine_done (#143 P4c).

Covers every outcome and branch in _on_engine_done:
- capsule reply (with/without tags, elapsed, overlay commands, queued progress, tags-only dismiss)
- HUD reply (no card touched, shown_on='panel')
- context is None (surface fallback, no thread reply, _record_turn returns None)
- command_queue is None
- [ELEVATE] on capsule and HUD (with and without hud object, with/without capture, wins over [DEEPER])
- [DEEPER] matrix (auto on/off, capsule/HUD/tags-only, controller missing, start failure withdraws line)
- stale/cancelled-style TurnContext (records today's behavior: no stale/cancelled guard inside _on_engine_done)
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
from dataclasses import replace

import pytest
from PyQt6.QtWidgets import QApplication

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.cli_session import EnginePool, TurnContext
from src.config import HISTORY_CONFIG, HUD_CONFIG
from src.pointing import ScreenCapture
from src.prompt_bar import (
    DEEPER_CARD_AVAILABLE,
    DEEPER_CARD_COMING,
    DEEPER_HUD_NOTE,
    PromptBarWindow,
)
from src.transcript import OUTCOME_CANCELLED, TranscriptRecorder


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class _FakeTurns:
    def __init__(self, result: bool = True):
        self.calls: list[dict] = []
        self.result = result

    def submit_deeper(self, context, short_answer, *, capture=None):
        self.calls.append({"context": context, "short": short_answer, "capture": capture})
        return self.result


class _FakeHud:
    def __init__(self):
        self.summons: list[tuple] = []

    def summon(self, text="", previous_hwnd=None, screens=None):
        self.summons.append((text, previous_hwnd))

    def geometry(self):
        return (10, 20, 560, 400)


class _FakeRunHost:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []
        self.done = threading.Event()

    def hand_off(self, text, attachments=()):
        self.calls.append((text, tuple(attachments)))
        self.done.set()
        return {"run_id": "r-1", "started": True, "orchestrator": {}}


def _make_bar(
    tmp_path,
    monkeypatch,
    *,
    command_queue=...,
    allow_elevation: bool = False,
    allow_deeper: bool = True,
    auto_deeper: bool = True,
    turns="fake",
    turns_result: bool = True,
    hud="fake",
):
    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    pool = EnginePool()
    q = queue.Queue() if command_queue is ... else command_queue
    win = PromptBarWindow(
        pool,
        q,
        recorder=TranscriptRecorder(history),
        allow_model_elevation=allow_elevation,
        allow_deeper=allow_deeper,
        auto_deeper=auto_deeper,
    )
    fake_turns = _FakeTurns(turns_result) if turns == "fake" else turns
    fake_hud = _FakeHud() if hud == "fake" else hud
    if fake_hud is not None:
        win.set_hud(fake_hud)
    else:
        win.hud = None
    win.set_middleman_turns(fake_turns)

    shown: list[tuple] = []
    dismissed: list[bool] = []
    recorded: list[dict] = []
    win.turn_recorded.connect(recorded.append)
    real_show = win.response_card.show_response
    real_dismiss = win.response_card.dismiss
    monkeypatch.setattr(
        win.response_card,
        "show_response",
        lambda engine, text, **kw: (shown.append((engine, text, kw)), real_show(engine, text, **kw)),
    )
    monkeypatch.setattr(
        win.response_card,
        "dismiss",
        lambda: (dismissed.append(True), real_dismiss()),
    )
    return win, pool, q, fake_turns, fake_hud, shown, dismissed, recorded


def _capture(tmp_path, name: str = "cap.jpg") -> ScreenCapture:
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / name
    p.write_bytes(b"img")
    return ScreenCapture(str(p), 1920, 1080, 0, 0, 1920, 1080)


def test_engine_done_pins_capsule_untagged_overlay_tags_only_and_queued(app, tmp_path, monkeypatch, capsys):
    win, pool, q, _turns, _hud, shown, dismissed, recorded = _make_bar(tmp_path, monkeypatch)
    try:
        # 1. Untagged text reply with turn_started_at=None (no status kwarg when card details empty)
        ctx1 = TurnContext(prompt="q1", surface="capsule")
        win.turn_started_at = None
        win._on_engine_done("claude", "Plain untagged answer", ctx1)
        out = capsys.readouterr().out
        assert "reply had no tags; showing text only" in out
        assert win.last_answer == "Plain untagged answer"
        assert win.turn_surface == "capsule"
        assert shown[-1][1] == "Plain untagged answer"
        assert "status" not in shown[-1][2]
        assert recorded[-1]["id"] == ctx1.exchange_id

        # 2. Capsule reply with elapsed + overlay cursor command + thread entry
        ctx2 = TurnContext(prompt="where?", capture=_capture(tmp_path), surface="capsule")
        ex2 = win.thread.add_prompt(ctx2, "claude")
        win.turn_started_at = time.time() - 2.0
        win._on_engine_done("claude", "Look here. [POINT:100,200:Save]", ctx2)
        assert not q.empty()
        cmd = q.get_nowait()
        assert cmd["action"] == "cursor"
        assert cmd["owner"] == "frontline"
        assert win._card_exchange_id == ctx2.exchange_id
        assert "Short · Frontline · shown on card" in win._card_meta
        assert shown[-1][2]["meta"] == win._card_meta
        assert ex2.parts[-1].shown_on == "card"
        assert ex2.parts[-1].text == "Look here."
        assert ex2.parts[-1].note == ""

        # 3. Tags-only reply dismisses card and writes summary into note
        ctx3 = TurnContext(prompt="point only", capture=_capture(tmp_path, "cap2.jpg"), surface="capsule")
        ex3 = win.thread.add_prompt(ctx3, "claude")
        dismissed.clear()
        win.turn_started_at = time.time() - 1.0
        win._on_engine_done("claude", "[POINT:10,20:Go]", ctx3)
        assert dismissed == [True]
        assert ex3.parts[-1].text == ""
        assert 'point (10, 20) "Go"' in ex3.parts[-1].note

        # 4. Queued turn sets turn_status and renders progress instead of hold card
        ctx4 = TurnContext(prompt="queued", surface="capsule")
        ex4 = win.thread.add_prompt(ctx4, "claude")
        win.queued_count = 1
        win.turn_started_at = time.time() - 1.0
        win._on_engine_done("claude", "First done [POINT:none]", ctx4)
        assert win.turn_status == "Waiting for next prompt..."
        assert shown[-1][2].get("duration_sec") == 0
        assert ex4.parts[-1].text == "First done"
    finally:
        win.response_card.dismiss()
        pool.shutdown()


def test_engine_done_pins_hud_context_none_and_no_command_queue(app, tmp_path, monkeypatch):
    win, pool, _q, _turns, _hud, shown, dismissed, recorded = _make_bar(
        tmp_path, monkeypatch, command_queue=None
    )
    try:
        # HUD turn never touches response_card or last_answer, even with overlay commands
        win.last_answer = "keep me"
        ctx = TurnContext(prompt="hud q", capture=_capture(tmp_path), surface="hud")
        ex = win.thread.add_prompt(ctx, "claude")
        win.turn_started_at = time.time() - 1.0
        win._on_engine_done("claude", "HUD reply [POINT:10,20:X]", ctx)
        assert win.turn_surface == "hud"
        assert win.last_answer == "keep me"
        assert shown == []
        assert dismissed == []
        assert ex.parts[-1].shown_on == "panel"
        assert ex.parts[-1].text == "HUD reply"
        assert recorded[-1]["id"] == ctx.exchange_id

        # context is None: uses existing self.turn_surface == "hud", skips recording and thread
        win.turn_surface = "hud"
        before_rec = len(recorded)
        win._on_engine_done("claude", "No context HUD [POINT:none]", None)
        assert win.turn_surface == "hud"
        assert len(recorded) == before_rec
        assert shown == []

        # context is None with capsule surface: updates last_answer & shows card
        win.turn_surface = "capsule"
        win._on_engine_done("claude", "No context capsule [POINT:none]", None)
        assert win.turn_surface == "capsule"
        assert win.last_answer == "No context capsule"
        assert shown[-1][1] == "No context capsule"
    finally:
        win.response_card.dismiss()
        pool.shutdown()


@pytest.mark.usefixtures("orchestrator_on")
def test_engine_done_pins_elevate_capsule_hud_and_fallback_anchor(app, tmp_path, monkeypatch):
    # HUD turn with [ELEVATE] and self.hud present, and with self.hud=None fallback anchor
    for has_hud in (True, False):
        win, pool, _q, turns, _hud, _shown, _dismissed, _recorded = _make_bar(
            tmp_path / ("hud" if has_hud else "nohud"),
            monkeypatch,
            allow_elevation=True,
            hud="fake" if has_hud else None,
        )
        host = _FakeRunHost()
        win.run_host = host
        anchors: list = []
        hand_offs: list[tuple] = []
        monkeypatch.setattr(win, "_place_response_card", lambda anchor=None: anchors.append(anchor))
        monkeypatch.setattr(
            win,
            "_start_hand_off",
            lambda prompt, path, *, preface="", stage=False: hand_offs.append((prompt, path, preface, stage)),
        )
        try:
            cap = _capture(tmp_path / ("hud" if has_hud else "nohud"))
            ctx = TurnContext(prompt="do work", capture=cap, surface="hud")
            ex = win.thread.add_prompt(ctx, "claude")
            # [ELEVATE] wins over [DEEPER]
            win._on_engine_done("claude", "Handing off. [POINT:none] [DEEPER] [ELEVATE]", ctx)
            expected_anchor = (
                (10, 20, 560, 400)
                if has_hud
                else (0, 0, HUD_CONFIG.width, HUD_CONFIG.bar_height + HUD_CONFIG.panel_height)
            )
            assert anchors == [expected_anchor]
            assert hand_offs == [("do work", cap.path, "Handing off.", True)]
            assert turns.calls == []
            assert ex.parts[-1].note == ""
        finally:
            win.response_card.dismiss()
            pool.shutdown()

    # Capsule turn with [ELEVATE] and no capture skips _place_response_card
    win, pool, _q, _turns, _hud, _shown, _dismissed, _recorded = _make_bar(
        tmp_path / "cap", monkeypatch, allow_elevation=True
    )
    anchors = []
    hand_offs = []
    monkeypatch.setattr(win, "_place_response_card", lambda anchor=None: anchors.append(anchor))
    monkeypatch.setattr(
        win,
        "_start_hand_off",
        lambda prompt, path, *, preface="", stage=False: hand_offs.append((prompt, path, preface, stage)),
    )
    try:
        ctx = TurnContext(prompt="elevate cap", capture=None, surface="capsule")
        win.thread.add_prompt(ctx, "claude")
        win._on_engine_done("claude", "Going up. [POINT:none] [ELEVATE]", ctx)
        assert anchors == []
        assert hand_offs == [("elevate cap", None, "Going up.", True)]
    finally:
        win.response_card.dismiss()
        pool.shutdown()


def test_engine_done_pins_deeper_branches_and_stale_cancelled_context(app, tmp_path, monkeypatch):
    # 1. auto_deeper=True, controller returns False -> withdraws DEEPER_CARD_COMING
    win, pool, _q, turns, _hud, shown, _dismissed, _recorded = _make_bar(
        tmp_path / "fail", monkeypatch, auto_deeper=True, turns_result=False
    )
    try:
        ctx = TurnContext(prompt="deep?", capture=_capture(tmp_path / "fail"), surface="capsule")
        win.thread.add_prompt(ctx, "claude")
        win._on_engine_done("claude", "Short. [POINT:none] [DEEPER]", ctx)
        assert shown[-1][2]["action_text"] == DEEPER_CARD_COMING
        assert len(turns.calls) == 1
        assert win.response_card.action() is None
    finally:
        win.response_card.dismiss()
        pool.shutdown()

    # 2. auto_deeper=False, capsule normal card -> offers action, no DEEPER_HUD_NOTE
    win, pool, _q, turns, _hud, shown, _dismissed, _recorded = _make_bar(
        tmp_path / "manual", monkeypatch, auto_deeper=False
    )
    try:
        ctx = TurnContext(prompt="deep?", surface="capsule")
        ex = win.thread.add_prompt(ctx, "claude")
        win._on_engine_done("claude", "Short. [POINT:none] [DEEPER]", ctx)
        assert shown[-1][2]["action_text"] == DEEPER_CARD_AVAILABLE
        assert ex.parts[-1].note == ""
        assert turns.calls == []
    finally:
        win.response_card.dismiss()
        pool.shutdown()

    # 3. auto_deeper=False, tags-only capsule reply with command -> summary · DEEPER_HUD_NOTE
    win, pool, _q, _turns, _hud, _shown, _dismissed, _recorded = _make_bar(
        tmp_path / "tagsonly", monkeypatch, auto_deeper=False
    )
    try:
        ctx = TurnContext(prompt="deep?", capture=_capture(tmp_path / "tagsonly"), surface="capsule")
        ex = win.thread.add_prompt(ctx, "claude")
        win._on_engine_done("claude", "[POINT:5,6:Btn] [DEEPER]", ctx)
        assert ex.parts[-1].note == f'point (5, 6) "Btn" · {DEEPER_HUD_NOTE}'
    finally:
        win.response_card.dismiss()
        pool.shutdown()

    # 4. auto_deeper=False, HUD turn -> DEEPER_HUD_NOTE
    win, pool, _q, _turns, _hud, _shown, _dismissed, _recorded = _make_bar(
        tmp_path / "hudmanual", monkeypatch, auto_deeper=False
    )
    try:
        ctx = TurnContext(prompt="deep?", surface="hud")
        ex = win.thread.add_prompt(ctx, "claude")
        win._on_engine_done("claude", "Short. [POINT:none] [DEEPER]", ctx)
        assert ex.parts[-1].note == DEEPER_HUD_NOTE
    finally:
        win.response_card.dismiss()
        pool.shutdown()

    # 5. middleman_turns=None -> deeper stripped, no note or offer
    win, pool, _q, _turns, _hud, shown, _dismissed, _recorded = _make_bar(
        tmp_path / "noturns", monkeypatch, auto_deeper=False, turns=None
    )
    try:
        ctx = TurnContext(prompt="deep?", surface="capsule")
        ex = win.thread.add_prompt(ctx, "claude")
        win._on_engine_done("claude", "Short. [POINT:none] [DEEPER]", ctx)
        assert "action_text" not in shown[-1][2]
        assert ex.parts[-1].note == ""
    finally:
        win.response_card.dismiss()
        pool.shutdown()

    # 6. Stale/cancelled-style TurnContext: _on_engine_done has no stale/cancelled guard of its own;
    #    it finishes the turn, shows the card, records context.outcome, and skips missing thread entry.
    win, pool, _q, _turns, _hud, shown, _dismissed, recorded = _make_bar(
        tmp_path / "stale", monkeypatch
    )
    try:
        stale_ctx = TurnContext(prompt="cancelled", surface="capsule", outcome=OUTCOME_CANCELLED)
        win.turn_started_at = None
        win._on_engine_done("claude", "Late reply [POINT:none]", stale_ctx)
        assert win.last_answer == "Late reply"
        assert shown[-1][1] == "Late reply"
        assert recorded[-1]["outcome"] == OUTCOME_CANCELLED
        assert win.thread.get(stale_ctx.exchange_id) is None
    finally:
        win.response_card.dismiss()
        pool.shutdown()
