"""
#038 O7 step R2 (internal notes decisions 3-7, 12-15, 19 and 22): the dashboard follows
the live run through the RunWatcher and shows a clear ended state; the Swarm cards, the kept work,
the top bar's run controls and the protected-close ApprovalCard reach the RunHost off the Qt
thread; the launcher's engine toggle is exclusive and passed to start_run.

A fake RunHost over a temp ledger: no scheduler, no CLI, no git. No window is shown (show() and
friends are replaced, and "open" is isVisible() replaced); the watcher is driven by tick().
Run: python -m pytest tests/test_dashboard_live_run.py
"""

import dataclasses
import os
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

pytestmark = pytest.mark.usefixtures("orchestrator_on")
from PyQt6.QtWidgets import QApplication

import src.dashboard as dashboard_module
from src import config as app_config
from src.dashboard import EXTEND_SECONDS, DashboardCanvas, stop_worker_text
from src.orchestration import ledger
from src.orchestration.models import ApprovalStatus, TransitionSource, WorkerState
from src.run_watcher import RunWatcher


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class FakeHost:
    """Records every user control with the thread it ran on; answers from `results`."""

    def __init__(self, runs_root, **results):
        self.runs_root = runs_root
        self.results = results
        self.calls = []
        self.lock = threading.Lock()
        self.attached = results.pop("attached", True)
        self.kept = results.pop("kept", [])
        self.kept_all = results.pop("kept_all", [])  # issue 20

    def _call(self, name, *args):
        with self.lock:
            self.calls.append((name, args, threading.current_thread()))
        return self.results.get(name, {"ok": True})

    def names(self):
        with self.lock:
            return [c[0] for c in self.calls]

    def call(self, name):
        with self.lock:
            return next(c for c in self.calls if c[0] == name)

    def start_run(self, goal, *, repo=None, engine=None, attachments=()):
        self._call("start_run", goal, engine)
        if "start_run" in self.results:
            return self.results["start_run"]
        run = ledger.open_run(goal, engine or "claude", base_branch="main", repo=str(self.runs_root),
                              runs_root=self.runs_root)
        return {"run_id": run.run_id, "started": True, "orchestrator_attached": True}

    def feed(self, run_id, text, attachments=()):
        return self._call("feed", run_id, text)

    def stop_worker(self, run_id, worker_id):
        return self._call("stop_worker", run_id, worker_id)

    def stop_run(self, run_id):
        return self._call("stop_run", run_id)

    def extend_run(self, run_id, seconds):
        return self._call("extend_run", run_id, seconds)

    def restart_orchestrator(self, run_id):
        return self._call("restart_orchestrator", run_id)

    def orchestrator_attached(self, run_id):
        self._call("orchestrator_attached", run_id)
        return self.attached

    def kept_work(self, run_id):
        self._call("kept_work", run_id)
        return self.kept

    def kept_work_all(self, repo=None):
        self._call("kept_work_all")
        return self.kept_all

    def discard_kept_work(self, run_id, worker_id):
        return self._call("discard_kept_work", run_id, worker_id)

    def approve_protected_close(self, run_id, approval_id):
        return self._call("approve_protected_close", run_id, approval_id)

    def decline_protected_close(self, run_id, approval_id):
        return self._call("decline_protected_close", run_id, approval_id)


