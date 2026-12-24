"""Tests for ResponseCard exchange display and capsule mode width (#114 P4)."""
# QT_QPA_PLATFORM: desktop-only (measured 2026-12-23, 1/16 failed offscreen:
# test_card_font_and_status_style; font/style metrics differ from Win32; #151).

import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.cli_session import TurnContext
from src.conversation import Part
from src.exchange_parts import format_duration, format_part_header
from src.pointing import ScreenCapture
from test_prompt_bar_transcript import Bar

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def bar(app, tmp_path, monkeypatch):
    b = Bar(app, tmp_path, monkeypatch)
    yield b
    b.close()


def test_card_shows_exchange_after_turn_started_and_engine_done(bar):
    """After _on_turn_started and _on_engine_done for a capsule turn:
    header_label hidden; the chip reads 'Capsule · claude'; the title is the prompt;
    meta_label reads 'Short · Frontline · shown on card · 2s'; the body is the answer;
    status_label hidden; no 'answered in' anywhere."""
    w = bar.window
    card = w.response_card
    try:
        context = TurnContext(prompt="What is the capital of France?", surface="capsule")
        w.thread.add_prompt(context, "claude")
        w._on_turn_started("claude", context=context)
        w.turn_started_at = time.time() - 2.0
        w._on_engine_done("claude", "Paris is the capital of France.", context=context)

        assert card.isVisible()
        assert card.header_label.isHidden()
        assert not card.exchange_header.isHidden()
        assert card.exchange_header.surface_chip.text() == "Capsule · claude"
        assert card.exchange_header.prompt_label.text() == "What is the capital of France?"
        assert not card.meta_label.isHidden()
        assert card.meta_label.text() == "Short · Frontline · shown on card · 2s"
        assert card.body_text() == "Paris is the capital of France."
        assert card.status_label.isHidden()

        assert "answered in" not in card.header_label.text()
        assert "answered in" not in card.meta_label.text()
        assert "answered in" not in card.status_label.text()
        assert card.exchange_header.camera_mark.isHidden()

        # Capture test: with a capture the camera mark shows; without, not
        capture = ScreenCapture("/path/to/shot.jpg", 100, 100, 0, 0, 100, 100)
        context2 = TurnContext(prompt="Prompt with capture", capture=capture, surface="capsule")
        w.thread.add_prompt(context2, "claude")
        w._on_turn_started("claude", context=context2)
        w.turn_started_at = time.time() - 1.0
        w._on_engine_done("claude", "Answer with capture.", context=context2)

        assert not card.exchange_header.camera_mark.isHidden()
        assert card.exchange_header.camera_mark.text() == "📷"

        # The HUD's meta line for the same part equals the card's:
        ex2 = w.thread.get(context2.exchange_id)
        assert ex2 is not None
        reply_parts = [p for p in ex2.parts if p.kind == "reply"]
        assert len(reply_parts) == 1
        assert format_part_header(reply_parts[0]) == card.meta_label.text()
    finally:
        card.dismiss()


def test_render_progress_during_turn(bar):
    """_render_progress during a turn: the title is the prompt, status_label reads
    'Thinking... · 1m 15s', with ' · 2 queued' when two are queued."""
    w = bar.window
    card = w.response_card
    try:
        context = TurnContext(prompt="Compute pi", surface="capsule")
        w.thread.add_prompt(context, "claude")
        w._on_turn_started("claude", context=context)
        w.turn_started_at = time.time() - 75.0
        w.queued_count = 2
        w._render_progress()

        assert card.isVisible()
        assert card.header_label.isHidden()
        assert not card.exchange_header.isHidden()
        assert card.exchange_header.prompt_label.text() == "Compute pi"
        assert not card.status_label.isHidden()
        assert card.status_label.text() == "Thinking... · 1m 15s · 2 queued"
        assert card.meta_label.isHidden()
    finally:
        card.dismiss()


