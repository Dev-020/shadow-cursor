"""
Bridge authentication tests (#041 Wave 2):
- X-Shadow-Token required on every non-session route (enumerated from app.routes)
- /orch/* and /mm/* keep their own Authorization: Bearer auth unchanged
- Token generation, owner-only ACL, and env/file resolution
"""

import os
import queue
import subprocess
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Route

import src.bridge as bridge_module
from src.bridge import (
    create_bridge_app,
    init_bridge_token,
    read_bridge_token,
    run_bridge_server,
    write_bridge_token,
)
from src.config import BRIDGE_TOKEN_ENV, BRIDGE_TOKEN_HEADER, bridge_token_path

MONITORS = [(0, 0, 1920, 1080)]

_VALID_PAYLOADS = {
    "/cursor": {"x": 100, "y": 100},
    "/cursors": {"markers": [{"x": 100, "y": 100}]},
    "/highlight": {"regions": [{"x": 10, "y": 10, "w": 50, "h": 50}]},
    "/shapes": {"shapes": [{"kind": "marker", "x": 100, "y": 100}]},
    "/caption": {"text": "hello"},
    "/clear": {},
    "/state": {"state": "thinking"},
    "/cursor_state": {"state": "thinking"},
    "/screenshot": {"screen": 0, "scale": 1.0},
}


def _non_session_routes(app):
    routes = []
    session_paths = {"/orch/tools", "/orch/call", "/mm/tools", "/mm/call"}
    for route in app.routes:
        if not isinstance(route, (APIRoute, Route)):
            continue
        if route.path in session_paths:
            continue
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            routes.append((method, route.path))
    return routes


def test_every_non_session_route_rejects_missing_and_wrong_token_with_empty_queue(monkeypatch):
    commands = queue.Queue()
    token = "correct-secret-token"
    app = create_bridge_app(commands, monitor_source=lambda: MONITORS, bridge_token=token)
    capture_calls = []
    monkeypatch.setattr(
        bridge_module,
        "capture_screen",
        lambda **kw: capture_calls.append(kw) or {"status": "ok", "width": 10, "height": 10, "format": "png", "image_base64": ""},
    )

    client = TestClient(app)
    routes = _non_session_routes(app)
    assert len(routes) >= 10

    for method, path in routes:
        kwargs = {"json": _VALID_PAYLOADS[path]} if method == "POST" and path in _VALID_PAYLOADS else {}

        # 1. Missing token
        r_missing = client.request(method, path, **kwargs)
        assert r_missing.status_code == 401, f"{method} {path} without token returned {r_missing.status_code}"
        assert token not in r_missing.text
        assert commands.empty(), f"{method} {path} queued command without token"
        assert capture_calls == [], f"{method} {path} called capture_screen without token"

        # 2. Wrong token
        r_wrong = client.request(method, path, headers={BRIDGE_TOKEN_HEADER: "wrong-token"}, **kwargs)
        assert r_wrong.status_code == 401, f"{method} {path} with wrong token returned {r_wrong.status_code}"
        assert token not in r_wrong.text
        assert commands.empty(), f"{method} {path} queued command with wrong token"
        assert capture_calls == [], f"{method} {path} called capture_screen with wrong token"

        # 3. Right token
        r_ok = client.request(method, path, headers={BRIDGE_TOKEN_HEADER: token}, **kwargs)
        assert r_ok.status_code == 200, f"{method} {path} with right token returned {r_ok.status_code}: {r_ok.text}"
        while not commands.empty():
            commands.get_nowait()

    assert len(capture_calls) == 1


def test_session_routes_do_not_require_bridge_token():
    app = create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, bridge_token="bridge-secret")
    client = TestClient(app)
    assert client.get("/orch/tools").status_code == 503
    assert client.post("/orch/call", json={"tool": "x"}).status_code == 503
    assert client.get("/mm/tools").status_code == 503
    assert client.post("/mm/call", json={"tool": "x"}).status_code == 503


def test_create_bridge_app_defaults_to_auth_enabled_and_allows_explicit_none():
    app_default = create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS)
    assert isinstance(app_default.state.bridge_token, str) and len(app_default.state.bridge_token) >= 32
    assert TestClient(app_default).get("/status").status_code == 401
    assert (
        TestClient(app_default, headers={BRIDGE_TOKEN_HEADER: app_default.state.bridge_token})
        .get("/status")
        .status_code
        == 200
    )

    app_open = create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, bridge_token=None)
    assert TestClient(app_open).get("/status").status_code == 200

    with pytest.raises(ValueError):
        create_bridge_app(queue.Queue(), bridge_token="")


