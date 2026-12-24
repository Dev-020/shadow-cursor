"""
Resident Pi session (Ollama).
Run: python -m pytest tests/test_pi_session.py
"""

import base64
import json
import os
import sys
from dataclasses import replace
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG
from src.cli_session import PiSession, TurnContext, EngineSignals, CliTurn
from src.pointing import ScreenCapture
import pytest

def signals_for():
    return EngineSignals()

def test_pi_session_builds_correct_command():
    signals = signals_for()
    config = replace(ENGINE_CONFIG, pi_model="gemma4:31b")
    session = PiSession(signals, config)
    cmd = session._command()
    assert os.path.splitext(os.path.basename(cmd[0]))[0].lower() == "pi"
    assert "--mode" in cmd and "rpc" in cmd
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "gemma4:31b"
    assert "--no-tools" in cmd
    assert "--system-prompt" in cmd

@pytest.mark.medium
def test_pi_session_passes_ollama_endpoint_to_environment(tmp_path):
    config = replace(
        ENGINE_CONFIG,
        profiles_dir=str(tmp_path),
        pi_ollama_endpoint="http://example-host:11434",
    )
    session = PiSession(signals_for(), config)
    env = session._prepare_environment()
    assert env["OLLAMA_HOST"] == "http://example-host:11434"
    assert "PI_CODING_AGENT_DIR" in env  # profile env is still returned

def test_pi_session_rpc_payload_uses_message_field():
    signals = signals_for()
    session = PiSession(signals)
    ctx = TurnContext(prompt="Hello Pi")
    turn = CliTurn(context=ctx)
    payload = session._payload(turn)
    assert payload["type"] == "prompt"
    assert "message" in payload
    assert "Hello Pi" in payload["message"]
    assert "images" in payload
    assert payload["id"] == f"req_{ctx.exchange_id}"

@pytest.mark.medium
def test_pi_session_payload_image_structure(tmp_path):
    img_file = tmp_path / "capture.png"
    raw_bytes = b"fake-png-image-bytes"
    img_file.write_bytes(raw_bytes)

    capture = ScreenCapture(
        path=str(img_file),
        image_width=100,
        image_height=100,
        monitor_left=0,
        monitor_top=0,
        monitor_width=100,
        monitor_height=100,
    )
    ctx = TurnContext(prompt="Point to button", capture=capture)
    turn = CliTurn(context=ctx)

    signals = signals_for()
    session = PiSession(signals)
    payload = session._payload(turn)

    assert "Point to button" in payload["message"]
    assert "Screenshot size: 100x100 pixels." in payload["message"]
    assert len(payload["images"]) == 1
    expected_b64 = base64.standard_b64encode(raw_bytes).decode("ascii")
    assert payload["images"][0] == {
        "type": "image",
        "data": expected_b64,
        "mimeType": "image/jpeg",
    }

class _MockProc:
    pass


@pytest.fixture
def pi_turn():
    session = PiSession(signals_for())
    session.signals = MagicMock()
    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    proc = _MockProc()
    session.current = turn
    session.proc = proc
    return session, proc, ctx, turn


def test_pi_session_parses_stream(pi_turn):
    session, proc, _, _ = pi_turn

    event = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "Hello world"}
    }
    session._handle_event(proc, event)
    session.signals.chunk_received.emit.assert_called_with("pi", "Hello world")

    # Fallback to 'text' if delta is absent
    session.signals.reset_mock()
    event_fallback = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "text": "Fallback chunk"}
    }
    session._handle_event(proc, event_fallback)
    session.signals.chunk_received.emit.assert_called_with("pi", "Fallback chunk")

def test_pi_session_ignores_thinking_delta(pi_turn):
    session, proc, _, turn = pi_turn

    event = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "thinking_delta", "delta": "Internal reasoning"}
    }
    session._handle_event(proc, event)
    session.signals.chunk_received.emit.assert_not_called()
    assert turn.response_chunks == []

def test_pi_session_handles_agent_settled_success(pi_turn):
    session, proc, ctx, _ = pi_turn

    # Stream deltas
    session._handle_event(proc, {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "Hello "}
    })
    session._handle_event(proc, {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "world!"}
    })
    # Agent settled completes turn
    session._handle_event(proc, {"type": "agent_settled", "aborted": False})

    session.signals.done_received.emit.assert_called_with("pi", "Hello world!", ctx)
    assert session.current is None

def test_pi_session_handles_agent_settled_with_message_end_content(pi_turn):
    session, proc, ctx, _ = pi_turn

    # No streaming chunks received; message_end carries content
    session._handle_event(proc, {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Fallback answer"}],
            "stopReason": "stop"
        }
    })
    session._handle_event(proc, {"type": "agent_settled", "aborted": False})

    session.signals.done_received.emit.assert_called_with("pi", "Fallback answer", ctx)
    assert session.current is None

