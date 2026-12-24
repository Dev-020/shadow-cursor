"""
Response card lifetime: answers hold and then fade, even when the engine's queue update
arrives after the answer (Claude shows its answer ~1 s before the turn's `result`).
Drives PromptBarWindow through the engine signals; no CLI processes are started.
Run: python -m pytest tests/test_response_card.py
"""
# QT_QPA_PLATFORM: desktop-only (measured 2026-12-23, 1/31 failed offscreen:
# test_response_card_paragraph_and_list_margins; font/margin metrics differ from Win32; #151).

import os
import queue
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, QPropertyAnimation
from PyQt6.QtWidgets import QApplication

import src.prompt_bar as prompt_bar_module
from src.cli_session import EnginePool, TurnContext
from src.config import HISTORY_CONFIG
from src.prompt_bar import PromptBarWindow

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class _BlockRealHover(QObject):
    """Drops real Enter/Leave events so the operator's mouse can't hover-pause the card mid-test."""

    def eventFilter(self, obj, event):
        return event.type() in (QEvent.Type.Enter, QEvent.Type.Leave)


@pytest.fixture
def bar(app, monkeypatch, tmp_path):
    # Isolate transcript/archive dirs so tests never write into shared TEST_LOCALAPPDATA (#102)
    monkeypatch.setattr(HISTORY_CONFIG, "transcripts_dir", str(tmp_path / "transcripts"))
    monkeypatch.setattr(HISTORY_CONFIG, "archive_dir", str(tmp_path / "archive"))
    # Short hold/fade so the test can watch the whole lifetime
    monkeypatch.setattr(prompt_bar_module.VISUAL_CONFIG, "response_card_hold_sec", 0.3)
    window = PromptBarWindow(EnginePool())
    window.response_card.fade_animation.setDuration(100)
    # The card pops up wherever it lands on the real desktop; if the real cursor sits there, Qt
    # delivers an Enter and the hover-pause holds the card open. Hover tests call enterEvent directly.
    hover_block = _BlockRealHover(window.response_card)
    window.response_card.installEventFilter(hover_block)
    yield window
    window.response_card.dismiss()
    window.response_card.close()
    window.response_card.deleteLater()
    window.close()
    window.deleteLater()
    window.engine_pool.shutdown()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    app.processEvents()


def pump(app, seconds):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def run_claude_turn(bar, pending_after=0):
    signals = bar.engine_pool.signals
    ctx = TurnContext(prompt="where")
    signals.turn_started.emit("claude", ctx)
    signals.done_received.emit("claude", "It's there. [POINT:none]", ctx)  # early answer
    signals.queue_changed.emit("claude", pending_after)                   # then `result` closes the turn


def test_answer_fades_even_when_queue_update_arrives_after_it(app, bar):
    run_claude_turn(bar)
    card = bar.response_card
    assert card.isVisible()
    assert card.body_text() == "It's there."
    assert card.auto_hide_timer.isActive()  # the late queue update must not cancel the hold
    pump(app, 0.9)
    assert not card.isVisible()
    assert card.windowOpacity() == 1.0      # reset for the next answer


def test_card_stays_while_queue_drains_then_fades(app, bar):
    signals = bar.engine_pool.signals
    run_claude_turn(bar, pending_after=1)
    card = bar.response_card
    pump(app, 0.9)
    assert card.isVisible()                 # next prompt is queued: keep showing progress
    ctx = TurnContext(prompt="next")
    signals.turn_started.emit("claude", ctx)
    signals.queue_changed.emit("claude", 0)
    signals.done_received.emit("claude", "Second answer. [POINT:none]", ctx)
    signals.queue_changed.emit("claude", 0)
    assert card.body_text() == "Second answer."
    pump(app, 0.9)
    assert not card.isVisible()


