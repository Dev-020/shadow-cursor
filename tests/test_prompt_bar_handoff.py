"""
The prompt bar's hand-off to the orchestrator (#038 O6, decisions 14-15): Alt + F1
sends the typed prompt and a fresh capture to RunHost.hand_off, off the Qt thread, and shows the
result on the response card; Ctrl + Space still goes to the frontline engine; [ELEVATE] does
nothing with OrchestrationConfig.allow_model_elevation off and hands the turn off with it on.

A fake RunHost, a fake capture and a temp transcript: no CLI, no screen grab, nothing under the
real %LOCALAPPDATA%\\ShadowCursor.
Run: python -m pytest tests/test_prompt_bar_handoff.py
"""

import os
import sys
import threading
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, Qt

pytestmark = pytest.mark.usefixtures("orchestrator_on")
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication

import src.prompt_bar as prompt_bar_module
from src import pointing
from src.cli_session import EnginePool, TurnContext
from src.config import HISTORY_CONFIG, ORCHESTRATION_CONFIG
from src.pointing import ScreenCapture, parse_reply_tags
from src.prompt_bar import HANDOFF_UNAVAILABLE, PromptBarWindow
from src.transcript import TranscriptRecorder


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class FakeHost:
    """RunHost.hand_off, recording its arguments, its thread and the attachment's bytes (read
    at the call, as RunHost copies them then)."""

    def __init__(self, result=None):
        self.result = result if result is not None else {"run_id": "r-7", "started": True, "orchestrator": {}}
        self.calls = []
        self.called = threading.Event()

    def hand_off(self, text, attachments=()):
        contents = []
        for path in attachments:
            with open(path, "rb") as f:
                contents.append(f.read())
        self.calls.append({"text": text, "attachments": list(attachments), "contents": contents,
                           "thread": threading.current_thread()})
        self.called.set()
        return self.result


class Harness:
    def __init__(self, app, tmp_path, monkeypatch, host=None, allow_model_elevation=None):
        self.app = app
        self.tmp_path = tmp_path
        history = replace(HISTORY_CONFIG, transcripts_dir=str(tmp_path / "transcripts"),
                          archive_dir=str(tmp_path / "archive"))
        self.pool = EnginePool()
        self.sent = []
        monkeypatch.setattr(self.pool, "send_prompt", self.sent.append)
        monkeypatch.setattr(prompt_bar_module, "capture_cursor_monitor_to_file", self._fake_capture)
        self.captures = []
        self.window = PromptBarWindow(self.pool, recorder=TranscriptRecorder(history), run_host=host,
                                      allow_model_elevation=allow_model_elevation)
        self.shown = []
        real_show = self.window.response_card.show_response
        monkeypatch.setattr(self.window.response_card, "show_response",
                            lambda engine, text, **kw: (self.shown.append((engine, text)), real_show(engine, text, **kw)))

    def _fake_capture(self, out_dir, **kwargs):
        # out_dir is the real engine workspace: never written; the test's folder is used instead
        folder = self.tmp_path / "captures"
        folder.mkdir(exist_ok=True)
        path = folder / f"screen-{len(self.captures) + 1}.jpg"
        path.write_bytes(b"jpeg-bytes-%d" % (len(self.captures) + 1))
        capture = ScreenCapture(str(path), 1280, 800, 0, 0, 2560, 1600)
        self.captures.append(capture)
        return capture

    def press(self, modifiers, key=Qt.Key.Key_Space):
        event = QKeyEvent(QEvent.Type.KeyPress, key, modifiers)
        self.window.input_box.keyPressEvent(event)

    def type_and_press(self, text, modifiers, key=Qt.Key.Key_Space):
        self.window.input_box.setText(text)
        self.press(modifiers, key)

    def type_and_hand_off(self, text):
        self.type_and_press(text, ALT, Qt.Key.Key_F1)

    def pump_until(self, condition, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.app.processEvents()
            if condition():
                return True
            time.sleep(0.005)
        self.app.processEvents()
        return condition()

    def close(self):
        for t in threading.enumerate():
            if t.name == "ShadowCursorHandOff":
                t.join(timeout=2.0)
        self.window.response_card.dismiss()
        self.window.response_card.close()
        self.window.response_card.deleteLater()
        self.window.close()
        self.window.deleteLater()
        self.pool.shutdown()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        self.app.processEvents()


CTRL_SHIFT = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
CTRL = Qt.KeyboardModifier.ControlModifier
ALT = Qt.KeyboardModifier.AltModifier


@pytest.fixture
def make(app, tmp_path, monkeypatch):
    made = []

    def build(**kwargs):
        harness = Harness(app, tmp_path, monkeypatch, **kwargs)
        made.append(harness)
        return harness

    yield build
    for harness in made:
        harness.close()


# ---- Alt + F1 --------------------------------------------------------------------------------

@pytest.mark.medium
def test_alt_f1_hands_the_prompt_and_a_fresh_capture_to_the_host_off_the_qt_thread(make):
    host = FakeHost()
    h = make(host=host)

    h.type_and_hand_off("  fix the failing build  ")

    assert h.pump_until(lambda: any("run r-7" in text for _, text in h.shown))
    assert len(host.calls) == 1
    call = host.calls[0]
    assert call["text"] == "fix the failing build"
    assert call["attachments"] == [h.captures[0].path]
    assert call["contents"] == [b"jpeg-bytes-1"]
    assert call["thread"] is not threading.main_thread()
    # The frontline engine got nothing, and the bar was cleared
    assert h.sent == []
    assert h.window.input_box.text() == "" and h.window.remembered_text == ""
    engine, text = h.shown[-1]
    assert engine == "orchestrator"
    assert text == "Handed to the orchestrator: run r-7."
    # The capture stays where the frontline keeps it: nothing is moved or deleted
    assert os.path.isfile(h.captures[0].path)


@pytest.mark.medium
def test_the_bar_window_itself_also_takes_alt_f1(make):
    host = FakeHost()
    h = make(host=host)
    h.window.input_box.setText("do it")
    h.window.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F1, ALT))
    assert host.called.wait(5)
    for t in threading.enumerate():
        if t.name == "ShadowCursorHandOff":
            t.join(timeout=2.0)
    assert h.sent == []


