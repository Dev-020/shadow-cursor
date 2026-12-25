"""
#063 MM9 step 3: the prompt bar's side of `[DEEPER]`. A frontline reply that ends with the tag is
shown, pointed and recorded exactly as an untagged one; then (setting on) the bar hands the question
to the middle-man's controller, or (setting off) the card offers it. The response card's extra line
and click, and the HUD opening from it, are covered here and in tests/test_response_card.py.

A fake controller, a fake HUD and a temp transcript: no CLI, no screen grab, nothing under the real
%LOCALAPPDATA%\\ShadowCursor.
Run: python -m pytest tests/test_prompt_bar_deeper.py
"""

import os
import queue
import sys
import threading
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.cli_session import EnginePool, TurnContext
from src.config import HISTORY_CONFIG
from src.pointing import ScreenCapture
from src.prompt_bar import (
    DEEPER_CARD_AVAILABLE,
    DEEPER_CARD_COMING,
    DEEPER_HUD_NOTE,
    PromptBarWindow,
)
from src.transcript import TranscriptRecorder

SHORT = "Because no fraction squares to 2."
QUESTION = "Why is the square root of 2 irrational?"
TAGGED = SHORT + " [POINT:none] [DEEPER]"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class FakeTurns:
    """MiddlemanTurns as the prompt bar calls it. Each call records what the bar did before it."""

    def __init__(self, events=None):
        self.calls = []
        self.result = True
        self.raises = None
        self.events = events if events is not None else []
        self.state_at_call = []

    def submit_deeper(self, context, short_answer, *, capture=None):
        self.events.append("deeper")
        self.calls.append({"context": context, "short": short_answer, "capture": capture,
                           "file_there": bool(capture is not None and os.path.isfile(capture.path))})
        if self.raises is not None:
            raise self.raises
        return self.result


class FakeHud:
    def __init__(self):
        self.summons = []

    def summon(self, text="", previous_hwnd=None, screens=None):
        self.summons.append((text, previous_hwnd))

    def geometry(self):
        return (0, 0, 560, 400)


class FakeRunHost:
    def __init__(self):
        self.calls = []
        self.called = threading.Event()

    def hand_off(self, text, attachments=()):
        self.calls.append(text)
        self.called.set()
        return {"run_id": "r-1", "started": True, "orchestrator": {}}


class Bar:
    def __init__(self, app, tmp_path, monkeypatch, *, turns="fake", auto=True, allow_deeper=True, **kwargs):
        self.app = app
        self.tmp_path = tmp_path
        self.events = []
        history = replace(HISTORY_CONFIG, transcripts_dir=str(tmp_path / "transcripts"),
                          archive_dir=str(tmp_path / "archive"))
        self.pool = EnginePool()
        self.commands = queue.Queue()
        self.window = PromptBarWindow(self.pool, self.commands, recorder=TranscriptRecorder(history),
                                      allow_deeper=allow_deeper, auto_deeper=auto, **kwargs)
        self.turns = FakeTurns(self.events) if turns == "fake" else turns
        self.hud = FakeHud()
        self.window.set_hud(self.hud)
        self.window.set_middleman_turns(self.turns)
        self.window.previous_hwnd = 4242
        self.window.thread.exchange_updated.connect(lambda _id: self.events.append("update"))
        real_record = self.window.recorder.record

        def spy(record, context=None):
            self.events.append("record")
            return real_record(record, context)

        monkeypatch.setattr(self.window.recorder, "record", spy)
        self.shown = []
        card = self.window.response_card
        real_show = card.show_response
        monkeypatch.setattr(card, "show_response",
                            lambda engine, text, **kw: (self.shown.append((engine, text, kw)),
                                                        real_show(engine, text, **kw)))
        self.card = card

    def capture(self, name="screen-1.jpg"):
        folder = self.tmp_path / "captures"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_bytes(b"shot-bytes")
        return ScreenCapture(str(path), 1280, 800, -1920, 0, 1920, 1200)

    def turn(self, reply, *, surface="capsule", capture="default", prompt=QUESTION):
        """A frontline turn the way the engine pool delivers it: the exchange is already in the thread."""
        if capture == "default":
            capture = self.capture()
        context = TurnContext(prompt=prompt, capture=capture, surface=surface)
        self.window.thread.add_prompt(context, "claude")
        self.window.thread.mark_started(context)
        self.events.clear()  # what the bar does from here on is what the tests look at
        self.window._on_engine_done("claude", reply, context)
        return context

    def exchange(self, context):
        return self.window.thread.get(context.exchange_id)

    def close(self):
        self.card.dismiss()


