"""
The prompt bar's transcript, end to end (backlog #032, acceptance criteria #2, #3 and #4):
a prompt submitted on either engine leaves exactly one record, whatever ended the turn, its
screenshot is in the archive, and a broken transcript never costs the user their answer.

Drives a real PromptBarWindow against the fake CLIs (tests/fake_claude.py, tests/fake_agy.py).
No real claude/agy and no screen grab: the capture is faked, as a display would be needed.
Run: python -m pytest tests/test_prompt_bar_transcript.py
"""

import json
import os
import queue
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

import src.prompt_bar as prompt_bar_module
from src.cli_session import EnginePool
from src.config import ENGINE_CONFIG, HISTORY_CONFIG
from src.pointing import ScreenCapture
from src.prompt_bar import PromptBarWindow
from src.transcript import TranscriptRecorder, local_day

from test_agy_session import FakeAgySession
from test_claude_session import FakeClaudeSession

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class Bar:
    """A prompt bar wired to the fake CLIs, with its own transcript and archive folders."""

    def __init__(self, app, tmp_path, monkeypatch, history_overrides=None, presence_clock=None, **engine_overrides):
        self.app = app
        self.history = replace(HISTORY_CONFIG,
                               transcripts_dir=str(tmp_path / "transcripts"),
                               archive_dir=str(tmp_path / "archive"),
                               **(history_overrides or {}))
        self.config = replace(ENGINE_CONFIG,
                              workspace_dir=str(tmp_path / "agy"),
                              claude_workspace_dir=str(tmp_path / "claude"),
                              profiles_dir=str(tmp_path / "engines"),
                              **engine_overrides)
        pool = EnginePool()
        pool.engines["claude"] = FakeClaudeSession(pool.signals, self.config)
        pool.engines["agy"] = FakeAgySession(pool.signals, self.config)
        self.pool = pool
        self.commands = queue.Queue()
        self.window = PromptBarWindow(pool, self.commands, recorder=TranscriptRecorder(self.history), presence_clock=presence_clock)
        monkeypatch.setattr(prompt_bar_module, "capture_cursor_monitor_to_file", self._fake_capture)

    def _fake_capture(self, out_dir, **kwargs):
        """Writes a file where a real capture would, without needing a screen."""
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"screen-{int(time.time() * 1000)}.jpg")
        with open(path, "wb") as f:
            f.write(b"jpeg-bytes")
        return ScreenCapture(path, 1280, 800, 0, 0, 2560, 1600)

    def ask(self, prompt, engine="claude"):
        if self.pool.active_engine_key != engine:
            self.window.cycle_model()
        assert self.pool.active_engine_key == engine
        self.window.input_box.setText(prompt)
        self.window.submit_prompt()

    def records(self):
        path = os.path.join(self.history.transcripts_dir, f"{local_day(time.time())}.jsonl")
        if not os.path.isfile(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def wait_for_records(self, count, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            if len(self.records()) >= count:
                break
            time.sleep(0.01)
        self.app.processEvents()
        records = self.records()
        assert len(records) == count, f"expected {count} records, got {[r['outcome'] for r in records]}"
        return records

    def settle(self, seconds=0.4):
        """Keeps pumping, so a second record would show up if one were ever written."""
        end = time.time() + seconds
        while time.time() < end:
            self.app.processEvents()
            time.sleep(0.01)

    def wait_until(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(predicate())

    def queued_commands(self):
        drained = []
        while not self.commands.empty():
            drained.append(self.commands.get_nowait())
        return drained

    def close(self):
        self.window.response_card.dismiss()
        self.window.close()
        self.pool.shutdown()


@pytest.fixture
def bar(app, tmp_path, monkeypatch):
    made = Bar(app, tmp_path, monkeypatch)
    yield made
    made.close()


def test_an_answered_turn_is_recorded_on_both_engines(bar):
    bar.ask("where is save", engine="claude")
    bar.wait_for_records(1)
    bar.ask("and the menu", engine="agy")
    records = bar.wait_for_records(2)

    claude, agy = records
    assert claude["engine"] == "claude"
    assert claude["model"] == bar.config.claude_model
    assert claude["effort"] == bar.config.claude_effort
    assert claude["outcome"] == "answered"
    assert claude["error"] is None
    assert claude["prompt"] == "where is save"
    assert claude["reply"] == "answer to where is save image=True [POINT:10,20:thing]"
    assert claude["display_text"] == "answer to where is save image=True"
    assert claude["tags"]["point"] == {"x": 10, "y": 20, "label": "thing"}
    assert claude["tags"]["coordinate_grid"] is None
    assert claude["overlay_commands"][-1]["action"] == "cursor"
    assert claude["duration_sec"] >= 0

    assert agy["engine"] == "agy"
    assert agy["model"] == bar.config.agy_model
    assert agy["effort"] is None
    assert agy["outcome"] == "answered"
    assert agy["prompt"] == "and the menu"
    assert agy["tags"]["point"] == {"x": 1, "y": 2, "label": "thing"}
    assert agy["tags"]["coordinate_grid"] == 1000  # AGY answers on the 0-1000 grid (#033)


def test_the_record_points_at_the_archived_screenshot(bar):
    bar.ask("where is save", engine="claude")
    record, = bar.wait_for_records(1)

    screenshot = record["screenshot"]
    assert screenshot["archived"] is True
    assert screenshot["image_width"] == 1280
    assert screenshot["monitor"] == {"left": 0, "top": 0, "width": 2560, "height": 1600}
    assert os.path.dirname(screenshot["path"]) == os.path.join(bar.history.archive_dir,
                                                               local_day(time.time()))
    assert os.path.isfile(screenshot["path"])
    # It left the engine's working folder rather than being deleted
    assert os.listdir(bar.config.claude_workspace_dir) == ["fake_claude_env.json"]


def test_an_early_answer_is_recorded_exactly_once(bar):
    """Claude answers on the [POINT] tag ~1 s before `result`; only one record may come of it."""
    bar.ask("slowend", engine="claude")
    records = bar.wait_for_records(1)
    bar.settle(2.0)  # the fake's `result` arrives 1.5 s after the answer

    assert bar.records() == records
    assert records[0]["outcome"] == "answered"


def test_a_failed_turn_is_recorded_on_both_engines(bar):
    bar.ask("error", engine="claude")
    bar.wait_for_records(1)
    bar.ask("fail", engine="agy")
    claude, agy = bar.wait_for_records(2)

    assert (claude["outcome"], claude["error"]) == ("error", "API Error: overloaded")
    assert claude["reply"] == "" and claude["tags"]["found_tag"] is False
    assert claude["screenshot"]["archived"] is True  # the evidence survives a failed turn
    assert agy["outcome"] == "error"
    assert agy["error"]


def test_a_timed_out_turn_is_recorded(app, tmp_path, monkeypatch):
    bar = Bar(app, tmp_path, monkeypatch, turn_timeout_sec=1.0)
    try:
        bar.ask("hang", engine="agy")
        record, = bar.wait_for_records(1)
        assert record["outcome"] == "timeout"
        assert "No answer after" in record["error"]
        assert record["screenshot"]["archived"] is True
    finally:
        bar.close()


def test_a_cancelled_turn_and_its_queue_are_recorded(bar):
    bar.ask("hang", engine="agy")
    assert bar.wait_until(
        lambda: (
            len(bar.window.thread.exchanges) >= 1
            and bar.window.thread.exchanges[0].state == "running"
        ),
        timeout=2.0,
    )  # let the first prompt reach agy, so the second one queues behind it
    bar.ask("queued", engine="agy")
    bar.settle(0.2)

    bar.window.cancel_prompts()
    running, queued = bar.wait_for_records(2)

    assert running["prompt"] == "hang"
    assert running["outcome"] == "cancelled"
    assert queued["prompt"] == "queued"
    assert queued["outcome"] == "cancelled"
    # A prompt cancelled in the queue never reached agy, so it has no reply, but its screenshot
    # is archived like any other
    assert queued["reply"] == ""
    assert os.path.isfile(queued["screenshot"]["path"])


# ---- acceptance criterion #4: recording must never cost the user a turn ---

def test_a_broken_transcript_folder_does_not_break_the_turn(app, tmp_path, monkeypatch):
    blocked = tmp_path / "transcripts"
    blocked.write_text("a file where the transcript folder should be", encoding="utf-8")
    bar = Bar(app, tmp_path, monkeypatch)
    try:
        bar.ask("where is save", engine="claude")
        assert bar.wait_until(
            lambda: bar.window.last_answer == "answer to where is save image=True" and not bar.commands.empty(),
            timeout=3.0,
        )

        assert bar.records() == []  # nothing could be written
        assert bar.window.last_answer == "answer to where is save image=True"
        assert bar.window.response_card.body_label.text() == "answer to where is save image=True"
        assert [command["action"] for command in bar.queued_commands()] == ["cursor"]
    finally:
        bar.close()


def test_a_recorder_that_raises_does_not_break_the_turn(app, tmp_path, monkeypatch, capfd):
    bar = Bar(app, tmp_path, monkeypatch)
    try:
        def explode(record):
            raise RuntimeError("recorder is broken")

        monkeypatch.setattr(bar.window.recorder, "record", explode)
        bar.ask("where is save", engine="claude")
        assert bar.wait_until(
            lambda: bar.window.last_answer == "answer to where is save image=True" and not bar.commands.empty(),
            timeout=3.0,
        )

        assert bar.window.last_answer == "answer to where is save image=True"
        assert [command["action"] for command in bar.queued_commands()] == ["cursor"]
        assert "Could not record the claude turn" in capfd.readouterr().out
    finally:
        bar.close()


def test_a_failed_archive_still_records_the_turn(app, tmp_path, monkeypatch):
    import src.transcript as transcript_module
    bar = Bar(app, tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(transcript_module.os, "replace",
                            lambda *args: (_ for _ in ()).throw(OSError("access denied")))
        monkeypatch.setattr(transcript_module.shutil, "move",
                            lambda *args: (_ for _ in ()).throw(OSError("access denied")))
        bar.ask("where is save", engine="claude")
        record, = bar.wait_for_records(1)

        assert record["outcome"] == "answered"
        assert record["screenshot"]["archived"] is False
        # Still in the engine's working folder, where the capture was taken: never deleted
        assert os.path.isfile(record["screenshot"]["path"])
        assert bar.window.last_answer == "answer to where is save image=True"
    finally:
        bar.close()


def test_with_store_prompt_bar_writes_turns_to_store_and_no_daily_file(app, tmp_path, monkeypatch):
    from src import conversation_store as store

    runs_root = tmp_path / "runs"
    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()

    config = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path / "agy"),
        claude_workspace_dir=str(tmp_path / "claude"),
        profiles_dir=str(tmp_path / "engines"),
    )
    pool = EnginePool()
    pool.engines["claude"] = FakeClaudeSession(pool.signals, config)
    pool.engines["agy"] = FakeAgySession(pool.signals, config)
    commands = queue.Queue()
    window = PromptBarWindow(
        pool, commands, recorder=TranscriptRecorder(history, store=cs)
    )

    def _fake_capture(out_dir, **kwargs):
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"screen-{int(time.time() * 1000)}.jpg")
        with open(path, "wb") as f:
            f.write(b"jpeg-bytes")
        return ScreenCapture(path, 1280, 800, 0, 0, 2560, 1600)

    monkeypatch.setattr(prompt_bar_module, "capture_cursor_monitor_to_file", _fake_capture)

    emitted = []
    window.turn_recorded.connect(emitted.append)

    def _wait_emitted(count, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            app.processEvents()
            if len(emitted) >= count:
                break
            time.sleep(0.01)
        app.processEvents()
        assert len(emitted) == count

    try:
        window.input_box.setText("where is save")
        window.submit_prompt()
        _wait_emitted(1)

        window.cycle_model()
        assert pool.active_engine_key == "agy"
        window.input_box.setText("and the menu")
        window.submit_prompt()
        _wait_emitted(2)

        assert cs.flush() is True

        # No daily JSONL file was created.
        daily_path = os.path.join(history.transcripts_dir, f"{local_day(time.time())}.jsonl")
        assert not os.path.exists(daily_path)

        # Both turns are in the store with the exact same fields as the file tests.
        stored = store.frontline_turns(local_day(time.time()), runs_root=runs_root)
        assert len(stored) == 2
        claude, agy = stored
        assert claude == emitted[0]
        assert agy == emitted[1]

        assert claude["engine"] == "claude"
        assert claude["model"] == config.claude_model
        assert claude["effort"] == config.claude_effort
        assert claude["outcome"] == "answered"
        assert claude["prompt"] == "where is save"
        assert claude["display_text"] == "answer to where is save image=True"
        assert claude["tags"]["point"] == {"x": 10, "y": 20, "label": "thing"}
        assert claude["screenshot"]["archived"] is True
        assert os.path.isfile(claude["screenshot"]["path"])

        assert agy["engine"] == "agy"
        assert agy["model"] == config.agy_model
        assert agy["effort"] is None
        assert agy["outcome"] == "answered"
        assert agy["prompt"] == "and the menu"
        assert agy["tags"]["coordinate_grid"] == 1000

        exs = store.exchanges(role="frontline", runs_root=runs_root)
        assert len(exs) == 2
        assert all(ex.prompt.surface == "capsule" for ex in exs)
        assert all(ex.entries[0].shown_on == "card" and ex.entries[0].form == "short" for ex in exs)
    finally:
        window.response_card.dismiss()
        pool.shutdown()
        cs.stop()


def test_notes_colours_and_lifetimes_are_recorded_beside_the_old_keys(bar):
    """#082 P2: a record keeps markers and highlights as before and adds notes, and the colour and
    lifetime the model asked for only on the items that asked."""
    from src.cli_session import TurnContext

    path = os.path.join(bar.history.transcripts_dir, "..", "shot.jpg")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"jpeg-bytes")
    cap = ScreenCapture(path, 1280, 800, 0, 0, 2560, 1600)
    ctx = TurnContext(prompt="mark", capture=cap, surface="capsule")
    bar.window.thread.add_prompt(ctx, "claude")
    bar.window._on_turn_started("claude", ctx)
    bar.window._on_engine_done(
        "claude",
        'Done. [MARKER:10,20:a] [MARKER at=30,40 label="b" color=red for=30] [HIGHLIGHT:1,2,3,4:h] '
        '[NOTE at=5,6 text="say \\"hi\\"" style=plate]',
        ctx,
    )
    record, = bar.wait_for_records(1)
    tags = record["tags"]
    assert tags["markers"] == [{"x": 10, "y": 20, "label": "a"},
                               {"x": 30, "y": 40, "label": "b", "color": "red", "for": 30}]
    assert tags["highlights"] == [{"x": 1, "y": 2, "w": 3, "h": 4, "label": "h"}]
    assert tags["notes"] == [{"x": 5, "y": 6, "text": 'say "hi"', "color": None, "style": "plate", "for": None}]
    # the marker that asked for 30 s is a command of its own
    assert [c["action"] for c in record["overlay_commands"]] == ["shapes", "shapes"]
    assert [len(c["shapes"]) for c in record["overlay_commands"]] == [3, 1]