def test_queue_cancelled_after_answer_still_fades(app, bar):
    run_claude_turn(bar, pending_after=1)   # card in progress mode, waiting for the queued prompt
    bar.engine_pool.signals.queue_changed.emit("claude", 0)  # queue dropped (Shift+Esc) with no turn running
    card = bar.response_card
    assert card.auto_hide_timer.isActive()
    pump(app, 0.9)
    assert not card.isVisible()


def test_tags_only_reply_hides_card_and_banner_carries_the_text(app, bar):
    signals = bar.engine_pool.signals
    commands = queue.Queue()
    bar.command_queue = commands
    ctx = TurnContext(prompt="where")
    signals.turn_started.emit("claude", ctx)
    card = bar.response_card
    assert card.isVisible()                                  # progress while waiting
    signals.done_received.emit("claude", "[CAPTION:Open Settings from Start] [POINT:none]", ctx)
    signals.queue_changed.emit("claude", 0)
    assert not card.isVisible()                              # no "Done." card
    sent = []
    while not commands.empty():
        sent.append(commands.get_nowait())
    assert [c["action"] for c in sent] == ["caption"]        # text appears once, in the banner
    assert sent[0]["text"] == "Open Settings from Start"


def test_sentence_reply_still_shows_card_and_drops_duplicate_banner(app, bar):
    signals = bar.engine_pool.signals
    commands = queue.Queue()
    bar.command_queue = commands
    ctx = TurnContext(prompt="where")
    signals.turn_started.emit("claude", ctx)
    signals.done_received.emit("claude", "Open Settings from Start. [CAPTION:Open Settings from Start]", ctx)
    assert bar.response_card.isVisible()
    assert bar.response_card.body_text() == "Open Settings from Start."
    assert commands.empty()


def test_the_prompt_bars_overlay_commands_carry_the_frontline_owner(app, bar):
    """#081 A1b: every command the prompt bar queues for the overlay is stamped `frontline`."""
    signals = bar.engine_pool.signals
    commands = queue.Queue()
    bar.command_queue = commands
    ctx = TurnContext(prompt="where")
    signals.turn_started.emit("claude", ctx)
    signals.done_received.emit("claude", "[CLEAR] [CAPTION:Open Settings from Start] [POINT:none]", ctx)
    signals.queue_changed.emit("claude", 0)
    sent = []
    while not commands.empty():
        sent.append(commands.get_nowait())
    assert [c["action"] for c in sent] == ["clear", "caption"]
    assert [c["owner"] for c in sent] == ["frontline", "frontline"]


def test_click_dismisses_card(app, bar):
    run_claude_turn(bar)
    card = bar.response_card
    card.dismiss()
    assert not card.isVisible()
    assert not card.auto_hide_timer.isActive()
    assert card.fade_animation.state() != QPropertyAnimation.State.Running


def test_response_card_expands_from_thinking_to_multiline_answer(app, bar):
    """
    Backlog #030 AC #1 & #2:
    The card previously stayed at its 1-line progress height (63 px) after the answer arrived
    because adjustSize() read stale layout hints from the intermediate container widget.
    Now, the card calculates its exact required height via heightForWidth and expands immediately.
    """
    card = bar.response_card
    # 1. Live progress state
    card.show_response("agy", "Thinking...", duration_sec=0, status="Thinking... 1s")
    pump(app, 0.05)
    assert card.height() <= 65

    # 2. Multi-line answer arrives
    multiline_answer = (
        "Databricks provides a cloud platform that cleans, transforms, and analyzes massive "
        "datasets stored across your cloud accounts. It also offers collaborative workspaces "
        "for data teams to build automated pipelines and train machine learning models."
    )
    card.show_response("agy", multiline_answer, duration_sec=15, status="answered in 20s")
    pump(app, 0.05)

    content_w = card.width() - 24  # 536 px
    expected_body_h = card.body_label.heightForWidth(content_w)
    expected_total_h = 10 + card.header_label.sizeHint().height() + 6 + expected_body_h + 10

    assert card.height() == expected_total_h
    assert card.height() >= 90  # Confirms it is significantly taller than the 63 px 1-line clip
    assert card.body_text() == multiline_answer
    assert not card.scroll_area.verticalScrollBar().isVisible()


