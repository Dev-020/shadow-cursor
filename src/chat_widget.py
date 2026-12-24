"""
Agent Chat and Multi-Agent Transcript Dashboard Widget (Phase 2, #045).
Implements ChatWidget, TranscriptFeed, MessageBubble, AgentAvatar,
ToolCallout, RosterShelf, and ChatComposer following the Nocturne design specifications.

#038 O7 (internal notes, step R2):
- rooms on the live path (decision 9): Run (channel `run`, the default), one per worker
  (`worker:<wid>`) and All (every channel), each button with an unread count; the demo keeps its
  two sample rooms;
- the composer sends only from Run (decision 10), and never to an ended run (decision 5); the
  no-RunHost fallback shows "Not sent: ..." when the ledger write fails (decision 11);
- every message bubble renders Markdown (decision 11a, `markdown_document`): GitHub dialect, no
  raw HTML, no image ever loaded (its alt text instead), math spans kept literally, and only an
  http/https link opens, on click;
- the protected-close ApprovalCard (decision 19) decides through the RunHost, off the Qt thread.
"""

import hashlib
import math
import re
import threading
from collections import OrderedDict
from typing import Any, Optional, List
from PyQt6.QtCore import Qt, QMimeData, QPointF, QRectF, QSize, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QFont, QImage, QKeyEvent, QDesktopServices, QPalette,
    QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument, QTextFormat, QTextImageFormat,
    QTextOption,
)
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTextBrowser,
    QTextEdit,
    QPushButton,
    QButtonGroup,
    QScrollArea,
    QFrame,
    QSizePolicy,
    QStackedWidget,
)

from src.transcript import log_once
from src.theme import (
    COLOR_ACCENT_BASE,
    COLOR_TEXT_MUTED,
    COLOR_TEXT_PRIMARY,
    FONT_FAMILY_CODE,
    FONT_FAMILY_UI,
    FONT_SIZE_LG,
)
from src.base_widget import BaseDashboardWidget
from src.math_render import (
    MATH_SPAN,
    MathRenderer,
    font_pixel_size,
    make_cache_key,
    shared_math_renderer,
    split_at_relations,
    strip_delimiters,
)
from src.orchestration import ledger
from src.orchestration.models import ApprovalRecord, ApprovalStatus, ChatMessageRecord
from src.orchestration.orchestrator import orchestrator_status_text

from datetime import datetime

# Chat rooms (#038 O7, decision 9)
RUN_ROOM = "run"
ALL_ROOM = "all"
WORKER_ROOM_LINE = "Workers talk only to the orchestrator. Write in Run."
ALL_ROOM_LINE = "Write in Run to message the orchestrator."
# How a notice from Shadow Cursor itself is shown (ledger sender `system`, decision 9)
NOTICE_SENDER = "Shadow Cursor"


def _format_event_time(ts: Optional[str]) -> str:
    if not ts:
        return "--:--:--"
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return ts
    return parsed.strftime("%H:%M:%S")


# ---------------------------------------------------------------------------------------------
# Markdown and math in Chat messages (#038 O7 decision 11a, #061 M2). Agent text is untrusted:
# Qt's GitHub dialect with raw HTML off, every agent image replaced by its alt text before
# anything could load it, math spans rendered asynchronously to `math:<hash>` QImage resources
# (or shown in a muted monospace placeholder while rendering, keeping source text on failure),
# and links opened only on a click and only for http/https.
# ---------------------------------------------------------------------------------------------

_MARKDOWN_FEATURES = (
    QTextDocument.MarkdownFeature.MarkdownDialectGitHub | QTextDocument.MarkdownFeature.MarkdownNoHTML
)
_MATH_SPAN = MATH_SPAN
_PLACEHOLDER = "{}"
LINK_SCHEMES = ("http", "https")
_MATH_PLACEHOLDER_PROP = int(QTextFormat.Property.UserProperty) + 61
_MATH_PIECE_PROP = int(QTextFormat.Property.UserProperty) + 62
_MATH_SPAN_ID_PROP = int(QTextFormat.Property.UserProperty) + 63
_MIN_SHRINK_SCALE = 0.60

# GUI thread only (lazy QImage created and read by _blank_1x1_image during layout/paint).
_BLANK_1X1_IMAGE: Optional[QImage] = None


def _blank_1x1_image() -> QImage:
    global _BLANK_1X1_IMAGE
    if _BLANK_1X1_IMAGE is None:
        img = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        _BLANK_1X1_IMAGE = img
    return _BLANK_1X1_IMAGE


def _math_resource_name(key: tuple) -> str:
    digest = hashlib.sha256(repr(key).encode("utf-8")).hexdigest()[:16]
    return f"math:{digest}"


class _NoResourceDocument(QTextDocument):
    """Never loads an external resource (an image, a stylesheet), local or remote.

    Note 22 hardening: if an image format ever bypassed `_replace_images` and was not added via
    `addResource`, returning `None` from `loadResource` would let Qt load a local file path itself.
    Returning a 1x1 transparent `QImage` for `ImageResource` blocks that fallback completely.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.math_resource_names: set[str] = set()
        self.pending_math_keys: set = set()

    def loadResource(self, type_, name):  # noqa: N802 -- Qt's name
        if int(type_) == int(QTextDocument.ResourceType.ImageResource):
            return _blank_1x1_image()
        return None


def _replace_images(doc: QTextDocument) -> None:
    """Every image in `doc` becomes its alt text (plain), so nothing is ever loaded or drawn."""
    found = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.isValid() and fragment.charFormat().isImageFormat():
                alt = fragment.charFormat().property(QTextFormat.Property.ImageAltText)
                found.append((fragment.position(), fragment.length(), alt if isinstance(alt, str) else ""))
            it += 1
        block = block.next()
    for position, length, alt in reversed(found):
        cursor = QTextCursor(doc)
        cursor.setPosition(position)
        cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(alt or "image", QTextCharFormat())


def _style_links(doc: QTextDocument) -> None:
    """Style all links with the Nocturne accent colour rather than Qt's default blue."""
    accent = QColor(COLOR_ACCENT_BASE)
    spans = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.isValid() and fragment.charFormat().isAnchor():
                spans.append((fragment.position(), fragment.length(), QTextCharFormat(fragment.charFormat())))
            it += 1
        block = block.next()
    for pos, length, fmt in spans:
        cursor = QTextCursor(doc)
        cursor.setPosition(pos)
        cursor.setPosition(pos + length, QTextCursor.MoveMode.KeepAnchor)
        fmt.setForeground(accent)
        cursor.setCharFormat(fmt)


def _isolate_display_block(doc: QTextDocument, cursor: QTextCursor) -> QTextCursor:
    """Place the selected display-math placeholder in its own centred block."""
    block = cursor.block()
    block_pos = block.position()
    sel_start = cursor.selectionStart()
    sel_end = cursor.selectionEnd()
    block_text = block.text()
    before_text = block_text[: sel_start - block_pos]
    after_text = block_text[sel_end - block_pos :]
    orig_block_fmt = QTextBlockFormat(block.blockFormat())

    # Replace the selected placeholder with nothing first; handle surrounding text cleanly.
    cursor.removeSelectedText()

    if before_text.strip():
        # Trim trailing spaces on the preceding text in this block
        trim_len = len(before_text) - len(before_text.rstrip(" \t"))
        if trim_len > 0:
            c_trim = QTextCursor(doc)
            c_trim.setPosition(sel_start - trim_len)
            c_trim.setPosition(sel_start, QTextCursor.MoveMode.KeepAnchor)
            c_trim.removeSelectedText()
        cursor.insertBlock()
    elif before_text:
        c_trim = QTextCursor(doc)
        c_trim.setPosition(block_pos)
        c_trim.setPosition(sel_start, QTextCursor.MoveMode.KeepAnchor)
        c_trim.removeSelectedText()

    math_pos = cursor.position()

    if after_text.strip():
        lead_ws = len(after_text) - len(after_text.lstrip(" \t"))
        if lead_ws > 0:
            c_trim = QTextCursor(doc)
            c_trim.setPosition(math_pos)
            c_trim.setPosition(math_pos + lead_ws, QTextCursor.MoveMode.KeepAnchor)
            c_trim.removeSelectedText()
        cursor.setPosition(math_pos)
        cursor.insertBlock(orig_block_fmt)
        cursor.setPosition(math_pos)
    elif after_text:
        c_trim = QTextCursor(doc)
        c_trim.setPosition(math_pos)
        c_trim.setPosition(math_pos + len(after_text), QTextCursor.MoveMode.KeepAnchor)
        c_trim.removeSelectedText()

    center_fmt = QTextBlockFormat(cursor.blockFormat())
    center_fmt.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    cursor.setBlockFormat(center_fmt)
    return cursor


