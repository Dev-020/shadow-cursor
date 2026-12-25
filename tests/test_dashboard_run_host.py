"""
The dashboard's launcher and Chat composer reach the RunHost (#038 O6, decision 16): the idle
launcher calls RunHost.start_run off the Qt thread and attaches the projection to the run it
returns (a refusal is shown in Chat); with a live run the composer calls RunHost.feed and
writes no "You" row of its own; without a host both behave as before; --demo never uses it.

A fake RunHost over a temp ledger: no scheduler, no CLI, no git.
Run: python -m pytest tests/test_dashboard_run_host.py
"""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication, QLabel

import src.dashboard as dashboard_module
from src.dashboard import DashboardCanvas
from src.orchestration import ledger

pytestmark = [pytest.mark.medium, pytest.mark.usefixtures("orchestrator_on")]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class FakeHost:
    """start_run opens a real ledger run (so the projection can attach to it) unless told to
    refuse; feed records its call and writes the "You" mirror row, as RunHost.feed does."""

    def __init__(self, runs_root, *, start_result=None, feed_result=None):
        self.runs_root = runs_root
        self.start_result = start_result
        self.feed_result = feed_result
        self.starts, self.feeds = [], []
        self.fed = threading.Event()

    def start_run(self, goal, *, repo=None, engine=None, attachments=()):
        self.starts.append({"goal": goal, "thread": threading.current_thread()})
        if self.start_result is not None:
            return self.start_result
        run = ledger.open_run(goal, runs_root=self.runs_root)
        return {"run_id": run.run_id, "started": True, "orchestrator": {"started": run.run_id}, "attachments": []}

    def feed(self, run_id, text, attachments=()):
        self.feeds.append({"run_id": run_id, "text": text, "thread": threading.current_thread()})
        try:
            if self.feed_result is not None:
                return self.feed_result
            ledger.append_message(run_id, "You", text, role="user", runs_root=self.runs_root)
            return {"run_id": run_id, "fed": True}
        finally:
            self.fed.set()