@pytest.fixture
def make_canvas(app, monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(dashboard_module, "win32gui", SimpleNamespace(
        GetForegroundWindow=lambda: 0, SetForegroundWindow=lambda hwnd: None))
    made = []

    def build(*, host=None, watcher=True, **kwargs):
        run_watcher = RunWatcher(runs_root=tmp_path) if watcher else None
        canvas = DashboardCanvas(runs_root=tmp_path, run_host=host, run_watcher=run_watcher, **kwargs)
        for name in ("show", "raise_", "activateWindow", "setFocus"):
            monkeypatch.setattr(canvas, name, lambda: None)
        made.append(canvas)
        return canvas

    yield build
    for canvas in made:
        canvas.close()


@pytest.fixture
def thread_starts(monkeypatch):
    """O7 review (N4): the name of every thread started from now on. A negative check ("the host
    wasn't called") asserts no thread started, rather than waiting a while for one that might."""
    started = []
    real_start = threading.Thread.start

    def start(self):
        started.append(self.name)
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    return started


def pump_until(app, condition, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    app.processEvents()
    return condition()


def repo_run(root, goal="the goal"):
    return ledger.open_run(goal, "claude", base_branch="main", repo=str(root), runs_root=root)


def add_worker(root, run_id, n=1, name="Patch Author"):
    wid = f"w-{run_id}-{n}"
    ledger.transition(run_id, "worker", [wid], expect=None, to=WorkerState.STARTING,
                      source=TransitionSource.TOOL, name=name, role="author", runs_root=root)
    ledger.transition(run_id, "worker", [wid], expect=WorkerState.STARTING, to=WorkerState.WORKING,
                      source=TransitionSource.PROCESS, runs_root=root)
    return wid


def run_notices(canvas):
    feed = canvas.chat_widget.rooms["run"]
    layout = feed.feed_layout
    widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
    return [w.text_label.markdown_source for w in widgets
            if w is not None and getattr(w, "sender_name", None) == "Shadow Cursor"]


# ---------------------------------------------------------------------------
# Following the live run (decisions 3, 4, 6, 7)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_opening_with_a_live_run_shows_it_in_active_mode_and_marks_it_read(app, make_canvas, tmp_path):
    run = repo_run(tmp_path)
    ledger.notify(run.run_id, "needs you", urgency="attention", runs_root=tmp_path)
    canvas = make_canvas()
    assert canvas.is_idle

    canvas.show_dashboard()

    assert canvas.orchestration_state.run_id == run.run_id
    assert not canvas.is_idle and canvas.chat_widget.chat_stack.currentIndex() == 0
    assert pump_until(app, lambda: all(
        n.read_at is not None for n in ledger.list_notifications(run.run_id, runs_root=tmp_path)))


@pytest.mark.medium
def test_opening_with_no_live_run_shows_the_launcher(app, make_canvas, tmp_path):
    ledger.open_run("a run with no repo is never live", runs_root=tmp_path)
    canvas = make_canvas()
    canvas.set_idle_state(False)
    canvas.show_dashboard()
    assert canvas.is_idle and canvas.orchestration_state.run_id is None
    assert canvas.chat_widget.chat_stack.currentIndex() == 1


@pytest.mark.medium
def test_a_new_live_run_is_followed_on_the_next_tick_only_while_open(app, make_canvas, tmp_path, monkeypatch):
    first = repo_run(tmp_path)
    canvas = make_canvas()
    canvas.show_dashboard()
    assert canvas.orchestration_state.run_id == first.run_id

    second = repo_run(tmp_path, "handed off from the prompt bar")
    canvas.run_watcher.tick()  # hidden (never shown for real): not followed yet
    assert canvas.orchestration_state.run_id == first.run_id

    third = repo_run(tmp_path, "and another")
    monkeypatch.setattr(canvas, "isVisible", lambda: True)
    canvas.run_watcher.tick()
    assert canvas.orchestration_state.run_id == third.run_id
    assert canvas.topbar.task_label.text() == "and another"


@pytest.mark.medium
def test_the_next_run_attached_after_an_ended_one_shows_no_stale_end_badge(app, make_canvas, tmp_path, monkeypatch):
    """O7 review (S1): attaching a run clears the previous run's end word, badge and tooltip, so
    the new run's badge follows its own tasks."""
    first = repo_run(tmp_path, "first")
    canvas = make_canvas()
    monkeypatch.setattr(canvas, "isVisible", lambda: True)
    canvas.show_dashboard()
    ledger.end_run_checked(first.run_id, reason="all fixed", source=TransitionSource.TOOL, runs_root=tmp_path)
    canvas.orchestration_state.refresh()
    badge = canvas.topbar.step_badge
    assert badge.text() == "ended: done — all fixed" and badge.toolTip()

    second = repo_run(tmp_path, "second")
    canvas.run_watcher.tick()
    assert canvas.orchestration_state.run_id == second.run_id
    assert badge.text() == "no steps yet" and badge.toolTip() == ""
    assert not canvas.chat_widget.run_ended

    ledger.open_task(second.run_id, "one step", runs_root=tmp_path)
    canvas.orchestration_state.refresh()
    assert badge.text() == "step 0 of 1"


@pytest.mark.medium
def test_with_live_runs_in_two_repos_an_ended_run_keeps_its_state_until_a_newer_run(app, make_canvas, tmp_path,
                                                                                  monkeypatch):
    """O7 review (S2): the newer run ending doesn't hand the screen to the older run of the other
    repo, even when the watcher ticks before the projection polls (run_ended comes first); a run
    created after it is followed."""
    (tmp_path / "repoA").mkdir()
    (tmp_path / "repoB").mkdir()
    older = ledger.open_run("A", "claude", base_branch="main", repo=str(tmp_path / "repoA"), runs_root=tmp_path)
    newer = ledger.open_run("B", "claude", base_branch="main", repo=str(tmp_path / "repoB"), runs_root=tmp_path)
    canvas = make_canvas()
    monkeypatch.setattr(canvas, "isVisible", lambda: True)
    ended = []
    canvas.orchestration_state.run_ended.connect(ended.append)
    canvas.show_dashboard()
    assert canvas.orchestration_state.run_id == newer.run_id

    ledger.end_run_checked(newer.run_id, reason="B finished", source=TransitionSource.TOOL, runs_root=tmp_path)
    canvas.run_watcher.tick()  # the watcher first: it now reports the older run as live
    assert canvas.run_watcher.current_run_id == older.run_id
    assert [r.run_id for r in ended] == [newer.run_id]
    assert canvas.orchestration_state.run_id == newer.run_id and canvas.chat_widget.run_ended
    assert canvas.topbar.step_badge.text() == "ended: done — B finished"

    newest = ledger.open_run("C", "claude", base_branch="main", repo=str(tmp_path / "repoA"), runs_root=tmp_path)
    canvas.run_watcher.tick()
    assert canvas.orchestration_state.run_id == newest.run_id and not canvas.chat_widget.run_ended


@pytest.mark.medium
def test_notices_of_the_shown_run_are_marked_read_as_they_arrive_once_per_tick(app, make_canvas, tmp_path,
                                                                            monkeypatch, thread_starts):
    """O7 review (N6): while the dashboard is visible and showing a run, its notices are marked
    read off the Qt thread, one mark per tick; another run's notices, and a closed dashboard's,
    stay unread (the pill counts them)."""
    run = repo_run(tmp_path)
    canvas = make_canvas()
    canvas.show_dashboard()
    assert pump_until(app, lambda: "ShadowCursorMarkRead" in thread_starts)  # the open's own mark
    assert pump_until(app, lambda: not any(t.name == "ShadowCursorMarkRead" and t.is_alive() for t in threading.enumerate()))

    def unread(run_id):
        return [n for n in ledger.list_notifications(run_id, runs_root=tmp_path) if n.read_at is None]

    ledger.notify(run.run_id, "closed: stays unread", urgency="attention", runs_root=tmp_path)
    thread_starts.clear()
    canvas.run_watcher.tick()
    app.processEvents()
    assert "ShadowCursorMarkRead" not in thread_starts and len(unread(run.run_id)) == 1

    monkeypatch.setattr(canvas, "isVisible", lambda: True)
    ledger.notify(run.run_id, "one", urgency="attention", runs_root=tmp_path)
    ledger.notify(run.run_id, "two", urgency="urgent", runs_root=tmp_path)
    thread_starts.clear()
    canvas.run_watcher.tick()
    assert thread_starts == []  # queued, not started inside the tick
    assert pump_until(app, lambda: not unread(run.run_id))
    assert thread_starts.count("ShadowCursorMarkRead") == 1
    assert canvas.run_watcher.tick().unread_attention == 0

    other = ledger.open_run("elsewhere", "claude", base_branch="main", repo=str(tmp_path), runs_root=tmp_path)
    canvas.orchestration_state.attach(run.run_id)  # the user stays on the first run
    ledger.notify(other.run_id, "another run's", urgency="attention", runs_root=tmp_path)
    thread_starts.clear()
    canvas._on_notification_posted(SimpleNamespace(run_id=other.run_id))
    app.processEvents()
    assert "ShadowCursorMarkRead" not in thread_starts and len(unread(other.run_id)) == 1


@pytest.mark.medium
def test_active_with_no_live_run_shows_the_last_run_or_the_launcher(app, make_canvas, tmp_path):
    canvas = make_canvas()
    canvas.toggle_idle_state()
    assert canvas.is_idle  # nothing was ever attached: the launcher stays

    run = repo_run(tmp_path)
    canvas.show_dashboard()
    ledger.end_run_checked(run.run_id, source=TransitionSource.TOOL, runs_root=tmp_path)
    canvas.orchestration_state.refresh()
    canvas.chat_widget.new_run_btn.click()
    assert canvas.is_idle
    canvas.toggle_idle_state()
    assert not canvas.is_idle and canvas.orchestration_state.run_id == run.run_id
    assert canvas.chat_widget.run_ended


# ---------------------------------------------------------------------------
# A run that ends (decision 5)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_a_run_that_ends_shows_its_line_the_new_run_button_and_never_sends(app, make_canvas, tmp_path,
                                                                           thread_starts):
    host = FakeHost(tmp_path)
    canvas = make_canvas(host=host)
    run = repo_run(tmp_path)
    canvas.show_dashboard()
    assert canvas.chat_widget.composer.isVisibleTo(canvas.chat_widget)

    ledger.end_run_checked(run.run_id, reason="all three exports fixed", source=TransitionSource.TOOL,
                           runs_root=tmp_path)
    # What Scheduler._notify_run_ended files alongside the end (the ledger call alone files none)
    ledger.notify(run.run_id, f"Run {run.run_id} is done: all three exports fixed", urgency="attention",
                  runs_root=tmp_path)
    canvas.orchestration_state.refresh()

    # R3 (Orchestrator): the scheduler's notice is the Run room's one line about the end; the
    # dashboard adds none. The ended state shows on the badge, with the reason.
    assert run_notices(canvas) == [f"Run {run.run_id} is done: all three exports fixed"]
    assert canvas.topbar.step_badge.text() == "ended: done — all three exports fixed"
    chat = canvas.chat_widget
    assert chat.run_ended and not chat.composer.isVisibleTo(chat) and chat.ended_bar.isVisibleTo(chat)
    assert not canvas.topbar.run_controls.isVisibleTo(canvas.topbar)

    thread_starts.clear()
    chat._on_user_message("one more thing")  # even past the hidden composer
    assert thread_starts == []  # no feed was started (N4: checked, not waited for)
    assert "feed" not in host.names()
    assert not [m for m in ledger.list_messages(run.run_id, runs_root=tmp_path) if m.text == "one more thing"]

    chat.new_run_btn.click()
    assert canvas.is_idle and chat.chat_stack.currentIndex() == 1


@pytest.mark.medium
def test_a_stopped_run_reads_stopped(app, make_canvas, tmp_path):
    canvas = make_canvas()
    run = repo_run(tmp_path)
    canvas.show_dashboard()
    ledger.transition(run.run_id, "run", [run.run_id], expect=ledger.RunStatus.ACTIVE, to=ledger.RunStatus.CANCELLED,
                      source=TransitionSource.USER, runs_root=tmp_path)
    canvas.orchestration_state.refresh()
    assert not [n for n in run_notices(canvas) if "ended" in n]  # R3: no line from the dashboard
    assert canvas.topbar.step_badge.text() == "ended: stopped"
    assert canvas.chat_widget.run_ended


@pytest.mark.medium
def test_a_long_end_reason_is_cut_on_the_badge_and_whole_in_its_tooltip(app, make_canvas, tmp_path):
    canvas = make_canvas()
    run = repo_run(tmp_path)
    canvas.show_dashboard()
    reason = "fixed " + "every export " * 20
    ledger.end_run_checked(run.run_id, reason=reason, source=TransitionSource.TOOL, runs_root=tmp_path)
    canvas.orchestration_state.refresh()
    badge = canvas.topbar.step_badge
    assert len(badge.text()) == dashboard_module.END_BADGE_MAX_CHARS and badge.text().endswith("…")
    # O7 review (S3): the reason on its own line under "ended: done", so the tip shows as plain text
    assert badge.toolTip() == "ended: done\n" + reason.strip()


@pytest.mark.medium
def test_the_dashboard_reports_its_visibility_from_its_show_and_hide_events(app, make_canvas):
    from PyQt6.QtGui import QHideEvent, QShowEvent

    canvas = make_canvas()
    seen = []
    canvas.visibility_changed.connect(seen.append)
    canvas.showEvent(QShowEvent())  # the events themselves: no window is put on screen
    canvas.hideEvent(QHideEvent())
    assert seen == [True, False]


# ---------------------------------------------------------------------------
# Run controls (decision 15)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_run_controls_stop_restart_and_extend(app, make_canvas, tmp_path, monkeypatch, thread_starts):
    host = FakeHost(tmp_path, attached=True)
    canvas = make_canvas(host=host)
    run = repo_run(tmp_path)
    canvas.show_dashboard()
    bar = canvas.topbar
    assert pump_until(app, lambda: "orchestrator_attached" in host.names())
    assert bar.run_controls.isVisibleTo(bar)
    assert not bar.restart_btn.isVisibleTo(bar) and not bar.extend_btn.isVisibleTo(bar)

    # Restart only without a session (checked on each tick while the dashboard is open)
    host.attached = False
    thread_starts.clear()
    canvas.run_watcher.tick()
    assert thread_starts == []  # closed: not checked (N4: no check was started at all)
    assert not bar.restart_btn.isVisibleTo(bar)
    monkeypatch.setattr(canvas, "isVisible", lambda: True)
    canvas.run_watcher.tick()
    assert pump_until(app, lambda: bar.restart_btn.isVisibleTo(bar))
    bar.restart_btn.click()
    assert pump_until(app, lambda: "restart_orchestrator" in host.names())
    assert host.call("restart_orchestrator")[2] is not threading.main_thread()

    # Extend only past the deadline
    canvas.run_watcher.live_summary.emit(SimpleNamespace(run_id=run.run_id, past_deadline=True))
    assert bar.extend_btn.isVisibleTo(bar)
    bar.extend_btn.click()
    assert pump_until(app, lambda: "extend_run" in host.names())
    assert host.call("extend_run")[1] == (run.run_id, EXTEND_SECONDS)
    assert pump_until(app, lambda: not bar.extend_btn.isVisibleTo(bar))

    # Stop run asks first
    bar.stop_run_btn.click()
    assert bar.confirming_stop_run and bar.stop_run_btn.text() == "Stop run?"
    bar.cancel_stop_run_confirm()  # the 3 s timeout's slot
    bar.stop_run_btn.click()
    bar.stop_run_btn.click()
    assert pump_until(app, lambda: "stop_run" in host.names())
    name, args, thread = host.call("stop_run")
    assert args == (run.run_id,) and thread is not threading.main_thread()


@pytest.mark.medium
def test_run_controls_are_hidden_without_a_host(app, make_canvas, tmp_path):
    canvas = make_canvas()
    repo_run(tmp_path)
    canvas.show_dashboard()
    assert not canvas.topbar.run_controls.isVisibleTo(canvas.topbar)


@pytest.mark.medium
def test_a_refused_extend_is_a_notice(app, make_canvas, tmp_path):
    host = FakeHost(tmp_path, extend_run={"refused": "the run isn't active"})
    canvas = make_canvas(host=host)
    repo_run(tmp_path)
    canvas.show_dashboard()
    canvas._extend_run()
    assert pump_until(app, lambda: "The run wasn't extended: the run isn't active" in run_notices(canvas))


# ---------------------------------------------------------------------------
# Swarm cards and kept work (decisions 12-14)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_card_shows_the_ledgers_worker(app, make_canvas, tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "ORCHESTRATION_CONFIG",
                        dataclasses.replace(app_config.ORCHESTRATION_CONFIG, worker_max_turns=200))
    run = repo_run(tmp_path)
    wid = add_worker(tmp_path, run.run_id)
    ledger.update_worker_telemetry(run.run_id, wid, current_query="npm test", tokens=8100, turns=50,
                                   last_tool="Edit", runs_root=tmp_path)
    canvas = make_canvas()
    canvas.show_dashboard()
    card = canvas.inspector_widget.swarm_view.cards[wid]
    assert card.status == "WORKING" and card.cmd_lbl.text() == "npm test"
    assert card.bar.value() == 25 and card.turns_lbl.text() == "50/200 turns"
    assert "last tool: Edit" in card.meta_lbl.text() and card.tok_lbl.text() == "8.1k"
    # The chat has the worker's room, labelled with its name
    assert canvas.chat_widget.room_buttons[f"worker:{wid}"].text() == "Patch Author"