def _pad_split_piece_right(img: QImage, pad_right_px: int) -> QImage:
    if pad_right_px <= 0:
        return img
    dpr = img.devicePixelRatio() if img.devicePixelRatio() > 0 else 1.0
    out = QImage(
        img.width() + pad_right_px,
        img.height(),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    out.fill(0)
    out.setDevicePixelRatio(dpr)
    painter = QPainter(out)
    painter.drawImage(0, 0, img)
    painter.end()
    align = getattr(img, "vertical_alignment", QTextCharFormat.VerticalAlignment.AlignNormal)
    out.vertical_alignment = align
    out.alignment = align
    if hasattr(img, "baseline"):
        out.baseline = img.baseline
    return out


def _insert_math_image(
    doc: _NoResourceDocument,
    cursor: QTextCursor,
    key: tuple,
    img: QImage,
    span_font: QFont,
    base_char_fmt: QTextCharFormat,
    alt_text: str,
    dpr: float,
    max_width: float,
    piece_alt: Optional[str] = None,
    span_id: int = 0,
) -> None:
    res_name = _math_resource_name(key)
    doc.addResource(QTextDocument.ResourceType.ImageResource, QUrl(res_name), img)
    doc.math_resource_names.add(res_name)

    w = img.width() / dpr
    h = img.height() / dpr
    if max_width > 0 and w > max_width:
        scale = max(_MIN_SHRINK_SCALE, max_width / w)
        w *= scale
        h *= scale

    fmt = QTextImageFormat()
    fmt.setName(res_name)
    fmt.setFont(span_font)
    fmt.setWidth(w)
    fmt.setHeight(h)
    align = getattr(img, "vertical_alignment", QTextCharFormat.VerticalAlignment.AlignNormal)
    fmt.setVerticalAlignment(align)
    fmt.setProperty(QTextFormat.Property.ImageAltText, alt_text)
    fmt.setProperty(_MATH_SPAN_ID_PROP, int(span_id))
    if piece_alt is not None:
        fmt.setProperty(_MATH_PIECE_PROP, piece_alt)
    if base_char_fmt.isAnchor():
        fmt.setAnchor(True)
        fmt.setAnchorHref(base_char_fmt.anchorHref())
    cursor.insertImage(fmt)


def _wrap_document_code_blocks(doc: Optional[QTextDocument]) -> None:
    """Clear ``nonBreakableLines`` on code-block paragraphs so long code lines wrap (#125, #161 N2)."""
    if doc is None:
        return
    opt = doc.defaultTextOption()
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    doc.setDefaultTextOption(opt)
    cursor: Optional[QTextCursor] = None
    block = doc.begin()
    while block.isValid():
        fmt = block.blockFormat()
        if fmt.nonBreakableLines():
            if cursor is None:
                cursor = QTextCursor(doc)
                cursor.beginEditBlock()
            fmt.setNonBreakableLines(False)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(fmt)
        block = block.next()
    if cursor is not None:
        cursor.endEditBlock()


def _insert_placeholder(
    cursor: QTextCursor,
    literal: str,
    base_char_fmt: QTextCharFormat,
) -> None:
    fmt = QTextCharFormat(base_char_fmt)
    fmt.setFontFixedPitch(True)
    fmt.setFontFamily(FONT_FAMILY_CODE[0])
    fmt.setForeground(_qcolor_from_token(COLOR_TEXT_MUTED))
    fmt.setProperty(_MATH_PLACEHOLDER_PROP, literal)
    cursor.insertText(literal, fmt)


# What a formula that is complete but whose image isn't ready shows while an answer streams (#063 MM4,
# decision 11): a small neutral mark, never the LaTeX source.
PENDING_MATH_MARK = "…"


def _insert_pending_mark(cursor: QTextCursor, base_char_fmt: QTextCharFormat) -> None:
    fmt = QTextCharFormat(base_char_fmt)
    fmt.setForeground(_qcolor_from_token(COLOR_TEXT_MUTED))
    cursor.insertText(PENDING_MATH_MARK, fmt)


def markdown_document(
    text: str,
    font: Optional[QFont] = None,
    *,
    renderer: Optional[MathRenderer] = None,
    colour: str = COLOR_TEXT_PRIMARY,
    dpr: float = 1.0,
    max_width: float = 0.0,
    pending_mark: bool = False,
) -> QTextDocument:
    """`text` as Markdown in a `_NoResourceDocument` with math spans rendered or placeholder-marked.

    A formula whose image isn't ready is drawn as its source in a muted monospace placeholder, which
    is what a finished answer and Chat show. With `pending_mark` (the reading panel's streaming views,
    #063 MM4) it is drawn as a small neutral mark instead and its source is never on screen; the key
    stays in `pending_math_keys`, so the view redraws when the image arrives. A formula that failed to
    render shows its source either way: it will never render, and that is what the finished answer shows.
    """
    spans: list[str] = []

    def keep(match: "re.Match[str]") -> str:
        spans.append(match.group(0))
        return _PLACEHOLDER.format(len(spans) - 1)

    doc = _NoResourceDocument()
    if font is not None:
        doc.setDefaultFont(font)
    doc.setMarkdown(_MATH_SPAN.sub(keep, text or ""), _MARKDOWN_FEATURES)
    _replace_images(doc)
    _style_links(doc)
    _wrap_document_code_blocks(doc)

    active_renderer = renderer or shared_math_renderer()
    effective_dpr = float(dpr) if dpr and dpr > 0 else 1.0

    for index, literal in enumerate(spans):
        cursor = doc.find(_PLACEHOLDER.format(index))
        if cursor.isNull():
            continue

        base_char_fmt = QTextCharFormat(cursor.charFormat())
        span_font = QFont(base_char_fmt.font())
        if span_font.pointSizeF() <= 0 and span_font.pixelSize() <= 0:
            if font is not None:
                span_font = QFont(font)
            else:
                span_font = QFont(FONT_FAMILY_UI[0])
                span_font.setPointSizeF(FONT_SIZE_LG * 72.0 / 96.0)

        source, display = strip_delimiters(literal)
        if display:
            cursor = _isolate_display_block(doc, cursor)

        key = make_cache_key(source, display, span_font, colour, effective_dpr)
        img = active_renderer.request(source, display, span_font, colour, effective_dpr)

        if img is not None:
            # Decision 3: split long inline formulas at top-level relations so they wrap across lines
            if not display and max_width > 0 and (img.width() / effective_dpr) > max_width:
                pieces = split_at_relations(source)
                if len(pieces) > 1:
                    piece_keys = [
                        make_cache_key(p, False, span_font, colour, effective_dpr) for p in pieces
                    ]
                    piece_imgs = [
                        active_renderer.request(p, False, span_font, colour, effective_dpr)
                        for p in pieces
                    ]
                    if any(active_renderer.is_failed(pk) for pk in piece_keys):
                        _insert_math_image(
                            doc, cursor, key, img, span_font, base_char_fmt,
                            literal, effective_dpr, max_width, span_id=index,
                        )
                    elif all(p_img is not None for p_img in piece_imgs):
                        pad_right_px = max(
                            1, math.ceil(0.28 * font_pixel_size(span_font) * effective_dpr)
                        )
                        for p_idx, (p_src, p_key, p_img) in enumerate(
                            zip(pieces, piece_keys, piece_imgs)
                        ):
                            use_key: tuple = p_key
                            use_img = p_img
                            if p_idx < len(pieces) - 1:
                                use_key = (*p_key, "split_pad")
                                use_img = _pad_split_piece_right(p_img, pad_right_px)
                            _insert_math_image(
                                doc,
                                cursor,
                                use_key,
                                use_img,
                                span_font,
                                base_char_fmt,
                                literal if p_idx == 0 else "",
                                effective_dpr,
                                max_width,
                                piece_alt=p_src,
                                span_id=index,
                            )
                    else:
                        for pk, p_img in zip(piece_keys, piece_imgs):
                            if p_img is None and not active_renderer.is_failed(pk):
                                doc.pending_math_keys.add(pk)
                        if pending_mark:
                            _insert_pending_mark(cursor, base_char_fmt)
                        else:
                            _insert_placeholder(cursor, literal, base_char_fmt)
                    continue

            _insert_math_image(
                doc, cursor, key, img, span_font, base_char_fmt,
                literal, effective_dpr, max_width, span_id=index,
            )
        elif active_renderer.is_failed(key):
            cursor.insertText(literal, base_char_fmt)
        else:
            doc.pending_math_keys.add(key)
            if pending_mark:
                _insert_pending_mark(cursor, base_char_fmt)
            else:
                _insert_placeholder(cursor, literal, base_char_fmt)

    doc.has_math_spans = bool(spans)
    return doc


def open_chat_link(url: str) -> bool:
    """A click on a link in a message: http/https opens in the browser; any other scheme does
    nothing. Returns whether it was opened."""
    target = QUrl(url if isinstance(url, str) else url.toString())
    if not target.isValid() or target.scheme().lower() not in LINK_SCHEMES:
        return False
    QDesktopServices.openUrl(target)
    return True


_COLOR_RE = re.compile(r"(?:^|;)\s*color\s*:\s*([^;]+)", re.IGNORECASE)
_RGB_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9.]+))?\s*\)$",
    re.IGNORECASE,
)


def _qcolor_from_token(raw: str) -> QColor:
    """Parse a hex or ``rgba(...)`` token string into a ``QColor`` preserving alpha."""
    s = (raw or "").strip()
    m = _RGB_RE.match(s)
    if m:
        r = max(0, min(255, int(m.group(1))))
        g = max(0, min(255, int(m.group(2))))
        b = max(0, min(255, int(m.group(3))))
        a = float(m.group(4)) if m.group(4) is not None else 1.0
        return QColor(r, g, b, max(0, min(255, round(a * 255))))
    return QColor(s)