@pytest.fixture
def make(app, tmp_path, monkeypatch):
    made = []

    def build(**kwargs):
        bar = Bar(app, tmp_path, monkeypatch, **kwargs)
        made.append(bar)
        return bar

    yield build
    for bar in made:
        bar.close()


def click(card):
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)


# ---- a tagged capsule reply, the setting on -----------------------------------------------------------


@pytest.mark.medium
def test_a_tagged_capsule_reply_with_the_setting_on_shows_records_then_hands_off_once(make):
    bar = make()
    context = bar.turn(TAGGED)

    assert bar.card.isVisible() and bar.card.body_text() == SHORT  # the tag is stripped
    assert bar.card.action_label.isVisible() and bar.card.action_label.text() == DEEPER_CARD_COMING
    assert DEEPER_CARD_COMING == "A longer answer is coming in the HUD. Click to open it."
    ex = bar.exchange(context)
    assert ex.state == "answered" and [(p.agent, p.form, p.shown_on, p.text) for p in ex.parts] == [
        ("frontline", "short", "card", SHORT)]

    [call] = bar.turns.calls  # once
    assert call["context"] is context and call["short"] == SHORT
    assert bar.events == ["record", "update", "deeper"]  # after the recording and the short part
    # the screenshot was archived by the recording, and the bar says where it is now
    assert call["file_there"] and os.path.dirname(os.path.dirname(call["capture"].path)) == str(bar.tmp_path / "archive")
    assert call["capture"].path != context.capture.path and not os.path.exists(context.capture.path)
    original = context.capture
    assert (call["capture"].image_width, call["capture"].image_height, call["capture"].monitor_left,
            call["capture"].monitor_top, call["capture"].monitor_width, call["capture"].monitor_height) == (
        original.image_width, original.image_height, original.monitor_left, original.monitor_top,
        original.monitor_width, original.monitor_height)


@pytest.mark.medium
def test_a_click_on_the_card_opens_the_hud_and_starts_nothing_more(make):
    bar = make()
    bar.turn(TAGGED)
    click(bar.card)
    # No new text, and no window to return focus to: the HUD reads the foreground window itself
    # (the one remembered at the question may be long gone by the click)
    assert bar.hud.summons == [("", None)]
    assert not bar.card.isVisible() and len(bar.turns.calls) == 1
    assert bar.card._on_action is None  # a second click has nothing to run


@pytest.mark.medium
def test_the_tagged_turn_is_shown_pointed_and_recorded_like_an_untagged_one(make):
    pointed = "Look at the Save button. [POINT:640,400:Save]"
    plain, tagged = make(), make()
    plain_records, tagged_records = [], []
    plain.window.turn_recorded.connect(plain_records.append)
    tagged.window.turn_recorded.connect(tagged_records.append)
    plain.turn(pointed)
    tagged.turn(pointed + " [DEEPER]")

    def commands(bar):
        found = []
        while not bar.commands.empty():
            found.append(bar.commands.get())
        return found

    plain_commands, tagged_commands = commands(plain), commands(tagged)
    assert plain_commands and plain_commands == tagged_commands  # the same cursor flight
    [plain_record], [tagged_record] = plain_records, tagged_records
    for record in (plain_record, tagged_record):
        assert record["display_text"] == "Look at the Save button."
        assert record["tags"]["point"] == {"x": 640, "y": 400, "label": "Save"}
        assert "deeper" not in record["tags"]
    assert plain_record["tags"] == tagged_record["tags"]
    assert plain_record["overlay_commands"] == tagged_record["overlay_commands"]
    assert plain.shown[0][1] == tagged.shown[0][1] == "Look at the Save button."
    # the only difference on the card is the action
    assert set(tagged.shown[0][2]) - set(plain.shown[0][2]) == {"action_text", "on_action"}
    assert tagged.turns.calls and not plain.turns.calls


