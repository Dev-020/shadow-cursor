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

def test_pi_session_parses_stream():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    event = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "Hello world"}
    }
    session._handle_event(MockProc(), event)
    session.signals.chunk_received.emit.assert_called_with("pi", "Hello world")

    # Fallback to 'text' if delta is absent
    session.signals.reset_mock()
    event_fallback = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "text": "Fallback chunk"}
    }
    session._handle_event(MockProc(), event_fallback)
    session.signals.chunk_received.emit.assert_called_with("pi", "Fallback chunk")

def test_pi_session_ignores_thinking_delta():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    session.current = turn
    proc = MockProc()
    session.proc = proc

    event = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "thinking_delta", "delta": "Internal reasoning"}
    }
    session._handle_event(proc, event)
    session.signals.chunk_received.emit.assert_not_called()
    assert turn.response_chunks == []

def test_pi_session_handles_agent_settled_success():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    proc = MockProc()
    session.current = turn
    session.proc = proc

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

def test_pi_session_handles_agent_settled_with_message_end_content():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    proc = MockProc()
    session.current = turn
    session.proc = proc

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

def test_pi_session_handles_prompt_rejection_error():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    proc = MockProc()
    session.current = turn
    session.proc = proc

    event = {
        "type": "response",
        "command": "prompt",
        "success": False,
        "error": "Model not available"
    }
    session._handle_event(proc, event)
    session.signals.error_received.emit.assert_called_with("pi", "Model not available", ctx)
    assert session.current is None

def test_pi_session_handles_message_end_error():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    proc = MockProc()
    session.current = turn
    session.proc = proc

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

def test_pi_session_handles_agent_settled_aborted():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    proc = MockProc()
    session.current = turn
    session.proc = proc

    session._handle_event(proc, {"type": "agent_settled", "aborted": True})
    session.signals.error_received.emit.assert_called_with("pi", "Pi execution aborted", ctx)
    assert session.current is None

def test_pi_session_handles_result_fallback():
    signals = signals_for()
    session = PiSession(signals)
    session.signals = MagicMock()

    class MockProc:
        pass

    ctx = TurnContext(prompt="Hi")
    turn = CliTurn(context=ctx)
    proc = MockProc()
    session.current = turn
    session.proc = proc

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