def _parse_css_color(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if not s:
        return None
    m = _RGB_RE.match(s)
    if m:
        r = max(0, min(255, int(m.group(1))))
        g = max(0, min(255, int(m.group(2))))
        b = max(0, min(255, int(m.group(3))))
        return QColor(r, g, b).name()
    qcol = QColor(s)
    if qcol.isValid():
        return qcol.name()
    return None


class MathTextView(QTextBrowser):
    """Read-only `QTextBrowser` displaying `markdown_document`'s own document with `addResource`
    math images, baseline/middle alignment, relation wrapping, and LaTeX-preserving copy (#061 M2).
    """

    linkActivated = pyqtSignal(str)
    height_changed = pyqtSignal(int)

    def __init__(
        self,
        text: str = "",
        parent: Optional[QWidget] = None,
        *,
        font: Optional[QFont] = None,
        renderer: Optional[MathRenderer] = None,
        text_color: str = COLOR_TEXT_PRIMARY,
        defer_math_rebuild_ms: int = 0,
        pending_mark: bool = False,
    ):
        super().__init__(parent)
        self.markdown_source = text or ""
        # True for a view that shows an answer while it streams: a formula whose image isn't ready is
        # a neutral mark, not its source (see `markdown_document`). Finished text and Chat leave it off.
        self._pending_mark: bool = bool(pending_mark)
        self._renderer = renderer or shared_math_renderer()
        self._text_color = text_color
        self.defer_math_rebuild_ms: int = int(defer_math_rebuild_ms)
        self._pending_rebuild: bool = False
        self._rebuild_timer = QTimer(self)
        self._rebuild_timer.setSingleShot(True)
        self._rebuild_timer.timeout.connect(self._on_deferred_rebuild_timeout)
        if font is not None:
            self._base_font = QFont(font)
        else:
            self._base_font = QFont(FONT_FAMILY_UI[0])
            self._base_font.setPointSizeF(FONT_SIZE_LG * 72.0 / 96.0)
        self._height_cache: OrderedDict[int, int] = OrderedDict()
        self._last_applied_height: Optional[int] = None
        self._needs_apply: bool = True
        self._initialized: bool = False
        self.setFont(self._base_font)

        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )

        # Nocturne accent link colour on the widget palette
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Link, QColor(COLOR_ACCENT_BASE))
        pal.setColor(QPalette.ColorRole.Text, QColor(COLOR_TEXT_PRIMARY))
        self.setPalette(pal)
        self.viewport().setAutoFillBackground(False)

        sp = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        sp.setHeightForWidth(True)
        self.setSizePolicy(sp)

        self._hint_width: float = 0.0
        self._last_layout_width: float = 0.0
        self._last_built_width: float = 0.0
        self._has_math: bool = False
        self._pending_keys: set = set()
        self._doc: Optional[QTextDocument] = None
        self._prev_doc: Optional[QTextDocument] = None

        self._compat_label = QLabel(self.markdown_source, self)
        self._compat_label.setTextFormat(Qt.TextFormat.PlainText)
        self._compat_label.hide()

        self.anchorClicked.connect(self._on_anchor_clicked)
        self.linkActivated.connect(open_chat_link)
        self._renderer.rendered.connect(self._on_math_rendered)

        super().setStyleSheet(
            f"background: transparent; border: none; padding: 0px; color: {self._text_color};"
        )
        self._rebuild_document(0.0)
        self._initialized = True

    def _on_anchor_clicked(self, url: QUrl) -> None:
        open_chat_link(url.toString())

    def _effective_dpr(self) -> float:
        try:
            dpr = float(self.devicePixelRatioF())
            return dpr if dpr > 0 else 1.0
        except Exception as e:
            log_once(f"chat_widget: _effective_dpr failed ({type(e).__name__})")
            return 1.0

    def setStyleSheet(self, styleSheet: str) -> None:  # noqa: N802 -- Qt's name
        old_color = self._text_color
        match = _COLOR_RE.search(styleSheet or "")
        if match:
            parsed = _parse_css_color(match.group(1))
            if parsed is not None:
                self._text_color = parsed
        combined = f"background: transparent; border: none; padding: 0px; {styleSheet or ''}"
        super().setStyleSheet(combined)
        if self._text_color.lower() != (old_color or "").lower():
            self._rebuild_document(self._current_target_width())

    @property
    def _applied_width(self) -> float:
        return self._last_layout_width

    def _clear_height_cache(self) -> None:
        if hasattr(self, "_height_cache"):
            self._height_cache.clear()

    def _store_cached_height(self, width: int, height: int) -> None:
        if not hasattr(self, "_height_cache"):
            return
        if width in self._height_cache:
            self._height_cache.move_to_end(width)
            self._height_cache[width] = height
            return
        if len(self._height_cache) >= 32:
            self._height_cache.popitem(last=False)
        self._height_cache[width] = height

    def clear(self) -> None:  # noqa: N802 -- Qt's name
        self.markdown_source = ""
        self._compat_label.setText("")
        self._clear_height_cache()
        super().clear()
        self._rebuild_document(0.0)

    def setDocument(self, doc: QTextDocument) -> None:  # noqa: N802 -- Qt's name
        self._clear_height_cache()
        self._needs_apply = True
        super().setDocument(doc)

    def setFont(self, font: QFont) -> None:  # noqa: N802 -- Qt's name
        self._base_font = QFont(font)
        super().setFont(font)
        self._clear_height_cache()
        if hasattr(self, "_initialized") and self._initialized:
            self._rebuild_document(self._current_target_width())

    @property
    def pending_mark(self) -> bool:
        return self._pending_mark

    @pending_mark.setter
    def pending_mark(self, value: bool) -> None:
        val = bool(value)
        if getattr(self, "_pending_mark", None) == val:
            return
        self._pending_mark = val
        if getattr(self, "_initialized", False) and self.markdown_source:
            self._rebuild_document(self._current_target_width())

    def set_markdown(self, text: str, *, pending_mark: Optional[bool] = None) -> None:
        mark_changed = (pending_mark is not None) and (bool(pending_mark) != self._pending_mark)
        if pending_mark is not None:
            self._pending_mark = bool(pending_mark)
        new_source = text or ""
        w = self._current_target_width()
        if (
            not mark_changed
            and new_source == self.markdown_source
            and self._doc is not None
            and abs(w - self._last_built_width) <= 0.5
        ):
            self._apply_text_width_and_height(w)
            return
        self.markdown_source = new_source
        self._compat_label.setText(self.markdown_source)
        self._rebuild_document(w)

    def setText(self, text: str) -> None:  # noqa: N802 -- QLabel compatibility
        self.set_markdown(text)

    def text(self) -> str:
        """Plain/markdown source text for compatibility with QLabel callers (`body_label.text()`)."""
        return self.markdown_source


    def textFormat(self) -> Qt.TextFormat:  # noqa: N802 -- QLabel compatibility
        return Qt.TextFormat.RichText

    def wordWrap(self) -> bool:  # noqa: N802 -- QLabel compatibility
        return True

    def _current_target_width(self) -> float:
        if self._last_layout_width > 0:
            return self._last_layout_width
        if self._hint_width > 0:
            return self._hint_width
        vw = self.viewport().width()
        if vw > 0 and self.isVisible():
            return float(vw)
        return 0.0

    def _on_deferred_rebuild_timeout(self) -> None:
        if getattr(self, "_pending_rebuild", False):
            self._pending_rebuild = False
            self._rebuild_document(self._current_target_width())

    def flush_deferred_rebuild(self) -> None:
        """Runs a pending rebuild now, and is a no-op when nothing is pending. Tests call it; they never sleep."""
        if hasattr(self, "_rebuild_timer") and self._rebuild_timer.isActive():
            self._rebuild_timer.stop()
        if getattr(self, "_pending_rebuild", False):
            self._pending_rebuild = False
            self._rebuild_document(self._current_target_width())

    def _rebuild_document(self, width: float = 0.0) -> None:
        if hasattr(self, "_rebuild_timer") and self._rebuild_timer.isActive():
            self._rebuild_timer.stop()
        self._pending_rebuild = False
        self._clear_height_cache()
        doc = markdown_document(
            self.markdown_source,
            self._base_font,
            renderer=self._renderer,
            colour=self._text_color,
            dpr=self._effective_dpr(),
            max_width=width if width > 0 else 0.0,
            pending_mark=self.pending_mark,
        )
        doc.setParent(self)
        doc.setDocumentMargin(0.0)
        self._prev_doc = self._doc
        self._doc = doc
        self._has_math = bool(getattr(doc, "has_math_spans", False))
        self._last_built_width = width if width > 0 else 0.0
        self._pending_keys = set(getattr(doc, "pending_math_keys", set()))
        self.setDocument(doc)
        self._needs_apply = True
        self._apply_text_width_and_height(width)

    def _apply_text_width_and_height(self, width: float) -> int:
        doc = self.document()
        if doc is None:
            return 0
        doc.setDocumentMargin(0.0)
        target_w = float(width)
        if target_w > 0:
            self._last_layout_width = target_w
            if abs(doc.textWidth() - target_w) > 0.5:
                doc.setTextWidth(target_w)
        else:
            doc.adjustSize()

        if not self.markdown_source:
            h = 0
        else:
            h = max(1, math.ceil(doc.size().height()))

        if target_w > 0 and self.markdown_source:
            self._store_cached_height(int(round(target_w)), h)

        should_apply = self._needs_apply or (self._last_applied_height != h)
        if target_w > 0:
            self._needs_apply = False
        self._last_applied_height = h
        if should_apply:
            super().setMinimumHeight(h)
            super().setMaximumHeight(h)
            self.updateGeometry()
            self.height_changed.emit(h)

        return h

    def _on_width_changed(self, width: float) -> int:
        if hasattr(self, "_rebuild_timer") and self._rebuild_timer.isActive():
            self._rebuild_timer.stop()
        self._pending_rebuild = False
        if width <= 0:
            return self.height()
        if self._has_math and abs(width - self._last_built_width) > 0.5:
            self._rebuild_document(width)
        else:
            self._apply_text_width_and_height(width)
        return self._last_applied_height if self._last_applied_height is not None else self.height()

    def _on_math_rendered(self, key: object) -> None:
        if key in self._pending_keys:
            self._rebuild_document(self._current_target_width())

    def set_text_width(self, width: float) -> int:
        return self._on_width_changed(float(width))

    def heightForWidth(self, width: int) -> int:  # noqa: N802 -- Qt's name
        if not self.markdown_source:
            return 0
        w = max(1, int(round(width)))
        self._hint_width = float(w)
        if w in self._height_cache:
            self._height_cache.move_to_end(w)
            return self._height_cache[w]

        doc = self.document()
        if doc is None:
            return 0

        # When the asked width is the document's current text width (within 0.5 px of doc.textWidth()),
        # read doc.size().height() and don't call setTextWidth (avoiding redundant layout per Ruqola's finding).
        if abs(doc.textWidth() - float(w)) <= 0.5:
            h = max(1, math.ceil(doc.size().height()))
            self._store_cached_height(w, h)
            return h

        # On a real miss, lay out once and store the answer in cache.
        h = self._layout_height_for_width(w)
        self._store_cached_height(w, h)
        return h

    def _layout_height_for_width(self, w: int) -> int:
        doc = self.document()
        if doc is None or not self.markdown_source:
            return 0
        doc.setDocumentMargin(0.0)
        target_w = max(1.0, float(w))
        prev_w = doc.textWidth()
        doc.setTextWidth(target_w)
        h = max(1, math.ceil(doc.size().height()))

        # Invariant: measuring never leaves the document at the wrong width.
        # If target_w differs from the view's current layout width, restore the document's
        # textWidth back to its current layout width.
        restore_w = self._last_layout_width if self._last_layout_width > 0 else prev_w
        if abs(restore_w - target_w) > 0.5:
            doc.setTextWidth(restore_w)
        return h

    def hasHeightForWidth(self) -> bool:  # noqa: N802 -- Qt's name
        return True

    def sizeHint(self) -> QSize:  # noqa: N802 -- Qt's name
        doc = self.document()
        w = int(math.ceil(doc.size().width())) if doc.size().width() > 0 else 200
        h = int(math.ceil(doc.size().height())) if self.markdown_source else 0
        return QSize(max(1, w), max(0, h))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 -- Qt's name
        doc = self.document()
        h = int(math.ceil(doc.size().height())) if self.markdown_source else 0
        return QSize(0, max(0, h))

    def setFixedWidth(self, w: int) -> None:  # noqa: N802 -- Qt's name
        super().setFixedWidth(w)
        if w > 0:
            self._on_width_changed(float(w))

    def _handle_resize_width(self, width: float) -> int:
        if width <= 0:
            return self.height()
        if self._has_math:
            if self.defer_math_rebuild_ms > 0:
                self._apply_text_width_and_height(width)
                if abs(width - self._last_built_width) > 0.5:
                    self._pending_rebuild = True
                    self._rebuild_timer.start(self.defer_math_rebuild_ms)
                else:
                    if hasattr(self, "_rebuild_timer") and self._rebuild_timer.isActive():
                        self._rebuild_timer.stop()
                    self._pending_rebuild = False
            else:
                if abs(width - self._last_built_width) > 0.5:
                    self._rebuild_document(width)
                else:
                    self._apply_text_width_and_height(width)
        else:
            self._apply_text_width_and_height(width)
        return self._last_applied_height if self._last_applied_height is not None else self.height()

    def resize(self, *args) -> None:  # noqa: N802 -- Qt's name
        super().resize(*args)
        w = self.width()
        if w > 0 and abs(float(w) - self._last_layout_width) > 0.5:
            self._handle_resize_width(float(w))

    def resizeEvent(self, event) -> None:  # noqa: N802 -- Qt's name
        super().resizeEvent(event)
        w = float(event.size().width())
        if w > 0 and abs(w - self._last_layout_width) > 0.5:
            self._handle_resize_width(w)

    def setVisible(self, visible: bool) -> None:  # noqa: N802 -- Qt's name
        if not visible and hasattr(self, "_rebuild_timer") and self._rebuild_timer.isActive():
            self._rebuild_timer.stop()
        super().setVisible(visible)

    def hideEvent(self, event) -> None:  # noqa: N802 -- Qt's name
        super().hideEvent(event)
        if hasattr(self, "_rebuild_timer") and self._rebuild_timer.isActive():
            self._rebuild_timer.stop()

    def showEvent(self, event) -> None:  # noqa: N802 -- Qt's name
        super().showEvent(event)
        if getattr(self, "_pending_rebuild", False):
            self._pending_rebuild = False
            self._rebuild_document(self._current_target_width())

    def closeEvent(self, event) -> None:  # noqa: N802 -- Qt's name
        if hasattr(self, "_rebuild_timer") and self._rebuild_timer.isActive():
            self._rebuild_timer.stop()
        super().closeEvent(event)


    def createMimeDataFromSelection(self) -> QMimeData:  # noqa: N802 -- Qt's name
        base_mime = super().createMimeDataFromSelection()
        cursor = self.textCursor()
        if not cursor.hasSelection():
            return base_mime
        start = cursor.selectionStart()
        end = cursor.selectionEnd()
        doc = self.document()
        parts: list[str] = []
        emitted_full_spans: set[int] = set()
        last_continuation_span: Optional[int] = None
        first_block = True
        block = doc.begin()
        while block.isValid():
            b_start = block.position()
            b_end = b_start + block.length() - 1  # exclude trailing block separator
            if b_end >= start and b_start <= end:
                if not first_block and b_start > start:
                    parts.append("\n")
                first_block = False
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    if frag.isValid():
                        f_start = frag.position()
                        f_end = f_start + frag.length()
                        s0 = max(start, f_start)
                        s1 = min(end, f_end)
                        if s0 < s1:
                            cf = frag.charFormat()
                            if cf.isImageFormat():
                                span_id = cf.property(_MATH_SPAN_ID_PROP)
                                alt = cf.property(QTextFormat.Property.ImageAltText)
                                if isinstance(alt, str) and alt:
                                    if isinstance(span_id, int):
                                        emitted_full_spans.add(span_id)
                                    last_continuation_span = None
                                    parts.append(alt * max(1, s1 - s0))
                                elif alt == "":
                                    if isinstance(span_id, int) and span_id in emitted_full_spans:
                                        pass
                                    else:
                                        piece_src = cf.property(_MATH_PIECE_PROP)
                                        if isinstance(piece_src, str) and piece_src:
                                            if (
                                                last_continuation_span == span_id
                                                and parts
                                                and not parts[-1].endswith((" ", "\n"))
                                            ):
                                                parts.append(" ")
                                            parts.append(piece_src)
                                            last_continuation_span = (
                                                span_id if isinstance(span_id, int) else None
                                            )
                            else:
                                last_continuation_span = None
                                seg = frag.text()[s0 - f_start : s1 - f_start]
                                parts.append(seg.replace("\u2029", "\n"))
                    it += 1
            if b_start > end:
                break
            block = block.next()
        mime = QMimeData()
        if base_mime is not None and base_mime.hasHtml():
            mime.setHtml(base_mime.html())
        mime.setText("".join(parts))
        return mime