@pytest.mark.medium
def test_stop_needs_a_second_click_and_goes_to_the_host_off_the_qt_thread(app, make_canvas, tmp_path,
                                                                          thread_starts):
    host = FakeHost(tmp_path, stop_worker={"deferred": "closing"})
    run = repo_run(tmp_path)
    wid = add_worker(tmp_path, run.run_id)
    canvas = make_canvas(host=host)
    canvas.show_dashboard()
    card = canvas.inspector_widget.swarm_view.cards[wid]

    thread_starts.clear()
    card.term_btn.click()
    assert thread_starts == []  # the first click starts nothing (N4)
    assert "stop_worker" not in host.names() and card.confirming_stop
    card.cancel_stop_confirm()  # 3 s pass
    card.term_btn.click()
    card.term_btn.click()

    assert pump_until(app, lambda: f"{wid}: Stops after its close finishes." in run_notices(canvas))
    name, args, thread = host.call("stop_worker")
    assert args == (run.run_id, wid) and thread is not threading.main_thread()
    assert card.status == "WORKING"  # the ledger says so until the stop lands
    assert host.names().count("kept_work") >= 2  # at attach, and after the stop


def test_stop_worker_text_covers_each_result():
    assert stop_worker_text("w", {"stopped": "w", "cancelled": ["T-1"]}) == "Stopped w. Its tasks T-1 were cancelled."
    assert stop_worker_text("w", {"deferred": "closing"}) == "w: Stops after its close finishes."
    assert "already merged" in stop_worker_text("w", {"moot": "merged; finishing"})
    assert stop_worker_text("w", {"already": "stopped"}) == "w is already stopped."
    assert stop_worker_text("w", {"refused": "no such worker"}) == "w wasn't stopped: no such worker"