@pytest.mark.medium
def test_an_untagged_reply_with_a_controller_changes_nothing(make):
    bar = make()
    context = bar.turn("Click Save at the top. [POINT:612,88:Save]")
    assert bar.turns.calls == []
    engine, text, kwargs = bar.shown[0]
    assert text == "Click Save at the top."
    assert set(kwargs) == {"duration_sec", "exchange", "meta"}  # the call an untagged turn makes (#114 P4)
    assert not bar.card.action_label.isVisible() and bar.card._on_action is None
    assert [p.note for p in bar.exchange(context).parts] == [""]
    assert bar.events == ["record", "update"]


# ---- the setting off ---------------------------------------------------------------------------------


@pytest.mark.medium
def test_with_the_setting_off_nothing_starts_and_the_card_offers_it(make):
    bar = make(auto=False)
    context = bar.turn(TAGGED)
    assert bar.turns.calls == [] and bar.events == ["record", "update"]
    assert bar.card.action_label.isVisible() and bar.card.action_label.text() == DEEPER_CARD_AVAILABLE
    assert DEEPER_CARD_AVAILABLE == "A longer answer is available. Click to get it in the HUD."
    assert bar.exchange(context).parts[0].note == ""  # a capsule turn's note is untouched

    click(bar.card)
    [call] = bar.turns.calls
    assert call["context"] is context and call["short"] == SHORT
    assert call["file_there"] and call["capture"].path != context.capture.path  # the archived file, found at click time
    assert bar.hud.summons == [("", None)] and not bar.card.isVisible()


@pytest.mark.medium
def test_a_second_click_or_a_card_shown_again_never_starts_a_second_hand_off(make):
    bar = make(auto=False)
    bar.turn(TAGGED)
    action = bar.card._on_action
    click(bar.card)
    click(bar.card)  # the card is gone: nothing happens
    action()  # the same action run again (a card that could be shown twice)
    assert len(bar.turns.calls) == 1
    assert len(bar.hud.summons) == 2  # the click and the second run open the HUD; only the hand-off is guarded


@pytest.mark.medium
def test_a_hand_off_the_controller_refuses_is_not_recorded_as_started_and_the_click_still_opens_the_hud(make):
    bar = make(auto=False)
    bar.turns.result = False
    bar.turn(TAGGED)
    click(bar.card)
    assert len(bar.turns.calls) == 1 and len(bar.hud.summons) == 1  # it still opens the HUD
    context = bar.turns.calls[0]["context"]
    assert context.exchange_id not in bar.window._deeper_started


# ---- a HUD turn --------------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_tagged_hud_reply_has_no_card_and_with_the_setting_on_starts_the_hand_off(make):
    bar = make()
    context = bar.turn(TAGGED, surface="hud")
    assert bar.shown == [] and not bar.card.isVisible()
    ex = bar.exchange(context)
    assert [(p.shown_on, p.text, p.note) for p in ex.parts] == [("panel", SHORT, "")]
    [call] = bar.turns.calls
    assert call["context"] is context and call["short"] == SHORT and call["file_there"]
    assert bar.events == ["record", "update", "deeper"]


