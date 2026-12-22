"""
#038 O7 step R2 (internal notes decisions 2 and 5): the app's RunWatcher -- one timer
over orchestration.live_runs.snapshot -- and OrchestrationState's `run_ended`/`attached` signals.

A temp ledger; the watcher is driven by calling tick(), never by its timer.
Run: python -m pytest tests/test_run_watcher.py
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, live_runs
from src.orchestration.models import RunStatus, TransitionSource
from src.orchestration.state import OrchestrationState, end_reason_of
from src.run_watcher import RunWatcher


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def repo_run(root, goal="goal"):
    return ledger.open_run(goal, "claude", base_branch="main", repo=str(root), runs_root=root)


class Recorder:
    def __init__(self, watcher):
        self.changed, self.summaries, self.posted = [], [], []
        watcher.live_run_changed.connect(self.changed.append)
        watcher.live_summary.connect(self.summaries.append)
        watcher.notification_posted.connect(self.posted.append)


@pytest.mark.medium
def test_the_first_tick_reports_the_live_run_and_a_new_one_is_reported_once(app, tmp_path):
    ledger.open_run("no repo: never live", runs_root=tmp_path)
    watcher = RunWatcher(runs_root=tmp_path)
    rec = Recorder(watcher)
    assert watcher.current_run_id is None and not watcher.has_ticked

    watcher.tick()
    assert rec.changed == [None] and watcher.has_ticked

    first = repo_run(tmp_path)
    watcher.tick()
    watcher.tick()
    assert rec.changed == [None, first.run_id]
    assert watcher.current_run_id == first.run_id
    assert len(rec.summaries) == 3 and rec.summaries[-1].run_id == first.run_id  # every tick

    second = repo_run(tmp_path, "newer")
    watcher.tick()
    assert rec.changed[-1] == second.run_id


@pytest.mark.medium
def test_notifications_are_posted_once_across_runs_from_the_starting_cursor(app, tmp_path):
    a = repo_run(tmp_path)
    ledger.notify(a.run_id, "before the app started", urgency="attention", runs_root=tmp_path)
    watcher = RunWatcher(runs_root=tmp_path, cursor=live_runs.notification_cursor(runs_root=tmp_path))
    rec = Recorder(watcher)

    watcher.tick()
    assert rec.posted == []  # older notices never come back

    b = repo_run(tmp_path, "other")
    ledger.notify(a.run_id, "from a", urgency="urgent", runs_root=tmp_path)
    ledger.notify(b.run_id, "from b", urgency="info", runs_root=tmp_path)
    watcher.tick()
    watcher.tick()
    assert [(n.run_id, n.urgency, n.text) for n in rec.posted] == [
        (a.run_id, "urgent", "from a"), (b.run_id, "info", "from b"),
    ]
    assert watcher.cursor == live_runs.notification_cursor(runs_root=tmp_path)


@pytest.mark.medium
def test_an_unreadable_ledger_skips_the_tick(app, tmp_path):
    calls = []

    def broken(**kwargs):
        calls.append(kwargs)
        raise ledger.LedgerError("database is locked")

    watcher = RunWatcher(runs_root=tmp_path, cursor=7, snapshot_fn=broken)
    rec = Recorder(watcher)
    assert watcher.tick() is None
    assert calls == [{"runs_root": tmp_path, "after_notification": 7}]
    assert rec.changed == rec.summaries == [] and watcher.cursor == 7 and not watcher.has_ticked


@pytest.mark.medium
def test_a_watcher_without_a_cursor_takes_it_on_its_first_good_tick_and_posts_nothing_then(app, tmp_path):
    """O7 review (N3): the launch couldn't read the cursor. The first tick whose read fails
    changes nothing; the first good one takes the cursor and posts no notice (old notices never
    toast); later ones post as usual."""
    run = repo_run(tmp_path)
    ledger.notify(run.run_id, "before the app started", urgency="attention", runs_root=tmp_path)
    reads = []

    def cursor_fn(**kwargs):
        reads.append(kwargs)
        if len(reads) == 1:
            raise ledger.LedgerError("database is locked")
        return live_runs.notification_cursor(**kwargs)

    watcher = RunWatcher(runs_root=tmp_path, cursor=None, cursor_fn=cursor_fn)
    rec = Recorder(watcher)
    assert watcher.cursor is None

    assert watcher.tick() is None  # the faked failing read
    assert watcher.cursor is None and rec.changed == rec.posted == [] and not watcher.has_ticked

    assert watcher.tick() is not None
    assert watcher.cursor == live_runs.notification_cursor(runs_root=tmp_path)
    assert rec.changed == [run.run_id] and rec.posted == []  # the old notice never comes

    ledger.notify(run.run_id, "new", urgency="urgent", runs_root=tmp_path)
    watcher.tick()
    assert [n.text for n in rec.posted] == ["new"]
    assert len(reads) == 2  # taken once


@pytest.mark.medium
def test_the_timer_uses_the_configured_interval_and_stops(app, tmp_path):
    watcher = RunWatcher(runs_root=tmp_path)
    assert ORCHESTRATION_CONFIG.live_poll_interval_ms == 1000
    assert watcher._timer.interval() == 1000
    watcher.start()
    assert watcher.is_running()
    watcher.stop()
    assert not watcher.is_running()


# ---------------------------------------------------------------------------
# OrchestrationState: run_ended (decision 5) and attached
# ---------------------------------------------------------------------------


def test_end_reason_of_reads_the_ledgers_end_event():
    assert end_reason_of("run-0001", "run run-0001 ended (done): all merged") == "all merged"
    assert end_reason_of("run-0001", "run run-0002 ended (done): other run") is None
    assert end_reason_of("run-0001", "something else") is None


@pytest.mark.medium
def test_run_ended_fires_once_when_the_attached_run_ends_with_its_reason(app, tmp_path):
    run = repo_run(tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    ended, attached = [], []
    state.run_ended.connect(ended.append)
    state.attached.connect(attached.append)

    state.attach(run.run_id)
    assert attached == [run.run_id] and ended == []

    ledger.end_run_checked(run.run_id, reason="all merged", source=TransitionSource.TOOL, runs_root=tmp_path)
    state.refresh()
    state.refresh()
    assert [r.status for r in ended] == [RunStatus.DONE]
    assert state.end_reason == "all merged"


@pytest.mark.medium
def test_attaching_an_ended_run_reports_it_after_the_burst(app, tmp_path):
    run = repo_run(tmp_path)
    ledger.end_run_checked(run.run_id, failed=True, reason="tests kept failing", source=TransitionSource.TOOL,
                           runs_root=tmp_path)
    state = OrchestrationState(runs_root=tmp_path)
    order = []
    state.attached.connect(lambda rid: order.append(("attached", rid)))
    state.run_ended.connect(lambda r: order.append(("ended", r.status)))

    state.attach(run.run_id)
    assert order == [("attached", run.run_id), ("ended", RunStatus.FAILED)]
    assert state.end_reason == "tests kept failing"
    assert not state._timer.isActive()