def test_response_card_caps_and_scrolls_on_huge_answers(app, bar):
    """
    Backlog #030 AC #3:
    Answers far longer than normal stay readable without overflowing off-screen.
    The card height caps at response_card_max_height and the scroll area activates.
    """
    card = bar.response_card
    huge_answer = "Databricks enterprise data lake analytics pipeline automation. " * 80
    card.show_response("agy", huge_answer, duration_sec=15, status="answered in 25s")
    pump(app, 0.05)

    assert card.height() <= prompt_bar_module.VISUAL_CONFIG.response_card_max_height
    assert card.scroll_area.verticalScrollBar().maximum() > 0


def test_response_card_leash_tracking_in_capsule_mode(app, bar, monkeypatch):
    card = bar.response_card
    card.set_card_mode(is_capsule=True)
    card.move(500, 400)
    card.leash_state.current_x = 500.0
    card.leash_state.current_y = 400.0
    card.show_response("agy", "Thinking...", duration_sec=0)

    assert card.leash_timer.isActive()

    # Cursor within 20px of card: stays still
    monkeypatch.setattr(prompt_bar_module.win32gui, "GetCursorPos", lambda: (510, 410))
    card._on_leash_tick()
    assert card.pos().x() == 500
    assert card.pos().y() == 400

    # Cursor pulled far away: card smoothly glides
    monkeypatch.setattr(prompt_bar_module.win32gui, "GetCursorPos", lambda: (1200, 400))
    card._on_leash_tick()
    assert card.pos().x() > 500

    card.dismiss()
    assert not card.leash_timer.isActive()


def test_handoff_card_placed_under_hud_stays_still(app, bar, monkeypatch):
    hud_anchor = (300, 120, 700, 434)
    bar.hand_off_text("Hand off from HUD", hud_anchor)
    card = bar.response_card

    expected_x = 300 + (700 - card.width()) // 2
    expected_y = 120 + 434 + 10
    assert card.isVisible()
    assert card.is_capsule_mode is False
    assert (card.pos().x(), card.pos().y()) == (expected_x, expected_y)

    # Under the HUD, leash timer must remain stopped
    assert not card.leash_timer.isActive()

    monkeypatch.setattr(prompt_bar_module.win32gui, "GetCursorPos", lambda: (1200, 400))
    card._on_leash_tick()
    assert card.pos().x() == expected_x
    assert card.pos().y() == expected_y
    card.dismiss()


def test_prompt_submission_initializes_card_leash_state(app, bar):
    bar.move(300, 200)
    bar.input_box.setText("Help with this button")
    bar.submit_prompt()

    card = bar.response_card
    assert card.is_capsule_mode is True
    assert card.leash_state.current_x == 300.0
    assert card.leash_state.current_y == 200.0
    assert card.pos().x() == 300
    assert card.pos().y() == 200
    card.dismiss()


def test_response_card_hover_pauses_and_resumes(app, bar):
    card = bar.response_card
    card.show_response("claude", "Read this important message", duration_sec=10.0)
    assert card.isVisible()
    assert card.auto_hide_timer.isActive()
    assert not card.is_hover_paused

    # Simulate mouse entering card
    card.enterEvent(None)
    assert not card.auto_hide_timer.isActive()
    assert card.is_hover_paused is True

    # Simulate mouse leaving card
    card.leaveEvent(None)
    assert card.is_hover_paused is False
    assert card.auto_hide_timer.isActive()

    card.dismiss()