@pytest.mark.medium
def test_a_tagged_hud_reply_with_the_setting_off_notes_it_on_the_short_part(make):
    bar = make(auto=False)
    context = bar.turn(TAGGED, surface="hud")
    assert bar.turns.calls == [] and bar.shown == []
    [part] = bar.exchange(context).parts
    assert part.note == DEEPER_HUD_NOTE
    assert DEEPER_HUD_NOTE == "A longer answer is available: switch the target to the middle-man and ask again."


@pytest.mark.medium
def test_the_hud_note_keeps_a_tags_only_replys_own_note(make):
    bar = make(auto=False)
    context = bar.turn("[POINT:640,400:Save] [DEEPER]", surface="hud")
    [part] = bar.exchange(context).parts
    assert part.text == "" and part.note.startswith("point (") and part.note.endswith(DEEPER_HUD_NOTE)
    assert " · " in part.note


# ---- no controller, the middle-man off, [ELEVATE] -----------------------------------------------------


@pytest.mark.medium
def test_with_no_controller_the_tag_is_stripped_and_nothing_else_happens(make):
    bar = make(turns=None)
    context = bar.turn(TAGGED)
    assert bar.card.body_text() == SHORT and not bar.card.action_label.isVisible()
    assert bar.card._on_action is None and "action_text" not in bar.shown[0][2]
    assert [p.text for p in bar.exchange(context).parts] == [SHORT]
    assert bar.hud.summons == [] and bar.events == ["record", "update"]
    hud = bar.turn(TAGGED, surface="hud")
    assert [(p.text, p.note) for p in bar.exchange(hud).parts] == [(SHORT, "")]  # no HUD note either


@pytest.mark.medium
def test_with_the_middleman_off_the_tag_is_not_parsed_and_the_reply_is_shown_as_written(make):
    bar = make(allow_deeper=False)
    bar.turn("Short answer. [DEEPER]")
    assert bar.card.body_text() == "Short answer. [DEEPER]"
    assert bar.turns.calls == [] and bar.card._on_action is None


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_elevate_wins_over_deeper(make):
    host = FakeRunHost()
    bar = make(run_host=host, allow_model_elevation=True)
    context = bar.turn("That needs edits across the repo. [ELEVATE] [DEEPER]")
    deadline = time.time() + 5.0
    while not host.calls and time.time() < deadline:
        bar.app.processEvents()
        time.sleep(0.005)
    assert host.calls == [QUESTION]
    assert bar.turns.calls == []
    assert bar.card._on_action is None and not bar.card.action_label.isVisible()
    assert [p.text for p in bar.exchange(context).parts] == ["That needs edits across the repo."]


@pytest.mark.medium
def test_a_controller_that_raises_does_not_break_the_turn(make):
    bar = make()
    bar.turns.raises = RuntimeError("boom")
    context = bar.turn(TAGGED)
    assert bar.exchange(context).state == "answered" and bar.card.body_text() == SHORT
    assert context.exchange_id not in bar.window._deeper_started


@pytest.mark.medium
def test_a_click_with_no_hud_does_not_fail(make):
    bar = make()
    bar.window.set_hud(None)
    bar.turn(TAGGED)
    click(bar.card)  # nothing to open, nothing raised
    assert not bar.card.isVisible()


# ---- the capture's location ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_capture_is_taken_from_where_the_recorder_left_it(tmp_path):
    original = ScreenCapture("old/screen-1.jpg", 10, 20, 1, 2, 3, 4)
    moved = type("Record", (), {"screenshot_path": "archive/2026-10-03/screen-1.jpg"})()
    now = PromptBarWindow._capture_now(original, moved)
    assert now == ScreenCapture("archive/2026-10-03/screen-1.jpg", 10, 20, 1, 2, 3, 4)
    assert PromptBarWindow._capture_now(original, None) is original  # no record
    assert PromptBarWindow._capture_now(original, type("R", (), {"screenshot_path": None})()) is original
    assert PromptBarWindow._capture_now(original, type("R", (), {"screenshot_path": "old/screen-1.jpg"})()) is original
    assert PromptBarWindow._capture_now(None, moved) is None