def test_pi_session_handles_prompt_rejection_error(pi_turn):
    session, proc, ctx, _ = pi_turn

    event = {
        "type": "response",
        "command": "prompt",
        "success": False,
        "error": "Model not available"
    }
    session._handle_event(proc, event)
    session.signals.error_received.emit.assert_called_with("pi", "Model not available", ctx)
    assert session.current is None

def test_pi_session_handles_message_end_error(pi_turn):
    session, proc, ctx, _ = pi_turn

    session._handle_event(proc, {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "error",
            "errorMessage": "Context window exceeded"
        }
    })
    session._handle_event(proc, {"type": "agent_settled", "aborted": False})

    session.signals.error_received.emit.assert_called_with("pi", "Context window exceeded", ctx)
    assert session.current is None

def test_pi_session_handles_agent_settled_aborted(pi_turn):
    session, proc, ctx, _ = pi_turn

    session._handle_event(proc, {"type": "agent_settled", "aborted": True})
    session.signals.error_received.emit.assert_called_with("pi", "Pi execution aborted", ctx)
    assert session.current is None

def test_pi_session_handles_result_fallback(pi_turn):
    session, proc, ctx, _ = pi_turn

    event = {
        "type": "result",
        "result": {"status": "SUCCESS", "response": "Legacy answer"}
    }
    session._handle_event(proc, event)
    session.signals.done_received.emit.assert_called_with("pi", "Legacy answer", ctx)
    assert session.current is None

@pytest.mark.medium
def test_pi_session_integration_with_fake_pi():
    import subprocess
    import time

    fake_pi_script = os.path.join(os.path.dirname(__file__), "fake_pi.py")
    proc = subprocess.Popen(
        [sys.executable, fake_pi_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1
    )

    signals = signals_for()
    session = PiSession(signals)
    session.proc = proc
    session.is_ready = True

    ctx = TurnContext(prompt="Where is the button?")
    turn = CliTurn(context=ctx)
    session.current = turn
    session.signals = MagicMock()

    # Send prompt
    payload = session._payload(turn)
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()

    found_settled = False
    for _ in range(200):
        line = proc.stdout.readline()
        if not line:
            break
        try:
            data = json.loads(line)
            session._handle_event(proc, data)
            if data.get("type") == "agent_settled":
                found_settled = True
                break
        except json.JSONDecodeError:
            continue
        time.sleep(0.005)

    try:
        assert found_settled, "agent_settled event was not received"
        assert session.current is None
        session.signals.done_received.emit.assert_called_once()
        args = session.signals.done_received.emit.call_args[0]
        assert args[0] == "pi"
        assert "The button is on the right. [POINT:100,100:Button]" in args[1]
        assert args[2] == ctx
    finally:
        proc.kill()


# ---------------------------------------------------------------------------
# P4a Pin Tests: PiSession._handle_event (#143)
# ---------------------------------------------------------------------------

def _make_pi_session():
    from src.cli_session import _ProcState
    session = PiSession(signals_for())
    session.signals = MagicMock()
    proc = object()
    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    session.proc = proc
    session._proc_states[proc] = _ProcState()
    session.current = turn
    return session, proc, turn, ctx


def test_pi_event_response_and_ready_transitions():
    session, proc, _, _ = _make_pi_session()
    session._start_failures = 2
    session._handle_event(proc, {"type": "response", "command": "other", "success": True})
    assert session._proc_states[proc].was_ready is False
    assert session._start_failures == 2
    session._handle_event(proc, {"type": "response", "command": "prompt", "success": True})
    assert session._proc_states[proc].was_ready is True
    assert session._start_failures == 0

    for ev_type in ("agent_start", "turn_start"):
        s, p, _, _ = _make_pi_session()
        s._start_failures = 1
        s._handle_event(p, {"type": ev_type})
        assert s._proc_states[p].was_ready is True
        assert s._start_failures == 0

    # Prompt rejection without error uses fallback text and does not record result error
    s_no_err, p_no_err, _, ctx_no_err = _make_pi_session()
    s_no_err._handle_event(p_no_err, {"type": "response", "command": "prompt", "success": False})
    assert s_no_err._proc_states[p_no_err].result_error is None
    s_no_err.signals.error_received.emit.assert_called_once_with("pi", "Prompt rejected by Pi", ctx_no_err)

    # Prompt rejection with explicit error records result error before completing turn
    s_err, p_err, _, ctx_err = _make_pi_session()
    s_err._handle_event(p_err, {"type": "response", "command": "prompt", "success": False, "error": "boom"})
    assert s_err._proc_states[p_err].result_error == "boom"
    s_err.signals.error_received.emit.assert_called_once_with("pi", "boom", ctx_err)


def test_pi_event_message_update_partial_and_ignored_types():
    session, proc, turn, _ = _make_pi_session()
    # Untyped message_update with delta/text still emits and appends
    session._handle_event(proc, {"type": "message_update", "assistantMessageEvent": {"delta": "A"}})
    session._handle_event(proc, {"type": "message_update", "assistantMessageEvent": {"text": "B"}})
    session._handle_event(proc, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta"}})
    for ev_type in ("thinking_delta", "thinking_start", "thinking_end", "text_end", "other"):
        session._handle_event(proc, {"type": "message_update", "assistantMessageEvent": {"type": ev_type, "delta": "skip"}})
    assert turn.response_chunks == ["A", "B"]
    assert [c.args for c in session.signals.chunk_received.emit.call_args_list] == [
        ("pi", "A"),
        ("pi", "B"),
    ]


def test_pi_event_message_end_error_fallbacks_and_role_filter():
    # Non-assistant role is ignored
    session, proc, turn, _ = _make_pi_session()
    session._handle_event(proc, {"type": "message_end", "message": {"role": "user", "stopReason": "error", "errorMessage": "x"}})
    assert turn.error is None
    assert turn.response_chunks == []
    assert session._proc_states[proc].result_error is None

    # Precedence: msg.errorMessage > data.errorMessage > msg.error > default "assistant error"
    cases = [
        ({"role": "assistant", "stopReason": "error", "errorMessage": "m1", "error": "m3"}, {"errorMessage": "m2"}, "m1", "m1"),
        ({"role": "assistant", "stopReason": "error", "error": "m3"}, {"errorMessage": "m2"}, "m2", "m2"),
        ({"role": "assistant", "stopReason": "error", "error": "m3"}, {}, "m3", "m3"),
        ({"role": "assistant", "stopReason": "error"}, {}, "assistant error", None),
    ]
    for msg, extra, expected_turn_err, expected_recorded in cases:
        s, p, t, _ = _make_pi_session()
        s._handle_event(p, {"type": "message_end", "message": msg, **extra})
        assert t.error == expected_turn_err
        assert s._proc_states[p].result_error == expected_recorded

    # Fallback content does not overwrite existing streamed chunks
    s_keep, p_keep, t_keep, _ = _make_pi_session()
    t_keep.response_chunks = ["streamed"]
    s_keep._handle_event(p_keep, {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "fallback"}]}})
    assert t_keep.response_chunks == ["streamed"]

    # When stopReason == error and no chunks yet, fallback content is still appended (pins existing behavior)
    s_err_fb, p_err_fb, t_err_fb, _ = _make_pi_session()
    s_err_fb._handle_event(p_err_fb, {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": "error", "content": [{"type": "text", "text": "partial"}]},
    })
    assert t_err_fb.error == "assistant error"
    assert t_err_fb.response_chunks == ["partial"]