def test_write_and_read_bridge_token_with_owner_only_acl(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)

    token = write_bridge_token()
    path = Path(bridge_token_path())
    assert path == tmp_path / "ShadowCursor" / "bridge_token"
    assert path.is_file()
    assert path.read_text(encoding="utf-8").strip() == token
    assert len(token) >= 32

    if os.name == "nt":
        acl = subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True).stdout
        user = os.environ.get("USERNAME", "")
        ace_lines = [
            ln.strip()
            for ln in acl.splitlines()
            if ln.strip() and not ln.strip().lower().startswith("successfully processed")
        ]
        assert len(ace_lines) == 1, f"expected only the current user ACE, got: {ace_lines}"
        entry = ace_lines[0]
        assert "(I)" not in entry, f"unexpected inherited ACE: {entry}"
        ace = entry[len(str(path)):].strip() if entry.lower().startswith(str(path).lower()) else entry
        principal = ace.split(":", 1)[0]
        assert principal.split("\\")[-1].lower() == user.lower()

    assert read_bridge_token(environ={}) == token
    assert read_bridge_token(environ={BRIDGE_TOKEN_ENV: "env-override-token"}) == "env-override-token"


def test_init_bridge_token_and_run_bridge_server_create_token(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)

    captured = {}

    def fake_uvicorn_run(app, **kwargs):
        captured["token"] = app.state.bridge_token

    monkeypatch.setattr(bridge_module.uvicorn, "run", fake_uvicorn_run)
    run_bridge_server(queue.Queue(), port=0)

    file_token = Path(bridge_token_path()).read_text(encoding="utf-8").strip()
    assert captured["token"] == file_token
    assert BRIDGE_TOKEN_ENV not in os.environ

    # Rewritten on every start
    second = init_bridge_token()
    assert second != file_token
    assert Path(bridge_token_path()).read_text(encoding="utf-8").strip() == second


def test_mcp_server_reads_token_from_file_and_env_and_authenticates_against_bridge(tmp_path, monkeypatch):
    import io
    import json
    import urllib.error
    import urllib.request
    from src import mcp_server

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)
    token = write_bridge_token()

    commands = queue.Queue()
    app = create_bridge_app(commands, monitor_source=lambda: MONITORS, bridge_token=token)
    client = TestClient(app)

    # Reason for adapter: route urllib.request.urlopen into FastAPI TestClient so the test exercises
    # real middleware/header checks without binding a local TCP port (sandbox blocks localhost sockets).
    def fake_urlopen(req, timeout=10):
        headers = {k: v for k, v in req.header_items()}
        resp = client.request(req.get_method(), req.full_url.replace("http://127.0.0.1:32123", ""), content=req.data, headers=headers)
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, resp.status_code, "error", resp.headers, io.BytesIO(resp.content))

        class _Resp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return resp.content
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    # 1. File token works
    res = mcp_server.bridge_request("cursor", method="POST", payload={"x": 100, "y": 200})
    assert res["status"] == "ok"
    assert not commands.empty()
    commands.get_nowait()

    # 2. Env var overrides file token (wrong env token -> 401, no token leaked in error)
    monkeypatch.setenv(BRIDGE_TOKEN_ENV, "wrong-env-token")
    err = mcp_server.bridge_request("status", method="GET")
    assert err["status"] == "error"
    assert err["http_status"] == 401
    assert token not in json.dumps(err)
    assert "wrong-env-token" not in json.dumps(err)


def _install_fake_requests_post(monkeypatch, tc):
    import requests

    # Reason for adapter: route requests.post into FastAPI TestClient without binding a local TCP port.
    def fake_post(url, json=None, headers=None, timeout=5):
        resp = tc.post(url.replace("http://127.0.0.1:32123", ""), json=json, headers=headers)

        class _Resp:
            status_code = resp.status_code

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise requests.HTTPError(f"{self.status_code}")

            def json(self):
                return resp.json()

        return _Resp()

    monkeypatch.setattr(requests, "post", fake_post)


def test_python_client_reads_token_from_file_and_env(tmp_path, monkeypatch):
    import requests
    from clients.python_client import ShadowCursor

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)
    token = write_bridge_token()

    commands = queue.Queue()
    app = create_bridge_app(commands, monitor_source=lambda: MONITORS, bridge_token=token)
    tc = TestClient(app)

    _install_fake_requests_post(monkeypatch, tc)

    # 1. Reads from file
    sc = ShadowCursor()
    out = sc.point(100, 200, label="hi")
    assert out["status"] == "ok"
    assert not commands.empty()
    commands.get_nowait()

    # 2. Env var overrides file
    monkeypatch.setenv(BRIDGE_TOKEN_ENV, "bad-token")
    sc_env = ShadowCursor()
    with pytest.raises(requests.HTTPError):
        sc_env.clear()
    assert commands.empty()