ChatMarkdownLabel = MathTextView


class AgentAvatar(QWidget):
    """
    24-28px circular avatar badge with agent icon/initials and role color tint.
    """

    def __init__(self, name: str = "AGY", role: str = "orchestrator", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(28, 28)
        self.name = name
        self.role = role

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        r = 13.0

        if self.role == "user" or self.name.lower() == "you":
            bg = QColor(145, 132, 217, 75)
            text_color = QColor(210, 206, 253)
            label = "U"
        elif self.name.lower() in ("agy", "orchestrator"):
            bg = QColor(145, 132, 217)
            text_color = QColor(26, 27, 43)
            label = "✦"
        elif self.name.lower() == "claude":
            bg = QColor(251, 191, 36)
            text_color = QColor(26, 27, 43)
            label = "✹"
        elif self.name.lower() == "openclaw":
            bg = QColor(63, 66, 77)
            text_color = QColor(207, 211, 229)
            label = "◫"
        elif self.name.lower() == "hermes":
            bg = QColor(63, 66, 77)
            text_color = QColor(207, 211, 229)
            label = "⬡"
        else:
            bg = QColor(63, 66, 77)
            text_color = QColor(207, 211, 229)
            label = self.name[:2].upper()

        painter.setBrush(QBrush(bg))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(cx, cy), r, r)

        painter.setPen(text_color)
        font = QFont("Segoe UI", 8)
        font.setWeight(QFont.Weight.Bold)
        painter.setFont(font)
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, label)


class ToolCallout(QWidget):
    """
    Compact terminal/command snippet box for agent tool execution
    (e.g., 'shell · npm run build 2>&1 | tail -40 · 38s · exit 1').
    """

    def __init__(self, command: str, status_text: str = "exit 0", duration: str = "0.4s", parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)

        # Terminal prompt symbol
        prompt_lbl = QLabel(">_")
        prompt_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.45); font-family: 'Consolas', monospace; font-size: 8.5pt; font-weight: bold;")
        layout.addWidget(prompt_lbl)

        # Command text
        cmd_lbl = QLabel(command)
        cmd_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.75); font-family: 'Consolas', monospace; font-size: 8.5pt;")
        cmd_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(cmd_lbl, 1)

        # Telemetry & status pill
        is_error = "exit 0" not in status_text.lower()
        pill_color = "#dc7f74" if is_error else "#7fc39a"
        status_lbl = QLabel(f"{duration} · {status_text}")
        status_lbl.setStyleSheet(f"color: {pill_color}; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600;")
        layout.addWidget(status_lbl)

        self.setStyleSheet(
            "ToolCallout { background: rgba(11, 13, 20, 0.7); border: 1px solid rgba(233, 233, 237, 0.1); border-radius: 6px; }"
        )


class MessageBubble(QWidget):
    """
    Individual message container supporting user (right-aligned lavender)
    and agent (left-aligned obsidian card with avatar and header).
    """

    def __init__(
        self,
        sender_name: str,
        text: str,
        timestamp: str = "12:00",
        role: str = "agent",
        tool_call: Optional[ToolCallout] = None,
        badge: Optional[str] = None,
        channel_tag: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.sender_name = sender_name
        self.role = role
        self.is_user = (role == "user" or sender_name.lower() == "you")
        self.is_notice = role == "notice"

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(8, 6, 8, 6)
        root_layout.setSpacing(4)

        if self.is_user:
            # User message: right aligned
            row = QHBoxLayout()
            row.addStretch()

            bubble = QFrame()
            bubble.setStyleSheet(
                "background: rgba(145, 132, 217, 0.16); border: 1px solid rgba(145, 132, 217, 0.32); "
                "border-radius: 14px; padding: 8px 14px;"
            )
            bubble_layout = QVBoxLayout(bubble)
            bubble_layout.setContentsMargins(2, 2, 2, 2)
            lbl = MathTextView(text, text_color="#f3f5fe")
            lbl.setStyleSheet("color: #f3f5fe; font-size: 9.5pt; font-family: 'Segoe UI'; line-height: 1.5;")
            self.text_label = lbl
            bubble_layout.addWidget(lbl)
            row.addWidget(bubble, 0)
            root_layout.addLayout(row)

            # Timestamp
            ts_lbl = QLabel(f"You · {timestamp}")
            ts_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.35); font-size: 7.5pt; font-family: 'Segoe UI';")
            ts_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
            root_layout.addWidget(ts_lbl)

        else:
            # Agent message: left aligned with avatar
            row = QHBoxLayout()
            row.setSpacing(10)
            row.setAlignment(Qt.AlignmentFlag.AlignTop)

            avatar = AgentAvatar(sender_name, role, self)
            row.addWidget(avatar, 0, Qt.AlignmentFlag.AlignTop)

            content_col = QWidget()
            content_layout = QVBoxLayout(content_col)
            content_layout.setContentsMargins(0, 0, 0, 0)
            content_layout.setSpacing(6)

            # Header
            header_row = QHBoxLayout()
            header_row.setSpacing(7)
            name_lbl = QLabel(sender_name)
            name_lbl.setTextFormat(Qt.TextFormat.PlainText)
            name_lbl.setStyleSheet("color: #f3f5fe; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600;")
            header_row.addWidget(name_lbl)

            if badge:
                badge_bg = "rgba(145, 132, 217, 0.2)" if "ACT" in badge else "rgba(233, 233, 237, 0.08)"
                badge_fg = "#d2cefd" if "ACT" in badge else "rgba(233, 233, 237, 0.55)"
                badge_lbl = QLabel(badge)
                badge_lbl.setStyleSheet(
                    f"background: {badge_bg}; border-radius: 4px; color: {badge_fg}; "
                    "font-size: 7pt; font-family: 'Segoe UI'; font-weight: 600; padding: 1px 5px;"
                )
                header_row.addWidget(badge_lbl)

            if channel_tag:
                tag_lbl = QLabel(f"#{channel_tag}")
                tag_lbl.setTextFormat(Qt.TextFormat.PlainText)
                tag_lbl.setStyleSheet("color: #d2cefd; font-size: 8pt; font-family: 'Segoe UI'; font-weight: 500;")
                header_row.addWidget(tag_lbl)

            ts_lbl = QLabel(timestamp)
            ts_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.35); font-size: 8pt; font-family: 'Segoe UI';")
            header_row.addWidget(ts_lbl)
            header_row.addStretch()
            content_layout.addLayout(header_row)

            # Bubble (a notice from Shadow Cursor itself is quieter: no card, a lavender rule)
            bubble = QFrame()
            if self.is_notice:
                bubble.setStyleSheet(
                    "background: rgba(145, 132, 217, 0.07); border: none; "
                    "border-left: 2px solid rgba(145, 132, 217, 0.55); border-radius: 4px; padding: 6px 12px;"
                )
            else:
                bubble.setStyleSheet(
                    "background: rgba(18, 20, 32, 0.65); border: 1px solid rgba(233, 233, 237, 0.10); "
                    "border-radius: 12px; padding: 8px 14px;"
                )
            bubble_layout = QVBoxLayout(bubble)
            bubble_layout.setContentsMargins(2, 2, 2, 2)
            lbl = MathTextView(text, text_color="#e9e9ed")
            color = "rgba(233, 233, 237, 0.78)" if self.is_notice else "#e9e9ed"
            lbl.setStyleSheet(f"color: {color}; font-size: 9.5pt; font-family: 'Segoe UI'; line-height: 1.5;")
            self.text_label = lbl
            bubble_layout.addWidget(lbl)
            content_layout.addWidget(bubble)

            # Tool callout if present
            if tool_call:
                content_layout.addWidget(tool_call)

            row.addWidget(content_col, 1)
            root_layout.addLayout(row)


