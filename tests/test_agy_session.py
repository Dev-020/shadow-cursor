"""
Queue, readiness, timeout and restart behaviour of AgySession, against tests/fake_agy.py.
No real agy, network or display needed.
Run: python -m pytest tests/test_agy_session.py
"""

import json
import os
import sys
import threading
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt6.QtCore import Qt

from src.cli_session import AgySession, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG
import pytest

pytestmark = pytest.mark.medium

FAKE_AGY = os.path.join(os.path.dirname(__file__), "fake_agy.py")


class FakeAgySession(AgySession):
    def _command(self):
        return [sys.executable, FAKE_AGY]


class Recorder:
    """Collects signals. DirectConnection because there is no Qt event loop in these tests."""
    def __init__(self, signals: EngineSignals):
        self.events = []
        self.changed = threading.Condition()
        direct = Qt.ConnectionType.DirectConnection
        signals.done_received.connect(lambda e, text, ctx: self._add("done", text, ctx), direct)
        signals.error_received.connect(lambda e, text, ctx: self._add("error", text, ctx), direct)
        signals.turn_started.connect(lambda e, ctx: self._add("started", None, ctx), direct)
        signals.turn_discarded.connect(lambda e, ctx: self._add("discarded", None, ctx), direct)
        signals.status_changed.connect(lambda e, text: self._add("status", text, None), direct)
        signals.queue_changed.connect(lambda e, n: self._add("queue", n, None), direct)

    def _add(self, kind, value, ctx):
        with self.changed:
            self.events.append((kind, value, ctx))
            self.changed.notify_all()

    def of(self, kind):
        return [(value, ctx) for k, value, ctx in self.events if k == kind]

    def wait_for(self, kind, count, timeout=10.0):
        deadline = time.time() + timeout
        with self.changed:
            while len(self.of(kind)) < count:
                remaining = deadline - time.time()
                assert remaining > 0, f"timed out waiting for {count} '{kind}' events: {self.events}"
                self.changed.wait(remaining)


