"""
PyQt6 Floating Prompt Bar for Shadow Cursor.
Provides an on-demand OS copilot bar summoned via Ctrl + Alt + Space,
featuring Tab model cycling (AGY Gemini 3.8 Flash vs Claude Sonnet),
Ctrl + Space submit, seamless focus restoration, and a floating response card.
Alt + F1 hands the prompt and a capture to the orchestrator instead (#038 O6; it was
Ctrl + Shift + Space until the live check found Hermes Desktop owns that hotkey).
"""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import html
from dataclasses import replace
import queue
import win32gui
import win32con
import ctypes
import ctypes.wintypes
from typing import Optional, Any, Callable

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QPoint, QRectF, QPropertyAnimation, QEvent
from PyQt6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QPlainTextEdit, QLabel,
    QPushButton, QApplication, QScrollArea, QFrame, QSizePolicy
)
from PyQt6.QtGui import (
    QColor, QFont, QKeyEvent, QPainter, QPainterPath, QPen, QBrush,
    QFocusEvent, QFontMetrics, QMouseEvent, QTextLayout, QTextOption, QTextCursor
)

from src.chat_widget import MathTextView
from src.cli_session import EnginePool, TurnContext
from src.config import (
    ENGINE_CONFIG, ANIMATION_CONFIG, HISTORY_CONFIG, VISUAL_CONFIG,
    CAPSULE_CONFIG, HUD_CONFIG, ORCHESTRATION_CONFIG, MIDDLEMAN_CONFIG
)
from src.theme import (
    BORDER_WIDTH_FOCUS,
    BORDER_WIDTH_HAIRLINE,
    COLOR_ACCENT_BASE,
    COLOR_ACCENT_LINE_MID,
    COLOR_ACCENT_PRESSED,
    COLOR_ACCENT_STRONG,
    COLOR_ACCENT_TINT,
    COLOR_ACCENT_TINT_STRONG,
    COLOR_ACCENT_WASH,
    COLOR_FILL_HOVER,
    COLOR_FILL_PRESSED,
    COLOR_FOCUS_RING,
    COLOR_LINE_DEFAULT,
    COLOR_SELECTION,
    COLOR_STATUS_SUCCESS_BASE,
    COLOR_STATUS_SUCCESS_LINE,
    COLOR_STATUS_SUCCESS_TINT,
    COLOR_STATUS_WARNING_BASE,
    COLOR_STATUS_WARNING_LINE,
    COLOR_STATUS_WARNING_TINT,
    COLOR_SURFACE_GLASS,
    COLOR_TEXT_MUTED,
    COLOR_TEXT_PRIMARY,
    COLOR_TEXT_QUIET,
    COLOR_TEXT_STRONG,
    COLOR_TEXT_TERTIARY,
    COMPONENT_INPUT_BORDER,
    COMPONENT_INPUT_BORDER_FOCUS,
    COMPONENT_SCROLLBAR_HANDLE,
    COMPONENT_SCROLLBAR_HANDLE_HOVER,
    COMPONENT_SCROLLBAR_WIDTH,
    FONT_FAMILY_UI,
    FONT_SIZE_MD,
    FONT_SIZE_SM,
    FONT_SIZE_XL,
    FONT_WEIGHT_STRONG,
    OPACITY_BUBBLE,
    OPACITY_DISABLED,
    OPACITY_GLASS,
    RADIUS_LG,
    RADIUS_MD,
    RADIUS_XS,
    SPACE_10,
    SPACE_12,
    SPACE_2,
    SPACE_4,
    SPACE_6,
    SPACE_8,
)

_UI_FONT_CSS = ", ".join(f"'{f}'" for f in FONT_FAMILY_UI)

_RGBA_RE = re.compile(
    r"^rgba\s*\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*([0-9]*\.?[0-9]+)\s*\)$",
    re.IGNORECASE,
)


def palette_qcolor(value: str) -> QColor:
    """Accepts #rrggbb, #aarrggbb, named colours through QColor, and rgba(r, g, b, a) with a in 0..1."""
    s = value.strip()
    m = _RGBA_RE.match(s)
    if m:
        r, g, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
        a_val = float(m.group(4))
        if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255 and 0.0 <= a_val <= 1.0):
            raise ValueError(f"Out of range rgba: {value!r}")
        return QColor(r, g, b, round(a_val * 255))
    if s.lower().startswith("rgba("):
        raise ValueError(f"Malformed rgba: {value!r}")
    qc = QColor(s)
    if not qc.isValid():
        raise ValueError(f"Invalid color value: {value!r}")
    return qc


def _with_alpha(color_css: str, scale: float) -> str:
    """Return an `rgba(r, g, b, a)` CSS string with `color_css`'s alpha scaled by `scale`."""
    qc = palette_qcolor(color_css)
    a = max(0.0, min(1.0, (qc.alpha() / 255.0) * scale))
    return f"rgba({qc.red()}, {qc.green()}, {qc.blue()}, {a:.3f})"
from src.conversation import Conversations, Part
from src.exchange_parts import draw_camera_glyph, format_duration, format_part_header, ExchangeHeader, make_part_meta_label
from src.focus_tracker import get_focus_tracker, restore_target
from src.capsule_presence import (
    CapsulePresence,
    STATE_FADING,
    STATE_GONE,
    STATE_HELD,
    STATE_SHOWN,
)
from src.capsule_physics import (
    CapsuleLeashState, compute_summon_anchor, compute_target_anchor, update_leash_position
)
from src.overlay.drawing.commands import put_owned
from src.overlay.drawing.model import Owner
from src.orchestration.orchestrator import (
    HANDOFF_UNAVAILABLE,
    describe_hand_off,
    orchestrator_status_text,
)
from src.pointing import ScreenCapture, build_overlay_commands, coordinate_grid_for, parse_reply_tags
from src.screen_capture import capture_cursor_monitor_to_file
from src.transcript import (OUTCOME_ANSWERED, OUTCOME_CANCELLED, OUTCOME_ERROR,
                            TranscriptRecorder, TurnRecord)
from src.win32_window import apply_stacking, get_virtual_screen_geometry, exclude_from_screen_capture
from src.zorder import WindowStack

def engine_header(name: str) -> tuple[str, str]:
    """Return (header, header_color) for an engine name, read live from ENGINE_CONFIG."""
    if name == "agy":
        return (f"✦ AGY ({ENGINE_CONFIG.agy_model})", COLOR_STATUS_SUCCESS_BASE)
    if name == "claude":
        return (f"✹ Claude ({ENGINE_CONFIG.claude_model}, {ENGINE_CONFIG.claude_effort} effort)", COLOR_STATUS_WARNING_BASE)
    if name == "hermes":
        effort_suffix = f", {ENGINE_CONFIG.hermes_effort} reasoning" if ENGINE_CONFIG.hermes_effort else ""
        return (f"☿ Hermes ({ENGINE_CONFIG.hermes_model}{effort_suffix})", COLOR_STATUS_SUCCESS_BASE)
    if name == "pi":
        return (f"Pi · {ENGINE_CONFIG.pi_model}", COLOR_ACCENT_BASE)
    if name == "orchestrator":
        return ("⇪ Orchestrator", COLOR_ACCENT_BASE)
    if name == "middleman":
        return ("Middle-man", COLOR_ACCENT_BASE)
    return (f"✹ Claude ({ENGINE_CONFIG.claude_model}, {ENGINE_CONFIG.claude_effort} effort)", COLOR_STATUS_WARNING_BASE)

# [DEEPER] (#063 MM9, decisions 9 and 10): what the capsule's response card and the HUD's short part
# say when the frontline's answer has a longer one behind it.
DEEPER_CARD_COMING = "A longer answer is coming in the HUD. Click to open it."
DEEPER_CARD_AVAILABLE = "A longer answer is available. Click to get it in the HUD."
DEEPER_HUD_NOTE = "A longer answer is available: switch the target to the middle-man and ask again."


