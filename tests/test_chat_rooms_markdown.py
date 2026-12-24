"""
#038 O7 step R2 (internal notes decisions 9-11a): the Chat panel's rooms (Run, one per
worker, All) with unread counts; the composer only in Run; a failed fallback write shown as "Not
sent"; and Markdown in every message bubble, with agent text treated as untrusted (no raw HTML,
no image ever loaded, links opened only on a click and only for http/https, math kept literal).

Widgets only (no window is shown); a temp ledger where a run is needed.
Run: python -m pytest tests/test_chat_rooms_markdown.py
"""
# QT_QPA_PLATFORM: offscreen-safe (measured 2026-12-23, 37/37 passed; #151).

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import threading
import time

import pytest
from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QFont, QTextDocument, QTextFormat
from PyQt6.QtWidgets import QApplication

import src.chat_widget as chat_module
from src.chat_widget import (
    ALL_ROOM_LINE,
    WORKER_ROOM_LINE,
    ChatMarkdownLabel,
    ChatWidget,
    MathTextView,
    MessageBubble,
    markdown_document,
    open_chat_link,
)
from src.math_render import MathRenderer, render as render_math_image, shared_math_renderer
from src.orchestration import ledger
from src.orchestration.models import ChatMessageRecord, WorkerRecord

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def chat(app):
    widget = ChatWidget()
    widget.set_run_context("run-0001", None)
    yield widget
    widget.close()


def msg(seq, channel, text, sender="orchestrator", role="agent"):
    return ChatMessageRecord(message_id=f"MSG-{seq:04d}", seq=seq, sender=sender, text=text,
                             ts="2026-09-27T10:00:00+00:00", role=role, channel=channel)


def bubbles(feed):
    layout = feed.feed_layout
    widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
    return [w for w in widgets if isinstance(w, MessageBubble)]


def texts(feed):
    return [b.text_label.markdown_source for b in bubbles(feed)]


def _wait_for_math(app, view=None, renderer=None, timeout=5.0):
    r = renderer or shared_math_renderer()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r.wait_for_idle(timeout=0.05)
        app.processEvents()
        if view is None or not view._pending_keys:
            app.processEvents()
            return
        time.sleep(0.01)


def _image_formats(doc):
    out = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid() and frag.charFormat().isImageFormat():
                out.append(frag.charFormat().toImageFormat())
            it += 1
        block = block.next()
    return out


WID = "w-run-0001-1"


# ---------------------------------------------------------------------------
# Rooms (decision 9)
# ---------------------------------------------------------------------------


def test_messages_land_in_the_room_of_their_channel_and_in_all(chat):
    chat.on_worker_added(WorkerRecord(worker_id=WID, name="Patch Author", role="author"))
    worker_room = f"worker:{WID}"
    assert chat.room_buttons[worker_room].text() == "Patch Author"

    chat.on_chat_message_added(msg(1, "run", "to you"))
    chat.on_chat_message_added(msg(2, worker_room, "do the thing"))
    chat.on_chat_message_added(msg(3, WID, "halfway", sender=WID))  # an older progress row: bare id
    chat.on_chat_message_added(msg(4, "status", "T-1: pending -> in_progress", sender="system"))
    chat.on_chat_message_added(msg(5, "mail", "an old mail row"))

    assert texts(chat.rooms["run"]) == ["to you"]
    assert texts(chat.rooms[worker_room]) == ["do the thing", "halfway"]
    assert texts(chat.rooms["all"]) == ["to you", "do the thing", "halfway", "T-1: pending -> in_progress",
                                        "an old mail row"]
    # Shadow Cursor's own rows (sender `system`) are drawn as its notices
    status = bubbles(chat.rooms["all"])[3]
    assert status.sender_name == "Shadow Cursor" and status.is_notice


def test_a_worker_room_appears_with_its_first_message(chat):
    chat.on_chat_message_added(msg(1, "worker:w-run-0001-7", "hello"))
    assert "worker:w-run-0001-7" in chat.rooms
    assert chat.room_buttons["worker:w-run-0001-7"].text().startswith("w-run-0001-7")