def test_response_card_renders_math_and_recomputes_height_without_stealing_clicks(app, bar):
    from PyQt6.QtCore import Qt
    from src.chat_widget import MathTextView
    from src.math_render import shared_math_renderer

    card = bar.response_card
    assert isinstance(card.body_label, MathTextView)
    assert card.body_label.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert card.body_label.textInteractionFlags() == Qt.TextInteractionFlag.NoTextInteraction
    assert card.body_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert card.body_label.viewport().testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    math_reply = r"The sum is $$\sum_{k=1}^{n} \frac{1}{k^2} = \frac{\pi^2}{6}$$ and inline $x^2 + y^2 = r^2$."
    card.show_response("claude", math_reply, duration_sec=10.0)
    assert card.body_text() == math_reply

    shared_math_renderer().wait_for_idle(timeout=5.0)
    pump(app, 0.1)

    doc = card.body_label.document()
    imgs = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid() and frag.charFormat().isImageFormat():
                imgs.append(frag.charFormat().toImageFormat())
            it += 1
        block = block.next()
    assert len(imgs) == 2
    assert all(img.name().startswith("math:") for img in imgs)

    content_w = card.width() - 24
    expected_body_h = card.body_label.heightForWidth(content_w)
    expected_total_h = 10 + card.header_label.sizeHint().height() + 6 + expected_body_h + 10
    assert card.height() == expected_total_h
    card.dismiss()


# ---- the card's action line (#063 MM9, decision 11) ---------------------------------------------------


def _click(card, button=None):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    QTest.mouseClick(card, button or Qt.MouseButton.LeftButton)


def test_a_card_with_an_action_shows_a_line_and_a_click_runs_it_once_and_dismisses(app, bar):
    card = bar.response_card
    ran = []
    card.show_response("claude", "The short answer.", duration_sec=5.0,
                       action_text="A longer answer is available.", on_action=lambda: ran.append(1))
    assert card.isVisible() and card.action_label.isVisible()
    assert card.action_label.text() == "A longer answer is available."
    assert card.body_text() == "The short answer."
    _click(card)
    assert ran == [1] and not card.isVisible()
    assert card._on_action is None
    card.show()  # a click on a card that was dismissed and shown again, with nothing set
    _click(card)
    assert ran == [1]


def test_a_card_without_an_action_dismisses_on_click_as_before(app, bar):
    card = bar.response_card
    card.show_response("claude", "Just an answer.", duration_sec=5.0)
    assert not card.action_label.isVisible() and card._on_action is None
    _click(card)
    assert not card.isVisible()


def test_an_action_text_without_an_action_shows_no_line(app, bar):
    card = bar.response_card
    card.show_response("claude", "Answer.", duration_sec=5.0, action_text="Click me")
    assert not card.action_label.isVisible() and card._on_action is None
    card.show_response("claude", "Answer.", duration_sec=5.0, action_text="", on_action=lambda: None)
    assert not card.action_label.isVisible() and card._on_action is None


def test_only_a_left_click_runs_the_action_any_click_dismisses(app, bar):
    from PyQt6.QtCore import Qt
    card = bar.response_card
    ran = []
    card.show_response("claude", "Answer.", duration_sec=5.0, action_text="Line", on_action=lambda: ran.append(1))
    _click(card, Qt.MouseButton.RightButton)
    assert ran == [] and not card.isVisible()


def test_a_later_show_response_without_an_action_leaves_no_stale_action(app, bar):
    card = bar.response_card
    ran = []
    card.show_response("claude", "Answer.", duration_sec=5.0, action_text="Line", on_action=lambda: ran.append(1))
    card.show_response("claude", "Answer.", duration_sec=0, status="Thinking... 3s")  # live progress
    assert not card.action_label.isVisible() and card._on_action is None
    _click(card)
    assert ran == []


def test_the_action_line_is_part_of_the_cards_height(app, bar):
    card = bar.response_card
    card.show_response("claude", "Short.", duration_sec=5.0)
    plain_height = card.height()
    card.show_response("claude", "Short.", duration_sec=5.0,
                       action_text="A longer answer is coming in the HUD. Click to open it.",
                       on_action=lambda: None)
    app.processEvents()
    assert card.height() > plain_height
    card.container.layout().activate()
    line = card.action_label.geometry()
    assert line.height() > 0 and line.bottom() <= card.container.height()  # not clipped
    assert card.action_label.geometry().top() >= card.scroll_area.geometry().bottom()  # under the body