def test_pi_event_agent_settled_priority_and_result_failures():
    # Aborted takes priority over recorded turn.error
    s_ab, p_ab, t_ab, ctx_ab = _make_pi_session()
    t_ab.error = "earlier"
    t_ab.response_chunks = ["some text"]
    s_ab._handle_event(p_ab, {"type": "agent_settled", "aborted": True})
    s_ab.signals.error_received.emit.assert_called_once_with("pi", "Pi execution aborted", ctx_ab)

    # Non-SUCCESS result with error > 300 chars records full error and emits truncated error
    long_err = "E" * 350
    s_long, p_long, _, ctx_long = _make_pi_session()
    s_long._handle_event(p_long, {"type": "result", "result": {"status": "ERROR", "error": long_err}})
    assert s_long._proc_states[p_long].result_error == long_err
    s_long.signals.error_received.emit.assert_called_once_with("pi", "E" * 300, ctx_long)

    # Non-SUCCESS result without error uses status, then "unknown error", and does not record result_error
    s_stat, p_stat, _, ctx_stat = _make_pi_session()
    s_stat._handle_event(p_stat, {"type": "result", "result": {"status": "FAILED"}})
    assert s_stat._proc_states[p_stat].result_error is None
    s_stat.signals.error_received.emit.assert_called_once_with("pi", "FAILED", ctx_stat)

    s_unk, p_unk, _, ctx_unk = _make_pi_session()
    s_unk._handle_event(p_unk, {"type": "result", "result": {}})
    assert s_unk._proc_states[p_unk].result_error is None
    s_unk.signals.error_received.emit.assert_called_once_with("pi", "unknown error", ctx_unk)

    # Unknown event type is a no-op
    s_noop, p_noop, _, _ = _make_pi_session()
    s_noop._handle_event(p_noop, {"type": "something_else"})
    assert s_noop.current is not None
