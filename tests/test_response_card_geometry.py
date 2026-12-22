"""Real-window geometry regression tests for ResponseCard (#128).

Verifies that ResponseCard's Qt widget height matches its native Win32 HWND
height (`win32gui.GetWindowRect`) and never drops below `layout.minimumSize().height()`
across Thinking, 1 px leash moves, and 1-/2-/3-line replies on 1- and 2-line prompts.
Also verifies that a hidden card does not register a native HWND in WindowStack.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

from src.cli_session import TurnContext
from src.conversation import Conversations
import src.prompt_bar as pb
from test_prompt_bar_transcript import Bar

pytestmark = [
    pytest.mark.medium,
    pytest.mark.skipif(sys.platform != "win32", reason="Win32 GetWindowRect check"),
]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _native_height(hwnd: int) -> int:
    import win32gui

    _l, t, _r, b = win32gui.GetWindowRect(hwnd)
    return b - t


def _pump(app: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        app.processEvents()


def _assert_interior_layout(
    card: pb.ResponseCard, label: str, *, expect_scroll: bool = False
) -> None:
    content_w = max(100, card.width() - 24)
    body_needed_h = card.body_label.set_text_width(content_w)
    sc_h = card.scroll_area.height()

    for attr in ("meta_label", "status_label", "header_label", "action_label"):
        lbl = getattr(card, attr)
        if not lbl.isHidden():
            hint_h = lbl.sizeHint().height()
            assert lbl.height() <= hint_h + 2, (
                f"{label}: {attr} height {lbl.height()} > sizeHint().height() + 2 ({hint_h + 2})"
            )

    sb = card.scroll_area.verticalScrollBar()
    if expect_scroll:
        assert sb.isVisible() and sb.maximum() > 0, (
            f"{label}: expected visible vertical scrollbar on long reply"
        )
        assert sc_h >= 450, (
            f"{label}: scroll_area height {sc_h} starved of spare height (expected >= 450)"
        )
    else:
        assert sc_h >= body_needed_h, (
            f"{label}: scroll_area height {sc_h} < body_needed_h {body_needed_h}"
        )


def _assert_geometry_matches(
    app: QApplication, card: pb.ResponseCard, label: str, *, expect_scroll: bool = False
) -> None:
    _pump(app)
    hwnd = int(card.winId())
    layout_min_h = card.layout.minimumSize().height()
    qt_h = card.height()
    native_h = _native_height(hwnd)
    assert qt_h >= layout_min_h, f"{label}: qt_h {qt_h} < layout.minimumSize().height() {layout_min_h}"
    assert qt_h == native_h, f"{label}: qt_h {qt_h} != native_h {native_h}"
    _assert_interior_layout(card, label, expect_scroll=expect_scroll)


@pytest.mark.parametrize(
    "prompt_label,prompt_text",
    [
        ("1-line-prompt", "Draw a closed triangle round the export button"),
        ("2-line-prompt", "Mark the save button and draw an arrow from it up to the dialog title"),
    ],
)
def test_response_card_height_matches_native_across_turns(app, prompt_label, prompt_text):
    convs = Conversations()
    thread = convs.timeline()
    ctx = TurnContext(prompt=prompt_text, surface="capsule")
    thread.add_prompt(ctx, "claude")
    exchange = thread.get(ctx.exchange_id)

    card = pb.ResponseCard()
    try:
        card.set_card_mode(is_capsule=True, width=420)
        card.move(300, 300)
        # Force HWND creation before show, matching PromptBarWindow.show_bar() -> restack_layers().
        card.winId()

        # Thinking
        card.show_response(
            "claude",
            "Thinking...",
            duration_sec=0,
            status="Thinking... · <1s",
            exchange=exchange,
            meta="",
        )
        _assert_geometry_matches(app, card, f"{prompt_label}:Thinking")

        # 1 px leash move during Thinking
        card.move(card.x() + 1, card.y())
        _assert_geometry_matches(app, card, f"{prompt_label}:Thinking+1px-move")

        # 1-line reply
        card.show_response(
            "claude",
            "[ARROW:10,10,50,50:x]",
            duration_sec=15.0,
            exchange=exchange,
            meta="Short · Frontline · shown on card · 2s",
        )
        _assert_geometry_matches(app, card, f"{prompt_label}:1-line-reply")

        # 2-line reply
        card.show_response(
            "claude",
            "The closed triangle encircles the Export button, ending back at its starting corner.",
            duration_sec=15.0,
            exchange=exchange,
            meta="Short · Frontline · shown on card · 5s",
        )
        _assert_geometry_matches(app, card, f"{prompt_label}:2-line-reply")

        # 3-line reply
        card.show_response(
            "claude",
            "A longer three-line explanation that grows the response card well above the layout minimum height to verify growth still works cleanly.",
            duration_sec=15.0,
            exchange=exchange,
            meta="Short · Frontline · shown on card · 4s",
        )
        _assert_geometry_matches(app, card, f"{prompt_label}:3-line-reply")

        # Long scrolling reply
        long_reply = "\n\n".join(
            f"Paragraph {i}: This is a detailed multi-sentence explanation covering step {i} of the answer so that the response card exceeds max_h and must scroll."
            for i in range(1, 16)
        )
        card.show_response(
            "claude",
            long_reply,
            duration_sec=15.0,
            exchange=exchange,
            meta="Short · Frontline · shown on card · 8s",
        )
        _assert_geometry_matches(app, card, f"{prompt_label}:long-reply", expect_scroll=True)
    finally:
        card.close()


def test_response_card_legacy_no_exchange_geometry(app):
    """Legacy ResponseCard (no exchange_header) preserves native height and interior layout (#128)."""
    long_reply = "\n\n".join(
        f"Paragraph {i}: This is a detailed multi-sentence explanation covering step {i} of the answer so that the response card exceeds max_h and must scroll."
        for i in range(1, 16)
    )
    replies = [
        ("1-line", "Done.", False),
        ("2-line", "The closed triangle encircles the Export button, ending back at its starting corner.", False),
        ("3-line", "A longer three-line explanation that grows the response card well above the layout minimum height to verify growth still works cleanly.", False),
        ("long-reply", long_reply, True),
    ]
    card = pb.ResponseCard()
    try:
        card.set_card_mode(is_capsule=True, width=420)
        card.move(300, 300)
        for label, text, expect_scroll in replies:
            card.show_response("claude", text, duration_sec=15.0)
            _assert_geometry_matches(app, card, f"legacy:{label}", expect_scroll=expect_scroll)
    finally:
        card.close()


def test_hidden_card_stack_source_returns_zero_false(app, tmp_path, monkeypatch):
    """The 'card' stack registration returns (0, False) while hidden so restack_layers never forces winId()."""
    b = Bar(app, tmp_path, monkeypatch)
    try:
        w = b.window
        card_source = w.stack._sources["card"]
        assert not w.response_card.isVisible()
        assert card_source() == (0, False)
        assert not w.response_card.testAttribute(pb.Qt.WidgetAttribute.WA_WState_Created)
    finally:
        b.close()
