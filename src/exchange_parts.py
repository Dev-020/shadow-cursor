"""Shared exchange widgets and formatters used by both the HUD reading panel and the capsule response card (#114 P4)."""

import math
import time
from datetime import datetime
from typing import Optional

from PyQt6.QtCore import QRectF, QSize, Qt
from PyQt6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from src.conversation import Exchange, Part, part_label
from src.theme import (
    BORDER_WIDTH_HAIRLINE,
    COLOR_FILL_HOVER,
    COLOR_FILL_TRACK,
    COLOR_LINE_DEFAULT,
    COLOR_TEXT_STRONG,
    COLOR_TEXT_TERTIARY,
    FONT_FAMILY_UI,
    FONT_SIZE_2XS,
    FONT_SIZE_LG,
    FONT_SIZE_XS,
    FONT_WEIGHT_MEDIUM,
    FONT_WEIGHT_STRONG,
    RADIUS_SM,
    RADIUS_XS,
    SPACE_2,
    SPACE_6,
)

_UI_FONT_CSS = ", ".join(f"'{f}'" for f in FONT_FAMILY_UI)


def draw_camera_glyph(
    painter: QPainter,
    cx: float,
    cy: float,
    *,
    pen: QPen,
    lens_brush: QBrush | Qt.BrushStyle = Qt.BrushStyle.NoBrush,
    slash_pen: Optional[QPen] = None,
) -> None:
    """Shared camera icon painter used by `CameraMark` and `CameraToggleButton` (spec 7.4)."""
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    body = QRectF(cx - 6.5, cy - 3.2, 13.0, 8.8)
    painter.drawRoundedRect(body, float(RADIUS_XS), float(RADIUS_XS))
    top_path = QPainterPath()
    top_path.moveTo(cx - 3.2, cy - 3.2)
    top_path.lineTo(cx - 2.0, cy - 5.2)
    top_path.lineTo(cx + 2.0, cy - 5.2)
    top_path.lineTo(cx + 3.2, cy - 3.2)
    painter.drawPath(top_path)

    painter.setBrush(lens_brush)
    painter.drawEllipse(QRectF(cx - 2.3, cy - 1.1, 4.6, 4.6))

    if slash_pen is not None:
        painter.setPen(slash_pen)
        painter.drawLine(
            int(round(cx - 6.5)),
            int(round(cy + 6.0)),
            int(round(cx + 6.5)),
            int(round(cy - 6.0)),
        )


SURFACE_LABELS: dict[str, str] = {
    "capsule": "Capsule",
    "hud": "HUD",
}


def format_exchange_time(submitted_at: float) -> str:
    """Formats an epoch timestamp as local `HH:MM` (`--:--` when unset or invalid)."""
    if not submitted_at or submitted_at <= 0:
        return "--:--"
    try:
        return datetime.fromtimestamp(float(submitted_at)).strftime("%H:%M")
    except (ValueError, OSError, OverflowError):
        return "--:--"


def format_surface_chip(surface: str, engine: str) -> str:
    """Formats the small muted chip naming the prompt's surface and engine."""
    norm_surface = (surface or "capsule").strip().lower()
    surface_name = SURFACE_LABELS.get(norm_surface, surface.capitalize() if surface else "Capsule")
    clean_engine = (engine or "").strip()
    if clean_engine:
        return f"{surface_name} · {clean_engine}"
    return surface_name


def format_duration(seconds: float) -> str:
    """0 -> "0s"; 0 < s < 1 -> "<1s"; else whole seconds (floor) as "Xh Ym Zs", zero units left out:
    2 -> "2s", 62 -> "1m 2s", 60 -> "1m", 3604 -> "1h 4s", 3600 -> "1h", 3904 -> "1h 5m 4s".
    Negative or not finite -> "0s"."""
    if seconds is None:
        return "0s"
    try:
        s = float(seconds)
    except (ValueError, TypeError):
        return "0s"

    if not math.isfinite(s) or s <= 0.0:
        return "0s"

    if s < 1.0:
        return "<1s"

    total_sec = int(math.floor(s))
    hours = total_sec // 3600
    rem = total_sec % 3600
    minutes = rem // 60
    sec = rem % 60

    parts = []
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if sec > 0:
        parts.append(f"{sec}s")

    if not parts:
        return "0s"
    return " ".join(parts)


def format_part_header(part: Part) -> str:
    """Formats `part_label(part)` with optional duration after it."""
    base = part_label(part)
    if part.duration_sec is not None and part.duration_sec >= 0:
        return f"{base} · {format_duration(part.duration_sec)}"
    return base


