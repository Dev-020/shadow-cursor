"""
The outline the HUD shows while its width is dragged (#157).

A width step re-wraps every loaded card, which froze the app for long threads. So the HUD keeps its
size while the button is down, this window shows the rectangle it would take, and the HUD is set to
it once on release. It is click-through, never takes focus and is kept out of Shadow Cursor's own
screenshots (the project's Key Rules 1, 2 and 5).
"""

from __future__ import annotations

from PyQt6.QtCore import QRect, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QWidget

from src.overlay.protection import apply_layer_protection, protect_layer_handle
from src.theme import BORDER_WIDTH_FOCUS, COLOR_ACCENT_BASE


class ResizeOutline(QWidget):
    """
    A transparent window that paints only a rounded rectangle.

    `owner` owns it natively: Windows keeps an owned window above its owner, so restacking the HUD
    never hides the outline's edges behind it while the drag is narrower than the HUD.
    """

    def __init__(self, owner: QWidget, *, radius: float) -> None:
        super().__init__(owner)
        self._radius = float(radius)
        self.setObjectName("HudResizeOutline")
        apply_layer_protection(self)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowTransparentForInput)

    def show_at(self, rect: QRect) -> None:
        """Puts the outline on `rect` (global, logical pixels) and shows it without activating it."""
        self.setGeometry(rect)
        if not self.isVisible():
            self.show()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        protect_layer_handle(self)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(COLOR_ACCENT_BASE), float(BORDER_WIDTH_FOCUS)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        inset = BORDER_WIDTH_FOCUS / 2
        painter.drawRoundedRect(
            QRectF(self.rect()).adjusted(inset, inset, -inset, -inset), self._radius, self._radius
        )
        painter.end()