def test_an_action_that_raises_does_not_escape_the_click(app, bar, capsys):
    card = bar.response_card

    def boom():
        raise RuntimeError("nope")

    card.show_response("claude", "Answer.", duration_sec=5.0, action_text="Line", on_action=boom)
    _click(card)
    assert not card.isVisible()
    assert "The response card's action failed: nope" in capsys.readouterr().out


def test_the_card_with_an_action_still_takes_no_focus_and_is_not_click_through(app, bar):
    from PyQt6.QtCore import Qt
    card = bar.response_card
    card.show_response("claude", "Answer.", duration_sec=5.0, action_text="Line", on_action=lambda: None)
    assert card.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert not card.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert card.action_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)  # the click reaches the card
    assert not card.action_label.hasFocus() and not card.isActiveWindow()


def test_the_card_reports_its_action_and_can_withdraw_it_keeping_the_answer(app, bar):
    card = bar.response_card
    assert card.action() is None
    ran = []
    card.show_response("claude", "Short.", duration_sec=5.0, action_text="The line", on_action=lambda: ran.append(1))
    text, callback = card.action()
    assert text == "The line"
    with_line = card.height()
    card.clear_action()
    assert card.action() is None and not card.action_label.isVisible()
    assert card.isVisible() and card.body_text() == "Short."
    assert card.height() < with_line  # the space the line took is given back
    _click(card)
    assert ran == []  # the withdrawn click does nothing
    card.clear_action()  # and withdrawing twice, or with nothing, is harmless


# ---- the middle-man's single-sentence card (#063 MM5b, decision 14) -----------------------------------


def test_show_middleman_card_shows_middleman_header_and_body(app, bar):
    bar.show_middleman_card("Here is the element.")
    card = bar.response_card
    assert card.isVisible()
    assert card.body_text() == "Here is the element."
    assert "Middle-man" in card.header_label.text()
    assert "#9184d9" in card.header_label.text()
    assert card.auto_hide_timer.isActive()
    assert card.auto_hide_timer.interval() == int(prompt_bar_module.VISUAL_CONFIG.response_card_hold_sec * 1000)


def test_show_middleman_card_placement_with_and_without_hud(app, bar):
    from PyQt6.QtCore import QRect

    class MockHud:
        def __init__(self, visible=True):
            self._visible = visible

        def isVisible(self):
            return self._visible

        def geometry(self):
            return QRect(100, 200, 300, 400)

    # 1. Without HUD or HUD not visible -> placed at capsule position
    bar.hud = None
    bar.move(50, 60)
    bar.show_middleman_card("At capsule")
    card = bar.response_card
    assert card.x() == 50 and card.y() == 60
    assert card.is_capsule_mode is True

    # 2. With HUD not visible -> placed at capsule position
    bar.hud = MockHud(visible=False)
    bar.move(70, 80)
    bar.show_middleman_card("At capsule again")
    assert card.x() == 70 and card.y() == 80
    assert card.is_capsule_mode is True

    # 3. With HUD visible -> placed beneath HUD anchor
    bar.hud = MockHud(visible=True)
    bar.show_middleman_card("Under HUD")
    assert card.is_capsule_mode is False
    assert card.x() == 100 + (300 - card.width()) // 2
    assert card.y() == 610


