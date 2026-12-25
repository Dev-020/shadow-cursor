"""
Dashboard wiring to the ledger projection (#038 Phase 2). This is the phase gate: the dashboard
must render from a hand-written ledger fixture, and every _populate_sample_* mock must be off
the live (non-demo) path.
Run: python -m pytest tests/test_dashboard_orchestration_wiring.py
"""

import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

import src.dashboard as dashboard_module
from src.dashboard import DashboardCanvas
from src.task_widget import InspectorWidget, StepNodeState
from src.inspector_views import SwarmView, WorkLogView
from src.chat_widget import ChatWidget
from src.orchestration import ledger
from ledger_test_helpers import close_task_for_tests
from src.orchestration.models import ApprovalStatus, TransitionSource, WorkerState

pytestmark = [pytest.mark.medium, pytest.mark.usefixtures("orchestrator_on")]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def canvas(app, monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    c = DashboardCanvas(runs_root=tmp_path)
    yield c
    c.close()


def build_fixture_run(tmp_path):
    """#038 O1 fix step F1 SF1: upsert_worker() no longer creates a worker (creation is
    transition()'s (None -> STARTING) edge, inside a transaction), so worker_id is created and
    brought to WORKING the real way here; its telemetry then goes through
    update_worker_telemetry(). #038 O1 S3: worker ids are validated at creation
    (`fullmatch(r"w-<run_id>-\\d+")`), so the fixture's own id is derived from the real run id
    instead of a plain "worker-1", and returned so callers don't have to guess it."""
    run = ledger.open_run("Diagnose the failed renderer build", engine="claude", runs_root=tmp_path)
    worker_id = f"w-{run.run_id}-1"
    base = ledger.open_task(run.run_id, "Reproduce the failure", runs_root=tmp_path)
    dependent = ledger.open_task(run.run_id, "Apply the fix", depends_on=[base.id], runs_root=tmp_path)
    ledger.claim_task(run.run_id, base.id, worker_id, runs_root=tmp_path)
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=None, to=WorkerState.STARTING,
        source=TransitionSource.TOOL, name="Patch Author", role="author", runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=WorkerState.STARTING, to=WorkerState.WORKING,
        source=TransitionSource.PROCESS, runs_root=tmp_path,
    )
    ledger.update_worker_telemetry(
        run.run_id, worker_id, current_query="npm run build 2>&1 | tail -40", tokens=8100,
        token_percent=0.26, runs_root=tmp_path,
    )
    ledger.append_event(run.run_id, "plan", "posted a 2-step plan", task_id=base.id, runs_root=tmp_path)
    approval_id = ledger.request_approval(
        run.run_id, "git checkout -- src/render/frame.ts", "writes to disk", worker_id,
        task_id=base.id, runs_root=tmp_path,
    )
    ledger.append_message(run.run_id, "Orchestrator", "Reproducing in a worktree first.", runs_root=tmp_path)
    return run, base, dependent, approval_id, worker_id


# ---------------------------------------------------------------------------
# Mock data must be off the live (non-demo) path
# ---------------------------------------------------------------------------


def test_inspector_widget_starts_empty_without_demo(app):
    widget = InspectorWidget()
    try:
        assert widget.step_tree.rows == []
        assert widget.header.badge_label.text() == "0/0"
    finally:
        widget.close()


def test_swarm_view_starts_empty_without_demo(app):
    view = SwarmView()
    assert view.cards == {}


def test_work_log_view_starts_empty_without_demo(app):
    view = WorkLogView()
    assert view.entries == []


def test_chat_widget_starts_empty_without_demo(app):
    widget = ChatWidget()
    try:
        assert not hasattr(widget, "sample_approval")
        assert widget.transcript_feed.feed_layout.count() == 1  # just the trailing stretch
    finally:
        widget.close()


def test_dashboard_canvas_starts_idle_without_demo(canvas):
    assert canvas.is_idle
    assert canvas.chat_widget.chat_stack.currentIndex() == 1
    assert canvas.inspector_widget.stack.currentIndex() == 4
    assert canvas.topbar.step_badge.isHidden()


# ---------------------------------------------------------------------------
# The Phase 2 gate: rendering from a hand-written ledger fixture
# ---------------------------------------------------------------------------


