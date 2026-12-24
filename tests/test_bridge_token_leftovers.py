"""Regression tests for #159 bridge token leftovers (F9, F11, F12)."""

import os
import queue
import socket
from pathlib import Path

import pytest

from src.bridge import create_bridge_app, run_bridge_server, write_bridge_token
from src.config import BRIDGE_TOKEN_ENV, bridge_token_path


def test_f11_write_bridge_token_accepts_bare_filename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    token = write_bridge_token(token="valid-token-value", path="bridge_token")
    assert token == "valid-token-value"
    assert (tmp_path / "bridge_token").read_text(encoding="utf-8").strip() == token


@pytest.mark.parametrize("bad_token", ["", "   ", "\t\n"])
def test_f11_rejects_whitespace_only_bridge_token(tmp_path, bad_token):
    target = tmp_path / "bridge_token"
    with pytest.raises(ValueError):
        write_bridge_token(token=bad_token, path=str(target))
    assert not target.exists()
    with pytest.raises(ValueError):
        create_bridge_app(queue.Queue(), bridge_token=bad_token)


def test_f9_run_bridge_server_preserves_token_file_when_port_is_in_use(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)
    existing = write_bridge_token(token="live-instance-token")
    token_file = Path(bridge_token_path())

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        busy_port = listener.getsockname()[1]

        with caplog.at_level("ERROR", logger="src.bridge"):
            run_bridge_server(queue.Queue(), host="127.0.0.1", port=busy_port)
    finally:
        listener.close()

    assert token_file.read_text(encoding="utf-8").strip() == existing
    assert any("Could not bind bridge" in rec.message for rec in caplog.records)


def test_f12_test_curl_script_sends_token_via_stdin_config():
    script = (Path(__file__).resolve().parent.parent / "clients" / "test_curl.sh").read_text(encoding="utf-8")
    assert "curl -s -K -" in script
    assert "X-Shadow-Token: %s" in script
    assert "-H \"${AUTH_HEADER}\"" not in script
    assert "AUTH_HEADER=" not in script


def test_f9_run_bridge_server_binds_free_port_creates_token_and_passes_socket(tmp_path, monkeypatch):
    import src.bridge as bridge_module

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
    probe.close()

    seen = {}

    def fake_run(self, sockets=None):
        seen["token"] = self.config.app.state.bridge_token
        seen["sockets"] = list(sockets or ())
        seen["sockname"] = sockets[0].getsockname() if sockets else None

    monkeypatch.setattr(bridge_module.uvicorn.Server, "run", fake_run)
    run_bridge_server(queue.Queue(), host="127.0.0.1", port=free_port)

    token_file = Path(bridge_token_path())
    assert token_file.is_file()
    file_token = token_file.read_text(encoding="utf-8").strip()
    assert len(file_token) >= 32
    assert seen["token"] == file_token
    assert len(seen["sockets"]) == 1
    assert seen["sockname"] == ("127.0.0.1", free_port)
    assert seen["sockets"][0].fileno() == -1