def test_queue_draining_retains_first_answer_and_second_status(bar):
    """A queue draining: the first answer up, the second turn started: the title stays
    the first prompt, the body the first answer, the status line the second turn's."""
    w = bar.window
    card = w.response_card
    try:
        # Turn 1 finishes
        context1 = TurnContext(prompt="First question", surface="capsule")
        w.thread.add_prompt(context1, "claude")
        w._on_turn_started("claude", context=context1)
        w.turn_started_at = time.time() - 4.0
        w._on_engine_done("claude", "First answer", context=context1)

        assert card.exchange_header.prompt_label.text() == "First question"
        assert card.body_text() == "First answer"

        # Turn 2 starts while queue drains (w.last_answer is still "First answer")
        context2 = TurnContext(prompt="Second question", surface="capsule")
        w.thread.add_prompt(context2, "claude")
        w.queued_count = 1
        w._on_turn_started("claude", context=context2)
        w.turn_started_at = time.time() - 10.0
        w._render_progress()

        assert card.exchange_header.prompt_label.text() == "First question"
        assert card.body_text() == "First answer"
        assert not card.status_label.isHidden()
        assert card.status_label.text() == "Thinking... · 10s · 1 queued"
    finally:
        card.dismiss()


def test_reshow_last_answer_keeps_exchange_meta_and_deeper(bar):
    """_reshow_last_answer keeps the exchange, the meta and a [DEEPER] line."""
    w = bar.window
    card = w.response_card
    try:
        context = TurnContext(prompt="Deeper question", surface="capsule")
        w.thread.add_prompt(context, "claude")
        w._on_turn_started("claude", context=context)
        w.turn_started_at = time.time() - 3.0
        w._on_engine_done("claude", "Deeper short reply", context=context)

        # Attach deeper action line
        action_ran = False

        def dummy_action():
            nonlocal action_ran
            action_ran = True

        card.action_label.setText("[DEEPER] Click for more")
        card.action_label.show()
        card._on_action = dummy_action

        w._reshow_last_answer("claude")

        assert card.isVisible()
        assert card.header_label.isHidden()
        assert not card.exchange_header.isHidden()
        assert card.exchange_header.prompt_label.text() == "Deeper question"
        assert card.meta_label.text() == "Short · Frontline · shown on card · 3s"
        assert card.action() is not None
        assert card.action()[0] == "[DEEPER] Click for more"
        assert not card.action_label.isHidden()
    finally:
        card.dismiss()


def test_on_engine_error(bar):
    """_on_engine_error: the title is the prompt, the meta 'Error · Frontline'."""
    w = bar.window
    card = w.response_card
    try:
        context = TurnContext(prompt="Failing question", surface="capsule")
        w.thread.add_prompt(context, "claude")
        w._on_turn_started("claude", context=context)
        w._on_engine_error("claude", "Connection refused", context=context)

        assert card.isVisible()
        assert card.header_label.isHidden()
        assert not card.exchange_header.isHidden()
        assert card.exchange_header.prompt_label.text() == "Failing question"
        assert not card.meta_label.isHidden()
        assert card.meta_label.text() == "Error · Frontline"
        assert "Error: Connection refused" in card.body_text()
        assert card.status_label.isHidden()
    finally:
        card.dismiss()


def test_no_exchange_cards_use_legacy_header(bar):
    """No exchange: show_middleman_card, _start_hand_off and _on_engine_done
    with a context the thread doesn't know show header_label and hide
    exchange_header, meta_label, status_label."""
    w = bar.window
    card = w.response_card
    try:
        # Case 1: show_middleman_card
        w.show_middleman_card("Middleman sentence here.")
        assert not card.header_label.isHidden()
        assert "Middle-man" in card.header_label.text()
        assert card.exchange_header.isHidden()
        assert card.meta_label.isHidden()
        assert card.status_label.isHidden()

        # Case 2: _start_hand_off
        w._start_hand_off("Orchestrator prompt", None, preface="Preface text", stage=True)
        assert not card.header_label.isHidden()
        assert "Orchestrator" in card.header_label.text()
        assert card.exchange_header.isHidden()
        assert card.meta_label.isHidden()
        assert card.status_label.isHidden()

        # Case 3: _on_engine_done with unknown context
        unknown_ctx = TurnContext(prompt="Unknown prompt", surface="capsule")
        w._card_exchange_id = None
        w._card_meta = ""
        w._on_engine_done("claude", "Answer for unknown context", context=unknown_ctx)
        assert not card.header_label.isHidden()
        assert "Claude" in card.header_label.text()
        assert card.exchange_header.isHidden()
        assert card.meta_label.isHidden()
        assert card.status_label.isHidden()
    finally:
        card.dismiss()