class ApprovalCard(QWidget):
    """
    In-thread interactive approval card (Turn 2b, Turn 1f).
    Rendered inside TranscriptFeed when an orchestrator or worker needs operator permission
    before executing disk writes or destructive commands.
    Provides three interactive actions: 'Approve once', 'Always for shell', 'Deny'.

    #038 O7 (decision 19): with `protected_files`, the card is a protected close's (plan Q10): it
    lists the files and offers "Approve merge" and "Decline" (no "always"). A click shows it as
    pending and emits `approved`/`denied`; the ChatWidget asks the RunHost off the Qt thread and
    either resolves the card or restores its buttons (`restore_buttons`) on a refusal.
    """

    approved = pyqtSignal(str)
    always_allowed = pyqtSignal(str)
    denied = pyqtSignal(str)

    def __init__(
        self,
        command: str = "git checkout -- src/render/frame.ts && npm i codec@0.4.1",
        reason: str = "Approval needed — this writes to disk",
        sender_name: str = "Orchestrator",
        timestamp: str = "14:04",
        parent: Optional[QWidget] = None,
        approval_id: Optional[str] = None,
        protected_files: Optional[List[str]] = None,
    ):
        super().__init__(parent)
        self.command = command
        self.reason = reason
        self.sender_name = sender_name
        self.timestamp = timestamp
        self.approval_id = approval_id
        self.protected = protected_files is not None
        self.protected_files = list(protected_files or [])
        self.resolved = False
        # O7 review (S4): approved, but the re-driven close didn't start (refused, or one already
        # running): nothing merged, so the ledger's APPROVED doesn't mark the card merged.
        self.close_not_started = False

        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(8, 6, 8, 6)
        root_layout.setSpacing(10)
        root_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        # Left avatar
        avatar = AgentAvatar(sender_name, "orchestrator", self)
        root_layout.addWidget(avatar, 0, Qt.AlignmentFlag.AlignTop)

        # Right content frame
        self.card_frame = QFrame(self)
        self.card_frame.setStyleSheet(
            "QFrame { background: rgba(220, 127, 116, 0.09); "
            "border: 1px solid rgba(220, 127, 116, 0.35); border-radius: 14px; }"
        )
        card_layout = QVBoxLayout(self.card_frame)
        card_layout.setContentsMargins(15, 13, 15, 13)
        card_layout.setSpacing(10)

        # Warning header row
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)

        warn_icon = QLabel("⚠", self.card_frame)
        warn_icon.setStyleSheet("color: #dc7f74; font-size: 11pt; font-weight: bold;")
        hdr_row.addWidget(warn_icon)

        self.reason_label = QLabel(reason, self.card_frame)
        self.reason_label.setTextFormat(Qt.TextFormat.PlainText)
        self.reason_label.setStyleSheet("color: #f3f5fe; font-size: 9.5pt; font-family: 'Segoe UI'; font-weight: 500;")
        hdr_row.addWidget(self.reason_label)
        hdr_row.addStretch()

        time_lbl = QLabel(timestamp, self.card_frame)
        time_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.35); font-size: 8pt; font-family: 'Segoe UI';")
        hdr_row.addWidget(time_lbl)
        card_layout.addLayout(hdr_row)

        # Monospace command callout
        self.cmd_box = QFrame(self.card_frame)
        self.cmd_box.setStyleSheet(
            "QFrame { background: rgba(11, 13, 20, 0.75); border: 1px solid rgba(233, 233, 237, 0.08); "
            "border-radius: 8px; }"
        )
        cmd_layout = QHBoxLayout(self.cmd_box)
        cmd_layout.setContentsMargins(11, 9, 11, 9)
        self.cmd_label = QLabel(command, self.cmd_box)
        self.cmd_label.setTextFormat(Qt.TextFormat.PlainText)
        self.cmd_label.setStyleSheet("color: #d2cefd; font-family: 'Consolas', monospace; font-size: 8.5pt;")
        self.cmd_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        cmd_layout.addWidget(self.cmd_label)
        card_layout.addWidget(self.cmd_box)

        # A protected close's files (plan Q10), one per line, plain text
        self.files_label = None
        if self.protected:
            listed = "\n".join(self.protected_files) or "(no files listed)"
            self.files_label = QLabel(f"Protected files:\n{listed}", self.card_frame)
            self.files_label.setTextFormat(Qt.TextFormat.PlainText)
            self.files_label.setWordWrap(True)
            self.files_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.files_label.setStyleSheet(
                "color: #e9e9ed; font-family: 'Consolas', monospace; font-size: 8.5pt;"
            )
            card_layout.addWidget(self.files_label)

        # Button group container
        self.button_container = QWidget(self.card_frame)
        btn_layout = QHBoxLayout(self.button_container)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(8)

        self.approve_once_btn = QPushButton("Approve once", self.button_container)
        self.approve_once_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_once_btn.setStyleSheet(
            "QPushButton { background: #9184d9; border: none; border-radius: 6px; color: #151626; "
            "padding: 5px 14px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 600; } "
            "QPushButton:hover { background: #d2cefd; } "
            "QPushButton:pressed { background: #7b6cc4; }"
        )
        self.approve_once_btn.clicked.connect(self._on_approve_once)
        btn_layout.addWidget(self.approve_once_btn)

        self.always_shell_btn = QPushButton("Always for shell", self.button_container)
        self.always_shell_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.always_shell_btn.setStyleSheet(
            "QPushButton { background: rgba(233, 233, 237, 0.08); border: 1px solid rgba(233, 233, 237, 0.18); "
            "border-radius: 6px; color: #f3f5fe; padding: 5px 14px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 500; } "
            "QPushButton:hover { background: rgba(233, 233, 237, 0.16); }"
        )
        self.always_shell_btn.clicked.connect(self._on_always_shell)
        btn_layout.addWidget(self.always_shell_btn)

        self.deny_btn = QPushButton("Deny", self.button_container)
        self.deny_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deny_btn.setStyleSheet(
            "QPushButton { background: rgba(220, 127, 116, 0.10); border: 1px solid rgba(220, 127, 116, 0.35); "
            "border-radius: 6px; color: #e8a79f; padding: 5px 14px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 500; } "
            "QPushButton:hover { background: rgba(220, 127, 116, 0.22); color: #ffffff; }"
        )
        self.deny_btn.clicked.connect(self._on_deny)
        btn_layout.addWidget(self.deny_btn)

        btn_layout.addStretch()
        card_layout.addWidget(self.button_container)

        if self.protected:
            self.approve_once_btn.setText("Approve merge")
            self.deny_btn.setText("Decline")
            self.always_shell_btn.hide()
        # the protected kind's names for the same two buttons
        self.approve_btn = self.approve_once_btn
        self.decline_btn = self.deny_btn

        # Resolution status banner (hidden until action taken)
        self.status_banner = QWidget(self.card_frame)
        status_layout = QHBoxLayout(self.status_banner)
        status_layout.setContentsMargins(0, 0, 0, 0)
        self.status_label = QLabel("", self.status_banner)
        status_layout.addWidget(self.status_label)
        self.status_banner.hide()
        card_layout.addWidget(self.status_banner)

        root_layout.addWidget(self.card_frame, 1)

    def _on_approve_once(self):
        if self.protected:
            self.set_pending("Approving the merge…")
            self.approved.emit(self.command)
            return
        self.button_container.hide()
        self.status_label.setText("✓ Approved by operator · executing command...")
        self.status_label.setStyleSheet("color: #7fc39a; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600;")
        self.status_banner.show()
        self.approved.emit(self.command)

    def _on_always_shell(self):
        self.button_container.hide()
        self.status_label.setText("✓ Always allowed for shell · auto-approval rule saved")
        self.status_label.setStyleSheet("color: #7fc39a; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600;")
        self.status_banner.show()
        self.always_allowed.emit(self.command)

    def _on_deny(self):
        if self.protected:
            self.set_pending("Declining…")
            self.denied.emit(self.command)
            return
        self.button_container.hide()
        self.status_label.setText("× Denied by operator · step execution aborted")
        self.status_label.setStyleSheet("color: #dc7f74; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600;")
        self.status_banner.show()
        self.denied.emit(self.command)

    def set_resolved(self, text: str, color: str):
        """Reflects a resolution recorded elsewhere (the ledger, on the next state.py poll) --
        used for #038 Phase 2 wiring so a remote or already-applied decision still renders,
        rather than only the three button handlers above ever updating this banner."""
        self.resolved = True
        self.button_container.hide()
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {color}; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600;")
        self.status_banner.show()

    def set_pending(self, text: str):
        """#038 O7: a decision on its way to the RunHost -- the buttons hidden until it answers."""
        self.button_container.hide()
        self.status_label.setText(text)
        self.status_label.setStyleSheet("color: #8b8f9a; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600;")
        self.status_banner.show()

    def restore_buttons(self):
        """#038 O7: the RunHost refused the decision; the card waits for one again."""
        if self.resolved:
            return
        self.status_banner.hide()
        self.button_container.show()


class RosterShelf(QWidget):
    """
    Horizontal row of avatar chips showing connected participants (You, AGY, Claude, etc.)
    with live network connectivity status indicators: Green = Connected, Red = Disconnected.
    """

    def __init__(self, participants: Optional[List[tuple]] = None, parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        if participants is None:
            participants = [
                ("You", True),
                ("AGY", True),
                ("Claude", True),
                ("Hermes", False),
                ("OpenClaw", True),
            ]

        self.chips: dict = {}

        for name, connected in participants:
            chip = QFrame(self)
            status_str = "Connected" if connected else "Disconnected"
            chip.setToolTip(f"{name} · {status_str}")
            chip.setStyleSheet(
                "QFrame { background: rgba(233, 233, 237, 0.05); border: 1px solid rgba(233, 233, 237, 0.12); "
                "border-radius: 11px; padding: 1px 8px 1px 5px; }"
            )
            chip_layout = QHBoxLayout(chip)
            chip_layout.setContentsMargins(2, 1, 2, 1)
            chip_layout.setSpacing(5)

            # Connectivity dot: Green (#7fc39a) for Connected, Red (#dc7f74) for Disconnected
            dot = QWidget(chip)
            dot.setFixedSize(7, 7)
            dot_color = "#7fc39a" if connected else "#dc7f74"
            dot.setStyleSheet(f"background: {dot_color}; border-radius: 3.5px;")
            chip_layout.addWidget(dot)

            lbl = QLabel(name, chip)
            lbl.setStyleSheet("color: rgba(233, 233, 237, 0.75); font-size: 8pt; font-family: 'Segoe UI'; font-weight: 500;")
            chip_layout.addWidget(lbl)

            self.chips[name] = chip
            layout.addWidget(chip)

        layout.addStretch()


class TranscriptFeed(QScrollArea):
    """
    Scrollable message feed with smooth autoscroll to bottom.
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet(
            "QScrollArea { background: transparent; border: none; } "
            "QScrollBar:vertical { width: 6px; background: transparent; margin: 2px; } "
            "QScrollBar::handle:vertical { background: rgba(233, 233, 237, 0.2); border-radius: 3px; min-height: 20px; } "
            "QScrollBar::handle:vertical:hover { background: rgba(145, 132, 217, 0.5); } "
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; } "
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
        )

        self.feed_container = QWidget(self)
        self.feed_layout = QVBoxLayout(self.feed_container)
        self.feed_layout.setContentsMargins(10, 10, 10, 10)
        self.feed_layout.setSpacing(12)
        self.feed_layout.addStretch()
        self.setWidget(self.feed_container)

        vbar = self.verticalScrollBar()
        if vbar:
            vbar.rangeChanged.connect(self._on_range_changed)

    def _on_range_changed(self, min_val: int, max_val: int):
        vbar = self.verticalScrollBar()
        if vbar:
            vbar.setValue(max_val)

    def add_message(
        self,
        sender_name: str,
        text: str,
        timestamp: str = "12:00",
        role: str = "agent",
        tool_call: Optional[ToolCallout] = None,
        badge: Optional[str] = None,
        channel_tag: Optional[str] = None,
    ):
        bubble = MessageBubble(sender_name, text, timestamp, role, tool_call, badge, channel_tag, self.feed_container)
        idx = max(0, self.feed_layout.count() - 1)
        self.feed_layout.insertWidget(idx, bubble)
        self.scroll_to_bottom()

    def add_approval_card(
        self,
        command: str = "git checkout -- src/render/frame.ts && npm i codec@0.4.1",
        reason: str = "Approval needed — this writes to disk",
        sender_name: str = "Orchestrator",
        timestamp: str = "14:04",
        approval_id: Optional[str] = None,
        protected_files: Optional[List[str]] = None,
    ) -> ApprovalCard:
        card = ApprovalCard(command, reason, sender_name, timestamp, self.feed_container, approval_id, protected_files)
        idx = max(0, self.feed_layout.count() - 1)
        self.feed_layout.insertWidget(idx, card)
        self.scroll_to_bottom()
        return card

    def scroll_to_bottom(self):
        vbar = self.verticalScrollBar()
        if vbar:
            vbar.setValue(vbar.maximum())

    def clear(self):
        """Removes every rendered bubble/card, keeping the trailing stretch. Used when switching
        to a different run (#038 Phase 2 review) -- see SwarmView.clear() for the same need."""
        while self.feed_layout.count() > 1:
            item = self.feed_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()


class ChatTextEdit(QTextEdit):
    """
    Text input for ChatComposer that intercepts Enter (to submit)
    and Shift+Enter (to insert a newline).
    Auto-resizes dynamically between 38px and 120px height based on content.
    """

    submit_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setPlaceholderText("Message the orchestrator…")
        self.setAcceptRichText(False)
        self.setStyleSheet(
            "QTextEdit { background: rgba(18, 20, 32, 0.6); border: 1px solid rgba(233, 233, 237, 0.16); "
            "border-radius: 8px; color: #f3f5fe; padding: 6px 10px; font-size: 9.5pt; font-family: 'Segoe UI'; } "
            "QTextEdit:focus { border-color: rgba(145, 132, 217, 0.55); background: rgba(18, 20, 32, 0.85); }"
        )
        self.setFixedHeight(38)
        self.textChanged.connect(self._adjust_height)

    def text(self) -> str:
        """Compatibility helper for callers expecting QLineEdit.text()."""
        return self.toPlainText()

    def _adjust_height(self):
        doc_height = int(self.document().size().height()) + 14
        new_height = max(38, min(120, doc_height))
        self.setFixedHeight(new_height)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.insertPlainText("\n")
                return
            else:
                event.accept()
                self.submit_requested.emit()
                return
        super().keyPressEvent(event)


class ChatComposer(QWidget):
    """
    Bottom input bar with multiline text entry, vector Send button, and shortcut hints.
    """

    message_submitted = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 12)
        layout.setSpacing(6)

        # Input row
        input_row = QHBoxLayout()
        input_row.setSpacing(8)

        self.input_field = ChatTextEdit(self)
        self.input_field.submit_requested.connect(self._submit)
        input_row.addWidget(self.input_field, 1)

        self.send_btn = QPushButton("Send ↑", self)
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.setStyleSheet(
            "QPushButton { background: #9184d9; border: none; border-radius: 8px; color: #151626; "
            "padding: 8px 16px; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600; } "
            "QPushButton:hover { background: #d2cefd; } "
            "QPushButton:pressed { background: #7b6cc4; }"
        )
        self.send_btn.clicked.connect(self._submit)
        input_row.addWidget(self.send_btn, 0, Qt.AlignmentFlag.AlignBottom)

        layout.addLayout(input_row)

        # #038 O7 (decision 10): why the composer is disabled (a worker room, All)
        self.blocked_label = QLabel("", self)
        self.blocked_label.setTextFormat(Qt.TextFormat.PlainText)
        self.blocked_label.setWordWrap(True)
        self.blocked_label.setStyleSheet("color: rgba(233, 233, 237, 0.55); font-size: 8.5pt; font-family: 'Segoe UI';")
        self.blocked_label.hide()
        layout.addWidget(self.blocked_label)

        # Shortcut hint
        hint_lbl = QLabel("Enter send · Shift+Enter newline", self)
        hint_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.35); font-size: 7.5pt; font-family: 'Segoe UI';")
        hint_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        layout.addWidget(hint_lbl)

    @property
    def is_blocked(self) -> bool:
        return not self.input_field.isEnabled()

    def set_blocked(self, text: Optional[str]):
        """None: the composer sends. A line: it is disabled, and the line says why."""
        blocked = bool(text)
        self.input_field.setEnabled(not blocked)
        self.send_btn.setEnabled(not blocked)
        self.blocked_label.setText(text or "")
        self.blocked_label.setVisible(blocked)

    def _submit(self):
        if self.is_blocked:
            return
        text = self.input_field.toPlainText().strip()
        if text:
            self.input_field.clear()
            self.message_submitted.emit(text)


