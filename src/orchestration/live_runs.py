"""
What the app reads to follow the live run (#038 O7, internal notes decision 1). Qt-free.

The app's `RunWatcher` (R2) calls `snapshot` once a second; the dashboard, the overlay's pill and
the tray toasts all take what they show from it. Each call is **one read transaction** (WAL: it
never waits on a writer) and uses only indexed, cursor-based reads -- never `ledger.replay()`.

- `current_run(*, runs_root=None)`: the newest ACTIVE run that has a repo and isn't legacy, or
  None. A run past its wall-clock deadline is still the current run (`past_deadline` says so):
  the user extends or stops it from the dashboard.
- `snapshot(*, runs_root=None, after_notification=0, config=None) -> LiveSnapshot`: the current
  run, its counts, whether its deadline has passed, its unread `attention`+ notices, and every
  notification of **every** run with a rowid above `after_notification`, plus the new cursor.
- `notification_cursor(*, runs_root=None)`: the highest notification rowid now. The app starts
  from it, so notices from before its launch never toast.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from src.config import ORCHESTRATION_CONFIG, OrchestrationConfig
from src.orchestration import ledger
from src.orchestration.models import RunRecord, RunStatus, TaskStatus

# Plan Q6: these urgencies also toast and show on the pill.
ATTENTION_URGENCIES = ("attention", "urgent")


@dataclass(frozen=True)
class LiveNotification:
    """One notification as the app sees it: its rowid (the cursor), run, id, urgency and text."""

    rowid: int
    run_id: str
    notification_id: str
    urgency: str
    text: str
    created_at: str | None = None


@dataclass(frozen=True)
class LiveSnapshot:
    """One point in time. With no current run, `run` is None and the counts are empty.

    - `tasks_done`: COMPLETE tasks; `tasks_total`: every task that isn't CANCELLED (the pill's
      "3/5 done"); `tasks_by_status`: every task's status value -> count;
    - `workers_by_state`: every worker's state value -> count (the pill's "2 working");
    - `past_deadline` / `deadline` (ISO): the run's wall-clock limit (plan Q12);
    - `unread_attention`: the current run's unread `attention`/`urgent` notifications;
    - `notifications`: every run's notifications above the caller's cursor, oldest first;
      `cursor`: the cursor to pass next time."""

    run: RunRecord | None
    tasks_done: int = 0
    tasks_total: int = 0
    tasks_by_status: dict[str, int] = field(default_factory=dict)
    workers_by_state: dict[str, int] = field(default_factory=dict)
    past_deadline: bool = False
    deadline: str | None = None
    unread_attention: int = 0
    notifications: tuple[LiveNotification, ...] = ()
    cursor: int = 0

    @property
    def run_id(self) -> str | None:
        return self.run.run_id if self.run is not None else None


def _current_run(conn, runs_root) -> RunRecord | None:
    runs = ledger.list_runs(runs_root=runs_root, _conn_=conn)  # oldest first, legacy excluded
    for run in reversed(runs):
        if run.status == RunStatus.ACTIVE and not run.legacy and run.repo:
            return run
    return None


def current_run(*, runs_root=None) -> RunRecord | None:
    """The newest ACTIVE run that has a repo and isn't legacy, or None."""
    with ledger._read_txn(runs_root) as conn:
        return _current_run(conn, runs_root)


def notification_cursor(*, runs_root=None) -> int:
    """The highest notification rowid now (0 with none)."""
    return ledger.notification_rowid_max(runs_root=runs_root)


def snapshot(*, runs_root=None, after_notification: int = 0, config: OrchestrationConfig | None = None) -> LiveSnapshot:
    """See the module docstring. Raises `ledger.LedgerError` when the database can't be read."""
    config = config if config is not None else ORCHESTRATION_CONFIG
    with ledger._read_txn(runs_root) as conn:
        run = _current_run(conn, runs_root)
        found, cursor = ledger.read_new_notifications(after_notification, runs_root=runs_root, _conn_=conn)
        notifications = tuple(
            LiveNotification(
                rowid=n.rowid, run_id=n.run_id, notification_id=n.notification.id,
                urgency=n.notification.urgency, text=n.notification.text, created_at=n.notification.created_at,
            )
            for n in found
        )
        if run is None:
            return LiveSnapshot(run=None, notifications=notifications, cursor=cursor)
        tasks = ledger.list_tasks(run.run_id, runs_root=runs_root, _conn_=conn)
        workers = ledger.list_workers(run.run_id, runs_root=runs_root, _conn_=conn)
        unread = [
            n for n in ledger.list_notifications(run.run_id, runs_root=runs_root, _conn_=conn)
            if n.read_at is None and n.urgency in ATTENTION_URGENCIES
        ]
    tasks_by_status: dict[str, int] = {}
    for t in tasks:
        tasks_by_status[t.status.value] = tasks_by_status.get(t.status.value, 0) + 1
    workers_by_state: dict[str, int] = {}
    for w in workers:
        workers_by_state[w.state.value] = workers_by_state.get(w.state.value, 0) + 1
    deadline = ledger.run_deadline(run, config.run_wall_clock_sec)
    return LiveSnapshot(
        run=run,
        tasks_done=tasks_by_status.get(TaskStatus.COMPLETE.value, 0),
        tasks_total=sum(1 for t in tasks if t.status != TaskStatus.CANCELLED),
        tasks_by_status=tasks_by_status,
        workers_by_state=workers_by_state,
        past_deadline=deadline is not None and datetime.now(timezone.utc) >= deadline,
        deadline=deadline.isoformat() if deadline is not None else None,
        unread_attention=len(unread),
        notifications=notifications,
        cursor=cursor,
    )