def test_mouse_click_on_title_dismisses_and_runs_action(bar):
    """A click (QTest.mouseClick) on the title's position dismisses the card and runs its action once."""
    w = bar.window
    card = w.response_card
    try:
        context = TurnContext(prompt="Click prompt", surface="capsule")
        w.thread.add_prompt(context, "claude")
        w._on_turn_started("claude", context=context)
        w._on_engine_done("claude", "Click answer", context=context)

        clicked = 0

        def on_action():
            nonlocal clicked
            clicked += 1

        card._on_action = on_action
        card.action_label.setText("[ACTION]")
        card.action_label.show()
        card.show()

        title_pos = card.exchange_header.prompt_label.mapTo(card, QPoint(5, 5))
        assert card.childAt(title_pos) not in (card.exchange_header, card.exchange_header.prompt_label)
        assert not (card.exchange_header.prompt_label.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse)
        QTest.mouseClick(card, Qt.MouseButton.LeftButton, pos=title_pos)

        assert not card.isVisible()
        assert clicked == 1
        assert card.action() is None
    finally:
        card.dismiss()


def test_title_wrapping_and_elision(bar):
    """A title wrapping to 3 lines: exchange_header.height() holds it at widths 420 and 900
    (prompt_label not clipped). A 5,000-character prompt with newlines: the title is at most 3 lines,
    ends in '…', and the body is still given height."""
    w = bar.window
    card = w.response_card
    try:
        wrapping_prompt = (
            "This is a detailed user prompt designed to wrap across three lines of text when "
            "displayed in the header label at both narrow and wide container widths to verify no clipping occurs."
        )

        for width in (420, 900):
            card.setFixedWidth(width)
            context = TurnContext(prompt=wrapping_prompt, surface="capsule")
            w.thread.add_prompt(context, "claude")
            w._on_turn_started("claude", context=context)
            w._on_engine_done("claude", "Short answer", context=context)

            content_w = max(100, width - 24)
            row_h = max(
                card.exchange_header.surface_chip.sizeHint().height(),
                card.exchange_header.time_label.sizeHint().height(),
                card.exchange_header.camera_mark.sizeHint().height(),
            )
            prompt_h = card.exchange_header.prompt_label.heightForWidth(content_w)
            assert card.exchange_header.height() >= row_h + 6 + prompt_h
            assert not card.exchange_header.prompt_label.isHidden()
            card.dismiss()

        # 5,000-character prompt with newlines
        huge_prompt = ("Line of prompt text with words\n" * 170) + "end."
        assert len(huge_prompt) >= 5000

        card.setFixedWidth(560)
        context_huge = TurnContext(prompt=huge_prompt, surface="capsule")
        w.thread.add_prompt(context_huge, "claude")
        w._on_turn_started("claude", context=context_huge)
        w._on_engine_done("claude", "Answer to huge prompt", context=context_huge)

        card.show()
        QApplication.processEvents()

        title_text = card.exchange_header.prompt_label.text()
        assert title_text.count("\n") <= 2
        assert "\r" not in title_text
        assert title_text.endswith("…")
        assert len(title_text) < 1000
        assert card.height() >= card.exchange_header.height() + 20

        prompt_label = card.exchange_header.prompt_label
        assert prompt_label.height() <= 3 * prompt_label.fontMetrics().lineSpacing()
        assert card.scroll_area.height() > 0
    finally:
        card.dismiss()


