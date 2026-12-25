"""
Tests for Interactive In-Thread Approvals and Empty/Idle Dashboard State (Phase 4, #048).
Verifies:
- ApprovalCard UI, signals (approved, always_allowed, denied), and resolution state transitions.
- EmptyOrchestrationView hero components and direct launcher submission.
- EmptyStepView in InspectorWidget with '+ Add a step' recovery.
- DashboardCanvas set_idle_state / toggle_idle_state / launch_run lifecycle.
"""

import sys
import os
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt6.QtCore import Qt, QPoint, QRect
from PyQt6.QtWidgets import QApplication, QLabel

import src.dashboard as dashboard_module
from src.dashboard import DashboardCanvas
from src.chat_widget import ChatWidget, ApprovalCard, EmptyOrchestrationView
from src.task_widget import InspectorWidget, EmptyStepView, StepNodeState

pytestmark = [pytest.mark.medium, pytest.mark.usefixtures("orchestrator_on")]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def test_approval_card_approve_once(app):
    card = ApprovalCard(
        command="npm install lodash",
        reason="Approval needed — installs package",
        sender_name="Orchestrator",
        timestamp="14:10",
    )
    try:
        assert card.command == "npm install lodash"
        assert card.reason == "Approval needed — installs package"
        assert card.cmd_label.text() == "npm install lodash"
        assert card.reason_label.text() == "Approval needed — installs package"
        assert not card.button_container.isHidden()
        assert card.status_banner.isHidden()

        approved_cmds = []
        card.approved.connect(lambda cmd: approved_cmds.append(cmd))

        # Click Approve Once
        card.approve_once_btn.click()

        assert approved_cmds == ["npm install lodash"]
        assert card.button_container.isHidden()
        assert not card.status_banner.isHidden()
        assert "Approved by operator" in card.status_label.text()
    finally:
        card.close()


def test_approval_card_always_shell(app):
    card = ApprovalCard(command="rm -rf tmp/cache")
    try:
        always_cmds = []
        card.always_allowed.connect(lambda cmd: always_cmds.append(cmd))

        card.always_shell_btn.click()

        assert always_cmds == ["rm -rf tmp/cache"]
        assert card.button_container.isHidden()
        assert not card.status_banner.isHidden()
        assert "Always allowed for shell" in card.status_label.text()
    finally:
        card.close()


def test_approval_card_deny(app):
    card = ApprovalCard(command="git reset --hard HEAD~1")
    try:
        denied_cmds = []
        card.denied.connect(lambda cmd: denied_cmds.append(cmd))

        card.deny_btn.click()

        assert denied_cmds == ["git reset --hard HEAD~1"]
        assert card.button_container.isHidden()
        assert not card.status_banner.isHidden()
        assert "Denied by operator" in card.status_label.text()
    finally:
        card.close()


def test_chat_widget_approval_integration(app):
    widget = ChatWidget(demo=True)
    try:
        # Sample approval card was populated
        assert hasattr(widget, "sample_approval")
        assert widget.sample_approval is not None
        assert "git checkout" in widget.sample_approval.command

        # Test helper add_approval_card
        new_card = widget.transcript_feed.add_approval_card(
            command="make test",
            reason="Test build",
        )
        assert new_card.command == "make test"
    finally:
        widget.close()


def test_empty_orchestration_view_and_launcher(app):
    view = EmptyOrchestrationView()
    try:
        launched = []
        view.start_run_requested.connect(lambda text: launched.append(text))

        # Empty submit does nothing
        view.start_btn.click()
        assert launched == []

        # Type text and submit via button
        view.launcher_input.setText("Build release binaries")
        view.start_btn.click()
        assert launched == ["Build release binaries"]
        assert view.launcher_input.text() == ""

        # Type text and submit via Enter
        view.launcher_input.setText("Fix memory leak in parser")
        view.launcher_input.returnPressed.emit()
        assert launched == ["Build release binaries", "Fix memory leak in parser"]
    finally:
        view.close()


