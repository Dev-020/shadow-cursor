"""
HUD reading panel, exchange views, and `HudWindow` (#062 phase H2).

`ReadingPanel(QScrollArea)` renders one `ExchangeView` per `Exchange` in a `conversation.Thread`,
ordered oldest first:
- Prompt row: plain selectable text, small muted chip with surface ("Capsule" or "HUD") and engine,
  vector/glyph camera mark when a screenshot went with it, and submission time as HH:MM.
- Visible parts: `part_label(part)` in small muted text with duration after it, body in a
  selectable `MathTextView` (`TextSelectableByMouse | TextSelectableByKeyboard`) so Ctrl+C copies
  with LaTeX preserved (#061), error body in the Nocturne alert colour, and tags-only `note` as a
  muted line.
- Live status line: "Queued", or status text + elapsed seconds for a running exchange, driven by a
  single 1 s `QTimer` on the panel that runs only while at least one exchange is running.
- Streaming (#063 MM4): a reply that is still being written (`Part.partial`) is drawn by a
  `StreamingBody`, a column of one `MathTextView` per sealed chunk and one live view, so an update
  costs the same whatever the answer's length; formulas not yet rendered are a neutral mark. When the
  reply is complete the column goes and the part's body view draws the whole text once. Consecutive
  `tool` parts of one agent are one muted `ToolLine` ("Middle-man used Read x3, Grep"). The panel keeps
  the reader's place across both (`_stream_anchor`).
- Scrolling: auto-scrolls to the bottom on new/updated exchanges only when already at the bottom;
  scrolling to the top calls `thread.load_older()` while `has_older` holds; `older_loaded` anchors
  the reading position by adding the inserted views' height to the vertical scroll bar's value;
  `load_latest()` runs on first `showEvent`, not at construction.

`HudWindow(QWidget)` wraps the top bar (`HudBar` Layout A2: top strip with `HudTargetChip`,
`HudKeepShownButton`, `HudPinButton`, `HudMinimizeButton`, `HudCloseButton`; `HudPromptBox` with
`HudPromptEdit` and toolbar row `HudEngineButton`, `HudCameraButton`, `HudSendButton`) and
`ReadingPanel` in a frameless, translucent, topmost `Tool` window registered with the capture
guard (#031) and registered on `WindowStack` as the `"hud"` layer.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import win32gui
from src.focus_tracker import get_focus_tracker, restore_target
from PyQt6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    QStandardPaths,
    Qt,
    QThread,
    QTimer,
    QVariantAnimation,
    pyqtProperty,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush,
    QKeyEvent,
    QColor,
    QCursor,
    QFont,
    QImage,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QResizeEvent,
    QTextCursor,
    QTextLayout,
    QTextOption,
)
from PyQt6.QtWidgets import (
    QApplication,
    QPlainTextEdit,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.chat_widget import MathTextView, markdown_document
from src.cli_session import TurnContext
from src.config import ENGINE_CONFIG, HUD_CONFIG, MIDDLEMAN_CONFIG, HudConfig, MiddlemanConfig
from src.theme import (
    BORDER_WIDTH_FOCUS,
    BORDER_WIDTH_HAIRLINE,
    COLOR_ACCENT_BASE,
    COLOR_ACCENT_LINE,
    COLOR_ACCENT_PRESSED,
    COLOR_ACCENT_STRONG,
    COLOR_ACCENT_TINT,
    COLOR_ACCENT_TINT_STRONG,
    COLOR_FILL_HOVER,
    COLOR_FILL_PRESSED,
    COLOR_FOCUS_RING,
    COLOR_ICON_DEFAULT,
    COLOR_LINE_DEFAULT,
    COLOR_LINE_STRONG,
    COLOR_LINE_SUBTLE,
    COLOR_SCRIM,
    COLOR_SELECTION,
    COLOR_STATUS_ALERT_BASE,
    COLOR_SURFACE_DEEP,
    COLOR_SURFACE_GLASS,
    COLOR_SURFACE_TINT,
    COLOR_SURFACE_TINT_SOFT,
    COLOR_TEXT_PRIMARY,
    COLOR_TEXT_SECONDARY,
    COLOR_TEXT_STRONG,
    COLOR_TEXT_TERTIARY,
    COMPONENT_BUTTON_PRIMARY_BORDER,
    COMPONENT_BUTTON_PRIMARY_HOVER_FILL,
    COMPONENT_BUTTON_PRIMARY_PRESSED_FILL,
    COMPONENT_BUTTON_PRIMARY_TEXT,
    COMPONENT_SCROLLBAR_HANDLE,
    COMPONENT_SCROLLBAR_HANDLE_HOVER,
    COMPONENT_SCROLLBAR_WIDTH,
    FONT_FAMILY_CODE,
    FONT_FAMILY_UI,
    FONT_SIZE_2XL,
    FONT_SIZE_LG,
    FONT_SIZE_MD,
    FONT_SIZE_SM,
    FONT_SIZE_XL,
    FONT_SIZE_XS,
    FONT_WEIGHT_MEDIUM,
    FONT_WEIGHT_REGULAR,
    FONT_WEIGHT_STRONG,
    OPACITY_DISABLED,
    RADIUS_LG,
    RADIUS_MD,
    RADIUS_SM,
    RADIUS_XS,
    SPACE_10,
    SPACE_12,
    SPACE_16,
    SPACE_2,
    SPACE_4,
    SPACE_6,
    SPACE_8,
)
from src.conversation import AGENT_NAMES, Exchange, Part, Thread, part_label
from src.middleman.artifacts import build_slug
from src.hud_presence import (
    STATE_DORMANT,
    STATE_MINIMIZED,
    HudPresence,
    HudState,
    PresenceView,
    load_hud_state,
    save_hud_state,
)
from src.overlay_geometry import hud_rect
from src.stream_text import split_chunks
from src.prompt_bar import (
    CameraToggleButton,
    handle_prompt_shortcut,
    ModelBadgeButton,
    PromptTextEdit,
    SendButton,
    capture_for_engine,
    is_hand_off_key,
    is_screenshot_toggle_key,
    is_submit_key,
    screenshot_default,
    ICON_HOVER,
    icon_colour,
    palette_qcolor,
    ENGINE_GLYPHS,
    UNKNOWN_ENGINE_GLYPH,
    paint_prompt_frame,
)

_UI_FONT_CSS = ", ".join(f"'{f}'" for f in FONT_FAMILY_UI)
_CODE_FONT_CSS = ", ".join(f"'{f}'" for f in FONT_FAMILY_CODE)


def _with_alpha(color_css: str, scale: float) -> str:
    """Return an `rgba(r, g, b, a)` CSS string with `color_css`'s alpha scaled by `scale`."""
    qc = palette_qcolor(color_css)
    a = max(0.0, min(1.0, (qc.alpha() / 255.0) * scale))
    return f"rgba({qc.red()}, {qc.green()}, {qc.blue()}, {a:.3f})"


def _qcolor_with_alpha(color_css: str, alpha_override: float | None = None, *, scale: float = 1.0) -> QColor:
    """Convert a `theme.py` colour string to `QColor`, optionally overriding or scaling alpha."""
    qc = palette_qcolor(color_css)
    if alpha_override is not None:
        qc.setAlpha(max(0, min(255, int(round(alpha_override * 255.0)))))
    elif scale != 1.0:
        qc.setAlpha(max(0, min(255, int(round(qc.alpha() * scale)))))
    return qc


def _secondary_button_css(*, compact: bool = False) -> str:
    """Secondary button stylesheet (Spec 7.3) with hover, pressed, focus, and disabled states."""
    pad = f"{SPACE_4}px {SPACE_10}px" if compact else f"{SPACE_6}px {SPACE_12}px"
    fsize = FONT_SIZE_SM if compact else FONT_SIZE_MD
    return (
        f"QPushButton {{ "
        f"background: transparent; "
        f"color: {COLOR_TEXT_SECONDARY}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_DEFAULT}; "
        f"border-radius: {RADIUS_SM}px; font-weight: {FONT_WEIGHT_MEDIUM}; "
        f"font-size: {fsize}px; font-family: {_UI_FONT_CSS}; "
        f"padding: {pad}; "
        f"}} "
        f"QPushButton:hover {{ color: {COLOR_TEXT_PRIMARY}; background-color: {COLOR_FILL_HOVER}; }} "
        f"QPushButton:pressed {{ background-color: {COLOR_FILL_PRESSED}; }} "
        f"QPushButton:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QPushButton:disabled {{ "
        f"color: {_with_alpha(COLOR_TEXT_SECONDARY, OPACITY_DISABLED)}; "
        f"border-color: {_with_alpha(COLOR_LINE_DEFAULT, OPACITY_DISABLED)}; "
        f"}}"
    )


def _primary_button_css(*, compact: bool = False) -> str:
    """Outlined primary button stylesheet (Spec 7.2, S11) with hover, pressed, focus, and disabled."""
    pad = f"{SPACE_4}px {SPACE_10}px" if compact else f"{SPACE_6}px {SPACE_12}px"
    fsize = FONT_SIZE_SM if compact else FONT_SIZE_MD
    return (
        f"QPushButton {{ "
        f"background: transparent; "
        f"color: {COMPONENT_BUTTON_PRIMARY_TEXT}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COMPONENT_BUTTON_PRIMARY_BORDER}; "
        f"border-radius: {RADIUS_MD}px; font-weight: {FONT_WEIGHT_STRONG}; "
        f"font-size: {fsize}px; font-family: {_UI_FONT_CSS}; "
        f"padding: {pad}; "
        f"}} "
        f"QPushButton:hover {{ background-color: {COMPONENT_BUTTON_PRIMARY_HOVER_FILL}; }} "
        f"QPushButton:pressed {{ "
        f"background-color: {COMPONENT_BUTTON_PRIMARY_PRESSED_FILL}; "
        f"border-color: {COLOR_ACCENT_PRESSED}; "
        f"}} "
        f"QPushButton:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QPushButton:disabled {{ "
        f"color: {_with_alpha(COMPONENT_BUTTON_PRIMARY_TEXT, OPACITY_DISABLED)}; "
        f"border-color: {_with_alpha(COMPONENT_BUTTON_PRIMARY_BORDER, OPACITY_DISABLED)}; "
        f"}}"
    )
from src.win32_window import exclude_from_screen_capture, get_virtual_screen_geometry
from src.exchange_parts import (
    SURFACE_LABELS,
    CameraMark,
    ExchangeHeader,
    format_duration,
    format_exchange_time,
    format_part_header,
    format_running_status,
    format_surface_chip,
    make_part_meta_label,
)

def format_tool_line(agent: str, names: Iterable[str]) -> str:
    """The muted line for consecutive tool parts of one agent (#063 MM4, decision 16): the tools in
    order of first use, a repeat counted: "Middle-man used Read ×3, Grep"."""
    counts: dict[str, int] = {}
    for name in names:
        label = (name or "").strip() or "tool"
        counts[label] = counts.get(label, 0) + 1
    who = AGENT_NAMES.get(agent, agent.capitalize() if agent else "Frontline")
    used = ", ".join(f"{label} ×{count}" if count > 1 else label for label, count in counts.items())
    return f"{who} used {used}"


def _display_items(parts: list[Part]) -> list[tuple]:
    """What an exchange draws: `("part", part)` for a part with a body, `("tools", agent, [names])` for
    a run of consecutive `tool` parts of one agent (one line, no body view)."""
    items: list[tuple] = []
    for part in parts:
        if part.kind == "tool":
            if items and items[-1][0] == "tools" and items[-1][1] == part.agent:
                items[-1][2].append(part.text)
            else:
                items.append(("tools", part.agent, [part.text]))
        else:
            items.append(("part", part))
    return items


def _block_key(text: str) -> str:
    """A text block's identity across drawing styles: formulas (an image, or the neutral mark while one
    is pending) and spaces don't count, so the same paragraph has the same key as a column of views or
    as one document."""
    return "".join(ch for ch in text if ch not in "￼… \t")[:80]


def _block_map(views: list[MathTextView], origin: float = 0.0) -> list[tuple[str, float, float]]:
    """`(key, top, bottom)` of every non-empty text block in `views`, in order, with `top` and `bottom`
    in the coordinates of the views' parent minus `origin`."""
    out: list[tuple[str, float, float]] = []
    for view in views:
        if view.isHidden():
            continue
        doc = view.document()
        layout = doc.documentLayout()
        base = view.y() - origin
        block = doc.begin()
        while block.isValid():
            key = _block_key(block.text())
            if key:
                rect = layout.blockBoundingRect(block)
                out.append((key, base + rect.top(), base + rect.bottom()))
            block = block.next()
    return out


_GAP_CACHE: dict[tuple, int] = {}


def paragraph_gap(font: QFont) -> int:
    """The space one Markdown document puts between two paragraphs, in pixels, for `font`: the
    streaming column spaces its views by this much so it reads like one document."""
    key = (font.family(), font.pointSizeF(), font.pixelSize())
    cached = _GAP_CACHE.get(key)
    if cached is not None:
        return cached

    def height(text: str) -> float:
        doc = markdown_document(text, font)
        doc.setDocumentMargin(0.0)
        doc.setTextWidth(400.0)
        return doc.size().height()

    gap = max(0, int(round(height("a\n\nb") - height("a") - height("b"))))
    _GAP_CACHE[key] = gap
    return gap


class ToolLine(QLabel):
    """One muted line for a run of tool parts of one agent: "Middle-man used Read ×3, Grep"."""

    def __init__(self, agent: str, names: list[str], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("ExchangeToolLine")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setStyleSheet(
            # tool lines: font.family.code, font.size.sm, color.text.secondary (spec 7.10)
            f"color: {COLOR_TEXT_SECONDARY}; font-size: {FONT_SIZE_SM}px; font-family: {_CODE_FONT_CSS}; "
            "font-style: italic; background: transparent; border: none;"
        )
        self.agent = agent
        self.names: list[str] = []
        self.set_tools(agent, names)

    def set_tools(self, agent: str, names: list[str]) -> None:
        if agent == self.agent and names == self.names and self.text():
            return
        self.agent = agent
        self.names = list(names)
        self.setText(format_tool_line(agent, names))


def _selectable_body(view: MathTextView) -> None:
    view.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
    )


class StreamingBody(QWidget):
    """The body of a reply that is still being written (#063 MM4, decisions 12 and 13): a column of one
    `MathTextView` per sealed chunk and one live view for the tail.

    `set_text(text)` takes the whole text so far. The sealed chunks' texts are kept and only the tail
    is split (`stream_text.split_chunks` guarantees a sealed chunk never changes as the text grows, and
    that the tail splits as the whole would), so an update sets the live view's text and appends a
    view when a chunk seals; a sealed view is never given new text. It redraws only when the width
    changes or one of its own formulas finishes rendering, which `MathTextView` does by itself. A
    formula whose image isn't ready is a neutral mark in these views, never its source. The views are
    spaced by `paragraph_gap` so the column reads like one document; the part is drawn as one document
    in its normal body view once the reply is complete (`PartView`).
    """

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        font: QFont,
        text_color: str,
        defer_math_rebuild_ms: int = 0,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ExchangePartStreamingBody")
        self._font = QFont(font)
        self._text_color = text_color
        self._defer_ms = int(defer_math_rebuild_ms)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(paragraph_gap(self._font))
        self._sealed_text = ""  # the raw text of the sealed chunks, joined
        self._sealed_views: list[MathTextView] = []
        self._live: MathTextView = self._new_view()
        layout.addWidget(self._live)

    @property
    def sealed_views(self) -> list[MathTextView]:
        return self._sealed_views

    @property
    def live_view(self) -> MathTextView:
        return self._live

    @property
    def views(self) -> list[MathTextView]:
        return [*self._sealed_views, self._live]

    @property
    def text(self) -> str:
        """The text the column shows so far (trailing blanks of each chunk dropped)."""
        return "\n\n".join(v.markdown_source for v in self.views if v.markdown_source)

    def _new_view(self) -> MathTextView:
        view = MathTextView(
            "", self, font=self._font, text_color=self._text_color,
            defer_math_rebuild_ms=self._defer_ms, pending_mark=True,
        )
        view.setObjectName("ExchangePartBody")
        _selectable_body(view)
        return view

    def set_text(self, text: str) -> None:
        text = text or ""
        if not text.startswith(self._sealed_text):  # not a continuation of what was sealed: start over
            self._reset()
        sealed, live = split_chunks(text[len(self._sealed_text):])
        for chunk in sealed:
            self._seal(chunk)
        source = live.rstrip()
        self._live.set_markdown(source)
        self._live.setVisible(bool(source))

    def _seal(self, chunk: str) -> None:
        """The live view becomes the chunk's view (it needs no rebuild when it already shows exactly the
        chunk), and a new live view starts the next one."""
        self._sealed_text += chunk
        view = self._live
        view.set_markdown(chunk.rstrip())
        view.setVisible(bool(chunk.strip()))
        self._sealed_views.append(view)
        self._live = self._new_view()
        self.layout().addWidget(self._live)

    def _reset(self) -> None:
        for view in self.views:
            self.layout().removeWidget(view)
            view.hide()
            view.setParent(None)
            view.deleteLater()
        self._sealed_text = ""
        self._sealed_views = []
        self._live = self._new_view()
        self.layout().addWidget(self._live)

    def block_map(self) -> list[tuple[str, float, float]]:
        """`(key, top, bottom)` of each text block, in this widget's coordinates, for `PartView`'s swap."""
        return _block_map(self.views)


def _css_rgba(css: str, fallback: tuple[int, int, int, float]) -> tuple[int, int, int, float]:
    """Parses a `rgba(r, g, b, a)` palette string (alpha `0.0..1.0`) for `QPainter` use."""
    try:
        inner = css.strip()
        inner = inner[inner.index("(") + 1 : inner.rindex(")")]
        r, g, b, a = (part.strip() for part in inner.split(","))
        return int(r), int(g), int(b), max(0.0, min(1.0, float(a)))
    except (ValueError, AttributeError):
        return fallback


# The reading panel's 1 px border colour (painted, so it can fade with the panel's fill)
_PANEL_BORDER_RGBA: tuple[int, int, int, float] = _css_rgba(
    COLOR_LINE_DEFAULT, (233, 233, 237, 0.16)
)


def _rounded_path(
    left: float,
    top: float,
    right: float,
    bottom: float,
    top_radius: float,
    bottom_radius: float,
) -> QPainterPath:
    """Closed outline of a rectangle whose top and bottom corners have their own radii."""
    width = max(0.0, right - left)
    height = max(0.0, bottom - top)
    rt = max(0.0, min(float(top_radius), width / 2.0, height))
    rb = max(0.0, min(float(bottom_radius), width / 2.0, height - rt))
    path = QPainterPath()
    path.moveTo(left + rt, top)
    path.lineTo(right - rt, top)
    if rt > 0.0:
        path.arcTo(QRectF(right - 2.0 * rt, top, 2.0 * rt, 2.0 * rt), 90.0, -90.0)
    path.lineTo(right, bottom - rb)
    if rb > 0.0:
        path.arcTo(QRectF(right - 2.0 * rb, bottom - 2.0 * rb, 2.0 * rb, 2.0 * rb), 0.0, -90.0)
    path.lineTo(left + rb, bottom)
    if rb > 0.0:
        path.arcTo(QRectF(left, bottom - 2.0 * rb, 2.0 * rb, 2.0 * rb), 270.0, -90.0)
    path.lineTo(left, top + rt)
    if rt > 0.0:
        path.arcTo(QRectF(left, top, 2.0 * rt, 2.0 * rt), 180.0, -90.0)
    path.closeSubpath()
    return path


def _open_bottom_path(
    left: float,
    top: float,
    right: float,
    bottom: float,
    bottom_radius: float,
) -> QPainterPath:
    """Open U: down the left edge, along the bottom with rounded corners, up the right edge."""
    width = max(0.0, right - left)
    height = max(0.0, bottom - top)
    rb = max(0.0, min(float(bottom_radius), width / 2.0, height))
    path = QPainterPath()
    path.moveTo(left, top)
    path.lineTo(left, bottom - rb)
    if rb > 0.0:
        path.arcTo(QRectF(left, bottom - 2.0 * rb, 2.0 * rb, 2.0 * rb), 180.0, 90.0)
    path.lineTo(right - rb, bottom)
    if rb > 0.0:
        path.arcTo(QRectF(right - 2.0 * rb, bottom - 2.0 * rb, 2.0 * rb, 2.0 * rb), 270.0, 90.0)
    path.lineTo(right, top)
    return path


class PartView(QWidget):
    """Renders one visible `Part` inside an `ExchangeView`."""

    def __init__(
        self,
        part: Part,
        parent: Optional[QWidget] = None,
        *,
        config: Optional[HudConfig] = None,
    ) -> None:
        super().__init__(parent)
        self.part = part
        self.config = config or HUD_CONFIG
        # While the part is a reply still being written its body is a `StreamingBody`, and
        # `body_view` (hidden, with no text) is where the finished reply is drawn, once, as one document.
        self.streaming_body: Optional[StreamingBody] = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, SPACE_2, 0, SPACE_2)
        layout.setSpacing(SPACE_4)

        self.header_label = make_part_meta_label(self)
        self.header_label.setText(format_part_header(part))
        layout.addWidget(self.header_label)

        is_error = part.kind == "error"
        body_color = COLOR_STATUS_ALERT_BASE if is_error else COLOR_TEXT_PRIMARY
        body_font = QFont(FONT_FAMILY_UI[0])
        # Qt's markdown importer derives paragraph/list margins from pointSize() (#160).
        body_font.setPointSizeF(FONT_SIZE_XL * 72.0 / 96.0)
        self._body_font = body_font

        self.body_view = MathTextView(
            "" if part.partial else (part.text or ""),
            self,
            font=body_font,
            text_color=body_color,
            defer_math_rebuild_ms=self.config.math_rebuild_delay_ms,
        )
        self.body_view.setObjectName("ExchangePartBody")
        self.body_view.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.body_label = self.body_view
        layout.addWidget(self.body_view)

        self.note_label = QLabel(part.note or "", self)
        self.note_label.setObjectName("ExchangePartNote")
        self.note_label.setTextFormat(Qt.TextFormat.PlainText)
        self.note_label.setWordWrap(True)
        self.note_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.note_label.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            "font-style: italic; background: transparent; border: none;"
        )
        layout.addWidget(self.note_label)

        if part.partial:
            self._begin_streaming(part)
        self._apply_visibility()

    @property
    def is_streaming(self) -> bool:
        return self.streaming_body is not None

    def update_part(self, part: Part) -> None:
        """Updates this part view in place."""
        self.part = part
        self.header_label.setText(format_part_header(part))
        is_error = part.kind == "error"
        body_color = COLOR_STATUS_ALERT_BASE if is_error else COLOR_TEXT_PRIMARY
        if self.body_view._text_color.lower() != body_color.lower():
            self.body_view.setStyleSheet(f"color: {body_color};")
        if part.partial:
            if self.streaming_body is None:
                self._begin_streaming(part)
            self.streaming_body.set_text(part.text or "")
        else:
            self._end_streaming()
            self.body_view.set_markdown(part.text or "")
        self.note_label.setText(part.note or "")
        self._apply_visibility()

    def _begin_streaming(self, part: Part) -> None:
        body_color = COLOR_STATUS_ALERT_BASE if part.kind == "error" else COLOR_TEXT_PRIMARY
        self.streaming_body = StreamingBody(
            self, font=self._body_font, text_color=body_color,
            defer_math_rebuild_ms=self.config.math_rebuild_delay_ms,
        )
        self.layout().insertWidget(self.layout().indexOf(self.body_view), self.streaming_body)
        self.streaming_body.set_text(part.text or "")

    def _end_streaming(self) -> None:
        """The reply is complete: the streaming column goes and the part's body view gets the whole text,
        in one draw, as every finished part does."""
        body = self.streaming_body
        if body is None:
            return
        self.streaming_body = None
        self.body_view.pending_mark = True
        if body.width() > 0:
            # The body view never had a width (it was hidden), so its one draw would be at width 0 and
            # then again when the layout gives it its real width: tell it the column's width first.
            self.body_view.set_text_width(float(body.width()))
        self.layout().removeWidget(body)
        body.hide()
        body.setParent(None)
        body.deleteLater()

    def _apply_visibility(self) -> None:
        has_text = bool((self.part.text or "").strip())
        has_note = bool((self.part.note or "").strip())
        streaming = self.streaming_body is not None
        self.body_view.setVisible(not streaming and (has_text or not has_note))
        if streaming:
            self.streaming_body.setVisible(True)
        self.note_label.setVisible(has_note)