@pytest.mark.medium
def test_kept_work_shows_its_line_and_discard_calls_the_host(app, make_canvas, tmp_path, monkeypatch):
    run = repo_run(tmp_path)
    wid = add_worker(tmp_path, run.run_id)
    ledger.transition(run.run_id, "worker", [wid], expect=WorkerState.WORKING, to=WorkerState.STOPPED,
                      source=TransitionSource.USER, runs_root=tmp_path)
    folder = tmp_path / "claims" / wid
    folder.mkdir(parents=True)
    host = FakeHost(tmp_path, kept=[{"worker_id": wid, "branch": f"claim/{run.run_id}/{wid}", "commits": 2,
                                     "path": str(folder), "path_exists": True}],
                    discard_kept_work={"discarded": wid, "branch": f"claim/{run.run_id}/{wid}"})
    canvas = make_canvas(host=host)
    canvas.show_dashboard()
    card = canvas.inspector_widget.swarm_view.cards[wid]
    assert pump_until(app, lambda: card.kept_frame.isVisibleTo(card))
    assert card.kept_lbl.text() == f"Kept: claim/{run.run_id}/{wid}, 2 commits not merged"

    opened = []
    monkeypatch.setattr(os, "startfile", opened.append, raising=False)
    card.open_folder_btn.click()
    assert opened == [str(folder)]

    card.discard_btn.click()
    assert card.discard_btn.text() == "Discard?" and "discard_kept_work" not in host.names()
    host.kept = []  # what git says once it is discarded
    card.discard_btn.click()
    assert pump_until(app, lambda: "discard_kept_work" in host.names())
    name, args, thread = host.call("discard_kept_work")
    assert args == (run.run_id, wid) and thread is not threading.main_thread()
    assert pump_until(app, lambda: not card.kept_frame.isVisibleTo(card))