class ResponseCard(QWidget):
    """
    Sleek translucent glass card appearing beneath the prompt bar
    to display the agent's verbal explanation and thinking steps.

    It sits under the shadow cursor and over everything the model drew (#029). `on_shown` is
    called every time the card is put up, so the owner can reassert that order straight away
    rather than leaving the card on top until the overlay's next ~2 s watchdog.

    The card is deliberately NOT run through `configure_overlay_window`: that would add
    `WS_EX_TRANSPARENT` and the click-to-dismiss below would stop working. Qt's
    `WindowDoesNotAcceptFocus` already gives it `WS_EX_NOACTIVATE`, which is the rule that
    matters here (pinned by tests/test_window_protection.py).

    `show_response(..., action_text, on_action)` adds one muted line under the body, and a left
    click anywhere on the card then runs `on_action` once and dismisses it (#063 MM9). Without an
    action a click only dismisses. The card still never takes focus.
    """
    def __init__(self, parent=None, on_shown=None):
        super().__init__(parent)
        self.on_shown = on_shown
        self._on_action = None
        self._recomputing_height: bool = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool |
            Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)

        self.container = QWidget(self)
        self.container.setObjectName("ResponseCardContainer")
        self.container_layout = QVBoxLayout(self.container)
        self.container_layout.setContentsMargins(SPACE_12, SPACE_10, SPACE_12, SPACE_10)
        self.container_layout.setSpacing(SPACE_6)

        self.header_label = QLabel(self)
        self.header_label.setObjectName("ResponseHeader")
        font_header = QFont(FONT_FAMILY_UI[0])
        font_header.setPixelSize(int(FONT_SIZE_MD))
        font_header.setWeight(QFont.Weight.DemiBold)
        self.header_label.setFont(font_header)
        self.container_layout.addWidget(self.header_label)

        self.exchange_header = ExchangeHeader(self, selectable_title=False)
        self.exchange_header.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.exchange_header.surface_chip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.exchange_header.camera_mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.exchange_header.time_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.exchange_header.prompt_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.exchange_header.hide()
        self.container_layout.addWidget(self.exchange_header)

        self.meta_label = make_part_meta_label(self)
        self.meta_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.meta_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.meta_label.hide()
        self.container_layout.addWidget(self.meta_label)

        # Frameless, transparent scroll area for the response body (#030)
        self.scroll_area = QScrollArea(self.container)
        self.scroll_area.setObjectName("ResponseScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)
        # Prevent QScrollArea's 44 px minimumSizeHint from inflating the layout minimum above short bodies (#128).
        self.scroll_area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)

        font_body = QFont(FONT_FAMILY_UI[0])
        # Qt's markdown importer derives paragraph/list margins from pointSize() (#160).
        font_body.setPointSizeF(FONT_SIZE_XL * 72.0 / 96.0)
        self.body_label = MathTextView(
            "",
            self.scroll_area,
            font=font_body,
            text_color=COLOR_TEXT_PRIMARY,
        )
        self.body_label.setObjectName("ResponseBody")
        self.body_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.body_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.body_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.body_label.viewport().setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.body_label.height_changed.connect(self._on_body_height_changed)
        self.scroll_area.setWidget(self.body_label)
        self.container_layout.addWidget(self.scroll_area, 1)

        # Status label (#114 P4 Decision 6)
        self.status_label = QLabel(self)
        self.status_label.setObjectName("ExchangeStatusLabel")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.status_label.setStyleSheet(
            f"color: {COLOR_ACCENT_STRONG}; font-size: {FONT_SIZE_SM}px; font-family: {_UI_FONT_CSS}; "
            "background: transparent; border: none;"
        )
        self.status_label.hide()
        self.container_layout.addWidget(self.status_label)

        # The action line (#063 MM9): hidden unless show_response is given an action
        self.action_label = QLabel(self)
        self.action_label.setObjectName("ResponseAction")
        self.action_label.setTextFormat(Qt.TextFormat.PlainText)
        self.action_label.setWordWrap(True)
        action_font = QFont(FONT_FAMILY_UI[0])
        action_font.setPixelSize(int(FONT_SIZE_MD))
        action_font.setWeight(QFont.Weight.Normal)
        self.action_label.setFont(action_font)
        self.action_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.action_label.hide()
        self.container_layout.addWidget(self.action_label)

        self.layout.addWidget(self.container)

        self.setStyleSheet(f"""
            QWidget#ResponseCardContainer {{
                background-color: {_with_alpha(COLOR_SURFACE_GLASS, OPACITY_BUBBLE)};
                border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_DEFAULT};
                border-radius: {RADIUS_LG}px;
            }}
            QLabel#ResponseHeader {{
                color: {COLOR_ACCENT_BASE};
            }}
            QLabel#ResponseAction {{
                color: {COLOR_TEXT_TERTIARY};
            }}
            QLabel#ResponseBody, QTextBrowser#ResponseBody {{
                color: {COLOR_TEXT_PRIMARY};
                line-height: 145%;
            }}
            QScrollArea#ResponseScrollArea {{
                background: transparent;
                border: none;
            }}
            QScrollArea#ResponseScrollArea > QWidget > QWidget {{
                background: transparent;
            }}
            QScrollBar:vertical {{
                border: none;
                background: transparent;
                width: {COMPONENT_SCROLLBAR_WIDTH}px;
                margin: {SPACE_2}px;
                border-radius: {RADIUS_XS}px;
            }}
            QScrollBar::handle:vertical {{
                background: {COMPONENT_SCROLLBAR_HANDLE};
                min-height: 20px;
                border-radius: {RADIUS_XS}px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: {COMPONENT_SCROLLBAR_HANDLE_HOVER};
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                background: none;
            }}
        """)

        self.fade_animation = QPropertyAnimation(self, b"windowOpacity", self)
        self.fade_animation.setDuration(VISUAL_CONFIG.response_card_fade_ms)
        self.fade_animation.setStartValue(1.0)
        self.fade_animation.setEndValue(0.0)
        self.fade_animation.finished.connect(self.dismiss)

        # Holds the card, then fades it out
        self.auto_hide_timer = QTimer(self)
        self.auto_hide_timer.setSingleShot(True)
        self.auto_hide_timer.timeout.connect(self.fade_animation.start)

        self.setFixedWidth(560)
        self.is_hover_paused: bool = False

        # Leash tracking for capsule mode (#043)
        self.is_capsule_mode: bool = True
        self.leash_state = CapsuleLeashState()
        self.leash_timer = QTimer(self)
        self.leash_timer.setInterval(16)  # ~60fps
        self.leash_timer.timeout.connect(self._on_leash_tick)

    def body_text(self) -> str:
        """Plain/markdown source text currently displayed in the card body (#061 M2)."""
        return self.body_label.markdown_source

    def hideEvent(self, event):
        super().hideEvent(event)
        self.leash_timer.stop()

    def set_card_mode(self, is_capsule: bool = False, width: Optional[int] = None):
        """Sets response card geometry matching tethered capsule or HUD anchor (#043, #062, #114 P4)."""
        self.is_capsule_mode = is_capsule
        if is_capsule:
            card_w = max(CAPSULE_CONFIG.response_card_min_width, width) if width is not None else CAPSULE_CONFIG.width
        else:
            card_w = 560
        self.setFixedWidth(card_w)
        if not is_capsule:
            self.leash_timer.stop()

    def _on_leash_tick(self):
        if not self.isVisible() or not self.is_capsule_mode:
            self.leash_timer.stop()
            return
        try:
            cur_x, cur_y = win32gui.GetCursorPos()
        except Exception:
            return
        try:
            vx, vy, vw, vh = get_virtual_screen_geometry()
        except Exception:
            return
        new_x, new_y = update_leash_position(
            self.leash_state,
            cur_x,
            cur_y,
            (vx, vy, vw, vh),
            time.time(),
            CAPSULE_CONFIG,
            width=float(self.width()),
            height=float(self.height()),
        )
        if self.x() != new_x or self.y() != new_y:
            self.move(new_x, new_y)

    def showEvent(self, event):
        super().showEvent(event)
        # Keep the card out of the prompt bar's own screenshots
        exclude_from_screen_capture(int(self.winId()))

    def enterEvent(self, event):
        super().enterEvent(event)
        # Pause auto-hide while operator hovers mouse over the card to read
        if self.auto_hide_timer.isActive():
            self.auto_hide_timer.stop()
            self.is_hover_paused = True
        elif self.fade_animation.state() == QPropertyAnimation.State.Running:
            self.fade_animation.stop()
            self.setWindowOpacity(1.0)
            self.is_hover_paused = True

    def leaveEvent(self, event):
        super().leaveEvent(event)
        # Resume auto-hide with a 5.0s grace period after mouse leaves
        if self.is_hover_paused and self.isVisible():
            self.is_hover_paused = False
            self.auto_hide_timer.start(5000)

    def mousePressEvent(self, event):
        # Click to dismiss early; a left click also runs the card's action, once (#063 MM9)
        action = self._on_action if event.button() == Qt.MouseButton.LeftButton else None
        self.dismiss()  # clears the action, so a second click can't run it again
        if action is not None:
            try:
                action()
            except Exception as e:  # noqa: BLE001 -- a slot must not raise
                print(f"[Shadow Cursor] The response card's action failed: {e}", flush=True)

    def action(self):
        """(the line's text, the click's callable) while the card carries an action, else None."""
        if self._on_action is None:
            return None
        return self.action_label.text(), self._on_action

    def clear_action(self) -> None:
        """Takes the line and the click off the card that is up, keeping the answer where it is."""
        if self._on_action is None:
            return
        self._on_action = None
        self.action_label.setText("")
        self.action_label.hide()
        if self.isVisible():
            self._recompute_height()

    def dismiss(self):
        self._on_action = None
        self.is_hover_paused = False
        self.leash_timer.stop()
        self.auto_hide_timer.stop()
        self.fade_animation.stop()
        self.hide()
        self.setWindowOpacity(1.0)

    def _recompute_height(self) -> None:
        self._recomputing_height = True
        try:
            text = self.body_label.markdown_source
            content_w = max(100, self.width() - 24)
            body_h = self.body_label.set_text_width(content_w) if text else 0

            visible_heights: list[int] = []
            if not self.header_label.isHidden():
                visible_heights.append(self.header_label.sizeHint().height())
            if not self.exchange_header.isHidden():
                ex_h = self.exchange_header.heightForWidth(content_w)
                if ex_h < 0:
                    ex_h = self.exchange_header.sizeHint().height()
                self.exchange_header.setFixedHeight(ex_h)
                visible_heights.append(ex_h)
            if not self.meta_label.isHidden():
                meta_h = self.meta_label.heightForWidth(content_w)
                if meta_h < 0:
                    meta_h = self.meta_label.sizeHint().height()
                visible_heights.append(meta_h)
            if text:
                visible_heights.append(body_h)
            if not self.status_label.isHidden():
                status_h = self.status_label.heightForWidth(content_w)
                if status_h < 0:
                    status_h = self.status_label.sizeHint().height()
                visible_heights.append(status_h)
            if self._on_action is not None and not self.action_label.isHidden():
                action_h = self.action_label.heightForWidth(content_w)
                if action_h < 0:
                    action_h = self.action_label.sizeHint().height()
                visible_heights.append(action_h)

            if visible_heights:
                spacing_total = 6 * (len(visible_heights) - 1)
                needed_h = 10 + sum(visible_heights) + spacing_total + 10
            else:
                needed_h = 20

            max_h = VISUAL_CONFIG.response_card_max_height
            vh = 0
            vy = 0
            try:
                vx, vy, vw, vh = get_virtual_screen_geometry()
                if vh > 0:
                    max_h = min(max_h, int(vh * 0.7))
            except Exception:
                pass

            if needed_h <= max_h:
                self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            else:
                self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

            final_h = min(needed_h, max_h)
            self.layout.activate()
            final_h = max(final_h, self.layout.minimumSize().height())
            self.setFixedHeight(final_h)

            # Ensure card does not spill off the bottom of the virtual desktop
            try:
                if vh > 0 and self.y() + final_h > vy + vh - 20:
                    new_y = max(vy + 10, vy + vh - 20 - final_h)
                    self.move(self.x(), new_y)
                    if self.is_capsule_mode:
                        self.leash_state.current_y = float(new_y)
                        self.leash_state.target_y = float(new_y)
            except Exception:
                pass
        finally:
            self._recomputing_height = False

    def _on_body_height_changed(self, _h: int = 0) -> None:
        if self._recomputing_height or not self.isVisible():
            return
        self._recompute_height()

    def show_response(self, engine_name: str, text: str, duration_sec: float = 0.0, status: str = "",
                      action_text: str = "", on_action=None,
                      *, exchange: Optional[Any] = None, meta: str = ""):
        """duration_sec > 0 holds the card that long, then fades it; 0 keeps it up (live progress).
        With `action_text` and `on_action`, the text is shown as a line under the body and a click
        on the card runs `on_action`; every other call (live progress included) leaves no action."""
        self.is_hover_paused = False
        self._on_action = on_action if (action_text and on_action is not None) else None
        self.action_label.setText(action_text if self._on_action is not None else "")
        self.action_label.setVisible(self._on_action is not None)

        content_w = max(100, self.width() - 24)

        if exchange is not None:
            self.header_label.hide()
            self.exchange_header.set_exchange(exchange)
            clean_prompt = (exchange.prompt or "")[:4000].replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
            lbl = self.exchange_header.prompt_label
            lbl.ensurePolished()
            elided_prompt = _elide_title_lines(clean_prompt, lbl.font(), float(content_w), max_lines=3)
            lbl.setText(elided_prompt)
            self.exchange_header.show()

            self.meta_label.setText(meta)
            self.meta_label.setVisible(bool(meta))

            self.status_label.setText(status)
            self.status_label.setVisible(bool(status))
        else:
            self.exchange_header.hide()
            self.meta_label.hide()
            self.status_label.hide()

            header, header_color = engine_header(engine_name)
            status_html = f"<span style='color:{COLOR_TEXT_QUIET}'> · {html.escape(status)}</span>" if status else ""
            self.header_label.setText(f"<span style='color:{header_color}'>{header}</span>{status_html}")
            self.header_label.show()

        self._recomputing_height = True
        try:
            self.body_label._hint_width = float(content_w)
            self.body_label.setText(text)
        finally:
            self._recomputing_height = False
        self.fade_animation.stop()
        self.setWindowOpacity(1.0)

        # Calculate exact height required for text at fixed width (#030, #061)
        self._recompute_height()

        self.show()
        if self.is_capsule_mode:
            if self.leash_state.current_x == 0.0 and self.leash_state.current_y == 0.0:
                self.leash_state.current_x = float(self.x())
                self.leash_state.current_y = float(self.y())
                self.leash_state.target_x = float(self.x())
                self.leash_state.target_y = float(self.y())
            self.leash_timer.start(16)
        else:
            self.leash_timer.stop()

        if self.on_shown is not None:
            # Put the card back under the cursor and over the drawings, on this frame (#029)
            self.on_shown()
        if duration_sec > 0:
            self.auto_hide_timer.start(int(duration_sec * 1000))
        else:
            self.auto_hide_timer.stop()



def is_hand_off_key(key, modifiers) -> bool:
    """Alt + F1: hand the prompt to the orchestrator (#038 O6). Not Ctrl + Shift + Space, which
    Hermes Desktop registers as a global hotkey, so Windows never delivers it to the bar."""
    return key == Qt.Key.Key_F1 and modifiers == Qt.KeyboardModifier.AltModifier


def is_screenshot_toggle_key(key, modifiers) -> bool:
    """Ctrl + Shift + S: toggle the screenshot for one prompt (#062 H4, decision 6)."""
    relevant = (
        Qt.KeyboardModifier.ControlModifier
        | Qt.KeyboardModifier.ShiftModifier
        | Qt.KeyboardModifier.AltModifier
        | Qt.KeyboardModifier.MetaModifier
    )
    expected = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    return key == Qt.Key.Key_S and (modifiers & relevant) == expected


SCREENSHOT_DEFAULTS: dict[str, bool] = {
    "frontline": True,
    "middleman": False,
}


def screenshot_default(surface: str, target: str = "frontline") -> bool:
    """Default screenshot toggle state for `surface` ('capsule' or 'hud') and `target` (#062 H4)."""
    norm_surface = (surface or "capsule").strip().lower()
    if norm_surface == "capsule":
        return True
    norm_target = (target or "frontline").strip().lower()
    return bool(SCREENSHOT_DEFAULTS.get(norm_target, True))