class CollapsedReplyRow(QFrame):
    """Collapsed row for a short reply when a long reply exists (#066 item 8)."""

    def __init__(
        self,
        part: Part,
        parent: Optional[QWidget] = None,
        *,
        config: Optional[HudConfig] = None,
    ) -> None:
        super().__init__(parent)
        self.part = part
        self.config = config or HUD_CONFIG
        self.collapsed = True

        self.setObjectName("CollapsedReplyRow")
        self.setStyleSheet("QFrame#CollapsedReplyRow { background: transparent; border: none; }")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, SPACE_2, 0, SPACE_2)
        layout.setSpacing(SPACE_4)

        self.toggle_button = QPushButton(self._row_label(part), self)
        self.toggle_button.setObjectName("CollapsedReplyToggle")
        self.toggle_button.setFlat(False)
        self.toggle_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # Styled as a compact secondary button like ArtifactRow's Open/Save as (#156, spec 7.3)
        self.toggle_button.setStyleSheet(_secondary_button_css(compact=True))
        self.toggle_button.pressed.connect(self._on_btn_pressed)
        self.toggle_button.clicked.connect(self.toggle)
        self.header_label = self.toggle_button
        layout.addWidget(self.toggle_button, 0, Qt.AlignmentFlag.AlignLeft)

        # body: font.family.ui, font.size.xl, color.text.primary
        body_font = QFont(FONT_FAMILY_UI[0])
        # Qt's markdown importer derives paragraph/list margins from pointSize() (#160).
        body_font.setPointSizeF(FONT_SIZE_XL * 72.0 / 96.0)
        self.body_view = MathTextView(
            part.text or "",
            self,
            font=body_font,
            text_color=COLOR_TEXT_PRIMARY,
            defer_math_rebuild_ms=self.config.math_rebuild_delay_ms,
        )
        self.body_view.setObjectName("CollapsedReplyBody")
        self.body_view.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.body_view.setVisible(False)
        layout.addWidget(self.body_view)

    def _on_btn_pressed(self) -> None:
        w = self.window()
        if hasattr(w, "_on_control_button_pressed"):
            w._on_control_button_pressed()

    def toggle(self) -> None:
        self.collapsed = not self.collapsed
        self.body_view.setVisible(not self.collapsed)

    @staticmethod
    def _row_label(part: Part) -> str:
        agent_label = "Middle-man" if part.agent == "middleman" else "Frontline"
        return f"Short · {agent_label}"

    def update_part(self, part: Part) -> None:
        old_text = self.part.text or ""
        self.part = part
        self.toggle_button.setText(self._row_label(part))
        new_text = part.text or ""
        if new_text != old_text:
            self.body_view.set_markdown(new_text)


def format_elevation_sends(sends: dict[str, Any] | None) -> str:
    """Formats what goes along with an elevation proposal (#063 MM10; MM11; MM12)."""
    if not isinstance(sends, dict):
        return ""
    n = sends.get("exchanges", 0)
    has_shot = bool(sends.get("screenshot"))
    conv_part = ""
    if n == 1:
        conv_part = "The last exchange of this conversation"
    elif n > 1:
        conv_part = f"The last {n} exchanges of this conversation"

    doc_part = ""
    raw_artifacts = sends.get("artifacts")
    if raw_artifacts:
        titles = []
        doc_count = 0
        fig_count = 0
        for a in raw_artifacts:
            title = ""
            kind = "document"
            if isinstance(a, str):
                title = a
                kind = "document"
            elif isinstance(a, dict):
                title = str(a.get("title", ""))
                kind = str(a.get("kind") or ("figure" if str(a.get("path", "")).lower().endswith(".png") else "document"))
            elif hasattr(a, "title"):
                title = str(a.title)
                kind = str(getattr(a, "kind", "document"))
            if title:
                titles.append(title)
                if kind == "figure":
                    fig_count += 1
                else:
                    doc_count += 1
        if titles:
            if doc_count > 0 and fig_count == 0:
                count_str = "1 document" if doc_count == 1 else f"{doc_count} documents"
            elif doc_count == 0 and fig_count > 0:
                count_str = "1 figure" if fig_count == 1 else f"{fig_count} figures"
            else:
                d_str = "1 document" if doc_count == 1 else f"{doc_count} documents"
                f_str = "1 figure" if fig_count == 1 else f"{fig_count} figures"
                count_str = f"{d_str}, {f_str}"
            doc_part = f"{count_str}: {', '.join(titles)}"

    parts = []
    if conv_part:
        parts.append(conv_part)
    if has_shot:
        parts.append("a screenshot")
    if doc_part:
        parts.append(doc_part)

    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return f"{parts[0]}, {parts[1]}, and {parts[2]}"


class ElevationCard(QFrame):
    """Card widget for middle-man elevation proposals in the reading panel (#063 MM10).

    Shows what the middle-man proposed handing to the orchestrator:
    goal, expandable notes, target repo, mode (new run vs live run), and staged attachments.
    The user decides: Approve hands it to the orchestrator, Decline drops it.
    """

    approved = pyqtSignal(str, str)  # (exchange_id, elevation_id)
    declined = pyqtSignal(str, str)  # (exchange_id, elevation_id)

    def __init__(
        self,
        exchange_id: str,
        part: Part,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.exchange_id = exchange_id
        self.part = part
        self._decided = False
        self._notes_collapsed = True
        self._raw_notes = ""
        self.state = ""
        self.result_text = ""
        self._styled_pending: Optional[bool] = True

        self.setObjectName("ElevationCard")
        self.setStyleSheet(
            f"QFrame#ElevationCard {{ "
            f"background: {COLOR_SURFACE_TINT}; "
            f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_ACCENT_LINE}; "
            f"border-radius: {RADIUS_LG}px; "
            f"}}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(SPACE_12, SPACE_12, SPACE_12, SPACE_12)
        layout.setSpacing(SPACE_6)

        # Header
        self.header_label = QLabel("Proposed for the orchestrator", self)
        self.header_label.setObjectName("ElevationHeader")
        self.header_label.setTextFormat(Qt.TextFormat.PlainText)
        self.header_label.setStyleSheet(
            f"color: {COLOR_ACCENT_STRONG}; font-size: {FONT_SIZE_XS}px; font-family: {_UI_FONT_CSS}; "
            f"font-weight: {FONT_WEIGHT_STRONG}; background: transparent; border: none;"
        )
        layout.addWidget(self.header_label)

        # Goal
        self.goal_label = QLabel(self)
        self.goal_label.setObjectName("ElevationGoal")
        self.goal_label.setTextFormat(Qt.TextFormat.PlainText)
        self.goal_label.setWordWrap(True)
        self.goal_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.goal_label.setMinimumWidth(0)
        self.goal_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.goal_label.setStyleSheet(
            f"color: {COLOR_TEXT_STRONG}; font-size: {FONT_SIZE_XL}px; font-family: {_UI_FONT_CSS}; "
            f"font-weight: {FONT_WEIGHT_STRONG}; background: transparent; border: none;"
        )
        layout.addWidget(self.goal_label)

        # Notes container (label + toggle)
        self.notes_container = QWidget(self)
        notes_layout = QVBoxLayout(self.notes_container)
        notes_layout.setContentsMargins(0, 0, 0, 0)
        notes_layout.setSpacing(SPACE_2)

        self.notes_label = QLabel(self.notes_container)
        self.notes_label.setObjectName("ElevationNotes")
        self.notes_label.setTextFormat(Qt.TextFormat.PlainText)
        self.notes_label.setWordWrap(True)
        self.notes_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.notes_label.setMinimumWidth(0)
        self.notes_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.notes_label.setStyleSheet(
            f"color: {COLOR_TEXT_PRIMARY}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            "background: transparent; border: none;"
        )
        notes_layout.addWidget(self.notes_label)

        self.notes_toggle = QLabel("Show more", self.notes_container)
        self.notes_toggle.setObjectName("ElevationNotesToggle")
        self.notes_toggle.setTextFormat(Qt.TextFormat.PlainText)
        self.notes_toggle.setStyleSheet(
            f"color: {COLOR_ACCENT_STRONG}; font-size: {FONT_SIZE_XS}px; font-family: {_UI_FONT_CSS}; "
            f"font-weight: {FONT_WEIGHT_STRONG}; background: transparent; border: none;"
        )
        self.notes_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.notes_toggle.mousePressEvent = lambda e: self.toggle_notes()
        notes_layout.addWidget(self.notes_toggle)
        layout.addWidget(self.notes_container)

        # Meta rows: Repo, Mode, Sends
        meta_layout = QVBoxLayout()
        meta_layout.setContentsMargins(0, 0, 0, 0)
        meta_layout.setSpacing(SPACE_4)

        _elev_meta_css = (
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XS}px; font-family: {_UI_FONT_CSS}; "
            "background: transparent; border: none;"
        )
        self.repo_label = QLabel(self)
        self.repo_label.setObjectName("ElevationRepo")
        self.repo_label.setTextFormat(Qt.TextFormat.PlainText)
        self.repo_label.setWordWrap(True)
        self.repo_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.repo_label.setMinimumWidth(0)
        self.repo_label.setStyleSheet(_elev_meta_css)
        meta_layout.addWidget(self.repo_label)

        self.mode_label = QLabel(self)
        self.mode_label.setObjectName("ElevationMode")
        self.mode_label.setTextFormat(Qt.TextFormat.PlainText)
        self.mode_label.setWordWrap(True)
        self.mode_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.mode_label.setMinimumWidth(0)
        self.mode_label.setStyleSheet(_elev_meta_css)
        meta_layout.addWidget(self.mode_label)

        self.sends_label = QLabel(self)
        self.sends_label.setObjectName("ElevationSends")
        self.sends_label.setTextFormat(Qt.TextFormat.PlainText)
        self.sends_label.setWordWrap(True)
        self.sends_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.sends_label.setMinimumWidth(0)
        self.sends_label.setStyleSheet(_elev_meta_css)
        meta_layout.addWidget(self.sends_label)
        layout.addLayout(meta_layout)

        # Buttons row
        self.buttons_container = QWidget(self)
        btn_layout = QHBoxLayout(self.buttons_container)
        btn_layout.setContentsMargins(0, SPACE_4, 0, 0)
        btn_layout.setSpacing(SPACE_8)

        self.approve_button = QPushButton("Approve", self.buttons_container)
        self.approve_button.setObjectName("ElevationApproveButton")
        self.approve_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.approve_button.setStyleSheet(_primary_button_css())
        self.approve_button.pressed.connect(self._on_btn_pressed)
        self.approve_button.clicked.connect(self._on_approve)
        btn_layout.addWidget(self.approve_button)

        self.decline_button = QPushButton("Decline", self.buttons_container)
        self.decline_button.setObjectName("ElevationDeclineButton")
        self.decline_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.decline_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.decline_button.setStyleSheet(_secondary_button_css())
        self.decline_button.pressed.connect(self._on_btn_pressed)
        self.decline_button.clicked.connect(self._on_decline)
        btn_layout.addWidget(self.decline_button)
        btn_layout.addStretch()

        layout.addWidget(self.buttons_container)

        # Status line (for approving, approved, declined, expired)
        self.status_line = QLabel(self)
        self.status_line.setObjectName("ElevationStatusLine")
        self.status_line.setTextFormat(Qt.TextFormat.PlainText)
        self.status_line.setWordWrap(True)
        self.status_line.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_line.setMinimumWidth(0)
        self.status_line.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            f"font-style: italic; background: transparent; border: none; padding-top: {SPACE_2}px;"
        )
        layout.addWidget(self.status_line)
        self.status_label = self.status_line

        self.update_part(part)

    def _on_btn_pressed(self) -> None:
        w = self.window()
        if hasattr(w, "_on_control_button_pressed"):
            w._on_control_button_pressed()

    @property
    def elevation_id(self) -> str:
        elev = self._elev_dict()
        return str(elev.get("id", ""))

    @property
    def goal(self) -> str:
        return self.goal_label.text()

    @property
    def notes(self) -> str:
        return self._raw_notes

    @property
    def notes_collapsed(self) -> bool:
        return self._notes_collapsed

    def _elev_dict(self) -> dict[str, Any]:
        if self.part.data and isinstance(self.part.data, dict):
            elev = self.part.data.get("elevation")
            if isinstance(elev, dict):
                return elev
        return {}

    def update_part(self, part: Part) -> None:
        self.part = part
        elev = self._elev_dict()

        # Goal
        goal = elev.get("goal") or part.text or ""
        self.goal_label.setText(goal)

        # Notes
        self._raw_notes = elev.get("notes") or part.note or ""
        self._render_notes()

        # Repo
        repo = elev.get("repo", "")
        repo_str = str(repo) if repo else ""
        repo_name = Path(repo_str).name if repo_str else ""
        display_repo = repo_name or repo_str
        self.repo_label.setText(display_repo)
        self.repo_label.setToolTip(repo_str)

        # Mode
        mode = elev.get("mode", "start")
        live_run_id = elev.get("live_run_id")
        if mode == "add" and live_run_id:
            self.mode_label.setText(f"Adds to run {live_run_id}, which is running")
        else:
            self.mode_label.setText("Starts a new run")

        # Sends
        sends = elev.get("sends")
        sends_text = format_elevation_sends(sends)
        self.sends_label.setText(sends_text)
        self.sends_label.setVisible(bool(sends_text))

        # State
        state = getattr(part, "state", None) or elev.get("state") or "pending"
        self.state = state
        result_text = getattr(part, "result_text", None) or elev.get("result_text") or ""
        self.result_text = result_text

        is_pending = state == "pending"
        if is_pending != self._styled_pending:
            self._styled_pending = is_pending
            goal_color = COLOR_TEXT_STRONG if is_pending else COLOR_TEXT_TERTIARY
            notes_color = COLOR_TEXT_PRIMARY if is_pending else COLOR_TEXT_TERTIARY
            self.goal_label.setStyleSheet(
                f"color: {goal_color}; font-size: {FONT_SIZE_XL}px; font-family: {_UI_FONT_CSS}; "
                f"font-weight: {FONT_WEIGHT_STRONG}; background: transparent; border: none;"
            )
            self.notes_label.setStyleSheet(
                f"color: {notes_color}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
                "background: transparent; border: none;"
            )

        if is_pending:
            self.buttons_container.setVisible(True)
            self.approve_button.setVisible(True)
            self.decline_button.setVisible(True)
            if not self._decided:
                self.approve_button.setEnabled(True)
                self.decline_button.setEnabled(True)
            self.status_line.setVisible(False)
            self.status_line.setText("")
        else:
            # Resolved: content color.text.tertiary, buttons gone (spec 7.9)
            self.buttons_container.setVisible(False)
            self.approve_button.setVisible(False)
            self.decline_button.setVisible(False)
            self.status_line.setVisible(True)
            if state == "approving":
                self.status_line.setText("Handing it over…")
            elif state == "approved":
                self.status_line.setText(f"Approved: {result_text}")
            elif state == "refused":
                self.status_line.setText(result_text)
            elif state == "declined":
                self.status_line.setText("Declined")
            elif state == "expired":
                self.status_line.setText("Expired: proposed in an earlier session. Ask again to hand it over.")
            else:
                self.status_line.setText(state)

    def _render_notes(self) -> None:
        notes = self._raw_notes.strip()
        if not notes:
            self.notes_container.setVisible(False)
            return
        self.notes_container.setVisible(True)
        lines = notes.splitlines()
        if len(lines) <= 2:
            self.notes_label.setText(notes)
            self.notes_toggle.setVisible(False)
            self._notes_collapsed = False
        else:
            self.notes_toggle.setVisible(True)
            if self._notes_collapsed:
                self.notes_label.setText("\n".join(lines[:2]))
                self.notes_toggle.setText("Show more")
            else:
                self.notes_label.setText(notes)
                self.notes_toggle.setText("Show less")

    def toggle_notes(self) -> None:
        lines = self._raw_notes.strip().splitlines()
        if len(lines) > 2:
            self._notes_collapsed = not self._notes_collapsed
            self._render_notes()

    def approve(self) -> None:
        self._on_approve()

    def decline(self) -> None:
        self._on_decline()

    def _on_approve(self) -> None:
        if self._decided or self.state != "pending":
            return
        self._decided = True
        self.approve_button.setEnabled(False)
        self.decline_button.setEnabled(False)
        self.approved.emit(self.exchange_id, self.elevation_id)

    def _on_decline(self) -> None:
        if self._decided or self.state != "pending":
            return
        self._decided = True
        self.approve_button.setEnabled(False)
        self.decline_button.setEnabled(False)
        self.declined.emit(self.exchange_id, self.elevation_id)


