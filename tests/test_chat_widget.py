"""
Unit tests for ChatWidget and subcomponents (Phase 2, #045).
"""

import sys
import pytest
from PyQt6.QtCore import Qt, QEvent
from PyQt6.QtGui import QKeyEvent, QTextCursor
from PyQt6.QtWidgets import QApplication
from src.chat_widget import (
    AgentAvatar,
    ToolCallout,
    MessageBubble,
    TranscriptFeed,
    ChatComposer,
    ChatWidget,
    ChatTextEdit,
)
from src.orchestration import ledger
from src.orchestration.models import ApprovalStatus, ChatMessageRecord


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def test_agent_avatar(app):
    user_avatar = AgentAvatar("You", role="user")
    assert user_avatar.name == "You"
    assert user_avatar.role == "user"

    agy_avatar = AgentAvatar("AGY", role="orchestrator")
    assert agy_avatar.name == "AGY"

    claude_avatar = AgentAvatar("Claude", role="agent")
    assert claude_avatar.name == "Claude"


def test_tool_callout(app):
    tool = ToolCallout("shell · python test.py", status_text="exit 0", duration="1.2s")
    assert tool is not None
    assert tool.layout().count() == 3

    # Error status callout
    err_tool = ToolCallout("shell · npm run build", status_text="exit 1", duration="38s")
    assert err_tool is not None


def test_message_bubble(app):
    user_bubble = MessageBubble("You", "Testing chat message", timestamp="14:00", role="user")
    assert user_bubble.is_user is True

    agent_bubble = MessageBubble("Orchestrator", "Analyzing code", timestamp="14:01", role="agent")
    assert agent_bubble.is_user is False


def test_transcript_feed_and_scroll(app):
    feed = TranscriptFeed()
    assert feed.feed_layout.count() >= 1  # initial stretch

    feed.add_message("You", "Hello", role="user")
    feed.add_message("AGY", "Greetings", role="agent")
    assert feed.feed_layout.count() >= 3


def test_chat_composer_submission(app):
    composer = ChatComposer()
    messages = []
    composer.message_submitted.connect(messages.append)

    composer.input_field.setText("  Fix build issue  ")
    composer._submit()

    assert messages == ["Fix build issue"]
    assert composer.input_field.text() == ""


def test_chat_text_edit_multiline_and_submit(app):
    edit = ChatTextEdit()
    submits = []
    edit.submit_requested.connect(lambda: submits.append(True))
    edit.setText("Line 1")
    cursor = edit.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    edit.setTextCursor(cursor)

    # Shift+Enter inserts newline without submitting
    shift_enter = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    edit.keyPressEvent(shift_enter)
    assert edit.toPlainText() == "Line 1\n"
    assert submits == []

    # Enter triggers submit
    plain_enter = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    edit.keyPressEvent(plain_enter)
    assert submits == [True]


def test_chat_widget_full(app):
    chat = ChatWidget(demo=True)
    assert chat.widget_id == "chat"
    assert chat.widget_display_name == "Chat"
    assert chat.header.title_label.text() == "Agent Chat"

    # Verify initial messages populated
    assert chat.transcript_feed.feed_layout.count() >= 4

    # Test submitting a message
    chat.composer.input_field.setText("New test instruction")
    chat.composer._submit()
    # Ensure added to feed
    last_item = chat.transcript_feed.feed_layout.itemAt(chat.transcript_feed.feed_layout.count() - 2)
    assert last_item.widget() is not None
    assert isinstance(last_item.widget(), MessageBubble)
    assert last_item.widget().sender_name == "You"

    chat.close()


# ---------------------------------------------------------------------------
# SF6 (#038 O1 F2 review): the live path only renders channel == "run" messages
# ---------------------------------------------------------------------------