def is_submit_key(key, modifiers) -> bool:
    """Ctrl + Space, without Shift: send the prompt to the frontline engine. Ctrl + Shift + Space
    (the old hand-off key) sends nothing, so habit never sends a hand-off to the frontline."""
    return (key == Qt.Key.Key_Space and bool(modifiers & Qt.KeyboardModifier.ControlModifier)
            and not modifiers & Qt.KeyboardModifier.ShiftModifier)


def handle_prompt_shortcut(
    widget: QWidget,
    event: QKeyEvent,
    *,
    cycle_keys: tuple[Qt.Key, ...],
) -> bool:
    """Dispatches prompt shortcut keys (cycle model, hand off, toggle screenshot, submit, cancel, escape).

    Returns True if the event was handled and accepted, False otherwise.
    """
    key = event.key()
    modifiers = event.modifiers()
    window = widget.window()

    # 1. Cycle model on configured keys
    if key in cycle_keys:
        if hasattr(window, "cycle_model"):
            window.cycle_model()
        event.accept()
        return True

    # 2. Alt + F1 hands the prompt to the orchestrator (#038 O6, decision 14)
    if is_hand_off_key(key, modifiers):
        if hasattr(window, "hand_off_prompt"):
            window.hand_off_prompt()
        event.accept()
        return True

    # 2b. Ctrl + Shift + S toggles the screenshot for one prompt (#062 H4, decision 6)
    if is_screenshot_toggle_key(key, modifiers):
        if hasattr(window, "toggle_screenshot"):
            window.toggle_screenshot()
        event.accept()
        return True

    # 3. Submit on Ctrl + Space
    if is_submit_key(key, modifiers):
        if hasattr(window, "submit_prompt"):
            window.submit_prompt()
        event.accept()
        return True

    # 4. Shift + Escape cancels the running prompt and anything queued
    if key == Qt.Key.Key_Escape and (modifiers & Qt.KeyboardModifier.ShiftModifier):
        if hasattr(window, "cancel_prompts"):
            window.cancel_prompts()
        event.accept()
        return True

    # 5. Escape: give focus back in the HUD (which stays visible), or dismiss the capsule bar
    if key == Qt.Key.Key_Escape:
        if hasattr(window, "on_escape"):
            window.on_escape()
        elif hasattr(window, "hide_bar"):
            window.hide_bar(restore_focus=True)
        event.accept()
        return True

    return False


class PromptBarContainer(QWidget):
    """Container for the prompt capsule with painted surface fill and focus glow (#114 P1)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("PromptBarContainer")
        self.setMouseTracking(True)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        parent = self.parentWidget()
        if parent is not None and hasattr(parent, "_handle_container_mouse_press"):
            if parent._handle_container_mouse_press(event):
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        parent = self.parentWidget()
        if parent is not None and hasattr(parent, "_handle_container_mouse_move"):
            if parent._handle_container_mouse_move(event):
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        parent = self.parentWidget()
        if parent is not None and hasattr(parent, "_handle_container_mouse_release"):
            if parent._handle_container_mouse_release(event):
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        parent = self.parentWidget()
        if parent is not None and hasattr(parent, "_set_resize_cursor"):
            parent._set_resize_cursor(False)
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        radius = float(CAPSULE_CONFIG.corner_radius)

        win = self.window()
        alpha = float(getattr(win, "_presence_alpha", 1.0))
        if alpha <= 0.0:
            painter.end()
            return

        has_focus = False
        input_box = getattr(win, "input_box", None)
        if input_box is not None and input_box.hasFocus():
            has_focus = True

        disabled = (not self.isEnabled()) or (input_box is not None and not input_box.isEnabled())
        eff_alpha = alpha * OPACITY_DISABLED if disabled else alpha

        # Surface fill
        bg_col = palette_qcolor(COLOR_SURFACE_GLASS)
        bg_col.setAlpha(int(round(OPACITY_GLASS * eff_alpha * 255)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(bg_col))
        painter.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), radius, radius)

        # Border and glow
        paint_prompt_frame(painter, w, h, radius, focused=has_focus and not disabled, alpha=eff_alpha)
        painter.end()


def _elide_title_lines(text: str, font: QFont, width: float, max_lines: int = 3) -> str:
    """Wrap `text` to `width` using QTextLayout, keeping at most `max_lines` and eliding the last (#123)."""
    if not text or width <= 0:
        return text
    layout = QTextLayout(text, font)
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(opt)
    lines: list[str] = []
    layout.beginLayout()
    while True:
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(float(width))
        start = line.textStart()
        length = line.textLength()
        lines.append(text[start : start + length].rstrip())
    layout.endLayout()
    if len(lines) <= max_lines:
        return "\n".join(lines)
    kept = lines[: max_lines - 1]
    remainder = " ".join(lines[max_lines - 1 :])
    fm = QFontMetrics(font)
    kept.append(fm.elidedText(remainder, Qt.TextElideMode.ElideRight, int(width)))
    return "\n".join(kept)


def count_wrapped_lines(text: str, font: QFont, wrap_width: float) -> int:
    """Computes wrapped line count using QTextLayout with the given wrap width (#114 P2)."""
    if not text:
        return 1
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
            line.setLineWidth(max(1.0, float(wrap_width)))
            block_lines += 1
        layout.endLayout()
        total_lines += max(1, block_lines)
    return max(1, total_lines)

def load_capsule_width(path: str | os.PathLike[str]) -> int:
    """
    Loads saved capsule width from path. If missing, corrupt, wrong type, or out of range,
    returns default width (420) clamped to [min_width, max_width]. Never raises (#114 P2).
    """
    default_w = max(CAPSULE_CONFIG.min_width, min(CAPSULE_CONFIG.width, CAPSULE_CONFIG.max_width))
    try:
        target = os.fspath(path)
        if not os.path.isfile(target):
            return default_w
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_w
        val = data.get("width")
        if isinstance(val, int) and not isinstance(val, bool):
            if CAPSULE_CONFIG.min_width <= val <= CAPSULE_CONFIG.max_width:
                return val
            return default_w
        return default_w
    except Exception:
        return default_w


def save_capsule_width(path: str | os.PathLike[str], width: int) -> bool:
    """
    Atomically writes {"width": width} to path via a sibling temporary file and os.replace.
    Never raises (#114 P2).
    """
    tmp_path: Optional[str] = None
    try:
        target = os.path.abspath(os.fspath(path))
        folder = os.path.dirname(target)
        if folder:
            os.makedirs(folder, exist_ok=True)
        payload = json.dumps({"width": int(width)}, indent=2) + "\n"
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(target)}.",
            suffix=".tmp",
            dir=folder or None,
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
        os.replace(tmp_path, target)
        tmp_path = None
        return True
    except Exception:
        if tmp_path is not None:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
        return False



class PromptTextEdit(QPlainTextEdit):
    """
    Multi-line plain-text edit shared between capsule and HUD (#114 P2).
    Transparent background, document margin 0, no scroll bars,
    Tab does not change focus, parent focus-glow repainting, and text API shims.
    """

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        cycle_keys: tuple[Qt.Key, ...] = (Qt.Key.Key_Tab,),
    ) -> None:
        super().__init__(parent)
        self._cycle_keys = cycle_keys
        self.setTabChangesFocus(False)
        self.document().setDocumentMargin(0)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewport().setStyleSheet("background: transparent;")
        palette = self.palette()
        palette.setColor(palette.ColorRole.Base, Qt.GlobalColor.transparent)
        self.setPalette(palette)

        font = QFont(FONT_FAMILY_UI[0])
        font.setPixelSize(int(FONT_SIZE_XL))
        self.setFont(font)

        # Keep wrapped text pinned to left padding even across relayouts (#126).
        hbar = self.horizontalScrollBar()
        hbar.valueChanged.connect(lambda v: hbar.setValue(0) if v != 0 else None)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.horizontalScrollBar().setValue(0)

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802
        super().focusInEvent(event)
        parent = self.parentWidget()
        if parent is not None:
            parent.update()

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802
        super().focusOutEvent(event)
        parent = self.parentWidget()
        if parent is not None:
            parent.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Backtab:
            event.accept()
            return

        if handle_prompt_shortcut(self, event, cycle_keys=self._cycle_keys):
            return

        super().keyPressEvent(event)

        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            event.accept()

    # Text API compatibility wrappers
    def text(self) -> str:
        return self.toPlainText()

    def setText(self, text: str) -> None:  # noqa: N802
        self.setPlainText(text)

    def setPlaceholderText(self, text: str) -> None:  # noqa: N802
        if text != self.placeholderText():
            super().setPlaceholderText(text)
            self.viewport().update()

    def clear(self) -> None:
        self.setPlainText("")

    def setCursorPosition(self, pos: int) -> None:  # noqa: N802
        cursor = self.textCursor()
        max_pos = len(self.toPlainText())
        cursor.setPosition(max(0, min(int(pos), max_pos)))
        self.setTextCursor(cursor)

    def cursorPosition(self) -> int:  # noqa: N802
        return self.textCursor().position()


_BADGE_STYLES: dict[str, tuple[str, str, str, str, str]] = {
    # engine_key -> (bg, fg, border, hover_bg, pressed_bg)
    "agy": (
        COLOR_ACCENT_TINT,
        COLOR_ACCENT_BASE,
        COLOR_ACCENT_LINE_MID,
        COLOR_ACCENT_TINT_STRONG,
        COLOR_ACCENT_TINT_STRONG,
    ),
    "hermes": (
        COLOR_STATUS_SUCCESS_TINT,
        COLOR_STATUS_SUCCESS_BASE,
        COLOR_STATUS_SUCCESS_LINE,
        COLOR_ACCENT_TINT,
        COLOR_ACCENT_TINT_STRONG,
    ),
    "pi": (
        COLOR_ACCENT_TINT,
        COLOR_ACCENT_BASE,
        COLOR_ACCENT_LINE_MID,
        COLOR_ACCENT_TINT_STRONG,
        COLOR_ACCENT_TINT_STRONG,
    ),
    "claude": (
        COLOR_STATUS_WARNING_TINT,
        COLOR_STATUS_WARNING_BASE,
        COLOR_STATUS_WARNING_LINE,
        COLOR_ACCENT_TINT,
        COLOR_ACCENT_TINT_STRONG,
    ),
}


def model_badge_stylesheet(engine_key: str) -> str:
    """Per-engine non-compact pill stylesheet for `ModelBadgeButton` (#062 H2, F13)."""
    bg, fg, border, hover_bg, pressed_bg = _BADGE_STYLES.get(engine_key, _BADGE_STYLES["claude"])
    return (
        f"QPushButton#ModelBadge {{ "
        f"background-color: {bg}; "
        f"color: {fg}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {border}; "
        f"border-radius: {RADIUS_MD}px; "
        f"font-family: {_UI_FONT_CSS}; "
        f"font-size: {FONT_SIZE_MD}px; "
        f"font-weight: {FONT_WEIGHT_STRONG}; "
        f"}} "
        f"QPushButton#ModelBadge:hover {{ background-color: {hover_bg}; }} "
        f"QPushButton#ModelBadge:pressed {{ background-color: {pressed_bg}; border-color: {COLOR_ACCENT_PRESSED}; }} "
        f"QPushButton#ModelBadge:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QPushButton#ModelBadge:disabled {{ "
        f"background-color: {_with_alpha(bg, OPACITY_DISABLED)}; "
        f"color: {_with_alpha(fg, OPACITY_DISABLED)}; "
        f"border-color: {_with_alpha(border, OPACITY_DISABLED)}; "
        f"}}"
    )



def _rgba_tuple(color_css: str) -> tuple[int, int, int, int]:
    qc = palette_qcolor(color_css)
    return (qc.red(), qc.green(), qc.blue(), qc.alpha())