class ThumbnailLoader(QThread):
    """Loads a thumbnail image from disk as a QImage off the Qt thread (#063 MM12)."""

    loaded = pyqtSignal(str, QImage)  # (path, image)
    failed = pyqtSignal(str)          # (path)

    def __init__(self, path: str, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.path = path
        self._canceled = False

    def cancel(self) -> None:
        self._canceled = True

    def run(self) -> None:
        if self._canceled:
            return
        if not self.path or not os.path.isfile(self.path):
            if not self._canceled:
                self.failed.emit(self.path)
            return
        img = QImage()
        if not self._canceled and img.load(self.path):
            if not self._canceled and not img.isNull():
                self.loaded.emit(self.path, img)
                return
        if not self._canceled:
            self.failed.emit(self.path)


class ArtifactRow(QFrame):
    """Row widget for middle-man artifact documents and figures in the reading panel (#063 MM11, MM12).

    Shows:
    - the title (elided to available width, with tooltip when elided);
    - "Document · v<N>" or "Figure · v<N>";
    - for a document: the first line, cut to one line;
    - for a figure: a thumbnail (the .thumb.png, loaded as a QImage off the Qt thread and shown when ready;
      a placeholder until then, and "File missing" when gone);
    - two buttons: Open and Save as (or "File missing" if the file is gone).
    """

    open_clicked = pyqtSignal(str, str, int)  # (exchange_id, artifact_id, version)
    save_as_clicked = pyqtSignal(str, str, int, str)  # (exchange_id, artifact_id, version, title)

    def __init__(
        self,
        exchange_id: str,
        part: Part,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.exchange_id = exchange_id
        self.part = part
        self._raw_title: str = ""
        self._raw_first_line: str = ""
        self._loader: Optional[ThumbnailLoader] = None
        self._current_thumb_path: str = ""

        self.setObjectName("ArtifactRow")
        self.setStyleSheet(
            f"QFrame#ArtifactRow {{ "
            f"background: {COLOR_SURFACE_TINT_SOFT}; "
            f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_DEFAULT}; "
            f"border-radius: {RADIUS_MD}px; "
            f"}}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(SPACE_10, SPACE_8, SPACE_10, SPACE_8)
        layout.setSpacing(SPACE_4)

        # Top row: Title and Document/Figure · v<N>
        top_layout = QHBoxLayout()
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(SPACE_8)

        self.title_label = QLabel(self)
        self.title_label.setObjectName("ArtifactTitle")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setMinimumWidth(0)
        self.title_label.setStyleSheet(
            f"color: {COLOR_TEXT_STRONG}; font-size: {FONT_SIZE_LG}px; font-family: {_UI_FONT_CSS}; "
            f"font-weight: {FONT_WEIGHT_STRONG}; background: transparent; border: none;"
        )
        top_layout.addWidget(self.title_label, 1)

        self.doc_label = QLabel(self)
        self.doc_label.setObjectName("ArtifactDocLabel")
        self.doc_label.setTextFormat(Qt.TextFormat.PlainText)
        self.doc_label.setStyleSheet(
            f"color: {COLOR_ACCENT_STRONG}; font-size: {FONT_SIZE_XS}px; font-family: {_UI_FONT_CSS}; "
            f"font-weight: {FONT_WEIGHT_STRONG}; background: transparent; border: none;"
        )
        top_layout.addWidget(self.doc_label)
        self.version_label = self.doc_label
        layout.addLayout(top_layout)

        # Thumbnail and placeholder (for figures)
        self.placeholder_label = QLabel("Loading preview\u2026", self)
        self.placeholder_label.setObjectName("ArtifactThumbPlaceholder")
        self.placeholder_label.setTextFormat(Qt.TextFormat.PlainText)
        self.placeholder_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder_label.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            f"font-style: italic; background: {COLOR_FILL_HOVER}; "
            f"border: {BORDER_WIDTH_HAIRLINE}px dashed {COLOR_LINE_DEFAULT}; "
            f"border-radius: {RADIUS_SM}px; padding: {SPACE_16}px;"
        )
        self.placeholder_label.setVisible(False)
        self.placeholder = self.placeholder_label
        layout.addWidget(self.placeholder_label)

        self.thumb_label = QLabel(self)
        self.thumb_label.setObjectName("ArtifactThumb")
        self.thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_label.setStyleSheet(
            f"background: transparent; border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_SUBTLE}; border-radius: {RADIUS_SM}px;"
        )
        self.thumb_label.setVisible(False)
        self.thumbnail_label = self.thumb_label
        layout.addWidget(self.thumb_label)

        # Snippet / first line (for documents)
        self.snippet_label = QLabel(self)
        self.snippet_label.setObjectName("ArtifactSnippet")
        self.snippet_label.setTextFormat(Qt.TextFormat.PlainText)
        self.snippet_label.setWordWrap(False)
        self.snippet_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.snippet_label.setMinimumWidth(0)
        self.snippet_label.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            "background: transparent; border: none;"
        )
        self.first_line_label = self.snippet_label
        layout.addWidget(self.snippet_label)

        # Bottom row: buttons or "File missing" label
        bottom_layout = QHBoxLayout()
        bottom_layout.setContentsMargins(0, SPACE_2, 0, 0)
        bottom_layout.setSpacing(SPACE_8)

        self.buttons_container = QWidget(self)
        btn_layout = QHBoxLayout(self.buttons_container)
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(SPACE_8)

        self.open_button = QPushButton("Open", self.buttons_container)
        self.open_button.setObjectName("ArtifactOpenButton")
        self.open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.open_button.setStyleSheet(_secondary_button_css(compact=True))
        self.open_button.pressed.connect(self._on_btn_pressed)
        self.open_button.clicked.connect(self._on_open)
        btn_layout.addWidget(self.open_button)

        self.save_as_button = QPushButton("Save as", self.buttons_container)
        self.save_as_button.setObjectName("ArtifactSaveAsButton")
        self.save_as_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_as_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.save_as_button.setStyleSheet(_secondary_button_css(compact=True))
        self.save_as_button.pressed.connect(self._on_btn_pressed)
        self.save_as_button.clicked.connect(self._on_save_as)
        btn_layout.addWidget(self.save_as_button)
        btn_layout.addStretch()

        bottom_layout.addWidget(self.buttons_container)

        self.file_missing_label = QLabel("File missing", self)
        self.file_missing_label.setObjectName("ArtifactFileMissing")
        self.file_missing_label.setTextFormat(Qt.TextFormat.PlainText)
        self.file_missing_label.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            f"font-style: italic; background: transparent; border: none; padding-top: {SPACE_2}px;"
        )
        bottom_layout.addWidget(self.file_missing_label)
        bottom_layout.addStretch()

        layout.addLayout(bottom_layout)

        self.update_part(part)

    def _on_btn_pressed(self) -> None:
        w = self.window()
        if hasattr(w, "_on_control_button_pressed"):
            w._on_control_button_pressed()

    def _artifact_dict(self) -> dict[str, Any]:
        if self.part.data and isinstance(self.part.data, dict):
            art = self.part.data.get("artifact")
            if isinstance(art, dict):
                return art
        return {}

    @property
    def artifact_id(self) -> str:
        art = self._artifact_dict()
        return str(art.get("artifact_id") or art.get("id") or "")

    @property
    def version(self) -> int:
        art = self._artifact_dict()
        try:
            return int(art.get("version", 1))
        except (TypeError, ValueError):
            return 1

    @property
    def title(self) -> str:
        art = self._artifact_dict()
        return str(art.get("title") or self.part.text or "")

    @property
    def kind(self) -> str:
        art = self._artifact_dict()
        k = art.get("kind")
        if k:
            return str(k)
        if self.path and str(self.path).lower().endswith(".png"):
            return "figure"
        return "document"

    @property
    def thumb_path(self) -> str:
        art = self._artifact_dict()
        explicit = art.get("thumb_path")
        if explicit:
            return str(explicit)
        p = self.path
        if not p:
            return ""
        if p.lower().endswith(".png"):
            return p[:-4] + ".thumb.png"
        return p + ".thumb.png"

    @property
    def first_line(self) -> str:
        art = self._artifact_dict()
        return str(art.get("first_line") or "")

    @property
    def path(self) -> str:
        art = self._artifact_dict()
        return str(art.get("path") or "")

    def resizeEvent(self, event: Optional[QResizeEvent]) -> None:
        if event is not None:
            super().resizeEvent(event)
        self._update_elided_title()
        self._update_elided_snippet()

    def _update_elided_title(self) -> None:
        if not self._raw_title:
            self.title_label.setText("")
            self.title_label.setToolTip("")
            return
        w = self.width()
        if w <= 0:
            self.title_label.setText(self._raw_title)
            self.title_label.setToolTip("")
            return
        doc_w = self.doc_label.sizeHint().width()
        margins = self.layout().contentsMargins() if self.layout() else None
        left_m = margins.left() if margins else 10
        right_m = margins.right() if margins else 10
        avail_w = max(40, w - left_m - right_m - doc_w - 16)
        fm = self.title_label.fontMetrics()
        elided = fm.elidedText(self._raw_title, Qt.TextElideMode.ElideRight, avail_w)
        self.title_label.setText(elided)
        if elided != self._raw_title:
            self.title_label.setToolTip(self._raw_title)
        else:
            self.title_label.setToolTip("")

    def _update_elided_snippet(self) -> None:
        if not self._raw_first_line:
            self.snippet_label.setText("")
            self.snippet_label.setToolTip("")
            return
        w = self.width()
        if w <= 0:
            self.snippet_label.setText(self._raw_first_line)
            self.snippet_label.setToolTip("")
            return
        margins = self.layout().contentsMargins() if self.layout() else None
        left_m = margins.left() if margins else 10
        right_m = margins.right() if margins else 10
        avail_w = max(40, w - left_m - right_m)
        fm = self.snippet_label.fontMetrics()
        elided = fm.elidedText(self._raw_first_line, Qt.TextElideMode.ElideRight, avail_w)
        self.snippet_label.setText(elided)
        if elided != self._raw_first_line:
            self.snippet_label.setToolTip(self._raw_first_line)
        else:
            self.snippet_label.setToolTip("")

    def update_part(self, part: Part) -> None:
        self.part = part
        self._raw_title = self.title

        if self.kind == "figure":
            self.doc_label.setText(f"Figure · v{self.version}")
            self._update_elided_title()
            self.snippet_label.setVisible(False)

            t_path = self.thumb_path
            target_img = t_path if (t_path and os.path.isfile(t_path)) else (self.path if (self.path and os.path.isfile(self.path)) else "")
            if not target_img:
                if self._loader is not None:
                    self._loader.cancel()
                    self._loader = None
                self._current_thumb_path = ""
                self.thumb_label.setVisible(False)
                self.placeholder_label.setVisible(False)
                self.buttons_container.setVisible(False)
                self.file_missing_label.setVisible(True)
            else:
                self.file_missing_label.setVisible(False)
                self.buttons_container.setVisible(True)
                if target_img == self._current_thumb_path and not self.thumb_label.isHidden() and self.thumb_label.pixmap() is not None:
                    self.placeholder_label.setVisible(False)
                    self.thumb_label.setVisible(True)
                else:
                    self._current_thumb_path = target_img
                    self.thumb_label.setVisible(False)
                    self.placeholder_label.setVisible(True)
                    if self._loader is not None:
                        self._loader.cancel()
                        self._loader = None
                    self._loader = ThumbnailLoader(target_img, self)
                    self._loader.loaded.connect(self._on_thumb_loaded)
                    self._loader.failed.connect(self._on_thumb_failed)
                    self._loader.start()
        else:
            if self._loader is not None:
                self._loader.cancel()
                self._loader = None
            self._current_thumb_path = ""
            self.thumb_label.setVisible(False)
            self.placeholder_label.setVisible(False)

            self.doc_label.setText(f"Document · v{self.version}")
            self._update_elided_title()
            fl = self.first_line.splitlines()[0] if self.first_line else ""
            self._raw_first_line = fl
            self._update_elided_snippet()
            self.snippet_label.setVisible(bool(fl))

            file_exists = bool(self.path and os.path.isfile(self.path))
            self.buttons_container.setVisible(file_exists)
            self.file_missing_label.setVisible(not file_exists)

    def _on_thumb_loaded(self, path: str, image: QImage) -> None:
        if path != self._current_thumb_path and path != self.path:
            return
        pix = QPixmap.fromImage(image)
        if not pix.isNull():
            if pix.width() > 320:
                pix = pix.scaledToWidth(320, Qt.TransformationMode.SmoothTransformation)
            self.thumb_label.setPixmap(pix)
            self.thumb_label.setVisible(True)
            self.placeholder_label.setVisible(False)
            self.file_missing_label.setVisible(False)
            self.buttons_container.setVisible(True)
        else:
            self._on_thumb_failed(path)

    def _on_thumb_failed(self, path: str) -> None:
        if path != self._current_thumb_path and path != self.path:
            return
        self.thumb_label.setVisible(False)
        self.placeholder_label.setVisible(False)
        self.buttons_container.setVisible(False)
        self.file_missing_label.setVisible(True)

    def closeEvent(self, event: Any) -> None:
        if self._loader is not None:
            self._loader.cancel()
            self._loader.wait(200)
            self._loader = None
        super().closeEvent(event)

    def _on_open(self) -> None:
        self.open_clicked.emit(self.exchange_id, self.artifact_id, self.version)

    def _on_save_as(self) -> None:
        self.save_as_clicked.emit(self.exchange_id, self.artifact_id, self.version, self.title)


class ExchangeView(QFrame):
    """Renders one `Exchange` (prompt row, visible parts, and live status line) in `ReadingPanel`."""

    elevation_approved = pyqtSignal(str, str)
    elevation_declined = pyqtSignal(str, str)
    artifact_open_requested = pyqtSignal(str, str, int)  # (exchange_id, artifact_id, version)
    artifact_save_as_requested = pyqtSignal(str, str, int, str)  # (exchange_id, artifact_id, version, title)

    def __init__(
        self,
        exchange: Exchange,
        parent: Optional[QWidget] = None,
        *,
        config: Optional[HudConfig] = None,
    ) -> None:
        super().__init__(parent)
        self.exchange = exchange
        self.exchange_id = exchange.exchange_id
        self.config = config or HUD_CONFIG
        self.setObjectName("HudExchangeView")
        self.setStyleSheet(
            "QFrame#HudExchangeView { "
            f"background: {_with_alpha(COLOR_SCRIM, 0.55)}; "
            f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_DEFAULT}; "
            f"border-radius: {RADIUS_MD}px; "
            "}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(SPACE_12, SPACE_10, SPACE_12, SPACE_10)
        root.setSpacing(SPACE_6)

        self.header = ExchangeHeader(self, selectable_title=True)
        self.surface_chip = self.header.surface_chip
        self.camera_mark = self.header.camera_mark
        self.time_label = self.header.time_label
        self.prompt_label = self.header.prompt_label
        root.addWidget(self.header)

        # Visible parts container
        self.parts_container = QWidget(self)
        self.parts_layout = QVBoxLayout(self.parts_container)
        self.parts_layout.setContentsMargins(0, SPACE_2, 0, 0)
        self.parts_layout.setSpacing(SPACE_6)
        root.addWidget(self.parts_container)
        self.item_views: list[QWidget] = []  # a PartView, CollapsedReplyRow, ToolLine, ElevationCard, or ArtifactRow per drawn item, top to bottom
        self.part_views: list[PartView] = []  # the PartViews among them
        self.collapsed_rows: list[CollapsedReplyRow] = []  # collapsed short-reply rows among them
        self.elevation_cards: list[ElevationCard] = []  # the ElevationCards among them
        self.artifact_rows: list[ArtifactRow] = []  # the ArtifactRows among them

        # Queued / running status line
        self.status_label = QLabel(self)
        self.status_label.setObjectName("ExchangeStatusLabel")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setStyleSheet(
            f"color: {COLOR_ACCENT_STRONG}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            "background: transparent; border: none;"
        )
        root.addWidget(self.status_label)

        self.rebuild(exchange)

    def rebuild(self, exchange: Optional[Exchange] = None, *, now: Optional[float] = None) -> None:
        """Rebuilds this view in place from `exchange`."""
        if exchange is not None:
            self.exchange = exchange
        ex = self.exchange

        self.header.set_exchange(ex)

        has_long_reply = any(p.kind == "reply" and p.form == "long" for p in ex.parts)
        visible = ex.visible_parts(include_collapsed=has_long_reply)
        collapsed_part_ids = {
            id(p) for p in visible if has_long_reply and p.kind == "reply" and p.form == "short"
        }
        # One widget per item: a PartView per part, a ToolLine per run of tool parts of one agent,
        # or an ElevationCard for elevation proposals (#063 MM10).
        # Match existing widgets by stable identity (part instance, reply completion, or agent tool line)
        # so mid-stream additions (tool lines, notices, elevation cards) insert before streaming parts without rebuilding them (#063 MM4).
        items = _display_items(visible)
        remaining = list(self.item_views)
        new_views: list[QWidget] = []

        for item in items:
            want_part = item[0] == "part"
            match: Optional[QWidget] = None
            if want_part:
                part = item[1]
                want_collapsed = id(part) in collapsed_part_ids
                for w in remaining:
                    if want_collapsed:
                        if isinstance(w, CollapsedReplyRow) and w.part is part:
                            match = w
                            break
                    elif isinstance(w, PartView) and w.part is part:
                        match = w
                        break
                    if isinstance(w, ElevationCard) and getattr(w, "part", None) is part:
                        match = w
                        break
                    if isinstance(w, ArtifactRow) and getattr(w, "part", None) is part:
                        match = w
                        break
                if match is None and part.kind == "elevation":
                    elev_id = None
                    if part.data and isinstance(part.data, dict) and isinstance(part.data.get("elevation"), dict):
                        elev_id = part.data["elevation"].get("id")
                    for w in remaining:
                        if isinstance(w, ElevationCard) and elev_id is not None and getattr(w, "elevation_id", None) == str(elev_id):
                            match = w
                            break
                if match is None and part.kind == "artifact":
                    art_dict = (part.data.get("artifact") if isinstance(part.data, dict) else {}) or {}
                    art_id = art_dict.get("artifact_id") or art_dict.get("id")
                    art_ver = art_dict.get("version")
                    for w in remaining:
                        if (
                            isinstance(w, ArtifactRow)
                            and art_id is not None
                            and getattr(w, "artifact_id", None) == str(art_id)
                            and getattr(w, "version", None) == art_ver
                        ):
                            match = w
                            break
                if match is None and want_collapsed:
                    for w in remaining:
                        if (
                            isinstance(w, CollapsedReplyRow)
                            and w.part.kind == part.kind
                            and w.part.agent == part.agent
                            and w.part.form == part.form
                        ):
                            match = w
                            break
                if match is None and not want_collapsed and part.kind == "reply" and not part.partial:
                    for w in remaining:
                        if isinstance(w, PartView) and w.is_streaming and w.part.agent == part.agent:
                            match = w
                            break
                if match is None and not want_collapsed and part.kind not in ("elevation", "artifact"):
                    for w in remaining:
                        if (
                            isinstance(w, PartView)
                            and not w.is_streaming
                            and w.part.kind == part.kind
                            and w.part.agent == part.agent
                            and w.part.form == part.form
                        ):
                            match = w
                            break
            else:
                agent = item[1]
                for w in remaining:
                    if isinstance(w, ToolLine) and w.agent == agent:
                        match = w
                        break

            if match is not None:
                remaining.remove(match)
                if want_part:
                    match.update_part(item[1])
                else:
                    match.set_tools(item[1], item[2])
                new_views.append(match)
            else:
                if want_part:
                    if item[1].kind == "elevation":
                        widget: QWidget = ElevationCard(self.exchange_id, item[1], self.parts_container)
                        widget.approved.connect(self.elevation_approved)
                        widget.declined.connect(self.elevation_declined)
                    elif item[1].kind == "artifact":
                        widget = ArtifactRow(self.exchange_id, item[1], self.parts_container)
                        widget.open_clicked.connect(self.artifact_open_requested)
                        widget.save_as_clicked.connect(self.artifact_save_as_requested)
                    elif want_collapsed:
                        widget = CollapsedReplyRow(item[1], self.parts_container, config=self.config)
                    else:
                        widget = PartView(item[1], self.parts_container, config=self.config)
                else:
                    widget = ToolLine(item[1], item[2], self.parts_container)
                new_views.append(widget)

        for old in remaining:
            self.parts_layout.removeWidget(old)
            old.hide()
            old.setParent(None)
            old.deleteLater()

        for idx, widget in enumerate(new_views):
            self.parts_layout.insertWidget(idx, widget)
            widget.show()
        self.item_views = new_views
        self.part_views = [w for w in self.item_views if isinstance(w, PartView)]
        self.collapsed_rows = [w for w in self.item_views if isinstance(w, CollapsedReplyRow)]
        self.elevation_cards = [w for w in self.item_views if isinstance(w, ElevationCard)]
        self.artifact_rows = [w for w in self.item_views if isinstance(w, ArtifactRow)]

        self.parts_container.setVisible(bool(visible))
        self.refresh_status_line(now=now)

    def layout_now(self) -> None:
        """Lays this exchange out now, innermost first: a layout request otherwise travels up one level per
        turn of the event loop, and the panel needs this view's real height to keep the reader's place."""
        for widget in self.item_views:
            if isinstance(widget, PartView):
                if widget.streaming_body is not None:
                    widget.streaming_body.layout().activate()
                widget.layout().activate()
            elif isinstance(widget, CollapsedReplyRow):
                widget.layout().activate()
            elif isinstance(widget, ElevationCard):
                widget.layout().activate()
            elif isinstance(widget, ArtifactRow):
                widget.layout().activate()
        self.parts_layout.activate()
        self.layout().activate()

    def streaming_parts_ending(self, exchange: Exchange) -> list[PartView]:
        """The PartViews now streaming that `rebuild(exchange)` will turn into one document."""
        visible = exchange.visible_parts()
        ending: list[PartView] = []
        for pv in self.part_views:
            if pv.is_streaming:
                still_streaming = any(
                    p.partial and (p is pv.part or (p.kind == "reply" and p.agent == pv.part.agent))
                    for p in visible
                )
                if not still_streaming:
                    ending.append(pv)
        return ending

    def refresh_status_line(self, now: Optional[float] = None) -> None:
        """Updates the queued/running status line text and visibility."""
        line = format_running_status(self.exchange, now=now)
        self.status_label.setText(line)
        self.status_label.setVisible(bool(line))


