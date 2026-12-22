"""
OrchestrationState projection (src/orchestration/state.py, #038 Phase 2).
Verifies every signal fires on the matching ledger mutation, and that replay() on attach()
produces the same burst of signals as watching the same activity happen live.
Run: python -m pytest tests/test_orchestration_state.py
"""

import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

from src.orchestration import ledger
from ledger_test_helpers import close_task_for_tests
from src.orchestration.models import (
    ApprovalStatus,
    RunStatus,
    TaskStatus,
    TransitionSource,
    WorkerState,
)
from src.orchestration.state import OrchestrationState

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class Recorder:
    """Connects to every OrchestrationState signal and records (name, payload) in emit order."""

    def __init__(self, state: OrchestrationState):
        self.events = []
        state.goal_changed.connect(lambda v: self.events.append(("goal_changed", v)))
        state.active_state_changed.connect(lambda v: self.events.append(("active_state_changed", v)))
        state.task_added.connect(lambda v: self.events.append(("task_added", v)))
        state.task_updated.connect(lambda v: self.events.append(("task_updated", v)))
        state.tasks_cleared.connect(lambda: self.events.append(("tasks_cleared", None)))
        state.worker_added.connect(lambda v: self.events.append(("worker_added", v)))
        state.worker_updated.connect(lambda v: self.events.append(("worker_updated", v)))
        state.worker_removed.connect(lambda v: self.events.append(("worker_removed", v)))
        state.work_log_added.connect(lambda v: self.events.append(("work_log_added", v)))
        state.approval_requested.connect(lambda v: self.events.append(("approval_requested", v)))
        state.approval_resolved.connect(lambda v: self.events.append(("approval_resolved", v)))
        state.chat_message_added.connect(lambda v: self.events.append(("chat_message_added", v)))

    def names(self):
        return [name for name, _ in self.events]

    def payloads(self, name):
        return [payload for n, payload in self.events if n == name]


def build_fixture_run(tmp_path):
    """A hand-written ledger fixture: one goal, two tasks (one dependent), one worker, one
    event, one waiting approval, one chat message -- the Phase 2 gate fixture.

    #038 O1 fix step F1 SF1: upsert_worker() no longer creates a worker (creation is
    transition()'s (None -> STARTING) edge, inside a transaction), so worker_id is created and
    brought to WORKING the real way here; its telemetry then goes through
    update_worker_telemetry(), same as a real worker's own reporting would. #038 O1 S3: worker
    ids are validated at creation, so the fixture derives its id from the real run id instead of
    a plain "worker-1", and returns it so callers don't have to guess it."""
    run = ledger.open_run("Diagnose the failed renderer build", engine="claude", runs_root=tmp_path)
    worker_id = f"w-{run.run_id}-1"
    base = ledger.open_task(run.run_id, "Reproduce the failure", touches=["src/render/frame.ts"], runs_root=tmp_path)
    dependent = ledger.open_task(run.run_id, "Apply the fix", depends_on=[base.id], runs_root=tmp_path)
    ledger.claim_task(run.run_id, base.id, worker_id, runs_root=tmp_path)
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=None, to=WorkerState.STARTING,
        source=TransitionSource.TOOL, name="Patch Author", role="author", task_ids=[base.id],
        runs_root=tmp_path,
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


def test_attach_replays_fixture_as_a_signal_burst(app, tmp_path):
    run, base, dependent, approval_id, worker_id = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    rec = Recorder(state)

    state.attach(run.run_id)

    assert rec.payloads("goal_changed") == ["Diagnose the failed renderer build"]
    assert rec.payloads("active_state_changed") == [True]
    assert rec.names().count("tasks_cleared") == 1
    task_ids = {t.id for t in rec.payloads("task_added")}
    assert task_ids == {base.id, dependent.id}
    worker_ids = {w.worker_id for w in rec.payloads("worker_added")}
    assert worker_ids == {worker_id}
    # #038 O1 step 3: claim_task() now goes through transition(), which logs a "status" work-log
    # event on every call (plan §2: "It records source on a 'status' work-log event per record")
    # -- build_fixture_run()'s claim_task(base.id, ...) is the first entry, ahead of the
    # hand-logged "plan" event.
    log_texts = [e.text for e in rec.payloads("work_log_added")]
    assert log_texts[-1] == "posted a 2-step plan"
    assert any(base.id in t and "pending -> in_progress" in t for t in log_texts)
    requested = rec.payloads("approval_requested")
    assert len(requested) == 1 and requested[0].approval_id == approval_id
    assert rec.payloads("approval_resolved") == []
    # #038 O1 step 4: every transition is now also mirrored to transcript.jsonl on channel
    # "status" (plan §4 Component A: "every mail, notification and transition event is also
    # written to events.jsonl / transcript.jsonl with its channel") -- so claim_task()'s own
    # transition lands here too, ahead of the hand-appended chat message, same ordering as the
    # work-log assertion above.
    chat_messages = rec.payloads("chat_message_added")
    assert chat_messages[-1].text == "Reproducing in a worktree first."
    assert chat_messages[-1].channel == "run"
    assert any(m.channel == "status" and base.id in m.text and "pending -> in_progress" in m.text
               for m in chat_messages)

    state.detach()


