"""
Integration and unit tests for the Pi middle-man engine (#070 Phase B Step B4).
Tests resident Pi middle-man against tests/fake_pi.py:
- Warm start / ready on spawn
- Text streaming delivery via on_text
- MCP tool calling events (read_file, look)
- Context token reporting via on_context
- Multi-turn conversation persistence without process restarts
- Error, abort, and rejection handling
- Tool denial reporting via on_denial
- Raw stream logging to streams_dir

Run: python -m pytest tests/test_middleman_pi.py -v
"""

import json
import os
import sys
import threading
import time
from pathlib import Path


sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.dirname(__file__))

from src.cli_session import TurnContext
from src.middleman.session import MiddlemanSession
from test_middleman_session import (
    FakePiMiddleman,
    Recording,
    ask,
    capture_file,
    folders,
    make,
    make_access,
    no_ledger,
    start_and_wait,
)
import pytest

pytestmark = pytest.mark.medium


def test_pi_middleman_start_and_ready(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        assert session.is_ready is True
        assert len(events.of("on_started")) == 1
    finally:
        session.stop()


def test_pi_middleman_text_streaming(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "ANSWER:Streaming text from Pi middle-man.")
        assert error is None
        assert text == "Streaming text from Pi middle-man."
        streamed = "".join(events.texts())
        assert streamed == "Streaming text from Pi middle-man."
    finally:
        session.stop()


def test_pi_middleman_tool_calling_single(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "TOOL_CALL:read_file")
        assert error is None
        assert "read_file" in text
        assert events.of("on_tool_call") == [("read_file",)]
    finally:
        session.stop()


def test_pi_middleman_tool_calling_multi(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "MULTI_TOOL")
        assert error is None
        assert "read_file" in text and "look" in text
        calls = [c[0] for c in events.of("on_tool_call")]
        assert calls == ["read_file", "look"]
    finally:
        session.stop()


def test_pi_middleman_context_tokens(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "USAGE:3200,450")
        assert error is None
        events.wait_for("on_context")
        assert events.of("on_context") == [(3650,)]
    finally:
        session.stop()


def test_pi_middleman_multi_turn_flow(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        proc_pid = session.proc.pid

        # Turn 1
        text1, err1 = ask(session, events, "ANSWER:First answer.")
        assert err1 is None and text1 == "First answer."
        assert session.turns_in_session == 1
        assert session.proc.pid == proc_pid

        # Turn 2
        text2, err2 = ask(session, events, "ANSWER:Second answer.")
        assert err2 is None and text2 == "Second answer."
        assert session.turns_in_session == 2
        assert session.proc.pid == proc_pid
    finally:
        session.stop()


def test_pi_middleman_error_response(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "FAIL")
        assert text is None
        assert "simulated error" in error
    finally:
        session.stop()


def test_pi_middleman_abort_response(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "ABORT")
        assert text is None
        assert "aborted" in error.lower()
    finally:
        session.stop()


def test_pi_middleman_prompt_rejected(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "REJECT_PROMPT")
        assert text is None
        assert "rejected" in error.lower()
    finally:
        session.stop()


def test_pi_middleman_tool_denial(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "TOOL_DENIED")
        events.wait_for("on_denial")
        denials = events.of("on_denial")
        assert len(denials) == 1
        assert denials[0][0] == "read_file"
        assert "Permission check failed" in denials[0][1]
    finally:
        session.stop()


def test_pi_middleman_raw_stream_persisted(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        ask(session, events, "ANSWER:Log verification.")
        assert os.path.exists(session.raw_stream_path)
        with open(session.raw_stream_path, "r", encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]

        header = lines[0]
        assert header["type"] == "shadow_cursor_session"
        assert header["agent"] == "middleman"
        assert header["engine"] == "pi"
        assert header["model"] == "gemma4:31b"

        # Check subsequent lines contain events
        event_types = [l.get("type") for l in lines[1:]]
        assert "agent_start" in event_types
        assert "agent_settled" in event_types
    finally:
        session.stop()


def test_pi_middleman_strips_thinking_tags(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "ANSWER:<think>internal thoughts</think>Clean answer.")
        assert error is None
        assert text == "Clean answer."
        assert "<think>" not in "".join(events.texts())
        assert "".join(events.texts()) == "Clean answer."
    finally:
        session.stop()


def test_pi_middleman_answer_has_no_prompt_or_tool_result(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "PROMPT:Check file status. TOOL_CALL:read_file")
        assert error is None
        assert "PROMPT:Check file status." not in text
        assert "PROMPT:Check file status." not in "".join(events.texts())
        assert "read_file result ok" not in text
        assert "read_file result ok" not in "".join(events.texts())
        assert events.of("on_tool_call") == [("read_file",)]
    finally:
        session.stop()


def test_pi_middleman_auto_retry_success(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "RETRY")
        assert error is None
        assert text == "Retried and succeeded."
    finally:
        session.stop()


def test_pi_middleman_auto_retry_failure(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi")
    try:
        start_and_wait(session, events)
        text, error = ask(session, events, "RETRY_FAIL")
        assert text is None
        assert "retry limit exceeded" in error
    finally:
        session.stop()


def test_pi_middleman_prompt_handled_and_queued_end_turn(tmp_path, folders):
    for marker, disp in (("DISPOSITION_HANDLED", "handled"), ("DISPOSITION_QUEUED", "queued")):
        session, events = make(tmp_path, folders, engine="pi", turn_timeout_sec=0.5)
        try:
            start_and_wait(session, events)
            text, error = ask(session, events, marker)
            assert text is None
            assert error is not None and disp in error.lower()
        finally:
            session.stop()


def test_pi_middleman_vision_model_failure_and_timeout(tmp_path, folders, capture_file):
    # Vision model fails: ends promptly with a clear error, never hangs.
    session_fail, events_fail = make(tmp_path, folders, engine="pi", pi_model="gemma4:31b")
    try:
        start_and_wait(session_fail, events_fail)
        text, error = ask(session_fail, events_fail, "FAIL", capture=capture_file)
        assert text is None
        assert error is not None and "simulated error" in error
    finally:
        session_fail.stop()

    # Vision model times out: ends promptly with a timeout notice, never hangs.
    session_to, events_to = make(tmp_path, folders, engine="pi", pi_model="gemma4:31b", turn_timeout_sec=0.2)
    try:
        start_and_wait(session_to, events_to)
        events_to.clear() if hasattr(events_to, "clear") else None
        from test_middleman_session import turn
        session_to.submit(turn("HANG", capture_file))
        events_to.wait_for("on_process_exit", 1, timeout=5.0)
        assert ("on_process_exit", "timeout") in events_to.calls
    finally:
        session_to.stop()