class FeedContainer(QWidget):
    """The feed container holding all `ExchangeView`s (#063 MM4).

    Caches `sizeHint()` during `keep_width` streaming updates so `QScrollArea`'s resize
    event filter does not re-measure every loaded exchange's size hint across the entire feed.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._cached_hint: Optional[QSize] = None

    def sizeHint(self) -> QSize:  # noqa: N802 -- Qt's name
        if self._cached_hint is not None:
            return self._cached_hint
        return super().sizeHint()


class ReadingPanel(QScrollArea):
    """Scrollable feed of `ExchangeView`s for a `conversation.Thread` (#062 phase H2)."""

    elevation_approved = pyqtSignal(str, str)
    elevation_declined = pyqtSignal(str, str)
    artifact_open_requested = pyqtSignal(str, str, int)  # (exchange_id, artifact_id, version)
    artifact_save_as_requested = pyqtSignal(str, str, int, str)  # (exchange_id, artifact_id, version, title)

    def __init__(
        self,
        thread: Thread,
        parent: Optional[QWidget] = None,
        *,
        config: HudConfig = HUD_CONFIG,
    ) -> None:
        super().__init__(parent)
        self.thread = thread
        self.config = config
        self._views: dict[str, ExchangeView] = {}
        self._initial_load_done: bool = False
        self._adjusting_scroll: bool = False
        self._pending_resize_anchor: Optional[tuple[bool, Optional[str], int]] = None
        # True while the reader is at the bottom, and until they scroll away: content that grows by
        # itself (a formula's image arriving) then follows too. Without it, one late growth of a few
        # pixels between two updates left the panel "not at the bottom" for good, and the feed stopped
        # following a streaming answer.
        self._follow_bottom: bool = True

        self.setObjectName("HudReadingPanel")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMouseTracking(True)
        self.setMinimumHeight(0)

        self._background_alpha: float = max(0.0, min(1.0, float(self.config.panel_alpha)))
        # Set once, never per frame. The fill and the border are painted (`_paint_panel`) so
        # they can fade together; the 1 px padding keeps the content where the old 1 px style
        # sheet border put it.
        self.setStyleSheet(
            "QScrollArea#HudReadingPanel { "
            "background-color: transparent; "
            "border: none; "
            f"padding: {BORDER_WIDTH_HAIRLINE}px; "
            "} "
            f"QScrollBar:vertical {{ width: {COMPONENT_SCROLLBAR_WIDTH}px; background: transparent; margin: {SPACE_2}px; }} "
            f"QScrollBar::handle:vertical {{ background: {COMPONENT_SCROLLBAR_HANDLE}; border-radius: {RADIUS_XS}px; min-height: 20px; }} "
            f"QScrollBar::handle:vertical:hover {{ background: {COMPONENT_SCROLLBAR_HANDLE_HOVER}; }} "
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; } "
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
        )

        self.feed_container = FeedContainer(self)
        self.feed_container.setObjectName("HudFeedContainer")
        self.feed_container.setMouseTracking(True)
        self.feed_container.setStyleSheet("QWidget#HudFeedContainer { background: transparent; border: none; }")
        self.feed_layout = QVBoxLayout(self.feed_container)
        self.feed_layout.setContentsMargins(SPACE_10, SPACE_10, SPACE_10, SPACE_10)
        self.feed_layout.setSpacing(SPACE_10)
        self.feed_layout.addStretch()
        self.setWidget(self.feed_container)
        if self.viewport() is not None:
            self.viewport().setMouseTracking(True)

        # Single 1 s timer ticking every running exchange's status line while any is running
        self.status_timer = QTimer(self)
        self.status_timer.setInterval(1000)
        self.status_timer.timeout.connect(self._on_status_tick)
        self.tick_timer = self.status_timer
        self.running_timer = self.status_timer

        vbar = self.verticalScrollBar()
        if vbar is not None:
            vbar.valueChanged.connect(self._on_vbar_value_changed)
            vbar.rangeChanged.connect(self._on_vbar_range_changed)

        # Populate any exchanges already in memory without triggering load_latest()
        if self.thread.exchanges:
            for ex in self.thread.exchanges:
                self._insert_view_at_end(ex)
            self._sync_layout_and_scrollbar()
            self.scroll_to_bottom()
            self._sync_status_timer()

        self.thread.exchange_added.connect(self._on_exchange_added)
        self.thread.exchange_updated.connect(self._on_exchange_updated)
        self.thread.older_loaded.connect(self._on_older_loaded)
        self.thread.trimmed.connect(self._on_trimmed)

    @property
    def background_alpha(self) -> float:
        """Current background fill alpha (`0.0..1.0`) of the reading panel."""
        return self._background_alpha

    def set_background_alpha(self, alpha: float) -> None:
        """Updates the reading panel's background fill alpha (`0.0..1.0`)."""
        self._background_alpha = max(0.0, min(1.0, float(alpha)))
        self.update()

    @property
    def border_ratio(self) -> float:
        """`background_alpha / config.panel_alpha` in `0.0..1.0`: how much of the border shows."""
        full = max(0.0, min(1.0, float(self.config.panel_alpha)))
        if full <= 0.0:
            return 0.0
        return max(0.0, min(1.0, self._background_alpha / full))

    def _paint_panel(self) -> None:
        """
        Paints the fill and the border over the whole panel (under the scroll bar too), with
        the bottom corners rounded. Only valid inside the scroll area's OWN paint event.
        At `background_alpha` 0 it paints nothing: the clear panel is click-through.
        """
        if self._background_alpha <= 0.0:
            return
        w = float(self.width())
        h = float(self.height())
        if w <= 0.0 or h <= 0.0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # One outline for both, through the middle of the 1 px border ring: that is where the
        # old style sheet clipped the background, so the edge pixels keep the same weight.
        radius = max(0.0, min(float(self.config.corner_radius), w / 2.0, h) - 0.5)
        outline = _rounded_path(0.5, 0.5, max(1.0, w - 0.5), max(1.0, h - 0.5), 0.0, radius)
        fill_a = max(1, min(255, int(round(self._background_alpha * 255.0))))
        painter.fillPath(outline, QBrush(_qcolor_with_alpha(COLOR_SURFACE_GLASS, fill_a / 255.0)))
        red, green, blue, border_alpha = _PANEL_BORDER_RGBA
        border_a = min(255, int(round(border_alpha * 255.0 * self.border_ratio)))
        if border_a > 0:
            pen = QPen(QColor(red, green, blue, border_a), 1.0)
            pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(outline)
        painter.end()

    def event(self, event: QEvent) -> bool:
        # The one paint path. `QAbstractScrollArea` handles its own Paint event inside
        # `event()`; its virtual `paintEvent` only runs during the VIEWPORT's paint, where a
        # `QPainter(self)` has no paint engine (Qt logs five warnings per repaint). Painting
        # here, on the scroll area itself, covers the whole panel: the viewport, the strip
        # under the scroll bar and the border.
        if event.type() == QEvent.Type.Paint:
            self._paint_panel()
        return super().event(event)

    @property
    def views(self) -> dict[str, ExchangeView]:
        """Mapping of `exchange_id -> ExchangeView` currently in the panel."""
        return self._views

    def view_for(self, exchange_id: str) -> Optional[ExchangeView]:
        """Returns the `ExchangeView` for `exchange_id`, or `None`."""
        return self._views.get(exchange_id)

    def ordered_views(self) -> list[ExchangeView]:
        """Returns the `ExchangeView`s in top-to-bottom layout order."""
        out: list[ExchangeView] = []
        for i in range(self.feed_layout.count()):
            item = self.feed_layout.itemAt(i)
            w = item.widget() if item is not None else None
            if isinstance(w, ExchangeView):
                out.append(w)
        return out

    # ---- lifecycle & scrolling -------------------------------------------

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._initial_load_done:
            self._initial_load_done = True
            self.thread.load_latest()

    def is_at_bottom(self, tolerance: int = 4) -> bool:
        """True when the vertical scroll bar is at (or within `tolerance` px of) its maximum."""
        vbar = self.verticalScrollBar()
        if vbar is None:
            return True
        return vbar.value() >= max(0, vbar.maximum() - tolerance)

    def scroll_to_bottom(self) -> None:
        """Scrolls the vertical scroll bar to its maximum."""
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        self._adjusting_scroll = True
        try:
            vbar.setValue(vbar.maximum())
        finally:
            self._adjusting_scroll = False

    def _measured_feed_height(self) -> int:
        """Total height of all `ExchangeView`s currently in `feed_layout` (including spacing)."""
        views = self.ordered_views()
        if not views:
            return 0
        spacing = max(0, self.feed_layout.spacing())
        total = 0
        for view in views:
            view.layout().activate()
            h = max(view.sizeHint().height(), view.minimumSizeHint().height(), view.height())
            total += max(1, h)
        total += spacing * (len(views) - 1)
        return total

    def _sync_layout_and_scrollbar(
        self,
        *,
        keep_width: bool = False,
        height_delta: Optional[int] = None,
    ) -> None:
        """Activates the feed layout and updates the vertical scroll bar range synchronously.

        `keep_width` (an update of a streaming exchange, #063 MM4) resizes the feed to the height it needs
        and leaves its width alone. When `height_delta` is provided, sizes incrementally from that view's
        height change without calling `_measured_feed_height()`, `totalSizeHint()`, or `heightForWidth()`,
        and caches `sizeHint()` during `feed_container.resize` so `QScrollArea` does not walk loaded views."""
        if keep_width and self.feed_container.width() > 0:
            width = self.feed_container.width()
            if height_delta is not None:
                new_h = max(0, self.feed_container.height() + height_delta)
            else:
                new_h = max(self.feed_layout.totalSizeHint().height(), self.feed_layout.heightForWidth(width))
            if new_h != self.feed_container.height():
                if hasattr(self.feed_container, "_cached_hint"):
                    self.feed_container._cached_hint = QSize(width, new_h)
                    try:
                        self.feed_container.resize(width, new_h)
                    finally:
                        self.feed_container._cached_hint = None
                else:
                    self.feed_container.resize(width, new_h)
            self.feed_layout.activate()
            vbar = self.verticalScrollBar()
            if vbar is None:
                return
            viewport_h = self.viewport().height() if self.viewport() is not None else 0
            if viewport_h <= 0:
                viewport_h = int(self.config.panel_height)
            computed_max = max(0, new_h - viewport_h)
            if computed_max > vbar.maximum():
                self._adjusting_scroll = True
                try:
                    vbar.setRange(0, computed_max)
                finally:
                    self._adjusting_scroll = False
            return

        vp_w = self.viewport().width() if self.viewport() is not None else 0
        if self.isVisible() and vp_w > 0:
            for view in self.ordered_views():
                view.layout_now()
            self.feed_layout.activate()
            new_h = max(
                self.feed_layout.totalSizeHint().height(),
                self.feed_layout.heightForWidth(vp_w),
                self._measured_feed_height(),
            )
            self.feed_container.resize(vp_w, new_h)
            self.feed_layout.activate()
        else:
            self.feed_layout.activate()
            self.feed_container.adjustSize()
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        content_h = max(
            self.feed_layout.totalSizeHint().height(),
            self.feed_container.sizeHint().height(),
            self._measured_feed_height(),
        )
        viewport_h = self.viewport().height() if self.viewport() is not None else 0
        if viewport_h <= 0:
            viewport_h = int(self.config.panel_height)
        computed_max = max(0, content_h - viewport_h)
        if computed_max != vbar.maximum():
            self._adjusting_scroll = True
            try:
                vbar.setRange(0, computed_max)
            finally:
                self._adjusting_scroll = False

    def _capture_scroll_anchor(
        self,
        *,
        exclude_ids: Optional[set[str]] = None,
    ) -> tuple[bool, Optional[str], int]:
        """Capture `(at_bottom, top_exchange_id, offset_in_view)` before a layout-changing event."""
        if self._follow_bottom or self.is_at_bottom():
            return (True, None, 0)
        vbar = self.verticalScrollBar()
        top_y = vbar.value() if vbar is not None else 0
        excluded = exclude_ids or set()
        for view in self.ordered_views():
            ex_id = view.exchange.exchange_id
            if ex_id in excluded:
                continue
            vy = self._feed_y(view)
            vh = max(view.height(), view.sizeHint().height(), 1)
            if vy + vh > top_y:
                return (False, ex_id, top_y - vy)
        return (False, None, 0)

    def _restore_scroll_anchor(self, anchor: tuple[bool, Optional[str], int]) -> None:
        """Restore the scroll position captured by `_capture_scroll_anchor`."""
        at_bottom, ex_id, offset = anchor
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        if at_bottom:
            self.scroll_to_bottom()
            self._follow_bottom = True
            return
        if ex_id is None:
            return
        view = self._views.get(ex_id)
        if view is None:
            return
        target = max(0, min(vbar.maximum(), self._feed_y(view) + offset))
        self._adjusting_scroll = True
        try:
            vbar.setValue(target)
        finally:
            self._adjusting_scroll = False
        self._follow_bottom = vbar.value() >= max(0, vbar.maximum() - 4)

    def _finish_resize_anchor(self) -> None:
        anchor = self._pending_resize_anchor
        if anchor is None:
            return
        vp_w = self.viewport().width() if self.viewport() is not None else 0
        vbar = self.verticalScrollBar()
        ex_id = anchor[1]
        view = self._views.get(ex_id) if ex_id is not None else None
        before_state = (
            vp_w,
            self._feed_y(view) if view is not None else -1,
            vbar.maximum() if vbar is not None else -1,
        )
        self._sync_layout_and_scrollbar()
        self._restore_scroll_anchor(anchor)
        after_state = (
            self.viewport().width() if self.viewport() is not None else 0,
            self._feed_y(view) if view is not None else -1,
            vbar.maximum() if vbar is not None else -1,
        )
        settle_count = getattr(self, "_resize_anchor_settles", 0)
        if (after_state != before_state or settle_count == 0) and settle_count < 10:
            self._resize_anchor_settles = settle_count + 1
            QTimer.singleShot(0, self._finish_resize_anchor)
            return
        self._resize_anchor_settles = 0
        self._pending_resize_anchor = None

    def resizeEvent(self, event: Optional[QResizeEvent]) -> None:  # noqa: N802
        old_w = event.oldSize().width() if event is not None else -1
        new_w = event.size().width() if event is not None else -1
        if old_w > 0 and new_w > 0 and old_w != new_w and self._views:
            if self._pending_resize_anchor is None:
                self._pending_resize_anchor = self._capture_scroll_anchor()
        if self._pending_resize_anchor is not None:
            self._adjusting_scroll = True
            try:
                super().resizeEvent(event)
            finally:
                self._adjusting_scroll = False
        else:
            super().resizeEvent(event)
        anchor = self._pending_resize_anchor
        if anchor is not None:
            self._adjusting_scroll = True
            try:
                vp_w = self.viewport().width() if self.viewport() is not None else self.feed_container.width()
                if vp_w > 0:
                    new_h = max(
                        self.feed_layout.totalSizeHint().height(),
                        self.feed_layout.heightForWidth(vp_w),
                    )
                    self.feed_container.resize(vp_w, new_h)
                    self.feed_layout.activate()
            finally:
                self._adjusting_scroll = False
            self._sync_layout_and_scrollbar()
            self._restore_scroll_anchor(anchor)
            QTimer.singleShot(0, self._finish_resize_anchor)

    def _on_vbar_range_changed(self, _low: int, high: int) -> None:
        """Content grew (or shrank) on its own: a reader who was at the bottom stays there."""
        if self._follow_bottom and not self._adjusting_scroll:
            vbar = self.verticalScrollBar()
            if vbar is not None and vbar.value() < high:
                self._adjusting_scroll = True
                try:
                    vbar.setValue(high)
                finally:
                    self._adjusting_scroll = False

    def _on_vbar_value_changed(self, value: int) -> None:
        vbar = self.verticalScrollBar()
        self._follow_bottom = vbar is None or value >= max(0, vbar.maximum() - 4)
        if self._adjusting_scroll:
            return
        self._pending_resize_anchor = None
        self._resize_anchor_settles = 0
        if value <= 0 and self.thread.has_older:
            self.thread.load_older()

    def wheelEvent(self, event) -> None:  # noqa: N802
        super().wheelEvent(event)
        vbar = self.verticalScrollBar()
        if (
            vbar is not None
            and vbar.value() <= 0
            and event.angleDelta().y() > 0
            and self.thread.has_older
        ):
            self.thread.load_older()

    # ---- thread signal handlers ------------------------------------------

    def _create_exchange_view(self, exchange: Exchange) -> ExchangeView:
        view = ExchangeView(exchange, self.feed_container, config=self.config)
        view.elevation_approved.connect(self.elevation_approved)
        view.elevation_declined.connect(self.elevation_declined)
        view.artifact_open_requested.connect(self.artifact_open_requested)
        view.artifact_save_as_requested.connect(self.artifact_save_as_requested)
        return view

    def _insert_view_at_end(self, exchange: Exchange) -> ExchangeView:
        existing = self._views.get(exchange.exchange_id)
        if existing is not None:
            existing.rebuild(exchange)
            return existing
        view = self._create_exchange_view(exchange)
        # Insert right before the trailing stretch item
        insert_idx = max(0, self.feed_layout.count() - 1)
        self.feed_layout.insertWidget(insert_idx, view)
        self._views[exchange.exchange_id] = view
        return view

    def _on_exchange_added(self, exchange_id: str) -> None:
        ex = self.thread.get(exchange_id)
        if ex is None:
            return
        was_at_bottom = self.is_at_bottom()
        self._insert_view_at_end(ex)
        self._sync_layout_and_scrollbar()
        if was_at_bottom:
            self.scroll_to_bottom()
        self._sync_status_timer()

    def _on_exchange_updated(self, exchange_id: str) -> None:
        ex = self.thread.get(exchange_id)
        if ex is None:
            return
        view = self._views.get(exchange_id)
        if view is None:
            self._on_exchange_added(exchange_id)
            return
        was_at_bottom = self.is_at_bottom()
        streaming = any(pv.is_streaming for pv in view.part_views)
        anchor = None if was_at_bottom else self._stream_anchor(view, ex)
        old_view_h = view.height() if view.height() > 0 else max(view.sizeHint().height(), view.minimumSizeHint().height(), 0)
        view.rebuild(ex)
        streaming = streaming or any(pv.is_streaming for pv in view.part_views)
        view.layout_now()
        new_view_h = max(view.sizeHint().height(), view.minimumSizeHint().height(), 0)
        delta = new_view_h - old_view_h
        if streaming:
            self._sync_layout_and_scrollbar(keep_width=True, height_delta=delta)
        else:
            self._sync_layout_and_scrollbar(keep_width=False)
        if was_at_bottom:
            self.scroll_to_bottom()
        elif anchor is not None:
            self._restore_stream_anchor(view, anchor, height_delta=delta)
        self._sync_status_timer()

    # ---- keeping the reader's place while an answer streams or is swapped to one document ----------

    def _feed_y(self, widget: QWidget) -> int:
        """`widget`'s top edge in the feed's coordinates."""
        return widget.mapTo(self.feed_container, QPoint(0, 0)).y()

    def _stream_anchor(self, view: ExchangeView, exchange: Exchange) -> Optional[dict]:
        """Taken before `view` is rebuilt, when the reader is not at the bottom and the exchange has a
        reply that is streaming: where the top of the panel's view is, relative to this exchange.
        Anything above the exchange is unaffected. Below it, the exchange's height change moves the
        content, so it is added to the scroll value afterwards. Inside it, the content at the top is
        found again by its text if the streaming column is about to become one document."""
        top = self.verticalScrollBar().value()
        view_top = self._feed_y(view)
        view_bottom = view_top + view.height()
        if top < view_top:
            return None
        if top >= view_bottom:
            return {"kind": "below", "bottom": view_bottom}
        streaming = [pv for pv in view.part_views if pv.is_streaming]
        if not streaming:
            return None
        anchor: dict = {"kind": "inside"}
        if anchor["kind"] == "inside":
            # Only a column that is about to become one document needs its text found again; an update
            # that just adds to the end never moves what is above it, so it costs nothing here.
            ending = view.streaming_parts_ending(exchange)
            for pv in ending:
                body = pv.streaming_body
                body_top = self._feed_y(body)
                if body_top <= top < body_top + body.height():
                    offset_y = top - body_top
                    occurrences: dict[str, int] = {}
                    for key, y0, y1 in body.block_map():
                        seen = occurrences.get(key, 0)
                        occurrences[key] = seen + 1
                        if y1 > offset_y:
                            anchor.update(pv=pv, key=key, occurrence=seen, offset=offset_y - y0)
                            break
                    break
        return anchor

    def _restore_stream_anchor(
        self,
        view: ExchangeView,
        anchor: dict,
        *,
        height_delta: Optional[int] = None,
    ) -> None:
        vbar = self.verticalScrollBar()
        target: Optional[int] = None
        if anchor["kind"] == "below":
            growth = height_delta if height_delta is not None else (self._feed_y(view) + view.height() - anchor["bottom"])
            target = vbar.value() + growth
        elif anchor.get("pv") is not None:
            pv = anchor["pv"]
            if not pv.is_streaming and pv in view.part_views:  # the column became one document
                # the body view was hidden until now: lay its parents out so its position is real
                view.layout().activate()
                view.parts_layout.activate()
                pv.layout().activate()
                matches = [
                    (y0, y1) for key, y0, y1 in _block_map([pv.body_view], pv.body_view.y())
                    if key == anchor["key"]
                ]
                if len(matches) > anchor["occurrence"]:
                    target = int(round(
                        self._feed_y(pv.body_view) + matches[anchor["occurrence"]][0] + anchor["offset"]))
        if target is None or target == vbar.value():
            return
        self._adjusting_scroll = True
        try:
            if vbar.maximum() < target:
                vbar.setRange(0, target)
            vbar.setValue(max(0, target))
        finally:
            self._adjusting_scroll = False

    def _on_older_loaded(self, exchange_ids: list[str]) -> None:
        if not exchange_ids:
            return
        vbar = self.verticalScrollBar()
        had_views = bool(self._views)
        old_val = vbar.value() if vbar is not None else 0
        old_max = vbar.maximum() if vbar is not None else 0
        old_height = self._measured_feed_height()
        if self._pending_resize_anchor is not None:
            anchor = self._pending_resize_anchor
        else:
            anchor = (
                self._capture_scroll_anchor()
                if had_views and (old_max > 0 or old_val > 0)
                else (True, None, 0)
            )

        inserted_views: list[ExchangeView] = []
        insert_pos = 0
        for ex_id in exchange_ids:
            if ex_id in self._views:
                continue
            ex = self.thread.get(ex_id)
            if ex is None:
                continue
            view = self._create_exchange_view(ex)
            self.feed_layout.insertWidget(insert_pos, view)
            self._views[ex_id] = view
            inserted_views.append(view)
            insert_pos += 1

        if not inserted_views:
            return

        if self.isVisible() and (anchor[0] or anchor[1] is not None):
            self._adjusting_scroll = True
            try:
                vp_w = self.viewport().width() if self.viewport() is not None else 0
                if vp_w > 0:
                    for view in inserted_views:
                        view.layout_now()
                    new_h = max(
                        self.feed_layout.totalSizeHint().height(),
                        self.feed_layout.heightForWidth(vp_w),
                    )
                    self.feed_container.resize(vp_w, new_h)
                    self.feed_layout.activate()
            finally:
                self._adjusting_scroll = False
            self._sync_layout_and_scrollbar()
            self._restore_scroll_anchor(anchor)
            self._pending_resize_anchor = anchor
            self._resize_anchor_settles = 0
            QTimer.singleShot(0, self._finish_resize_anchor)
        else:
            self._sync_layout_and_scrollbar()
            new_height = self._measured_feed_height()
            added_height = max(0, new_height - old_height)
            if vbar is not None:
                self._adjusting_scroll = True
                try:
                    if had_views and (old_max > 0 or old_val > 0):
                        target_val = old_val + added_height
                        if vbar.maximum() < target_val:
                            vbar.setRange(0, target_val)
                        vbar.setValue(target_val)
                    else:
                        vbar.setValue(vbar.maximum())
                finally:
                    self._adjusting_scroll = False

        self._sync_status_timer()

    def _on_trimmed(self, dropped_ids: list[str]) -> None:
        if not dropped_ids:
            return
        anchor = self._capture_scroll_anchor(exclude_ids=set(dropped_ids))
        for ex_id in dropped_ids:
            view = self._views.pop(ex_id, None)
            if view is not None:
                self.feed_layout.removeWidget(view)
                view.hide()
                view.setParent(None)
                view.deleteLater()
        self._sync_layout_and_scrollbar()
        self._restore_scroll_anchor(anchor)
        self._sync_status_timer()

    # ---- 1 s running status timer ----------------------------------------

    def _sync_status_timer(self) -> None:
        any_running = any(v.exchange.state == "running" for v in self._views.values())
        if any_running:
            if not self.status_timer.isActive():
                self.status_timer.start(1000)
        else:
            if self.status_timer.isActive():
                self.status_timer.stop()

    def _on_status_tick(self) -> None:
        now = time.time()
        any_running = False
        for view in self._views.values():
            if view.exchange.state == "running":
                any_running = True
                view.refresh_status_line(now=now)
        if not any_running and self.status_timer.isActive():
            self.status_timer.stop()


# ---------------------------------------------------------------------------
# Part 2: HudWindow & focus/placement helpers (#062 phase H2)
# ---------------------------------------------------------------------------

WM_ACTIVATE = 0x0006
WA_INACTIVE = 0


def previous_window_on_activate(
    wparam: int,
    lparam: int,
    own_hwnds: Iterable[int],
    current: Optional[int],
) -> Optional[int]:
    """
    Pure helper for `WM_ACTIVATE`: returns `int(lparam)` when the HUD is being activated
    (`wparam & 0xFFFF != WA_INACTIVE`) from a non-zero handle that is not one of Shadow Cursor's
    own windows; otherwise preserves `current`.
    """
    own = {int(h) for h in own_hwnds if h}
    if (int(wparam) & 0xFFFF) != WA_INACTIVE and lparam and int(lparam) not in own:
        return int(lparam)
    return current


def _extract_screen_rect(screen: Any) -> Optional[tuple[int, int, int, int]]:
    """Extracts `(x, y, w, h)` from a `QScreen`, `QRect`, or 4-tuple."""
    if screen is None:
        return None
    if isinstance(screen, (tuple, list)) and len(screen) == 4:
        return int(screen[0]), int(screen[1]), int(screen[2]), int(screen[3])
    for attr in ("availableGeometry", "geometry"):
        if hasattr(screen, attr):
            val = getattr(screen, attr)
            geom = val() if callable(val) else val
            if isinstance(geom, (tuple, list)) and len(geom) == 4:
                return int(geom[0]), int(geom[1]), int(geom[2]), int(geom[3])
            if hasattr(geom, "x") and hasattr(geom, "width"):
                return int(geom.x()), int(geom.y()), int(geom.width()), int(geom.height())
    if hasattr(screen, "x") and hasattr(screen, "width"):
        return int(screen.x()), int(screen.y()), int(screen.width()), int(screen.height())
    return None


def _monitor_rect_containing_point(
    cx: int,
    cy: int,
    screens: Optional[Iterable[Any]] = None,
) -> Optional[tuple[int, int, int, int]]:
    """
    Returns `(sx, sy, sw, sh)` of the monitor containing `(cx, cy)` from `screens`
    (defaults to `QApplication.screens()`), or `None` when `(cx, cy)` lies outside all
    listed screens.
    """
    if screens is None:
        screens = QApplication.screens()
    for screen in screens or ():
        rect = _extract_screen_rect(screen)
        if rect is not None and rect[2] > 0 and rect[3] > 0:
            sx, sy, sw, sh = rect
            if sx <= cx < sx + sw and sy <= cy < sy + sh:
                return rect
    return None


