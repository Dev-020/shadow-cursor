"""
Unit tests for HermesSession against tests/fake_hermes.py.
Verifies one-shot execution, signal handling, image attachment, error handling,
session continuation, session recycling, and clean lifecycle without bare-process spawning.
Run: python -m pytest tests/test_hermes_session.py
"""

import os
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PIL import Image

from src.cli_session import HermesSession, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG
from src.pointing import ScreenCapture
from test_agy_session import Recorder
import pytest

pytestmark = pytest.mark.medium

FAKE_HERMES = os.path.join(os.path.dirname(__file__), "fake_hermes.py")


class FakeHermesSession(HermesSession):
    def _cli_prefix(self):
        return [sys.executable, FAKE_HERMES, "chat"]


def make_session(tmp_path, **overrides):
    config = replace(
        ENGINE_CONFIG,
        hermes_workspace_dir=str(tmp_path / "hermes_ws"),
        profiles_dir=str(tmp_path / "engines"),
        **overrides
    )
    signals = EngineSignals()
    return FakeHermesSession(signals, config), Recorder(signals)


def make_capture(tmp_path):
    path = os.path.join(str(tmp_path), "test_screen.jpg")
    Image.new("RGB", (64, 40), "blue").save(path, format="JPEG")
    return ScreenCapture(path, 64, 40, 0, 0, 1920, 1080)


def wait_for_idle(session, timeout=2.0):
    start = time.time()
    while time.time() - start < timeout:
        with session.lock:
            if session.proc is None and session.current is None:
                return True
        time.sleep(0.02)
    return False


def test_hermes_does_not_spawn_bare_process_on_start(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.start()
        assert session.is_ready is True
        assert session.proc is None  # No bare process running!
        assert os.path.exists(session._workspace_dir())
    finally:
        session.stop()


def test_hermes_query_and_image(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        ctx = TurnContext(prompt="point to clock", capture=make_capture(tmp_path))
        session.submit(ctx)
        rec.wait_for("done", 1)

        text, got_ctx = rec.of("done")[0]
        assert "point to clock" in text
        assert "image=True" in text
        assert "[POINT:10,20:target]" in text
        assert got_ctx is ctx
        assert wait_for_idle(session)
        assert session.proc is None  # Cleaned up after one-shot turn
    finally:
        session.stop()


def test_hermes_error_handling(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        ctx = TurnContext(prompt="error query")
        session.submit(ctx)
        rec.wait_for("error", 1)

        err_text, got_ctx = rec.of("error")[0]
        assert "API Error: overloaded" in err_text
        assert got_ctx is ctx
        assert wait_for_idle(session)
        assert session.proc is None
        assert session.current_session_id is None
    finally:
        session.stop()


def test_hermes_session_continuation(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        first = TurnContext(prompt="first query")
        session.submit(first)
        rec.wait_for("done", 1)
        text1, _ = rec.of("done")[0]
        assert "session=session_auto_123" in text1
        assert session.current_session_id == "session_auto_123"
        assert wait_for_idle(session)

        # Second prompt continues the same session via --resume
        second = TurnContext(prompt="second query")
        session.submit(second)
        rec.wait_for("done", 2)
        text2, _ = rec.of("done")[1]
        assert "session=session_auto_123" in text2
        assert session.current_session_id == "session_auto_123"
    finally:
        session.stop()


def test_hermes_session_recycling_after_n_turns(tmp_path):
    # Configure recycling after 2 turns to prevent context bloat
    session, rec = make_session(tmp_path, hermes_turns_per_session=2)
    try:
        # Turn 1: Starts session
        session.submit(TurnContext(prompt="turn 1"))
        rec.wait_for("done", 1)
        assert session.current_session_id == "session_auto_123"
        assert wait_for_idle(session)

        # Turn 2: Continues session, hits limit (2 turns) and resets
        session.submit(TurnContext(prompt="turn 2"))
        rec.wait_for("done", 2)
        assert wait_for_idle(session)
        # Session ID is reset for the next turn
        assert session.current_session_id is None
    finally:
        session.stop()


def test_hermes_cancel_all_resets_session(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.submit(TurnContext(prompt="turn 1"))
        rec.wait_for("done", 1)
        assert session.current_session_id == "session_auto_123"

        session.cancel_all()
        assert session.current_session_id is None
    finally:
        session.stop()


def test_hermes_suspend(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.start()
        assert session.is_ready is True
        assert session.suspend() is True
        assert session.is_ready is False
    finally:
        session.stop()
