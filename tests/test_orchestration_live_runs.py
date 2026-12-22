"""
#038 O7 step R1 (internal notes decisions 1 and 8): what the app reads to follow the live
run (`live_runs`, and the ledger's `read_new_notifications`, `notification_rowid_max` and
`mark_notifications_read`), and the Chat room a piece of mail is mirrored on.

Ledger only: a temp runs root, no scheduler, no git, no Qt.
Run: python -m pytest tests/test_orchestration_live_runs.py
"""

import dataclasses
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, live_runs
from src.orchestration.models import TaskStatus, TransitionSource, WorkerState
from ledger_test_helpers import close_task_for_tests, start_worker_for_tests

pytestmark = pytest.mark.medium


@pytest.fixture
def root(tmp_path):
    yield tmp_path
    ledger.close_connections(tmp_path)


def _run(root, *, repo="C:/repo", goal="goal"):
    return ledger.open_run(goal, "claude", base_branch="main", repo=repo, runs_root=root)


def _set_run(root, run_id, **columns):
    """Writes run columns a test needs that no public writer sets (legacy, created_at)."""
    ledger.close_connections(root)
    conn = sqlite3.connect(str(ledger.db_path(root)))
    try:
        for name, value in columns.items():
            conn.execute(f"UPDATE runs SET {name} = ? WHERE run_id = ?", (value, run_id))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# current_run
# ---------------------------------------------------------------------------


def test_current_run_is_the_newest_active_run_with_a_repo_that_isnt_legacy(root):
    assert live_runs.current_run(runs_root=root) is None
    older = _run(root)
    newer = _run(root)
    no_repo = _run(root, repo=None)
    legacy = _run(root)
    _set_run(root, legacy.run_id, legacy=1)
    assert live_runs.current_run(runs_root=root).run_id == newer.run_id
    assert no_repo.run_id != newer.run_id

    ledger.transition(newer.run_id, "run", [newer.run_id], expect=ledger.RunStatus.ACTIVE,
                      to=ledger.RunStatus.CANCELLED, source=TransitionSource.USER, runs_root=root)
    assert live_runs.current_run(runs_root=root).run_id == older.run_id

    ledger.transition(older.run_id, "run", [older.run_id], expect=ledger.RunStatus.ACTIVE,
                      to=ledger.RunStatus.CANCELLED, source=TransitionSource.USER, runs_root=root)
    assert live_runs.current_run(runs_root=root) is None
    snap = live_runs.snapshot(runs_root=root)
    assert snap.run is None and snap.run_id is None and snap.tasks_total == 0 and snap.workers_by_state == {}


# ---------------------------------------------------------------------------
# snapshot: the counts and the deadline
# ---------------------------------------------------------------------------


def test_snapshot_counts_the_current_runs_tasks_and_workers(root):
    run = _run(root)
    rid = run.run_id
    t1 = ledger.open_task(rid, "one", runs_root=root)
    t2 = ledger.open_task(rid, "two", runs_root=root)
    t3 = ledger.open_task(rid, "three", runs_root=root)
    t4 = ledger.open_task(rid, "four", runs_root=root)
    ledger.open_task(rid, "five", runs_root=root)
    start_worker_for_tests(rid, f"w-{rid}-1", [t1.id], runs_root=root)
    start_worker_for_tests(rid, f"w-{rid}-2", [t2.id], runs_root=root)
    start_worker_for_tests(rid, f"w-{rid}-3", [t3.id], runs_root=root)
    close_task_for_tests(rid, t1.id, "merged", runs_root=root)
    ledger.cancel_task(rid, t4.id, runs_root=root)
    ledger.transition(rid, "worker", [f"w-{rid}-3"], expect=WorkerState.WORKING, to=WorkerState.STOPPED,
                      source=TransitionSource.USER, runs_root=root)

    snap = live_runs.snapshot(runs_root=root)

    assert snap.run_id == rid
    assert snap.tasks_done == 1
    assert snap.tasks_total == 4  # the cancelled one isn't counted
    assert snap.tasks_by_status == {"complete": 1, "in_progress": 2, "pending": 1, "cancelled": 1}
    assert snap.workers_by_state == {"working": 2, "stopped": 1}
    assert snap.past_deadline is False and snap.deadline is not None


def test_snapshot_says_when_the_wall_clock_deadline_has_passed(root):
    run = _run(root)
    two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    _set_run(root, run.run_id, created_at=two_hours_ago)
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, run_wall_clock_sec=3600.0)
    snap = live_runs.snapshot(runs_root=root, config=cfg)
    assert snap.run_id == run.run_id  # still the current run: the user extends or stops it
    assert snap.past_deadline is True

    ledger.extend_run(run.run_id, 7200, source=TransitionSource.USER, runs_root=root)
    assert live_runs.snapshot(runs_root=root, config=cfg).past_deadline is False


# ---------------------------------------------------------------------------
# Notifications: across runs, after a cursor; the cursor at start; read marks
# ---------------------------------------------------------------------------


