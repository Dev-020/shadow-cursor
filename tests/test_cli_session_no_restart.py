"""
BaseCliSession with auto_restart = False (#038 O4a step D1): an exit, a turn timeout or
cancel_all() ends the session and calls _on_process_lost(reason) instead of starting a new
process; an explicit stop() never calls it; _on_raw_line sees every stdout line before parsing.
The frontline default (auto_restart = True) is covered unchanged by test_agy_session.py and
test_claude_session.py. Against tests/fake_agy.py; no real agy, no display.
Run: python -m pytest tests/test_cli_session_no_restart.py
"""

import os
import sys
import threading
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.cli_session import AgySession, BaseCliSession, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG
from test_agy_session import FAKE_AGY, Recorder
import pytest


class NoRestartAgySession(AgySession):
    auto_restart = False

    def __init__(self, signals, config):
        super().__init__(signals, config)
        self.lost = []
        self.raw_lines = []
        self.starts = 0
        self.changed = threading.Condition()

    def _command(self):
        return [sys.executable, FAKE_AGY]

    def start(self):
        self.starts += 1
        super().start()

    def _on_process_lost(self, reason):
        with self.changed:
            self.lost.append(reason)
            self.changed.notify_all()

    def _on_raw_line(self, line):
        self.raw_lines.append(line)

    def wait_lost(self, timeout=10.0):
        deadline = time.time() + timeout
        with self.changed:
            while not self.lost:
                remaining = deadline - time.time()
                assert remaining > 0, "timed out waiting for _on_process_lost"
                self.changed.wait(remaining)


def make_session(tmp_path, **overrides):
    config = replace(ENGINE_CONFIG, workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"), **overrides)
    signals = EngineSignals()
    return NoRestartAgySession(signals, config), Recorder(signals)


def test_the_frontline_default_still_restarts():
    assert BaseCliSession.auto_restart is True
    assert AgySession.auto_restart is True


@pytest.mark.medium
def test_an_exit_mid_turn_ends_the_session_without_a_restart(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.submit(TurnContext(prompt="exit now"))
        queued = TurnContext(prompt="never runs")
        session.submit(queued)
        session.wait_lost()
        rec.wait_for("error", 1)
        rec.wait_for("discarded", 1)

        assert session.lost == ["exit"]
        assert "exited before answering" in rec.of("error")[0][0]
        assert rec.of("discarded")[0][1] is queued and queued.outcome == "cancelled"
        time.sleep(0.3)
        assert session.starts == 1 and session.proc is None
        assert not session.is_busy()

        # An ended session never spawns again, whatever is submitted to it.
        session.submit(TurnContext(prompt="hello"))
        time.sleep(0.3)
        assert session.starts == 1 and session.proc is None  # start() isn't even called
        assert session.lost == ["exit"]
    finally:
        session.stop()


@pytest.mark.medium
def test_a_turn_timeout_ends_the_session_without_a_restart(tmp_path):
    session, rec = make_session(tmp_path, turn_timeout_sec=1.0)
    try:
        stuck = TurnContext(prompt="hang forever")
        session.submit(stuck)
        session.wait_lost()
        rec.wait_for("error", 1)

        assert session.lost == ["timeout"]
        text = rec.of("error")[0][0]
        assert text.startswith("No answer after 1s.") and "Restarted" not in text
        assert stuck.outcome == "timeout"
        time.sleep(0.3)
        assert session.starts == 1 and session.proc is None
    finally:
        session.stop()


@pytest.mark.medium
def test_cancel_all_ends_the_session_without_a_restart(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        running = TurnContext(prompt="hang forever")
        queued = TurnContext(prompt="queued")
        session.submit(running)
        session.submit(queued)
        rec.wait_for("started", 1)

        session.cancel_all()

        assert session.lost == ["cancelled"]
        assert (running.outcome, queued.outcome) == ("cancelled", "cancelled")
        assert session.starts == 1 and session.proc is None
    finally:
        session.stop()


@pytest.mark.medium
def test_an_explicit_stop_never_reports_a_lost_process(tmp_path):
    session, rec = make_session(tmp_path, turn_timeout_sec=1.0)
    session.submit(TurnContext(prompt="hang forever"))
    rec.wait_for("started", 1)

    session.stop()
    time.sleep(1.5)  # past the (cancelled) watchdog, and the reader has seen the process die

    assert session.lost == []
    assert session.starts == 1


@pytest.mark.medium
def test_every_stdout_line_reaches_on_raw_line_before_it_is_parsed(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.submit(TurnContext(prompt="hello"))
        rec.wait_for("done", 1)
        assert session.raw_lines[0].startswith('{"event": "init"')
        assert any('"event": "result"' in line for line in session.raw_lines)
        assert all(line == line.strip() and line for line in session.raw_lines)
    finally:
        session.stop()


class _ExitedProc:
    """A process that has exited while the reader thread hasn't reached _on_exit for it yet."""

    def poll(self):
        return 1

    def kill(self):
        pass


@pytest.mark.medium
def test_a_submit_to_an_exited_process_refuses_and_reports_the_loss_once(tmp_path, monkeypatch):
    """#038 O4a fix B1: the process has exited (poll() is set) but its reader thread hasn't called
    _on_exit yet. A submit() then must not spawn a fresh, blank process; it refuses, the loss is
    reported once, and the reader's own late _on_exit for that process reports nothing more."""
    from src import cli_session

    spawned = []
    monkeypatch.setattr(cli_session.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    session, rec = make_session(tmp_path)
    old = _ExitedProc()
    session.proc = old
    session.is_ready = True
    session.had_process = True

    refused = TurnContext(prompt="[mail] you have 1 unread message")
    assert session.submit(refused) is False
    assert spawned == [] and session.starts == 0
    assert session.lost == ["exit"]
    assert session.proc is None and session.stopping and not session.is_busy()

    session._on_exit(old)  # the reader thread finally sees EOF
    assert session.lost == ["exit"]
    assert session.submit(TurnContext(prompt="again")) is True  # queued on an ended session...
    assert spawned == [] and session.starts == 0  # ...and still nothing is spawned
    assert session.lost == ["exit"]


@pytest.mark.medium
def test_a_frontline_submit_to_an_exited_process_still_restarts_it(tmp_path, monkeypatch):
    """The frontline default (auto_restart True) is unchanged: a submit to an exited process
    starts a new one."""
    session = AgySession(EngineSignals(), replace(ENGINE_CONFIG, workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines")))
    starts = []
    monkeypatch.setattr(session, "start", lambda: starts.append(True))
    session.proc = _ExitedProc()
    assert session.submit(TurnContext(prompt="hello")) is True
    assert starts == [True] and len(session.pending) == 1
