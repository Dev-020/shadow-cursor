"""
#063 MM5a step 2: the bridge's `/mm/tools` and `/mm/call` routes (brief decisions 15 and 16) over
FastAPI's test client: every status of the table (503, 401, 404, 403, 422, 504, 500, 200), a refusal as
a result, `request_id` ignored, no token in a body or a log, the overlay routes and `/orch/*`
unchanged with and without a middle-man service, and a real orchestration scheduler and ToolService
beside the middle-man's in one app, each side refusing the other's token with 401.

No port is bound (the test client calls the app directly).
Run: python -m pytest tests/test_bridge_middleman.py
"""

import dataclasses
import logging
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient

from src import bridge
from src.bridge import create_bridge_app
from src.config import ORCHESTRATION_CONFIG
from src.middleman import files
from src.middleman.access import build_read_access
from src.middleman.files import Refused
from src.middleman.service import MiddlemanToolService
from src.middleman.tools import TOOL_SPECS, ToolSpec, get_spec
from src.orchestration.mcp_tools import ToolService
from src.orchestration.scheduler import Scheduler
from scheduler_test_helpers import FakePortFactory, FakeWorktreeOps

pytestmark = pytest.mark.medium

MONITORS = []


@pytest.fixture
def repo(tmp_path, monkeypatch):
    user = tmp_path / "users" / "dev"
    local = user / "AppData" / "Local"
    (local / "ShadowCursor").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    root = Path(os.path.realpath(tmp_path)) / "work" / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n# TODO: fix\n", encoding="utf-8")
    (root / ".env").write_text("SECRET_VALUE=1\n", encoding="utf-8")
    return root


@pytest.fixture
def access(repo):
    return build_read_access(SimpleNamespace(read_roots=(str(repo),)), SimpleNamespace(target_repo=None))


def claude_tool():
    return ToolSpec(
        name="peek", description="a tool for Claude", engines=("claude",),
        input_schema={"type": "object", "properties": {"x": {"type": "integer"}}, "required": [], "additionalProperties": False},
    )


@pytest.fixture
def env(access, request):
    """A middle-man service with a session on AGY (and one on Claude, which has a test tool), and the
    bridge app over it."""
    told = []
    service = MiddlemanToolService(specs=(*TOOL_SPECS, claude_tool()), handlers={"peek": lambda acc, args: {"peeked": args}})
    agy = service.open_session("agy", access, on_refusal=lambda tool, detail: told.append((tool, detail)))
    claude = service.open_session("claude", access)
    client = TestClient(create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, middleman_tools=service))
    request.addfinalizer(service.shutdown)
    return SimpleNamespace(service=service, agy=agy, claude=claude, client=client, told=told)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def call(env, token, tool, args=None, **body):
    headers = bearer(token) if token is not None else {}
    return env.client.post("/mm/call", json={"tool": tool, "args": args or {}, **body}, headers=headers)


# ---- 503: no service -------------------------------------------------------------------------------------


def test_without_a_service_both_routes_answer_503():
    client = TestClient(create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS))
    response = client.post("/mm/call", json={"tool": "list_files", "args": {}}, headers=bearer("x"))
    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": "the middle-man's tools aren't running"}
    assert client.get("/mm/tools", headers=bearer("x")).status_code == 503
    assert client.get("/mm/tools").status_code == 503  # even with no token: nothing is running
    assert client.post("/mm/call", json={}).status_code == 503


# ---- 401: the token ---------------------------------------------------------------------------------------


def test_a_missing_or_malformed_token_is_401_on_both_routes(env):
    assert env.client.get("/mm/tools").status_code == 401
    assert env.client.get("/mm/tools", headers={"Authorization": "Basic abc"}).status_code == 401
    assert env.client.get("/mm/tools", headers={"Authorization": "Bearer"}).status_code == 401
    assert call(env, None, "list_files").status_code == 401
    assert env.client.post("/mm/call", json={"tool": "list_files"}, headers={"Authorization": "Basic abc"}).status_code == 401