def monitor_rect_for_point(
    cx: int,
    cy: int,
    screens: Optional[Iterable[Any]] = None,
) -> tuple[int, int, int, int]:
    """
    Returns `(sx, sy, sw, sh)` of the monitor containing `(cx, cy)` from `screens`
    (defaults to `QApplication.screens()`), falling back to the first screen or the
    virtual screen geometry when `(cx, cy)` is outside all listed screens.
    """
    if screens is None:
        screens = QApplication.screens()
    rects: list[tuple[int, int, int, int]] = []
    for screen in screens or ():
        rect = _extract_screen_rect(screen)
        if rect is not None and rect[2] > 0 and rect[3] > 0:
            rects.append(rect)
            sx, sy, sw, sh = rect
            if sx <= cx < sx + sw and sy <= cy < sy + sh:
                return rect
    if rects:
        return rects[0]
    return get_virtual_screen_geometry()


# The room the prompt box keeps at the HUD's smallest width (340 px min input width at 420 px, R8)
MIN_PROMPT_BOX_WIDTH = 340

TARGET_LABELS: dict[str, str] = {
    "middleman": "Middle-man",
    "frontline": "Frontline",
}

FRONTLINE_BADGE_TOOLTIP = "Click or press Tab to switch engine"
MIDDLEMAN_BUSY_TOOLTIP = "The engine can't be switched while the middle-man is answering."

_DEFAULT_EFFORT = object()


def engine_label(
    engine_key: str,
    model: Optional[str] = None,
    effort: Any = _DEFAULT_EFFORT,
) -> tuple[str, Optional[str]]:
    """Returns friendly engine name and optional effort (Decision 9, Rule R9).
    Never raises for unknown ids or unusual formats."""
    try:
        if not engine_key:
            return "", None
        key = str(engine_key).strip().lower()
        if key == "claude" or key.startswith("claude-"):
            m = str(
                model
                if (model and key == "claude")
                else (key if key.startswith("claude-") else ENGINE_CONFIG.claude_model)
                or ""
            ).lower()
            if "sonnet" in m:
                name = "Claude Sonnet"
            elif "opus" in m:
                name = "Claude Opus"
            elif "haiku" in m:
                name = "Claude Haiku"
            else:
                name = "Claude"
            eff_val = ENGINE_CONFIG.claude_effort if effort is _DEFAULT_EFFORT else effort
            eff_str = str(eff_val).capitalize() if eff_val else None
            return name, eff_str

        if key == "agy" or key.startswith("gemini-"):
            raw = (
                model
                if (model and key == "agy")
                else (key if key.startswith("gemini-") else ENGINE_CONFIG.agy_model)
            )
            raw = str(raw or "")
            parts = raw.split("-")
            if len(parts) >= 3 and parts[0] == "gemini":
                tier = parts[2].capitalize()
                name = f"AGY {tier}"
                eff_part = parts[-1].lower() if len(parts) >= 4 else None
                eff_str = (
                    eff_part.capitalize()
                    if eff_part in ("low", "medium", "high")
                    else None
                )
                if eff_str is None and effort is not _DEFAULT_EFFORT and effort:
                    if str(effort).lower() in ("low", "medium", "high"):
                        eff_str = str(effort).capitalize()
                return name, eff_str
            eff_val = None if effort is _DEFAULT_EFFORT else effort
            eff_str = str(eff_val).capitalize() if eff_val else None
            return (raw or "AGY", eff_str)

        if key == "hermes" or key.startswith("hermes"):
            name = "Hermes Nemotron"
            eff_val = (
                ENGINE_CONFIG.hermes_effort if effort is _DEFAULT_EFFORT else effort
            )
            eff_str = str(eff_val).capitalize() if eff_val else None
            return name, eff_str

        if key == "pi" or key.startswith("pi"):
            raw = model or ENGINE_CONFIG.pi_model or ""
            short_model = str(raw).split("/")[-1].split(":")[0]
            name = f"Pi {short_model}" if short_model else "Pi"
            eff_val = ENGINE_CONFIG.pi_effort if effort is _DEFAULT_EFFORT else effort
            eff_str = str(eff_val).capitalize() if eff_val else None
            return name, eff_str

        return str(engine_key), None
    except Exception:
        return str(engine_key), None


class HudTargetChip(QPushButton):
    """
    Text button showing who answers the HUD's prompts ("Middle-man" or "Frontline", #063 MM3, #097 D11).
    A click switches the target. Never takes focus. Hover fill only, no border.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HudTargetChip")
        self.setFixedHeight(24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.target = "frontline"
        self.setStyleSheet(
            f"""
            QPushButton#HudTargetChip {{
                background: transparent;
                border: none;
                border-radius: {RADIUS_MD}px;
                padding: 0 {SPACE_8}px;
            }}
            """
        )
        self.set_target("frontline")

    def set_target(self, target: str) -> None:
        self.target = target
        text = TARGET_LABELS.get(target, target.capitalize())
        self.setText(text)
        other = TARGET_LABELS["frontline" if target == "middleman" else "middleman"]
        self.setToolTip(f"Answering: {text}. Click to ask the {other} instead.")
        fm = self.fontMetrics()
        w = fm.horizontalAdvance(text) + 28
        self.setFixedWidth(max(70, w))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cy = h / 2.0
        is_enabled = self.isEnabled()
        is_hovered = is_enabled and self.underMouse()
        is_pressed = is_enabled and self.isDown()
        is_focused = self.hasFocus()
        is_middleman = self.target == "middleman"

        if is_pressed:
            fill_css = COLOR_ACCENT_TINT_STRONG if is_middleman else COLOR_FILL_PRESSED
            painter.setBrush(QBrush(palette_qcolor(fill_css)))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), float(RADIUS_MD), float(RADIUS_MD))
        elif is_hovered:
            fill_css = COLOR_ACCENT_TINT if is_middleman else COLOR_FILL_HOVER
            painter.setBrush(QBrush(palette_qcolor(fill_css)))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), float(RADIUS_MD), float(RADIUS_MD))

        if is_focused:
            ring_pen = QPen(palette_qcolor(COLOR_FOCUS_RING), float(BORDER_WIDTH_FOCUS))
            painter.setPen(ring_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), float(RADIUS_MD), float(RADIUS_MD))

        alpha_scale = OPACITY_DISABLED if not is_enabled else 1.0
        icon_col = _qcolor_with_alpha(
            COLOR_ACCENT_STRONG if is_middleman else COLOR_ICON_DEFAULT,
            scale=alpha_scale,
        )

        # Icon at x=6
        x = 6.0
        if is_middleman:
            # Speech bubble path
            pen = QPen(icon_col, 1.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            bubble = QRectF(x, cy - 5.5, 11.0, 9.0)
            painter.drawRoundedRect(bubble, float(RADIUS_SM), float(RADIUS_SM))
            tail = QPainterPath()
            tail.moveTo(x + 2.5, cy + 3.0)
            tail.lineTo(x + 1.0, cy + 6.0)
            tail.lineTo(x + 5.5, cy + 3.0)
            painter.drawPath(tail)
        else:
            # Lightning bolt for Frontline
            painter.setBrush(QBrush(icon_col))
            painter.setPen(Qt.PenStyle.NoPen)
            bolt = QPainterPath()
            bx = x + 1.0
            by = cy - 6.0
            bolt.moveTo(bx + 6.5, by)
            bolt.lineTo(bx + 1.5, by + 6.5)
            bolt.lineTo(bx + 5.5, by + 6.5)
            bolt.lineTo(bx + 4.5, by + 12.0)
            bolt.lineTo(bx + 9.5, by + 5.0)
            bolt.lineTo(bx + 5.5, by + 5.0)
            bolt.closeSubpath()
            painter.drawPath(bolt)

        # Text next to icon
        text_col = icon_col
        painter.setPen(QPen(text_col))
        font = QFont(FONT_FAMILY_UI[0])
        font.setPixelSize(int(FONT_SIZE_MD))
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.drawText(
            QRectF(x + 15.0, 0.0, w - x - 17.0, h),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            self.text(),
        )
        painter.end()


def _paint_icon_button_frame(
    painter: QPainter,
    w: float,
    h: float,
    *,
    hovered: bool,
    pressed: bool,
    focused: bool,
    enabled: bool,
    on: bool = False,
) -> QColor:
    """Paint spec 7.4 / §7 interaction states for a 26x26 icon button and return glyph colour."""
    if enabled and pressed:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(palette_qcolor(COLOR_FILL_PRESSED)))
        painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), float(RADIUS_MD), float(RADIUS_MD))
    elif enabled and hovered:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(palette_qcolor(COLOR_FILL_HOVER)))
        painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), float(RADIUS_MD), float(RADIUS_MD))
    if focused:
        painter.setPen(QPen(palette_qcolor(COLOR_FOCUS_RING), float(BORDER_WIDTH_FOCUS)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), float(RADIUS_MD), float(RADIUS_MD))
    alpha = 1.0 if enabled else OPACITY_DISABLED
    return icon_colour(hovered=enabled and (hovered or pressed), on=on, alpha=alpha)


class HudKeepShownButton(QPushButton):
    """
    Checkable vector ghost button (26x26) drawn with `QPainter` for keeping the HUD shown (#096).
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HudKeepShownButton")
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCheckable(True)
        self._update_tooltip(False)
        self.toggled.connect(self._update_tooltip)

    def setChecked(self, checked: bool) -> None:  # noqa: N802
        super().setChecked(bool(checked))
        self._update_tooltip(self.isChecked())

    def _update_tooltip(self, checked: bool) -> None:
        self.setToolTip("Stop keeping shown" if checked else "Keep shown")
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0
        is_checked = self.isChecked()
        glyph_col = _paint_icon_button_frame(
            painter,
            w,
            h,
            hovered=self.underMouse(),
            pressed=self.isDown(),
            focused=self.hasFocus(),
            enabled=self.isEnabled(),
            on=is_checked,
        )

        pen = QPen(glyph_col, 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        # Eye outline: upper and lower curves
        eye_path = QPainterPath()
        eye_path.moveTo(cx - 6.5, cy)
        eye_path.quadTo(cx, cy - 4.5, cx + 6.5, cy)
        eye_path.quadTo(cx, cy + 4.5, cx - 6.5, cy)
        painter.drawPath(eye_path)

        # Center pupil circle
        pupil_r = 2.0
        if is_checked:
            painter.setBrush(QBrush(glyph_col))
        painter.drawEllipse(QRectF(cx - pupil_r, cy - pupil_r, pupil_r * 2.0, pupil_r * 2.0))
        painter.end()


class HudPinButton(QPushButton):
    """
    Checkable vector pin button drawn with `QPainter` (no image files) for pinning the HUD position.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HudPinButton")
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCheckable(True)
        self._update_tooltip(False)
        self.toggled.connect(self._update_tooltip)

    def setChecked(self, checked: bool) -> None:  # noqa: N802
        super().setChecked(checked)
        self._update_tooltip(self.isChecked())

    def _update_tooltip(self, checked: bool) -> None:
        self.setToolTip("Unpin" if checked else "Pin position")
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0
        is_checked = self.isChecked()
        glyph_col = _paint_icon_button_frame(
            painter,
            w,
            h,
            hovered=self.underMouse(),
            pressed=self.isDown(),
            focused=self.hasFocus(),
            enabled=self.isEnabled(),
            on=is_checked,
        )

        pen = QPen(glyph_col, 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        # Pushpin top cap, body cone, crossbar, and needle
        head_path = QPainterPath()
        head_path.moveTo(cx - 2.8, cy - 5.0)
        head_path.lineTo(cx + 2.8, cy - 5.0)
        head_path.lineTo(cx + 3.8, cy + 0.5)
        head_path.lineTo(cx - 3.8, cy + 0.5)
        head_path.closeSubpath()
        painter.drawPath(head_path)

        painter.drawLine(
            int(round(cx - 3.6)),
            int(round(cy - 5.0)),
            int(round(cx + 3.6)),
            int(round(cy - 5.0)),
        )
        painter.drawLine(
            int(round(cx - 4.6)),
            int(round(cy + 0.5)),
            int(round(cx + 4.6)),
            int(round(cy + 0.5)),
        )
        painter.drawLine(
            int(round(cx)),
            int(round(cy + 0.8)),
            int(round(cx)),
            int(round(cy + 5.6)),
        )
        painter.end()


class HudMinimizeButton(QPushButton):
    """
    Vector minimize (`—`) button drawn as a short horizontal line with `QPainter`.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HudMinimizeButton")
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip("Minimize HUD")

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0
        glyph_col = _paint_icon_button_frame(
            painter,
            w,
            h,
            hovered=self.underMouse(),
            pressed=self.isDown(),
            focused=self.hasFocus(),
            enabled=self.isEnabled(),
            on=False,
        )
        pen = QPen(glyph_col, 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        r = 4.5
        painter.drawLine(
            int(round(cx - r)),
            int(round(cy)),
            int(round(cx + r)),
            int(round(cy)),
        )
        painter.end()


class HudCloseButton(QPushButton):
    """
    Vector close (`×`) button drawn with `QPainter` (no image files) for closing the HUD.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HudCloseButton")
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip("Close HUD (Esc returns focus)")

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0
        glyph_col = _paint_icon_button_frame(
            painter,
            w,
            h,
            hovered=self.underMouse(),
            pressed=self.isDown(),
            focused=self.hasFocus(),
            enabled=self.isEnabled(),
            on=False,
        )
        pen = QPen(glyph_col, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        r = 4.2
        painter.drawLine(
            int(round(cx - r)),
            int(round(cy - r)),
            int(round(cx + r)),
            int(round(cy + r)),
        )
        painter.drawLine(
            int(round(cx + r)),
            int(round(cy - r)),
            int(round(cx - r)),
            int(round(cy + r)),
        )
        painter.end()


_ORIG_QCURSOR_POS = QCursor.pos


def _cursor_pos() -> tuple[int, int]:
    """Returns the global cursor `(x, y)` for hover/leave checks (faked in tests)."""
    if QCursor.pos != _ORIG_QCURSOR_POS:
        pt = QCursor.pos()
        return int(pt.x()), int(pt.y())
    try:
        pos = win32gui.GetCursorPos()
        return int(pos[0]), int(pos[1])
    except Exception:
        pt = QCursor.pos()
        return int(pt.x()), int(pt.y())


def is_cursor_inside_hud(window: QWidget) -> bool:
    """True when the global cursor position lies inside `window`'s frame geometry."""
    cx, cy = _cursor_pos()
    return window.frameGeometry().contains(QPoint(int(cx), int(cy)))


_RESIZE_CURSORS: dict[str, Qt.CursorShape] = {
    "left": Qt.CursorShape.SizeHorCursor,
    "right": Qt.CursorShape.SizeHorCursor,
    "bottom": Qt.CursorShape.SizeVerCursor,
    "bottom_left": Qt.CursorShape.SizeBDiagCursor,
    "bottom_right": Qt.CursorShape.SizeFDiagCursor,
}


class HudEngineButton(QPushButton):
    """
    Text button showing the engine icon, friendly name, and muted effort (Decision 9, R8, R9).
    Replaces ModelBadgeButton in the HUD toolbar. Clicking cycles the engine.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HudEngineButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedHeight(26)
        self.engine_key: str = "claude"
        self._glyph: str = "✹"
        self._name: str = "Claude Sonnet"
        self._effort: Optional[str] = "Medium"
        self.setToolTip(f"{self._name} · {self._effort}\n{FRONTLINE_BADGE_TOOLTIP}")
        self.setStyleSheet(
            f"""
            QPushButton#HudEngineButton {{
                background: transparent;
                border: none;
                border-radius: {RADIUS_MD}px;
                padding: 0 {SPACE_8}px;
            }}
            """
        )

    def set_engine(
        self,
        engine_key: str,
        is_compact: bool = False,
        model_name: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> None:
        self.engine_key = engine_key
        name, eff = engine_label(engine_key, model=model_name, effort=effort)
        self._glyph = ENGINE_GLYPHS.get((engine_key or "").lower(), UNKNOWN_ENGINE_GLYPH if engine_key else "")
        self._name = name
        self._effort = eff

        # Set text representation for .text() reads in tests
        if eff:
            self.setText(f"{self._glyph} {name} {eff}" if self._glyph else f"{name} {eff}")
        else:
            self.setText(f"{self._glyph} {name}" if self._glyph else name)

        fm = self.fontMetrics()
        w = fm.horizontalAdvance(self.text()) + 24
        self.setFixedWidth(min(260, max(80, w)))
        self.update()

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        w = fm.horizontalAdvance(self.text()) + 24
        return QSize(min(260, max(80, w)), 26)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        is_enabled = self.isEnabled()
        is_hovered = is_enabled and self.underMouse()
        is_pressed = is_enabled and self.isDown()
        is_focused = self.hasFocus()
        alpha_scale = OPACITY_DISABLED if not is_enabled else 1.0

        if is_pressed:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(palette_qcolor(COLOR_FILL_PRESSED)))
            painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), float(RADIUS_MD), float(RADIUS_MD))
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(palette_qcolor(COLOR_FILL_HOVER)))
            painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), float(RADIUS_MD), float(RADIUS_MD))
        if is_focused:
            painter.setPen(QPen(palette_qcolor(COLOR_FOCUS_RING), float(BORDER_WIDTH_FOCUS)))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), float(RADIUS_MD), float(RADIUS_MD))

        # Draw glyph in icon_colour(hovered=is_hovered, on=True)
        x = float(SPACE_6)
        if self._glyph:
            painter.setPen(QPen(icon_colour(hovered=is_hovered or is_pressed, on=True, alpha=alpha_scale)))
            glyph_font = QFont(FONT_FAMILY_UI[0])
            glyph_font.setPixelSize(int(FONT_SIZE_XL))
            glyph_font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(glyph_font)
            gw = float(painter.fontMetrics().horizontalAdvance(self._glyph))
            painter.drawText(
                QRectF(x, 0.0, gw + 4.0, h),
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                self._glyph,
            )
            x += gw + float(SPACE_6)

        avail_w = max(10.0, w - x - float(SPACE_6))
        name_font = QFont(FONT_FAMILY_UI[0])
        name_font.setPixelSize(int(FONT_SIZE_MD))
        name_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(name_font)
        fm = painter.fontMetrics()

        name_w = float(fm.horizontalAdvance(self._name))
        eff_str = f" {self._effort}" if self._effort else ""
        eff_w = float(fm.horizontalAdvance(eff_str)) if eff_str else 0.0

        name_col = _qcolor_with_alpha(
            COLOR_TEXT_STRONG if (is_hovered or is_pressed) else COLOR_TEXT_PRIMARY,
            scale=alpha_scale,
        )

        if name_w + eff_w > avail_w:
            elided = fm.elidedText(f"{self._name}{eff_str}", Qt.TextElideMode.ElideRight, int(avail_w))
            painter.setPen(QPen(name_col))
            painter.drawText(
                QRectF(x, 0.0, avail_w, h),
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                elided,
            )
        else:
            painter.setPen(QPen(name_col))
            painter.drawText(
                QRectF(x, 0.0, name_w + 2.0, h),
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                self._name,
            )
            x += name_w
            if self._effort:
                painter.setPen(QPen(_qcolor_with_alpha(COLOR_TEXT_TERTIARY, scale=alpha_scale)))
                effort_font = QFont(FONT_FAMILY_UI[0])
                effort_font.setPixelSize(int(FONT_SIZE_MD))
                effort_font.setWeight(QFont.Weight.Normal)
                painter.setFont(effort_font)
                painter.drawText(
                    QRectF(x + 4.0, 0.0, eff_w + 4.0, h),
                    int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                    self._effort,
                )
        painter.end()


class HudPromptBox(QFrame):
    """
    Rounded box containing `HudPromptEdit` and the toolbar row (Decision 2, Rule R7).
    Radius 12. Paints its own background rgba(32, 34, 48, 0.94), border 1px solid
    rgba(233, 233, 237, 0.14), and lavender focus ring when prompt has focus,
    scaled by window._bar_alpha.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HudPromptBox")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet(
            """
            QFrame#HudPromptBox {
                background: transparent;
                border: none;
            }
            """
        )

    def paintEvent(self, event) -> None:  # noqa: N802
        win = self.window()
        alpha = max(0.0, min(1.0, float(getattr(win, "_bar_alpha", 1.0))))
        if alpha <= 0.0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = float(self.width())
        h = float(self.height())
        radius = float(RADIUS_LG)

        has_focus = False
        input_box = getattr(win, "input_box", None)
        if input_box is not None and input_box.hasFocus():
            has_focus = True

        disabled = (not self.isEnabled()) or (input_box is not None and not input_box.isEnabled())
        eff_alpha = alpha * OPACITY_DISABLED if disabled else alpha

        # Surface fill: color.surface.glass at opacity.glass scaled by alpha (and opacity.disabled if disabled)
        bg_col = _qcolor_with_alpha(COLOR_SURFACE_GLASS, scale=eff_alpha)
        bg_col.setAlpha(int(round(0.94 * eff_alpha * 255)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(bg_col))
        painter.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), radius, radius)

        # Border and glow
        paint_prompt_frame(painter, w, h, radius, focused=has_focus and not disabled, alpha=eff_alpha)
        painter.end()


class HudPromptEdit(PromptTextEdit):
    """Multi-line prompt input for the HUD (#097, #114 P2)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, cycle_keys=(Qt.Key.Key_Tab,))
        font = QFont(FONT_FAMILY_UI[0])
        font.setPixelSize(int(FONT_SIZE_2XL))
        self.setFont(font)
        self.setFixedHeight(20)


class HudCameraButton(CameraToggleButton):
    """
    Subclass of CameraToggleButton with ghost button styling (no border, 26x26).
    """

    def __init__(self, parent: Optional[QWidget] = None, *, checked: bool = True) -> None:
        super().__init__(parent, checked=checked)
        self.setFixedSize(26, 26)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)


class HudSendButton(SendButton):
    """
    Round send button (30x30, radius 15) for the HUD toolbar (Decision 2, 11).
    Muted when empty; lavender with dark arrow when active.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(30, 30)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0

        arrow_col = _paint_icon_button_frame(
            painter,
            w,
            h,
            hovered=self.underMouse(),
            pressed=self.isDown(),
            focused=self.hasFocus(),
            enabled=self.isEnabled(),
            on=self.has_content,
        )

        pen = QPen(arrow_col, 2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)

        # Vertical stem
        painter.drawLine(int(round(cx)), int(round(cy + 5.0)), int(round(cx)), int(round(cy - 4.5)))

        # Chevron arrowhead
        head_path = QPainterPath()
        head_path.moveTo(cx - 4.0, cy - 0.5)
        head_path.lineTo(cx, cy - 4.5)
        head_path.lineTo(cx + 4.0, cy - 0.5)
        painter.drawPath(head_path)
        painter.end()


def hud_placeholder(target: str) -> str:
    """Placeholder text for the HUD prompt input, following its target (#114 P1)."""
    return (
        "Ask the Middleman for anything"
        if (target or "").lower() == "middleman"
        else "Ask the Frontline anything"
    )