def test_on_chat_message_added_only_renders_the_run_channel(app):
    """chat_widget.py:1033 (at review time): on_chat_message_added() rendered every
    ChatMessageRecord state.py handed it, so mail and status entries -- which mirror to
    transcript.jsonl on their own channel, plan §4 Component A's "the mirror" -- landed in the
    Chat panel too. #038 O7: `transcript_feed` is the Run room by default, and only
    channel == "run" lands there; the other channels land in All (and a worker's in its room),
    covered by tests/test_chat_rooms_markdown.py."""
    chat = ChatWidget()
    before = chat.transcript_feed.feed_layout.count()

    chat.on_chat_message_added(
        ChatMessageRecord(
            message_id="MSG-1", seq=1, sender="orchestrator", text="mail body",
            ts="2026-01-01T00:00:00+00:00", role="agent", channel="mail",
        )
    )
    assert chat.transcript_feed.feed_layout.count() == before  # filtered out, not rendered

    chat.on_chat_message_added(
        ChatMessageRecord(
            message_id="MSG-2", seq=2, sender="orchestrator", text="status body",
            ts="2026-01-01T00:00:01+00:00", role="agent", channel="status",
        )
    )
    assert chat.transcript_feed.feed_layout.count() == before  # also filtered out

    chat.on_chat_message_added(
        ChatMessageRecord(
            message_id="MSG-3", seq=3, sender="orchestrator", text="run body",
            ts="2026-01-01T00:00:02+00:00", role="agent", channel="run",
        )
    )
    assert chat.transcript_feed.feed_layout.count() == before + 1  # the run-channel one renders

    chat.close()


# ---------------------------------------------------------------------------
# SF7 (#038 O1 F2 review): a second resolver must not crash the app
# ---------------------------------------------------------------------------


def test_resolve_survives_a_second_resolver_and_refreshes_the_card(app, tmp_path):
    """chat_widget.py:1055 (at review time): ChatPanel._resolve() called ledger.resolve_approval()
    with nothing catching its IllegalTransition -- a LedgerError subclass, raised when a WAITING
    approval has already moved on (a double-click, or an operator click racing a timeout or
    another operator). That crashed the app. _resolve() now catches LedgerError (which
    IllegalTransition subclasses), shows "Already resolved" on the card immediately, then
    refreshes it from the ledger's real state -- proven here by resolving APPROVED first and
    DENIED second: the card must end up reflecting APPROVED (what actually won), not a generic
    "denied" or a crash."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    approval_id = ledger.request_approval(
        run.run_id, "rm -rf build/", "clean before rebuild", "orchestrator", runs_root=tmp_path
    )
    approval = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)

    chat = ChatWidget()
    chat.set_run_context(run.run_id, runs_root=tmp_path)
    chat.on_approval_requested(approval)
    card = chat._approval_cards[approval_id]

    chat._resolve(approval_id, ApprovalStatus.APPROVED, "once")  # first resolver: wins
    resolved = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)
    assert resolved.status == ApprovalStatus.APPROVED

    chat._resolve(approval_id, ApprovalStatus.DENIED, None)  # second resolver: must not crash

    still_approved = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)
    assert still_approved.status == ApprovalStatus.APPROVED  # the ledger's CAS refused the second
    assert "approved" in card.status_label.text().lower()  # card refreshed to match, not stuck

    chat.close()


def test_resolve_survives_an_oserror_from_the_ledger(app, tmp_path, monkeypatch):
    """#038 O1 S2 nit: the SQLite layer wraps sqlite3.Error as LedgerError, but a disk-level
    failure during WAL I/O can still surface as a plain OSError that never becomes a LedgerError.
    _resolve() now catches OSError too, alongside LedgerError -- proven by forcing
    resolve_approval() to raise OSError and checking the app doesn't crash and the card still ends
    up reflecting the ledger's real (untouched) state."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    approval_id = ledger.request_approval(
        run.run_id, "rm -rf build/", "clean before rebuild", "orchestrator", runs_root=tmp_path
    )
    approval = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)

    chat = ChatWidget()
    chat.set_run_context(run.run_id, runs_root=tmp_path)
    chat.on_approval_requested(approval)
    card = chat._approval_cards[approval_id]

    def _raise_oserror(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(ledger, "resolve_approval", _raise_oserror)

    chat._resolve(approval_id, ApprovalStatus.APPROVED, "once")  # must not raise

    still_waiting = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)
    assert still_waiting.status == ApprovalStatus.WAITING  # the write never actually happened
    assert card.status_label.text()  # the card was updated (not left mid-render) and not crashed

    chat.close()