# ---------------------------------------------------------------------------
# The protected-close card (decision 19)
# ---------------------------------------------------------------------------


def protected_approval(root):
    run = repo_run(root)
    wid = add_worker(root, run.run_id)
    aid = ledger.request_approval(run.run_id, f"merge claim/{run.run_id}/{wid} into main", "AGENTS.md\nCLAUDE.md",
                                  wid, runs_root=root)
    return run, wid, aid


@pytest.mark.medium
def test_the_protected_close_card_decides_through_the_host_never_the_ledger(app, make_canvas, tmp_path, monkeypatch):
    run, wid, aid = protected_approval(tmp_path)
    host = FakeHost(tmp_path, approve_protected_close={"approved": aid, "worker_id": wid,
                                                       "close": {"refused": "the merge lock is busy"}})
    canvas = make_canvas(host=host)
    resolved = []
    monkeypatch.setattr(ledger, "resolve_approval", lambda *a, **k: resolved.append(a))
    canvas.show_dashboard()

    card = canvas.chat_widget._approval_cards[aid]
    assert card.protected and card.protected_files == ["AGENTS.md", "CLAUDE.md"]
    assert card.approve_btn.text() == "Approve merge" and card.decline_btn.text() == "Decline"
    assert card.always_shell_btn.isHidden()
    assert "AGENTS.md\nCLAUDE.md" in card.files_label.text()

    card.approve_btn.click()
    assert pump_until(app, lambda: "The merge was approved, but its close was refused: the merge lock is busy"
                      in run_notices(canvas))
    name, args, thread = host.call("approve_protected_close")
    assert args == (run.run_id, aid) and thread is not threading.main_thread()
    # O7 review (S4): a close that didn't start merged nothing, so the card waits again.
    assert not card.resolved and not card.button_container.isHidden()
    assert resolved == []


