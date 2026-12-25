from types import SimpleNamespace
"""
Tests for DashboardCanvas and DashboardTopBar (Phase 1, #044).
Verifies:
- DashboardTopBar layout, components, and update methods.
- DashboardCanvas virtual screen geometry, window flags, translucent attribute.
- elevate_widget z-order handling.
- show_dashboard / dismiss focus capture and restoration.
- Esc key and DismissTrigger dismiss canvas.
"""

import sys
import os
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt6.QtCore import Qt, QPoint, QRect
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication

import src.dashboard as dashboard_module
from src.config import DASHBOARD_CONFIG
from src.base_widget import BaseDashboardWidget
from src.dashboard import DashboardCanvas, DashboardTopBar

pytestmark = [pytest.mark.medium, pytest.mark.usefixtures("orchestrator_on")]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def test_dashboard_topbar_components(app):
    topbar = DashboardTopBar()
    try:
        assert topbar.height() == DASHBOARD_CONFIG.topbar_height
        assert topbar.brand_cluster is not None
        assert topbar.task_label is not None
        assert topbar.step_badge is not None
        assert topbar.stats_label is not None
        assert topbar.dismiss_btn is not None

        # Update methods
        topbar.set_task("Test Task Objective")
        assert topbar.task_label.text() == "Test Task Objective"

        topbar.set_step("step 1 of 4")
        assert topbar.step_badge.text() == "step 1 of 4"

        topbar.set_stats("worker · 01:00 elapsed")
        assert topbar.stats_label.text() == "worker · 01:00 elapsed"

        # Signal emission on dismiss click
        emitted = []
        topbar.dismiss_requested.connect(lambda: emitted.append(True))
        topbar.dismiss_btn.click()
        assert emitted == [True]
    finally:
        topbar.close()


def test_dashboard_canvas_initialization(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas()
    try:
        flags = canvas.windowFlags()
        assert flags & Qt.WindowType.FramelessWindowHint
        assert flags & Qt.WindowType.WindowStaysOnTopHint
        assert flags & Qt.WindowType.Tool
        assert canvas.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert canvas.geometry() == QRect(0, 0, 1920, 1080)
        assert canvas.topbar is not None
        assert canvas.topbar.geometry() == QRect(0, 0, 1920, DASHBOARD_CONFIG.topbar_height)
        # Sample metric widget exists
        assert len(canvas.widgets) >= 1
    finally:
        canvas.close()


def test_dashboard_canvas_elevate_widget(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas()
    try:
        w1 = BaseDashboardWidget(canvas)
        w2 = BaseDashboardWidget(canvas)
        canvas.add_widget(w1, QPoint(100, 100))
        canvas.add_widget(w2, QPoint(150, 150))

        raised = []
        monkeypatch.setattr(w1, "raise_", lambda: raised.append("w1"))
        canvas.elevate_widget(w1)
        assert raised == ["w1"]
    finally:
        canvas.close()


class FakeWin32Foreground:
    def __init__(self, fg_hwnd=0x1234):
        self.fg_hwnd = fg_hwnd
        self.restored = []

    def GetForegroundWindow(self):
        return self.fg_hwnd

    def SetForegroundWindow(self, hwnd):
        self.restored.append(hwnd)


def test_dashboard_canvas_focus_capture_and_restore(app, monkeypatch):
    fake_win32 = FakeWin32Foreground(fg_hwnd=0xABCD)
    monkeypatch.setattr(dashboard_module, "win32gui", fake_win32)
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))

    canvas = DashboardCanvas()
    try:
        # Mock show/activate to avoid real window popup
        monkeypatch.setattr(canvas, "show", lambda: None)
        monkeypatch.setattr(canvas, "raise_", lambda: None)
        monkeypatch.setattr(canvas, "activateWindow", lambda: None)
        monkeypatch.setattr(canvas, "setFocus", lambda: None)

        canvas.show_dashboard()
        assert canvas.previous_hwnd == 0xABCD

        canvas.dismiss()
        assert fake_win32.restored == [0xABCD]
    finally:
        canvas.close()


