"""
Universal Modular Base Dashboard Widget Chassis (Phase 1, #044).
Implements WidgetHeader, ResizeHandle, BaseDashboardWidget, and SampleMetricWidget
following the Nocturne design language and UI Nomenclature.
"""

from typing import Optional
from PyQt6.QtCore import Qt, QPoint, QPointF, QRect, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QFont
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolButton,
    QGraphicsDropShadowEffect,
)

from src.config import DASHBOARD_CONFIG, NOCTURNE_PALETTE


class GripHandle(QWidget):
    """6-dot vector drag grip handle drawn cleanly via QPainter."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(14, 20)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setToolTip("Drag to move widget")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        dot_color = QColor(233, 233, 237, 95)
        painter.setBrush(QBrush(dot_color))
        painter.setPen(Qt.PenStyle.NoPen)

        # 2 columns of 3 dots
        col_xs = [3.5, 9.5]
        row_ys = [4.5, 9.5, 14.5]
        r = 1.3
        for cx in col_xs:
            for cy in row_ys:
                painter.drawEllipse(QPointF(cx, cy), r, r)


class ResizeHandle(QWidget):
    """
    Edge and corner resize handle supporting 8-direction resizing.
    Dynamically resizes parent BaseDashboardWidget respecting card_min_width and card_min_height.
    """

    def __init__(self, direction: str, parent_widget: "BaseDashboardWidget"):
        super().__init__(parent_widget)
        self.direction = direction
        self.parent_widget = parent_widget
        self._is_resizing = False
        self._start_global_pos = QPoint()
        self._start_geom = QRect()

        cursors = {
            "left": Qt.CursorShape.SizeHorCursor,
            "right": Qt.CursorShape.SizeHorCursor,
            "top": Qt.CursorShape.SizeVerCursor,
            "bottom": Qt.CursorShape.SizeVerCursor,
            "top_left": Qt.CursorShape.SizeFDiagCursor,
            "bottom_right": Qt.CursorShape.SizeFDiagCursor,
            "top_right": Qt.CursorShape.SizeBDiagCursor,
            "bottom_left": Qt.CursorShape.SizeBDiagCursor,
        }
        self.setCursor(cursors.get(direction, Qt.CursorShape.ArrowCursor))

    def paintEvent(self, event):
        if self.direction == "bottom_right":
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            pen = QPen(QColor(233, 233, 237, 70), 1.0)
            painter.setPen(pen)
            w, h = self.width(), self.height()
            for offset in (3, 6, 9):
                painter.drawLine(w - offset, h - 2, w - 2, h - offset)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.parent_widget.elevate()
            self._is_resizing = True
            self._start_global_pos = event.globalPosition().toPoint()
            self._start_geom = self.parent_widget.geometry()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._is_resizing:
            delta = event.globalPosition().toPoint() - self._start_global_pos
            min_w = DASHBOARD_CONFIG.card_min_width
            min_h = (
                self.parent_widget.header.height()
                if self.parent_widget.is_collapsed
                else DASHBOARD_CONFIG.card_min_height
            )

            new_x = self._start_geom.x()
            new_y = self._start_geom.y()
            new_w = self._start_geom.width()
            new_h = self._start_geom.height()

            if "right" in self.direction:
                new_w = max(min_w, self._start_geom.width() + delta.x())
            elif "left" in self.direction:
                cand_w = self._start_geom.width() - delta.x()
                new_w = max(min_w, cand_w)
                new_x = self._start_geom.x() + (self._start_geom.width() - new_w)

            if not self.parent_widget.is_collapsed:
                if "bottom" in self.direction:
                    new_h = max(min_h, self._start_geom.height() + delta.y())
                elif "top" in self.direction:
                    cand_h = self._start_geom.height() - delta.y()
                    new_h = max(min_h, cand_h)
                    new_y = self._start_geom.y() + (self._start_geom.height() - new_h)

            self.parent_widget.setGeometry(new_x, new_y, new_w, new_h)
            self.parent_widget.clamp_to_bounds()
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._is_resizing = False
            event.accept()


class WidgetHeader(QWidget):
    """
    Draggable header bar with GripHandle, LeadingSlot (icon, title, status badge),
    and TrailingSlot (HeaderActionGroup, CollapseToggle, CloseButton).
    """

    def __init__(self, parent_widget: "BaseDashboardWidget"):
        super().__init__(parent_widget)
        self.parent_widget = parent_widget
        self.setFixedHeight(38)
        self._is_dragging = False
        self._drag_start_pos = QPoint()
        self._widget_start_pos = QPoint()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(8)

        # 1. Grip handle
        self.grip = GripHandle(self)
        layout.addWidget(self.grip)

        # 2. LeadingSlot: Icon, Title, Badge
        self.icon_label = QLabel("✦", self)
        self.icon_label.setStyleSheet("color: #9184d9; font-size: 11pt; font-weight: bold;")
        layout.addWidget(self.icon_label)

        self.title_label = QLabel("Widget", self)
        self.title_label.setStyleSheet(
            "color: #e9e9ed; font-family: 'Segoe UI'; font-size: 10.5pt; font-weight: 600;"
        )
        layout.addWidget(self.title_label)

        self.badge_label = QLabel("", self)
        self.badge_label.setStyleSheet(
            "QLabel { background-color: rgba(145, 132, 217, 0.18); color: #d2cefd; "
            "border: 1px solid rgba(145, 132, 217, 0.32); border-radius: 8px; "
            "padding: 1px 7px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 600; }"
        )
        self.badge_label.hide()
        layout.addWidget(self.badge_label)

        layout.addStretch(1)

        # 3. TrailingSlot: HeaderActionGroup, CollapseToggle, CloseButton
        self.action_group = QWidget(self)
        self.action_layout = QHBoxLayout(self.action_group)
        self.action_layout.setContentsMargins(0, 0, 0, 0)
        self.action_layout.setSpacing(4)
        layout.addWidget(self.action_group)

        self.collapse_btn = QPushButton("▲", self)
        self.collapse_btn.setFixedSize(22, 22)
        self.collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse_btn.setToolTip("Collapse / Expand")
        self.collapse_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: rgba(233, 233, 237, 0.7); "
            "font-size: 9pt; border-radius: 4px; } "
            "QPushButton:hover { background: rgba(233, 233, 237, 0.12); color: #ffffff; }"
        )
        self.collapse_btn.clicked.connect(self.parent_widget.toggle_collapse)
        layout.addWidget(self.collapse_btn)

        self.close_btn = QPushButton("✕", self)
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Close")
        self.close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: rgba(233, 233, 237, 0.7); "
            "font-size: 9pt; border-radius: 4px; } "
            "QPushButton:hover { background: rgba(220, 127, 116, 0.35); color: #dc7f74; }"
        )
        self.close_btn.clicked.connect(self.parent_widget.close)
        layout.addWidget(self.close_btn)

    def set_title(self, title: str, icon_name: str = "", badge_text: str = ""):
        self.title_label.setText(title)
        if icon_name:
            self.icon_label.setText(icon_name)
            self.icon_label.show()
        if badge_text:
            self.badge_label.setText(badge_text)
            self.badge_label.show()
        else:
            self.badge_label.hide()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.parent_widget.elevate()
            self._is_dragging = True
            self._drag_start_pos = event.globalPosition().toPoint()
            self._widget_start_pos = self.parent_widget.pos()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._is_dragging:
            delta = event.globalPosition().toPoint() - self._drag_start_pos
            new_pos = self._widget_start_pos + delta
            self.parent_widget.move(new_pos)
            self.parent_widget.clamp_to_bounds()
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._is_dragging = False
            event.accept()


class BaseDashboardWidget(QWidget):
    """
    Universal modular widget chassis with Nocturne obsidian glass styling,
    smooth header dragging, 8-direction edge/corner resizing, elevation, and collapse.
    """

    widget_closed = pyqtSignal()
    widget_shown = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None, widget_id: str = "widget", display_name: str = "Widget"):
        super().__init__(parent)
        self.widget_id = widget_id
        self.widget_display_name = display_name
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.resize(DASHBOARD_CONFIG.card_min_width + 80, DASHBOARD_CONFIG.card_min_height + 60)
        self.setMinimumSize(DASHBOARD_CONFIG.card_min_width, DASHBOARD_CONFIG.card_min_height)

        self.is_collapsed = False
        self._expanded_height = self.height()

        # Inner layout
        self.card_layout = QVBoxLayout(self)
        self.card_layout.setContentsMargins(1, 1, 1, 1)
        self.card_layout.setSpacing(0)

        # Header
        self.header = WidgetHeader(self)
        self.card_layout.addWidget(self.header)

        # Content slot
        self.content_slot = QWidget(self)
        self.content_layout = QVBoxLayout(self.content_slot)
        self.content_layout.setContentsMargins(12, 6, 12, 12)
        self.content_layout.setSpacing(8)
        self.card_layout.addWidget(self.content_slot, 1)

        # 8 resize handles
        self.resize_handles = {
            dir_name: ResizeHandle(dir_name, self)
            for dir_name in [
                "top",
                "bottom",
                "left",
                "right",
                "top_left",
                "top_right",
                "bottom_left",
                "bottom_right",
            ]
        }
        self._update_handle_geometries()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Nocturne card styling: 14px rounded rectangle with hairline border
        bg_color = QColor(32, 34, 48, int(255 * 0.94))
        border_color = QColor(233, 233, 237, int(255 * 0.16))

        rect = self.rect().adjusted(1, 1, -1, -1)
        radius = DASHBOARD_CONFIG.card_corner_radius

        painter.setBrush(QBrush(bg_color))
        painter.setPen(QPen(border_color, 1.0))
        painter.drawRoundedRect(rect, radius, radius)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_handle_geometries()

    def _update_handle_geometries(self):
        w = self.width()
        h = self.height()
        t = 6
        c = 14

        if self.is_collapsed:
            self.resize_handles["left"].setGeometry(0, 0, t, h)
            self.resize_handles["right"].setGeometry(w - t, 0, t, h)
            for d in ["top", "bottom", "top_left", "top_right", "bottom_left", "bottom_right"]:
                self.resize_handles[d].setGeometry(0, 0, 0, 0)
            return

        self.resize_handles["top"].setGeometry(c, 0, max(0, w - 2 * c), t)
        self.resize_handles["bottom"].setGeometry(c, h - t, max(0, w - 2 * c), t)
        self.resize_handles["left"].setGeometry(0, c, t, max(0, h - 2 * c))
        self.resize_handles["right"].setGeometry(w - t, c, t, max(0, h - 2 * c))
        self.resize_handles["top_left"].setGeometry(0, 0, c, c)
        self.resize_handles["top_right"].setGeometry(w - c, 0, c, c)
        self.resize_handles["bottom_left"].setGeometry(0, h - c, c, c)
        self.resize_handles["bottom_right"].setGeometry(w - c, h - c, c, c)

    def set_content(self, widget: QWidget):
        """Replaces existing content inside ContentSlot with the given widget."""
        while self.content_layout.count():
            item = self.content_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.content_layout.addWidget(widget)

    def toggle_collapse(self):
        """Toggles between expanded card and compact anchored header pill."""
        if not self.is_collapsed:
            self.is_collapsed = True
            self._expanded_height = self.height()
            self.content_slot.hide()
            header_h = self.header.height()
            self.setMinimumHeight(header_h)
            self.setMaximumHeight(header_h)
            self.resize(self.width(), header_h)
            self.header.collapse_btn.setText("▼")
            self._update_handle_geometries()
        else:
            self.is_collapsed = False
            self.content_slot.show()
            self.setMinimumHeight(DASHBOARD_CONFIG.card_min_height)
            self.setMaximumHeight(16777215)
            self.resize(self.width(), max(DASHBOARD_CONFIG.card_min_height, self._expanded_height))
            self.header.collapse_btn.setText("▲")
            self._update_handle_geometries()
            self.clamp_to_bounds()

    def set_title(self, title: str, icon_name: str = "", badge_text: str = ""):
        self.header.set_title(title, icon_name, badge_text)

    def clamp_to_rect(self, rect: QRect):
        """Clamps position and size to stay fully visible inside the given boundary rect."""
        w = max(DASHBOARD_CONFIG.card_min_width, min(self.width(), rect.width()))
        min_h = self.header.height() if self.is_collapsed else DASHBOARD_CONFIG.card_min_height
        h = max(min_h, min(self.height(), rect.height()))

        x = max(rect.left(), min(self.x(), rect.right() - w + 1))
        y = max(rect.top(), min(self.y(), rect.bottom() - h + 1))

        self.setGeometry(x, y, w, h)

    def clamp_to_bounds(self):
        """Clamps to canvas bounds, keeping widget below the TopBar and inside screen margins."""
        if self.parent() and hasattr(self.parent(), "clamp_widget"):
            self.parent().clamp_widget(self)
        elif self.parent():
            parent_rect = QRect(
                0,
                DASHBOARD_CONFIG.topbar_height,
                self.parent().width(),
                max(0, self.parent().height() - DASHBOARD_CONFIG.topbar_height),
            )
            self.clamp_to_rect(parent_rect)

    def elevate(self):
        """Brings this widget to the top of the z-order on the parent canvas."""
        self.raise_()
        if self.parent() and hasattr(self.parent(), "elevate_widget"):
            self.parent().elevate_widget(self)

    def mousePressEvent(self, event):
        self.elevate()
        super().mousePressEvent(event)

    def closeEvent(self, event):
        self.widget_closed.emit()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.widget_closed.emit()
        super().hideEvent(event)

    def showEvent(self, event):
        self.widget_shown.emit()
        super().showEvent(event)

    def summon(self):
        """Brings this widget back onto the screen, unhides it, and elevates it."""
        self.show()
        self.raise_()
        self.elevate()
        self.clamp_to_bounds()


class SampleMetricWidget(BaseDashboardWidget):
    """
    Concrete reference widget that populates ContentSlot with sample metrics and buttons
    to verify slotting, dragging, resizing, and collapsing.
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent, widget_id="status", display_name="Status")
        self.set_title("System Status", "✦", "LIVE")

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(10)

        metrics = [
            ("Swarm Agents", "2 active (Worker-1, Worker-2)"),
            ("Active Model", "agy · gemini-3.8-flash-medium"),
            ("Session Tokens", "48.6k tokens · 02:41 elapsed"),
            ("Stage Mode", "Full Shadow Dashboard (Alt+F2)"),
        ]
        for label_text, val_text in metrics:
            row = QHBoxLayout()
            lbl = QLabel(label_text)
            lbl.setStyleSheet("color: rgba(233, 233, 237, 0.55); font-size: 9.5pt; font-family: 'Segoe UI';")
            val = QLabel(val_text)
            val.setStyleSheet("color: #e9e9ed; font-size: 9.5pt; font-weight: 500; font-family: 'Segoe UI';")
            row.addWidget(lbl)
            row.addStretch()
            row.addWidget(val)
            layout.addLayout(row)

        layout.addStretch()

        btn_row = QHBoxLayout()
        btn_refresh = QPushButton("Refresh")
        btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_refresh.setStyleSheet(
            "QPushButton { background-color: rgba(145, 132, 217, 0.18); color: #d2cefd; "
            "border: 1px solid rgba(145, 132, 217, 0.32); border-radius: 6px; padding: 5px 12px; "
            "font-size: 9pt; font-family: 'Segoe UI'; font-weight: 500; } "
            "QPushButton:hover { background-color: rgba(145, 132, 217, 0.28); }"
        )
        btn_inspect = QPushButton("Inspect Details")
        btn_inspect.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_inspect.setStyleSheet(
            "QPushButton { background-color: rgba(233, 233, 237, 0.08); color: #e9e9ed; "
            "border: 1px solid rgba(233, 233, 237, 0.16); border-radius: 6px; padding: 5px 12px; "
            "font-size: 9pt; font-family: 'Segoe UI'; } "
            "QPushButton:hover { background-color: rgba(233, 233, 237, 0.14); }"
        )
        btn_row.addWidget(btn_refresh)
        btn_row.addWidget(btn_inspect)
        layout.addLayout(btn_row)

        self.set_content(container)
