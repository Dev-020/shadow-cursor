"""
OrchestrationState — a Qt projection over the file-backed ledger (#038).

Holds no authoritative data. `attach(run_id)` replays the ledger via `ledger.replay()` and
rebuilds this object entirely from what it finds on disk, emitting the full signal list below as
a burst. This is the AGY draft's class (plan §5, "OrchestrationState demoted to a projection"),
kept with its original signal names so the dashboard wiring built in #043-#048 needed no
renames — only the source of the data underneath it changed: a write lands on disk first (via
ledger.py, the sole writer) and reaches the UI through this class second.

A QTimer polls the ledger for activity from other writers -- the bridge, the MCP server, and
eventually worker processes all write through ledger.py, never through this class. Nothing here
ever opens a ledger file directly; it only calls ledger's public read functions.

#038 O7 (internal notes decision 5): `run_ended(run)` fires once per attach when the
attached run is (or becomes) DONE, FAILED or CANCELLED, with `end_reason` set from the ledger's
"run <id> ended (<status>): <reason>" event when there is one; `attached(run_id)` fires at the end
of every attach()'s burst.
"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from src.orchestration import ledger
from src.orchestration.models import ApprovalStatus, derive_blocked_task_ids, RunRecord, RunStatus

_FINISHED_RUN_STATUSES = frozenset({RunStatus.DONE, RunStatus.FAILED, RunStatus.CANCELLED})


def end_reason_of(run_id: str, text: str) -> str | None:
    """The reason in ledger.end_run_checked's event "run <id> ended (<status>): <reason>", or None
    when `text` isn't that event (or it carries no reason)."""
    prefix = f"run {run_id} ended ("
    if not text.startswith(prefix):
        return None
    _, sep, reason = text.partition("): ")
    return (reason.strip() or None) if sep else None