def test_dashboard_renders_fixture_goal_and_steps(canvas, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)

    canvas.orchestration_state.attach(run.run_id)

    assert canvas.topbar.task_label.text() == "Diagnose the failed renderer build"
    assert not canvas.is_idle
    assert canvas.inspector_widget.stack.currentIndex() == 0

    titles = [r.title for r in canvas.inspector_widget.step_tree.rows]
    assert titles == ["Reproduce the failure", "Apply the fix"]
    states = [r.state for r in canvas.inspector_widget.step_tree.rows]
    assert states == [StepNodeState.ACTIVE, StepNodeState.QUEUED]  # IN_PROGRESS -> ACTIVE, PENDING -> QUEUED


def test_dashboard_step_badge_reflects_real_task_counts(canvas, tmp_path):
    assert canvas.topbar.step_badge.text() == "no steps yet"

    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)
    canvas.orchestration_state.attach(run.run_id)
    assert canvas.topbar.step_badge.text() == "step 0 of 2"

    close_task_for_tests(run.run_id, base.id, "reproduced", runs_root=tmp_path)
    canvas.orchestration_state.refresh()
    assert canvas.topbar.step_badge.text() == "step 1 of 2"


def test_dashboard_renders_fixture_worker_and_work_log(canvas, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)

    canvas.orchestration_state.attach(run.run_id)

    swarm = canvas.inspector_widget.swarm_view
    assert list(swarm.cards.keys()) == [worker_id]
    assert swarm.cards[worker_id].status == "WORKING"

    # #038 O1 step 3: claim_task() logs its own "status" work-log event; O1 fix step F1 SF1
    # (build_fixture_run() now creates worker_id through transition()'s real (None -> STARTING)
    # then (STARTING -> WORKING) edges) adds two more -- all three ahead of build_fixture_run()'s
    # hand-logged "plan" event, four entries, not two.
    log = canvas.inspector_widget.work_log_view
    assert len(log.entries) == 4
    assert "posted a 2-step plan" in log.entries[-1].title


def test_dashboard_renders_fixture_chat_and_approval_card(canvas, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)

    canvas.orchestration_state.attach(run.run_id)

    assert approval_id in canvas.chat_widget._approval_cards
    card = canvas.chat_widget._approval_cards[approval_id]
    assert card.command == "git checkout -- src/render/frame.ts"
    assert not card.button_container.isHidden()


def test_approving_a_fixture_card_writes_the_ledger(canvas, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)
    canvas.orchestration_state.attach(run.run_id)
    card = canvas.chat_widget._approval_cards[approval_id]

    card.approve_once_btn.click()

    resolved = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)
    assert resolved.status == ApprovalStatus.APPROVED
    assert resolved.scope == "once"


def test_a_remote_resolution_updates_the_card_on_next_poll(canvas, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)
    canvas.orchestration_state.attach(run.run_id)
    card = canvas.chat_widget._approval_cards[approval_id]
    assert not card.button_container.isHidden()

    # Someone/something else resolves it directly through the ledger (not this UI click).
    ledger.resolve_approval(run.run_id, approval_id, ApprovalStatus.DENIED, runs_root=tmp_path)
    canvas.orchestration_state.refresh()

    assert card.button_container.isHidden()
    assert "Denied" in card.status_label.text()


def test_sending_a_message_writes_to_the_ledger_not_a_local_double_bubble(canvas, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)
    canvas.orchestration_state.attach(run.run_id)
    feed_count_before = canvas.chat_widget.transcript_feed.feed_layout.count()

    canvas.chat_widget.composer.input_field.setText("looks good, proceed")
    canvas.chat_widget.composer._submit()

    # No bubble added directly -- it lands on the ledger and comes back through the next poll.
    assert canvas.chat_widget.transcript_feed.feed_layout.count() == feed_count_before
    messages = ledger.list_messages(run.run_id, runs_root=tmp_path)
    assert messages[-1].text == "looks good, proceed"
    assert messages[-1].sender == "You"

    canvas.orchestration_state.refresh()
    assert canvas.chat_widget.transcript_feed.feed_layout.count() == feed_count_before + 1