def _config_engine() -> str:
    """OrchestrationConfig.orchestrator_engine, read at call time (tests replace the config)."""
    from src import config as app_config  # the module attribute, not the name imported above

    return (app_config.ORCHESTRATION_CONFIG.orchestrator_engine or "claude").lower()


class EmptyOrchestrationView(QWidget):
    """
    Idle/Empty Dashboard State for the central work area (Turn 1h).
    Displays the 'Nothing to orchestrate' welcome hero, shortcuts reminders,
    and a Direct Task Launcher composer to start runs directly from Full Shadow.
    """

    start_run_requested = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(30, 24, 30, 20)
        layout.setSpacing(0)

        layout.addStretch(1)

        # Center Hero Content
        hero = QWidget(self)
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(0, 0, 0, 0)
        hero_layout.setSpacing(12)
        hero_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # 66px circular sparkle badge
        sparkle_badge = QLabel("✦", hero)
        sparkle_badge.setFixedSize(66, 66)
        sparkle_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sparkle_badge.setStyleSheet(
            "background: rgba(145, 132, 217, 0.12); border: 1px solid rgba(145, 132, 217, 0.40); "
            "border-radius: 33px; color: #9184d9; font-size: 24pt;"
        )
        hero_layout.addWidget(sparkle_badge, 0, Qt.AlignmentFlag.AlignCenter)

        # Title
        title_lbl = QLabel("Nothing to orchestrate", hero)
        title_lbl.setStyleSheet("color: #f3f5fe; font-size: 16pt; font-family: 'Segoe UI'; font-weight: 600; letter-spacing: -0.01em;")
        title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hero_layout.addWidget(title_lbl, 0, Qt.AlignmentFlag.AlignCenter)

        # Subtitle
        sub_lbl = QLabel(hero)
        sub_lbl.setText(
            "Ambient Shadow is handling your desktop on its own.<br>"
            "Full Shadow only fills up when a task is elevated,<br>"
            "or when you type an instruction below."
        )
        sub_lbl.setWordWrap(True)
        sub_lbl.setFixedWidth(480)
        sub_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.55); font-size: 9.5pt; font-family: 'Segoe UI';")
        sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hero_layout.addWidget(sub_lbl, 0, Qt.AlignmentFlag.AlignCenter)

        # Shortcut hints row
        hints_row = QHBoxLayout()
        hints_row.setSpacing(20)
        hints_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        for key, desc in [("Alt+F2", "toggle"), ("Ctrl+Alt+Space", "prompt bar"), ("Esc", "back to window")]:
            hint_lbl = QLabel(f"<span style='color: rgba(233, 233, 237, 0.7); font-weight: 600;'>{key}</span> <span style='color: rgba(233, 233, 237, 0.4);'>{desc}</span>")
            hint_lbl.setStyleSheet("font-size: 8.5pt; font-family: 'Segoe UI';")
            hints_row.addWidget(hint_lbl)

        hero_layout.addLayout(hints_row)
        layout.addWidget(hero)

        layout.addStretch(1)

        # Bottom Direct Launcher Card
        launcher_card = QFrame(self)
        launcher_card.setStyleSheet(
            "QFrame { background: rgba(32, 34, 48, 0.9); border: 1px solid rgba(233, 233, 237, 0.12); "
            "border-radius: 14px; }"
        )
        launcher_layout = QVBoxLayout(launcher_card)
        launcher_layout.setContentsMargins(16, 14, 16, 14)
        launcher_layout.setSpacing(8)

        input_row = QHBoxLayout()
        input_row.setSpacing(10)

        self.launcher_input = QLineEdit(launcher_card)
        self.launcher_input.setPlaceholderText("Give the orchestrator a task…")
        self.launcher_input.setFixedHeight(38)
        self.launcher_input.setStyleSheet(
            "QLineEdit { background: rgba(18, 20, 32, 0.7); border: 1px solid rgba(233, 233, 237, 0.15); "
            "border-radius: 8px; color: #f3f5fe; padding: 0 12px; font-size: 9.5pt; font-family: 'Segoe UI'; } "
            "QLineEdit:focus { border-color: rgba(145, 132, 217, 0.55); }"
        )
        self.launcher_input.returnPressed.connect(self._on_start_run)
        input_row.addWidget(self.launcher_input, 1)

        self.start_btn = QPushButton("Start run ↑", launcher_card)
        self.start_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start_btn.setFixedHeight(38)
        self.start_btn.setStyleSheet(
            "QPushButton { background: #9184d9; border: none; border-radius: 8px; color: #151626; "
            "padding: 0 18px; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600; } "
            "QPushButton:hover { background: #d2cefd; } "
            "QPushButton:pressed { background: #7b6cc4; }"
        )
        self.start_btn.clicked.connect(self._on_start_run)
        input_row.addWidget(self.start_btn, 0)

        launcher_layout.addLayout(input_row)

        # Footer telemetry & engine segment (Turn 1h)
        footer_row = QHBoxLayout()
        footer_row.setContentsMargins(2, 2, 2, 0)
        footer_row.setSpacing(8)

        auth_lbl = QLabel("Full authority: shell, files, web, subagents", launcher_card)
        auth_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.42); font-size: 8pt; font-family: 'Segoe UI';")
        footer_row.addWidget(auth_lbl)

        footer_row.addStretch()

        orch_lbl = QLabel("Orchestrator", launcher_card)
        orch_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.42); font-size: 8pt; font-family: 'Segoe UI';")
        footer_row.addWidget(orch_lbl)

        seg_container = QFrame(launcher_card)
        seg_container.setStyleSheet(
            "QFrame { background: rgba(18, 20, 32, 0.6); border: 1px solid rgba(233, 233, 237, 0.12); "
            "border-radius: 6px; padding: 1px; }"
        )
        seg_layout = QHBoxLayout(seg_container)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)

        self.agy_btn = QPushButton("AGY", seg_container)
        self.agy_btn.setCheckable(True)
        seg_layout.addWidget(self.agy_btn)

        self.claude_btn = QPushButton("Claude", seg_container)
        self.claude_btn.setCheckable(True)
        seg_layout.addWidget(self.claude_btn)

        # #038 O7 (decision 22, from 0c89629): the pair is exclusive (a QButtonGroup), the default
        # is OrchestrationConfig.orchestrator_engine (so its env override shows), and
        # selected_engine() is the one reader. An engine the toggle doesn't name leaves both off.
        self._engine_group = QButtonGroup(self)
        self._engine_group.setExclusive(True)
        self._engine_group.addButton(self.agy_btn)
        self._engine_group.addButton(self.claude_btn)
        self._default_engine = _config_engine()
        if self._default_engine == "agy":
            self.agy_btn.setChecked(True)
        elif self._default_engine == "claude":
            self.claude_btn.setChecked(True)
        self.agy_btn.toggled.connect(self._update_engine_button_styles)
        self.claude_btn.toggled.connect(self._update_engine_button_styles)
        self._update_engine_button_styles()

        footer_row.addWidget(seg_container)
        launcher_layout.addLayout(footer_row)

        layout.addWidget(launcher_card)

    _ENGINE_BTN_ACTIVE_STYLE = (
        "QPushButton { background: rgba(145, 132, 217, 0.2); border: 1px solid rgba(145, 132, 217, 0.5); "
        "border-radius: 4px; color: #9184d9; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; padding: 2px 7px; } "
        "QPushButton:hover { background: rgba(145, 132, 217, 0.3); }"
    )
    _ENGINE_BTN_INACTIVE_STYLE = (
        "QPushButton { background: transparent; border: none; border-radius: 4px; "
        "color: rgba(233, 233, 237, 0.5); font-size: 7.5pt; font-family: 'Segoe UI'; padding: 2px 7px; } "
        "QPushButton:hover { color: #f3f5fe; }"
    )

    def _update_engine_button_styles(self, *_args):
        for btn in (self.agy_btn, self.claude_btn):
            btn.setStyleSheet(self._ENGINE_BTN_ACTIVE_STYLE if btn.isChecked() else self._ENGINE_BTN_INACTIVE_STYLE)

    def selected_engine(self) -> str:
        """The one reader of the toggle: "agy", "claude", or (neither checked) the configured
        engine as given, which RunHost.start_run then refuses with its reason."""
        if self.agy_btn.isChecked():
            return "agy"
        if self.claude_btn.isChecked():
            return "claude"
        return self._default_engine

    def _on_start_run(self):
        text = self.launcher_input.text().strip()
        if text:
            self.launcher_input.clear()
            self.start_run_requested.emit(text)