def test_response_card_width_modes(bar):
    """Tests capsule and HUD response card width sizing (#114 P4 Decision 8)."""
    w = bar.window
    card = w.response_card
    try:
        # The default response_card_min_width reads 420
        from src.config import CAPSULE_CONFIG
        assert CAPSULE_CONFIG.response_card_min_width == 420

        # _width 700: after _place_response_card() the card is 700 wide, at the capsule's x
        w.move(250, 300)
        w._width = 700
        w._place_response_card()
        assert card.width() == 700
        assert card.x() == w.pos().x()

        # _width 320: the card is 420
        w._width = 320
        w._place_response_card()
        assert card.width() == 420
        assert card.x() == w.pos().x()

        # _place_response_card(anchor=...): 560
        anchor = (100, 100, 800, 50)
        w._place_response_card(anchor=anchor)
        assert card.width() == 560

        # A card at 900 wide wraps its body at 876 (content_w)
        card.set_card_mode(is_capsule=True, width=900)
        assert card.width() == 900
        card.show_response("claude", "This is some test body text to verify wrapping width.", duration_sec=10)
        assert card.body_label._hint_width == 876.0
    finally:
        card.dismiss()


def test_response_card_height_with_meta_and_status(bar):
    """Card height equals sum of visible parts, spacing (6px each), and margins (10px top/bottom) (#114 P4 F7)."""
    w = bar.window
    card = w.response_card
    try:
        context = TurnContext(prompt="A test prompt for height calculation", surface="capsule")
        ex = w.thread.add_prompt(context, "claude")
        card.setFixedWidth(560)
        card.show_response(
            "claude",
            "A test body response sentence.",
            duration_sec=0,
            status="Thinking...",
            exchange=ex,
            meta="Short · Frontline · shown on card · 2s",
        )
        card.show()
        QApplication.processEvents()

        content_w = max(100, card.width() - 24)
        ex_h = card.exchange_header.heightForWidth(content_w)
        if ex_h < 0:
            ex_h = card.exchange_header.sizeHint().height()
        meta_h = card.meta_label.heightForWidth(content_w)
        if meta_h < 0:
            meta_h = card.meta_label.sizeHint().height()
        body_h = card.body_label.heightForWidth(content_w)
        status_h = card.status_label.heightForWidth(content_w)
        if status_h < 0:
            status_h = card.status_label.sizeHint().height()

        expected_h = 10 + ex_h + 6 + meta_h + 6 + body_h + 6 + status_h + 10
        assert card.minimumHeight() == expected_h
        assert card.maximumHeight() == expected_h
    finally:
        card.dismiss()


def test_cancelled_card_legacy_header_and_exchange(bar):
    """F3: Hand-off cancelled shows legacy Cancelled. card; cancel before turn starts shows exchange Cancelled. card."""
    w = bar.window
    card = w.response_card
    try:
        # Case 1: error, then handoff card, then queue to 0 -> legacy Cancelled.
        context_err = TurnContext(prompt="Old failing prompt", surface="capsule")
        w.thread.add_prompt(context_err, "claude")
        w._on_turn_started("claude", context=context_err)
        w._on_engine_error("claude", "Failed", context=context_err)
        card.dismiss()

        w.response_card.show_response("Frontline", "Handing this to the orchestrator...", duration_sec=0)
        assert not card.header_label.isHidden()
        assert card.exchange_header.isHidden()

        w.last_answer = ""
        w._on_queue_changed("claude", pending=[])

        assert not card.header_label.isHidden()
        assert card.exchange_header.isHidden()
        assert card.meta_label.isHidden()
        assert "Cancelled." in card.body_text()
        card.dismiss()

        # Case 2: cancel before turn starts -> exchange Cancelled.
        context_fresh = TurnContext(prompt="Fresh prompt to cancel", surface="capsule")
        w.thread.add_prompt(context_fresh, "claude")
        w._card_exchange_id = context_fresh.exchange_id
        w._card_meta = ""
        w.last_answer = ""
        w.turn_started_at = None
        w._render_progress()
        assert not card.exchange_header.isHidden()

        w._on_queue_changed("claude", pending=[])

        assert card.header_label.isHidden()
        assert not card.exchange_header.isHidden()
        assert card.exchange_header.prompt_label.text() == "Fresh prompt to cancel"
        assert "Cancelled." in card.body_text()
    finally:
        card.dismiss()