def test_engine_profiles_do_not_persist_bridge_token_in_agent_mcp_env(tmp_path, monkeypatch):
    import json
    from dataclasses import replace
    from src.config import ENGINE_CONFIG
    from src import engine_profiles
    from src.middleman.access import ReadAccess

    monkeypatch.setenv(BRIDGE_TOKEN_ENV, "profile-bridge-token")
    cfg = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "profiles"))
    wt = str(tmp_path / "wt")
    os.makedirs(wt, exist_ok=True)
    access = ReadAccess(roots=(wt,), denied=())

    # Claude worker
    engine_profiles.prepare_claude_worker_profile(
        cfg, "w1", wt, agent_token="ag-tok", bridge_url="http://127.0.0.1:32123", tools=("tell",),
    )
    claude_mcp = json.loads(Path(engine_profiles.claude_worker_mcp_config_path(cfg, "w1")).read_text(encoding="utf-8"))
    assert BRIDGE_TOKEN_ENV not in claude_mcp["mcpServers"]["shadow-cursor"]["env"]

    # AGY worker
    engine_profiles.prepare_agy_worker_profile(
        cfg, "w1", wt, agent_token="ag-tok", bridge_url="http://127.0.0.1:32123", tools=("tell",),
    )
    agy_mcp = json.loads(
        (Path(engine_profiles.worker_profile_dir(cfg, "agy", "w1")) / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8")
    )
    assert BRIDGE_TOKEN_ENV not in agy_mcp["mcpServers"]["shadow-cursor"]["env"]

    # Middleman Claude
    engine_profiles.prepare_middleman_claude_profile(
        cfg, access, "inst1", agent_token="mm-tok", bridge_url="http://127.0.0.1:32123", tools=("look",),
    )
    mm_claude_mcp = json.loads(Path(engine_profiles.claude_middleman_mcp_config_path(cfg, "inst1")).read_text(encoding="utf-8"))
    assert BRIDGE_TOKEN_ENV not in mm_claude_mcp["mcpServers"]["shadow-cursor"]["env"]

    # Middleman AGY
    engine_profiles.prepare_middleman_agy_profile(
        cfg, access, "inst1", agent_token="mm-tok", bridge_url="http://127.0.0.1:32123", tools=("look",),
    )
    mm_agy_mcp = json.loads(
        (Path(engine_profiles.middleman_profile_dir(cfg, "agy", "inst1")) / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8")
    )
    assert BRIDGE_TOKEN_ENV not in mm_agy_mcp["mcpServers"]["shadow-cursor"]["env"]

    # Middleman Pi
    engine_profiles.prepare_middleman_pi_profile(
        cfg, access, "inst1", agent_token="mm-tok", bridge_url="http://127.0.0.1:32123", tools=("look",),
    )
    mm_pi_mcp = json.loads(Path(engine_profiles.pi_middleman_mcp_config_path(cfg, "inst1")).read_text(encoding="utf-8"))
    assert BRIDGE_TOKEN_ENV not in mm_pi_mcp["mcpServers"]["shadow-cursor"]["env"]


def test_browser_cross_origin_simple_post_and_preflight_behavior():
    # 1. Before this change (no bridge_token): no CORS headers are set, so a browser cannot read
    #    replies, but a "simple" cross-origin POST (Content-Type: text/plain) to a bodyless endpoint
    #    like /clear STILL succeeds (200) and queues a command, while /caption returns 422.
    q_before = queue.Queue()
    client_before = TestClient(create_bridge_app(q_before, monitor_source=lambda: MONITORS, bridge_token=None))
    r_simple_clear_before = client_before.post(
        "/clear",
        content="ignored",
        headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
    )
    assert r_simple_clear_before.status_code == 200
    assert "access-control-allow-origin" not in {k.lower() for k in r_simple_clear_before.headers}
    assert not q_before.empty()

    r_simple_caption_before = client_before.post(
        "/caption",
        content='{"text": "hi"}',
        headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
    )
    assert r_simple_caption_before.status_code == 422

    # 2. After this change (auth enabled): simple cross-origin POSTs without X-Shadow-Token are
    #    rejected with 401 and queue nothing, and a CORS preflight for X-Shadow-Token is rejected
    #    with no Access-Control-Allow-Origin / Access-Control-Allow-Headers.
    q_after = queue.Queue()
    client_after = TestClient(create_bridge_app(q_after, monitor_source=lambda: MONITORS, bridge_token="secret"))
    for path, content in (("/clear", "ignored"), ("/caption", '{"text": "hi"}')):
        resp = client_after.post(
            path,
            content=content,
            headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
        )
        assert resp.status_code == 401
        assert "access-control-allow-origin" not in {k.lower() for k in resp.headers}
    assert q_after.empty()

    preflight = client_after.options(
        "/caption",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-shadow-token, content-type",
        },
    )
    assert preflight.status_code == 401
    lower_headers = {k.lower() for k in preflight.headers}
    assert "access-control-allow-origin" not in lower_headers
    assert "access-control-allow-headers" not in lower_headers


def test_child_process_env_strips_bridge_token(tmp_path, monkeypatch):
    import sys
    from dataclasses import replace
    from src.config import ENGINE_CONFIG
    from src.engine_profiles import sanitize_agent_env
    from src.orchestration import worktree

    monkeypatch.setenv(BRIDGE_TOKEN_ENV, "manual-secret-token")
    monkeypatch.setenv("SC_OTHER_VAR", "other-secret")
    cfg = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "profiles"))
    cleaned = sanitize_agent_env(dict(os.environ), cfg)
    assert BRIDGE_TOKEN_ENV not in cleaned
    assert "SC_OTHER_VAR" not in cleaned

    cmd = f'"{sys.executable}" -c "import os; print(os.environ.get(\'{BRIDGE_TOKEN_ENV}\', \'MISSING\'))"'
    ok, out = worktree.run_verify(str(tmp_path), command=cmd, timeout_sec=15.0)
    assert ok
    assert out.strip() == "MISSING"