def test_an_unknown_token_is_401_on_both_routes(env):
    assert env.client.get("/mm/tools", headers=bearer("not-a-token")).status_code == 401
    response = call(env, "not-a-token", "list_files", {"folder": "C:\\x\\y"})
    assert response.status_code == 401
    assert response.json() == {"ok": False, "error": "unknown or expired token"}
    assert call(env, "not-a-token", "no-such-tool").status_code == 401  # the token is judged first


def test_a_closed_token_is_401_on_both_routes(env):
    env.service.close_session(env.agy)
    assert env.client.get("/mm/tools", headers=bearer(env.agy)).status_code == 401
    assert call(env, env.agy, "list_files", {"folder": "C:\\x\\y"}).status_code == 401
    assert env.client.get("/mm/tools", headers=bearer(env.claude)).status_code == 200  # the other session goes on


def test_after_shutdown_every_token_is_401_not_503(env):
    env.service.shutdown()
    assert env.client.get("/mm/tools", headers=bearer(env.agy)).status_code == 401
    assert call(env, env.agy, "list_files", {"folder": "C:\\x\\y"}).status_code == 401


# ---- 200: the listing and a call -------------------------------------------------------------------------


def test_get_mm_tools_lists_the_callers_engines_tools(env):
    agy = env.client.get("/mm/tools", headers=bearer(env.agy))
    assert agy.status_code == 200 and agy.json()["ok"] is True
    assert [t["name"] for t in agy.json()["tools"]] == [
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    first = agy.json()["tools"][0]
    assert set(first) == {"name", "description", "inputSchema"}
    assert first["inputSchema"] == get_spec("list_files").input_schema
    claude = env.client.get("/mm/tools", headers=bearer(env.claude)).json()
    assert [t["name"] for t in claude["tools"]] == [
        "look", "propose_elevation", "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure", "peek",
    ]


def test_the_real_catalogue_alone_gives_claude_look_and_agy_all_three(access):
    service = MiddlemanToolService()
    try:
        agy = service.open_session("agy", access)
        claude = service.open_session("claude", access)
        client = TestClient(create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, middleman_tools=service))
        claude_tools = client.get("/mm/tools", headers=bearer(claude)).json()
        agy_tools = client.get("/mm/tools", headers=bearer(agy)).json()
        assert [t["name"] for t in claude_tools["tools"]] == [
            "look", "propose_elevation", "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
            "create_figure", "update_figure",
        ]
        assert [t["name"] for t in agy_tools["tools"]] == [
            "list_files", "search_files", "fetch_url", "look", "propose_elevation",
            "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
            "create_figure", "update_figure",
        ]
    finally:
        service.shutdown()


def test_a_call_returns_the_result_in_an_ok_envelope(env, repo):
    response = call(env, env.agy, "list_files", {"folder": str(repo), "depth": 2})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert [Path(e["path"]).relative_to(repo).as_posix() for e in body["result"]["entries"]] == ["src", "src/app.py"]
    found = call(env, env.agy, "search_files", {"folder": str(repo), "text": "TODO"}).json()["result"]
    assert found["matches"][0]["line"] == 2
    assert call(env, env.claude, "peek", {"x": 2}).json() == {"ok": True, "result": {"peeked": {"x": 2}}}


def test_a_refusal_is_a_result_not_an_http_error_and_tells_the_listener_once(env, repo):
    response = call(env, env.agy, "list_files", {"folder": str(repo / ".env")})
    assert response.status_code == 200
    body = response.json()
    assert body == {"ok": True, "result": {"refused": files.REASON_NOT_ALLOWED}}
    assert env.told == [("list_files", str(repo / ".env"))]
    again = call(env, env.agy, "list_files", {"folder": str(repo / ".env.local")}).json()
    assert again == body  # nothing says whether the path exists


@pytest.mark.parametrize("request_id", ["r-1", "r-1", "", 5, ["x"], {"a": 1}, None])
def test_the_bodys_request_id_is_accepted_and_ignored(env, repo, request_id):
    response = call(env, env.agy, "list_files", {"folder": str(repo)}, request_id=request_id)
    assert response.status_code == 200 and response.json()["ok"] is True
    assert "replayed" not in response.json()["result"]