def test_attaching_a_second_run_clears_the_first_runs_widgets(canvas, tmp_path):
    """Blocker: attach() reset OrchestrationState's own bookkeeping but nothing told SwarmView,
    WorkLogView or the transcript feed to drop what they'd already drawn for the first run, so a
    second run launched from the idle launcher showed both runs mixed together."""
    run_a, base_a, dependent_a, approval_a, worker_a = build_fixture_run(tmp_path)
    canvas.orchestration_state.attach(run_a.run_id)
    assert list(canvas.inspector_widget.swarm_view.cards.keys()) == [worker_a]
    # claim_task's own event + worker_a's (None -> STARTING) and (STARTING -> WORKING) events
    # (O1 fix step F1 SF1) + "plan".
    assert len(canvas.inspector_widget.work_log_view.entries) == 4
    assert approval_a in canvas.chat_widget._approval_cards

    run_b = ledger.open_run("second run", runs_root=tmp_path)
    worker_b = f"w-{run_b.run_id}-1"
    ledger.transition(
        run_b.run_id, "worker", [worker_b], expect=None, to=WorkerState.STARTING,
        source=TransitionSource.TOOL, name="B", role="author", runs_root=tmp_path,
    )
    ledger.transition(
        run_b.run_id, "worker", [worker_b], expect=WorkerState.STARTING, to=WorkerState.WORKING,
        source=TransitionSource.PROCESS, runs_root=tmp_path,
    )
    ledger.append_event(run_b.run_id, "plan", "run B's own plan", runs_root=tmp_path)

    canvas.orchestration_state.attach(run_b.run_id)

    assert list(canvas.inspector_widget.swarm_view.cards.keys()) == [worker_b]
    # run A's log entries are gone -- only run B's, which is its own worker_b (None -> STARTING)
    # and (STARTING -> WORKING) transition events (O1 fix step F1 SF1) ahead of the hand-logged
    # "plan" -- not run A's four entries mixed in.
    assert [e.title for e in canvas.inspector_widget.work_log_view.entries][-1] == "run B's own plan"
    assert len(canvas.inspector_widget.work_log_view.entries) == 3
    assert approval_a not in canvas.chat_widget._approval_cards
    # The old approval card widget must actually be gone from the feed, not just untracked. Run
    # B's own two worker-b transition events (O1 fix step F1 SF1) each mirror to the transcript
    # too, but on channel "status" (O1 step 4) -- and ChatWidget.on_chat_message_added() only
    # renders channel == "run" (O1 F2 SF6), so neither reaches this feed. Just the trailing
    # stretch is left: 1, not 3.
    assert canvas.chat_widget.transcript_feed.feed_layout.count() == 1


def test_a_completed_run_stays_rendered_instead_of_reverting_to_idle(canvas, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)
    canvas.orchestration_state.attach(run.run_id)

    close_task_for_tests(run.run_id, base.id, "done", runs_root=tmp_path)
    ledger.claim_task(run.run_id, dependent.id, worker_id, runs_root=tmp_path)  # close needs IN_PROGRESS
    close_task_for_tests(run.run_id, dependent.id, "done", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=ledger.RunStatus.ACTIVE, to=ledger.RunStatus.DONE,
        source=ledger.TransitionSource.TOOL, runs_root=tmp_path,
    )
    canvas.orchestration_state.refresh()

    assert not canvas.is_idle
    assert canvas.inspector_widget.stack.currentIndex() == 0
    assert [r.title for r in canvas.inspector_widget.step_tree.rows] == ["Reproduce the failure", "Apply the fix"]
    assert not canvas.orchestration_state._timer.isActive()


def test_launch_run_without_demo_opens_a_real_ledger_run(canvas, tmp_path):
    canvas.chat_widget.empty_view.launcher_input.setText("Refactor the network stack")
    canvas.chat_widget.empty_view.start_btn.click()

    assert not canvas.is_idle
    assert canvas.topbar.task_label.text() == "Refactor the network stack"
    assert canvas.orchestration_state.run_id is not None

    run = ledger.get_run(canvas.orchestration_state.run_id, runs_root=tmp_path)
    assert run.goal == "Refactor the network stack"
    # No planner yet (#038 Phase 4) -- a fresh run honestly has no steps.
    assert canvas.inspector_widget.step_tree.rows == []
