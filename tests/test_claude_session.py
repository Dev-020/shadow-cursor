"""
ClaudeSession against tests/fake_claude.py: inline screenshot payload, early answer on the
[POINT] tag, errors, queueing and session recycling. No real Claude Code needed.
Run: python -m pytest tests/test_claude_session.py
"""

import json
import os
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PIL import Image

from src.cli_session import ClaudeSession, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG
from src.pointing import ScreenCapture
from test_agy_session import Recorder
import pytest

pytestmark = pytest.mark.medium

FAKE_CLAUDE = os.path.join(os.path.dirname(__file__), "fake_claude.py")


class FakeClaudeSession(ClaudeSession):
    def _command(self):
        return [sys.executable, FAKE_CLAUDE]


def make_session(tmp_path, **overrides):
    config = replace(ENGINE_CONFIG, claude_workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"), **overrides)
    signals = EngineSignals()
    return FakeClaudeSession(signals, config), Recorder(signals)


def make_capture(tmp_path):
    path = os.path.join(str(tmp_path), "screen-1.jpg")
    Image.new("RGB", (64, 40), "red").save(path, format="JPEG")
    return ScreenCapture(path, 64, 40, 0, 0, 1920, 1200)


def test_screenshot_is_sent_inline_and_answer_parsed(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        ctx = TurnContext(prompt="where", capture=make_capture(tmp_path))
        session.submit(ctx)
        rec.wait_for("done", 1)
        text, got_ctx = rec.of("done")[0]
        assert text == "answer to where image=True [POINT:10,20:thing]"
        assert got_ctx is ctx
    finally:
        session.stop()


def test_answer_with_tag_is_shown_before_result(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        first = TurnContext(prompt="slowend", capture=make_capture(tmp_path))
        second = TurnContext(prompt="next")
        session.submit(first)
        session.submit(second)
        rec.wait_for("done", 1, timeout=1.0)  # fake waits 1.5 s before `result`
        assert rec.of("done")[0][1] is first
        assert len(rec.of("started")) == 1    # queue still waits for `result`
        rec.wait_for("done", 2)
        assert rec.of("done")[1][1] is second
        assert len(rec.of("done")) == 2       # the early answer was not emitted twice
    finally:
        session.stop()


def test_answer_without_tag_waits_for_result(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.submit(TurnContext(prompt="notag"))
        rec.wait_for("done", 1)
        assert rec.of("done")[0][0] == "answer to notag image=False"
    finally:
        session.stop()


def test_error_result_reports_and_queue_continues(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        failing, after = TurnContext(prompt="error"), TurnContext(prompt="after")
        session.submit(failing)
        session.submit(after)
        rec.wait_for("done", 1)
        assert rec.of("error")[0] == ("API Error: overloaded", failing)
        assert rec.of("done")[0][1] is after
    finally:
        session.stop()


def test_session_is_recycled_after_configured_turns(tmp_path):
    session, rec = make_session(tmp_path, claude_turns_per_session=2)
    try:
        contexts = [TurnContext(prompt=f"q{i}") for i in range(3)]
        first_proc = None
        for i, ctx in enumerate(contexts):
            session.submit(ctx)
            rec.wait_for("done", i + 1)
            if i == 0:
                first_proc = session.proc
        deadline = time.time() + 5
        while session.proc is first_proc and time.time() < deadline:
            time.sleep(0.05)
        assert session.proc is not first_proc
        assert [ctx for _, ctx in rec.of("done")] == contexts
    finally:
        session.stop()


def test_claude_runs_in_its_own_config_dir(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        session.submit(TurnContext(prompt="hello"))
        rec.wait_for("done", 1)
        with open(tmp_path / "fake_claude_env.json", encoding="utf-8") as f:
            env = json.load(f)
        assert env == {"CLAUDE_CONFIG_DIR": session.config.claude_profile_dir, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
        assert os.path.isdir(session.config.claude_profile_dir)
    finally:
        session.stop()


def test_unsigned_profile_explains_how_to_sign_in(tmp_path):
    session, rec = make_session(tmp_path)
    try:
        ctx, after = TurnContext(prompt="notloggedin"), TurnContext(prompt="after")
        session.submit(ctx)
        session.submit(after)
        rec.wait_for("done", 1)
        assert rec.of("error")[0] == (
            "Claude isn't signed in for Shadow Cursor yet. Run once: python -m src.engine_profiles login claude", ctx)
        assert rec.of("done")[0][1] is after
    finally:
        session.stop()


def test_turn_outcomes_are_labelled_for_the_transcript(tmp_path):
    """Claude answers on the tag, before `result`; that early answer is the turn's outcome (#032)."""
    session, rec = make_session(tmp_path)
    try:
        answered = TurnContext(prompt="where", capture=make_capture(tmp_path))
        failing = TurnContext(prompt="error")
        session.submit(answered)
        rec.wait_for("done", 1)
        session.submit(failing)
        rec.wait_for("error", 1)
        assert (answered.outcome, failing.outcome) == ("answered", "error")
    finally:
        session.stop()


def test_claude_reports_its_model_and_effort(tmp_path):
    session, _ = make_session(tmp_path)
    assert (session.model, session.effort) == (session.config.claude_model, session.config.claude_effort)


def test_claude_command_keeps_user_setup_out(tmp_path):
    config = replace(ENGINE_CONFIG, claude_workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"))
    command = ClaudeSession(EngineSignals(), config)._command()
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        assert flag in command
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--setting-sources") + 1] == "project,local"