# ---- 404, 403, 422 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["write_file", "plan_add", "run_command", "list_workers", "x" * 500])
def test_an_unknown_tool_is_404(env, tool):
    response = call(env, env.agy, tool)
    assert response.status_code == 404 and response.json()["ok"] is False
    assert env.agy not in response.text


def test_a_tool_the_callers_engine_lacks_is_403(env):
    response = call(env, env.agy, "peek", {})
    assert response.status_code == 403 and response.json()["engine"] == "agy"
    assert call(env, env.claude, "list_files", {"folder": "C:\\x\\y"}).status_code == 403


@pytest.mark.parametrize("args,field", [
    ({}, "folder"),
    ({"folder": 5}, "folder"),
    ({"folder": "C:\\x\\y", "depth": 0}, "depth"),
    ({"folder": "C:\\x\\y", "unknown": 1}, "unknown"),
])
def test_invalid_arguments_are_422_with_the_field(env, args, field):
    response = call(env, env.agy, "list_files", args)
    assert response.status_code == 422
    assert response.json()["field"] == field and response.json()["ok"] is False


def test_an_argument_only_the_file_tool_can_judge_is_422_with_its_field(env, repo):
    response = call(env, env.agy, "search_files", {"folder": str(repo), "text": "x", "name": "a/b"})
    assert response.status_code == 422 and response.json()["field"] == "name"


def test_a_body_without_a_tool_or_with_bad_args_is_422(env):
    assert env.client.post("/mm/call", json={}, headers=bearer(env.agy)).json()["field"] == "tool"
    assert env.client.post("/mm/call", json={"tool": 5}, headers=bearer(env.agy)).status_code == 422
    assert env.client.post("/mm/call", json={"tool": ""}, headers=bearer(env.agy)).status_code == 422
    bad = env.client.post("/mm/call", json={"tool": "list_files", "args": [1]}, headers=bearer(env.agy))
    assert bad.status_code == 422 and bad.json()["field"] == "args"
    no_args = env.client.post("/mm/call", json={"tool": "list_files"}, headers=bearer(env.agy))
    assert no_args.status_code == 422 and no_args.json()["field"] == "folder"  # args default to {}


# ---- 504 and 500 ----------------------------------------------------------------------------------------


def test_a_call_past_the_wait_is_504(access):
    release = threading.Event()
    service = MiddlemanToolService(hard_cap_sec=0.2, handlers={"list_files": lambda a, b: (release.wait(10), {})[1]})
    try:
        token = service.open_session("agy", access)
        client = TestClient(create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, middleman_tools=service))
        response = client.post("/mm/call", json={"tool": "list_files", "args": {"folder": "C:\\x\\y"}}, headers=bearer(token))
        assert response.status_code == 504
        assert response.json() == {"ok": False, "error": "timed out"}
        assert token not in response.text
    finally:
        release.set()
        service.shutdown()


def test_a_handler_that_raises_is_500_with_the_tool_and_the_exception_type_only(access, caplog):
    def broken(acc, args):
        raise RuntimeError("the folder was C:\\private\\place")

    service = MiddlemanToolService(handlers={"list_files": broken})
    try:
        token = service.open_session("agy", access)
        client = TestClient(create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, middleman_tools=service))
        with caplog.at_level(logging.DEBUG):
            response = client.post("/mm/call", json={"tool": "list_files", "args": {"folder": "C:\\x\\y"}}, headers=bearer(token))
        assert response.status_code == 500
        assert response.json() == {"ok": False, "error": "the list_files tool failed: RuntimeError"}
        assert token not in response.text and token not in caplog.text
        assert any("/mm/call list_files raised" in record.getMessage() for record in caplog.records)
    finally:
        service.shutdown()