def format_running_status(exchange: Exchange, now: Optional[float] = None) -> str:
    """Formats the live status line for a queued or running exchange."""
    if exchange.state == "queued":
        return "Queued"
    if exchange.state == "running":
        current = time.time() if now is None else float(now)
        ref = exchange.started_at if exchange.started_at is not None else exchange.submitted_at
        elapsed = max(0.0, current - ref) if ref and ref > 0 else 0.0
        status_text = (exchange.status or "").strip() or "Thinking..."
        return f"{status_text} · {format_duration(elapsed)}"
    return ""


class CameraMark(QLabel):
    """Small camera mark drawn with `QPainter` (no image files) when a screenshot accompanied a prompt."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__("📷", parent)
        self.setObjectName("ExchangeCameraMark")
        self.setFixedSize(16, 14)
        self.setToolTip("Screenshot attached")
        self.setStyleSheet(f"color: {COLOR_TEXT_TERTIARY}; background: transparent; border: none;")

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(16, 14)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # color.text.tertiary & color.fill.track
        pen = QPen(QColor(233, 233, 237, 140), 1.2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        draw_camera_glyph(
            painter,
            float(self.width()) / 2.0,
            float(self.height()) / 2.0,
            pen=pen,
            lens_brush=QBrush(QColor(233, 233, 237, 41)),  # color.fill.track (0.16)
        )
        painter.end()


def make_part_meta_label(parent: Optional[QWidget] = None) -> QLabel:
    """The muted part header label (`ExchangePartHeader`), without text."""
    lbl = QLabel("", parent)
    lbl.setObjectName("ExchangePartHeader")
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    lbl.setStyleSheet(
        f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XS}px; font-family: {_UI_FONT_CSS}; "
        f"font-weight: {FONT_WEIGHT_MEDIUM}; background: transparent; border: none;"
    )
    return lbl


class ExchangeHeader(QWidget):
    """The row (chip, camera mark, time) and prompt title for an exchange (#114 P4)."""

    def __init__(self, parent: Optional[QWidget] = None, *, selectable_title: bool = True) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(SPACE_6)

        # Prompt metadata & text row
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(SPACE_6)

        self.surface_chip = QLabel(self)
        self.surface_chip.setObjectName("ExchangeSurfaceChip")
        self.surface_chip.setTextFormat(Qt.TextFormat.PlainText)
        self.surface_chip.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; "
            f"background: {COLOR_FILL_HOVER}; "
            f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_DEFAULT}; "
            f"border-radius: {RADIUS_SM}px; padding: {SPACE_2}px {SPACE_6}px; "
            f"font-size: {FONT_SIZE_2XS}px; font-family: {_UI_FONT_CSS}; font-weight: {FONT_WEIGHT_STRONG};"
        )
        meta_row.addWidget(self.surface_chip)

        self.camera_mark = CameraMark(self)
        self.camera_mark.setVisible(False)
        meta_row.addWidget(self.camera_mark)

        meta_row.addStretch()

        self.time_label = QLabel(self)
        self.time_label.setObjectName("ExchangeTimeLabel")
        self.time_label.setTextFormat(Qt.TextFormat.PlainText)
        self.time_label.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_2XS}px; font-family: {_UI_FONT_CSS}; "
            "background: transparent; border: none;"
        )
        meta_row.addWidget(self.time_label)
        layout.addLayout(meta_row)

        self.prompt_label = QLabel(self)
        self.prompt_label.setObjectName("ExchangePromptLabel")
        self.prompt_label.setTextFormat(Qt.TextFormat.PlainText)
        self.prompt_label.setWordWrap(True)
        if selectable_title:
            self.prompt_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.prompt_label.setStyleSheet(
            f"color: {COLOR_TEXT_STRONG}; font-size: {FONT_SIZE_LG}px; font-family: {_UI_FONT_CSS}; "
            f"font-weight: {FONT_WEIGHT_STRONG}; background: transparent; border: none;"
        )
        layout.addWidget(self.prompt_label)

    def set_exchange(self, exchange: Exchange) -> None:
        self.surface_chip.setText(format_surface_chip(exchange.surface, exchange.engine))
        self.camera_mark.setText("📷" if exchange.has_screenshot else "")
        self.camera_mark.setVisible(bool(exchange.has_screenshot))
        self.time_label.setText(format_exchange_time(exchange.submitted_at))
        self.prompt_label.setText(exchange.prompt or "")