def test_show_middleman_card_suppressed_when_frontline_capsule_turn_running_or_queued(app, bar):
    card = bar.response_card

    # 1. Frontline turn running on capsule: suppressed
    bar.turn_surface = "capsule"
    bar.turn_started_at = time.time()
    bar.queued_count = 0
    bar.show_middleman_card("Suppressed because running")
    assert not card.isVisible()

    # 2. Frontline prompts queued on capsule: suppressed
    bar.turn_started_at = None
    bar.queued_count = 2
    bar.show_middleman_card("Suppressed because queued")
    assert not card.isVisible()

    # 3. HUD turn running: NOT suppressed
    bar.turn_surface = "hud"
    bar.turn_started_at = time.time()
    bar.queued_count = 0
    bar.show_middleman_card("Not suppressed on hud turn")
    assert card.isVisible()
    assert card.body_text() == "Not suppressed on hud turn"
    card.dismiss()

    # 4. Turn finished and queue empty: NOT suppressed
    bar.turn_surface = "capsule"
    bar.turn_started_at = None
    bar.queued_count = 0
    bar.show_middleman_card("Shown now")
    assert card.isVisible()
    assert card.body_text() == "Shown now"


def test_show_middleman_card_dismiss_on_click_and_no_focus(app, bar):
    from PyQt6.QtCore import Qt
    card = bar.response_card
    bar.show_middleman_card("Dismiss me")
    assert card.isVisible()
    assert card.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert not card.hasFocus()
    _click(card)
    assert not card.isVisible()


def test_show_middleman_card_ignores_empty_or_whitespace_text(app, bar):
    card = bar.response_card
    bar.show_middleman_card("")
    assert not card.isVisible()
    bar.show_middleman_card("   \n  ")
    assert not card.isVisible()


def test_response_card_paragraph_and_list_margins(app, bar):
    """#160: ResponseCard body preserves 6px paragraph and list-item block margins and token pixel size."""
    from PyQt6.QtGui import QFontInfo
    from src.theme import FONT_SIZE_XL

    card = bar.response_card
    try:
        card.show_response(
            "claude",
            "Paragraph one.\n\nParagraph two.\n\n- Item one\n- Item two",
        )
        assert QFontInfo(card.body_label.font()).pixelSize() == FONT_SIZE_XL
        doc = card.body_label.document()
        margins = []
        block = doc.begin()
        while block.isValid():
            if block.text().strip():
                bf = block.blockFormat()
                margins.append((block.text().strip(), bf.topMargin(), bf.bottomMargin()))
            block = block.next()
        assert len(margins) == 4
        for text, top, bottom in margins:
            assert top == 6.0, f"{text!r} topMargin={top}"
            assert bottom == 6.0, f"{text!r} bottomMargin={bottom}"
    finally:
        card.dismiss()


def test_response_card_wraps_long_code_lines(app, bar):
    """#161 N2 / #125: ResponseCard wraps long code lines instead of clipping horizontally."""
    card = bar.response_card
    try:
        long_tok = "x" * 240
        card.show_response("claude", f"```python\nval = '{long_tok}'\n```")
        app.processEvents()
        doc = card.body_label.document()
        vw = float(card.body_label.viewport().width() or card.body_label.width())
        assert vw > 0
        assert doc.size().width() <= vw + 2.0
        block = doc.begin()
        while block.isValid():
            assert not block.blockFormat().nonBreakableLines()
            block = block.next()
    finally:
        card.dismiss()


def test_response_card_leash_tick_logs_cursor_error_once(app, bar, monkeypatch, capsys):
    """#147 P1: a repeating leash-tick failure logs one fixed line (type only, no exception text)."""
    import src.prompt_bar as pb
    import src.transcript as tr

    monkeypatch.setattr(tr, "_logged_failures", set())

    def fail_cursor():
        raise RuntimeError("secret per-event detail")

    monkeypatch.setattr(pb.win32gui, "GetCursorPos", fail_cursor)
    card = bar.response_card
    try:
        card.set_card_mode(is_capsule=True, width=420)
        card.show_response("claude", "Hello.", duration_sec=5.0)
        capsys.readouterr()
        for _ in range(5):
            card._on_leash_tick()
        lines = [
            ln for ln in capsys.readouterr().out.splitlines()
            if "ResponseCard._on_leash_tick GetCursorPos failed" in ln
        ]
        assert len(lines) == 1
        assert "(RuntimeError)" in lines[0]
        assert "secret per-event detail" not in lines[0]
    finally:
        card.dismiss()