def make_session(tmp_path, **overrides):
    config = replace(ENGINE_CONFIG, workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"), **overrides)
    signals = EngineSignals()
    session = FakeAgySession(signals, config)
    return session, Recorder(signals)


def test_prompt_sent_before_ready_is_answered(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        ctx = TurnContext(prompt="hello")
        session.submit(ctx)  # process not started yet
        rec.wait_for("done", 1)
        text, got_ctx = rec.of("done")[0]
        assert text == "echo: hello [POINT:1,2:thing]"
        assert got_ctx is ctx
    finally:
        session.stop()


def test_prompts_are_queued_and_answered_in_order(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.start()
        contexts = [TurnContext(prompt=p) for p in ("one", "two", "three")]
        for ctx in contexts:
            session.submit(ctx)
        rec.wait_for("done", 3)
        assert [ctx for _, ctx in rec.of("done")] == contexts
        assert [ctx for _, ctx in rec.of("started")] == contexts
        assert 2 in [n for n, _ in rec.of("queue")]  # two waited behind the first
        assert rec.of("queue")[-1][0] == 0
        assert not session.is_busy()
    finally:
        session.stop()


def test_progress_status_describes_screenshot_view(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.submit(TurnContext(prompt="where"))
        rec.wait_for("done", 1)
        assert "Looking at your screen..." in [text for text, _ in rec.of("status")]
    finally:
        session.stop()


def test_failed_turn_reports_error_and_queue_continues(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        failing = TurnContext(prompt="fail")
        after = TurnContext(prompt="after")
        session.submit(failing)
        session.submit(after)
        rec.wait_for("done", 1)
        assert rec.of("error")[0][1] is failing
        assert rec.of("done")[0][1] is after
    finally:
        session.stop()


def test_timeout_restarts_and_next_prompt_still_runs(tmp_path):
    session, rec = make_session(tmp_path, turn_timeout_sec=1.0)
    try:
        stuck = TurnContext(prompt="hang")
        after = TurnContext(prompt="after")
        session.submit(stuck)
        session.submit(after)
        rec.wait_for("error", 1)
        assert rec.of("error")[0][1] is stuck
        assert "No answer after" in rec.of("error")[0][0]
        rec.wait_for("done", 1)
        assert rec.of("done")[0][1] is after
    finally:
        session.stop()


def test_process_exit_mid_turn_fails_turn_and_restarts(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        dying = TurnContext(prompt="exit")
        after = TurnContext(prompt="after")
        session.submit(dying)
        session.submit(after)
        rec.wait_for("error", 1)
        assert rec.of("error")[0][1] is dying
        rec.wait_for("done", 1)
        assert rec.of("done")[0][1] is after
    finally:
        session.stop()


def test_cancel_all_drops_queue_and_session_recovers(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        running = TurnContext(prompt="hang")
        queued = TurnContext(prompt="queued")
        session.submit(running)
        session.submit(queued)
        rec.wait_for("started", 1)
        session.cancel_all()
        assert rec.of("error")[0] == ("Cancelled.", running)
        # The queued prompt never reached agy, so it has no answer, but it was submitted and
        # is reported once so the transcript can record it (#032)
        assert [ctx for _, ctx in rec.of("discarded")] == [queued]
        assert (running.outcome, queued.outcome) == ("cancelled", "cancelled")
        assert not session.is_busy()
        later = TurnContext(prompt="later")
        session.submit(later)
        rec.wait_for("done", 1)
        assert [ctx for _, ctx in rec.of("done")] == [later]
    finally:
        session.stop()


def test_turn_outcomes_are_labelled_for_the_transcript(tmp_path):
    """The transcript must not have to tell one ending from another by reading the message (#032)."""
    session, rec = make_session(tmp_path)
    try:
        answered, failed, dying = (TurnContext(prompt="hello"), TurnContext(prompt="fail"),
                                   TurnContext(prompt="exit"))
        session.submit(answered)
        rec.wait_for("done", 1)
        session.submit(failed)
        rec.wait_for("error", 1)
        session.submit(dying)
        rec.wait_for("error", 2)
        assert (answered.outcome, failed.outcome, dying.outcome) == ("answered", "error", "error")
    finally:
        session.stop()


def test_a_timed_out_turn_is_labelled_timeout(tmp_path):
    session, rec = make_session(tmp_path, turn_timeout_sec=1.0)
    try:
        stuck = TurnContext(prompt="hang")
        session.submit(stuck)
        rec.wait_for("error", 1)
        assert stuck.outcome == "timeout"
    finally:
        session.stop()


def test_agy_reports_its_model_without_an_effort(tmp_path):
    session, _ = make_session(tmp_path)
    assert (session.model, session.effort) == (session.config.agy_model, None)


def test_agy_command_does_not_skip_permissions(tmp_path):
    config = replace(ENGINE_CONFIG, workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"))
    command = AgySession(EngineSignals(), config)._command()
    assert "--dangerously-skip-permissions" not in command
    assert command[:5] == [config.agy_bin, "--input-format", "stream-json", "--output-format", "stream-json"]


def test_agy_runs_in_its_own_profile(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.submit(TurnContext(prompt="hello"))
        rec.wait_for("done", 1)
        with open(tmp_path / "fake_agy_env.json", encoding="utf-8") as f:
            env = json.load(f)
        home = session.config.agy_profile_dir
        assert env == {"USERPROFILE": home, "HOME": home,
                       "TEMP": os.path.join(home, "tmp"), "TMP": os.path.join(home, "tmp")}
        assert os.path.exists(os.path.join(home, ".gemini", "antigravity-cli", "settings.json"))
    finally:
        session.stop()


def test_unwritable_profile_fails_the_turn_instead_of_using_the_user_setup(tmp_path):
    blocker = tmp_path / "engines"
    blocker.write_text("not a directory")
    session, rec = make_session(tmp_path)
    try:
        ctx = TurnContext(prompt="hello")
        session.submit(ctx)
        rec.wait_for("error", 1)
        text, got_ctx = rec.of("error")[0]
        assert got_ctx is ctx
        assert "Failed to start agy" in text
        assert session.proc is None
        assert not (tmp_path / "fake_agy_env.json").exists()
    finally:
        session.stop()


def test_denied_tool_with_empty_reply_becomes_an_error(tmp_path, capfd):
    session, rec = make_session(tmp_path)
    try:
        ctx = TurnContext(prompt="deny")
        session.submit(ctx)
        rec.wait_for("error", 1)
        assert rec.of("error")[0] == ("AGY tried to use run_command, which Shadow Cursor blocks.", ctx)
        out = ""
        deadline = time.time() + 5  # stderr is read on its own thread and may land after the result
        while "PERMISSION DENIED (stderr)" not in out and time.time() < deadline:
            time.sleep(0.05)
            out += capfd.readouterr().out
        assert "agy: PERMISSION DENIED (command / RunCommand)" in out
        assert "agy: PERMISSION DENIED (stderr):" in out
    finally:
        session.stop()


def test_repeated_denials_are_caught_although_agy_lists_them_once(tmp_path, capfd):
    session, rec = make_session(tmp_path)
    try:
        first, second = TurnContext(prompt="deny"), TurnContext(prompt="deny again")
        answered, normal = TurnContext(prompt="denyanswer"), TurnContext(prompt="after")
        for ctx in (first, second, answered, normal):
            session.submit(ctx)
        rec.wait_for("done", 2)
        blocked = "AGY tried to use run_command, which Shadow Cursor blocks."
        # The second denial adds nothing to agy's list; the tool that never finished still catches it
        assert rec.of("error") == [(blocked, first), (blocked, second)]
        # A denial followed by an answer keeps the answer
        assert [ctx for _, ctx in rec.of("done")] == [answered, normal]
        out = capfd.readouterr().out
        assert out.count("agy: PERMISSION DENIED (command / RunCommand)") == 1
        assert out.count("agy: PERMISSION DENIED (never ran: run_command)") == 3
    finally:
        session.stop()