@pytest.mark.medium
@pytest.mark.parametrize("to_window", [False, True])
def test_ctrl_shift_space_sends_nothing_anywhere(make, to_window):
    """The old hand-off key (Hermes Desktop owns it globally) neither hands off nor submits."""
    host = FakeHost()
    h = make(host=host)
    h.window.input_box.setText("do it")
    event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, CTRL_SHIFT)
    (h.window.keyPressEvent if to_window else h.window.input_box.keyPressEvent)(event)
    h.pump_until(lambda: False, timeout=0.1)
    assert host.calls == [] and h.sent == []


@pytest.mark.medium
@pytest.mark.parametrize("modifiers", [
    Qt.KeyboardModifier.NoModifier,
    Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
    Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.ShiftModifier,
])
def test_f1_with_other_modifiers_is_not_the_hand_off(make, modifiers):
    host = FakeHost()
    h = make(host=host)
    h.type_and_press("do it", modifiers, Qt.Key.Key_F1)
    h.pump_until(lambda: False, timeout=0.1)
    assert host.calls == [] and h.sent == []


@pytest.mark.medium
def test_ctrl_space_still_goes_to_the_frontline_engine(make):
    host = FakeHost()
    h = make(host=host)

    h.type_and_press("where is Save?", CTRL)

    assert [c.prompt for c in h.sent] == ["where is Save?"]
    assert h.sent[0].capture is h.captures[0]
    h.pump_until(lambda: False, timeout=0.1)
    assert host.calls == []


@pytest.mark.medium
@pytest.mark.parametrize("result, expected", [
    ({"run_id": "r-9", "fed": True, "note": "run r-9 is already active"}, "Added to run r-9."),
    ({"refused": "no target repository: not a git repository"},
     "Not handed off: no target repository: not a git repository"),
    ({"run_id": "r-3", "started": False, "orchestrator": {"refused": "the CLI is missing"}},
     "Handed to the orchestrator: run r-3, but its orchestrator didn't start. the CLI is missing"),
])
def test_the_card_shows_what_became_of_the_hand_off(make, result, expected):
    host = FakeHost(result)
    h = make(host=host)
    h.type_and_hand_off("go")
    assert h.pump_until(lambda: any(text == expected for _, text in h.shown)), h.shown