def test_notifications_across_runs_after_a_cursor_each_seen_once(root):
    a = _run(root)
    b = _run(root, repo=None)  # not the current run: its notices still arrive
    ledger.notify(a.run_id, "old one", urgency="attention", runs_root=root)
    start = live_runs.notification_cursor(runs_root=root)
    assert start > 0

    ledger.notify(a.run_id, "a says", urgency="info", runs_root=root)
    ledger.notify(b.run_id, "b says", urgency="urgent", runs_root=root)
    snap = live_runs.snapshot(runs_root=root, after_notification=start)
    assert [(n.run_id, n.urgency, n.text) for n in snap.notifications] == [
        (a.run_id, "info", "a says"), (b.run_id, "urgent", "b says"),
    ]
    assert [n.notification_id for n in snap.notifications] == ["NOTIFY-002", "NOTIFY-001"]
    assert snap.cursor == snap.notifications[-1].rowid > start

    again = live_runs.snapshot(runs_root=root, after_notification=snap.cursor)
    assert again.notifications == () and again.cursor == snap.cursor

    found, cursor = ledger.read_new_notifications(0, runs_root=root)
    assert [n.notification.text for n in found] == ["old one", "a says", "b says"] and cursor == snap.cursor


def test_the_cursor_at_start_is_zero_on_an_empty_database(root):
    assert live_runs.notification_cursor(runs_root=root) == 0
    assert live_runs.snapshot(runs_root=root).cursor == 0


def test_unread_attention_counts_until_the_run_is_marked_read(root):
    run = _run(root)
    other = _run(root, repo=None)
    ledger.notify(run.run_id, "fyi", urgency="info", runs_root=root)
    ledger.notify(run.run_id, "look", urgency="attention", runs_root=root)
    ledger.notify(run.run_id, "now", urgency="urgent", runs_root=root)
    ledger.notify(other.run_id, "elsewhere", urgency="urgent", runs_root=root)
    assert live_runs.snapshot(runs_root=root).unread_attention == 2

    assert ledger.mark_notifications_read(run.run_id, runs_root=root) == 3
    assert live_runs.snapshot(runs_root=root).unread_attention == 0
    assert all(n.read_at for n in ledger.list_notifications(run.run_id, runs_root=root))
    assert not ledger.list_notifications(other.run_id, runs_root=root)[0].read_at  # only that run
    assert ledger.mark_notifications_read(run.run_id, runs_root=root) == 0

    # an ended run can still be marked read
    ledger.transition(run.run_id, "run", [run.run_id], expect=ledger.RunStatus.ACTIVE,
                      to=ledger.RunStatus.CANCELLED, source=TransitionSource.USER, runs_root=root)
    ledger.notify(run.run_id, "after", urgency="attention", runs_root=root)
    assert ledger.mark_notifications_read(run.run_id, runs_root=root) == 1
    with pytest.raises(ledger.LedgerError):
        ledger.mark_notifications_read("run-9999", runs_root=root)


# ---------------------------------------------------------------------------
# Decision 8: the mail's Chat room
# ---------------------------------------------------------------------------


def _mirror(root, run_id, text):
    [m] = [m for m in ledger.list_messages(run_id, runs_root=root) if m.text == text]
    return m


def test_mail_between_the_orchestrator_and_a_worker_is_mirrored_in_the_workers_room(root):
    run = _run(root)
    rid = run.run_id
    task = ledger.open_task(rid, "one", runs_root=root)
    wid = f"w-{rid}-1"
    start_worker_for_tests(rid, wid, [task.id], runs_root=root)

    down = ledger.file_mail(rid, "orchestrator", wid, "note", "start here", runs_root=root)
    up = ledger.file_mail(rid, wid, "orchestrator", "question", "which file?", runs_root=root)
    outcome = ledger.file_mail(rid, ledger.SYSTEM_SENDER, wid, "outcome", "merged", runs_root=root)

    assert down.channel == up.channel == outcome.channel == f"worker:{wid}" == ledger.worker_channel(wid)
    assert _mirror(root, rid, "start here").channel == f"worker:{wid}"
    assert _mirror(root, rid, "which file?").channel == f"worker:{wid}"


def test_mail_to_or_from_the_user_stays_on_run_and_notify_stays_on_run(root):
    run = _run(root)
    rid = run.run_id
    task = ledger.open_task(rid, "one", runs_root=root)
    start_worker_for_tests(rid, f"w-{rid}-1", [task.id], runs_root=root)

    to_orch = ledger.file_mail(rid, ledger.USER_SENDER, "orchestrator", "note", "status please", runs_root=root)
    to_user = ledger.file_mail(rid, "orchestrator", ledger.USER_SENDER, "reply", "all good", runs_root=root)
    note = ledger.notify(rid, "heads up", urgency="attention", runs_root=root)

    assert to_orch.channel == to_user.channel == note.channel == "run"
    assert _mirror(root, rid, "heads up").channel == "run"


def test_the_worker_is_looked_up_in_the_run_not_guessed_from_its_id(root):
    run = _run(root)
    rid = run.run_id
    # A worker-shaped id with no worker record in this run, and the orchestrator's own notices.
    stranger = ledger.file_mail(rid, "orchestrator", f"w-{rid}-7", "note", "anyone?", runs_root=root)
    notice = ledger.file_mail(rid, ledger.SYSTEM_SENDER, "orchestrator", "notice", "fyi", runs_root=root)
    explicit = ledger.file_mail(rid, "orchestrator", f"w-{rid}-7", "note", "given", channel="status", runs_root=root)
    assert stranger.channel == notice.channel == "mail"
    assert explicit.channel == "status"  # a given channel is kept


def test_amendments_and_redirects_to_a_worker_land_in_its_room(root):
    run = _run(root)
    rid = run.run_id
    task = ledger.open_task(rid, "one", runs_root=root)
    wid = f"w-{rid}-1"
    start_worker_for_tests(rid, wid, [task.id], runs_root=root)
    ledger.update_task_and_notify(rid, task.id, mail_to=wid, mail_body="also do the docs", runs_root=root,
                                  description="now with docs")
    assert _mirror(root, rid, "also do the docs").channel == f"worker:{wid}"