@pytest.mark.medium
def test_the_card_resolves_only_when_the_approved_close_started(app, make_canvas, tmp_path):
    """O7 review (S4): only a `close` answer of `{"closing"}` shows the card merged; `{"already":
    "closing"}` is a notice, with the buttons back, and a later APPROVED from the ledger doesn't
    mark it merged."""
    run, wid, aid = protected_approval(tmp_path)
    host = FakeHost(tmp_path, approve_protected_close={"approved": aid, "worker_id": wid,
                                                       "close": {"already": "closing"}})
    canvas = make_canvas(host=host)
    canvas.show_dashboard()
    card = canvas.chat_widget._approval_cards[aid]

    card.approve_btn.click()
    assert pump_until(app, lambda: any("close didn't start: a close is already closing" in t
                                       for t in run_notices(canvas)))
    assert not card.resolved and not card.button_container.isHidden()
    approved = ledger.resolve_approval(run.run_id, aid, ApprovalStatus.APPROVED, runs_root=tmp_path)
    canvas.chat_widget.on_approval_resolved(approved)  # the host resolved it before its close didn't start
    assert not card.resolved

    host.results["approve_protected_close"] = {"approved": aid, "worker_id": wid, "close": {"closing": wid}}
    card.approve_btn.click()
    assert pump_until(app, lambda: card.resolved)
    assert "approved by you" in card.status_label.text()