def test_inspector_widget_empty_state(app):
    widget = InspectorWidget()
    try:
        # Active initially
        assert widget.stack.currentIndex() == 0
        assert widget.header.badge_label.text() != "idle"

        # Switch to empty state
        widget.set_empty_state(True)
        assert widget.stack.currentIndex() == 4
        assert widget.header.badge_label.text() == "idle"

        # Click + Add a step in EmptyStepView
        widget.empty_step_view.add_btn.click()
        assert widget.stack.currentIndex() == 0
        assert widget.header.badge_label.text() != "idle"
    finally:
        widget.close()


def test_dashboard_canvas_idle_state_lifecycle(app, monkeypatch):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    canvas = DashboardCanvas(demo=True)
    try:
        # Initial active state
        assert not canvas.is_idle
        assert "Diagnose" in canvas.topbar.task_label.text()
        assert not canvas.topbar.step_badge.isHidden()
        assert canvas.chat_widget.chat_stack.currentIndex() == 0
        assert canvas.inspector_widget.stack.currentIndex() == 0

        # Switch to idle state
        canvas.set_idle_state(True)
        assert canvas.is_idle
        assert "idle" in canvas.topbar.task_label.text()
        assert canvas.topbar.step_badge.isHidden()
        assert canvas.chat_widget.chat_stack.currentIndex() == 1
        assert canvas.inspector_widget.stack.currentIndex() == 4
        assert canvas.topbar.widget_tray.idle_toggle_btn.text() == "Active Mode"

        # Toggle back to active
        canvas.toggle_idle_state()
        assert not canvas.is_idle
        assert "Diagnose" in canvas.topbar.task_label.text()
        assert not canvas.topbar.step_badge.isHidden()
        assert canvas.chat_widget.chat_stack.currentIndex() == 0
        assert canvas.inspector_widget.stack.currentIndex() == 0

        # Switch back to idle, then test launch_run
        canvas.set_idle_state(True)
        canvas.chat_widget.empty_view.launcher_input.setText("Refactor network stack")
        canvas.chat_widget.empty_view.start_btn.click()

        # Should transition to active state with new task
        assert not canvas.is_idle
        assert canvas.topbar.task_label.text() == "Refactor network stack"
        assert not canvas.topbar.step_badge.isHidden()
        assert canvas.chat_widget.chat_stack.currentIndex() == 0
        assert canvas.inspector_widget.stack.currentIndex() == 0
        assert len(canvas.inspector_widget.step_tree.rows) == 1
        assert canvas.inspector_widget.step_tree.rows[0].title == "Refactor network stack"
    finally:
        canvas.close()


def test_chat_widget_roster_connectivity_and_openclaw(app):
    widget = ChatWidget(demo=True)
    try:
        # 1. Roster contains OpenClaw, Hermes, Claude, AGY, and You
        roster_labels = [lbl.text() for lbl in widget.roster.findChildren(QLabel)]
        assert "OpenClaw" in roster_labels
        assert "Hermes" in roster_labels
        assert "Claude" in roster_labels
        assert "AGY" in roster_labels
        assert "You" in roster_labels

        # 2. Connectivity status indicators (Green = Connected, Red = Disconnected)
        assert "OpenClaw" in widget.roster.chips
        assert "Hermes" in widget.roster.chips
        assert "Connected" in widget.roster.chips["OpenClaw"].toolTip()
        assert "Disconnected" in widget.roster.chips["Hermes"].toolTip()
        assert "Connected" in widget.roster.chips["AGY"].toolTip()

        # 3. Header room buttons and switching
        assert widget.room_stack.count() == 2
        assert widget.btn_all_agents.text() == "#all-agents"
        assert widget.btn_run_thread.text() == "run · diagnose build"

        # Switch to #all-agents
        widget.btn_all_agents.click()
        assert widget.room_stack.currentWidget() == widget.group_feed
        assert widget.transcript_feed == widget.group_feed
        assert "5 online" in widget.header.badge_label.text()

        # Switch back to run thread
        widget.btn_run_thread.click()
        assert widget.room_stack.currentWidget() == widget.run_feed
        assert widget.transcript_feed == widget.run_feed
        assert "2 online" in widget.header.badge_label.text()

        # 4. Transcript feed contains reference messages and approval card
        assert widget.sample_approval is not None
    finally:
        widget.close()