class ChatWidget(BaseDashboardWidget):
    """
    Complete modular panel for Agent Chat & Multi-Agent Transcript (Turn 6a, 2b, 1h).
    Integrates channel tabs, RosterShelf, TranscriptFeed with in-thread ApprovalCards,
    ChatComposer, and an EmptyOrchestrationView for idle stage states.

    #038 O7 rooms (decision 9): `rooms` maps a room key -- `run`, `all` or `worker:<wid>` -- to its
    TranscriptFeed and `room_buttons` to its header button (label plus unread count). A ledger
    message lands in the room of its channel (`run`; `worker:<wid>`, or a bare worker id of the
    run on an older row) and always in All; any other channel (`status`, the old `mail`) is in All
    only. The demo keeps its two sample rooms.
    """

    start_run_requested = pyqtSignal(str)
    # A line from Shadow Cursor itself (a refusal from the RunHost), posted from any thread and
    # shown on the Qt thread (#038 O6)
    notice_posted = pyqtSignal(str)
    # #038 O7 (decision 5): "Start a new run" under an ended run
    new_run_requested = pyqtSignal()
    # #038 O7 (decision 19): a protected close's decision came back from the RunHost, emitted from
    # its background thread: (run_id, approval_id, "approve" | "decline", result dict)
    approval_decided = pyqtSignal(str, str, str, object)

    def __init__(self, parent: Optional[QWidget] = None, demo: bool = False):
        super().__init__(parent, widget_id="chat", display_name="Chat")
        self.demo = demo
        self.run_id: Optional[str] = None
        self.runs_root = None
        # The orchestration RunHost (#038 O6, decision 16), or None: the composer then writes the
        # ledger itself, as before
        self.run_host: Optional[Any] = None
        self._approval_cards: dict = {}
        # #038 O7: the attached run has ended (decision 5): the composer is replaced
        self.run_ended = False
        self.rooms: dict = {}
        self.room_buttons: dict = {}
        self._room_labels: dict = {}
        self._unread: dict = {}
        self._worker_names: dict = {}
        self.current_room = RUN_ROOM
        self.set_title("Agent Chat", "💬", "4 connected")
        self.resize(800, 620)

        container = QWidget()
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        # Stack switching between active transcript flow and empty idle hero
        self.chat_stack = QStackedWidget(container)

        # Page 0: Active Orchestration Chat View
        self.active_page = QWidget(self.chat_stack)
        active_layout = QVBoxLayout(self.active_page)
        active_layout.setContentsMargins(0, 0, 0, 0)
        active_layout.setSpacing(0)

        # Sub-header: Roster shelf
        roster_container = QWidget(self.active_page)
        roster_layout = QHBoxLayout(roster_container)
        roster_layout.setContentsMargins(14, 0, 14, 8)
        self.roster = RosterShelf(parent=roster_container)
        roster_layout.addWidget(self.roster)
        active_layout.addWidget(roster_container)

        # Hairline separator
        sep = QFrame(self.active_page)
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: rgba(233, 233, 237, 0.10);")
        active_layout.addWidget(sep)

        # Room stack: one TranscriptFeed per room (#038 O7, decision 9)
        self.room_stack = QStackedWidget(self.active_page)
        active_layout.addWidget(self.room_stack, 1)

        # The Run room (the default) and All; worker rooms are added between them as they appear.
        # The demo keeps its sample labels.
        self._add_room(RUN_ROOM, "run · diagnose build" if demo else "Run")
        self._add_room(ALL_ROOM, "#all-agents" if demo else "All")
        # Backwards-compatible names for the two fixed rooms
        self.run_feed = self.rooms[RUN_ROOM]
        self.group_feed = self.rooms[ALL_ROOM]
        self.btn_run_thread = self.room_buttons[RUN_ROOM]
        self.btn_all_agents = self.room_buttons[ALL_ROOM]
        self.transcript_feed = self.run_feed

        # Chat composer
        self.composer = ChatComposer(self.active_page)
        self.composer.message_submitted.connect(self._on_user_message)
        active_layout.addWidget(self.composer)

        # #038 O7 (decision 5): what replaces the composer once the attached run has ended
        self.ended_bar = QWidget(self.active_page)
        ended_layout = QHBoxLayout(self.ended_bar)
        ended_layout.setContentsMargins(12, 8, 12, 12)
        ended_layout.addStretch()
        self.new_run_btn = QPushButton("Start a new run", self.ended_bar)
        self.new_run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_run_btn.setStyleSheet(
            "QPushButton { background: #9184d9; border: none; border-radius: 8px; color: #151626; "
            "padding: 8px 16px; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600; } "
            "QPushButton:hover { background: #d2cefd; }"
        )
        self.new_run_btn.clicked.connect(self.new_run_requested.emit)
        ended_layout.addWidget(self.new_run_btn)
        ended_layout.addStretch()
        self.ended_bar.hide()
        active_layout.addWidget(self.ended_bar)

        self.chat_stack.addWidget(self.active_page)

        # Page 1: Empty / Idle Orchestration View (Turn 1h)
        self.empty_view = EmptyOrchestrationView(self.chat_stack)
        self.empty_view.start_run_requested.connect(self._on_start_run_requested)
        self.chat_stack.addWidget(self.empty_view)

        container_layout.addWidget(self.chat_stack, 1)
        self.set_content(container)

        self.show_room(RUN_ROOM)

        # Initial reference messages across all rooms (screenshots/demo only -- #038 Phase 2
        # moved this off the live path; real messages arrive via on_chat_message_added() and
        # real approvals via on_approval_requested() from state.py)
        if demo:
            self._populate_sample_messages()

        self.notice_posted.connect(self.show_notice)
        self.approval_decided.connect(self._on_approval_decided)

    def set_run_host(self, run_host: Optional[Any]):
        """#038 O6 (decision 16): with a live run, the composer's lines go to its orchestrator
        through `run_host.feed`."""
        self.run_host = run_host

    def show_notice(self, text: str):
        """A line from Shadow Cursor itself (a refusal, a note), in the Run room (#038 O7)."""
        self._post(RUN_ROOM, NOTICE_SENDER, text, "now", "notice")

    def set_empty_state(self, is_empty: bool):
        """Switches between active chat transcript and empty hero state."""
        if is_empty:
            self.chat_stack.setCurrentIndex(1)
            self.set_title("Agent Chat", "💬", "idle")
        else:
            self.chat_stack.setCurrentIndex(0)
            self._update_badge()

    # -- Rooms (#038 O7, decision 9) --------------------------------------------------------

    _ROOM_ACTIVE_STYLE = (
        "QPushButton { background: rgba(145, 132, 217, 0.20); border: 1px solid rgba(145, 132, 217, 0.50); "
        "color: #f3f5fe; font-size: 8pt; font-family: 'Segoe UI'; font-weight: 600; padding: 2px 9px; border-radius: 5px; } "
        "QPushButton:hover { background: rgba(145, 132, 217, 0.30); }"
    )
    _ROOM_INACTIVE_STYLE = (
        "QPushButton { background: transparent; border: 1px solid rgba(233, 233, 237, 0.12); "
        "color: rgba(233, 233, 237, 0.55); font-size: 8pt; font-family: 'Segoe UI'; font-weight: 500; padding: 2px 9px; border-radius: 5px; } "
        "QPushButton:hover { background: rgba(233, 233, 237, 0.08); color: #f3f5fe; }"
    )

    def _add_room(self, key: str, label: str, tooltip: str = "") -> TranscriptFeed:
        feed = TranscriptFeed(self.room_stack)
        self.room_stack.addWidget(feed)
        self.rooms[key] = feed
        self._room_labels[key] = label
        self._unread[key] = 0
        btn = QPushButton(label, self.header.action_group)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.clicked.connect(lambda _checked=False, k=key: self.show_room(k))
        all_btn = self.room_buttons.get(ALL_ROOM)
        if all_btn is not None:
            self.header.action_layout.insertWidget(self.header.action_layout.indexOf(all_btn), btn)
        else:
            self.header.action_layout.addWidget(btn)
        self.room_buttons[key] = btn
        self._refresh_room_button(key)
        return feed

    def _remove_room(self, key: str):
        feed = self.rooms.pop(key, None)
        btn = self.room_buttons.pop(key, None)
        self._room_labels.pop(key, None)
        self._unread.pop(key, None)
        if feed is not None:
            self.room_stack.removeWidget(feed)
            feed.deleteLater()
        if btn is not None:
            self.header.action_layout.removeWidget(btn)
            btn.deleteLater()

    def _refresh_room_button(self, key: str):
        btn = self.room_buttons.get(key)
        if btn is None:
            return
        unread = self._unread.get(key, 0)
        label = self._room_labels.get(key, key)
        btn.setText(f"{label} ({unread})" if unread else label)
        btn.setStyleSheet(self._ROOM_ACTIVE_STYLE if key == self.current_room else self._ROOM_INACTIVE_STYLE)

    def unread(self, key: str) -> int:
        return self._unread.get(key, 0)

    def reset_unread(self):
        """Every room read (after an attach's replay: history isn't news)."""
        for key in self._unread:
            self._unread[key] = 0
            self._refresh_room_button(key)

    def show_room(self, key: str):
        """Switches to a room and clears its unread count."""
        feed = self.rooms.get(key)
        if feed is None:
            return
        self.current_room = key
        self.room_stack.setCurrentWidget(feed)
        self.transcript_feed = feed
        self._unread[key] = 0
        for k in self.room_buttons:
            self._refresh_room_button(k)
        self._update_badge()
        self._update_composer()

    def _update_badge(self):
        if self.chat_stack.currentIndex() != 0:
            return
        self.set_title("Agent Chat", "💬", "2 online" if self.current_room == RUN_ROOM else "5 online")

    def _show_all_agents_room(self):
        self.show_room(ALL_ROOM)

    def _show_run_thread_room(self):
        self.show_room(RUN_ROOM)

    def ensure_worker_room(self, worker_id: str, name: Optional[str] = None) -> str:
        """The room `worker:<worker_id>`, created on the worker's first message or record, and
        labelled with its name once known. Returns its key."""
        key = ledger.worker_channel(worker_id)
        if name:
            self._worker_names[worker_id] = name
        label = self._worker_names.get(worker_id) or worker_id
        if key not in self.rooms:
            self._add_room(key, label, tooltip=worker_id)
        elif self._room_labels.get(key) != label:
            self._room_labels[key] = label
            self._refresh_room_button(key)
        return key

    def on_worker_added(self, worker):
        """state.worker_added: the worker's room appears with its record."""
        if self.demo:
            return
        self.ensure_worker_room(worker.worker_id, worker.name)

    def _room_of(self, channel: str) -> Optional[str]:
        """The room a channel's messages land in besides All, or None (All only)."""
        if channel == RUN_ROOM:
            return RUN_ROOM
        if channel.startswith(ledger.WORKER_CHANNEL_PREFIX) and len(channel) > len(ledger.WORKER_CHANNEL_PREFIX):
            return channel
        if channel in self._worker_names:  # an older row: its channel was the bare worker id
            return ledger.worker_channel(channel)
        return None

    def _post(self, room: str, sender: str, text: str, timestamp: str, role: str,
              channel_tag: Optional[str] = None):
        feed = self.rooms.get(room)
        if feed is None:
            return
        feed.add_message(sender_name=sender, text=text, timestamp=timestamp, role=role, channel_tag=channel_tag)
        if room != self.current_room:
            self._unread[room] = self._unread.get(room, 0) + 1
            self._refresh_room_button(room)

    def _update_composer(self):
        """Decision 10: the composer sends only from the Run room; decision 5: an ended run gets
        "Start a new run" instead. With no run (and in the demo) it behaves as before."""
        if self.demo or self.run_id is None:
            self.ended_bar.hide()
            self.composer.show()
            self.composer.set_blocked(None)
            return
        if self.run_ended:
            self.composer.hide()
            self.ended_bar.show()
            return
        self.ended_bar.hide()
        self.composer.show()
        if self.current_room == RUN_ROOM:
            self.composer.set_blocked(None)
        elif self.current_room == ALL_ROOM:
            self.composer.set_blocked(ALL_ROOM_LINE)
        else:
            self.composer.set_blocked(WORKER_ROOM_LINE)

    def set_run_ended(self, ended: bool, line: Optional[str] = None):
        """Decision 5: the attached run ended -- the composer replaced by "Start a new run". The
        composer never sends to an ended run. `line`, when given, is shown as a notice in the Run
        room; the dashboard passes none since R3 (the scheduler's run-end notice is that line)."""
        self.run_ended = ended
        if line:
            self.show_notice(line)
        self._update_composer()

    def _populate_sample_messages(self):
        # 1. Multi-Agent Group Chat (#all-agents from Turn 3a)
        self.group_feed.add_message(
            sender_name="OpenClaw",
            text="Nightly CI went red again — same TS2305, three packages this time. @Hermes do the 0.4.x notes list any other moved exports?",
            timestamp="14:41",
            role="agent",
            badge="READ-ONLY",
            channel_tag="ops",
        )
        self.group_feed.add_message(
            sender_name="Hermes",
            text="Three: decodeFrame, probeCodec, muxHint — all into ./codec/mp4. Neither of us can patch anything, so someone has to ask @AGY.",
            timestamp="14:41",
            role="agent",
            badge="READ-ONLY",
            channel_tag="dev-help",
        )
        self.group_feed.add_message(
            sender_name="You",
            text="@AGY take it — fix all three, one commit, don't touch package.json.",
            timestamp="14:42",
            role="user",
        )
        self.group_feed.add_message(
            sender_name="AGY",
            text="Taking it. Opening a run thread so this room doesn't fill with tool output — three steps, one per export, then a single build.",
            timestamp="14:42",
            role="agent",
            badge="CAN ACT",
        )

        # 2. Dedicated Run Thread (run · diagnose build from Turn 2b)
        self.run_feed.add_message(
            sender_name="You",
            text="The renderer build just started failing. Work out why and fix it, but don't touch package.json.",
            timestamp="14:02",
            role="user",
        )
        tool = ToolCallout("shell · npm run build 2>&1 | tail -40", status_text="exit 1", duration="38s")
        self.run_feed.add_message(
            sender_name="Orchestrator",
            text="One error: TS2305 in src/render/frame.ts:14 — the codec barrel no longer exports decodeFrame. Reproducing in a worktree before I touch anything.",
            timestamp="14:02",
            role="agent",
            tool_call=tool,
        )
        self.run_feed.add_message(
            sender_name="Hermes",
            text="The 0.4.0 notes move decodeFrame to ./codec/mp4. I can't edit files or run shell here, so passing it over.",
            timestamp="14:03",
            role="agent",
            badge="READ-ONLY",
        )
        self.run_feed.add_message(
            sender_name="Orchestrator",
            text="Confirmed from the changelog. worker-893 is pointing at line 14 now; the patch will import from ./codec/mp4 and leave the lockfile.",
            timestamp="14:03",
            role="agent",
        )
        # Interactive in-thread approval card (Turn 2b)
        self.sample_approval = self.run_feed.add_approval_card(
            command="git checkout -- src/render/frame.ts && npm i codec@0.4.1",
            reason="Approval needed — this writes to disk",
            sender_name="Orchestrator",
            timestamp="14:04",
        )

    def _takes_orchestrator_mail(self, run_id: str) -> bool:
        """#038 O6 fix step F (N3): only a run with a recorded repo that isn't legacy ever has an
        orchestrator; any other (the old no-repo launcher runs, imported ones) keeps the plain
        ledger line."""
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return False
        return bool(run.repo) and not run.legacy

    def _on_user_message(self, text: str):
        if self.run_id is not None and not self.demo:
            # #038 O7: never to an ended run (decision 5), and only from the Run room (decision 10)
            if self.run_ended or self.current_room != RUN_ROOM:
                return
        if self.run_id is not None and self.run_host is not None and self._takes_orchestrator_mail(self.run_id):
            # #038 O6 (decision 16): mail to the run's orchestrator. RunHost.feed writes the "You"
            # mirror row itself (the bubble comes back on the next poll), so nothing is appended
            # here; it runs off the Qt thread (it delivers to the orchestrator's session).
            threading.Thread(target=self._feed_run, args=(self.run_host, self.run_id, text),
                             daemon=True, name="ShadowCursorChatFeed").start()
            return
        if self.run_id is not None:
            # Durable first: the ledger is the source of truth, so the bubble is rendered once,
            # on the next state.py poll, from on_chat_message_added() -- not added twice here.
            # #038 O7 (decision 11, #052 item 1): a failed write is shown, not swallowed.
            try:
                ledger.append_message(self.run_id, "You", text, role="user", runs_root=self.runs_root)
            except (ledger.LedgerError, OSError) as e:
                self.show_notice(f"Not sent: {e}")
            return
        active_feed = self.room_stack.currentWidget()
        if isinstance(active_feed, TranscriptFeed):
            active_feed.add_message(
                sender_name="You",
                text=text,
                timestamp="now",
                role="user",
            )

    def _feed_run(self, run_host: Any, run_id: str, text: str):
        """The composer's background thread: never raises; a refusal is shown in the room."""
        try:
            result = run_host.feed(run_id, text)
        except Exception as e:  # noqa: BLE001 -- RunHost returns refusals; this is a bug's backstop
            result = {"refused": f"{type(e).__name__}: {e}"}
        if isinstance(result, dict) and "refused" in result:
            self.notice_posted.emit(f"Not sent: {result['refused']}")
            return
        # #038 O6 fix step F (S3): plain words when no orchestrator is running for the run
        status = orchestrator_status_text(result) if isinstance(result, dict) else ""
        if status:
            self.notice_posted.emit(status)

    def _on_start_run_requested(self, text: str):
        self.set_empty_state(False)
        self._show_run_thread_room()
        self.run_feed.add_message(
            sender_name="You",
            text=text,
            timestamp="now",
            role="user",
        )
        self.start_run_requested.emit(text)

    # -- Live wiring (#038 Phase 2): fed by src.orchestration.state.OrchestrationState --------

    def set_run_context(self, run_id: Optional[str], runs_root=None):
        """Tells this widget which ledger run its composer and approval buttons write to, and
        clears anything rendered for a previous run (#038 Phase 2 review: attach() resets its
        own bookkeeping but does not by itself remove what an earlier run already drew). #038
        O7: every room is cleared, the worker rooms removed, and the Run room shown."""
        for key in [k for k in self.rooms if k not in (RUN_ROOM, ALL_ROOM)]:
            self._remove_room(key)
        for feed in self.rooms.values():
            feed.clear()
        self._worker_names = {}
        self.run_id = run_id
        self.runs_root = runs_root
        self._approval_cards = {}
        self.run_ended = False
        self.reset_unread()
        self.show_room(RUN_ROOM)

    def on_chat_message_added(self, message: ChatMessageRecord):
        """#038 O7 (decision 9): into the room of its channel, and into All with the channel shown.
        The ledger's `system` sender is Shadow Cursor itself, drawn as a notice."""
        channel = message.channel or RUN_ROOM
        if message.sender == ledger.SYSTEM_SENDER:
            sender, role = NOTICE_SENDER, "notice"
        else:
            sender, role = message.sender, message.role
        timestamp = _format_event_time(message.ts)
        room = self._room_of(channel)
        if room is not None and room != RUN_ROOM:
            room = self.ensure_worker_room(room[len(ledger.WORKER_CHANNEL_PREFIX):])
        if room is not None:
            self._post(room, sender, message.text, timestamp, role)
        self._post(ALL_ROOM, sender, message.text, timestamp, role,
                   channel_tag=None if channel == RUN_ROOM else channel)

    def _is_protected_close(self, approval: ApprovalRecord) -> bool:
        """The approval the scheduler files for a close touching plan Q10's protected paths:
        command "merge claim/<run>/<worker> into <base>", requester that worker (decision 17)."""
        if self.run_id is None:
            return False
        return approval.command.startswith(f"merge claim/{self.run_id}/{approval.requester} into ")

    def on_approval_requested(self, approval: ApprovalRecord):
        if approval.approval_id in self._approval_cards:
            return
        protected = self.run_host is not None and self._is_protected_close(approval)
        files = [f.strip() for f in (approval.description or "").splitlines() if f.strip()]
        card = self.run_feed.add_approval_card(
            command=approval.command,
            reason="Approval needed — this merge touches protected files" if protected else approval.description,
            sender_name=approval.requester,
            timestamp=_format_event_time(approval.created_at),
            approval_id=approval.approval_id,
            protected_files=files if protected else None,
        )
        self._approval_cards[approval.approval_id] = card
        if self.current_room != RUN_ROOM:
            self._unread[RUN_ROOM] = self._unread.get(RUN_ROOM, 0) + 1
            self._refresh_room_button(RUN_ROOM)
        aid = approval.approval_id
        if protected:
            # Decision 19: decided through the RunHost, off the Qt thread; never the ledger here.
            card.approved.connect(lambda _cmd, aid=aid: self._decide_on_host(aid, "approve"))
            card.denied.connect(lambda _cmd, aid=aid: self._decide_on_host(aid, "decline"))
            return
        if self.run_host is not None:
            # With a RunHost only a protected close's approval is decided from here (plan §2,
            # "Approvals in app memory"); no widget writes an approval to the ledger.
            card.set_pending("Waiting: only a protected merge is decided from the dashboard")
            return
        card.approved.connect(lambda _cmd, aid=aid: self._resolve(aid, ApprovalStatus.APPROVED, "once"))
        card.always_allowed.connect(lambda _cmd, aid=aid: self._resolve(aid, ApprovalStatus.ALWAYS, "always"))
        card.denied.connect(lambda _cmd, aid=aid: self._resolve(aid, ApprovalStatus.DENIED, None))

    def _decide_on_host(self, approval_id: str, action: str):
        host, run_id = self.run_host, self.run_id
        if host is None or run_id is None:
            return
        threading.Thread(target=self._decide_in_background, args=(host, run_id, approval_id, action),
                         daemon=True, name="ShadowCursorApproval").start()

    def _decide_in_background(self, host: Any, run_id: str, approval_id: str, action: str):
        """The approval card's background thread: never raises; always emits one result."""
        try:
            if action == "approve":
                result = host.approve_protected_close(run_id, approval_id)
            else:
                result = host.decline_protected_close(run_id, approval_id)
        except Exception as e:  # noqa: BLE001 -- RunHost returns refusals; this is a bug's backstop
            result = {"refused": f"{type(e).__name__}: {e}"}
        if not isinstance(result, dict):
            result = {"refused": "the orchestrator gave no answer"}
        self.approval_decided.emit(run_id, approval_id, action, result)

    def _on_approval_decided(self, run_id: str, approval_id: str, action: str, result: dict):
        if run_id != self.run_id:
            return
        card = self._approval_cards.get(approval_id)
        if "refused" in result:
            if card is not None:
                card.restore_buttons()
            verb = "approved" if action == "approve" else "declined"
            self.show_notice(f"The merge wasn't {verb}: {result['refused']}")
            return
        if action == "approve":
            close = result.get("close")
            if isinstance(close, dict) and "closing" in close:
                if card is not None:
                    card.set_resolved("✓ Merge approved by you", "#7fc39a")
                return
            # O7 review (S4): any other answer means nothing was merged -- the close was refused,
            # or another close was already running. The card says so and waits again.
            if card is not None:
                card.close_not_started = True
                card.resolved = False
                card.restore_buttons()
            if isinstance(close, dict) and "refused" in close:
                self.show_notice(f"The merge was approved, but its close was refused: {close['refused']}")
            elif isinstance(close, dict) and "already" in close:
                self.show_notice(
                    f"The merge was approved, but its close didn't start: a close is already {close['already']}."
                )
            else:
                self.show_notice(f"The merge was approved, but its close didn't start: {close}")
            return
        if card is not None:
            card.set_resolved("× Merge declined by you", "#dc7f74")
        if not result.get("mailed", True):
            self.show_notice("The decline was recorded, but the orchestrator couldn't be told.")

    def _resolve(self, approval_id: str, decision: ApprovalStatus, scope: Optional[str]):
        if self.run_id is None:
            return
        try:
            ledger.resolve_approval(self.run_id, approval_id, decision, scope=scope, runs_root=self.runs_root)
        except (ledger.LedgerError, OSError):
            # SF7 (#038 O1 F2 review): a second resolver -- a double-click, or an operator click
            # racing a timeout/another operator -- used to crash the app on the ledger's
            # IllegalTransition (a LedgerError subclass) or a plain LedgerError (unknown approval).
            # Show it as already resolved right away, then refresh the card from the ledger's real
            # state so it ends up agreeing with whichever decision actually won the race, rather
            # than being stuck on a generic message.
            #
            # #038 O1 S2 nit: the SQLite layer wraps its own sqlite3.Error as LedgerError (module
            # docstring), but a disk-level failure during WAL I/O (full disk, a yanked network
            # drive) can still surface as a plain OSError that never reaches sqlite3's own
            # exception hierarchy -- caught here too so that failure mode gets the same graceful
            # "already resolved" treatment instead of an uncaught crash.
            card = self._approval_cards.get(approval_id)
            if card is not None:
                card.set_resolved("Already resolved", "#8b8f9a")
            try:
                approval = ledger.get_approval(self.run_id, approval_id, runs_root=self.runs_root)
            except ledger.LedgerError:
                return
            self.on_approval_resolved(approval)

    def on_approval_resolved(self, approval: ApprovalRecord):
        card = self._approval_cards.get(approval.approval_id)
        if card is None:
            return
        if card.protected:
            if card.resolved or card.close_not_started:
                return  # this dashboard's own decision (or its close that didn't start) already shows
            if approval.status == ApprovalStatus.APPROVED:
                card.set_resolved("✓ Merge approved", "#7fc39a")
            else:
                card.set_resolved("× Not merged: declined, or its worker stopped", "#dc7f74")
            return
        if approval.status == ApprovalStatus.DENIED:
            card.set_resolved("× Denied by operator · step execution aborted", "#dc7f74")
        elif approval.status == ApprovalStatus.ALWAYS:
            card.set_resolved("✓ Always allowed for shell · auto-approval rule saved", "#7fc39a")
        else:
            card.set_resolved("✓ Approved by operator · executing command...", "#7fc39a")