@pytest.mark.medium
def test_a_refused_decision_restores_the_buttons_and_decline_calls_the_host(app, make_canvas, tmp_path):
    run, wid, aid = protected_approval(tmp_path)
    host = FakeHost(tmp_path, approve_protected_close={"refused": f"{wid} is closing, not working"},
                    decline_protected_close={"declined": aid, "worker_id": wid, "mailed": True})
    canvas = make_canvas(host=host)
    canvas.show_dashboard()
    card = canvas.chat_widget._approval_cards[aid]

    card.approve_btn.click()
    assert pump_until(app, lambda: any("wasn't approved" in t for t in run_notices(canvas)))
    assert not card.resolved and not card.button_container.isHidden()

    card.decline_btn.click()
    assert pump_until(app, lambda: card.resolved)
    assert host.call("decline_protected_close")[1] == (run.run_id, aid)
    assert "declined" in card.status_label.text().lower()
    assert ledger.get_approval(run.run_id, aid, runs_root=tmp_path).status == ApprovalStatus.WAITING  # the fake host


@pytest.mark.medium
def test_an_expired_approval_shows_resolved_on_the_next_poll(app, make_canvas, tmp_path):
    run, wid, aid = protected_approval(tmp_path)
    canvas = make_canvas(host=FakeHost(tmp_path))
    canvas.show_dashboard()
    card = canvas.chat_widget._approval_cards[aid]
    ledger.resolve_approval(run.run_id, aid, ApprovalStatus.DENIED, runs_root=tmp_path)  # the scheduler's expiry
    canvas.orchestration_state.refresh()
    assert card.resolved and card.button_container.isHidden()