def test_no_token_is_in_any_response_or_log_of_the_routes(env, repo, caplog):
    texts = []
    with caplog.at_level(logging.DEBUG):
        for response in (
            env.client.get("/mm/tools", headers=bearer(env.agy)),
            call(env, env.agy, "list_files", {"folder": str(repo)}),
            call(env, env.agy, "list_files", {"folder": str(repo / ".env")}),
            call(env, env.agy, "nope"), call(env, env.agy, "peek"), call(env, env.agy, "list_files", {}),
            call(env, "someone-elses-token", "list_files"),
        ):
            texts.append(response.text)
    texts.append(caplog.text)
    for text in texts:
        assert env.agy not in text and env.claude not in text and "someone-elses-token" not in text


# ---- decision 16: the two services side by side --------------------------------------------------------------


@pytest.fixture
def both(tmp_path, access, request):
    """A real orchestration scheduler and ToolService and the middle-man's service in one app."""
    ops = FakeWorktreeOps(tmp_path / "wt")
    ports = FakePortFactory()
    sched = Scheduler(runs_root=tmp_path / "runs", config=ORCHESTRATION_CONFIG, port_factory=ports, ops=ops,
                      worktree_root=tmp_path / "wt")
    orchestration = ToolService(sched)
    middleman = MiddlemanToolService()
    client = TestClient(create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, tools=orchestration,
                                          middleman_tools=middleman))

    def done():
        middleman.shutdown()
        orchestration.shutdown()
        sched.shutdown()
        sched.drain(5)

    request.addfinalizer(done)
    run = sched.start_run("goal", repo=tmp_path / "repo")
    orch_token = sched.issue_orchestrator_token(run.run_id)
    mm_token = middleman.open_session("agy", access)
    return SimpleNamespace(client=client, orch=orch_token, mm=mm_token, sched=sched, middleman=middleman,
                           orchestration=orchestration, run=run)


def test_an_orchestration_token_is_401_on_the_middleman_routes(both):
    # the token is real: /orch/tools answers it
    assert both.client.get("/orch/tools", headers=bearer(both.orch)).status_code == 200
    response = both.client.get("/mm/tools", headers=bearer(both.orch))
    assert response.status_code == 401 and both.orch not in response.text
    call_response = both.client.post("/mm/call", json={"tool": "list_files", "args": {"folder": "C:\\x\\y"}}, headers=bearer(both.orch))
    assert call_response.status_code == 401
    for tool in ("plan_list", "list_workers"):  # not even an orchestration tool's name changes that
        assert both.client.post("/mm/call", json={"tool": tool, "args": {}}, headers=bearer(both.orch)).status_code == 401


def test_a_middleman_token_is_401_on_the_orchestration_routes(both):
    assert both.client.get("/mm/tools", headers=bearer(both.mm)).status_code == 200
    response = both.client.get("/orch/tools", headers=bearer(both.mm))
    assert response.status_code == 401 and both.mm not in response.text
    for tool in ("list_workers", "plan_list", "list_files"):
        r = both.client.post("/orch/call", json={"tool": tool, "args": {}}, headers=bearer(both.mm))
        assert r.status_code == 401, tool
        assert both.mm not in r.text


def test_each_services_own_token_still_works_beside_the_other(both, repo):
    assert both.client.post("/orch/call", json={"tool": "plan_list", "args": {}}, headers=bearer(both.orch)).status_code == 200
    ok = both.client.post("/mm/call", json={"tool": "list_files", "args": {"folder": str(repo)}}, headers=bearer(both.mm))
    assert ok.status_code == 200 and ok.json()["result"]["entries"]


def test_the_middleman_never_reaches_an_orchestration_tool_and_has_no_run(both):
    names = {t["name"] for t in both.client.get("/mm/tools", headers=bearer(both.mm)).json()["tools"]}
    orch_names = {t["name"] for t in both.client.get("/orch/tools", headers=bearer(both.orch)).json()["tools"]}
    assert names == {
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    } and not names & orch_names
    assert both.sched.tokens.resolve(both.mm) is None  # the scheduler's registry has never heard of it
    assert both.middleman.tools_for(both.mm)
    from src.middleman.service import Unauthorized

    with pytest.raises(Unauthorized):
        both.middleman.tools_for(both.orch)


