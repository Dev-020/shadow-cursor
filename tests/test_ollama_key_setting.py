"""
The Ollama key script setting (SHADOW_CURSOR_OLLAMA_KEY_SCRIPT): no default, and a message naming it
when Ollama has no way to get a key.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.cli_session import PiSession
from src.config import (
    ENGINE_CONFIG,
    OLLAMA_KEY_SCRIPT_SETTING,
    ollama_api_key,
    ollama_key_command,
    ollama_key_hint,
    with_ollama_hint,
)
from src.middleman import web
from src.middleman.files import Refused

ROOT = Path(__file__).resolve().parents[1]

_PRINT_CONFIG = (
    "from src.config import ENGINE_CONFIG as c, ollama_api_key;"
    "print(repr(c.ollama_key_script)); print(c.pi_ollama_endpoint); print(ollama_api_key(c))"
)


def _config_in_a_new_process(**extra: str) -> list[str]:
    """What `src.config` builds at import, in a process with no SHADOW_CURSOR_* setting but `extra`."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SHADOW_CURSOR_")}
    env["SHADOW_CURSOR_SKIP_DOTENV"] = "1"
    env.update(extra)
    result = subprocess.run(
        [sys.executable, "-c", _PRINT_CONFIG], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def _no_key(**changes):
    values = {"pi_ollama_api_key": None, "ollama_key_script": "", "pi_ollama_endpoint": "http://localhost:11434"}
    values.update(changes)
    return replace(ENGINE_CONFIG, **values)


@pytest.mark.medium
def test_unset_has_no_default_and_uses_local_ollama():
    assert _config_in_a_new_process() == ["''", "http://localhost:11434", "ollama"]


@pytest.mark.medium
def test_a_configured_script_is_read_and_picks_ollama_cloud(tmp_path):
    script = tmp_path / "get_key.js"
    script.write_text("", encoding="utf-8")
    lines = _config_in_a_new_process(**{OLLAMA_KEY_SCRIPT_SETTING: str(script)})
    assert lines == [repr(str(script)), "https://ollama.com/v1", ollama_key_command(str(script))]


def test_key_command_uses_forward_slashes_and_quotes_only_when_needed():
    assert ollama_key_command("C:\\keys\\get_key.js") == "!node C:/keys/get_key.js"
    assert ollama_key_command("C:\\My Keys\\get_key.js") == '!node "C:/My Keys/get_key.js"'


def test_hint_names_the_setting_when_no_key_can_be_had(tmp_path):
    assert OLLAMA_KEY_SCRIPT_SETTING == "SHADOW_CURSOR_OLLAMA_KEY_SCRIPT"
    assert ollama_key_hint(_no_key()).startswith("SHADOW_CURSOR_OLLAMA_KEY_SCRIPT is not set.")
    missing = _no_key(ollama_key_script=str(tmp_path / "gone.js"))
    assert "SHADOW_CURSOR_OLLAMA_KEY_SCRIPT points to a missing file." in ollama_key_hint(missing)
    assert ollama_api_key(missing) == "ollama"
    assert with_ollama_hint("Connection error.", _no_key()) == f"Connection error. ({ollama_key_hint(_no_key())})"
    assert with_ollama_hint(None, _no_key()) is None


@pytest.mark.parametrize(
    "error", ["connect ECONNREFUSED 127.0.0.1:11434", "401 unauthorized", "404 model 'gemma4:31b' not found"]
)
def test_hint_follows_the_failures_a_key_could_explain(error):
    assert OLLAMA_KEY_SCRIPT_SETTING in with_ollama_hint(error, _no_key())


@pytest.mark.parametrize("error", ["Pi execution aborted", "Context window exceeded"])
def test_no_hint_on_other_failures(error):
    assert with_ollama_hint(error, _no_key()) == error


@pytest.mark.medium
def test_a_failed_pi_turn_shows_the_hint():
    signals = MagicMock()  # the Qt signals the card listens on; only the emitted text is read
    session = PiSession(signals, _no_key())
    proc, turn = MagicMock(), MagicMock(answered=False, tools=[], model_calls=0, started_at=0.0)
    session.proc, session.current = proc, turn

    session._handle_event(proc, {"type": "response", "command": "prompt", "success": False, "error": "Connection error."})

    shown = signals.error_received.emit.call_args.args[1]
    assert shown.startswith("Connection error. (SHADOW_CURSOR_OLLAMA_KEY_SCRIPT is not set.")


def test_no_hint_when_a_key_or_a_script_is_configured(tmp_path):
    script = tmp_path / "get_key.js"
    script.write_text("", encoding="utf-8")
    assert ollama_key_hint(_no_key(pi_ollama_api_key="k")) == ""
    assert ollama_key_hint(_no_key(ollama_key_script=str(script))) == ""
    assert with_ollama_hint("Connection error.", _no_key(pi_ollama_api_key="k")) == "Connection error."


def test_cloud_web_tools_without_a_key_name_the_setting():
    cfg = _no_key(pi_ollama_endpoint="https://ollama.com/v1")
    with pytest.raises(Refused) as refused:
        web._resolve_endpoint_and_headers("web_search", detail="query", config=cfg)
    assert "SHADOW_CURSOR_OLLAMA_KEY_SCRIPT" in str(refused.value.args[0])
