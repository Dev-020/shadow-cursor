"""
RunWatcher -- the app's one poll of the live run (#038 O7, internal notes decision 2).

One app-wide `QTimer` (`OrchestrationConfig.live_poll_interval_ms`, 1 s) calls
`orchestration.live_runs.snapshot` -- one read transaction, cursor-based reads only, never
`ledger.replay()` -- and turns what it finds into three signals:

- `live_run_changed(object)`: the live run's id, or None, whenever it changes (the first tick
  always reports it);
- `live_summary(object)`: the `LiveSnapshot` of every tick (the run, its counts, whether its
  deadline has passed, its unread `attention`+ notices); a subscriber that repaints compares it
  with what it last showed;
- `notification_posted(object)`: each new `LiveNotification`, of any run, exactly once.

The dashboard, the overlay's pill and the tray toasts subscribe to it; none polls on its own for
these. It isn't built in `--demo`. `tick()` is public so tests drive it without a timer; a ledger
that can't be read is logged and the tick skipped (the cursor doesn't move).

A watcher built without a cursor (`cursor=None`: the launch couldn't read it, O7 review N3) takes
it on its first successful tick (`live_runs.notification_cursor`) and posts nothing that tick, so
notices from before it still never toast.
"""

from __future__ import annotations

import logging
from typing import Callable

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, live_runs

log = logging.getLogger(__name__)

_UNSET = object()


class RunWatcher(QObject):
    live_run_changed = pyqtSignal(object)  # str run id, or None
    live_summary = pyqtSignal(object)  # live_runs.LiveSnapshot
    notification_posted = pyqtSignal(object)  # live_runs.LiveNotification

    def __init__(
        self,
        *,
        runs_root=None,
        cursor: int | None = 0,
        interval_ms: int | None = None,
        snapshot_fn: Callable[..., live_runs.LiveSnapshot] | None = None,
        cursor_fn: Callable[..., int] | None = None,
        parent: QObject | None = None,
    ):
        """`cursor`: the notification rowid to start after (`live_runs.notification_cursor()`,
        taken before `RunHost.startup()`, so older notices never toast); None when it couldn't be
        read: then the first successful tick takes it (`cursor_fn`) and posts nothing.
        `snapshot_fn` and `cursor_fn` replace `live_runs.snapshot` and
        `live_runs.notification_cursor` in tests."""
        super().__init__(parent)
        self._runs_root = runs_root
        self._cursor: int | None = None if cursor is None else int(cursor)
        self._snapshot_fn = snapshot_fn or live_runs.snapshot
        self._cursor_fn = cursor_fn or live_runs.notification_cursor
        self._run_id: object = _UNSET
        self.last_snapshot: live_runs.LiveSnapshot | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(int(interval_ms if interval_ms is not None else ORCHESTRATION_CONFIG.live_poll_interval_ms))
        self._timer.timeout.connect(self.tick)

    @property
    def cursor(self) -> int | None:
        """The notification rowid posted up to; None until a watcher built without one has
        taken it."""
        return self._cursor

    @property
    def has_ticked(self) -> bool:
        return self._run_id is not _UNSET

    @property
    def current_run_id(self) -> str | None:
        """The live run as of the last tick (None before the first)."""
        return None if self._run_id is _UNSET else self._run_id  # type: ignore[return-value]

    def start(self) -> None:
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def is_running(self) -> bool:
        return self._timer.isActive()

    def tick(self) -> live_runs.LiveSnapshot | None:
        """One poll. Returns the snapshot, or None when the ledger couldn't be read."""
        fresh = self._cursor is None
        try:
            if fresh:
                # N3: the launch couldn't read the cursor; take it now, and post nothing this tick
                self._cursor = int(self._cursor_fn(runs_root=self._runs_root))
            snap = self._snapshot_fn(runs_root=self._runs_root, after_notification=self._cursor)
        except (ledger.LedgerError, OSError) as e:
            log.warning("run watcher: the ledger couldn't be read: %s", e)
            return None
        self._cursor = max(self._cursor, int(snap.cursor))
        self.last_snapshot = snap
        run_id = snap.run_id
        if self._run_id is _UNSET or run_id != self._run_id:
            self._run_id = run_id
            self.live_run_changed.emit(run_id)
        self.live_summary.emit(snap)
        if not fresh:
            for notification in snap.notifications:
                self.notification_posted.emit(notification)
        return snap