@pytest.fixture
def make_canvas(app, monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard_module, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    made = []

    def build(**kwargs):
        canvas = DashboardCanvas(runs_root=tmp_path, **kwargs)
        made.append(canvas)
        return canvas

    yield build
    for canvas in made:
        canvas.close()


def pump_until(app, condition, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    app.processEvents()
    return condition()


def feed_texts(canvas):
    layout = canvas.chat_widget.transcript_feed.feed_layout
    widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
    return [(w.sender_name) for w in widgets if w is not None and hasattr(w, "sender_name")]


def launch(canvas, goal):
    canvas.chat_widget.empty_view.launcher_input.setText(goal)
    canvas.chat_widget.empty_view.start_btn.click()


def test_the_launcher_starts_the_run_through_the_host_off_the_qt_thread(app, make_canvas, tmp_path):
    host = FakeHost(tmp_path)
    canvas = make_canvas(run_host=host)

    launch(canvas, "Refactor the network stack")

    assert pump_until(app, lambda: canvas.orchestration_state.run_id is not None)
    assert [s["goal"] for s in host.starts] == ["Refactor the network stack"]
    assert host.starts[0]["thread"] is not threading.main_thread()
    run_id = canvas.orchestration_state.run_id
    assert canvas.chat_widget.run_id == run_id
    assert ledger.get_run(run_id, runs_root=tmp_path).goal == "Refactor the network stack"
    # The host made the only run: the launcher opened no bare ledger run of its own
    assert [r.run_id for r in ledger.list_runs(runs_root=tmp_path)] == [run_id]
    assert not canvas.is_idle


def test_a_refused_start_is_shown_in_chat(app, make_canvas, tmp_path):
    host = FakeHost(tmp_path, start_result={"refused": "no target repository: not a git repository"})
    canvas = make_canvas(run_host=host)

    launch(canvas, "Do something")

    assert pump_until(app, lambda: "Shadow Cursor" in feed_texts(canvas))
    assert canvas.orchestration_state.run_id is None
    assert ledger.list_runs(runs_root=tmp_path) == []


def test_a_launch_that_fed_the_live_run_attaches_to_it_and_says_so(app, make_canvas, tmp_path):
    live = ledger.open_run("the live run", runs_root=tmp_path)
    note = f"run {live.run_id} is already active in the repo; the goal was sent to its orchestrator"
    host = FakeHost(tmp_path, start_result={"run_id": live.run_id, "fed": True, "note": note})
    canvas = make_canvas(run_host=host)

    launch(canvas, "One more thing")

    assert pump_until(app, lambda: canvas.orchestration_state.run_id == live.run_id)
    assert pump_until(app, lambda: "Shadow Cursor" in feed_texts(canvas))


def repo_run(tmp_path, goal="the goal"):
    """A run with a recorded repo: one that has an orchestrator (#038 O6 fix step F, N3)."""
    return ledger.open_run(goal, "claude", base_branch="main", repo=str(tmp_path), runs_root=tmp_path)


def test_the_composer_feeds_the_live_run_through_the_host(app, make_canvas, tmp_path):
    host = FakeHost(tmp_path)
    canvas = make_canvas(run_host=host)
    run = repo_run(tmp_path)
    canvas.orchestration_state.attach(run.run_id)

    canvas.chat_widget.composer.input_field.setText("also update the docs")
    canvas.chat_widget.composer._submit()

    assert host.fed.wait(5)
    assert [(f["run_id"], f["text"]) for f in host.feeds] == [(run.run_id, "also update the docs")]
    assert host.feeds[0]["thread"] is not threading.main_thread()
    # Only the host's own mirror row: the composer appended none, so the line shows once
    messages = [m for m in ledger.list_messages(run.run_id, runs_root=tmp_path) if m.text == "also update the docs"]
    assert len(messages) == 1


def test_a_refused_feed_is_shown_in_chat(app, make_canvas, tmp_path):
    host = FakeHost(tmp_path, feed_result={"refused": "run r is done; it takes no more mail"})
    canvas = make_canvas(run_host=host)
    run = repo_run(tmp_path)
    canvas.orchestration_state.attach(run.run_id)

    canvas.chat_widget.composer.input_field.setText("hello?")
    canvas.chat_widget.composer._submit()

    assert pump_until(app, lambda: "Shadow Cursor" in feed_texts(canvas))
    assert not [m for m in ledger.list_messages(run.run_id, runs_root=tmp_path) if m.text == "hello?"]


def test_demo_never_uses_the_host(app, make_canvas, tmp_path):
    host = FakeHost(tmp_path)
    canvas = make_canvas(demo=True, run_host=host)
    assert canvas.run_host is None and canvas.chat_widget.run_host is None

    launch(canvas, "Screenshot run")

    pump_until(app, lambda: False, timeout=0.1)
    assert host.starts == []
    assert ledger.list_runs(runs_root=tmp_path) == []


def notices(canvas):
    layout = canvas.chat_widget.transcript_feed.feed_layout
    widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
    return [" ".join(label.text() for label in w.findChildren(QLabel))
            for w in widgets if w is not None and getattr(w, "sender_name", None) == "Shadow Cursor"]


def test_the_composer_keeps_the_plain_ledger_line_for_a_run_with_no_orchestrator(app, make_canvas, tmp_path):
    """#038 O6 fix step F (N3): an old no-repo launcher run never has an orchestrator, so the
    composer writes its line to the ledger as before, and the host is not called."""
    host = FakeHost(tmp_path)
    canvas = make_canvas(run_host=host)
    run = ledger.open_run("an old launcher run", runs_root=tmp_path)  # no repo
    canvas.orchestration_state.attach(run.run_id)

    canvas.chat_widget.composer.input_field.setText("a plain note")
    canvas.chat_widget.composer._submit()

    pump_until(app, lambda: False, timeout=0.1)
    assert host.feeds == []
    messages = [m for m in ledger.list_messages(run.run_id, runs_root=tmp_path) if m.text == "a plain note"]
    assert [(m.sender, m.role) for m in messages] == [("You", "user")]


def test_a_feed_to_a_run_with_no_orchestrator_says_so_in_chat(app, make_canvas, tmp_path):
    """#038 O6 fix step F (S3)."""
    run = repo_run(tmp_path)
    host = FakeHost(tmp_path, feed_result={"run_id": run.run_id, "fed": True, "orchestrator_attached": False})
    canvas = make_canvas(run_host=host)
    canvas.orchestration_state.attach(run.run_id)

    canvas.chat_widget.composer.input_field.setText("anyone there?")
    canvas.chat_widget.composer._submit()

    assert pump_until(app, lambda: any("No orchestrator is running" in t for t in notices(canvas))), notices(canvas)
    assert host.feeds[0]["run_id"] == run.run_id


def test_a_launch_names_a_stale_run_and_a_missing_orchestrator(app, make_canvas, tmp_path):
    """#038 O6 fix step F (S3): the dashboard's notice says plainly when the run the goal went to
    has no orchestrator, and names a stale run of the repo."""
    live = repo_run(tmp_path, "the live run")
    host = FakeHost(tmp_path, start_result={"run_id": live.run_id, "fed": True, "orchestrator_attached": False,
                                            "orchestrator_restart_failed": "the CLI is missing"})
    canvas = make_canvas(run_host=host)
    launch(canvas, "One more thing")
    assert pump_until(app, lambda: any("No orchestrator is running" in t and "the CLI is missing" in t
                                       for t in notices(canvas))), notices(canvas)

    fresh = repo_run(tmp_path, "a new run")
    host.start_result = {"run_id": fresh.run_id, "started": True, "orchestrator_attached": True,
                         "stale_run": "run-0042", "stale_run_attached": False}
    canvas2 = make_canvas(run_host=host)
    launch(canvas2, "Another")
    assert pump_until(app, lambda: any("run-0042 is past its time limit and has no orchestrator" in t
                                       for t in notices(canvas2))), notices(canvas2)