# ---------------------------------------------------------------------------
# The engine toggle (decision 22)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_engine_toggle_is_exclusive_defaults_to_the_config_and_reaches_start_run(app, make_canvas, tmp_path,
                                                                                     monkeypatch):
    monkeypatch.setattr(app_config, "ORCHESTRATION_CONFIG",
                        dataclasses.replace(app_config.ORCHESTRATION_CONFIG, orchestrator_engine="agy"))
    host = FakeHost(tmp_path)
    canvas = make_canvas(host=host, watcher=False)
    view = canvas.chat_widget.empty_view
    assert view.agy_btn.isChecked() and not view.claude_btn.isChecked()
    assert view.selected_engine() == "agy"

    view.claude_btn.click()
    assert view.claude_btn.isChecked() and not view.agy_btn.isChecked()
    view.claude_btn.click()  # exclusive: clicking the checked one keeps it checked
    assert view.selected_engine() == "claude"

    view.launcher_input.setText("Refactor the network stack")
    view.start_btn.click()
    assert pump_until(app, lambda: canvas.orchestration_state.run_id is not None)
    assert host.call("start_run")[1] == ("Refactor the network stack", "claude")


@pytest.mark.medium
def test_the_engine_toggle_defaults_to_claude(app, make_canvas, tmp_path):
    canvas = make_canvas(watcher=False)
    assert canvas.chat_widget.empty_view.claude_btn.isChecked()
    assert canvas.chat_widget.empty_view.selected_engine() == "claude"



@pytest.mark.medium
def test_a_refused_start_run_is_a_notice(app, make_canvas, tmp_path):
    """When start_run returns a refusal (e.g. untrusted target), show_notice displays it (#056 AC #1)."""
    refusal = "C:\\repo isn't trusted, so the orchestrator can't work there. Trust it in Full Shadow → Settings → Target & trust."
    host = FakeHost(tmp_path, start_run={"refused": refusal})
    canvas = make_canvas(host=host, watcher=False)
    view = canvas.chat_widget.empty_view
    view.launcher_input.setText("Build something")
    view.start_btn.click()
    assert pump_until(app, lambda: any(f"The run wasn't started: {refusal}" in t for t in run_notices(canvas)))
    assert canvas.orchestration_state.run_id is None