def test_closing_a_middleman_session_leaves_the_orchestration_token_alone(both):
    both.middleman.close_session(both.mm)
    assert both.client.get("/orch/tools", headers=bearer(both.orch)).status_code == 200
    assert both.client.get("/mm/tools", headers=bearer(both.mm)).status_code == 401


# ---- the routes that were there ------------------------------------------------------------------------------


@pytest.mark.parametrize("with_service", [False, True])
def test_the_overlay_routes_behave_the_same_with_and_without_a_middleman_service(with_service, access):
    service = MiddlemanToolService() if with_service else None
    commands = queue.Queue()
    token = "test-bridge-token"
    client = TestClient(
        create_bridge_app(commands, monitor_source=lambda: MONITORS, middleman_tools=service, bridge_token=token),
        headers={"X-Shadow-Token": token},
    )
    try:
        body = client.post("/cursor", json={"x": 10, "y": 20, "label": "a"}).json()
        assert body == {"status": "ok", "action": "cursor_dispatched", "target": {"x": 10, "y": 20}, "adjusted": False}
        assert commands.get_nowait()["x"] == 10
        body = client.post("/cursors", json={"markers": [{"x": 10, "y": 10, "label": "a"}]}).json()
        assert body["count"] == 1 and body["adjusted"] == []
    finally:
        if service is not None:
            service.shutdown()


@pytest.mark.parametrize("with_service", [False, True])
def test_the_orchestration_routes_behave_the_same_with_and_without_a_middleman_service(with_service):
    service = MiddlemanToolService() if with_service else None
    client = TestClient(create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, middleman_tools=service))
    try:
        response = client.post("/orch/call", json={"tool": "list_workers", "args": {}}, headers=bearer("x"))
        assert response.status_code == 503
        assert response.json() == {"ok": False, "error": "orchestration isn't running"}
        assert client.get("/orch/tools", headers=bearer("x")).status_code == 503
    finally:
        if service is not None:
            service.shutdown()


def test_the_bridge_imports_nothing_of_the_middleman_or_orchestration_without_a_service():
    code = "; ".join([
        "import sys, queue",
        "before = set(sys.modules)",
        "import src.bridge",
        "src.bridge.create_bridge_app(queue.Queue(), monitor_source=lambda: [])",
        "print(sorted(m for m in set(sys.modules) - before if m.startswith('src.middleman') or m.startswith('src.orchestration')))",
    ])
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_run_bridge_server_passes_the_service_on_without_binding_a_port(monkeypatch, access):
    captured = {}
    monkeypatch.setattr(bridge.uvicorn, "run", lambda app, **kwargs: captured.update(app=app, kwargs=kwargs))
    service = MiddlemanToolService()
    try:
        token = service.open_session("agy", access)
        bridge.run_bridge_server(queue.Queue(), port=0, middleman_tools=service)
        assert captured["kwargs"]["port"] == 0  # (never 32123 in a test)
        client = TestClient(captured["app"])
        assert client.get("/mm/tools", headers=bearer(token)).status_code == 200
        captured.clear()
        bridge.run_bridge_server(queue.Queue(), port=0)  # and without one, the routes answer 503
        assert TestClient(captured["app"]).get("/mm/tools", headers=bearer(token)).status_code == 503
    finally:
        service.shutdown()


# ---- the review's fix: a device name is a refusal result, never a 500 (#063 MM5a fix round) ------------------------


@pytest.mark.skipif(os.name != "nt", reason="Windows device names")
@pytest.mark.parametrize("name", ["NUL", "docs/nul", "con.txt", "COM1"])
def test_a_device_name_is_a_200_refusal_with_one_on_refusal(env, repo, name):
    for tool, args in (("list_files", {"folder": os.path.join(str(repo), name)}),
                       ("search_files", {"folder": os.path.join(str(repo), name), "text": "x"})):
        env.told.clear()
        response = call(env, env.agy, tool, args)
        assert response.status_code == 200
        assert response.json() == {"ok": True, "result": {"refused": files.REASON_NOT_ALLOWED}}
        assert [t for t, _ in env.told] == [tool]
