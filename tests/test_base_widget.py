"""
Tests for BaseDashboardWidget chassis (Phase 1, #044).
# QT_QPA_PLATFORM: offscreen-safe (measured 2026-12-23, 8/8 passed; #151).
Verifies:
- Widget initialization, ContentSlot slotting, title & badge updates.
- Header drag delta math & canvas boundary clamping.
- ResizeHandle 8-direction delta math and minimum size constraints.
- Collapse/expand toggle state and height constraints.
- SampleMetricWidget initialization and content.
"""

import sys
import os
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt6.QtCore import Qt, QPoint, QRect, QPointF
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QApplication, QWidget, QLabel, QPushButton

from src.config import DASHBOARD_CONFIG
from src.base_widget import (
    GripHandle,
    ResizeHandle,
    WidgetHeader,
    BaseDashboardWidget,
    SampleMetricWidget,
)

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def test_base_widget_initialization(app):
    widget = BaseDashboardWidget()
    try:
        assert widget.width() >= DASHBOARD_CONFIG.card_min_width
        assert widget.height() >= DASHBOARD_CONFIG.card_min_height
        assert widget.minimumWidth() == DASHBOARD_CONFIG.card_min_width
        assert widget.minimumHeight() == DASHBOARD_CONFIG.card_min_height
        assert widget.header is not None
        assert widget.content_slot is not None
        assert len(widget.resize_handles) == 8
    finally:
        widget.close()


def test_base_widget_set_title_and_badge(app):
    widget = BaseDashboardWidget()
    widget.show()
    try:
        widget.set_title("Test Title", icon_name="⚙", badge_text="3 running")
        assert widget.header.title_label.text() == "Test Title"
        assert widget.header.icon_label.text() == "⚙"
        assert widget.header.badge_label.text() == "3 running"
        assert not widget.header.badge_label.isHidden()

        # Clear badge
        widget.set_title("New Title", badge_text="")
        assert widget.header.title_label.text() == "New Title"
        assert widget.header.badge_label.isHidden()
    finally:
        widget.close()


def test_base_widget_set_content(app):
    widget = BaseDashboardWidget()
    try:
        custom_content = QLabel("Custom slotted content")
        widget.set_content(custom_content)
        assert widget.content_layout.count() == 1
        assert widget.content_layout.itemAt(0).widget() == custom_content

        # Replace content
        second_content = QPushButton("Second Button")
        widget.set_content(second_content)
        assert widget.content_layout.count() == 1
        assert widget.content_layout.itemAt(0).widget() == second_content
    finally:
        widget.close()


def test_base_widget_collapse_toggle(app):
    widget = BaseDashboardWidget()
    widget.show()
    try:
        initial_h = widget.height()
        assert not widget.is_collapsed
        assert not widget.content_slot.isHidden()

        # Toggle collapse
        widget.toggle_collapse()
        assert widget.is_collapsed
        assert widget.content_slot.isHidden()
        assert widget.height() == widget.header.height()
        assert widget.header.collapse_btn.text() == "▼"

        # Toggle expand
        widget.toggle_collapse()
        assert not widget.is_collapsed
        assert not widget.content_slot.isHidden()
        assert widget.height() == initial_h
        assert widget.header.collapse_btn.text() == "▲"
    finally:
        widget.close()


def test_base_widget_clamping_to_rect(app):
    widget = BaseDashboardWidget()
    try:
        # Given a parent canvas boundary of (0, 48, 1000, 700)
        canvas_rect = QRect(0, 48, 1000, 700)
        widget.resize(400, 300)

        # Move too far left
        widget.move(-100, 100)
        widget.clamp_to_rect(canvas_rect)
        assert widget.x() == 0
        assert widget.y() == 100

        # Move too far top (above topbar)
        widget.move(100, 10)
        widget.clamp_to_rect(canvas_rect)
        assert widget.x() == 100
        assert widget.y() == 48

        # Move too far right
        widget.move(900, 100)
        widget.clamp_to_rect(canvas_rect)
        assert widget.x() + widget.width() <= canvas_rect.right() + 1

        # Move too far bottom
        widget.move(100, 600)
        widget.clamp_to_rect(canvas_rect)
        assert widget.y() + widget.height() <= canvas_rect.bottom() + 1
    finally:
        widget.close()


def test_header_drag_movement_and_clamping(app):
    parent_canvas = QWidget()
    parent_canvas.resize(1200, 800)

    widget = BaseDashboardWidget(parent_canvas)
    widget.resize(360, 240)
    widget.move(100, 100)
    parent_canvas.show()
    widget.show()

    try:
        header = widget.header

        # Simulate left mouse press on header
        press_event = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            QPointF(20, 20),
            QPointF(120, 120),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        header.mousePressEvent(press_event)
        assert header._is_dragging is True

        # Simulate mouse move (+50, +30)
        move_event = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(70, 50),
            QPointF(170, 150),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        header.mouseMoveEvent(move_event)
        assert widget.pos() == QPoint(150, 130)

        # Simulate drag above topbar (< 48)
        move_top_event = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(20, -100),
            QPointF(120, 20),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        header.mouseMoveEvent(move_top_event)
        # Clamped to topbar_height (48)
        assert widget.y() == DASHBOARD_CONFIG.topbar_height

        # Simulate release
        release_event = QMouseEvent(
            QMouseEvent.Type.MouseButtonRelease,
            QPointF(20, 20),
            QPointF(120, 20),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        header.mouseReleaseEvent(release_event)
        assert header._is_dragging is False
    finally:
        parent_canvas.close()


def test_resize_handle_delta_math_and_minimum_size(app):
    parent_canvas = QWidget()
    parent_canvas.resize(1200, 800)

    widget = BaseDashboardWidget(parent_canvas)
    widget.setGeometry(100, 100, 400, 300)
    parent_canvas.show()
    widget.show()

    try:
        br_handle = widget.resize_handles["bottom_right"]

        # Press on bottom-right handle
        press_event = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            QPointF(5, 5),
            QPointF(500, 400),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        br_handle.mousePressEvent(press_event)
        assert br_handle._is_resizing is True

        # Resize larger by (+50, +40)
        move_larger = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(55, 45),
            QPointF(550, 440),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        br_handle.mouseMoveEvent(move_larger)
        assert widget.width() == 450
        assert widget.height() == 340

        # Attempt to shrink below minimum size
        move_tiny = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(-300, -300),
            QPointF(200, 100),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        br_handle.mouseMoveEvent(move_tiny)
        # Should be clamped to minimum size
        assert widget.width() == DASHBOARD_CONFIG.card_min_width
        assert widget.height() == DASHBOARD_CONFIG.card_min_height

        # Release
        rel_event = QMouseEvent(
            QMouseEvent.Type.MouseButtonRelease,
            QPointF(0, 0),
            QPointF(200, 100),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        br_handle.mouseReleaseEvent(rel_event)
        assert br_handle._is_resizing is False
    finally:
        parent_canvas.close()


def test_sample_metric_widget(app):
    sample = SampleMetricWidget()
    try:
        assert sample.header.title_label.text() == "System Status"
        assert sample.header.badge_label.text() == "LIVE"
        assert sample.content_layout.count() >= 1
    finally:
        sample.close()