# Icon styling constants and helpers (#114 P1, derived from tokens)
ICON_REST = _rgba_tuple(COLOR_TEXT_MUTED)     # off or idle: camera off, send empty, eye/pin off, minimize, close
ICON_HOVER = _rgba_tuple(COLOR_TEXT_STRONG)   # any icon under the mouse
ICON_ON = _rgba_tuple(COLOR_ACCENT_STRONG)    # on: camera on, send with text, keep-shown on, pin on, engine glyph

ENGINE_GLYPHS = {"claude": "✹", "agy": "✦", "hermes": "☿", "pi": "π"}
UNKNOWN_ENGINE_GLYPH = "●"


def icon_colour(*, hovered: bool, on: bool, alpha: float = 1.0) -> QColor:
    """Hover wins, then on, then rest; alpha (0..1) scales the colour's alpha (the HUD's _bar_alpha)."""
    base = ICON_HOVER if hovered else (ICON_ON if on else ICON_REST)
    clamped_alpha = max(0.0, min(1.0, float(alpha)))
    a = round(base[3] * clamped_alpha)
    return QColor(base[0], base[1], base[2], a)


CAPSULE_PLACEHOLDER = "Ask the Frontline anything"


def paint_prompt_frame(
    painter: QPainter,
    w: float,
    h: float,
    radius: float,
    *,
    focused: bool,
    alpha: float = 1.0,
) -> None:
    """The prompt box's border: lavender rgba(145,132,217,0.55) and a 2 px glow ring
    rgba(145,132,217,0.12) inset 1.5 px when focused; muted rgba(233,233,237,0.14) when not.
    Every alpha is scaled by `alpha`. Draws no fill."""
    clamped_alpha = max(0.0, min(1.0, float(alpha)))
    if clamped_alpha <= 0.0:
        return

    rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
    if focused:
        # Focus border: component.input.border-focus (color.focus.ring, A2) + glow ring (color.accent.wash)
        border_col = palette_qcolor(COMPONENT_INPUT_BORDER_FOCUS)
        border_col.setAlpha(int(round(border_col.alpha() * clamped_alpha)))
        painter.setPen(QPen(border_col, float(BORDER_WIDTH_HAIRLINE)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, radius, radius)

        glow_col = palette_qcolor(COLOR_ACCENT_WASH)
        glow_col.setAlpha(int(round(glow_col.alpha() * clamped_alpha)))
        painter.setPen(QPen(glow_col, float(BORDER_WIDTH_FOCUS)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(1.5, 1.5, w - 3.0, h - 3.0), radius - 1.0, radius - 1.0)
    else:
        # Default border: component.input.border
        border_col = palette_qcolor(COMPONENT_INPUT_BORDER)
        border_col.setAlpha(int(round(border_col.alpha() * clamped_alpha)))
        painter.setPen(QPen(border_col, float(BORDER_WIDTH_HAIRLINE)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, radius, radius)


def _paint_icon_states(
    painter: QPainter,
    w: float,
    h: float,
    *,
    hovered: bool,
    pressed: bool,
    focused: bool,
    enabled: bool,
    on: bool,
) -> QColor:
    """Paint spec 7.4 / §7 interaction states for a capsule/HUD icon button and return glyph colour."""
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


class ModelBadgeButton(QPushButton):
    """
    Crisp vector model badge button for PromptBar and HUD (#043, #062).
    In capsule mode: paints an anti-aliased mathematical vector icon
    (Gemini 4-point sparkle for AGY, 8-point sunburst for Claude).
    In HUD mode (non-compact): renders a clean pill button with model name.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self.engine_key = "claude"
        self.is_compact = True
        self.setObjectName("ModelBadge")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_engine(self, engine_key: str, is_compact: bool, model_name: Optional[str] = None):
        self.engine_key = engine_key
        self.is_compact = is_compact
        if is_compact:
            self.setFixedSize(24, 24)
            self.setText("")
        else:
            self.setFixedSize(136, 32)
            if engine_key == "agy":
                self.setText("✦ AGY · Flash")
            elif engine_key == "hermes":
                self.setText("☿ Hermes · Nemotron")
            elif engine_key == "pi":
                raw = model_name or ENGINE_CONFIG.pi_model
                short_model = raw.split("/")[-1].split(":")[0]
                self.setText(f"π Pi · {short_model}")
            else:
                self.setText("✹ Claude · Sonnet")
        self.update()

    def paintEvent(self, event):
        if not self.is_compact:
            super().paintEvent(event)
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())

        glyph = ENGINE_GLYPHS.get((self.engine_key or "").lower(), UNKNOWN_ENGINE_GLYPH if self.engine_key else "")
        if glyph:
            col = _paint_icon_states(
                painter,
                w,
                h,
                hovered=self.underMouse(),
                pressed=self.isDown(),
                focused=self.hasFocus(),
                enabled=self.isEnabled(),
                on=True,
            )
            painter.setPen(QPen(col))
            glyph_font = QFont(FONT_FAMILY_UI[0])
            glyph_font.setPixelSize(int(FONT_SIZE_XL))
            glyph_font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(glyph_font)
            painter.drawText(
                QRectF(0.0, 0.0, w, h),
                int(Qt.AlignmentFlag.AlignCenter),
                glyph,
            )
        painter.end()



class SendButton(QPushButton):
    """
    Crisp vector send button with smooth state transitions (#043).
    Renders a sharp, custom-drawn arrow with round joins.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SendButton")
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.has_content = False

    def set_active(self, has_content: bool):
        if self.has_content != has_content:
            self.has_content = has_content
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0

        arrow_col = _paint_icon_states(
            painter,
            w,
            h,
            hovered=self.underMouse(),
            pressed=self.isDown(),
            focused=self.hasFocus(),
            enabled=self.isEnabled(),
            on=self.has_content,
        )

        # Vector Up Arrow with rounded joints
        pen = QPen(arrow_col, 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)

        # Vertical stem
        painter.drawLine(int(round(cx)), int(round(cy + 4.5)), int(round(cx)), int(round(cy - 4.0)))

        # Chevron arrowhead
        head_path = QPainterPath()
        head_path.moveTo(cx - 3.8, cy - 0.5)
        head_path.lineTo(cx, cy - 4.2)
        head_path.lineTo(cx + 3.8, cy - 0.5)
        painter.drawPath(head_path)
        painter.end()


class CameraToggleButton(QPushButton):
    """
    Checkable vector camera toggle button drawn with `QPainter` (no image files) for
    toggling the screenshot for one prompt (#062 H4, decision 6).
    """
    def __init__(self, parent=None, *, checked: bool = True):
        super().__init__(parent)
        self.setObjectName("CameraToggleButton")
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCheckable(True)
        self.toggled.connect(self._update_tooltip)
        self.setChecked(checked)
        self._update_tooltip(self.isChecked())

    def setChecked(self, checked: bool) -> None:  # noqa: N802
        super().setChecked(bool(checked))
        self._update_tooltip(self.isChecked())

    def _update_tooltip(self, checked: bool) -> None:
        self.setToolTip(
            "Screenshot on (Ctrl+Shift+S)" if checked else "Screenshot off (Ctrl+Shift+S)"
        )
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0
        is_checked = self.isChecked()
        glyph_col = _paint_icon_states(
            painter,
            w,
            h,
            hovered=self.underMouse(),
            pressed=self.isDown(),
            focused=self.hasFocus(),
            enabled=self.isEnabled(),
            on=is_checked,
        )

        pen = QPen(glyph_col, 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        slash_pen = None
        if not is_checked:
            slash_pen = QPen(glyph_col, 1.6)
            slash_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        draw_camera_glyph(painter, cx, cy, pen=pen, slash_pen=slash_pen)
        painter.end()


def capture_for_engine(engine_key: str) -> Optional[ScreenCapture]:
    """The monitor under the cursor, saved where `engine_key` reads it; None on failure."""
    # agy opens the file from its workspace; Hermes receives it via --image; Claude receives it inline.
    if engine_key == "agy":
        screenshot_dir = ENGINE_CONFIG.workspace_dir
    elif engine_key == "hermes":
        screenshot_dir = ENGINE_CONFIG.hermes_workspace_dir
    else:
        screenshot_dir = ENGINE_CONFIG.claude_workspace_dir
    capture = None
    try:
        capture = capture_cursor_monitor_to_file(
            screenshot_dir,
            max_dimension=ENGINE_CONFIG.screenshot_max_dimension,
            jpeg_quality=ENGINE_CONFIG.screenshot_jpeg_quality,
            keep=ENGINE_CONFIG.screenshots_to_keep,
            # Captures are archived, never deleted (#032). A turn's own capture moves when
            # the turn ends; this only sweeps up what was left behind.
            archive_dir=HISTORY_CONFIG.archive_dir,
            stale_after_sec=HISTORY_CONFIG.capture_stale_after_sec,
        )
    except Exception as e:
        print(f"[Shadow Cursor] Screenshot failed, sending prompt without it: {e}", flush=True)
    return capture


class PromptBarWindow(QWidget):
    """
    Floating Prompt Bar summoned via Ctrl + Alt + Space.
    """
    turn_recorded = pyqtSignal(dict)
    # A hand-off's result, emitted from its background thread and handled on the Qt thread
    # (#038 O6, decision 14)
    handoff_finished = pyqtSignal(dict)

    def __init__(self, engine_pool: EnginePool, command_queue: Optional[queue.Queue] = None,
                 recorder: Optional[TranscriptRecorder] = None,
                 stack: Optional[WindowStack] = None,
                 overlay: Optional[Any] = None,
                 run_host: Optional[Any] = None,
                 allow_model_elevation: Optional[bool] = None,
                 conversations: Optional[Conversations] = None,
                 hud: Optional[Any] = None,
                 allow_deeper: Optional[bool] = None,
                 auto_deeper: Optional[bool] = None,
                 state_path: Optional[str] = None,
                 presence_clock: Optional[Callable[[], float]] = None):
        super().__init__()
        self.engine_pool = engine_pool
        # The orchestration RunHost (#038 O6), or None (demo, or it failed to build): then
        # Alt + F1 says the orchestrator isn't available and sends nothing.
        self.run_host = run_host
        # [ELEVATE] (decision 15): off unless OrchestrationConfig.allow_model_elevation is set
        self.allow_model_elevation = (ORCHESTRATION_CONFIG.allow_model_elevation
                                      if allow_model_elevation is None else bool(allow_model_elevation))
        # [DEEPER] (#063 MM9): parsed only while the middle-man is on, and acted on only when
        # there is a controller to hand the question to (set_middleman_turns). `auto_deeper` is
        # MiddlemanConfig.frontline_auto_deeper: on, the hand-off starts by itself; off, the card offers it.
        self.allow_deeper = MIDDLEMAN_CONFIG.enabled if allow_deeper is None else bool(allow_deeper)
        if auto_deeper is None:
            self._pinned_auto_deeper: Optional[bool] = None
        else:
            self._pinned_auto_deeper = bool(auto_deeper)
        self.middleman_turns: Optional[Any] = None
        self.cancel_hotkey: Optional[Any] = None
        self._deeper_started: set = set()  # exchange ids a hand-off was started for from this window
        # Text shown above a hand-off's result: the model's own sentence for an [ELEVATE] turn
        self._handoff_preface = ""
        self.command_queue = command_queue  # Overlay command queue, for flying the cursor to [POINT] targets
        self.overlay = overlay  # Overlay window for direct visual state transitions (#043)
        # The overlay's layer stack (#029), so the bar and the card take their place in the
        # order instead of racing the overlay's ~2 s topmost reassert. Standalone (tests, and
        # anything that runs the bar without an overlay) gets an inert stack of its own.
        self.stack = stack if stack is not None else WindowStack(apply_stacking)
        # Writes one transcript record per turn and archives its screenshot (#032)
        self.recorder = recorder if recorder is not None else TranscriptRecorder(HISTORY_CONFIG)
        self.conversations = conversations if conversations is not None else Conversations()
        self.thread = self.conversations.timeline()
        self.hud: Optional[Any] = hud
        self.previous_hwnd: Optional[int] = None
        self._has_focus: bool = False
        self.remembered_text = ""

        # Response card state for the active engine's turns
        self.turn_started_at: Optional[float] = None
        self.turn_status = ""
        self.turn_surface: Optional[str] = None
        self.queued_count = 0
        self.last_answer = ""
        self._card_exchange_id: Optional[str] = None
        self._card_meta: str = ""

        # Window configuration
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.state_path = state_path if state_path is not None else CAPSULE_CONFIG.state_path
        self._width = load_capsule_width(self.state_path)
        self.setFixedWidth(self._width)
        self.setFixedHeight(CAPSULE_CONFIG.height)
        self.setMouseTracking(True)
        self._resize_edge: Optional[str] = None
        self._resize_start_local = QPoint()
        self._resize_start_global = QPoint()
        self._resize_start_rect = (0, 0, 0, 0)

        self.last_toggle_time: float = 0.0
        self._anchor_below: bool = False
        self.leash_state = CapsuleLeashState()
        self.leash_timer = QTimer(self)
        self.leash_timer.setInterval(16)  # ~60fps
        self.leash_timer.timeout.connect(self._on_leash_tick)

        self._presence_clock = presence_clock or time.monotonic
        self.presence = CapsulePresence(CAPSULE_CONFIG, clock=self._presence_clock)
        self._presence_alpha: float = 1.0
        self.presence_timer = QTimer(self)
        self.presence_timer.timeout.connect(self._on_presence_tick)

        # Outer layout
        self.main_layout = QHBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)

        # Main glass container (No QGraphicsEffect to avoid Win32 layered window negative dirty rect bugs)
        self.container = PromptBarContainer(self)
        self.container_layout = QHBoxLayout(self.container)
        self.container_layout.setContentsMargins(SPACE_10, SPACE_4, SPACE_8, SPACE_4)
        self.container_layout.setSpacing(SPACE_8)

        # 1. Compact Model Badge / Button (aligned to last line, bottom margin 6)
        self.model_btn = ModelBadgeButton(self)
        self.model_btn.clicked.connect(self.cycle_model)
        self.model_btn.installEventFilter(self)
        badge_layout = QVBoxLayout()
        badge_layout.setContentsMargins(0, 0, 0, SPACE_6)
        badge_layout.setSpacing(0)
        badge_layout.addWidget(self.model_btn, 0, Qt.AlignmentFlag.AlignBottom)
        self.container_layout.addLayout(badge_layout)

        # 2. Text Input Box (centered, top at 12)
        self.input_box = PromptTextEdit(self, cycle_keys=(Qt.Key.Key_Tab,))
        self.input_box.setObjectName("PromptInput")
        self.input_box.setPlaceholderText(CAPSULE_PLACEHOLDER)
        font_input = QFont(FONT_FAMILY_UI[0])
        font_input.setPixelSize(int(FONT_SIZE_XL))
        self.input_box.setFont(font_input)
        self.input_box.setFixedHeight(20)
        self.input_box.textChanged.connect(self._on_text_changed)
        self.container_layout.addWidget(self.input_box, 1)
        self._update_input_height()

        # 2b. Screenshot Toggle Button (bottom margin 5)
        self.camera_btn = CameraToggleButton(self, checked=screenshot_default("capsule"))
        self.camera_button = self.camera_btn
        cam_layout = QVBoxLayout()
        cam_layout.setContentsMargins(0, 0, 0, 5)
        cam_layout.setSpacing(0)
        cam_layout.addWidget(self.camera_btn, 0, Qt.AlignmentFlag.AlignBottom)
        self.container_layout.addLayout(cam_layout)

        # 2c. Divider between camera and send (#114 L2)
        self.send_divider = QFrame(self.container)
        self.send_divider.setObjectName("SendDivider")
        self.send_divider.setFixedSize(1, 18)
        self.send_divider.setStyleSheet(f"background: {COLOR_LINE_DEFAULT};")
        div_layout = QVBoxLayout()
        div_layout.setContentsMargins(0, 0, 0, 9)
        div_layout.setSpacing(0)
        div_layout.addWidget(self.send_divider, 0, Qt.AlignmentFlag.AlignBottom)
        self.container_layout.addLayout(div_layout)

        # 3. Send Button (bottom margin 5)
        self.send_btn = SendButton(self)
        self.send_btn.clicked.connect(self.submit_prompt)
        self.send_btn.installEventFilter(self)
        send_layout = QVBoxLayout()
        send_layout.setContentsMargins(0, 0, 0, 5)
        send_layout.setSpacing(0)
        send_layout.addWidget(self.send_btn, 0, Qt.AlignmentFlag.AlignBottom)
        self.container_layout.addLayout(send_layout)

        self.main_layout.addWidget(self.container)

        # Nocturne theme styling (F13: ModelBadge styled via model_badge_stylesheet; SendButton is painted)
        self.setStyleSheet(f"""
            QPlainTextEdit#PromptInput {{
                background: transparent;
                border: none;
                color: {COLOR_TEXT_PRIMARY};
                font-family: {_UI_FONT_CSS};
                font-size: {FONT_SIZE_XL}px;
                padding: 0 {SPACE_4}px;
                selection-background-color: {COLOR_SELECTION};
            }}
            QPlainTextEdit#PromptInput:disabled {{
                color: {_with_alpha(COLOR_TEXT_PRIMARY, OPACITY_DISABLED)};
            }}
        """)

        # Separate floating response card, one layer under the shadow cursor (#029)
        self.response_card = ResponseCard(on_shown=self.restack_layers)
        self.stack.register("bar", lambda: (int(self.winId()), self.isVisible()))
        self.stack.register(
            "card",
            lambda: (int(self.response_card.winId()), True) if self.response_card.isVisible() else (0, False),
        )

        # Connect engine signals to GUI slots (thread-safe)
        self.engine_pool.signals.done_received.connect(self._on_engine_done)
        self.engine_pool.signals.error_received.connect(self._on_engine_error)
        self.engine_pool.signals.turn_started.connect(self._on_turn_started)
        self.engine_pool.signals.status_changed.connect(self._on_status_changed)
        self.engine_pool.signals.queue_changed.connect(self._on_queue_changed)
        self.engine_pool.signals.turn_discarded.connect(self._on_turn_discarded)
        self.thread.exchange_added.connect(self._on_thread_exchange_added)

        # Ticks the elapsed-seconds counter on the response card while a turn runs
        self.elapsed_timer = QTimer(self)
        self.elapsed_timer.setInterval(1000)
        self.elapsed_timer.timeout.connect(self._render_progress)

        self.handoff_finished.connect(self._on_handoff_finished)

        self._update_model_badge()

    @property
    def auto_deeper(self) -> bool:
        if self._pinned_auto_deeper is None:
            return bool(MIDDLEMAN_CONFIG.frontline_auto_deeper)
        return self._pinned_auto_deeper

    @auto_deeper.setter
    def auto_deeper(self, value: Optional[bool]) -> None:
        self._pinned_auto_deeper = None if value is None else bool(value)

    def set_hud(self, hud: Optional[Any]) -> None:
        self.hud = hud

    def set_middleman_turns(self, turns: Optional[Any]) -> None:
        """The middle-man's controller (#063 MM9), or None (demo, turned off, or it couldn't be
        built): then a [DEEPER] tag is stripped from the answer and nothing else happens."""
        prev = self.middleman_turns
        if prev is not None and hasattr(prev, "state_changed"):
            try:
                prev.state_changed.disconnect(self._sync_cancel_hotkey)
            except Exception:  # noqa: BLE001 -- already disconnected or fake signal
                pass
        self.middleman_turns = turns
        if turns is not None and hasattr(turns, "state_changed"):
            try:
                turns.state_changed.connect(self._sync_cancel_hotkey)
            except Exception:  # noqa: BLE001 -- fake controller without Qt signal
                pass
        self._sync_cancel_hotkey()

    def set_cancel_hotkey(self, hotkey: Optional[Any]) -> None:
        """Attaches the global Shift+Esc cancel hotkey (#162b), driven by real busy state."""
        prev = self.cancel_hotkey
        if prev is not None and hasattr(prev, "cancel_triggered"):
            try:
                prev.cancel_triggered.disconnect(self.cancel_all_typed_prompts)
            except Exception:  # noqa: BLE001 -- already disconnected
                pass
        self.cancel_hotkey = hotkey
        if hotkey is not None and hasattr(hotkey, "cancel_triggered"):
            hotkey.cancel_triggered.connect(self.cancel_all_typed_prompts)
        self._sync_cancel_hotkey()

    def toggle_screenshot(self) -> bool:
        """Flips the screenshot toggle for the next prompt (#062 H4)."""
        self.camera_btn.setChecked(not self.camera_btn.isChecked())
        return self.camera_btn.isChecked()

    def _on_thread_exchange_added(self, exchange_id: str) -> None:
        if self.turn_started_at is None and not (self.engine_pool.is_busy() and self.turn_surface == "hud"):
            ex = self.thread.get(exchange_id)
            if ex is not None and ex.target == "frontline":  # the middle-man's turns aren't the capsule's
                self.turn_surface = ex.surface

    def showEvent(self, event):
        super().showEvent(event)
        exclude_from_screen_capture(int(self.winId()))

    def _on_text_changed(self):
        self.leash_state.last_typing_time = time.time()
        self.send_btn.set_active(bool(self.input_box.text().strip()))
        self._update_input_height()

    def _update_input_height(self) -> None:
        """Recomputes input and capsule height based on wrapped lines (#114 P2)."""
        if not hasattr(self, "input_box"):
            return
        text = self.input_box.text()
        vw = float(self.input_box.viewport().width())
        if vw <= 0:
            vw = max(100.0, float(self.width() - 150))
        font = self.input_box.font()
        count = count_wrapped_lines(text, font, vw)
        lines = max(1, min(CAPSULE_CONFIG.max_input_lines, count))
        input_height = 20 + (lines - 1) * CAPSULE_CONFIG.input_line_step
        capsule_height = CAPSULE_CONFIG.height + (lines - 1) * CAPSULE_CONFIG.input_line_step

        self.input_box.setFixedHeight(input_height)
        self.input_box.ensureCursorVisible()
        self.input_box.horizontalScrollBar().setValue(0)

        old_height = self.height()
        if old_height != capsule_height:
            old_y = self.y()
            if getattr(self, "_anchor_below", False):
                # Capsule is below cursor: top edge stays in place (grows downward)
                new_y = old_y
            else:
                # Capsule is above cursor: bottom edge stays in place (grows upward)
                new_y = old_y + old_height - capsule_height

            try:
                from src.hud import monitor_rect_for_point
                sx, sy, sw, sh = monitor_rect_for_point(self.x() + self.width() // 2, old_y + old_height // 2)
            except Exception:
                sx, sy, sw, sh = get_virtual_screen_geometry()

            new_y = max(sy + 10, min(new_y, sy + sh - capsule_height - 10))
            self.setFixedHeight(capsule_height)
            if new_y != old_y:
                self.move(self.x(), new_y)
            self.leash_state.current_y = float(new_y)
            self.leash_state.target_y = float(new_y)
        else:
            self.setFixedHeight(capsule_height)

    def _on_leash_tick(self):
        if not self.isVisible():
            self.leash_timer.stop()
            return
        try:
            cur_x, cur_y = win32gui.GetCursorPos()
        except Exception:
            return
        vx, vy, vw, vh = get_virtual_screen_geometry()
        new_x, new_y = update_leash_position(
            self.leash_state,
            cur_x,
            cur_y,
            (vx, vy, vw, vh),
            time.time(),
            CAPSULE_CONFIG,
            width=self.width(),
            height=self.height(),
        )
        if self.x() != new_x or self.y() != new_y:
            self.move(new_x, new_y)

    def _update_model_badge(self):
        engine_key = self.engine_pool.active_engine_key
        self.model_btn.set_engine(engine_key, is_compact=True)
        if engine_key == "agy":
            self.model_btn.setToolTip(f"Engine: AGY ({ENGINE_CONFIG.agy_model}) — Click or Tab to switch")
        elif engine_key == "hermes":
            reasoning_info = f", {ENGINE_CONFIG.hermes_effort} reasoning" if ENGINE_CONFIG.hermes_effort else ""
            self.model_btn.setToolTip(f"Engine: Hermes ({ENGINE_CONFIG.hermes_model}{reasoning_info}) — Click or Tab to switch")
        else:
            self.model_btn.setToolTip(f"Engine: Claude ({ENGINE_CONFIG.claude_model}) — Click or Tab to switch")

    def cycle_model(self):
        self.engine_pool.toggle_engine()
        self._update_model_badge()
        if self.hud is not None and hasattr(self.hud, "_update_model_badge"):
            self.hud._update_model_badge()
        self._sync_cancel_hotkey()

    def _control_widgets(self) -> list[QWidget]:
        return [self.model_btn, self.input_box, self.camera_btn, self.send_divider, self.send_btn]

    def _apply_presence(self) -> None:
        self._presence_alpha = self.presence.alpha
        if self.presence.state == STATE_FADING:
            for ctrl in self._control_widgets():
                ctrl.setVisible(False)
        else:
            for ctrl in self._control_widgets():
                ctrl.setVisible(True)
        self.container.update()

    def _sync_presence_timer(self) -> None:
        if self.presence.needs_tick() and self.isVisible():
            interval = max(1, self.presence.tick_interval_ms())
            if self.presence_timer.interval() != interval or not self.presence_timer.isActive():
                self.presence_timer.start(interval)
        else:
            if self.presence_timer.isActive():
                self.presence_timer.stop()

    def _on_presence_tick(self) -> None:
        if self._resize_edge is not None:
            return
        if self.presence.tick():
            self._apply_presence()
            if self.presence.state == STATE_GONE and self.isVisible():
                self.hide_bar(restore_focus=False)
        self._sync_presence_timer()

    def _remember_foreground(self) -> None:
        try:
            fg = int(win32gui.GetForegroundWindow())
        except Exception:
            fg = 0
        self.previous_hwnd = fg
        if fg and fg not in self._own_hwnds():
            get_focus_tracker().on_foreground_changed(fg)

    def _recheck_activation(self) -> None:
        if self.isVisible():
            self._set_window_focus(self.isActiveWindow())

    def _set_window_focus(self, active: bool) -> None:
        self._has_focus = bool(active)
        if active:
            self.presence.focus_in()
        else:
            self.presence.focus_out()
        if self.presence.state != STATE_GONE:
            self._apply_presence()
        self._sync_presence_timer()

    def toggle_bar(self):
        now = time.time()
        if self.isVisible():
            if (now - self.last_toggle_time) < 0.6:
                # Double-tap hotkey summons (or focuses) the HUD when available (#062 H2)
                if self.hud is not None:
                    text = self.input_box.text()
                    self.remembered_text = ""
                    self.input_box.clear()
                    self.hide_bar(restore_focus=False)
                    self.hud.summon(text, previous_hwnd=self.previous_hwnd)
                self.last_toggle_time = now
                return
            if self.presence.state in (STATE_HELD, STATE_FADING):
                self._remember_foreground()
                self._set_window_focus(True)
                self.raise_()
                self.activateWindow()
                self.input_box.setFocus()
                self.restack_layers()
                QTimer.singleShot(150, self._recheck_activation)
                self.last_toggle_time = now
                return
            self.hide_bar(restore_focus=True)
        else:
            self.show_bar()
        self.last_toggle_time = now

    def show_bar(self):
        # Capture current foreground window to restore focus when done
        self._remember_foreground()

        if self.response_card.isVisible():
            self.response_card.dismiss()

        vx, vy, vw, vh = get_virtual_screen_geometry()
        try:
            cur_x, cur_y = win32gui.GetCursorPos()
        except Exception:
            cur_x, cur_y = vx + vw // 2, vy + vh // 2

        try:
            from src.hud import monitor_rect_for_point
            sx, sy, sw, sh = monitor_rect_for_point(cur_x, cur_y)
        except Exception:
            sx, sy, sw, sh = vx, vy, vw, vh

        screen_rect = (sx, sy, sw, sh)
        applied_w = min(self._width, max(CAPSULE_CONFIG.min_width, sw - 20))
        self.setFixedWidth(applied_w)
        self.presence.summon()
        self._presence_alpha = 1.0
        for ctrl in self._control_widgets():
            ctrl.show()
        self.input_box.setPlaceholderText(CAPSULE_PLACEHOLDER)

        # Restore remembered text if any before anchor calculation so height is accurate
        if self.remembered_text:
            self.input_box.setText(self.remembered_text)
            self.input_box.moveCursor(QTextCursor.MoveOperation.End)

        self._update_input_height()

        tx, ty = compute_summon_anchor(
            cur_x, cur_y, screen_rect, CAPSULE_CONFIG, width=self.width(), height=self.height()
        )
        self._anchor_below = (ty > cur_y)
        self.leash_state.current_x = float(tx)
        self.leash_state.current_y = float(ty)
        self.leash_state.target_x = float(tx)
        self.leash_state.target_y = float(ty)
        self.leash_state.last_typing_time = 0.0
        self.leash_state.is_moving = False
        self.move(tx, ty)
        self.leash_timer.start(16)

        self._update_model_badge()
        self.send_btn.set_active(bool(self.input_box.text().strip()))

        self._has_focus = True
        self.show()
        self.raise_()
        self.activateWindow()
        self.input_box.setFocus()
        self.restack_layers()
        self._sync_presence_timer()

    def changeEvent(self, event):
        if event.type() == QEvent.Type.ActivationChange:
            self._set_window_focus(self.isActiveWindow())
        super().changeEvent(event)

    def restack_layers(self):
        """
        Reasserts the window order: bar, shadow cursor, response card, drawings (#029).

        Never raises: a Z-order hiccup must not break a turn, and the overlay's ~2 s watchdog
        runs the same plan again anyway.
        """
        try:
            self.stack.restack()
        except Exception as e:
            print(f"[Shadow Cursor] Could not restack the overlay windows: {e}", flush=True)

    def _own_hwnds(self) -> set[int]:
        hwnds: set[int] = set()
        for widget in (
            self,
            getattr(self, "response_card", None),
            getattr(self, "overlay", None),
            getattr(self, "hud", None),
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

    def hide_bar(self, restore_focus: bool = True):
        had_focus = self._has_focus or self.isVisible()
        self._has_focus = False
        self.leash_timer.stop()
        self.presence.dismiss()
        self.presence_timer.stop()
        self._resize_edge = None
        self._set_resize_cursor(False)
        # Remember any unsubmitted text
        self.remembered_text = self.input_box.text()
        self.hide()

        # Restore focus only when Shadow Cursor currently has foreground focus
        if restore_focus:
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

    def submit_prompt(self):
        prompt = self.input_box.text().strip()
        if not prompt:
            return

        # Clear remembered text and reset screenshot toggle on successful submit (#062 H4)
        self.remembered_text = ""
        self.input_box.clear()
        with_screenshot = self.camera_btn.isChecked()
        self.camera_btn.setChecked(screenshot_default("capsule"))

        self._place_response_card()

        active_engine = self.engine_pool.active_engine_key

        # Capture screen before hiding bar / restoring focus so capture isn't affected by window transition
        capture = self._capture_screen(active_engine) if with_screenshot else None

        # Hide bar and restore focus to active application immediately
        self.hide_bar(restore_focus=True)

        # Signal overlay cursor to enter thinking state (#043)
        if self.overlay is not None:
            self.overlay.set_cursor_state("thinking", elapsed=0.0)

        is_busy = self.engine_pool.is_busy()
        if not is_busy:
            # A new conversation turn: drop the previous answer from the card
            self.last_answer = ""
            self.turn_started_at = None
            self.turn_status = "Starting..."

        hud_turn_running = (is_busy or self.turn_started_at is not None) and self.turn_surface == "hud"
        if not hud_turn_running:
            self.turn_surface = "capsule"
        context = TurnContext(prompt=prompt, capture=capture, surface="capsule")
        self.thread.add_prompt(context, active_engine)
        if not is_busy:
            self._card_exchange_id = context.exchange_id
            self._card_meta = ""
        self.engine_pool.send_prompt(context)
        self._sync_cancel_hotkey()
        if not hud_turn_running:
            self._render_progress()

    def _place_response_card(self, anchor: Optional[Any] = None):
        """Position response card: in-place morph for capsule, or beneath `anchor` (#043, #062)."""
        if anchor is not None:
            if hasattr(anchor, "x") and hasattr(anchor, "width"):
                ax, ay, aw, ah = int(anchor.x()), int(anchor.y()), int(anchor.width()), int(anchor.height())
            else:
                ax, ay, aw, ah = int(anchor[0]), int(anchor[1]), int(anchor[2]), int(anchor[3])
            self.response_card.set_card_mode(is_capsule=False)
            card_x = ax + (aw - self.response_card.width()) // 2
            card_y = ay + ah + 10
        else:
            pos = self.pos()
            self.response_card.set_card_mode(is_capsule=True, width=self._width)
            card_x = pos.x()
            card_y = pos.y()
            try:
                vx, vy, vw, vh = get_virtual_screen_geometry()
                if vw > 0:
                    card_x = max(vx + 10, min(card_x, vx + vw - 10 - self.response_card.width()))
            except Exception:
                pass
            self.response_card.leash_state.current_x = float(card_x)
            self.response_card.leash_state.current_y = float(card_y)
            self.response_card.leash_state.target_x = float(card_x)
            self.response_card.leash_state.target_y = float(card_y)
            self.response_card.leash_state.last_typing_time = 0.0
            self.response_card.leash_state.is_moving = False
        self.response_card.move(card_x, card_y)

    def _capture_screen(self, active_engine: str) -> Optional[ScreenCapture]:
        """The monitor under the cursor, saved where `active_engine` reads it; None on failure."""
        return capture_for_engine(active_engine)

    # ---- the hand-off to the orchestrator (#038 O6, decisions 14-15) -----

    def hand_off_text(
        self,
        prompt: str,
        anchor: Optional[Any] = None,
        *,
        with_screenshot: bool = True,
    ) -> bool:
        """Hands `prompt` and (when `with_screenshot` is True) a fresh capture to the orchestrator,
        placing the response card under `anchor` (when given) or at the capsule's position (#062 H2, H4)."""
        clean = (prompt or "").strip()
        if not clean:
            return False
        self._place_response_card(anchor=anchor)
        if self.run_host is None:
            self.response_card.show_response("orchestrator", HANDOFF_UNAVAILABLE,
                                             duration_sec=VISUAL_CONFIG.response_card_error_hold_sec)
            return False
        if with_screenshot:
            capture = self._capture_screen(self.engine_pool.active_engine_key)
            capture_path = capture.path if capture is not None else None
        else:
            capture_path = None
        self._start_hand_off(clean, capture_path)
        return True

    def hand_off_prompt(self):
        """Alt + F1: the typed prompt and (when the camera toggle is on) a fresh capture go to the
        orchestrator (RunHost.hand_off, off the Qt thread) instead of the frontline engine."""
        prompt = self.input_box.text().strip()
        if not prompt:
            return
        with_screenshot = self.camera_btn.isChecked()
        if self.run_host is not None:
            self.camera_btn.setChecked(screenshot_default("capsule"))
            self.remembered_text = ""
            self.input_box.clear()
        self.hide_bar(restore_focus=True)
        self.hand_off_text(prompt, with_screenshot=with_screenshot)

    def _start_hand_off(self, prompt: str, capture_path: Optional[str], *, preface: str = "",
                        stage: bool = False):
        """Runs RunHost.hand_off on a background thread (it runs git); the result comes back on
        `handoff_finished`. `stage` copies the capture first, for a turn whose capture the
        transcript is about to archive ([ELEVATE]); the copy is removed once the host has made
        its own. Without a host, says so and sends nothing."""
        self._handoff_preface = preface
        if self.run_host is None:
            self._on_handoff_finished({"unavailable": True})
            return
        staged_dir = None
        if stage and capture_path:
            try:
                staged_dir = tempfile.mkdtemp(prefix="shadow-cursor-handoff-")
                staged = os.path.join(staged_dir, os.path.basename(capture_path))
                shutil.copy2(capture_path, staged)
                capture_path = staged
            except OSError as e:
                print(f"[Shadow Cursor] The capture couldn't be staged for the hand-off: {e}", flush=True)
        body = (preface + "\n\n" if preface else "") + "Handing this to the orchestrator..."
        self.response_card.show_response("orchestrator", body, duration_sec=0)
        attachments = [capture_path] if capture_path else []
        threading.Thread(target=self._run_hand_off, args=(prompt, attachments, staged_dir),
                         daemon=True, name="ShadowCursorHandOff").start()

    def _run_hand_off(self, prompt: str, attachments: list, staged_dir: Optional[str]):
        """The hand-off's background thread. Never raises; always emits one result."""
        try:
            result = self.run_host.hand_off(prompt, attachments=attachments)
        except Exception as e:  # noqa: BLE001 -- RunHost returns refusals; this is a bug's backstop
            result = {"refused": f"{type(e).__name__}: {e}"}
        finally:
            if staged_dir:
                shutil.rmtree(staged_dir, ignore_errors=True)
        if not isinstance(result, dict):
            result = {"refused": "the orchestrator gave no answer"}
        self.handoff_finished.emit(result)

    @staticmethod
    def describe_hand_off(result: dict) -> str:
        """The response card's text for a hand-off result (RunHost.start_run's shapes)."""
        return describe_hand_off(result)

    def _on_handoff_finished(self, result: dict):
        text = self.describe_hand_off(result)
        if self._handoff_preface:
            text = f"{self._handoff_preface}\n\n{text}"
        self._handoff_preface = ""
        failed = bool(result.get("unavailable")) or "refused" in result
        hold = VISUAL_CONFIG.response_card_error_hold_sec if failed else VISUAL_CONFIG.response_card_hold_sec
        self.response_card.show_response("orchestrator", text, duration_sec=hold)

    def _middleman_busy(self) -> bool:
        """True while the middle-man has an open turn (#066 item 3)."""
        turns = self.middleman_turns
        if turns is None:
            return False
        try:
            return bool(getattr(turns, "busy", False))
        except Exception:  # noqa: BLE001
            return False

    def _any_typed_prompt_busy(self) -> bool:
        """True if any frontline engine or the middle-man has a queued or running turn (#162b)."""
        pool = self.engine_pool
        if hasattr(pool, "any_busy"):
            frontline_busy = bool(pool.any_busy())
        else:
            frontline_busy = bool(pool.is_busy())
        return frontline_busy or self._middleman_busy()

    def _sync_cancel_hotkey(self) -> None:
        """Single place that drives Shift+Esc register/release from real busy state (#162b)."""
        hk = getattr(self, "cancel_hotkey", None)
        if hk is None:
            return
        hk.set_active(self._any_typed_prompt_busy())

    def cancel_prompts(self):
        self.engine_pool.cancel_active()
        if self.overlay is not None and not self._middleman_busy():
            self.overlay.set_cursor_state("idle")
        self._sync_cancel_hotkey()

    def cancel_all_typed_prompts(self):
        """Global Shift+Esc handler: cancels every busy frontline engine and the middle-man turn
        without touching orchestrator runs/workers or moving focus (#162b)."""
        pool = self.engine_pool
        if hasattr(pool, "cancel_all"):
            pool.cancel_all()
        else:
            pool.cancel_active()
        turns = self.middleman_turns
        if turns is not None and self._middleman_busy():
            turns.cancel()
        if self.overlay is not None and not self._middleman_busy():
            self.overlay.set_cursor_state("idle")
        self._sync_cancel_hotkey()

    # ---- response card ---------------------------------------------------

    def show_middleman_card(self, text: str) -> None:
        """Shows the middle-man's single sentence on the response card (#063 MM5b, decision 14).
        Suppressed while a frontline capsule turn is running or queued, so live progress is not
        stepped on (the sentence was already recorded into the timeline)."""
        clean = (text or "").strip()
        if not clean:
            return
        if self.turn_surface != "hud" and (self.turn_started_at is not None or self.queued_count > 0):
            return

        if self.hud is not None and self.hud.isVisible():
            self._place_response_card(anchor=self.hud.geometry())
        else:
            self._place_response_card(anchor=None)

        self.response_card.show_response(
            "middleman",
            clean,
            duration_sec=VISUAL_CONFIG.response_card_hold_sec,
        )

    def _card_details(self) -> dict:
        """Returns `{'exchange': ex, 'meta': self._card_meta}` when an exchange is tracked, else `{}` (#114 P4)."""
        if self._card_exchange_id:
            ex = self.thread.get(self._card_exchange_id)
            if ex is not None:
                return {"exchange": ex, "meta": self._card_meta}
        return {}

    def _render_progress(self):
        """Header shows live status; body keeps the latest answer so it stays readable while the queue drains."""
        if self.turn_surface == "hud":
            return

        engine = self.engine_pool.active_engine_key
        parts = []
        if self.turn_started_at is not None:
            parts.append(f"{self.turn_status} · {format_duration(time.time() - self.turn_started_at)}")
        elif self.turn_status:
            parts.append(self.turn_status)
        if self.queued_count:
            parts.append(f"{self.queued_count} queued")
        body = self.last_answer or self.turn_status or "Thinking..."
        self.response_card.show_response(engine, body, duration_sec=0, status=" · ".join(parts), **self._card_details())

    def _on_turn_started(self, engine_name: str, context=None):
        self._sync_cancel_hotkey()
        self.turn_started_at = time.time()
        self.turn_status = "Thinking..."
        self.turn_surface = getattr(context, "surface", "capsule") if context is not None else "capsule"
        if self.overlay is not None:
            self.overlay.set_cursor_state("thinking", elapsed=0.0)
        if self.turn_surface != "hud":
            if context is not None and not self.last_answer:
                self._card_exchange_id = context.exchange_id
                self._card_meta = ""
            self.elapsed_timer.start()
            self._render_progress()
        else:
            self.elapsed_timer.stop()
            if (
                self.response_card.isVisible()
                and not self.response_card.auto_hide_timer.isActive()
                and self.response_card.fade_animation.state() != QPropertyAnimation.State.Running
            ):
                if self.last_answer:
                    self._reshow_last_answer(engine_name)
                else:
                    self.response_card.dismiss()
        if context is not None:
            self.thread.mark_started(context)

    def _on_status_changed(self, engine_name: str, status: str):
        self.turn_status = status
        if self.turn_started_at is not None and self.turn_surface != "hud":
            self._render_progress()
        self.thread.set_status(engine_name, status)

    def _on_queue_changed(self, engine_name: str, pending: int):
        self.queued_count = pending
        self._sync_cancel_hotkey()
        if self.turn_surface == "hud":
            if (
                self.turn_started_at is None
                and not pending
                and self.response_card.isVisible()
                and not self.response_card.auto_hide_timer.isActive()
                and self.response_card.fade_animation.state() != QPropertyAnimation.State.Running
            ):
                if self.last_answer:
                    self._reshow_last_answer(engine_name)
                else:
                    self.response_card.dismiss()
            return
        if self.turn_started_at is not None or pending:
            self._render_progress()
        elif (self.response_card.isVisible() and not self.response_card.auto_hide_timer.isActive()
                and self.response_card.fade_animation.state() != QPropertyAnimation.State.Running):
            # Nothing running or queued, but the card is still in live-progress mode (for example the
            # queue was cancelled after an answer). Hold what it shows, then fade.
            # A card already holding an answer is left alone: Claude shows its answer before the
            # turn's `result`, so this update arrives after the answer and must not keep the card up.
            if self.last_answer:
                self._reshow_last_answer(engine_name)
            else:
                if not self.response_card.header_label.isHidden():
                    self._card_exchange_id = None
                    self._card_meta = ""
                self.response_card.show_response(engine_name, "Cancelled.",
                                                 duration_sec=VISUAL_CONFIG.response_card_hold_sec,
                                                 **self._card_details())

    def _reshow_last_answer(self, engine_name: str) -> None:
        """Holds the last answer again, as a card that was left in live-progress mode needs. When the
        card is still showing that very answer with a line and a click ([DEEPER], #063 MM9), they
        stay: a pointer resting on the card pauses its hold, and this must not take the line away
        from under it. Anything else (real progress, another turn) goes through show_response alone
        and so clears them."""
        card = self.response_card
        keep = {}
        current = card.action()
        if current is not None and card.body_text() == self.last_answer:
            keep = {"action_text": current[0], "on_action": current[1]}
        card.show_response(engine_name, self.last_answer,
                           duration_sec=VISUAL_CONFIG.response_card_hold_sec, **keep, **self._card_details())

    def _finish_turn(self):
        self.elapsed_timer.stop()
        self.turn_started_at = None
        self.turn_status = ""
        if self.overlay is not None and not self._middleman_busy():
            self.overlay.set_cursor_state("idle")

    # ---- transcript ------------------------------------------------------

    def _record_turn(self, engine_name: str, context: Optional[TurnContext], *,
                     reply: str = "", parsed=None, commands=None,
                     error: Optional[str] = None, outcome: str = OUTCOME_ANSWERED):
        """
        Writes this turn's record and archives its screenshot (#032). Called after the card and
        the overlay commands, so nothing the user sees waits on the disk, and guarded twice: the
        recorder never raises by contract, and a mistake here must still not break the turn.
        """
        if context is None:
            return None
        try:
            engine = self.engine_pool.engines.get(engine_name)
            record = TurnRecord(
                engine=engine_name,
                model=engine.model if engine else "",
                effort=engine.effort if engine else None,
                prompt=context.prompt,
                outcome=context.outcome or outcome,
                error=error,
                reply=reply,
                display_text=parsed.display_text if parsed is not None else "",
                tags=parsed,
                coordinate_grid=coordinate_grid_for(engine_name),
                overlay_commands=list(commands or []),
                capture=context.capture,
                submitted_at=context.submitted_at,
                id=context.exchange_id,
            )
            self.recorder.record(record, context)
            self.turn_recorded.emit(record.to_json_dict())
            return record  # its screenshot_path says where the recorder put the capture
        except Exception as e:
            print(f"[Shadow Cursor] Could not record the {engine_name} turn: {e}", flush=True)
            return None

    def _on_engine_done(self, engine_name: str, response_text: str, context=None):
        self._sync_cancel_hotkey()
        elapsed = time.time() - self.turn_started_at if self.turn_started_at else None
        is_hud_turn = (
            getattr(context, "surface", "capsule") == "hud"
            if context is not None
            else self.turn_surface == "hud"
        )
        self.turn_surface = "hud" if is_hud_turn else "capsule"
        self._finish_turn()

        parsed = parse_reply_tags(response_text, allow_elevation=self.allow_model_elevation,
                                  allow_deeper=self.allow_deeper)
        # [DEEPER] (#063 MM9): acted on only with a controller and a context, and [ELEVATE] wins
        # (decision 15). The tag is already stripped from the text either way.
        deeper = bool(parsed.deeper and not parsed.elevate and context is not None
                      and self.middleman_turns is not None)
        # Where the screenshot is by the time the hand-off starts: the recording below moves it
        deeper_capture = [context.capture if context is not None else None]
        if not parsed.found_tag:
            print(f"[Shadow Cursor] {engine_name} reply had no tags; showing text only", flush=True)
        capture = context.capture if context is not None else None
        commands = build_overlay_commands(parsed, capture,
                                          guidance_duration_sec=VISUAL_CONFIG.guidance_duration_sec,
                                          point_dwell_sec=ANIMATION_CONFIG.default_dwell_sec,
                                          coordinate_grid=coordinate_grid_for(engine_name))
        if self.command_queue is not None:
            for command in commands:
                put_owned(self.command_queue, Owner.FRONTLINE, command)
        summary = ""
        if commands:
            summary = ", ".join(self._describe_command(command) for command in commands)
            print(f"[Shadow Cursor] Overlay: {summary}", flush=True)

        card_carries_offer = False  # the capsule card's line, which a card of another kind can't hold
        if not is_hud_turn:
            self.last_answer = parsed.display_text
            if context is not None:
                ex = self.thread.get(context.exchange_id)
                if ex is not None:
                    self._card_exchange_id = context.exchange_id
                    self._card_meta = (
                        format_part_header(Part(kind="reply", agent=ex.target, form="short", shown_on="card", duration_sec=elapsed))
                        if self.last_answer else ""
                    )
            if self.queued_count:
                self.turn_status = "Waiting for next prompt..."
                self._render_progress()
            elif not self.last_answer:
                # Tags-only reply: the drawings (and any banner) say it, so no card (user decision, backlog #015)
                self.response_card.dismiss()
            else:
                card_details = self._card_details()
                card_action = {}
                if deeper:
                    card_action = self._deeper_card_action(context, parsed.display_text, deeper_capture)
                    card_carries_offer = True
                card_kwargs = dict(card_action)
                if card_details:
                    card_kwargs.update(card_details)
                elif elapsed is not None:
                    card_kwargs["status"] = format_duration(elapsed)
                self.response_card.show_response(engine_name, self.last_answer,
                                                 duration_sec=VISUAL_CONFIG.response_card_hold_sec,
                                                 **card_kwargs)

        if parsed.elevate and context is not None:
            # [ELEVATE] (decision 15; only parsed with the flag on): this turn's prompt and
            # capture go to the orchestrator. Staged first: _record_turn archives the capture.
            if is_hud_turn:
                hud_anchor = (
                    self.hud.geometry()
                    if self.hud is not None
                    else (0, 0, HUD_CONFIG.width, HUD_CONFIG.bar_height + HUD_CONFIG.panel_height)
                )
                self._place_response_card(anchor=hud_anchor)
            self._start_hand_off(context.prompt, capture.path if capture is not None else None,
                                 preface=parsed.display_text, stage=True)

        record = self._record_turn(engine_name, context, reply=response_text, parsed=parsed,
                                   commands=commands, outcome=OUTCOME_ANSWERED)
        deeper_capture[0] = self._capture_now(deeper_capture[0], record)
        if context is not None:
            shown_on = "panel" if getattr(context, "surface", "capsule") == "hud" else "card"
            note = summary if not parsed.display_text else ""
            if deeper and not self.auto_deeper and not card_carries_offer:
                # No card line to click (a HUD turn, or a capsule turn whose card is the progress
                # card or was dismissed): the short part says the longer answer can be had
                note = f"{note} \u00b7 {DEEPER_HUD_NOTE}" if note else DEEPER_HUD_NOTE
            self.thread.add_reply(
                context,
                parsed.display_text,
                shown_on=shown_on,
                note=note,
                duration_sec=elapsed,
            )
            if deeper and self.auto_deeper:
                # After the short answer is shown, pointed and recorded, exactly as an untagged one
                if not self._start_deeper(context, parsed.display_text, deeper_capture[0]):
                    self._withdraw_card_line(DEEPER_CARD_COMING)  # nothing is coming: take the line back

    # ---- [DEEPER] (#063 MM9) ---------------------------------------------

    @staticmethod
    def _capture_now(capture: Optional[ScreenCapture], record) -> Optional[ScreenCapture]:
        """`capture` where the recorder left it: the recording moves the file to the archive, and
        `context.capture` keeps the old path. Unchanged when nothing moved (no record, archiving
        failed, or recording and archiving are off)."""
        path = getattr(record, "screenshot_path", None)
        if capture is None or not path or path == capture.path:
            return capture
        return replace(capture, path=path)

    def _start_deeper(self, context, short_answer: str, capture: Optional[ScreenCapture]) -> bool:
        """Hands the exchange to the middle-man's controller, once per exchange. True when it started."""
        turns = self.middleman_turns
        if turns is None or context is None or context.exchange_id in self._deeper_started:
            return False
        try:
            started = bool(turns.submit_deeper(context, short_answer, capture=capture))
        except Exception as e:  # noqa: BLE001 -- the short answer stands whatever happens here
            print(f"[Shadow Cursor] The longer answer couldn't be started: {e}", flush=True)
            return False
        if started:
            self._deeper_started.add(context.exchange_id)
        return started

    def _withdraw_card_line(self, text: str) -> None:
        """Takes the card's action line off when it is `text` (the answer stays up)."""
        current = self.response_card.action()
        if current is not None and current[0] == text:
            self.response_card.clear_action()

    def _open_hud(self) -> None:
        """Summons the HUD, with no new text and no window to give focus back to: the click comes
        up to 15 s (longer while the card is hovered) after the question, so the window the capsule
        remembered may no longer be the user's. `summon` reads the foreground window itself, which is
        the user's, since the card never takes focus, and skips Shadow Cursor's own windows."""
        if self.hud is None:
            return
        try:
            self.hud.summon()
        except Exception as e:  # noqa: BLE001
            print(f"[Shadow Cursor] The HUD couldn't be opened: {e}", flush=True)

    def _deeper_card_action(self, context, short_answer: str, capture_holder: list) -> dict:
        """The response card's extra line and click for a tagged capsule answer (decisions 9, 10).
        `capture_holder[0]` is read at click time: with the setting off the click comes after the
        recording moved the screenshot."""
        if self.auto_deeper:
            return {"action_text": DEEPER_CARD_COMING, "on_action": self._open_hud}

        def start_and_open() -> None:
            self._start_deeper(context, short_answer, capture_holder[0])
            self._open_hud()

        return {"action_text": DEEPER_CARD_AVAILABLE, "on_action": start_and_open}

    @staticmethod
    def _describe_command(command: dict) -> str:
        action = command.get("action")
        if action == "cursor":
            return f"point ({command['x']}, {command['y']}) \"{command['label']}\""
        if action == "cursors":
            return f"{len(command['markers'])} marker(s)"
        if action == "highlight":
            return f"{len(command['regions'])} highlight(s)"
        if action == "shapes":
            return f"{len(command['shapes'])} shape(s)"
        if action == "caption":
            return f"caption \"{command['text'][:40]}\""
        return str(action)

    def _on_engine_error(self, engine_name: str, error_text: str, context=None):
        self._sync_cancel_hotkey()
        is_hud_turn = (
            getattr(context, "surface", "capsule") == "hud"
            if context is not None
            else self.turn_surface == "hud"
        )
        self.turn_surface = "hud" if is_hud_turn else "capsule"
        self._finish_turn()
        if not is_hud_turn:
            if context is not None:
                ex = self.thread.get(context.exchange_id)
                if ex is not None:
                    self._card_exchange_id = context.exchange_id
                    self._card_meta = format_part_header(Part(kind="error", agent=ex.target))
            if self.queued_count:
                self.last_answer = f"Error: {error_text}"
                self._render_progress()
            else:
                self.response_card.show_response(engine_name, f"Error: {error_text}",
                                                 duration_sec=VISUAL_CONFIG.response_card_error_hold_sec,
                                                 **self._card_details())
        # The context carries which ending it was: error, timeout or a cancelled running turn
        self._record_turn(engine_name, context, error=error_text, outcome=OUTCOME_ERROR)
        if context is not None:
            self.thread.add_error(context, error_text, context.outcome or OUTCOME_ERROR)

    def _on_turn_discarded(self, engine_name: str, context=None):
        """A queued prompt dropped by Shift + Esc: recorded, with nothing shown (#032)."""
        self._sync_cancel_hotkey()
        self._record_turn(engine_name, context, error="Cancelled while queued.",
                          outcome=OUTCOME_CANCELLED)
        if context is not None:
            self.thread.add_error(context, "Cancelled while queued.", OUTCOME_CANCELLED)

    def eventFilter(self, obj, event):
        if (
            event.type() == QEvent.Type.KeyPress
            and event.key() == Qt.Key.Key_Tab
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
            and obj in (getattr(self, "model_btn", None), getattr(self, "send_btn", None))
        ):
            self.cycle_model()
            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        modifiers = event.modifiers()

        if key == Qt.Key.Key_Tab:
            self.cycle_model()
            event.accept()
            return

        if is_hand_off_key(key, modifiers):
            self.hand_off_prompt()
            event.accept()
            return

        if is_screenshot_toggle_key(key, modifiers):
            self.toggle_screenshot()
            event.accept()
            return

        if is_submit_key(key, modifiers):
            self.submit_prompt()
            event.accept()
            return

        if key == Qt.Key.Key_Escape and (modifiers & Qt.KeyboardModifier.ShiftModifier):
            self.cancel_prompts()
            event.accept()
            return

        if key == Qt.Key.Key_Escape:
            self.hide_bar(restore_focus=True)
            event.accept()
            return

        super().keyPressEvent(event)
    def _hit_resize_edge(self, pos: QPoint) -> Optional[str]:
        m = CAPSULE_CONFIG.resize_margin
        w = self.width()
        x = pos.x()
        if 0 <= x < m:
            return "left"
        if w - m <= x <= w:
            return "right"
        return None

    def _set_resize_cursor(self, on: bool) -> None:
        if on:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            if hasattr(self, "container"):
                self.container.setCursor(Qt.CursorShape.SizeHorCursor)
        else:
            self.unsetCursor()
            if hasattr(self, "container"):
                self.container.unsetCursor()

    def _handle_mouse_press(self, local_pos: QPoint, global_pos: QPoint, button: Qt.MouseButton) -> bool:
        if button != Qt.MouseButton.LeftButton:
            return False
        edge = self._hit_resize_edge(local_pos)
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
            self.leash_timer.stop()
            self._set_resize_cursor(True)
            return True
        return False

    def _end_drag(self) -> None:
        if self._resize_edge is not None:
            self.leash_state.current_x = float(self.x())
            self.leash_state.current_y = float(self.y())
            self.leash_state.target_x = float(self.x())
            self.leash_state.target_y = float(self.y())
            self.leash_timer.start(16)
            save_capsule_width(self.state_path, self.width())
            self._resize_edge = None
            self.presence.restart_hold()

    def _handle_mouse_move(self, local_pos: QPoint, global_pos: QPoint, buttons: Qt.MouseButton) -> bool:
        if self._resize_edge is not None:
            if not (buttons & Qt.MouseButton.LeftButton):
                self._end_drag()
                self._set_resize_cursor(self._hit_resize_edge(local_pos) is not None)
                return False
            dx = global_pos.x() - self._resize_start_global.x()
            x0, y0, w0, h0 = self._resize_start_rect
            if self._resize_edge == "right":
                raw_w = w0 + dx
            else:
                raw_w = w0 - dx

            try:
                from src.hud import monitor_rect_for_point
                sx, sy, sw, sh = monitor_rect_for_point(x0 + w0 // 2, y0 + h0 // 2)
            except Exception:
                sx, sy, sw, sh = get_virtual_screen_geometry()

            min_w = CAPSULE_CONFIG.min_width
            max_w = min(CAPSULE_CONFIG.max_width, sw - 20)
            new_w = max(min_w, min(raw_w, max_w))

            if self._resize_edge == "right":
                new_x = x0
            else:
                new_x = x0 + w0 - new_w

            self._width = new_w
            self.setFixedWidth(new_w)
            self.move(new_x, self.y())
            self._update_input_height()
            self._set_resize_cursor(True)
            return True

        edge = self._hit_resize_edge(local_pos)
        self._set_resize_cursor(edge is not None)
        return edge is not None

    def _handle_mouse_release(self, local_pos: QPoint, global_pos: QPoint, button: Qt.MouseButton) -> bool:
        if button != Qt.MouseButton.LeftButton:
            return False
        if self._resize_edge is not None:
            self._end_drag()
            edge = self._hit_resize_edge(local_pos)
            self._set_resize_cursor(edge is not None)
            return True
        return False

    def _handle_container_mouse_press(self, event: QMouseEvent) -> bool:
        return self._handle_mouse_press(event.position().toPoint(), event.globalPosition().toPoint(), event.button())

    def _handle_container_mouse_move(self, event: QMouseEvent) -> bool:
        return self._handle_mouse_move(event.position().toPoint(), event.globalPosition().toPoint(), event.buttons())

    def _handle_container_mouse_release(self, event: QMouseEvent) -> bool:
        return self._handle_mouse_release(event.position().toPoint(), event.globalPosition().toPoint(), event.button())

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._handle_mouse_press(event.position().toPoint(), event.globalPosition().toPoint(), event.button()):
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._handle_mouse_move(event.position().toPoint(), event.globalPosition().toPoint(), event.buttons()):
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._handle_mouse_release(event.position().toPoint(), event.globalPosition().toPoint(), event.button()):
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        self._set_resize_cursor(False)
        super().leaveEvent(event)