# ---- #063 MM4 step 3: a formula that isn't ready is a neutral mark while an answer streams ---------------


import hashlib  # noqa: E402

from PyQt6.QtCore import QObject, pyqtSignal  # noqa: E402
from PyQt6.QtGui import QFont, QImage, QTextCharFormat  # noqa: E402

from src.chat_widget import PENDING_MATH_MARK, MathTextView, markdown_document  # noqa: E402

pytestmark = pytest.mark.medium


class FakeMathRenderer(QObject):
    """A renderer that answers when told to: `request` returns None until a source is in `ready`
    (every source with `all_ready`), a source in `failed` never renders. `rendered` is emitted by the
    test, the way the real one emits it from its worker."""

    rendered = pyqtSignal(object)

    def __init__(self, *, all_ready=False, ready=(), failed=()):
        super().__init__()
        self.all_ready = all_ready
        self.ready = set(ready)
        self.failed = set(failed)

    def request(self, source, display, font=None, colour="#e9e9ed", dpr=1.0):
        if source in self.failed or not (self.all_ready or source in self.ready):
            return None
        image = QImage(24, 12, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0xFF00AA00)
        image.vertical_alignment = QTextCharFormat.VerticalAlignment.AlignMiddle
        return image

    def is_failed(self, key):
        return key[0] in self.failed


def _font():
    font = QFont("Segoe UI")
    font.setPointSizeF(9.5)
    return font


PLAIN_SAMPLE = "Hello **world**, a [link](https://example.com).\n\n- one\n- two\n\n> quoted"
MATH_SAMPLE = "Inline $x^2$ and \\(y\\) here.\n\n$$\nz = 1\n$$\n\nThen text."


def _digest(doc) -> tuple:
    html = doc.toHtml()
    return len(html), hashlib.sha256(html.encode("utf-8")).hexdigest()


def test_markdown_documents_html_is_what_it_was_before_the_pending_mark_existed(app):
    """The pins were taken from the code of the commit before the keyword was added, on a plain text
    and on a text with math (not ready, then ready). The default draws a pending formula as its source."""
    expected = {
        "plain": (1223, "2a625b7d44343d2cfafc44f9c8b85e36fe1e7bc994012a9f5bf43c8fcf5af8f5"),
        "pending": (1579, "3c0b72f148f8935cc39b7b0e2c75406c97555a00bf1302aa85dd540c8f76afb0"),
        "ready": (1194, "76fb564b22d21f7d4039c4a509286d22f75a073c0ec62fd473d38bb1480758d7"),
    }
    cases = {
        "plain": (PLAIN_SAMPLE, FakeMathRenderer()),
        "pending": (MATH_SAMPLE, FakeMathRenderer()),
        "ready": (MATH_SAMPLE, FakeMathRenderer(all_ready=True)),
    }
    for name, (text, renderer) in cases.items():
        assert _digest(markdown_document(text, _font(), renderer=renderer)) == expected[name], name
        # the keyword left off, or off explicitly, is the same document
        assert _digest(markdown_document(text, _font(), renderer=renderer, pending_mark=False)) == expected[name]
    pending = markdown_document(MATH_SAMPLE, _font(), renderer=FakeMathRenderer())
    assert "x^2" in pending.toPlainText() and PENDING_MATH_MARK not in pending.toPlainText()


def test_a_pending_formula_is_a_neutral_mark_and_never_its_source_while_streaming(app):
    renderer = FakeMathRenderer()
    doc = markdown_document(MATH_SAMPLE, _font(), renderer=renderer, pending_mark=True)
    text = doc.toPlainText()
    assert "x^2" not in text and "z = 1" not in text and "$" not in text and "\\(" not in text
    assert text.count(PENDING_MATH_MARK) == 3  # the inline, the \( \) and the display formula
    assert len(doc.pending_math_keys) == 3  # the view redraws when each image arrives
    assert "Inline" in text and "Then text." in text  # the text around them is untouched