def test_tasks_cleared_fires_before_task_added_on_attach(app, tmp_path):
    run, base, dependent, _, _ = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    rec = Recorder(state)

    state.attach(run.run_id)

    names = rec.names()
    assert names.index("tasks_cleared") < names.index("task_added")
    state.detach()


def test_refresh_emits_task_updated_only_when_the_record_actually_changed(app, tmp_path):
    run, base, dependent, _, _ = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run.run_id)
    rec = Recorder(state)

    state.refresh()  # nothing changed on disk
    assert rec.events == []

    close_task_for_tests(run.run_id, base.id, "reproduced", runs_root=tmp_path)
    state.refresh()
    updated = rec.payloads("task_updated")
    assert len(updated) == 1
    assert updated[0].id == base.id
    assert updated[0].status == TaskStatus.COMPLETE

    state.detach()


def test_refresh_emits_worker_updated_and_worker_removed(app, tmp_path):
    """#038 O1 step 3: a worker's lifecycle `state` moves only through transition() now --
    upsert_worker() refuses to change it on an existing record (see ledger.upsert_worker), so the
    CLOSED move below goes through transition() instead of a raw upsert_worker() call.

    remove_worker() is deleted (AGENTS.md: nothing is ever deleted; nothing in production ever
    called it, and the SQLite schema has no delete path through the public API at all -- #038 O1
    S1). worker_removed is still a real OrchestrationState signal (its refresh() loop diffs
    list_workers() against what it already tracked, regardless of *why* a worker vanished), so
    that half of the test still holds -- it simulates the disappearance with a raw SQL DELETE
    against the worker's row (bypassing the ledger's public API entirely, the same way the old
    version bypassed it by deleting a JSON file), standing in for whatever future GC ledger.py
    never actually gained in this phase."""
    run, base, dependent, _, worker_id = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run.run_id)
    rec = Recorder(state)

    # WORKING -> CLOSED is not a direct edge (plan §2 Worker table): go through the real path,
    # CLOSING -> FINISHING -> CLOSED.
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=WorkerState.WORKING, to=WorkerState.CLOSING,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=WorkerState.CLOSING, to=WorkerState.FINISHING,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=WorkerState.FINISHING, to=WorkerState.CLOSED,
        source=TransitionSource.PROCESS, runs_root=tmp_path,
    )
    ledger.update_worker_telemetry(run.run_id, worker_id, tokens=12000, token_percent=1.0, runs_root=tmp_path)
    state.refresh()
    assert [w.state for w in rec.payloads("worker_updated")] == [WorkerState.CLOSED]

    conn = ledger._conn(tmp_path)
    conn.execute("DELETE FROM workers WHERE run_id = ? AND worker_id = ?", (run.run_id, worker_id))
    state.refresh()
    assert rec.payloads("worker_removed") == [worker_id]

    state.detach()


def test_refresh_emits_new_events_and_messages_in_order(app, tmp_path):
    run, base, dependent, _, _ = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run.run_id)
    rec = Recorder(state)

    ledger.append_event(run.run_id, "tool", "ran the build", task_id=base.id, runs_root=tmp_path)
    ledger.append_event(run.run_id, "decision", "patched the import", task_id=base.id, runs_root=tmp_path)
    ledger.append_message(run.run_id, "You", "looks good", role="user", runs_root=tmp_path)
    state.refresh()

    assert [e.text for e in rec.payloads("work_log_added")] == ["ran the build", "patched the import"]
    assert [m.text for m in rec.payloads("chat_message_added")] == ["looks good"]

    state.detach()


def test_refresh_emits_approval_resolved_on_status_change(app, tmp_path):
    run, base, dependent, approval_id, _ = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run.run_id)
    rec = Recorder(state)

    ledger.resolve_approval(run.run_id, approval_id, ApprovalStatus.APPROVED, scope="once", runs_root=tmp_path)
    state.refresh()

    resolved = rec.payloads("approval_resolved")
    assert len(resolved) == 1
    assert resolved[0].approval_id == approval_id
    assert resolved[0].status == ApprovalStatus.APPROVED

    # Idempotent: polling again with nothing changed must not re-emit.
    rec.events.clear()
    state.refresh()
    assert rec.events == []

    state.detach()