class OrchestrationState(QObject):
    goal_changed = pyqtSignal(str)
    active_state_changed = pyqtSignal(bool)
    task_added = pyqtSignal(object)  # TaskRecord
    task_updated = pyqtSignal(object)  # TaskRecord
    tasks_cleared = pyqtSignal()
    worker_added = pyqtSignal(object)  # WorkerRecord
    worker_updated = pyqtSignal(object)  # WorkerRecord
    worker_removed = pyqtSignal(str)  # worker_id
    work_log_added = pyqtSignal(object)  # EventRecord
    approval_requested = pyqtSignal(object)  # ApprovalRecord
    approval_resolved = pyqtSignal(object)  # ApprovalRecord
    chat_message_added = pyqtSignal(object)  # ChatMessageRecord
    # #038 O7 (decision 5): the attached run is DONE, FAILED or CANCELLED -- once per attach
    run_ended = pyqtSignal(object)  # RunRecord
    # #038 O7: the end of attach()'s burst (the dashboard resets unread counts, fetches kept work)
    attached = pyqtSignal(str)  # run_id

    def __init__(
        self,
        *,
        runs_root: str | Path | None = None,
        tick_interval_ms: int = 500,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._runs_root = runs_root
        self.run_id: str | None = None
        # #038 O7: the attached run's record as last read, and end_run's reason once it ended
        self.run: RunRecord | None = None
        self.end_reason: str | None = None
        self._end_emitted = False
        self._tasks: dict = {}
        self._workers: dict = {}
        self._approvals: dict = {}
        # Sequence numbers (plan §3 Q13: the ledger moved from byte offsets to seq-based reads),
        # not byte offsets: a poll reads only rows with seq > cursor, rather than re-reading and
        # re-parsing the whole history every tick (#038 Phase 2 review -- ledger.snapshot()
        # measured 400ms+ on a run with 2000 events, most of a Qt-thread poll that shares the
        # frame budget with the 60 FPS overlay). See ledger.read_new_events()/read_new_messages().
        self._event_seq = 0
        self._message_seq = 0

        self._timer = QTimer(self)
        self._timer.setInterval(tick_interval_ms)
        self._timer.timeout.connect(self.refresh)

    @property
    def is_active(self) -> bool:
        return self.run_id is not None

    @property
    def blocked_task_ids(self) -> frozenset[str]:
        """PENDING task ids that can never become ready (plan §2: "BLOCKED is derived in the
        projection, never stored"), computed from this projection's current task set. No signal
        of its own -- task_added/task_updated already fire for the underlying records; a widget
        that cares reads this alongside them. #038 O1 step 3."""
        return derive_blocked_task_ids(list(self._tasks.values()))

    def attach(self, run_id: str) -> None:
        """Replay a run's full history as a burst of signals, then start polling for new
        activity. Safe to call while already attached to a different run -- resets every
        projected collection first, but does not itself clear anything already rendered on
        screen from the previous run; a widget must do that from `active_state_changed(True)`."""
        self._timer.stop()
        self.run_id = run_id
        self.run = None
        self.end_reason = None
        self._end_emitted = False
        self._tasks = {}
        self._workers = {}
        self._approvals = {}
        self.tasks_cleared.emit()

        state = ledger.replay(run_id, runs_root=self._runs_root)
        self.run = state.run

        self.goal_changed.emit(state.run.goal)
        self.active_state_changed.emit(True)

        for task in state.tasks.values():
            self._tasks[task.id] = task
            self.task_added.emit(task)

        for worker in state.workers.values():
            self._workers[worker.worker_id] = worker
            self.worker_added.emit(worker)

        for event in sorted(state.events, key=lambda e: e.seq):
            self._note_end_reason(event)
            self.work_log_added.emit(event)
        self._event_seq = max((e.seq for e in state.events), default=0)

        for approval in state.approvals.values():
            self._approvals[approval.approval_id] = approval
            if approval.status == ApprovalStatus.WAITING:
                self.approval_requested.emit(approval)
            else:
                self.approval_resolved.emit(approval)

        for message in sorted(state.messages, key=lambda m: m.seq):
            self.chat_message_added.emit(message)
        self._message_seq = max((m.seq for m in state.messages), default=0)

        if state.run.status not in _FINISHED_RUN_STATUSES:
            self._timer.start()
        self.attached.emit(run_id)
        if state.run.status in _FINISHED_RUN_STATUSES:
            self._emit_run_ended(state.run)

    def _note_end_reason(self, event) -> None:
        reason = end_reason_of(self.run_id or "", event.text or "")
        if reason is not None:
            self.end_reason = reason

    def _emit_run_ended(self, run: RunRecord) -> None:
        if self._end_emitted:
            return
        self._end_emitted = True
        self.run_ended.emit(run)

    def detach(self) -> None:
        """Explicitly leave a run and return to idle: stop polling and clear projected state.
        The ledger run itself is untouched -- this only affects what this process is currently
        watching. Not called automatically when a run finishes; see refresh()."""
        self._timer.stop()
        self.run_id = None
        self.run = None
        self.end_reason = None
        self._end_emitted = False
        self._tasks = {}
        self._workers = {}
        self._approvals = {}
        self.tasks_cleared.emit()
        self.active_state_changed.emit(False)

    def refresh(self) -> None:
        """Emit signals for anything new or changed since the last poll. A no-op when not
        attached to a run.

        #038 O1 S3: sourced from one point-in-time read (ledger.read_for_refresh()) rather than
        six separate autocommit-mode calls -- under a concurrent spawn loop, a task moving PENDING
        -> IN_PROGRESS and its worker's creation land in the same ledger transaction, and reading
        them separately here could otherwise straddle that commit (e.g. show the task still
        PENDING alongside a worker that already exists)."""
        if self.run_id is None:
            return
        state = ledger.read_for_refresh(
            self.run_id, self._event_seq, self._message_seq, runs_root=self._runs_root
        )
        run = state.run
        self.run = run
        tasks = state.tasks
        workers = state.workers
        approvals = state.approvals

        for task_id, task in tasks.items():
            previous = self._tasks.get(task_id)
            if previous is None:
                self._tasks[task_id] = task
                self.task_added.emit(task)
            elif previous != task:
                self._tasks[task_id] = task
                self.task_updated.emit(task)

        for worker_id, worker in workers.items():
            previous = self._workers.get(worker_id)
            if previous is None:
                self._workers[worker_id] = worker
                self.worker_added.emit(worker)
            elif previous != worker:
                self._workers[worker_id] = worker
                self.worker_updated.emit(worker)
        for worker_id in list(self._workers):
            if worker_id not in workers:
                del self._workers[worker_id]
                self.worker_removed.emit(worker_id)

        for event in state.new_events:
            self._note_end_reason(event)
            self.work_log_added.emit(event)
        self._event_seq = state.event_seq

        for approval_id, approval in approvals.items():
            previous = self._approvals.get(approval_id)
            if previous is None or previous.status != approval.status:
                self._approvals[approval_id] = approval
                if approval.status == ApprovalStatus.WAITING:
                    self.approval_requested.emit(approval)
                else:
                    self.approval_resolved.emit(approval)

        for message in state.new_messages:
            self.chat_message_added.emit(message)
        self._message_seq = state.message_seq

        if run.status in _FINISHED_RUN_STATUSES:
            # Stop polling a run that will not change again, but leave everything rendered:
            # the operator wants to read the outcome, not watch it vanish (#038 Phase 2 review).
            # is_active stays True; an explicit detach() is what returns the dashboard to idle.
            self._timer.stop()
            self._emit_run_ended(run)