@pytest.mark.medium
def test_a_turn_with_no_screenshot_hands_off_without_one(make):
    bar = make()
    bar.turn(TAGGED, capture=None)
    assert bar.turns.calls[0]["capture"] is None


@pytest.mark.medium
def test_the_bars_settings_default_to_the_config(app, monkeypatch):
    from src.config import MIDDLEMAN_CONFIG
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "enabled", False)
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "frontline_auto_deeper", False)
    window = PromptBarWindow(EnginePool())
    assert window.allow_deeper is False and window.auto_deeper is False and window.middleman_turns is None
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "enabled", True)
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "frontline_auto_deeper", True)
    window = PromptBarWindow(EnginePool())
    assert window.allow_deeper is True and window.auto_deeper is True


# ---- the review's fixes (#063 MM9 fix round) -----------------------------------------------------------


def hover(card):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QEnterEvent
    point = QPointF(10, 10)
    card.enterEvent(QEnterEvent(point, point, point))


@pytest.mark.medium
def test_the_click_never_hands_the_hud_a_window_to_return_to(make):
    """B1: the window remembered when the question was asked can be long out of date at the click."""
    for auto in (True, False):
        bar = make(auto=auto)
        bar.window.previous_hwnd = 111
        bar.turn(TAGGED)
        bar.window.previous_hwnd = 222  # still not what the HUD is told
        click(bar.card)
        assert bar.hud.summons == [("", None)], auto


@pytest.mark.medium
@pytest.mark.parametrize("auto", [True, False])
def test_a_hovered_card_keeps_its_line_and_click_when_the_engine_reports_its_queue_again(make, auto):
    """S1: hovering stops the hold, so a later queue update re-shows the answer: not without its line."""
    bar = make(auto=auto)
    bar.turn(TAGGED)
    line = bar.card.action_label.text()
    hover(bar.card)
    assert bar.card.is_hover_paused and not bar.card.auto_hide_timer.isActive()
    bar.window._on_queue_changed("claude", 0)
    assert bar.card.isVisible() and bar.card.action_label.isVisible() and bar.card.action_label.text() == line
    assert bar.card.body_text() == SHORT
    click(bar.card)
    assert bar.hud.summons == [("", None)]
    assert len(bar.turns.calls) == 1  # started by itself (on) or by this very click (off)


@pytest.mark.medium
@pytest.mark.parametrize("auto", [True, False])
def test_a_hovered_card_keeps_its_line_when_a_hud_turn_starts_and_ends(make, auto):
    bar = make(auto=auto)
    bar.turn(TAGGED)
    hover(bar.card)
    hud_context = TurnContext(prompt="a question from the HUD", surface="hud")
    bar.window._on_turn_started("claude", hud_context)
    assert bar.card.action_label.isVisible() and bar.card._on_action is not None
    bar.window._finish_turn()
    bar.window.turn_surface = "hud"
    bar.window._on_queue_changed("claude", 0)
    assert bar.card.action_label.isVisible() and bar.card._on_action is not None


@pytest.mark.medium
def test_real_progress_or_another_turn_still_clears_the_line(make):
    bar = make(auto=False)
    bar.turn(TAGGED)
    assert bar.card._on_action is not None
    bar.window._on_turn_started("claude", TurnContext(prompt="the next question"))  # live progress
    assert bar.card._on_action is None and not bar.card.action_label.isVisible()

    other = make(auto=False)
    other.turn(TAGGED)
    other.window.last_answer = "A different answer"  # the card no longer shows what was last answered
    other.window._reshow_last_answer("claude")
    assert other.card._on_action is None and other.card.body_text() == "A different answer"