def test_non_ascii_bridge_token_returns_401():
    import asyncio

    app = create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, bridge_token="ascii-secret")

    async def _send():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/status",
            "raw_path": b"/status",
            "query_string": b"",
            "headers": [(b"x-shadow-token", "caf\xe9".encode("latin-1"))],
            "client": ("127.0.0.1", 55555),
            "server": ("127.0.0.1", 32123),
        }
        status = None

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]

        await app(scope, receive, send)
        return status

    assert asyncio.run(_send()) == 401


def test_python_client_rereads_rotated_token_after_restart(tmp_path, monkeypatch):
    import requests
    from clients.python_client import ShadowCursor

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)
    tok1 = write_bridge_token()
    client = ShadowCursor()
    assert client._headers()[BRIDGE_TOKEN_HEADER] == tok1

    tok2 = write_bridge_token()
    assert tok2 != tok1
    commands = queue.Queue()
    tc = TestClient(create_bridge_app(commands, monitor_source=lambda: MONITORS, bridge_token=tok2))

    _install_fake_requests_post(monkeypatch, tc)
    assert client.clear()["status"] == "ok"
    assert not commands.empty()


def test_acl_uses_process_sid_and_init_falls_back_to_memory_on_failure(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)

    if os.name == "nt":
        monkeypatch.setenv("USERNAME", "nonexistent_user_041")
        tok = write_bridge_token()
        assert Path(bridge_token_path()).read_text(encoding="utf-8").strip() == tok

    def fail_acl(_path):
        raise subprocess.CalledProcessError(1332, "icacls.exe", stderr="simulated icacls failure")

    target = Path(bridge_token_path())
    target.unlink(missing_ok=True)
    monkeypatch.setattr(bridge_module, "_set_owner_only_acl", fail_acl)
    with caplog.at_level("WARNING", logger=bridge_module.__name__):
        mem_tok = init_bridge_token()
    assert isinstance(mem_tok, str) and len(mem_tok) >= 32
    assert not target.exists()
    assert any("simulated icacls failure" in rec.message and mem_tok not in rec.message for rec in caplog.records)


def test_non_session_paths_under_orch_and_mm_prefixes_require_bridge_token():
    app = create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, bridge_token="bridge-secret")
    client = TestClient(app, follow_redirects=False)
    for method, path in (("GET", "/orch/unknown"), ("GET", "/mm/unknown"), ("GET", "/orch/tools/")):
        assert client.request(method, path).status_code == 401


@pytest.mark.skipif(os.name != "nt", reason="Windows SID lookup uses pywin32")
def test_init_bridge_token_falls_back_to_memory_on_pywintypes_error(tmp_path, monkeypatch, caplog):
    pywintypes = pytest.importorskip("pywintypes")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(BRIDGE_TOKEN_ENV, raising=False)

    def fail_sid():
        raise pywintypes.error(5, "OpenProcessToken", "Access is denied.")

    monkeypatch.setattr(bridge_module, "_current_user_sid", fail_sid)
    with caplog.at_level("WARNING", logger=bridge_module.__name__):
        mem_tok = init_bridge_token()

    target = Path(bridge_token_path())
    assert isinstance(mem_tok, str) and len(mem_tok) >= 32
    assert not target.exists()
    assert not any(p.name.startswith("bridge_token.") for p in target.parent.iterdir())
    assert any("Access is denied." in rec.message and mem_tok not in rec.message for rec in caplog.records)
