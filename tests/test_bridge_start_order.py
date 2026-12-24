"""The bridge's start-up order (#143 R2 S2): reserve the port, write the token, only then listen."""

import http.client
import queue
import socket
import threading
from pathlib import Path

import pytest

import src.bridge as bridge_module
from src.config import BRIDGE_TOKEN_ENV, bridge_token_path

HOST = "127.0.0.1"


@pytest.fixture(autouse=True)
def _own_token_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)


def _free_port() -> int:
    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((HOST, 0))
            port = probe.getsockname()[1]
        if port != 32123:  # the real app's port
            return port
    raise RuntimeError("no free port")


def _can_connect(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(0.3)
        try:
            client.connect((HOST, port))
        except OSError:
            return False
    return True


def _token_on_disk() -> str:
    return Path(bridge_token_path()).read_text(encoding="utf-8").strip()


def test_no_client_can_connect_while_the_previous_token_is_on_disk(monkeypatch):
    bridge_module.write_bridge_token(token="previous-run-token")
    port = _free_port()
    seen = {}
    real_init = bridge_module.init_bridge_token

    def spy_init():
        seen["token_before"] = _token_on_disk()
        seen["connected"] = _can_connect(port)
        return real_init()

    # Stubs: the order is what is under test, so the server must not serve.
    monkeypatch.setattr(bridge_module, "init_bridge_token", spy_init)
    monkeypatch.setattr(bridge_module.uvicorn.Server, "run", lambda self, sockets=None: None)
    bridge_module.run_bridge_server(queue.Queue(), host=HOST, port=port)

    assert seen == {"token_before": "previous-run-token", "connected": False}
    assert _token_on_disk() != "previous-run-token"


def test_a_second_instance_during_the_token_write_leaves_the_token_alone(monkeypatch, caplog):
    """The first instance holds the port but does not listen yet: the second's bind must already fail."""
    bridge_module.write_bridge_token(token="previous-run-token")
    port = _free_port()
    inits = []
    real_init = bridge_module.init_bridge_token

    def spy_init():
        inits.append(_token_on_disk())
        if len(inits) == 1:
            bridge_module.run_bridge_server(queue.Queue(), host=HOST, port=port)
            inits.append(_token_on_disk())
        return real_init()

    monkeypatch.setattr(bridge_module, "init_bridge_token", spy_init)
    monkeypatch.setattr(bridge_module.uvicorn.Server, "run", lambda self, sockets=None: None)
    with caplog.at_level("ERROR", logger="src.bridge"):
        bridge_module.run_bridge_server(queue.Queue(), host=HOST, port=port)

    # The token as the first instance found it, and again after the second gave up. A second instance that
    # got as far as writing a token would add a third entry.
    assert inits == ["previous-run-token", "previous-run-token"]
    assert any("Could not bind bridge" in rec.getMessage() for rec in caplog.records)


def test_the_real_server_listens_on_the_bound_socket_and_accepts_the_written_token(monkeypatch):
    """`run_bridge_server` only binds; this checks uvicorn does the listening, with a real thread."""
    port = _free_port()
    servers = []
    started = threading.Event()
    real_run = bridge_module.uvicorn.Server.run

    def keep_server(self, sockets=None):
        servers.append(self)
        started.set()
        return real_run(self, sockets=sockets)

    monkeypatch.setattr(bridge_module.uvicorn.Server, "run", keep_server)
    thread = threading.Thread(
        target=bridge_module.run_bridge_server, args=(queue.Queue(),),
        kwargs={"host": HOST, "port": port}, daemon=True,
    )
    thread.start()
    try:
        assert started.wait(timeout=20)
        for _ in range(100):
            if _can_connect(port):
                break
            thread.join(timeout=0.1)
        connection = http.client.HTTPConnection(HOST, port, timeout=10)
        try:
            connection.request("GET", "/status", headers={"X-Shadow-Token": _token_on_disk()})
            status = connection.getresponse().status
        finally:
            connection.close()
    finally:
        for server in servers:
            server.should_exit = True
        thread.join(timeout=20)

    assert status == 200
    assert not thread.is_alive()