def test_refresh_stops_polling_but_keeps_the_finished_run_rendered(app, tmp_path):
    """A completed run must stay on screen for the operator to read -- refresh() used to call
    detach() here, which cleared tasks/workers/approvals and flipped active_state_changed(False)
    within the same 500ms poll that finished the run (#038 Phase 2 review)."""
    run, base, dependent, _, _ = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run.run_id)
    rec = Recorder(state)
    assert state.is_active

    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    state.refresh()

    assert state.is_active  # stays showing the finished run, not idle
    assert not state._timer.isActive()  # but polling a run that will not change again stops
    # Nothing cleared, no task/worker/approval re-emitted -- but transition() now logs its own
    # "status" work-log event for the run's ACTIVE -> DONE move (#038 O1 step 3), mirrored to the
    # transcript too (#038 O1 step 4, channel "status") -- both are new, real information a poll
    # correctly delivers once, same as any other event/message.
    assert [name for name, _ in rec.events] == ["work_log_added", "chat_message_added"]
    assert f"run {run.run_id}: active -> done" in rec.events[0][1].text
    assert rec.events[1][1].text == rec.events[0][1].text
    assert rec.events[1][1].channel == "status"
    assert base.id in state._tasks and dependent.id in state._tasks

    # An explicit detach() is still how the dashboard would return to idle.
    state.detach()
    assert not state.is_active


def test_detach_clears_projected_state_and_emits_tasks_cleared_and_inactive(app, tmp_path):
    run, base, dependent, _, _ = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run.run_id)
    rec = Recorder(state)

    state.detach()

    assert rec.names().count("tasks_cleared") == 1
    assert rec.payloads("active_state_changed") == [False]
    assert state.run_id is None
    assert not state.is_active


def test_refresh_is_a_noop_when_never_attached(app, tmp_path):
    state = OrchestrationState(runs_root=tmp_path)
    rec = Recorder(state)
    state.refresh()  # must not raise -- there is no run_id yet
    assert rec.events == []


def test_attaching_a_second_run_does_not_leave_the_first_runs_data_in_internal_state(app, tmp_path):
    """Blocker: attach() reset _tasks but not _workers/_approvals in bookkeeping terms this
    still passed, but the real bug was nothing ever told the first run's workers to go away --
    verify here that internal bookkeeping for run A is fully gone after attaching run B, and
    separately (test_dashboard_orchestration_wiring.py) that the on-screen widgets are too."""
    run_a, _, _, _, _ = build_fixture_run(tmp_path)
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

    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run_a.run_id)
    state.attach(run_b.run_id)

    assert list(state._workers.keys()) == [worker_b]
    assert state._tasks == {}
    assert state._approvals == {}
    state.detach()


def test_refresh_reads_only_new_events_incrementally(app, tmp_path):
    """The events/transcript poll must not re-read history it has already delivered -- verify via
    the seq cursor advancing rather than resetting, and via not re-emitting old events (plan §3
    Q13's one intended API change: read_new_events()/read_new_messages() are seq-based, not
    byte-offset-based)."""
    run, base, dependent, _, _ = build_fixture_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    state.attach(run.run_id)
    seq_after_attach = state._event_seq
    assert seq_after_attach > 0

    rec = Recorder(state)
    state.refresh()
    assert rec.payloads("work_log_added") == []  # nothing new -- cursor already past old events
    assert state._event_seq == seq_after_attach

    ledger.append_event(run.run_id, "tool", "a new one", runs_root=tmp_path)
    state.refresh()
    assert [e.text for e in rec.payloads("work_log_added")] == ["a new one"]
    assert state._event_seq > seq_after_attach

    state.detach()


def test_read_new_events_tolerates_a_since_seq_past_the_latest_logged_event(app, tmp_path):
    """A seq-based cursor has no byte-offset-style "file shrank underneath it" failure mode (that
    was specific to the JSON version's append-only files, which a quarantine repair could rewrite
    shorter -- SQLite has no analogous rewrite). What still needs to hold: a cursor ahead of the
    latest committed seq (a stale value from a run that was reset, or simple caller error) must
    return no rows without raising, exactly like an ordinary `WHERE seq > ?` past the end of the
    table."""
    run, base, dependent, _, _ = build_fixture_run(tmp_path)
    events, seq = ledger.read_new_events(run.run_id, 0, runs_root=tmp_path)
    # #038 O1 step 3: claim_task() logs its own "status" transition event; build_fixture_run()
    # creates worker-1 through transition()'s real (None -> STARTING) then (STARTING -> WORKING)
    # edges (upsert_worker() no longer creates a worker), adding two more -- ahead of
    # build_fixture_run()'s hand-logged "plan" event, four events, not one.
    assert len(events) == 4

    more_events, new_seq = ledger.read_new_events(run.run_id, seq + 1000, runs_root=tmp_path)
    assert more_events == []
    assert new_seq == seq + 1000  # the cursor is returned unchanged, not reset to 0