@pytest.mark.parametrize("result, expected", [
    ({"run_id": "r-9", "fed": True, "orchestrator_attached": True}, "Added to run r-9."),
    ({"run_id": "r-9", "fed": True, "orchestrator_attached": False},
     "Added to run r-9. No orchestrator is running for run r-9, so this waits unread until one is started."),
    ({"run_id": "r-9", "fed": True, "orchestrator_attached": False, "orchestrator_restart_failed": "the CLI is missing"},
     "Added to run r-9. No orchestrator is running for run r-9 (restarting it failed: the CLI is missing), "
     "so this waits unread until one is started."),
    ({"run_id": "r-9", "fed": True, "orchestrator_attached": True, "orchestrator_restarted": True},
     "Added to run r-9. Run r-9's orchestrator wasn't running, so it was restarted."),
    ({"run_id": "r-2", "started": True, "orchestrator_attached": True, "stale_run": "r-1", "stale_run_attached": False},
     "Handed to the orchestrator: run r-2. Run r-1 is past its time limit and has no orchestrator."),
])
def test_the_card_says_when_no_orchestrator_is_running(result, expected):
    """#038 O6 fix step F (S3)."""
    assert PromptBarWindow.describe_hand_off(result) == expected


@pytest.mark.medium
def test_without_a_host_the_hand_off_says_so_and_sends_nothing(make):
    h = make(host=None)

    h.type_and_hand_off("refactor the parser")

    assert h.sent == []
    assert h.captures == []  # no capture is even taken
    assert h.shown[-1] == ("orchestrator", HANDOFF_UNAVAILABLE)
    # The text is kept, so Ctrl + Space can still send it to the frontline
    assert h.window.remembered_text == "refactor the parser"


@pytest.mark.medium
def test_an_empty_prompt_hands_nothing_off(make):
    host = FakeHost()
    h = make(host=host)
    h.type_and_hand_off("   ")
    h.pump_until(lambda: False, timeout=0.1)
    assert host.calls == [] and h.captures == []


# ---- [ELEVATE] (decision 15) -----------------------------------------------------------------

def test_elevation_is_off_by_default_no_rule_text_and_no_parsing():
    assert ORCHESTRATION_CONFIG.allow_model_elevation is False
    for rules in (pointing.CLAUDE_POINTING_RULES, pointing.AGY_POINTING_RULES, pointing.HERMES_POINTING_RULES):
        assert "ELEVATE" not in rules
    tags = parse_reply_tags("This needs code changes. [ELEVATE]")
    assert not tags.elevate and not tags.found_tag
    assert tags.display_text == "This needs code changes. [ELEVATE]"


def test_elevation_rule_and_parsing_when_allowed():
    rules = pointing.with_elevation_rule("base rules", True)
    assert rules == "base rules\n" + pointing.ELEVATE_RULE and "[ELEVATE]" in rules
    assert pointing.with_elevation_rule("base rules", False) == "base rules"
    tags = parse_reply_tags("This needs code changes. [POINT:none] [ELEVATE]", allow_elevation=True)
    assert tags.elevate and tags.found_tag
    assert tags.display_text == "This needs code changes."
    # Mid-sentence it stays text, like every other tag
    assert not parse_reply_tags("Say [ELEVATE] to hand off.", allow_elevation=True).elevate


def _elevated_turn(h):
    capture = h._fake_capture("unused")
    context = TurnContext(prompt="rename the module everywhere", capture=capture)
    h.window._on_engine_done("claude", "That needs edits across the repo. [ELEVATE]", context)
    return capture


@pytest.mark.medium
def test_an_elevate_reply_with_the_flag_off_is_just_text(make):
    host = FakeHost()
    h = make(host=host, allow_model_elevation=False)
    _elevated_turn(h)
    h.pump_until(lambda: False, timeout=0.1)
    assert host.calls == []
    assert h.shown[-1] == ("claude", "That needs edits across the repo. [ELEVATE]")


@pytest.mark.medium
def test_an_elevate_reply_with_the_flag_on_hands_the_turn_off(make):
    host = FakeHost()
    h = make(host=host, allow_model_elevation=True)

    capture = _elevated_turn(h)

    assert h.pump_until(lambda: any("run r-7" in text for _, text in h.shown))
    call = host.calls[0]
    assert call["text"] == "rename the module everywhere"
    assert call["thread"] is not threading.main_thread()
    # The turn's capture, staged before the transcript archived it: same name, same bytes
    assert [os.path.basename(p) for p in call["attachments"]] == [os.path.basename(capture.path)]
    assert call["contents"] == [b"jpeg-bytes-1"]
    assert h.pump_until(lambda: not os.path.exists(call["attachments"][0]))  # the staged copy is removed
    assert not os.path.exists(capture.path)  # archived by the transcript, as for any turn
    assert h.shown[-1] == ("orchestrator", "That needs edits across the repo.\n\nHanded to the orchestrator: run r-7.")