def test_unread_counts_show_on_the_buttons_and_switching_clears_them(chat):
    chat.on_worker_added(WorkerRecord(worker_id=WID, name="Patch Author", role="author"))
    worker_room = f"worker:{WID}"
    chat.on_chat_message_added(msg(1, worker_room, "a"))
    chat.on_chat_message_added(msg(2, worker_room, "b"))
    chat.on_chat_message_added(msg(3, "run", "c"))  # Run is the current room: read

    assert chat.unread(worker_room) == 2 and chat.room_buttons[worker_room].text() == "Patch Author (2)"
    assert chat.unread("all") == 3 and chat.room_buttons["all"].text() == "All (3)"
    assert chat.unread("run") == 0 and chat.room_buttons["run"].text() == "Run"

    chat.room_buttons[worker_room].click()
    assert chat.current_room == worker_room and chat.transcript_feed is chat.rooms[worker_room]
    assert chat.unread(worker_room) == 0 and chat.room_buttons[worker_room].text() == "Patch Author"
    chat.on_chat_message_added(msg(4, "run", "d"))
    assert chat.room_buttons["run"].text() == "Run (1)"


def test_the_composer_sends_only_from_the_run_room(chat, tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    chat.set_run_context(run.run_id, tmp_path)
    chat.ensure_worker_room(WID, "Patch Author")

    chat.show_room(f"worker:{WID}")
    assert chat.composer.is_blocked and chat.composer.blocked_label.text() == WORKER_ROOM_LINE
    chat.composer.input_field.setText("hi worker")
    chat.composer._submit()
    chat.show_room("all")
    assert chat.composer.is_blocked and chat.composer.blocked_label.text() == ALL_ROOM_LINE
    chat._on_user_message("sneaking past the disabled box")
    assert [m.text for m in ledger.list_messages(run.run_id, runs_root=tmp_path)] == []

    chat.show_room("run")
    assert not chat.composer.is_blocked and chat.composer.blocked_label.isHidden()
    chat.composer.input_field.setText("hello orchestrator")
    chat.composer._submit()
    assert [m.text for m in ledger.list_messages(run.run_id, runs_root=tmp_path)] == ["hello orchestrator"]


def test_a_new_run_context_clears_every_room_and_drops_the_worker_rooms(chat):
    chat.on_chat_message_added(msg(1, f"worker:{WID}", "a"))
    chat.on_chat_message_added(msg(2, "run", "b"))
    chat.set_run_context("run-0002", None)
    assert set(chat.rooms) == {"run", "all"}
    assert texts(chat.rooms["run"]) == texts(chat.rooms["all"]) == []
    assert chat.room_buttons["all"].text() == "All"


def test_a_failed_fallback_write_shows_not_sent(chat, tmp_path, monkeypatch):
    """Decision 11 (#052 item 1): with no RunHost the composer writes the ledger itself; a
    failure is shown in the room instead of being lost."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    chat.set_run_context(run.run_id, tmp_path)

    def fail(*args, **kwargs):
        raise ledger.LedgerError("database is locked")

    monkeypatch.setattr(ledger, "append_message", fail)
    chat.composer.input_field.setText("will this land?")
    chat.composer._submit()
    assert texts(chat.rooms["run"]) == ["Not sent: database is locked"]
    assert bubbles(chat.rooms["run"])[0].sender_name == "Shadow Cursor"

    monkeypatch.setattr(ledger, "append_message", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    chat._on_user_message("again")
    assert texts(chat.rooms["run"])[-1] == "Not sent: disk full"


def test_the_demo_keeps_its_sample_rooms(app):
    widget = ChatWidget(demo=True)
    try:
        assert set(widget.rooms) == {"run", "all"}
        assert widget.btn_run_thread.text() == "run · diagnose build"
        assert widget.btn_all_agents.text() == "#all-agents"
        assert not widget.composer.is_blocked
    finally:
        widget.close()


# ---------------------------------------------------------------------------
# Markdown & Math (decision 11a + #061)
# ---------------------------------------------------------------------------


def test_each_supported_markdown_element_renders(app):
    doc = markdown_document(
        "# Title\n\n**bold** *italic* `inline code` [a link](https://example.com)\n\n"
        "- one\n- two\n\n1. first\n\n> quoted\n\n```\nfenced code\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    )
    html = doc.toHtml()
    assert "<h1" in html and "font-weight:700;\">bold" in html and "font-style:italic;\">italic" in html
    assert "<ul" in html and "<ol" in html and "<li" in html
    assert "fenced code" in html
    fenced_block = _block_with_text(doc, "fenced code")
    assert fenced_block.blockFormat().property(QTextFormat.Property.BlockCodeFence) == "`"
    # Qt sets a platform monospace font family on fenced code fragments ("Courier New" on Windows, "monospace" offscreen).
    assert _fragment_format(doc, "fenced code").fontFamily().lower() in {"monospace", "courier new"}
    assert '<a href="https://example.com">' in html
    assert "<table" in html
    quoted_doc = markdown_document("> quoted")
    assert quoted_doc.begin().blockFormat().property(QTextFormat.Property.BlockQuoteLevel) == 1
    # O7 review (N2): inline code is monospace by its character format, not by a font's name
    # (which differs between Windows and the offscreen platform)
    code = _fragment_format(markdown_document("plain `inline code` after"), "inline code")
    assert code.fontFixedPitch()
    assert not _fragment_format(markdown_document("plain `inline code` after"), "plain ").fontFixedPitch()


def _block_with_text(doc, text):
    """The first text block of `doc` whose plain text equals `text`."""
    block = doc.begin()
    while block.isValid():
        if block.text() == text:
            return block
        block = block.next()
    raise AssertionError(f"no block {text!r} in {doc.toPlainText()!r}")


def _fragment_format(doc, text):
    """The character format of the fragment of `doc` whose text is `text`."""
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.text() == text:
                return fragment.charFormat()
            it += 1
        block = block.next()
    raise AssertionError(f"no fragment {text!r} in {doc.toPlainText()!r}")


def test_raw_html_is_shown_as_text(app):
    html = markdown_document('<b>bold?</b> <script>alert(1)</script> <a href="file:///c:/x">x</a>').toHtml()
    assert "&lt;b&gt;bold?&lt;/b&gt;" in html and "&lt;script&gt;" in html
    assert "<b>" not in html and "<script" not in html and 'href="file' not in html


def test_an_image_loads_nothing_and_shows_its_alt_text(app, monkeypatch):
    loaded = []
    orig_load = chat_module._NoResourceDocument.loadResource

    def spy_load(self, t, name):
        loaded.append(name.toString())
        return orig_load(self, t, name)

    monkeypatch.setattr(chat_module._NoResourceDocument, "loadResource", spy_load)
    source = "see ![the diagram](C:/Users/secret.png) and ![remote chart](https://evil.example/pixel.png)"
    doc = markdown_document(source)
    assert doc.toPlainText() == "see the diagram and remote chart"
    html = doc.toHtml()
    assert "<img" not in html and "secret.png" not in html and "evil.example" not in html
    label = MathTextView(source)
    assert "<img" not in label.toHtml() and "evil.example" not in label.toHtml()
    label.adjustSize()  # lays the text out: still nothing to load
    assert loaded == []



def test_no_resource_document_returns_transparent_1x1_for_images(app):
    assert QTextDocument.defaultResourceProvider() is None
    doc = chat_module._NoResourceDocument()
    res = doc.loadResource(
        int(QTextDocument.ResourceType.ImageResource),
        QUrl("file:///C:/Windows/Web/Wallpaper/Windows/img0.jpg"),
    )
    assert res is not None
    assert not res.isNull()
    assert res.width() == 1 and res.height() == 1
    assert res.pixelColor(0, 0).alpha() == 0


def test_hostile_message_cases_from_note_22(app, monkeypatch):
    loaded = []
    orig_load = chat_module._NoResourceDocument.loadResource

    def spy_load(self, t, name):
        loaded.append(name.toString())
        return orig_load(self, t, name)

    monkeypatch.setattr(chat_module._NoResourceDocument, "loadResource", spy_load)

    # First warm a math formula so we know its exact math:<hash> resource name
    warm_view = MathTextView("Warm $x + y$")
    _wait_for_math(app, warm_view)
    warm_imgs = _image_formats(warm_view.document())
    assert len(warm_imgs) == 1
    spoof_math_name = warm_imgs[0].name()
    assert spoof_math_name.startswith("math:")

    hostile = (
        "![file_img](file:///C:/Windows/Web/Wallpaper/Windows/img0.jpg) "
        "![https_img](https://evil.example/pixel.png) "
        "![local_img](C:/Windows/Web/Wallpaper/Windows/img0.jpg) "
        '<img src="file:///C:/Windows/Web/Wallpaper/Windows/img0.jpg"> '
        f"![spoof_math_img]({spoof_math_name}) "
        f"[spoof_math_link]({spoof_math_name}) "
        "![data_img](data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==) "
        "and real math $x + y$ here"
    )
    view = MathTextView(hostile)
    _wait_for_math(app, view)
    doc = view.document()

    # Every image in the finished document is an app-added math: image (only the real $x + y$)
    imgs = _image_formats(doc)
    assert len(imgs) == 1
    assert imgs[0].name().startswith("math:")
    assert imgs[0].name() in doc.math_resource_names

    # Every Markdown image became its alt text; raw <img> is shown as literal text
    plain = doc.toPlainText()
    for alt in ("file_img", "https_img", "local_img", "spoof_math_img", "data_img"):
        assert alt in plain
    assert '<img src="file:///C:/Windows/Web/Wallpaper/Windows/img0.jpg">' in plain

    # loadResource was called 0 times, and open_chat_link refuses math:
    assert loaded == []
    assert not open_chat_link(spoof_math_name)
    assert QTextDocument.defaultResourceProvider() is None


def test_only_http_and_https_links_open_and_only_on_click(app, monkeypatch):
    opened = []

    class FakeDesktop:
        @staticmethod
        def openUrl(url):
            opened.append(url.toString())
            return True

    monkeypatch.setattr(chat_module, "QDesktopServices", FakeDesktop)
    label = ChatMarkdownLabel("[docs](https://example.com/a) and [local](file:///C:/Windows/notepad.exe)")
    assert not label.openExternalLinks()
    assert label.textFormat() == Qt.TextFormat.RichText
    assert label.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
    assert opened == []  # nothing opens by itself

    # Links are styled with the Nocturne accent colour
    link_fmt = _fragment_format(label.document(), "docs")
    assert link_fmt.isAnchor()
    assert link_fmt.foreground().color().name().lower() == "#9184d9"

    label.linkActivated.emit("https://example.com/a")
    label.linkActivated.emit("file:///C:/Windows/notepad.exe")
    label.linkActivated.emit("javascript:alert(1)")
    label.anchorClicked.emit(QUrl("https://example.com/b"))
    label.anchorClicked.emit(QUrl("file:///C:/Windows/notepad.exe"))
    assert opened == ["https://example.com/a", "https://example.com/b"]
    assert open_chat_link("http://example.com") and not open_chat_link("ftp://example.com/x")


def test_math_spans_come_through_literally_and_render_as_math_images(app):
    source = r"Energy $a_1 * b_2$ and \(x_i\) and $$\sum_{i} x_i$$ and \[y_*\] but *this* is emphasis"
    view = MathTextView(source)
    _wait_for_math(app, view)
    doc = view.document()
    plain = doc.toPlainText()
    assert "*this*" not in plain and "this is emphasis" in plain

    imgs = _image_formats(doc)
    assert len(imgs) == 4
    assert all(img.name().startswith("math:") for img in imgs)
    alts = [img.property(QTextFormat.Property.ImageAltText) for img in imgs]
    assert alts == ["$a_1 * b_2$", r"\(x_i\)", r"$$\sum_{i} x_i$$", r"\[y_*\]"]


def test_inline_and_display_math_and_heading_sizing(app):
    view = MathTextView("# Heading $x^2$\n\nBody $x^2$ and display $$\n\\sum_{i=1}^n i\n$$ after")
    _wait_for_math(app, view)
    doc = view.document()
    imgs = _image_formats(doc)
    assert len(imgs) == 3
    heading_img, body_img, display_img = imgs
    assert heading_img.height() > body_img.height()

    # Display math is placed in its own centered block
    centered_blocks = []
    block = doc.begin()
    while block.isValid():
        if "\ufffc" in block.text() and (block.blockFormat().alignment() & Qt.AlignmentFlag.AlignHCenter):
            centered_blocks.append(block.text())
        block = block.next()
    assert centered_blocks == ["\ufffc"]


def test_muted_monospace_placeholder_swaps_for_image_when_rendered_fires(app):
    gate = threading.Event()

    def gated_render(source, display, px, colour, dpr):
        gate.wait(timeout=5.0)
        return render_math_image(source, display, px, colour, dpr)

    custom_renderer = MathRenderer(render_fn=gated_render)
    try:
        view = MathTextView("Before $x^2 + y^2 = z^2$ after", renderer=custom_renderer)
        doc_before = view.document()
        assert _image_formats(doc_before) == []
        assert "$x^2 + y^2 = z^2$" in doc_before.toPlainText()
        ph_fmt = _fragment_format(doc_before, "$x^2 + y^2 = z^2$")
        assert ph_fmt.fontFixedPitch()
        assert ph_fmt.foreground().color().alpha() < 255

        gate.set()
        _wait_for_math(app, view, renderer=custom_renderer)
        doc_after = view.document()
        imgs = _image_formats(doc_after)
        assert len(imgs) == 1
        assert imgs[0].name().startswith("math:")
        assert "$x^2 + y^2 = z^2$" not in doc_after.toPlainText()
    finally:
        gate.set()
        custom_renderer.shutdown()


def test_fallback_on_render_failure_keeps_source_text(app):
    view = MathTextView(r"Unknown $\notarealmacro{x}$ and unbalanced $\frac{1}{2$ stay literal")
    _wait_for_math(app, view)
    doc = view.document()
    assert _image_formats(doc) == []
    plain = doc.toPlainText()
    assert r"$\notarealmacro{x}$" in plain
    assert r"$\frac{1}{2$" in plain


def test_prices_with_dollar_signs_stay_text(app):
    view = MathTextView("Prices like $5 and $6 stay text.")
    assert view._pending_keys == set()
    assert _image_formats(view.document()) == []
    assert view.document().toPlainText() == "Prices like $5 and $6 stay text."


def test_copy_restores_latex_literal(app):
    view = MathTextView(r"Energy $E = mc^2$ and \[F = ma\] end")
    _wait_for_math(app, view)
    assert len(_image_formats(view.document())) == 2
    view.selectAll()
    mime = view.createMimeDataFromSelection()
    copied = mime.text()
    assert "$E = mc^2$" in copied
    assert r"\[F = ma\]" in copied
    assert copied.startswith("Energy $E = mc^2$") and copied.endswith("end")


def test_long_inline_formula_splits_and_wraps_at_narrow_width(app):
    formula = r"$a_1 + a_2 = b_1 + b_2 = c_1 + c_2 \le d_1 + d_2 \le e_1 + e_2$"
    view = MathTextView(formula)
    _wait_for_math(app, view)
    # Set a narrow width so the full formula exceeds width and splits at top-level relations
    view.set_text_width(140)
    _wait_for_math(app, view)
    doc = view.document()
    imgs = _image_formats(doc)
    assert len(imgs) == 5
    # Force layout of the first block and confirm it wraps across multiple lines
    block = doc.begin()
    assert block.layout().lineCount() >= 2
    # Copying the split formula still restores the single original LaTeX literal
    view.selectAll()
    assert view.createMimeDataFromSelection().text() == formula



def test_every_bubble_renders_markdown_and_names_stay_plain(app):
    mine = MessageBubble("You", "**mine**", role="user")
    theirs = MessageBubble("<i>worker</i>", "**theirs**", role="agent")
    notice = MessageBubble("Shadow Cursor", "**notice**", role="notice")
    for bubble in (mine, theirs, notice):
        assert isinstance(bubble.text_label, MathTextView)
        assert bubble.text_label.textFormat() == Qt.TextFormat.RichText
        assert "font-weight:700" in bubble.text_label.toHtml()

    from PyQt6.QtWidgets import QLabel
    names = [lbl for lbl in theirs.findChildren(QLabel) if lbl.text() == "<i>worker</i>"]
    assert names and names[0].textFormat() == Qt.TextFormat.PlainText


def test_message_bubble_layout_resize_updates_height_and_splits_cached_formula(app):
    """#061 review B1: QBoxLayout heightForWidth + resizeEvent updates fixed height and splits math."""
    from PyQt6.QtWidgets import QVBoxLayout, QWidget

    long_text = (
        "This is a multi-line message inside a Chat bubble that should wrap across "
        "several lines when placed in a 220px wide feed container and grow its height "
        "accordingly so none of the lines are clipped."
    )
    c1 = QWidget()
    l1 = QVBoxLayout(c1)
    b1 = MessageBubble("Orchestrator", long_text, role="agent")
    l1.addWidget(b1)
    c1.resize(600, 400)
    c1.show()
    app.processEvents()

    c1.resize(220, 400)
    app.processEvents()
    doc1_h = b1.text_label.document().size().height()
    assert b1.text_label.height() >= int(doc1_h)

    formula = r"$a_1 + a_2 = b_1 + b_2 = c_1 + c_2 \le d_1 + d_2 \le e_1 + e_2$"
    warm = MathTextView(formula)
    _wait_for_math(app, warm)

    c2 = QWidget()
    l2 = QVBoxLayout(c2)
    b2 = MessageBubble("Orchestrator", formula, role="agent")
    l2.addWidget(b2)
    c2.resize(220, 400)
    c2.show()
    _wait_for_math(app, b2.text_label)
    app.processEvents()
    doc2 = b2.text_label.document()
    assert doc2.begin().layout().lineCount() >= 2
    assert b2.text_label.height() >= int(doc2.size().height())

    c1.close()
    c2.close()


def test_partial_selection_copy_and_adjacent_identical_formulas_copy(app):
    """#061 review S1: partial selection of continuation pieces and adjacent identical formulas."""
    from PyQt6.QtGui import QTextCursor

    split_formula = r"$a_1 + a_2 = b_1 + b_2 = c_1 + c_2$"
    v_split = MathTextView(split_formula)
    _wait_for_math(app, v_split)
    v_split.set_text_width(80)
    _wait_for_math(app, v_split)
    assert len(_image_formats(v_split.document())) == 3

    cur = v_split.textCursor()
    cur.setPosition(1)
    cur.setPosition(3, QTextCursor.MoveMode.KeepAnchor)
    v_split.setTextCursor(cur)
    partial_copied = v_split.createMimeDataFromSelection().text()
    assert "b_1 + b_2 =" in partial_copied
    assert "c_1 + c_2" in partial_copied

    v_adj = MathTextView("$x$$x$")
    _wait_for_math(app, v_adj)
    v_adj.selectAll()
    assert v_adj.createMimeDataFromSelection().text() == "$x$$x$"


def test_non_final_split_pieces_have_right_padding_gap(app):
    """#061 review S3: non-final split pieces are padded on the right so same-line pieces have spacing."""
    split_formula = r"$a_1 + a_2 = b_1 + b_2 = c_1 + c_2$"
    v_split = MathTextView(split_formula)
    _wait_for_math(app, v_split)
    v_split.set_text_width(140)
    _wait_for_math(app, v_split)
    imgs = _image_formats(v_split.document())
    assert len(imgs) == 3

    r = shared_math_renderer()
    unpadded_p0 = r.request("a_1 + a_2 =", False, v_split.font(), v_split._text_color, 1.0)
    unpadded_p2 = r.request("c_1 + c_2", False, v_split.font(), v_split._text_color, 1.0)
    assert unpadded_p0 is not None and unpadded_p2 is not None
    assert imgs[0].width() > unpadded_p0.width()
    assert abs(imgs[2].width() - unpadded_p2.width()) < 0.01


def test_set_stylesheet_updates_text_color_and_rebuilds_math(app):
    """#061 review N1: setStyleSheet parses hex and rgb/rgba colours and rebuilds math."""
    view = MathTextView("$x + y$")
    _wait_for_math(app, view)
    name_before = _image_formats(view.document())[0].name()

    view.setStyleSheet("color: #2dd4bf;")
    assert view._text_color.lower() == "#2dd4bf"
    _wait_for_math(app, view)
    name_hex = _image_formats(view.document())[0].name()
    assert name_hex != name_before

    view.setStyleSheet("color: rgba(251, 191, 36, 0.9);")
    assert view._text_color.lower() == "#fbbf24"
    _wait_for_math(app, view)
    name_rgba = _image_formats(view.document())[0].name()
    assert name_rgba != name_hex


# ---------------------------------------------------------------------------
# Step 2 (#062): MathTextView layout caching, invariant, and churn tests
# ---------------------------------------------------------------------------


def test_math_text_view_cache_same_width_once(app, monkeypatch):
    """Same width asked 5 times costs 1 real layout and gives the same answer."""
    view = MathTextView(
        "The format painter is on the Home tab, in the Clipboard group on the far left. "
        "Select the text whose formatting you want, click the brush icon once, then drag over "
        "the target text."
    )
    calls = []
    orig_layout = view._layout_height_for_width

    def spy_layout(w):
        calls.append(w)
        return orig_layout(w)

    monkeypatch.setattr(view, "_layout_height_for_width", spy_layout)

    answers = [view.heightForWidth(220) for _ in range(5)]
    assert len(calls) == 1
    assert calls[0] == 220
    assert all(ans == answers[0] for ans in answers)
    assert answers[0] > 0


def test_math_text_view_cache_cleared_on_set_markdown(app):
    """After set_markdown with longer text, same width gives larger height (cache was cleared)."""
    view = MathTextView("Short text.")
    h_short = view.heightForWidth(200)
    assert 200 in view._height_cache
    assert view._height_cache[200] == h_short

    view.set_markdown(
        "Short text.\n\nNow add multiple new paragraphs to make this document much taller "
        "than it was initially.\n\nParagraph three has even more detail to wrap across lines "
        "and take up significantly more vertical space."
    )
    # The cache for the old text is cleared; heightForWidth returns the new, larger height
    h_long = view.heightForWidth(200)
    assert h_long > h_short
    assert view._height_cache[200] == h_long


def test_math_text_view_cache_narrower_width_larger_or_equal_height(app):
    """Narrower width gives height >= wider width."""
    text = (
        "The quick brown fox jumps over the lazy dog. "
        "A second sentence with additional text so wrapping is required across lines."
    )
    view = MathTextView(text)
    h_narrow = view.heightForWidth(120)
    h_wide = view.heightForWidth(400)
    assert h_narrow >= h_wide


def test_math_text_view_empty_source_gives_zero(app):
    """Empty source gives 0."""
    view = MathTextView("")
    assert view.heightForWidth(200) == 0
    view.set_markdown("Now some text")
    assert view.heightForWidth(200) > 0
    view.set_markdown("")
    assert view.heightForWidth(200) == 0


def test_math_text_view_invariant_measuring_restores_layout_width(app):
    """View laid out at width W, then heightForWidth called for several other widths,
    still has document().textWidth() equal to W, and painted height unchanged."""
    text = (
        "Paragraph one with enough content to wrap across lines.\n\n"
        "Paragraph two with more details and explanation.\n\n"
        "Paragraph three concluding the sample text."
    )
    view = MathTextView(text)
    W = 280
    view.set_text_width(W)
    assert abs(view.document().textWidth() - float(W)) <= 0.5
    doc_h_initial = view.document().size().height()
    view_h_initial = view.height()

    for other_w in (100, 150, 450, 600, 200):
        h = view.heightForWidth(other_w)
        assert h > 0
        assert abs(view.document().textWidth() - float(W)) <= 0.5
        assert abs(view.document().size().height() - doc_h_initial) <= 0.5

    assert view.height() == view_h_initial


def test_math_text_view_no_churn_same_width(app):
    """Two _apply_text_width_and_height calls with the same width return the same height,
    and height_changed emitted at most once."""
    view = MathTextView("Some text that tests layout churn.")
    # First settle initial layout
    view._apply_text_width_and_height(250)

    emitted = []
    view.height_changed.connect(emitted.append)

    h1 = view._apply_text_width_and_height(250)
    h2 = view._apply_text_width_and_height(250)

    assert h1 == h2
    assert len(emitted) == 0

    # Fresh view: first call emits, second call does not
    view2 = MathTextView("Another test text.")
    emitted2 = []
    view2.height_changed.connect(emitted2.append)
    h3 = view2._apply_text_width_and_height(300)
    h4 = view2._apply_text_width_and_height(300)
    assert h3 == h4
    assert len(emitted2) == 1


def test_math_text_view_after_rebuild_applies_and_emits(app):
    """After a rebuild (new source, color change, setFont), next call applies new height
    and emits height_changed."""
    view = MathTextView("Initial text")
    view._apply_text_width_and_height(250)

    # 1. New source via set_markdown
    emitted_source = []
    view.height_changed.connect(emitted_source.append)
    view.set_markdown("Much longer source\n\nwith multiple lines\n\nand more height.")
    assert len(emitted_source) == 1

    # 2. Color change via setStyleSheet
    view.height_changed.disconnect(emitted_source.append)
    emitted_color = []
    view.height_changed.connect(emitted_color.append)
    view.setStyleSheet("color: #38bdf8;")
    assert len(emitted_color) == 1

    # 3. setFont
    view.height_changed.disconnect(emitted_color.append)
    emitted_font = []
    view.height_changed.connect(emitted_font.append)
    f = QFont("Arial", 22)
    view.setFont(f)
    assert len(emitted_font) == 1


# ---------------------------------------------------------------------------
# Step 3 (#062): MathTextView deferred math rebuild on settled resize
# ---------------------------------------------------------------------------


def test_math_rebuild_default_zero_rebuilds_at_once_on_resize_event(app, monkeypatch):
    """With default 0: a resizeEvent width change on a math body rebuilds at once, as today."""
    from PyQt6.QtCore import QSize
    from PyQt6.QtGui import QResizeEvent

    view = MathTextView("$x^2 + y^2 = z^2$")
    assert view.defer_math_rebuild_ms == 0
    assert view._has_math is True
    _wait_for_math(app, view)

    view._apply_text_width_and_height(200)

    rebuild_calls = []
    orig_rebuild = view._rebuild_document

    def spy_rebuild(w):
        rebuild_calls.append(w)
        return orig_rebuild(w)

    monkeypatch.setattr(view, "_rebuild_document", spy_rebuild)

    # Trigger resizeEvent with a new width
    event = QResizeEvent(QSize(300, 100), QSize(200, 100))
    view.resizeEvent(event)

    assert len(rebuild_calls) == 1
    assert rebuild_calls[0] == 300
    assert not view._rebuild_timer.isActive()
    assert not getattr(view, "_pending_rebuild", False)


def test_math_rebuild_deferred_with_delay_ms(app, monkeypatch):
    """With 120:
    - three width changes in a row (via resizeEvent / resize) rebuild 0 times and re-wrap 3 times;
    - flush_deferred_rebuild() then rebuilds exactly once, at the last width;
    - set_text_width still rebuilds at once.
    """
    from PyQt6.QtCore import QSize
    from PyQt6.QtGui import QResizeEvent

    view = MathTextView(r"$\int_0^1 x^2\,dx$", defer_math_rebuild_ms=120)
    assert view.defer_math_rebuild_ms == 120
    assert view._has_math is True
    _wait_for_math(app, view)

    # Settle initial layout at 200
    view._apply_text_width_and_height(200)

    rebuild_calls = []
    orig_rebuild = view._rebuild_document

    def spy_rebuild(w):
        rebuild_calls.append(w)
        return orig_rebuild(w)

    wrap_calls = []
    orig_wrap = view._apply_text_width_and_height

    def spy_wrap(w):
        wrap_calls.append(w)
        return orig_wrap(w)

    monkeypatch.setattr(view, "_rebuild_document", spy_rebuild)
    monkeypatch.setattr(view, "_apply_text_width_and_height", spy_wrap)

    # 1. First resize via resizeEvent
    view.resizeEvent(QResizeEvent(QSize(250, 100), QSize(200, 100)))
    # 2. Second resize via resize()
    view.resize(280, 100)
    # 3. Third resize via resizeEvent
    view.resizeEvent(QResizeEvent(QSize(320, 100), QSize(280, 100)))

    # Rebuilt 0 times and re-wrapped 3 times
    assert len(rebuild_calls) == 0
    assert len(wrap_calls) == 3
    assert wrap_calls == [250, 280, 320]
    assert view._rebuild_timer.isActive()
    assert view._pending_rebuild is True

    # flush_deferred_rebuild() rebuilds exactly once, at the last width (320)
    view.flush_deferred_rebuild()
    assert len(rebuild_calls) == 1
    assert rebuild_calls[0] == 320
    assert not view._rebuild_timer.isActive()
    assert not view._pending_rebuild

    # A subsequent flush is a no-op
    view.flush_deferred_rebuild()
    assert len(rebuild_calls) == 1

    # set_text_width still rebuilds at once
    view.set_text_width(360)
    assert len(rebuild_calls) == 2
    assert rebuild_calls[1] == 360
    assert not view._rebuild_timer.isActive()
    assert not view._pending_rebuild


def test_body_without_math_never_starts_timer(app):
    """A body without math never starts the timer."""
    from PyQt6.QtCore import QSize
    from PyQt6.QtGui import QResizeEvent

    view = MathTextView("Just plain text with no math spans at all.", defer_math_rebuild_ms=120)
    assert not view._has_math

    view.resizeEvent(QResizeEvent(QSize(300, 100), QSize(200, 100)))
    view.resize(350, 100)

    assert not view._rebuild_timer.isActive()
    assert not getattr(view, "_pending_rebuild", False)

    # flush is a no-op
    view.flush_deferred_rebuild()
    assert not view._rebuild_timer.isActive()


def test_math_rebuild_hide_stops_timer_and_show_runs_pending_rebuild(app, monkeypatch):
    """Hide/show behavior: timer stops on hide; pending rebuild runs on show."""
    from PyQt6.QtCore import QSize
    from PyQt6.QtGui import QResizeEvent

    view = MathTextView(r"$\alpha + \beta = \gamma$", defer_math_rebuild_ms=120)
    assert view._has_math is True
    _wait_for_math(app, view)
    view.show()
    app.processEvents()
    view._apply_text_width_and_height(200)

    # Width change triggers pending rebuild & starts timer
    view.resizeEvent(QResizeEvent(QSize(350, 100), QSize(200, 100)))
    assert view._rebuild_timer.isActive()
    assert view._pending_rebuild is True

    rebuild_calls = []
    orig_rebuild = view._rebuild_document

    def spy_rebuild(w):
        rebuild_calls.append(w)
        return orig_rebuild(w)

    monkeypatch.setattr(view, "_rebuild_document", spy_rebuild)

    # Hide the view: timer must stop, but rebuild stays pending
    view.hide()
    app.processEvents()
    assert not view._rebuild_timer.isActive()
    assert view._pending_rebuild is True
    assert len(rebuild_calls) == 0

    # Show the view: pending rebuild runs immediately
    view.show()
    app.processEvents()
    assert len(rebuild_calls) == 1
    assert rebuild_calls[0] == 350
    assert not view._rebuild_timer.isActive()
    assert not view._pending_rebuild

    # Another show without pending rebuild does not rebuild
    view.show()
    app.processEvents()
    assert len(rebuild_calls) == 1
    view.close()


def test_mathtextview_set_document_sets_needs_apply(app):
    """Setting a new QTextDocument directly sets _needs_apply = True so geometry updates apply."""
    view = MathTextView("Initial text")
    view.resize(300, 100)
    app.processEvents()
    view._apply_text_width_and_height(300)
    assert view._needs_apply is False

    doc = QTextDocument()
    doc.setPlainText("New external text line 1\nLine 2")
    view.setDocument(doc)
    assert view._needs_apply is True

    view._apply_text_width_and_height(300)
    assert view._needs_apply is False
    view.close()