def test_a_ready_formula_is_drawn_the_same_with_or_without_the_keyword(app):
    renderer = FakeMathRenderer(all_ready=True)
    with_mark = markdown_document(MATH_SAMPLE, _font(), renderer=renderer, pending_mark=True)
    assert PENDING_MATH_MARK not in with_mark.toPlainText()
    assert _digest(with_mark) == _digest(markdown_document(MATH_SAMPLE, _font(), renderer=renderer))
    assert not with_mark.pending_math_keys


def test_a_failed_formula_still_shows_its_source_because_it_will_never_render(app):
    renderer = FakeMathRenderer(failed={"x^2"})
    for pending_mark in (False, True):
        doc = markdown_document("Broken $x^2$ formula.", _font(), renderer=renderer, pending_mark=pending_mark)
        assert "$x^2$" in doc.toPlainText() and PENDING_MATH_MARK not in doc.toPlainText()
        assert not doc.pending_math_keys


def test_a_long_inline_formula_whose_pieces_are_not_ready_is_a_mark_too(app):
    """A formula wider than the view is split at its relations; while its pieces render it is a mark."""
    source = "a + b = c + d = e + f"
    renderer = FakeMathRenderer(ready={source})  # the whole formula is ready, its pieces are not
    doc = markdown_document(f"Wide ${source}$ here.", _font(), renderer=renderer, max_width=10.0, pending_mark=True)
    assert source not in doc.toPlainText() and "=" not in doc.toPlainText()
    assert PENDING_MATH_MARK in doc.toPlainText() and doc.pending_math_keys
    plain = markdown_document(f"Wide ${source}$ here.", _font(), renderer=renderer, max_width=10.0)
    assert f"${source}$" in plain.toPlainText()


def test_a_streaming_view_draws_the_formula_when_its_image_arrives_and_a_finished_view_is_unchanged(app):
    renderer = FakeMathRenderer()
    streaming = MathTextView("Then $x^2$ is big.", renderer=renderer, pending_mark=True)
    finished = MathTextView("Then $x^2$ is big.", renderer=renderer)
    assert PENDING_MATH_MARK in streaming.document().toPlainText()
    assert "$x^2$" in finished.document().toPlainText()  # the default: the source, as it always was
    assert streaming.pending_mark is True and finished.pending_mark is False

    renderer.ready.add("x^2")
    for key in list(streaming._pending_keys):
        renderer.rendered.emit(key)
    text = streaming.document().toPlainText()
    assert PENDING_MATH_MARK not in text and "x^2" not in text and "<img" in streaming.document().toHtml()
    assert streaming.markdown_source == "Then $x^2$ is big."  # the source text is kept for copying

    cursor = streaming.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    streaming.setTextCursor(cursor)
    assert "$x^2$" in streaming.createMimeDataFromSelection().text()  # LaTeX kept on copy, as before


def test_pending_mark_can_be_set_or_updated_on_existing_view(app):
    renderer = FakeMathRenderer()
    view = MathTextView("Then $x^2$ is big.", renderer=renderer, pending_mark=False)
    assert "$x^2$" in view.document().toPlainText()
    assert view.pending_mark is False

    # Setting pending_mark property rebuilds the document with pending mark
    view.pending_mark = True
    assert view.pending_mark is True
    assert PENDING_MATH_MARK in view.document().toPlainText()
    assert "$x^2$" not in view.document().toPlainText()

    # set_markdown can also specify or toggle pending_mark
    view.set_markdown("Now $y^3$ arrives.", pending_mark=False)
    assert view.pending_mark is False
    assert "$y^3$" in view.document().toPlainText()

    view.set_markdown("Now $y^3$ arrives.", pending_mark=True)
    assert view.pending_mark is True
    assert PENDING_MATH_MARK in view.document().toPlainText()
    assert "$y^3$" not in view.document().toPlainText()