def test_card_font_and_status_style(bar):
    """Body font matches FONT_SIZE_XL (pointSizeF for markdown margins) and status label uses FONT_SIZE_SM (#114 P4 F7, #160)."""
    from PyQt6.QtGui import QFontInfo
    from src.theme import COLOR_ACCENT_STRONG, FONT_SIZE_SM, FONT_SIZE_XL
    w = bar.window
    card = w.response_card
    try:
        assert QFontInfo(card.body_label.font()).pixelSize() == FONT_SIZE_XL
        assert card.body_label.font().pointSizeF() == pytest.approx(FONT_SIZE_XL * 72.0 / 96.0)
        sheet = card.status_label.styleSheet()
        assert COLOR_ACCENT_STRONG in sheet
        assert f"{FONT_SIZE_SM}px" in sheet
    finally:
        card.dismiss()


def test_queued_prompt_does_not_take_running_title(bar, monkeypatch):
    """Prompt 2 queued during turn 1 must not take the running card's title (#114 P4 F1)."""
    w = bar.window
    card = w.response_card
    try:
        # Stub send_prompt so fake_claude.py does not finish turn 1 in the background and dequeue
        # turn 2 before line 474 under parallel CPU load (observed in #151 W1 Run 5).
        monkeypatch.setattr(w.engine_pool, "send_prompt", lambda *_a, **_kw: None)
        w.show_bar()
        w.input_box.setText("first prompt")
        w.submit_prompt()

        assert card.exchange_header.prompt_label.text() == "first prompt"

        monkeypatch.setattr(w.engine_pool, "is_busy", lambda: True)
        w.show_bar()
        w.input_box.setText("second prompt")
        w.submit_prompt()

        assert card.exchange_header.prompt_label.text() == "first prompt"
    finally:
        card.dismiss()


def test_card_stays_inside_desktop_at_right_edge(bar, monkeypatch):
    """Capsule of width 320 at the desktop's right edge clamps card inside desktop (#114 P4 F2)."""
    import src.prompt_bar as pb
    right = 1920
    monkeypatch.setattr(pb, "get_virtual_screen_geometry", lambda: (0, 0, right, 1080))
    w = bar.window
    card = w.response_card
    try:
        w._width = 320
        w.move(right - 10 - 320, 300)
        w._place_response_card()

        assert card.width() == 420
        assert card.x() + card.width() <= right - 10
        assert card.x() >= 10
        assert card.leash_state.current_x == float(card.x())
        assert card.leash_state.target_x == float(card.x())
    finally:
        card.dismiss()


def test_tags_only_reply_with_queued_prompt_hides_meta(bar):
    """Tags-only reply with a prompt queued hides meta_label (#114 P4 F4)."""
    w = bar.window
    card = w.response_card
    try:
        context = TurnContext(prompt="Point at it", surface="capsule")
        w.thread.add_prompt(context, "claude")
        w._on_turn_started("claude", context=context)

        w.queued_count = 1
        w._on_engine_done("claude", "[POINT:640,400:Save]", context=context)

        assert card.meta_label.isHidden()
        assert card.meta_label.text() == ""
    finally:
        w.queued_count = 0
        card.dismiss()


def test_card_title_elides_paths_and_long_token_within_3_lines(bar):
    """#123: Paths and unbroken long tokens wrap to at most 3 lines and show trailing ellipsis."""
    w = bar.window
    card = w.response_card
    try:
        paths = " ".join(r"C:\Projects\Automation\shadow-cursor\src\prompt_bar.py" for _ in range(30))
        ctx = TurnContext(prompt=paths, surface="capsule")
        w.thread.add_prompt(ctx, "claude")
        card.setFixedWidth(420)
        card.show_response("claude", "Answer", duration_sec=0.0, exchange=w.thread.get(ctx.exchange_id), meta="m")
        title_paths = card.exchange_header.prompt_label.text()
        assert title_paths.count("\n") <= 2
        assert title_paths.endswith("…")

        long_tok = "https://example.com/" + "a1b2c3d4" * 80
        ctx2 = TurnContext(prompt=long_tok, surface="capsule")
        w.thread.add_prompt(ctx2, "claude")
        card.show_response("claude", "Answer", duration_sec=0.0, exchange=w.thread.get(ctx2.exchange_id), meta="m")
        title_tok = card.exchange_header.prompt_label.text()
        assert title_tok.count("\n") <= 2
        assert title_tok.endswith("…")
    finally:
        card.dismiss()