@pytest.mark.medium
@pytest.mark.parametrize("failure", ["refuses", "raises"])
def test_the_line_is_taken_back_when_the_hand_off_did_not_start(make, failure):
    """S2: with the setting on, the card is shown before the hand-off starts; if nothing starts, the
    card must not go on promising an answer. The short answer stays up."""
    bar = make()
    if failure == "refuses":
        bar.turns.result = False
    else:
        bar.turns.raises = RuntimeError("boom")
    context = bar.turn(TAGGED)
    assert len(bar.turns.calls) == 1
    assert bar.card.isVisible() and bar.card.body_text() == SHORT
    assert bar.card._on_action is None and not bar.card.action_label.isVisible()
    assert bar.shown[0][2]["action_text"] == DEEPER_CARD_COMING  # it was up first: the answer isn't delayed
    assert bar.exchange(context).state == "answered" and [p.text for p in bar.exchange(context).parts] == [SHORT]
    click(bar.card)  # a click on the card now only dismisses it
    assert bar.hud.summons == []


@pytest.mark.medium
def test_the_card_that_lost_its_line_fits_its_text(make):
    bar = make()
    bar.turns.result = False
    bar.turn(TAGGED)
    lost_line_height = bar.card.height()
    plain = make()
    plain.turns.result = True
    plain.turn(SHORT + " [POINT:none]")
    assert lost_line_height == plain.card.height()  # the height went back to the plain card's


@pytest.mark.medium
def test_with_the_setting_off_a_queued_capsule_turns_offer_is_a_note_on_the_short_part(make):
    """S3: the answer card isn't up (the progress card is), so the short part carries the offer."""
    bar = make(auto=False)
    bar.window.queued_count = 1  # a prompt is already queued behind the one being answered
    context = bar.turn(TAGGED)
    assert bar.turns.calls == [] and bar.card._on_action is None
    [part] = bar.exchange(context).parts
    assert part.text == SHORT and part.note == DEEPER_HUD_NOTE


@pytest.mark.medium
def test_with_the_setting_off_a_capsule_reply_with_no_sentence_offers_it_in_the_note(make):
    bar = make(auto=False)
    context = bar.turn("[POINT:640,400:Save] [DEEPER]")  # tags only: the card is dismissed
    assert bar.turns.calls == [] and bar.card._on_action is None and not bar.card.isVisible()
    [part] = bar.exchange(context).parts
    assert part.text == "" and part.note.startswith("point (") and part.note.endswith(DEEPER_HUD_NOTE)


@pytest.mark.medium
def test_with_the_setting_on_a_queued_turn_starts_the_hand_off_and_adds_no_note(make):
    bar = make(auto=True)
    bar.window.queued_count = 1
    context = bar.turn(TAGGED)
    assert len(bar.turns.calls) == 1
    assert [p.note for p in bar.exchange(context).parts] == [""]


@pytest.mark.medium
def test_a_capsule_card_that_carries_the_offer_adds_no_note(make):
    bar = make(auto=False)
    context = bar.turn(TAGGED)
    assert bar.card._on_action is not None
    assert [p.note for p in bar.exchange(context).parts] == [""]  # the line is the offer; no second one


# ---- auto_deeper & engine_header live read sites (P5 S2 Decision 6) ------

@pytest.mark.medium
def test_auto_deeper_live_follows_config_and_stays_pinned(app, tmp_path, monkeypatch):
    """auto_deeper follows MIDDLEMAN_CONFIG.frontline_auto_deeper live when not given at init,
    and stays pinned when given at init or assigned via setter."""
    from src.config import MIDDLEMAN_CONFIG

    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    recorder = TranscriptRecorder(history)
    pool = EnginePool()
    commands = queue.Queue()

    # 1. Not given at init (auto_deeper=None): follows config live
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "frontline_auto_deeper", True)
    w1 = PromptBarWindow(pool, commands, recorder=recorder, auto_deeper=None)
    assert w1.auto_deeper is True

    monkeypatch.setattr(MIDDLEMAN_CONFIG, "frontline_auto_deeper", False)
    assert w1.auto_deeper is False

    monkeypatch.setattr(MIDDLEMAN_CONFIG, "frontline_auto_deeper", True)
    assert w1.auto_deeper is True

    # 2. Given at init (auto_deeper=False): stays pinned
    w2 = PromptBarWindow(pool, commands, recorder=recorder, auto_deeper=False)
    assert w2.auto_deeper is False
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "frontline_auto_deeper", True)
    assert w2.auto_deeper is False

    # 3. Assigned via setter: stays pinned to assigned value, or unpins on None
    w1.auto_deeper = False
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "frontline_auto_deeper", True)
    assert w1.auto_deeper is False

    w1.auto_deeper = None
    assert w1.auto_deeper is True