class HudWindow(QWidget):
    """
    Reading-first HUD window (double-tap `Ctrl+Alt+Space`, #062, #096, #097):
    - Frameless, translucent, topmost `Tool` window registered with the capture guard (#031).
    - Top bar (`config.bar_height` tall, Layout A2) with:
      - Top strip (26 px): who answers (`HudTargetChip`), keep-shown (`HudKeepShownButton`),
        pin (`HudPinButton`), minimize (`HudMinimizeButton`), close (`HudCloseButton`).
        Empty area of top strip drags the HUD.
      - Prompt box (`HudPromptBox`, radius 12): multi-line input (`HudPromptEdit`)
        and toolbar row (`HudEngineButton`, `HudCameraButton`, `HudSendButton`).
    - `ReadingPanel` below the top bar rendering `thread`.
    - Follows `HudPresence` (`in_use`, `clearing`, `rolled_up`, `dormant`, `minimized`)
      with custom painted fills/outline and height roll animation.
    - Registers the `"hud"` layer on `WindowStack` when `stack` is provided.
    - With a middle-man turn controller (`turns`, #063 MM3) and `MiddlemanConfig.enabled`, a
      `HudTargetChip` in the top strip picks who answers (`target`: `"middleman"`, the
      default, or `"frontline"`); the camera default, badge, engine keys and Shift + Esc follow it.
      Without them the chip is hidden and the HUD is the frontline's, as before.
    """

    elevation_approved = pyqtSignal(str, str)
    elevation_declined = pyqtSignal(str, str)
    artifact_open_requested = pyqtSignal(str, str, int)  # (exchange_id, artifact_id, version)
    artifact_save_as_requested = pyqtSignal(str, str, int, str)  # (exchange_id, artifact_id, version, target_path)

    def __init__(
        self,
        engine_pool,
        thread: Thread,
        *,
        prompt_bar: Optional[Any] = None,
        stack: Optional[Any] = None,
        overlay: Optional[Any] = None,
        config: HudConfig = HUD_CONFIG,
        screens: Optional[Iterable[Any]] = None,
        presence: Optional[HudPresence] = None,
        state_path: Optional[str | os.PathLike[str]] = None,
        turns: Optional[Any] = None,
        middleman_config: MiddlemanConfig = MIDDLEMAN_CONFIG,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.engine_pool = engine_pool
        self.thread = thread
        # The middle-man's turn controller (#063 MM3), passed in and never built here. It is the
        # default target when present and the middle-man is turned on; otherwise the HUD is the
        # frontline's, with no target chip.
        self.turns = turns
        self.middleman_available: bool = turns is not None and bool(middleman_config.enabled)
        # What the top bar needs with the target chip in it; 0 without the chip (set once the bar
        # is built, below). Only when it is more than `config.min_width` does it matter.
        self._bar_min_width: int = 0
        self.target: str = "middleman" if self.middleman_available else "frontline"
        self.prompt_bar = prompt_bar
        self.stack = stack
        self.overlay = overlay
        self.config = config
        self._screens = screens
        self.state_path: str = (
            os.fspath(state_path) if state_path is not None else self.config.state_path
        )
        self.hud_state: HudState = load_hud_state(self.state_path)
        if presence is not None:
            self.presence = presence
            self.presence.set_keep_shown_flag(bool(self.hud_state.keep_shown))
        else:
            self.presence = HudPresence(self.config, keep_shown=self.hud_state.keep_shown)

        self.previous_hwnd: Optional[int] = None
        self._placed: bool = False
        self._has_focus: bool = False
        self._hud_width: int = (
            max(int(self.config.min_width), int(self.hud_state.width))
            if self.hud_state.width is not None
            else int(self.config.width)
        )
        self._panel_height: int = (
            max(int(self.config.min_panel_height), int(self.hud_state.panel_height))
            if self.hud_state.panel_height is not None
            else int(self.config.panel_height)
        )
        self._rolled_down: Optional[bool] = None
        self._is_minimized_view: bool = False
        self._pre_minimize_pos: Optional[tuple[int, int]] = None
        # True from the start of close_hud()/closeEvent until the next showEvent: Windows sends
        # WM_ACTIVATE(WA_INACTIVE) while the window hides, and that must not re-acquire the pointer
        self._closing: bool = False
        self._dragging: bool = False
        self._drag_start_global: QPoint = QPoint(0, 0)
        self._drag_start_local: QPoint = QPoint(0, 0)
        self._drag_start_window_pos: QPoint = QPoint(0, 0)
        self._resize_edge: Optional[str] = None
        self._resize_start_global: QPoint = QPoint(0, 0)
        self._resize_start_local: QPoint = QPoint(0, 0)
        self._resize_start_rect: tuple[int, int, int, int] = (0, 0, 0, 0)

        self._bar_alpha: float = float(self.config.dormant_hit_alpha)
        self._panel_alpha: float = 0.0
        self._outline_alpha: float = float(self.config.dormant_outline_alpha)
        self._fade_start_alphas: tuple[float, float, float] = (
            self._bar_alpha,
            self._panel_alpha,
            self._outline_alpha,
        )
        self._fade_target_alphas: tuple[float, float, float] = (
            self._bar_alpha,
            self._panel_alpha,
            self._outline_alpha,
        )
        self._exchange_states: dict[str, str] = {
            ex.exchange_id: ex.state for ex in self.thread.exchanges
        }

        self.setObjectName("HudWindow")
        self.setWindowTitle("Shadow Cursor HUD")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setMinimumHeight(0)
        total_height = self.config.bar_height + self._panel_height
        self.resize(self._hud_width, total_height)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)

        self.container = QFrame(self)
        self.container.setObjectName("HudContainer")
        self.container.setMouseTracking(True)
        self.container.setMinimumHeight(0)
        self.container.setStyleSheet(
            f"""
            QFrame#HudContainer {{
                background: transparent;
                border: none;
            }}
            QFrame#HudTopBar {{
                background: transparent;
                border: none;
            }}
            QPlainTextEdit#HudPromptInput, HudPromptEdit#HudPromptInput {{
                background: transparent;
                border: none;
                color: {COLOR_TEXT_PRIMARY};
                font-family: {_UI_FONT_CSS};
                font-size: {FONT_SIZE_XL}px;
                selection-background-color: {COLOR_SELECTION};
            }}
            QPlainTextEdit#HudPromptInput:disabled, HudPromptEdit#HudPromptInput:disabled {{
                color: {_with_alpha(COLOR_TEXT_PRIMARY, OPACITY_DISABLED)};
            }}
            """
        )
        container_layout = QVBoxLayout(self.container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)
        container_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)

        # Top prompt bar (Layout A2)
        self.top_bar = QFrame(self.container)
        self.top_bar.setObjectName("HudTopBar")
        self.top_bar.setMouseTracking(True)
        self.top_bar.setFixedHeight(self.config.bar_height)
        top_bar_layout = QVBoxLayout(self.top_bar)
        top_bar_layout.setContentsMargins(SPACE_8, SPACE_6, SPACE_8, SPACE_6)
        top_bar_layout.setSpacing(SPACE_4)

        # 1. Top strip (height 26px)
        self.top_strip = QFrame(self.top_bar)
        self.top_strip.setObjectName("HudTopStrip")
        self.top_strip.setFixedHeight(26)
        self.top_strip.setMouseTracking(True)
        self.top_strip.setStyleSheet("background: transparent; border: none;")
        strip_layout = QHBoxLayout(self.top_strip)
        strip_layout.setContentsMargins(0, 0, 0, 0)
        strip_layout.setSpacing(SPACE_2)

        self.target_chip = HudTargetChip(self.top_strip)
        self.target_chip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.target_chip.set_target(self.target)
        self.target_chip.pressed.connect(self._on_control_button_pressed)
        self.target_chip.clicked.connect(self.toggle_target)
        self.target_chip.setVisible(self.middleman_available)
        strip_layout.addWidget(self.target_chip, 0, Qt.AlignmentFlag.AlignVCenter)

        strip_layout.addStretch(1)

        self.keep_shown_button = HudKeepShownButton(self.top_strip)
        self.keep_shown_button.setChecked(bool(self.hud_state.keep_shown))
        self.keep_shown_button.pressed.connect(self._on_control_button_pressed)
        self.keep_shown_button.toggled.connect(self.set_keep_shown)
        strip_layout.addWidget(self.keep_shown_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pin_button = HudPinButton(self.top_strip)
        self.pin_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.pin_button.setChecked(bool(self.hud_state.pinned))
        self.pin_button.pressed.connect(self._on_control_button_pressed)
        self.pin_button.toggled.connect(self._on_pin_button_toggled)
        strip_layout.addWidget(self.pin_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.minimize_button = HudMinimizeButton(self.top_strip)
        self.minimize_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.minimize_button.pressed.connect(self._on_control_button_pressed)
        self.minimize_button.clicked.connect(self.minimize_hud)
        strip_layout.addWidget(self.minimize_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.close_button = HudCloseButton(self.top_strip)
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.pressed.connect(self._on_close_button_pressed)
        self.close_button.clicked.connect(self.close_hud)
        strip_layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignVCenter)

        top_bar_layout.addWidget(self.top_strip)

        # 2. Prompt box
        self.prompt_box = HudPromptBox(self.top_bar)
        self.prompt_box.setMouseTracking(True)
        prompt_box_layout = QVBoxLayout(self.prompt_box)
        prompt_box_layout.setContentsMargins(SPACE_16, SPACE_8, SPACE_8, SPACE_6)
        prompt_box_layout.setSpacing(SPACE_4)

        self.input_box = HudPromptEdit(self.prompt_box)
        self.input_box.setObjectName("HudPromptInput")
        self.input_box.setPlaceholderText(hud_placeholder(self.target))
        self.input_box.textChanged.connect(self._on_text_changed)
        prompt_box_layout.addWidget(self.input_box, 0)

        # Toolbar inside prompt box
        self.toolbar = QFrame(self.prompt_box)
        self.toolbar.setObjectName("HudToolbar")
        self.toolbar.setFixedHeight(30)
        self.toolbar.setMouseTracking(True)
        self.toolbar.setStyleSheet("background: transparent; border: none;")
        toolbar_layout = QHBoxLayout(self.toolbar)
        toolbar_layout.setContentsMargins(0, 0, 0, 0)
        toolbar_layout.setSpacing(SPACE_4)

        self.model_badge = HudEngineButton(self.toolbar)
        self.model_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.model_badge.pressed.connect(self._on_control_button_pressed)
        self.model_badge.clicked.connect(self.cycle_model)
        toolbar_layout.addWidget(self.model_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        toolbar_layout.addStretch(1)

        self.camera_button = HudCameraButton(
            self.toolbar,
            checked=screenshot_default("hud", self._screenshot_target()),
        )
        self.camera_btn = self.camera_button
        self.camera_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.camera_button.pressed.connect(self._on_control_button_pressed)
        toolbar_layout.addWidget(self.camera_button, 0, Qt.AlignmentFlag.AlignVCenter)

        vsep = QFrame(self.toolbar)
        vsep.setFixedSize(1, 18)
        vsep.setStyleSheet(f"background: {COLOR_LINE_DEFAULT};")
        toolbar_layout.addWidget(vsep, 0, Qt.AlignmentFlag.AlignVCenter)

        self.send_button = HudSendButton(self.toolbar)
        self.send_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.send_button.setToolTip("Send (Ctrl+Space)")
        self.send_button.pressed.connect(self._on_control_button_pressed)
        self.send_button.clicked.connect(self.submit)
        toolbar_layout.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignVCenter)

        prompt_box_layout.addWidget(self.toolbar, 0)

        top_bar_layout.addWidget(self.prompt_box)
        container_layout.addWidget(self.top_bar)

        # Reading panel
        self.reading_panel = ReadingPanel(
            self.thread,
            self.container,
            config=self.config,
        )
        self.reading_panel.setMouseTracking(True)
        self.reading_panel.elevation_approved.connect(self.elevation_approved)
        self.reading_panel.elevation_declined.connect(self.elevation_declined)
        self.reading_panel.artifact_open_requested.connect(self._handle_artifact_open)
        self.reading_panel.artifact_save_as_requested.connect(self._handle_artifact_save_as)
        container_layout.addWidget(self.reading_panel, 1)

        root_layout.addWidget(self.container)

        vbar = self.reading_panel.verticalScrollBar()
        vbar_parent = vbar.parentWidget() if vbar is not None else None
        for child_widget in (
            self.container,
            self.top_bar,
            self.top_strip,
            self.prompt_box,
            self.toolbar,
            self.reading_panel,
            self.reading_panel.viewport(),
            self.reading_panel.feed_container,
            vbar,
            vbar_parent,
        ):
            if child_widget is not None and child_widget is not self:
                child_widget.setMouseTracking(True)
                child_widget.installEventFilter(self)

        self._update_model_badge()
        self._bar_min_width = int(self.config.min_width)
        if self._hud_width < self._effective_min_width():
            self._hud_width = self._effective_min_width()
            self.resize(self._hud_width, self.height())
        if self.turns is not None and hasattr(self.turns, "state_changed"):
            self.turns.state_changed.connect(self._on_turns_state_changed)

        # Presence tick timer: runs while the HUD is visible and either presence.needs_tick()
        # holds or the pointer is believed inside (the pointer watch, see _on_presence_tick)
        self.presence_timer = QTimer(self)
        self.presence_timer.setInterval(max(1, int(self.config.tick_ms)))
        self.presence_timer.timeout.connect(self._on_presence_tick)
        self.tick_timer = self.presence_timer

        # Fade & roll animations
        self.fade_animation = QVariantAnimation(self)
        self.fade_animation.valueChanged.connect(self._on_fade_value_changed)
        self.fade_animation.finished.connect(self._on_fade_finished)

        self.roll_animation = QPropertyAnimation(self, b"rollHeight", self)
        self.roll_animation.finished.connect(self._on_roll_finished)

        # Wire thread signals for answer wake tracking
        self.thread.exchange_added.connect(self._on_thread_exchange_added)
        self.thread.exchange_updated.connect(self._on_thread_exchange_updated)
        self.thread.older_loaded.connect(self._on_thread_older_loaded)
        self.thread.trimmed.connect(self._on_thread_trimmed)

        # Apply initial presence view immediately without animation
        self._apply_presence_view(self.presence.view, animate=False, clamp_monitor=False)
        self._sync_presence_timer()

        if self.stack is not None:
            self.stack.register("hud", lambda: (int(self.winId()), self.isVisible()))

        if self.prompt_bar is not None and hasattr(self.prompt_bar, "set_hud"):
            self.prompt_bar.set_hud(self)

    # ---- Presence properties, animations & painting ----------------------

    @property
    def bar_alpha(self) -> float:
        return self._bar_alpha

    @property
    def panel_alpha(self) -> float:
        return self._panel_alpha

    @property
    def outline_alpha(self) -> float:
        return self._outline_alpha

    @property
    def panel_ratio(self) -> float:
        """
        `panel_alpha / config.panel_alpha` in `0.0..1.0` (0 when `config.panel_alpha` is 0):
        1 in use, 0 once the panel is clear. It animates with the fade and drives the
        drawing of the panel's outline and the bar's bottom corners.
        """
        full = max(0.0, min(1.0, float(self.config.panel_alpha)))
        if full <= 0.0:
            return 0.0
        return max(0.0, min(1.0, self._panel_alpha / full))

    @property
    def pinned(self) -> bool:
        return bool(self.hud_state.pinned)

    @property
    def unread_dot_visible(self) -> bool:
        return bool(self.presence.unread)

    @property
    def keep_shown(self) -> bool:
        return bool(self.hud_state.keep_shown)

    def set_keep_shown(self, on: bool) -> None:
        """Sets whether the HUD is kept shown indefinitely past decay timers (#096)."""
        val = bool(on)
        self.hud_state.keep_shown = val
        save_hud_state(self.state_path, self.hud_state)
        self._drive_presence(lambda: self.presence.set_keep_shown(val))
        if hasattr(self, "keep_shown_button") and self.keep_shown_button.isChecked() != val:
            self.keep_shown_button.blockSignals(True)
            self.keep_shown_button.setChecked(val)
            self.keep_shown_button.blockSignals(False)

    def toggle_keep_shown(self) -> bool:
        """Toggles keep_shown and returns the new value."""
        new_val = not self.keep_shown
        self.set_keep_shown(new_val)
        return new_val

    def _input_horizontal_margin(self) -> int:
        """Derives horizontal padding around `input_box` from its enclosing layouts (#111)."""
        margin = 0
        found = False
        for widget in (
            getattr(self, "container", None),
            getattr(self, "top_bar", None),
            getattr(self, "prompt_box", None),
        ):
            lay = widget.layout() if widget is not None else None
            if lay is not None:
                m = lay.contentsMargins()
                margin += m.left() + m.right()
                found = True
        return margin if found else 38

    def _input_line_count(self, width: Optional[int] = None) -> int:
        """Computes input line count using QTextLayout with the given wrap width (#097, #111)."""
        if not hasattr(self, "input_box"):
            return 1
        text = self.input_box.toPlainText()
        if not text:
            return 1
        w = width if width is not None else self.width()
        wrap_width = max(100.0, float(w - self._input_horizontal_margin()))
        font = self.input_box.font()
        total_lines = 0
        for block in text.split("\n"):
            if not block:
                total_lines += 1
                continue
            layout = QTextLayout(block, font)
            opt = QTextOption()
            opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            layout.setTextOption(opt)
            layout.beginLayout()
            block_lines = 0
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(wrap_width)
                block_lines += 1
            layout.endLayout()
            total_lines += max(1, block_lines)
        return max(1, total_lines)

    def live_bar_height(self) -> int:
        """Live bar height based on input lines (108 px base + 19 px per additional line, max 4 lines) (#097)."""
        if getattr(self, "presence", None) is not None and self.presence.state == STATE_DORMANT:
            return int(self.config.bar_height)
        lines = max(1, min(int(self.config.max_input_lines), self._input_line_count()))
        step = int(self.config.input_line_step)
        return int(self.config.bar_height) + (lines - 1) * step

    def _relayout_for_bar_change(self) -> None:
        """Relayouts bar and window height for dynamic bar height growth/shrink (Rule R4, R5, #097)."""
        if self._is_minimized_view or getattr(getattr(self, "presence", None), "state", None) == STATE_MINIMIZED:
            return
        if self._dragging or self._resize_edge is not None:
            return

        live_bar = self.live_bar_height()
        lines = max(1, min(int(self.config.max_input_lines), self._input_line_count()))
        step = int(self.config.input_line_step)
        live_input = 20 if live_bar == int(self.config.bar_height) else (20 + (lines - 1) * step)

        if hasattr(self, "input_box") and self.input_box.height() != live_input:
            self.input_box.setFixedHeight(live_input)
        if hasattr(self, "top_bar") and self.top_bar.height() != live_bar:
            self.top_bar.setFixedHeight(live_bar)

        if not hasattr(self, "presence"):
            return

        # 1. Dormant: always 108 px immediately, no animation (Q-R5)
        if self.presence.state == STATE_DORMANT:
            if self.roll_animation.state() != QPropertyAnimation.State.Stopped:
                self.roll_animation.stop()
            if self.height() != live_bar:
                self.resize(self.width(), live_bar)
            self.update()
            return

        # 2. Rolled up (clearing past roll, or rolled_up)
        if not self.presence.view.rolled_down:
            if self.roll_animation.state() == QPropertyAnimation.State.Running:
                self.roll_animation.setEndValue(live_bar)
            else:
                if self.height() != live_bar:
                    self.resize(self.width(), live_bar)
            self.update()
            return

        # 3. Rolled down
        top_center_x = self.x() + self.width() // 2
        top_center_y = self.y()
        monitor_rect = _monitor_rect_containing_point(
            top_center_x,
            top_center_y,
            screens=self._screens,
        )
        if monitor_rect is None:
            monitor_rect = monitor_rect_for_point(
                top_center_x,
                top_center_y,
                screens=self._screens,
            )
        margin = max(0, int(self.config.monitor_margin))
        sx, sy, sw, sh = monitor_rect
        box_bottom = sy + sh - margin
        max_available_h = box_bottom - self.y()

        desired_total_h = live_bar + self._panel_height
        target_h = desired_total_h
        min_panel_h = int(self.config.min_panel_height)

        if desired_total_h > max_available_h:
            available_panel = max_available_h - live_bar
            if available_panel < min_panel_h:
                # Move HUD up just enough so that panel stays at min_panel_h (160 px) (Rule R4)
                # NEVER write self.hud_state.x or self.hud_state.y when moving up
                needed_top = box_bottom - (live_bar + min_panel_h)
                box_top = sy + margin
                new_y = max(box_top, needed_top)
                if new_y != self.y():
                    self.move(self.x(), new_y)
                target_h = min(box_bottom - new_y, live_bar + min_panel_h)
            else:
                target_h = live_bar + available_panel

        if self.roll_animation.state() == QPropertyAnimation.State.Running:
            self.roll_animation.setEndValue(target_h)
        else:
            if self.height() != target_h:
                self.resize(self.width(), target_h)

        self.update()

    def resizeEvent(self, event: Optional[QResizeEvent]) -> None:  # noqa: N802
        super().resizeEvent(event)
        # Relayout only when width change changes line count / bar height (Decision 8)
        if hasattr(self, "top_bar") and self.live_bar_height() != self.top_bar.height():
            self._relayout_for_bar_change()

    def _effective_min_width(self) -> int:
        """The HUD's smallest width: `config.min_width` (420px) whether or not the target is shown (R8)."""
        return max(int(self.config.min_width), int(self._bar_min_width))

    def _get_roll_height(self) -> int:
        return int(self.height())

    def _set_roll_height(self, h: int) -> None:
        target_h = max(1, int(h))
        self.setGeometry(self.x(), self.y(), self.width(), target_h)
        if not self._rolled_down and target_h <= self.live_bar_height():
            self.reading_panel.setVisible(False)
        self.update()

    rollHeight = pyqtProperty(int, fget=_get_roll_height, fset=_set_roll_height)

    def _control_widgets(self) -> list[QWidget]:
        widgets: list[QWidget] = []
        for attr in (
            "target_chip",
            "keep_shown_button",
            "pin_button",
            "minimize_button",
            "close_button",
            "prompt_box",
            "input_box",
            "toolbar",
            "model_badge",
            "camera_button",
            "send_button",
        ):
            w = getattr(self, attr, None)
            if isinstance(w, QWidget):
                widgets.append(w)
        return widgets

    def _set_alphas(self, bar_alpha: float, panel_alpha: float, outline_alpha: float) -> None:
        b = max(0.0, min(1.0, float(bar_alpha)))
        p = max(0.0, min(1.0, float(panel_alpha)))
        o = max(0.0, min(1.0, float(outline_alpha)))
        if b == self._bar_alpha and p == self._panel_alpha and o == self._outline_alpha:
            return
        self._bar_alpha = b
        self._panel_alpha = p
        self._outline_alpha = o
        self.reading_panel.set_background_alpha(self._panel_alpha)
        if hasattr(self, "prompt_box"):
            self.prompt_box.update()
        self.update()

    def _on_fade_value_changed(self, value: Any) -> None:
        try:
            t = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        b0, p0, o0 = self._fade_start_alphas
        b1, p1, o1 = self._fade_target_alphas
        self._set_alphas(
            b0 + (b1 - b0) * t,
            p0 + (p1 - p0) * t,
            o0 + (o1 - o0) * t,
        )

    def _on_fade_finished(self) -> None:
        self._set_alphas(*self._fade_target_alphas)

    def _on_roll_finished(self) -> None:
        if not self._rolled_down and self.height() <= self.live_bar_height():
            self.reading_panel.setVisible(False)
        self.update()

    def _stop_animations(self) -> None:
        if self.fade_animation.state() != QVariantAnimation.State.Stopped:
            self.fade_animation.stop()
        if self.roll_animation.state() != QPropertyAnimation.State.Stopped:
            self.roll_animation.stop()

    def _cancel_interaction(self) -> None:
        self._dragging = False
        self._resize_edge = None
        self.unsetCursor()

    def _apply_presence_view(
        self,
        view: PresenceView,
        *,
        animate: bool = True,
        screens: Optional[Iterable[Any]] = None,
        clamp_monitor: bool = True,
    ) -> None:
        if view.state == STATE_MINIMIZED:
            roll_stopped = self.roll_animation.state() == QPropertyAnimation.State.Stopped
            self._stop_animations()
            self._cancel_interaction()
            if self._bar_min_width:
                self.setMinimumWidth(0)  # the icon is narrower than the bar
            if not self._is_minimized_view:
                if self.width() >= self._effective_min_width():
                    self._hud_width = int(self.width())

                self._pre_minimize_pos = (int(self.x()), int(self.y()))
                self._is_minimized_view = True
            self._rolled_down = False
            for ctrl in self._control_widgets():
                ctrl.setVisible(False)
            self.top_bar.setVisible(False)
            self.reading_panel.setVisible(False)
            self._fade_target_alphas = (0.0, 0.0, 0.0)
            self._set_alphas(0.0, 0.0, 0.0)
            icon_s = int(self.config.icon_size)
            if self.width() != icon_s or self.height() != icon_s:
                self.setGeometry(self.x(), self.y(), icon_s, icon_s)
            self.update()
            return

        was_minimized = self._is_minimized_view
        if was_minimized:
            self._is_minimized_view = False
            self.top_bar.setVisible(True)
        if self._bar_min_width:
            self.setMinimumWidth(self._effective_min_width())  # a width below it would overlap the bar

        for ctrl in self._control_widgets():
            # The target chip is shown only when the middle-man is available, whatever the view
            ctrl.setVisible(
                bool(view.controls_visible) and (ctrl is not self.target_chip or self.middleman_available)
            )

        target_alphas = (
            float(view.bar_alpha),
            float(view.panel_alpha),
            float(view.outline_alpha),
        )
        fade_ms = max(0, int(self.config.fade_duration_ms)) if animate else 0
        current_alphas = (self._bar_alpha, self._panel_alpha, self._outline_alpha)
        if was_minimized or fade_ms <= 0 or current_alphas == target_alphas:
            if self.fade_animation.state() != QVariantAnimation.State.Stopped:
                self.fade_animation.stop()
            self._fade_target_alphas = target_alphas
            self._set_alphas(*target_alphas)
        else:
            if self.fade_animation.state() != QVariantAnimation.State.Stopped:
                self.fade_animation.stop()
            self._fade_start_alphas = current_alphas
            self._fade_target_alphas = target_alphas
            self.fade_animation.setDuration(fade_ms)
            self.fade_animation.setStartValue(0.0)
            self.fade_animation.setEndValue(1.0)
            self.fade_animation.start()

        target_rolled_down = bool(view.rolled_down)
        roll_ms = max(0, int(self.config.roll_duration_ms)) if animate else 0
        if target_rolled_down != self._rolled_down or was_minimized:
            self._rolled_down = target_rolled_down
            if target_rolled_down:
                self.reading_panel.setVisible(True)
                target_w = self._hud_width if was_minimized else self.width()
                desired_h = self.live_bar_height() + int(self._panel_height)
                base_x, base_y = (
                    self._pre_minimize_pos
                    if (was_minimized and self._pre_minimize_pos is not None)
                    else (self.x(), self.y())
                )
                if clamp_monitor:
                    active_screens = screens if screens is not None else self._screens
                    center_x = base_x + target_w // 2
                    center_y = base_y + (desired_h if was_minimized else self.height()) // 2
                    screen_rect = monitor_rect_for_point(
                        center_x,
                        center_y,
                        screens=active_screens,
                    )
                    rx, ry, rw, rh = hud_rect(
                        (base_x, base_y, target_w, desired_h),
                        screen_rect,
                        self.config.monitor_margin,
                    )
                else:
                    rx, ry, rw, rh = base_x, base_y, target_w, desired_h

                if self.roll_animation.state() != QPropertyAnimation.State.Stopped:
                    self.roll_animation.stop()
                if was_minimized or roll_ms <= 0 or self.height() == rh:
                    self.setGeometry(rx, ry, rw, rh)
                else:
                    start_h = int(self.height())
                    self.setGeometry(rx, ry, rw, start_h)
                    self.roll_animation.setDuration(roll_ms)
                    self.roll_animation.setStartValue(start_h)
                    self.roll_animation.setEndValue(rh)
                    self.roll_animation.start()
            else:
                target_w = self._hud_width if was_minimized else self.width()
                target_h = self.live_bar_height()
                if self.roll_animation.state() != QPropertyAnimation.State.Stopped:
                    self.roll_animation.stop()
                if was_minimized or roll_ms <= 0 or self.height() == target_h:
                    self.setGeometry(self.x(), self.y(), target_w, target_h)
                    self.reading_panel.setVisible(False)
                else:
                    self.roll_animation.setDuration(roll_ms)
                    self.roll_animation.setStartValue(int(self.height()))
                    self.roll_animation.setEndValue(target_h)
                    self.roll_animation.start()

        self._relayout_for_bar_change()
        self.update()

    def _sync_presence_timer(self) -> None:
        """
        Runs the tick timer while the HUD is visible and either a presence countdown is
        pending (`needs_tick()`) or the pointer is believed inside (the pointer watch in
        `_on_presence_tick`); stops it otherwise. A minimized HUD has no pointer, so its
        timer stays stopped.
        """
        interval = max(1, int(self.config.tick_ms))
        if self.presence_timer.interval() != interval:
            self.presence_timer.setInterval(interval)
        if self.isVisible() and (self.presence.needs_tick() or self.presence.has_pointer):
            if not self.presence_timer.isActive():
                self.presence_timer.start(interval)
        else:
            if self.presence_timer.isActive():
                self.presence_timer.stop()

    def _drive_presence(self, action: Callable[[], bool]) -> bool:
        changed = bool(action())
        if changed:
            self._apply_presence_view(self.presence.view, animate=True)
        self._sync_presence_timer()
        return changed

    def _can_acquire_pointer(self) -> bool:
        """
        True when the HUD may start believing the pointer is inside: it is shown, not minimized,
        and not closing or hiding. `isVisible()` alone is not enough: Windows delivers
        `WM_ACTIVATE(WA_INACTIVE)` in the middle of `hide()`, while `isVisible()` is still True
        (`isHidden()` already is), and that would re-acquire the pointer `close_hud()` just reset.
        """
        return (
            not self._closing
            and self.isVisible()
            and not self.isHidden()
            and self.presence.state != STATE_MINIMIZED
        )

    def _sync_pointer(self) -> bool:
        """Synchronizes the presence machine's pointer state with the real Win32 cursor position.
        Drops stale pointers when the cursor has left without a Qt leaveEvent, and acquires
        the pointer when the cursor is inside (e.g. entered through transparent panel gaps
        during clearing without a Qt enterEvent, or summoned/restored under cursor).
        A closing, hiding or hidden HUD never acquires the pointer (`_can_acquire_pointer`);
        dropping one is always allowed. Suppressed during drag or resize.
        """
        if self._dragging or self._resize_edge is not None:
            return False
        if self.presence.state == STATE_MINIMIZED:
            return False
        if self._is_cursor_inside():
            if not self.presence.has_pointer and self._can_acquire_pointer():
                return self._drive_presence(self.presence.pointer_enter)
        elif self.presence.has_pointer:
            return self._drive_presence(self.presence.pointer_leave)
        return False

    def _drop_stale_pointer(self) -> bool:
        return self._sync_pointer()

    def _on_presence_tick(self) -> None:
        self._sync_pointer()
        self._drive_presence(self.presence.tick)

    # ---- Thread exchange tracking for answer_arrived ---------------------

    def _on_thread_exchange_added(self, exchange_id: str) -> None:
        ex = self.thread.get(exchange_id)
        if ex is not None:
            self._exchange_states[exchange_id] = ex.state

    def _on_thread_older_loaded(self, exchange_ids: list[str]) -> None:
        for ex_id in exchange_ids:
            ex = self.thread.get(ex_id)
            if ex is not None:
                self._exchange_states[ex_id] = ex.state

    def _on_thread_trimmed(self, dropped_ids: list[str]) -> None:
        for ex_id in dropped_ids:
            self._exchange_states.pop(ex_id, None)

    def _on_thread_exchange_updated(self, exchange_id: str) -> None:
        ex = self.thread.get(exchange_id)
        if ex is None:
            return
        prev_state = self._exchange_states.get(exchange_id)
        new_state = ex.state
        self._exchange_states[exchange_id] = new_state
        # A capsule exchange wakes it too once the middle-man has written into it (a [DEEPER]
        # hand-off, #063 MM9): its state goes answered -> running -> answered
        if (
            (ex.surface == "hud" or any(part.agent == "middleman" for part in ex.parts))
            and new_state in ("answered", "error")
            and prev_state != new_state
        ):
            if not self.isVisible() and self.presence.state != STATE_MINIMIZED:
                return
            self._drive_presence(self.presence.answer_arrived)

    # ---- Custom painting (Decision 2 & Decision 10) ----------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        if w <= 0.0 or h <= 0.0:
            painter.end()
            return

        if self.presence.state == STATE_MINIMIZED:
            icon_rect = QRectF(1.0, 1.0, max(1.0, w - 2.0), max(1.0, h - 2.0))
            painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_SURFACE_DEEP, 0.949)))
            painter.setPen(QPen(palette_qcolor(COLOR_LINE_STRONG), 1.2))
            painter.drawRoundedRect(icon_rect, float(RADIUS_MD), float(RADIUS_MD))

            # Reading icon: a few horizontal lines inside the rounded square
            line_pen = QPen(palette_qcolor(COLOR_TEXT_PRIMARY), 1.8)
            line_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(line_pen)
            left_x = int(round(w * 0.27))
            right_full = int(round(w * 0.73))
            right_short = int(round(w * 0.59))
            y1 = int(round(h * 0.34))
            y2 = int(round(h * 0.50))
            y3 = int(round(h * 0.66))
            painter.drawLine(left_x, y1, right_full, y1)
            painter.drawLine(left_x, y2, right_full, y2)
            painter.drawLine(left_x, y3, right_short, y3)

            if self.presence.unread:
                dot_r = 4.5
                dot_cx = w - 9.0
                dot_cy = 9.0
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(palette_qcolor(COLOR_ACCENT_BASE)))
                painter.drawEllipse(
                    QRectF(dot_cx - dot_r, dot_cy - dot_r, dot_r * 2.0, dot_r * 2.0)
                )
            painter.end()
            return

        radius = float(self.config.corner_radius)
        outer_rect = QRectF(0.5, 0.5, max(1.0, w - 1.0), max(1.0, h - 1.0))
        bar_h = min(h, float(self.live_bar_height()))
        has_panel = h > bar_h
        ratio = self.panel_ratio if has_panel else 0.0

        # The bar is its own shape. With the panel in use its bottom is square and its bottom
        # edge is the line under the bar; as the panel clears, its bottom corners round off
        # into the capsule it is when rolled up, so the roll has no visual jump.
        if has_panel:
            bar_bottom = bar_h - 0.5 * (1.0 - ratio)
            bar_bottom_radius = radius * (1.0 - ratio)
            bar_path = _rounded_path(
                outer_rect.left(),
                outer_rect.top(),
                outer_rect.right(),
                bar_bottom,
                radius,
                bar_bottom_radius,
            )
        else:
            bar_bottom = outer_rect.bottom()
            bar_bottom_radius = radius
            bar_path = QPainterPath()
            bar_path.addRoundedRect(outer_rect, radius, radius)

        if self._bar_alpha > 0.0 and bar_h > 0.0:
            # Never skip a non-zero bar_alpha (decision 2: dormant hit fill stays >= 1)
            bar_a = max(1, min(255, int(round(self._bar_alpha * 255.0))))
            painter.save()
            painter.setClipPath(bar_path)
            painter.fillRect(QRectF(0.0, 0.0, w, bar_h), _qcolor_with_alpha(COLOR_SURFACE_DEEP, bar_a / 255.0))
            painter.restore()

        if self._outline_alpha > 0.0:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # The panel's outline (its left, right and rounded bottom edges) fades with the
            # panel's background; it starts where the bar's straight sides end.
            panel_outline_a = min(
                255, int(round(0.32 * 255.0 * self._outline_alpha * ratio))
            )
            panel_top = bar_bottom - bar_bottom_radius
            if has_panel and panel_outline_a > 0 and outer_rect.bottom() > panel_top:
                panel_pen = QPen(_qcolor_with_alpha(COLOR_TEXT_PRIMARY, panel_outline_a / 255.0), float(BORDER_WIDTH_HAIRLINE))
                panel_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                painter.setPen(panel_pen)
                painter.drawPath(
                    _open_bottom_path(
                        outer_rect.left(),
                        panel_top,
                        outer_rect.right(),
                        outer_rect.bottom(),
                        min(radius, max(0.0, outer_rect.bottom() - bar_bottom)),
                    )
                )
            # The bar always keeps a complete outline, its bottom edge included
            outline_a = max(1, min(255, int(round(0.32 * 255.0 * self._outline_alpha))))
            painter.setPen(QPen(_qcolor_with_alpha(COLOR_TEXT_PRIMARY, outline_a / 255.0), float(BORDER_WIDTH_HAIRLINE)))
            painter.drawPath(bar_path)

        painter.end()

    # ---- Model badge & input state ---------------------------------------

    def _update_model_badge(self) -> None:
        if self._targets_middleman():
            engine_key = getattr(self.turns, "engine", "claude")
            model = getattr(self.turns, "model", None)
            effort = getattr(self.turns, "effort", None)
            self.model_badge.set_engine(engine_key, is_compact=False, model_name=model, effort=effort)
            self.model_badge.setToolTip(self._middleman_badge_tooltip())
            return
        engine_key = getattr(self.engine_pool, "active_engine_key", "claude")
        self.model_badge.set_engine(engine_key, is_compact=False)
        self.model_badge.setToolTip(self._frontline_badge_tooltip())

    def _frontline_badge_tooltip(self) -> str:
        engine_key = getattr(self.engine_pool, "active_engine_key", "claude")
        name, effort = engine_label(engine_key)
        full_name = f"{name} · {effort}" if effort else name
        return f"{full_name}\n{FRONTLINE_BADGE_TOOLTIP}"

    def _targets_middleman(self) -> bool:
        return self.target == "middleman" and self.turns is not None

    def _middleman_badge_tooltip(self) -> str:
        """"Middle-man · <model> · <effort>", plus why a click does nothing while it is answering."""
        parts = ["Middle-man"]
        model = getattr(self.turns, "model", None)
        effort = getattr(self.turns, "effort", None)
        if model:
            parts.append(str(model))
        if effort:
            parts.append(str(effort))
        tip = " · ".join(parts)
        if getattr(self.turns, "busy", False):
            return f"{tip}\n{MIDDLEMAN_BUSY_TOOLTIP}"
        return f"{tip}\nClick or press Tab to switch engine"""

    def _on_turns_state_changed(self) -> None:
        """The middle-man's engine, model, effort or busy state changed: refresh the badge."""
        self._update_model_badge()

    def set_target(self, target: str) -> None:
        """Chooses who answers the HUD's prompts: `"middleman"` or `"frontline"` (#063 MM3).
        Ignored for a name it doesn't know, for the middle-man when it isn't available, and when
        the target doesn't change. A change resets the camera toggle to the new target's default
        and updates the chip and the badge. It cancels nothing: turns already running go on."""
        norm = str(target or "").strip().lower()
        if norm not in TARGET_LABELS or norm == self.target:
            return
        if norm == "middleman" and not self.middleman_available:
            return
        self.target = norm
        self.target_chip.set_target(norm)
        self.input_box.setPlaceholderText(hud_placeholder(norm))
        self.camera_button.setChecked(screenshot_default("hud", self._screenshot_target()))
        self._update_model_badge()

    def toggle_target(self) -> None:
        """The chip's click: the other target."""
        self.set_target("frontline" if self.target == "middleman" else "middleman")

    def _on_text_changed(self, *args) -> None:
        raw_text = self.input_box.toPlainText() if hasattr(self.input_box, "toPlainText") else (args[0] if args else "")
        self.send_button.set_active(bool(raw_text.strip()))
        # Relayout only when text change changes line count / bar height (Decision 8)
        if hasattr(self, "top_bar") and self.live_bar_height() != self.top_bar.height():
            self._relayout_for_bar_change()

    def _on_control_button_pressed(self) -> None:
        self._has_focus = True

    def _on_close_button_pressed(self) -> None:
        self._has_focus = True

    def _on_pin_button_toggled(self, checked: bool) -> None:
        self.set_pinned(bool(checked))

    # ---- Pin & Minimize --------------------------------------------------

    def set_pinned(self, pinned: bool) -> None:
        """Sets the HUD's pinned state and persists `hud.json`."""
        target = bool(pinned)
        if self.pin_button.isChecked() != target:
            self.pin_button.blockSignals(True)
            self.pin_button.setChecked(target)
            self.pin_button.blockSignals(False)
        self.hud_state.pinned = target
        if target:
            self.hud_state.x = int(self.x())
            self.hud_state.y = int(self.y())
        else:
            self.hud_state.x = None
            self.hud_state.y = None
        save_hud_state(self.state_path, self.hud_state)

    def toggle_pin(self) -> bool:
        """Flips the HUD's pinned state and persists `hud.json`."""
        self.set_pinned(not self.hud_state.pinned)
        return bool(self.hud_state.pinned)

    def minimize_hud(self) -> None:
        """Minimizes the HUD into its `icon_size` square icon at the top-left corner."""
        had_focus = self._has_focus
        self._has_focus = False
        self._drive_presence(self.presence.minimize)
        if had_focus:
            tracker = get_focus_tracker()
            try:
                cur_fg = int(win32gui.GetForegroundWindow())
            except Exception:
                cur_fg = 0
            target = restore_target(
                cur_fg,
                self._own_hwnds(),
                tracker.last_external_hwnd or self.previous_hwnd,
                has_focus=had_focus,
            )
            if target:
                try:
                    win32gui.SetForegroundWindow(target)
                except Exception:
                    pass

    def _handle_artifact_open(self, exchange_id: str, artifact_id: str, version: int) -> None:
        self.minimize_hud()
        self.artifact_open_requested.emit(exchange_id, artifact_id, version)

    def _artifact_kind(self, exchange_id: str, artifact_id: str, version: int) -> str:
        if hasattr(self, "thread") and self.thread:
            ex = None
            if hasattr(self.thread, "get_exchange"):
                ex = self.thread.get_exchange(exchange_id)
            elif hasattr(self.thread, "_by_id"):
                ex = self.thread._by_id.get(exchange_id)
            elif hasattr(self.thread, "exchanges"):
                for e in self.thread.exchanges:
                    if getattr(e, "exchange_id", None) == exchange_id:
                        ex = e
                        break
            if ex and getattr(ex, "parts", None):
                for p in ex.parts:
                    if getattr(p, "kind", None) == "artifact" and isinstance(getattr(p, "data", None), dict):
                        art = p.data.get("artifact")
                        if isinstance(art, dict):
                            aid = str(art.get("artifact_id") or art.get("id") or "")
                            v = art.get("version", 1)
                            if aid == artifact_id and int(v) == int(version):
                                k = str(art.get("kind") or "")
                                if k == "figure":
                                    return "figure"
                                pth = str(art.get("path") or "")
                                if pth.lower().endswith(".png"):
                                    return "figure"
                                return "document"
        return "document"

    def _handle_artifact_save_as(
        self,
        exchange_id: str,
        artifact_id: str,
        version: int,
        title: str,
        kind: Optional[str] = None,
    ) -> None:
        self.minimize_hud()
        if kind is None:
            kind = self._artifact_kind(exchange_id, artifact_id, version)
        slug = build_slug(title)
        if kind == "figure":
            suggested_name = f"{slug}.png" if slug else "figure.png"
            doc_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation) or ""
            default_path = os.path.join(doc_dir, suggested_name) if doc_dir else suggested_name
            chosen_path, _ = QFileDialog.getSaveFileName(
                self,
                "Save Figure",
                default_path,
                "PNG image (*.png);;All Files (*.*)",
            )
        else:
            suggested_name = f"{slug}.md" if slug else "document.md"
            doc_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation) or ""
            default_path = os.path.join(doc_dir, suggested_name) if doc_dir else suggested_name
            chosen_path, _ = QFileDialog.getSaveFileName(
                self,
                "Save Document",
                default_path,
                "Markdown Files (*.md);;All Files (*.*)",
            )
        if chosen_path:
            self.artifact_save_as_requested.emit(exchange_id, artifact_id, version, chosen_path)

    def restore_hud(self) -> None:
        """Restores the HUD from its minimized icon, rolls down the old geometry, and focuses the input."""
        own = self._own_hwnds()
        try:
            fg = int(win32gui.GetForegroundWindow())
        except Exception:
            fg = 0
        if fg and fg not in own:
            self.previous_hwnd = fg
            get_focus_tracker().on_foreground_changed(fg)

        # A close that never hid the window leaves no showEvent to clear this
        self._closing = False
        self._drive_presence(self.presence.restore)
        self.raise_()
        self.activateWindow()
        self.input_box.setFocus()
        self._has_focus = True
        self._restack()
        self._sync_pointer()

    # ---- Window handles & focus ------------------------------------------

    def _own_hwnds(self) -> set[int]:
        hwnds: set[int] = set()
        for widget in (
            self,
            self.prompt_bar,
            getattr(self.prompt_bar, "response_card", None),
            self.overlay,
        ):
            if widget is not None and hasattr(widget, "winId"):
                try:
                    if hasattr(widget, "testAttribute") and not widget.testAttribute(
                        Qt.WidgetAttribute.WA_WState_Created
                    ):
                        continue
                    h = int(widget.winId())
                    if h:
                        hwnds.add(h)
                except Exception:
                    pass
        return hwnds

    def _restore_focus(self) -> None:
        had_focus = self._has_focus
        self._has_focus = False
        self._sync_pointer()
        self._drive_presence(self.presence.focus_out)
        tracker = get_focus_tracker()
        try:
            cur_fg = int(win32gui.GetForegroundWindow())
        except Exception:
            cur_fg = 0
        target = restore_target(
            cur_fg,
            self._own_hwnds(),
            tracker.last_external_hwnd or self.previous_hwnd,
            has_focus=had_focus,
        )
        if target:
            try:
                win32gui.SetForegroundWindow(target)
            except Exception:
                pass

    def _restack(self) -> None:
        if self.stack is not None:
            try:
                self.stack.restack()
            except Exception:
                pass

    # ---- Lifecycle & summon ----------------------------------------------

    def showEvent(self, event) -> None:  # noqa: N802
        self._closing = False
        super().showEvent(event)
        try:
            exclude_from_screen_capture(int(self.winId()))
        except Exception:
            pass
        self._sync_presence_timer()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._sync_presence_timer()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closing = True
        self._stop_animations()
        self._cancel_interaction()
        if self.presence_timer.isActive():
            self.presence_timer.stop()
        if hasattr(self, "reading_panel") and hasattr(self.reading_panel, "status_timer"):
            if self.reading_panel.status_timer.isActive():
                self.reading_panel.status_timer.stop()
        self.presence.reset()
        super().closeEvent(event)
        if not event.isAccepted():
            # The close was refused, so no hide (and no showEvent) follows: the HUD stays
            # visible and must be able to acquire the pointer again
            self._closing = False


    def summon(
        self,
        text: str = "",
        previous_hwnd: Optional[int] = None,
        screens: Optional[Iterable[Any]] = None,
    ) -> None:
        """
        Summons the HUD:
        - Records `previous_hwnd` when given or from `GetForegroundWindow()` (ignoring Shadow
          Cursor's own HWNDs).
        - Calls `presence.restore()` when minimized, else `presence.focus_in()`, and applies the
          rolled-down view at full opacity before `show()`.
        - Places at the saved pinned position (or on the monitor under the cursor when unpinned
          or when the pinned monitor is gone) on first summon, and keeps its position on its
          current monitor thereafter (clamped via `hud_rect` for the rolled-down size).
        - Refreshes the model badge, replaces input text only when `text` is non-empty, and calls
          `show()`, `raise_()`, `activateWindow()`, `input_box.setFocus()`, `stack.restack()`.
        """
        # A close that never hid the window (a `closeEvent` with no hide after it) leaves no
        # showEvent to clear this: `show()` on a visible window sends none
        self._closing = False
        own = self._own_hwnds()
        if previous_hwnd is not None:
            if previous_hwnd and int(previous_hwnd) not in own:
                self.previous_hwnd = int(previous_hwnd)
                get_focus_tracker().on_foreground_changed(self.previous_hwnd)
        else:
            try:
                fg = int(win32gui.GetForegroundWindow())
            except Exception:
                fg = 0
            if fg and fg not in own:
                self.previous_hwnd = fg
                get_focus_tracker().on_foreground_changed(fg)

        was_minimized = self.presence.state == STATE_MINIMIZED or self._is_minimized_view
        if self.presence.state == STATE_MINIMIZED:
            self.presence.restore()
        else:
            self.presence.focus_in()

        self._cancel_interaction()
        if was_minimized:
            self._is_minimized_view = False
            self.top_bar.setVisible(True)

        active_screens = screens if screens is not None else self._screens
        if text:
            self.input_box.setText(text)
            self.input_box.setCursorPosition(len(text))
        self.send_button.set_active(bool(self.input_box.text().strip()))

        live_bar_h = self.live_bar_height()

        if not self._placed:
            try:
                cur_x, cur_y = win32gui.GetCursorPos()
            except Exception:
                cur_x, cur_y = 0, 0
            w = self._hud_width
            h = live_bar_h + self._panel_height
            if (
                self.hud_state.pinned
                and self.hud_state.x is not None
                and self.hud_state.y is not None
            ):
                saved_x = int(self.hud_state.x)
                saved_y = int(self.hud_state.y)
                saved_cx = saved_x + w // 2
                saved_cy = saved_y + h // 2
                screen_rect = _monitor_rect_containing_point(
                    saved_cx,
                    saved_cy,
                    screens=active_screens,
                )
                if screen_rect is None:
                    screen_rect = monitor_rect_for_point(
                        cur_x,
                        cur_y,
                        screens=active_screens,
                    )
                rx, ry, rw, rh = hud_rect(
                    (saved_x, saved_y, w, h),
                    screen_rect,
                    self.config.monitor_margin,
                )
            else:
                screen_rect = monitor_rect_for_point(
                    cur_x,
                    cur_y,
                    screens=active_screens,
                )
                sx, sy, sw, sh = screen_rect
                cx = sx + (sw - w) // 2
                cy = sy + int(sh * self.config.top_fraction)
                rx, ry, rw, rh = hud_rect(
                    (cx, cy, w, h),
                    screen_rect,
                    self.config.monitor_margin,
                )
            self._placed = True
        else:
            w = self._hud_width if was_minimized else self.width()
            previous_live_bar_h = self.top_bar.height()
            rolled_down_h = (
                live_bar_h + (self.height() - previous_live_bar_h)
                if (
                    not was_minimized
                    and self._rolled_down
                    and self.roll_animation.state() == QPropertyAnimation.State.Stopped
                    and self.height() > previous_live_bar_h
                )
                else (live_bar_h + self._panel_height)
            )
            base_x, base_y = (
                self._pre_minimize_pos
                if (was_minimized and self._pre_minimize_pos is not None)
                else (self.x(), self.y())
            )
            center_x = base_x + w // 2
            center_y = base_y + (rolled_down_h if was_minimized else self.height()) // 2
            screen_rect = monitor_rect_for_point(center_x, center_y, screens=active_screens)
            rx, ry, rw, rh = hud_rect(
                (base_x, base_y, w, rolled_down_h),
                screen_rect,
                self.config.monitor_margin,
            )
        if self.roll_animation.state() != QPropertyAnimation.State.Stopped:
            self.roll_animation.stop()
        self._rolled_down = True
        self.reading_panel.setVisible(True)
        self.setGeometry(rx, ry, rw, rh)
        self._hud_width = rw
        self._apply_presence_view(
            self.presence.view,
            animate=False,
            screens=active_screens,
            clamp_monitor=False,
        )
        self._sync_presence_timer()

        self._update_model_badge()

        self.show()
        self._relayout_for_bar_change()
        self.raise_()
        self.activateWindow()
        self.input_box.setFocus()
        self._has_focus = True
        self._restack()
        self._sync_pointer()

    # ---- Actions & shortcuts ---------------------------------------------

    def _screenshot_target(self) -> str:
        return self.target

    def toggle_screenshot(self) -> bool:
        """Flips the screenshot toggle for the next HUD prompt (#062 H4)."""
        self.camera_button.setChecked(not self.camera_button.isChecked())
        return self.camera_button.isChecked()

    def submit(self) -> bool:
        """
        Submits the HUD prompt as a `surface="hud"` turn, keeps the HUD visible,
        and restores focus to `self.previous_hwnd`.
        """
        prompt = self.input_box.text().strip()
        if not prompt:
            return False

        if self._targets_middleman():
            return self._submit_to_middleman(prompt)

        self.input_box.clear()
        with_screenshot = self.camera_button.isChecked()
        self.camera_button.setChecked(screenshot_default("hud", self._screenshot_target()))
        engine = self.engine_pool.active_engine_key

        if self.overlay is not None:
            self.overlay.set_cursor_state("thinking", elapsed=0.0)

        capture = capture_for_engine(engine) if with_screenshot else None
        context = TurnContext(prompt=prompt, capture=capture, surface="hud")
        self.thread.add_prompt(context, engine, target=self.target)
        self.engine_pool.send_prompt(context)

        self._restore_focus()
        return True

    submit_prompt = submit

    def _submit_to_middleman(self, prompt: str) -> bool:
        """The middle-man's half of `submit()` (#063 MM3): the same steps as the frontline's,
        ending in the turn controller instead of the engine pool. The controller puts the prompt
        on the timeline, moves the overlay's cursor and hands the turn to the host, so none of
        the frontline's code runs for it."""
        self.input_box.clear()
        with_screenshot = self.camera_button.isChecked()
        self.camera_button.setChecked(screenshot_default("hud", self._screenshot_target()))
        capture = capture_for_engine(self.turns.engine) if with_screenshot else None
        self.turns.submit(prompt, capture)
        self._restore_focus()
        return True

    def on_escape(self) -> None:
        """Esc restores focus to `previous_hwnd` and keeps the HUD visible."""
        self._restore_focus()

    def close_hud(self) -> None:
        """Hides the HUD, stops the tick timer and any running animation, and restores focus if focused."""
        had_focus = self._has_focus
        self._has_focus = False
        # Until the next showEvent (or summon / restore): the WM_ACTIVATE(WA_INACTIVE) that
        # Windows sends while the window hides must not re-acquire the pointer after the reset
        # below, and an active one must not wake the hidden HUD
        self._closing = True
        self._cancel_interaction()
        self._stop_animations()
        self.presence.reset()
        self._apply_presence_view(self.presence.view, animate=False, clamp_monitor=False)
        self.hide()
        self._sync_presence_timer()
        if had_focus:
            tracker = get_focus_tracker()
            try:
                cur_fg = int(win32gui.GetForegroundWindow())
            except Exception:
                cur_fg = 0
            target = restore_target(
                cur_fg,
                self._own_hwnds(),
                tracker.last_external_hwnd or self.previous_hwnd,
                has_focus=had_focus,
            )
            if target:
                try:
                    win32gui.SetForegroundWindow(target)
                except Exception:
                    pass

    def cycle_model(self) -> None:
        if self._targets_middleman():
            # A switch ends the middle-man's session, so it waits for the turns to end; the
            # badge's tooltip says so
            if not self.turns.busy:
                self.turns.switch_engine()
            self._update_model_badge()
            return
        if self.prompt_bar is not None and hasattr(self.prompt_bar, "cycle_model"):
            self.prompt_bar.cycle_model()
        else:
            self.engine_pool.toggle_engine()
        self._update_model_badge()

    def cancel_prompts(self) -> None:
        if self._targets_middleman():
            self.turns.cancel()
            return
        if self.prompt_bar is not None and hasattr(self.prompt_bar, "cancel_prompts"):
            self.prompt_bar.cancel_prompts()
            return
        self.engine_pool.cancel_active()
        if self.overlay is not None and not (self.turns is not None and getattr(self.turns, "busy", False)):
            self.overlay.set_cursor_state("idle")

    def hand_off_prompt(self) -> bool:
        """Alt+F1 hands the HUD prompt to the orchestrator with the card placed under the HUD."""
        prompt = self.input_box.text().strip()
        if not prompt or self.prompt_bar is None:
            return False
        with_screenshot = self.camera_button.isChecked()
        sent = bool(
            self.prompt_bar.hand_off_text(
                prompt,
                self.geometry(),
                with_screenshot=with_screenshot,
            )
        )
        if sent:
            self.camera_button.setChecked(screenshot_default("hud", self._screenshot_target()))
            self.input_box.clear()
        self._restore_focus()
        return sent

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        mods = event.modifiers()
        if is_submit_key(key, mods):
            self.submit()
            event.accept()
            return
        if key == Qt.Key.Key_Tab:
            self.cycle_model()
            event.accept()
            return
        if is_hand_off_key(key, mods):
            self.hand_off_prompt()
            event.accept()
            return
        if is_screenshot_toggle_key(key, mods):
            self.toggle_screenshot()
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            if mods & Qt.KeyboardModifier.ShiftModifier:
                self.cancel_prompts()
            else:
                self.on_escape()
            event.accept()
            return
        super().keyPressEvent(event)

    # ---- Drag & Resize helpers -------------------------------------------

    def _is_point_on_control(self, pos: QPoint) -> bool:
        """True when `pos` (in `HudWindow` coordinates) lies inside a visible top-bar control."""
        if self.container.layout() is not None:
            self.container.layout().activate()
        if self.top_bar.layout() is not None:
            self.top_bar.layout().activate()
        for ctrl in self._control_widgets():
            if ctrl.isHidden():
                continue
            top_left = ctrl.mapTo(self, QPoint(0, 0))
            if QRect(top_left, ctrl.size()).contains(pos):
                return True
        child = self.childAt(pos)
        while child is not None and child is not self:
            if child in self._control_widgets():
                return True
            child = child.parentWidget()
        return False

    def _resize_hit_edge(self, pos: QPoint) -> Optional[str]:
        """
        Returns the panel edge/corner (`"left"`, `"right"`, `"bottom"`, `"bottom_left"`,
        `"bottom_right"`) within `config.resize_margin` of `pos`, or `None` when rolled up,
        minimized, or outside the panel's edge grab band.
        """
        if (
            self.presence.state == STATE_MINIMIZED
            or not self._rolled_down
            or self.reading_panel.isHidden()
        ):
            return None
        w = int(self.width())
        h = int(self.height())
        bar_h = self.live_bar_height()
        m = max(1, int(self.config.resize_margin))
        x = int(pos.x())
        y = int(pos.y())
        if x < 0 or x > w or y < bar_h or y > h:
            return None
        on_left = x < m
        on_right = x >= w - m
        on_bottom = y >= h - m
        if on_left and on_bottom:
            return "bottom_left"
        if on_right and on_bottom:
            return "bottom_right"
        if on_left:
            return "left"
        if on_right:
            return "right"
        if on_bottom:
            return "bottom"
        return None

    _hit_resize_edge = _resize_hit_edge

    def _update_hover_cursor(self, pos: QPoint) -> None:
        edge = self._resize_hit_edge(pos)
        if edge is not None and edge in _RESIZE_CURSORS:
            self.setCursor(_RESIZE_CURSORS[edge])
        else:
            self.unsetCursor()

    @staticmethod
    def _delta_from_points(
        start_local: QPoint,
        start_global: QPoint,
        cur_local: QPoint,
        cur_global: QPoint,
    ) -> tuple[int, int]:
        dx = int(cur_global.x() - start_global.x())
        dy = int(cur_global.y() - start_global.y())
        if dx == 0 and dy == 0 and cur_local != start_local:
            dx = int(cur_local.x() - start_local.x())
            dy = int(cur_local.y() - start_local.y())
        return dx, dy

    @staticmethod
    def _mouse_delta(
        start_local: QPoint,
        start_global: QPoint,
        event,
    ) -> tuple[int, int]:
        return HudWindow._delta_from_points(
            start_local,
            start_global,
            event.position().toPoint(),
            event.globalPosition().toPoint(),
        )

    def _apply_resize_delta(self, dx: int, dy: int) -> None:
        edge = self._resize_edge
        if not edge:
            return
        x0, y0, w0, h0 = self._resize_start_rect
        live_bar_h = self.live_bar_height()
        min_w = self._effective_min_width()
        min_h = live_bar_h + int(self.config.min_panel_height)

        center_x = x0 + w0 // 2
        center_y = y0 + h0 // 2
        screen_rect = monitor_rect_for_point(center_x, center_y, screens=self._screens)
        sx, sy, sw, sh = screen_rect
        m = max(0, int(self.config.monitor_margin))
        box_left = sx + m
        box_right = max(box_left + 1, sx + sw - m)
        box_top = sy + m
        box_bottom = max(box_top + 1, sy + sh - m)

        new_x, new_y, new_w, new_h = x0, y0, w0, h0
        if "right" in edge:
            max_right_w = max(min_w, box_right - x0)
            new_w = max(min_w, min(w0 + dx, max_right_w))
        elif "left" in edge:
            right0 = x0 + w0
            max_left_w = max(min_w, right0 - box_left)
            new_w = max(min_w, min(w0 - dx, max_left_w))
            new_x = right0 - new_w

        if "bottom" in edge:
            max_bottom_h = max(min_h, box_bottom - y0)
            new_h = max(min_h, min(h0 + dy, max_bottom_h))

        rx, ry, rw, rh = hud_rect(
            (new_x, new_y, new_w, new_h),
            screen_rect,
            self.config.monitor_margin,
        )
        rw = max(min_w, rw)
        rh = max(min_h, rh)
        self.setGeometry(rx, ry, rw, rh)
        if "right" in edge or "left" in edge:
            self._hud_width = int(rw)
        if "bottom" in edge:
            self._panel_height = max(
                int(self.config.min_panel_height),
                int(rh) - live_bar_h,
            )

    # ---- Win32 activation & mouse/hover/wheel ----------------------------

    def _cursor_pos(self) -> tuple[int, int]:
        return _cursor_pos()

    def _is_cursor_inside(self) -> bool:
        cx, cy = self._cursor_pos()
        return self.frameGeometry().contains(QPoint(int(cx), int(cy)))

    def nativeEvent(self, eventType, message):  # noqa: N802, N803
        try:
            addr = int(message)
            if addr:
                msg = ctypes.wintypes.MSG.from_address(addr)
                if msg.message == WM_ACTIVATE:
                    wparam = int(msg.wParam)
                    active = (wparam & 0xFFFF) != WA_INACTIVE
                    # A closing or hidden HUD takes no focus from an activation message:
                    # `summon()` and `restore_hud()` give it focus themselves
                    wakes = active and not (self._closing or self.isHidden())
                    if wakes or not active:
                        self._has_focus = active
                    self.previous_hwnd = previous_window_on_activate(
                        wparam,
                        int(msg.lParam),
                        self._own_hwnds(),
                        self.previous_hwnd,
                    )
                    if wakes:
                        self._drive_presence(self.presence.focus_in)
                    elif not active:
                        # Focus went to another app: without this check a stale pointer
                        # would stop focus_out from starting the decay.
                        self._sync_pointer()
                        self._drive_presence(self.presence.focus_out)
        except Exception:
            pass
        return False, 0

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        if not self._can_acquire_pointer():
            return
        self._drive_presence(self.presence.pointer_enter)

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        if not self._dragging and self._resize_edge is None:
            self.unsetCursor()
        if self._is_cursor_inside():
            return
        self._drive_presence(self.presence.pointer_leave)

    def _handle_mouse_press(
        self,
        local_pos: QPoint,
        global_pos: QPoint,
        button: Qt.MouseButton,
    ) -> bool:
        if button != Qt.MouseButton.LeftButton:
            return False
        if self.presence.state == STATE_MINIMIZED:
            self.restore_hud()
            return True

        edge = self._resize_hit_edge(local_pos)
        if edge is not None:
            self._resize_edge = edge
            self._resize_start_local = local_pos
            self._resize_start_global = global_pos
            self._resize_start_rect = (
                int(self.x()),
                int(self.y()),
                int(self.width()),
                int(self.height()),
            )
            if edge in _RESIZE_CURSORS:
                self.setCursor(_RESIZE_CURSORS[edge])
            return True

        if (
            0 <= local_pos.y() < self.live_bar_height()
            and not self._is_point_on_control(local_pos)
        ):
            self._dragging = True
            self._drag_start_local = local_pos
            self._drag_start_global = global_pos
            self._drag_start_window_pos = QPoint(int(self.x()), int(self.y()))
            return True

        return False

    def _handle_mouse_move(self, local_pos: QPoint, global_pos: QPoint) -> bool:
        if self._resize_edge is not None:
            dx, dy = self._delta_from_points(
                self._resize_start_local,
                self._resize_start_global,
                local_pos,
                global_pos,
            )
            self._apply_resize_delta(dx, dy)
            return True

        if self._dragging:
            dx, dy = self._delta_from_points(
                self._drag_start_local,
                self._drag_start_global,
                local_pos,
                global_pos,
            )
            self.move(
                self._drag_start_window_pos.x() + dx,
                self._drag_start_window_pos.y() + dy,
            )
            return True

        self._update_hover_cursor(local_pos)
        return False

    def _handle_mouse_release(
        self,
        local_pos: QPoint,
        global_pos: QPoint,
        button: Qt.MouseButton,
    ) -> bool:
        if button != Qt.MouseButton.LeftButton:
            return False
        if self._resize_edge is not None:
            edge = self._resize_edge
            dx, dy = self._delta_from_points(
                self._resize_start_local,
                self._resize_start_global,
                local_pos,
                global_pos,
            )
            if dx != 0 or dy != 0:
                self._apply_resize_delta(dx, dy)
            self._resize_edge = None
            self._placed = True
            self.hud_state.width = int(self._hud_width)
            if "bottom" in edge:
                self.hud_state.panel_height = int(self._panel_height)
            if self.hud_state.pinned:
                self.hud_state.x = int(self.x())
                self.hud_state.y = int(self.y())
            save_hud_state(self.state_path, self.hud_state)
            self._update_hover_cursor(local_pos)
            self._relayout_for_bar_change()
            return True

        if self._dragging:
            self._dragging = False
            center_x = self.x() + self.width() // 2
            center_y = self.y() + self.height() // 2
            screen_rect = monitor_rect_for_point(
                center_x,
                center_y,
                screens=self._screens,
            )
            rx, ry, rw, rh = hud_rect(
                (self.x(), self.y(), self.width(), self.height()),
                screen_rect,
                self.config.monitor_margin,
            )
            self.setGeometry(rx, ry, rw, rh)
            self._placed = True
            if self.hud_state.pinned:
                self.hud_state.x = int(self.x())
                self.hud_state.y = int(self.y())
                save_hud_state(self.state_path, self.hud_state)
            self._relayout_for_bar_change()
            return True

        return False

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if isinstance(watched, QWidget) and isinstance(event, QMouseEvent):
            etype = event.type()
            local_pos = watched.mapTo(self, event.position().toPoint())
            global_pos = event.globalPosition().toPoint()
            if etype == QEvent.Type.MouseButtonPress:
                if self._handle_mouse_press(local_pos, global_pos, event.button()):
                    event.accept()
                    return True
            elif etype == QEvent.Type.MouseMove:
                if self._handle_mouse_move(local_pos, global_pos):
                    event.accept()
                    return True
            elif etype == QEvent.Type.MouseButtonRelease:
                if self._handle_mouse_release(local_pos, global_pos, event.button()):
                    event.accept()
                    return True
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        local_pos = event.position().toPoint()
        global_pos = event.globalPosition().toPoint()
        if self._handle_mouse_press(local_pos, global_pos, event.button()):
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        local_pos = event.position().toPoint()
        global_pos = event.globalPosition().toPoint()
        if self._handle_mouse_move(local_pos, global_pos):
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        local_pos = event.position().toPoint()
        global_pos = event.globalPosition().toPoint()
        if self._handle_mouse_release(local_pos, global_pos, event.button()):
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        super().wheelEvent(event)



