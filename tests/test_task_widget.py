"""
Unit tests for TaskWorkflowWidget and subcomponents (Phase 2, #045).
"""

import sys
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication
from src.task_widget import StepNode, StepRow, StepTree, StepActionBar, StatusTicker, TaskWorkflowWidget, StepNodeState

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def test_step_node_state_transitions(app):
    node = StepNode(StepNodeState.QUEUED)
    assert node.state == StepNodeState.QUEUED
    assert not node._timer.isActive()

    node.set_state(StepNodeState.ACTIVE)
    assert node.state == StepNodeState.ACTIVE
    assert node._timer.isActive()

    node.set_state(StepNodeState.DONE)
    assert node.state == StepNodeState.DONE
    assert not node._timer.isActive()

    node.set_state(StepNodeState.APPROVAL)
    assert node.state == StepNodeState.APPROVAL
    assert not node._timer.isActive()


def test_step_row_formatting_and_rail(app):
    # Active row with description, not last
    row = StepRow(
        title="Active Step",
        meta_text="worker-1 · 10s",
        state=StepNodeState.ACTIVE,
        description="Scanning frame.ts",
        is_last=False,
    )
    assert row.state == StepNodeState.ACTIVE
    assert not row.desc_label.isHidden()
    assert row.desc_label.text() == "Scanning frame.ts"
    assert not row.is_last

    # Mark DONE -> strikethrough font
    row.set_state(StepNodeState.DONE)
    assert row.state == StepNodeState.DONE
    assert row.title_label.font().strikeOut() is True

    # Last row
    last_row = StepRow(title="Final Step", is_last=True)
    assert last_row.is_last is True


def test_step_tree_advance_and_add(app):
    tree = StepTree()
    steps_data = [
        {"title": "Step 1", "state": StepNodeState.DONE},
        {"title": "Step 2", "state": StepNodeState.ACTIVE},
        {"title": "Step 3", "state": StepNodeState.QUEUED},
    ]
    tree.set_steps(steps_data)
    assert len(tree.rows) == 3
    assert tree.active_index == 1

    # Advance step 2 -> step 2 becomes DONE, step 3 becomes ACTIVE
    advanced = tree.advance_step()
    assert advanced is True
    assert tree.rows[1].state == StepNodeState.DONE
    assert tree.rows[2].state == StepNodeState.ACTIVE
    assert tree.active_index == 2

    # Add step 4
    tree.add_step("Step 4", meta="queued")
    assert len(tree.rows) == 4
    assert tree.rows[3].title_text == "Step 4"
    assert tree.rows[3].is_last is True
    assert tree.rows[2].is_last is False


def test_step_tree_skip_step(app):
    tree = StepTree()
    steps_data = [
        {"title": "Step 1", "state": StepNodeState.ACTIVE},
        {"title": "Step 2", "state": StepNodeState.QUEUED},
    ]
    tree.set_steps(steps_data)
    assert tree.rows[0].state == StepNodeState.ACTIVE

    skipped = tree.skip_step()
    assert skipped is True
    assert tree.rows[0].state == StepNodeState.SKIPPED
    assert tree.rows[1].state == StepNodeState.ACTIVE


def test_step_action_bar_signals(app):
    bar = StepActionBar()
    ticks, skips, adds = [], [], []
    bar.tick_requested.connect(lambda: ticks.append(True))
    bar.skip_requested.connect(lambda: skips.append(True))
    bar.add_requested.connect(lambda: adds.append(True))

    bar.tick_btn.click()
    assert ticks == [True]

    bar.skip_btn.click()
    assert skips == [True]

    bar.add_btn.click()
    assert adds == [True]


def test_task_workflow_widget_full(app):
    widget = TaskWorkflowWidget(demo=True)
    assert widget.widget_id == "inspector"
    assert widget.widget_display_name == "Inspector"
    assert widget.header.title_label.text() == "Inspector"
    assert len(widget.step_tree.rows) >= 3

    initial_badge = widget.header.badge_label.text()
    # Click tick step in action bar
    widget.action_bar.tick_btn.click()
    new_badge = widget.header.badge_label.text()
    assert new_badge != initial_badge or "✓" in widget.header.icon_label.text()

    widget.close()


def test_task_workflow_widget_tabs(app):
    widget = TaskWorkflowWidget(demo=True)
    assert widget.stack.count() == 5
    assert widget.stack.currentIndex() == 0

    # Click Swarm tab (index 1)
    widget.tab_buttons[1].click()
    assert widget.stack.currentIndex() == 1
    assert "workers" in widget.status_ticker.label.text()

    # Click Work log tab (index 2)
    widget.tab_buttons[2].click()
    assert widget.stack.currentIndex() == 2
    assert "decision stream" in widget.status_ticker.label.text()

    # Click Vision tab (index 3)
    widget.tab_buttons[3].click()
    assert widget.stack.currentIndex() == 3
    assert "visual perception" in widget.status_ticker.label.text()

    # Click Steps tab (index 0)
    widget.tab_buttons[0].click()
    assert widget.stack.currentIndex() == 0

    # Test subagent termination notification
    widget.swarm_view.terminate_worker("worker-892")
    assert "terminated" in widget.status_ticker.label.text()

    # Test empty state toggle
    widget.set_empty_state(True)
    assert widget.stack.currentIndex() == 4
    assert widget.header.badge_label.text() == "idle"

    # Click + Add a step in empty state
    widget.empty_step_view.add_btn.click()
    assert widget.stack.currentIndex() == 0
    assert widget.header.badge_label.text() != "idle"

    widget.close()