def test_engine_header_live_updates(monkeypatch):
    """engine_header reflects live ENGINE_CONFIG updates and falls back for unknown engine."""
    from src.config import ENGINE_CONFIG
    from src.prompt_bar import engine_header

    monkeypatch.setattr(ENGINE_CONFIG, "claude_model", "claude-sonnet-custom")
    monkeypatch.setattr(ENGINE_CONFIG, "claude_effort", "high")
    header_claude, color_claude = engine_header("claude")
    assert "claude-sonnet-custom" in header_claude
    assert "high effort" in header_claude
    assert color_claude.lower() == "#fbbf24"

    monkeypatch.setattr(ENGINE_CONFIG, "agy_model", "gemini-3.8-flash-custom")
    header_agy, color_agy = engine_header("agy")
    assert "gemini-3.8-flash-custom" in header_agy
    assert color_agy == "#7fc39a"

    # Unknown engine falls back to claude's header and color
    header_unknown, color_unknown = engine_header("mystery_engine")
    assert "claude-sonnet-custom" in header_unknown
    assert "high effort" in header_unknown
    assert color_unknown.lower() == "#fbbf24"


@pytest.mark.medium
def test_frontline_turn_end_and_cancel_leave_cursor_thinking_while_middleman_busy(make):
    """#066 item 3: Frontline _finish_turn() and cancel_prompts() do not set cursor to 'idle'
    while middleman_turns.busy is True."""
    bar = make(auto=False)
    cursor_states = []

    class FakeOverlay:
        def set_cursor_state(self, state, elapsed=None, badge_text=None):
            cursor_states.append(state)

    bar.window.overlay = FakeOverlay()
    bar.turns.busy = True

    bar.window._finish_turn()
    assert "idle" not in cursor_states

    bar.window.cancel_prompts()
    assert "idle" not in cursor_states

    bar.turns.busy = False
    bar.window._finish_turn()
    assert cursor_states[-1] == "idle"
    bar.window.cancel_prompts()
    assert cursor_states[-1] == "idle"


@pytest.mark.medium
def test_hud_window_cancel_prompts_fallback_leaves_cursor_thinking_while_middleman_busy(app):
    """#066 item 3 / S6: HudWindow.cancel_prompts() with prompt_bar=None does not set cursor to
    'idle' while turns.busy is True."""
    from src.conversation import Thread
    from src.hud import HudWindow

    class FakePool:
        def __init__(self):
            self.canceled = 0

        def is_busy(self):
            return False

        def cancel_active(self):
            self.canceled += 1

    class FakeTurns:
        busy = True

    class FakeOverlay:
        def __init__(self):
            self.states = []

        def set_cursor_state(self, state, elapsed=None, badge_text=None):
            self.states.append(state)

    pool = FakePool()
    turns = FakeTurns()
    overlay = FakeOverlay()
    hud = HudWindow(pool, Thread("frontline", run_async=False), overlay=overlay, turns=turns)
    hud.target = "frontline"
    try:
        hud.cancel_prompts()
        assert pool.canceled == 1
        assert overlay.states == []

        turns.busy = False
        hud.cancel_prompts()
        assert overlay.states == ["idle"]
    finally:
        hud.close()