def test_dashboard_canvas_esc_key_dismiss(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas()
    try:
        dismissed = []
        monkeypatch.setattr(canvas, "dismiss", lambda: dismissed.append(True))

        # Send Escape key event
        esc_event = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_Escape,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.keyPressEvent(esc_event)
        assert dismissed == [True]

        # Non-escape key should not dismiss
        other_event = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_A,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.keyPressEvent(other_event)
        assert len(dismissed) == 1
    finally:
        canvas.close()


def test_dashboard_canvas_toggle(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas()
    try:
        actions = []
        monkeypatch.setattr(canvas, "show_dashboard", lambda: actions.append("show"))
        monkeypatch.setattr(canvas, "dismiss", lambda: actions.append("dismiss"))

        # When not visible -> show_dashboard
        monkeypatch.setattr(canvas, "isVisible", lambda: False)
        canvas.toggle_dashboard()
        assert actions == ["show"]

        # When visible -> dismiss
        monkeypatch.setattr(canvas, "isVisible", lambda: True)
        canvas.toggle_dashboard()
        assert actions == ["show", "dismiss"]
    finally:
        canvas.close()


def test_dashboard_canvas_alt_f2_key_dismiss(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas()
    try:
        dismissed = []
        monkeypatch.setattr(canvas, "dismiss", lambda: dismissed.append(True))

        # Send Alt+F2 key event
        alt_f2_event = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_F2,
            Qt.KeyboardModifier.AltModifier,
        )
        canvas.keyPressEvent(alt_f2_event)
        assert dismissed == [True]
    finally:
        canvas.close()


def test_tray_dashboard_toggle_action(app):
    from src.tray import install_tray, TOGGLE_DASHBOARD_TEXT

    class FakeApp:
        def quit(self):
            pass

    toggled = []
    handle = install_tray(FakeApp(), on_toggle_dashboard=lambda: toggled.append(True))
    if handle is not None:
        try:
            actions = handle.menu.actions()
            assert any(a.text() == TOGGLE_DASHBOARD_TEXT for a in actions)
            handle.toggle_dashboard_action.trigger()
            assert toggled == [True]
        finally:
            handle.tray.hide()


def test_topbar_widget_tray_and_summoning(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas()
    try:
        # TopBar should have a WidgetTray with 5 registered pills: Inspector, Chat, Status, Artifacts, Settings
        tray = canvas.topbar.widget_tray
        assert len(tray.pills) == 5
        pill_texts = [p.text() for p in tray.pills]
        assert any("Inspector" in t for t in pill_texts)
        assert any("Chat" in t for t in pill_texts)
        assert any("Status" in t for t in pill_texts)
        assert any("Artifacts" in t for t in pill_texts)
        assert any("Settings" in t for t in pill_texts)

        # tasks_widget is alias for inspector_widget
        assert canvas.tasks_widget is canvas.inspector_widget

        # Status widget was initialized hidden -> pill shows hollow/muted dot
        status_pill = next(p for p in tray.pills if p.target_widget == canvas.status_widget)
        assert canvas.status_widget.isHidden()
        assert "○" in status_pill.text()

        # Click status pill -> summons status widget
        status_pill.click()
        assert not canvas.status_widget.isHidden()
        assert "●" in status_pill.text()

        # Close inspector widget via close() -> inspector pill shows hollow/muted dot
        inspector_pill = next(p for p in tray.pills if p.target_widget == canvas.inspector_widget)
        canvas.inspector_widget.close()
        assert canvas.inspector_widget.isHidden()
        assert "○" in inspector_pill.text()

        # Click inspector pill -> summons inspector widget back
        inspector_pill.click()
        assert not canvas.inspector_widget.isHidden()
        assert "●" in inspector_pill.text()

        # Settings widget was initialized hidden -> pill shows hollow/muted dot
        settings_pill = next(p for p in tray.pills if p.target_widget == canvas.settings_widget)
        assert canvas.settings_widget.isHidden()
        assert "○" in settings_pill.text()

        # Click settings pill -> summons settings widget
        settings_pill.click()
        assert not canvas.settings_widget.isHidden()
        assert "●" in settings_pill.text()
    finally:
        canvas.close()


def test_canvas_reset_layout(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas()
    try:
        # Move widgets away
        canvas.tasks_widget.move(999, 999)
        canvas.chat_widget.move(1200, 500)

        # Trigger Reset Layout
        canvas.topbar.widget_tray.reset_btn.click()

        # Check default 2-column arrangement
        assert canvas.tasks_widget.x() == 30
        assert canvas.chat_widget.x() > canvas.tasks_widget.x()
        assert not canvas.tasks_widget.isHidden()
        assert not canvas.chat_widget.isHidden()
    finally:
        canvas.close()




def test_canvas_demo_has_no_target_state(app):
    """A demo canvas has target_state is None, preventing writes to user settings."""
    fake_target = object()
    canvas_demo = DashboardCanvas(demo=True, target_state=fake_target)
    try:
        assert canvas_demo.target_state is None
    finally:
        canvas_demo.close()

    canvas_real = DashboardCanvas(demo=False, target_state=fake_target)
    try:
        assert canvas_real.target_state is fake_target
    finally:
        canvas_real.close()

def test_canvas_settings_editor_wiring(app, monkeypatch):
    """DashboardCanvas(settings_editor=e) passes e to settings_widget; demo=True passes None (Decision 10)."""
    fake_editor = SimpleNamespace(rows=lambda title: [])
    canvas_real = DashboardCanvas(demo=False, settings_editor=fake_editor)
    try:
        assert canvas_real.settings_editor is fake_editor
        assert canvas_real.settings_widget.settings_editor is fake_editor
    finally:
        canvas_real.close()

    canvas_demo = DashboardCanvas(demo=True, settings_editor=fake_editor)
    try:
        assert canvas_demo.settings_editor is None
        assert canvas_demo.settings_widget.settings_editor is None
    finally:
        canvas_demo.close()

