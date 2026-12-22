"""
#038 O5a step T1: the agent tools' catalogue, identity tokens and transport -- tool_specs.py,
identity.py, the scheduler's token handling, the ToolService skeleton (resolve, role check,
argument validation, request-id dedupe, unread, the executor with its timeout), the bridge's
/orch/* routes, the MCP server's orchestration mode, and each worker session's MCP config.

Fakes only: the scheduler with FakePortFactory/FakeWorktreeOps, FastAPI's TestClient, a fake
HTTP layer for the MCP server. No real CLI, no network port, no git.

Run: python -m pytest tests/test_orchestration_tools_transport.py
"""

import dataclasses
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from src import mcp_server
from src.bridge import create_bridge_app
from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG, BridgeConfig
from src.engine_profiles import (
    MCP_SERVER_SCRIPT, claude_worker_mcp_config_path, claude_worker_settings_path, worker_profile_dir,
)
from src.orchestration import brief, ledger, tool_specs
from src.orchestration.identity import AgentIdentity, TokenRegistry, TokenRegistryClosed
from src.orchestration.mcp_tools import InvalidArguments, ToolService, validate_args
from src.orchestration.models import RunRecord, TaskRecord, WorkerRecord, WorkerState
from src.orchestration.ports import PortSpec, WorkerEvents
from src.orchestration.scheduler import Scheduler, SchedulerError
from scheduler_test_helpers import FakePortFactory, FakeWorktreeOps, wait_until

ROOT = Path(__file__).resolve().parent.parent
ORCH_ONLY = [n for n in tool_specs.ORCHESTRATOR_TOOLS if n not in tool_specs.WORKER_TOOLS]
WORKER_ONLY = [n for n in tool_specs.WORKER_TOOLS if n not in tool_specs.ORCHESTRATOR_TOOLS]


# ---------------------------------------------------------------------------
# The environment: a scheduler with fakes, a ToolService, the bridge
# ---------------------------------------------------------------------------


def _make(tmp_path, *, handlers=None, **config):
    ops = FakeWorktreeOps(tmp_path / "wt")
    ports = FakePortFactory()
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, **config)
    sched = Scheduler(runs_root=tmp_path, config=cfg, port_factory=ports, ops=ops, worktree_root=tmp_path / "wt")
    tools = ToolService(sched, handlers=handlers)
    client = TestClient(create_bridge_app(None, monitor_source=lambda: [], tools=tools))
    return SimpleNamespace(sched=sched, ops=ops, ports=ports, root=tmp_path, repo=tmp_path / "repo", tools=tools, client=client)


@pytest.fixture
def make_env(tmp_path, request):
    def _factory(**kwargs):
        e = _make(tmp_path, **kwargs)

        def _done():
            e.tools.shutdown()
            e.sched.shutdown()
            e.sched.drain(5)

        request.addfinalizer(_done)
        return e

    return _factory


@pytest.fixture
def env(make_env):
    return make_env()


def _run(env):
    return env.sched.start_run("goal", repo=env.repo)


def _task(env, run, title):
    return ledger.open_task(run.run_id, title, touches=[f"{title}/**"], runs_root=env.root)


def _spawn_started(env, run, title="a"):
    task = _task(env, run, title)
    result = env.sched.spawn(run.run_id, [task.id])
    assert "worker_id" in result, result
    assert env.sched.drain(5)
    wid = result["worker_id"]
    port = env.ports.port(wid)
    port.started()
    assert ledger.get_worker(run.run_id, wid, runs_root=env.root).state == WorkerState.WORKING
    return wid, port


def _call(env, token, tool, args=None, request_id=None):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    body = {"tool": tool, "args": args or {}}
    if request_id is not None:
        body["request_id"] = request_id
    return env.client.post("/orch/call", json=body, headers=headers)


# ---------------------------------------------------------------------------
# The catalogue (decision 3, 14)
# ---------------------------------------------------------------------------


def test_the_catalogue_has_exactly_the_briefs_tools_per_role():
    assert set(tool_specs.ORCHESTRATOR_TOOLS) == {
        "plan_add", "plan_amend", "plan_cancel", "plan_retry", "plan_list",
        "spawn_worker", "list_workers", "stop_worker", "rebrief",
        "tell", "mail", "answer", "read_mail", "mark_mail_read",
        "approve_result", "redirect", "retry_close",
        "notify_user", "open_chore", "close_chore", "end_run",
        "run_command",  # #038 O6 decision 7: offered on AGY runs only
    }
    assert set(tool_specs.WORKER_TOOLS) == {
        "tell_orchestrator", "ask_orchestrator", "mail_orchestrator", "read_mail", "mark_mail_read",
        "report_progress", "report_done", "finish_task", "run_command",
    }
    # #038 O5b (decision 8): run_command is AGY's shell; a Claude worker's shell is Bash.
    assert set(tool_specs.worker_tools("claude")) == set(tool_specs.WORKER_TOOLS) - {"run_command"}
    assert set(tool_specs.worker_tools("agy")) == set(tool_specs.WORKER_TOOLS)
    assert tool_specs.worker_tools(None) == tool_specs.worker_tools("claude")
    assert tool_specs.get_spec("run_command").engines == ("agy",)
    assert [s.name for s in tool_specs.TOOL_SPECS if s.engines is not None] == ["run_command"]
    assert tool_specs.get_spec("run_command").roles == ("orchestrator", "worker")
    assert [s.name for s in tool_specs.tools_for("orchestrator", "claude")] == [
        n for n in tool_specs.ORCHESTRATOR_TOOLS if n != "run_command"]
    assert [s.name for s in tool_specs.tools_for("orchestrator", "agy")] == list(tool_specs.ORCHESTRATOR_TOOLS)
    names = [s.name for s in tool_specs.TOOL_SPECS]
    assert len(names) == len(set(names))
    for absent in ("extend_run", "request_approval", "await_approval"):
        assert tool_specs.get_spec(absent) is None
    for name in ("retry_close", "close_chore"):
        assert "allow_protected" not in tool_specs.get_spec(name).input_schema["properties"]


def test_brief_worker_tools_name_exactly_the_catalogues_worker_tools_both_ways():
    named = {name for name, _ in brief.WORKER_TOOLS}
    assert named <= set(tool_specs.WORKER_TOOLS)
    assert set(tool_specs.WORKER_TOOLS) <= named
    assert len(brief.WORKER_TOOLS) == len(named)


@pytest.mark.medium
@pytest.mark.parametrize("engine", tool_specs.ENGINES)
def test_a_brief_lists_exactly_its_engines_worker_tools_both_ways(engine, tmp_path):
    """#038 O5b (decision 8): the O5a "equal both ways" check, per engine, on the rendered brief."""
    listed = [name for name, _ in brief.brief_tools(engine)]
    assert sorted(listed) == sorted(tool_specs.worker_tools(engine)) and len(set(listed)) == len(listed)
    spec = PortSpec(run=RunRecord(run_id="run-0001", goal="g"),
                    worker=WorkerRecord(worker_id="w-run-0001-1", name="w", role="author", task_ids=["TASK-001"]),
                    tasks=[TaskRecord(id="TASK-001", title="t")], worktree_path=str(tmp_path), engine=engine)
    text = brief.render_brief(spec)
    reporting = text[text.index("## Reporting"):]
    for name in tool_specs.WORKER_TOOLS:
        assert (f"- {name}: " in reporting) == (name in tool_specs.worker_tools(engine)), (engine, name)


@pytest.mark.medium
@pytest.mark.parametrize("engine", tool_specs.ENGINES)
def test_the_brief_says_how_to_commit_and_the_policy_allows_exactly_that(engine, tmp_path):
    """Live check (issue 10): the brief states the allowed commit form up front, and the forms it
    names pass the command policy (so the text can't drift from the policy). #038 live-check
    review (S2, nit 5b): the commands are taken from the rendered brief itself, and a longer
    message is one -m per paragraph, never a message file (a file left in the worktree gets the
    close refused)."""
    import re

    from src.orchestration import policy
    spec = PortSpec(run=RunRecord(run_id="run-0001", goal="g"),
                    worker=WorkerRecord(worker_id="w-run-0001-1", name="w", role="author", task_ids=["TASK-001"]),
                    tasks=[TaskRecord(id="TASK-001", title="t")], worktree_path=str(tmp_path), engine=engine)
    text = brief.render_brief(spec)
    assert "`git add <files>`" in text and "don't pull, fetch or push" in text
    assert "--file" not in text and " -F " not in text
    commands = re.findall(r"`(git [^`]+)`", text)
    assert any(c.startswith("git add ") for c in commands), commands
    commits = [c for c in commands if c.startswith("git commit ")]
    assert commits and all(c.count(" -m ") >= 2 for c in commits), commits
    (tmp_path / ".git").mkdir()
    for command in commands:
        concrete = command.replace("<files>", "a.py tests/test_a.py")  # the one placeholder
        assert "<" not in concrete and ">" not in concrete, command
        assert policy.check_command(concrete, roots=[str(tmp_path)], cwd=str(tmp_path)).allowed, command
    assert not policy.check_command("git pull origin main", roots=[str(tmp_path)], cwd=str(tmp_path)).allowed


def test_every_timeout_is_at_most_150_s_and_ask_fits_its_spec():
    for spec in tool_specs.TOOL_SPECS:
        assert 0 < spec.timeout_sec <= 150, spec.name
    assert tool_specs.get_spec("ask_orchestrator").timeout_sec == 145
    assert tool_specs.get_spec("open_chore").timeout_sec == 70
    assert tool_specs.get_spec("run_command").timeout_sec == 145  # #038 O5b decision 8
    others = [s for s in tool_specs.TOOL_SPECS if s.name not in ("ask_orchestrator", "open_chore", "run_command")]
    assert {s.timeout_sec for s in others} == {30}
    ask = tool_specs.get_spec("ask_orchestrator")
    # The ask's longest wait plus its margin fits the spec, and the bridge's wait fits the cap.
    assert ORCHESTRATION_CONFIG.ask_timeout_max_sec + 5 <= ask.timeout_sec
    assert ask.input_schema["properties"]["timeout_sec"]["maximum"] == ORCHESTRATION_CONFIG.ask_timeout_max_sec
    assert ask.input_schema["properties"]["timeout_sec"]["minimum"] == 5
    assert min(ask.timeout_sec + 5, ORCHESTRATION_CONFIG.tool_call_hard_cap_sec) == 150
    assert ORCHESTRATION_CONFIG.ask_timeout_sec == 120
    assert ORCHESTRATION_CONFIG.open_chore_wait_sec == 60
    assert mcp_server.ORCH_HTTP_TIMEOUT_CAP_SEC == 160  # under AGY's 180 s


def test_depth_cap_one_is_structural_no_orchestrator_tool_waits_on_a_worker():
    """The orchestrator has no ask tool: none of its tools is a blocking wait on an agent, and
    all but open_chore (which waits on git, bounded) run on the default 30 s budget."""
    for name in tool_specs.ORCHESTRATOR_TOOLS:
        assert "ask" not in name and "await" not in name, name
        spec = tool_specs.get_spec(name)
        # #038 O6: run_command (AGY runs) waits on its own command, bounded, never on an agent.
        assert spec.timeout_sec == {"open_chore": 70, "run_command": 145}.get(name, 30), name


def test_mutating_tools_take_a_request_id_and_read_only_ones_do_not():
    read_only = {s.name for s in tool_specs.TOOL_SPECS if not s.mutating}
    assert read_only == {"plan_list", "list_workers", "read_mail"}
    for spec in tool_specs.TOOL_SPECS:
        props = spec.input_schema["properties"]
        assert ("request_id" in props) == spec.mutating, spec.name
        assert spec.input_schema["additionalProperties"] is False
        assert set(spec.input_schema["required"]) <= set(props), spec.name


def test_every_description_says_what_it_costs():
    for spec in tool_specs.TOOL_SPECS:
        text = spec.description.lower()
        assert "cost" in text or "turn" in text, spec.name
        assert spec.description.strip() and len(spec.description) < 600, spec.name


def test_the_length_limits_from_the_brief():
    def limit(tool, arg):
        return tool_specs.get_spec(tool).input_schema["properties"][arg]["maxLength"]

    assert limit("tell", "text") == limit("tell_orchestrator", "text") == 1000
    assert limit("mail", "text") == limit("mail_orchestrator", "text") == 8000
    assert limit("ask_orchestrator", "question") == 2000
    assert limit("answer", "text") == 8000
    assert limit("report_progress", "text") == 500
    assert limit("report_done", "summary") == 4000
    assert limit("redirect", "text") == 8000
    assert limit("notify_user", "text") == 1000
    assert limit("spawn_worker", "brief") == 20000
    assert tool_specs.get_spec("notify_user").input_schema["properties"]["urgency"]["enum"] == ["info", "attention", "urgent"]


@pytest.mark.medium
def test_tool_specs_is_standard_library_only_and_the_tool_layer_is_qt_free():
    code = "; ".join([
        "import sys",
        "import src.orchestration.tool_specs",
        "first = sorted(m for m in sys.modules if m == 'src' or m.startswith('src.'))",
        "import src.orchestration.identity, src.orchestration.mcp_tools, src.orchestration.scheduler",
        "print(first, any(m.startswith('PyQt') for m in sys.modules))",
    ])
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['src', 'src.orchestration', 'src.orchestration.tool_specs'] False"


def test_validate_args_checks_type_required_length_enum_and_unknown_keys():
    tell = tool_specs.get_spec("tell")
    assert validate_args(tell, {"to": "w-1", "text": "hi"}) == {"to": "w-1", "text": "hi"}
    cases = [
        ({"text": "hi"}, "to"),
        ({"to": "w-1", "text": 5}, "text"),
        ({"to": "w-1", "text": "x" * 1001}, "text"),
        ({"to": "w-1", "text": ""}, "text"),
        ({"to": "w-1", "text": "hi", "run_id": "run-9"}, "run_id"),
    ]
    for args, field in cases:
        with pytest.raises(InvalidArguments) as info:
            validate_args(tell, args)
        assert info.value.extra["field"] == field
    with pytest.raises(InvalidArguments) as info:
        validate_args(tool_specs.get_spec("notify_user"), {"text": "x", "urgency": "panic"})
    assert info.value.extra["field"] == "urgency"
    with pytest.raises(InvalidArguments) as info:
        validate_args(tool_specs.get_spec("ask_orchestrator"), {"question": "q", "timeout_sec": True})
    assert info.value.extra["field"] == "timeout_sec"
    with pytest.raises(InvalidArguments) as info:
        validate_args(tool_specs.get_spec("plan_add"), {"tasks": [{"label": "T1"}]})
    assert info.value.extra["field"] == "tasks[0].title"
    with pytest.raises(InvalidArguments):
        validate_args(tool_specs.get_spec("mark_mail_read"), {"ids": []})
    with pytest.raises(InvalidArguments):
        validate_args(tell, ["not", "an", "object"])


# ---------------------------------------------------------------------------
# Identity tokens (decision 2)
# ---------------------------------------------------------------------------


def test_the_registry_issues_resolves_and_revokes():
    reg = TokenRegistry()
    first = reg.issue("run-0001", "w-run-0001-1", "worker")
    assert len(first) >= 40
    assert reg.resolve(first) == AgentIdentity("run-0001", "w-run-0001-1", "worker")
    second = reg.issue("run-0001", "w-run-0001-1", "worker")
    assert second != first
    assert reg.resolve(first) is None  # issuing revoked the previous one
    assert reg.revoke("run-0001", "w-run-0001-1", token=first) is False  # a stale token revokes nothing
    assert reg.resolve(second) is not None
    assert reg.revoke("run-0001", "w-run-0001-1") is True
    assert reg.resolve(second) is None
    assert reg.resolve(None) is None and reg.resolve(123) is None and reg.resolve("") is None
    orch = reg.issue("run-0001", "orchestrator", "orchestrator")
    assert reg.resolve(orch).is_orchestrator
    for bad in (("run-0001", "w-1", "admin"), ("run-0001", "orchestrator", "worker"), ("run-0001", "w-1", "orchestrator"), ("", "w-1", "worker")):
        with pytest.raises(ValueError):
            reg.issue(*bad)
    assert orch not in repr(reg)
    reg.close()
    assert reg.resolve(orch) is None
    with pytest.raises(TokenRegistryClosed):
        reg.issue("run-0001", "w-run-0001-2", "worker")


@pytest.mark.medium
def test_the_registry_is_thread_safe_one_live_token_per_agent():
    reg = TokenRegistry()
    tokens = []
    lock = threading.Lock()

    def issue():
        for _ in range(50):
            t = reg.issue("run-0001", "w-1", "worker")
            with lock:
                tokens.append(t)

    threads = [threading.Thread(target=issue) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    live = [t for t in tokens if reg.resolve(t) is not None]
    assert len(live) == 1 and reg.current("run-0001", "w-1") == live[0]


@pytest.mark.medium
def test_every_worker_session_start_gets_a_new_token_and_a_stop_revokes_it(env):
    run = _run(env)
    wid, port = _spawn_started(env, run)
    token = port.spec.agent_token
    assert env.sched.tokens.resolve(token) == AgentIdentity(run.run_id, wid, "worker")
    assert token not in repr(port.spec)

    result = env.sched.stop_worker(run.run_id, wid, reason="done with it")
    assert "stopped" in result
    assert env.sched.tokens.resolve(token) is None


@pytest.mark.medium
def test_a_token_is_revoked_at_relaunch_and_the_new_one_works(env):
    """An urgent redirect's relaunch and a re-brief after an exit each start a fresh session with
    a fresh token; the old token answers 401."""
    run = _run(env)
    wid, port = _spawn_started(env, run)
    first = port.spec.agent_token
    assert _call(env, first, "report_progress", {"text": "hi"}).status_code == 200

    result = env.sched.redirect(run.run_id, wid, "do the other thing", urgent=True)
    assert result.get("redirected") == "restarted", result
    assert env.sched.drain(5)
    second_port = wait_until(lambda: env.ports.ports_for(wid)[-1] if len(env.ports.ports_for(wid)) == 2 else None)
    second = second_port.spec.agent_token
    assert second and second != first
    assert env.sched.tokens.resolve(first) is None
    assert _call(env, first, "report_progress", {"text": "hi"}).status_code == 401
    assert _call(env, second, "report_progress", {"text": "hi"}).status_code == 200

    second_port.started()
    second_port.exit()  # WORKING -> INTERRUPTED: the port is released and its token revoked
    assert ledger.get_worker(run.run_id, wid, runs_root=env.root).state == WorkerState.INTERRUPTED
    assert env.sched.tokens.resolve(second) is None
    assert "rebriefed" in env.sched.rebrief(run.run_id, wid, "carry on")
    assert env.sched.drain(5)
    third = env.ports.ports_for(wid)[-1].spec.agent_token
    assert third not in (first, second) and env.sched.tokens.resolve(third).agent_id == wid


@pytest.mark.medium
def test_the_orchestrator_token_is_issued_replaced_revoked_on_exit_and_at_shutdown(env):
    run = _run(env)
    first = env.sched.issue_orchestrator_token(run.run_id)
    assert env.sched.tokens.resolve(first) == AgentIdentity(run.run_id, "orchestrator", "orchestrator")
    second = env.sched.issue_orchestrator_token(run.run_id)
    assert env.sched.tokens.resolve(first) is None and env.sched.tokens.resolve(second) is not None

    port = SimpleNamespace(submit=lambda prompt: True, is_busy=lambda: False, stop=lambda: None)
    events = env.sched.attach_orchestrator(run.run_id, port, started=True)
    events.on_process_exit("exit")
    assert env.sched.tokens.resolve(second) is None

    third = env.sched.issue_orchestrator_token(run.run_id)
    with pytest.raises(SchedulerError):
        env.sched.issue_orchestrator_token("run-9999")
    env.sched.shutdown()
    assert env.sched.tokens.resolve(third) is None
    with pytest.raises(SchedulerError):
        env.sched.issue_orchestrator_token(run.run_id)


@pytest.mark.medium
def test_shutdown_revokes_every_worker_token(env):
    run = _run(env)
    _, port = _spawn_started(env, run)
    token = port.spec.agent_token
    env.sched.shutdown()
    assert env.sched.tokens.resolve(token) is None
    assert _call(env, token, "report_progress", {"text": "x"}).status_code == 401


# ---------------------------------------------------------------------------
# The bridge's routes (decision 4)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_without_a_tool_service_the_orch_routes_answer_503(tmp_path):
    client = TestClient(create_bridge_app(None, monitor_source=lambda: []))
    response = client.post("/orch/call", json={"tool": "list_workers", "args": {}}, headers={"Authorization": "Bearer x"})
    assert response.status_code == 503
    assert response.json()["error"] == "orchestration isn't running"
    assert client.get("/orch/tools", headers={"Authorization": "Bearer x"}).status_code == 503


@pytest.mark.medium
def test_a_missing_or_unknown_token_is_401(env):
    run = _run(env)
    assert _call(env, None, "list_workers").status_code == 401
    assert env.client.post("/orch/call", json={"tool": "list_workers"}, headers={"Authorization": "Basic abc"}).status_code == 401
    assert _call(env, "not-a-token", "list_workers").status_code == 401
    assert env.client.get("/orch/tools").status_code == 401
    assert env.client.get("/orch/tools", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert run.run_id  # the run exists; the token is what's missing


@pytest.mark.medium
def test_a_worker_token_is_refused_on_every_orchestrator_tool(env):
    run = _run(env)
    _, port = _spawn_started(env, run)
    token = port.spec.agent_token
    assert ORCH_ONLY
    for name in ORCH_ONLY:
        response = _call(env, token, name, {})
        assert response.status_code == 403, name
        body = response.json()
        assert body["role"] == "orchestrator" and name in body["error"]


@pytest.mark.medium
def test_the_orchestrator_is_refused_on_worker_tools(env):
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    for name in WORKER_ONLY:
        response = _call(env, token, name, {})
        assert response.status_code == 403, name
        assert response.json()["role"] == "worker"


@pytest.mark.medium
def test_an_unknown_tool_is_404_and_invalid_arguments_are_422_with_the_field(env):
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    assert _call(env, token, "extend_run", {"seconds": 60}).status_code == 404
    response = _call(env, token, "tell", {"text": "hi"})
    assert response.status_code == 422 and response.json()["field"] == "to"
    response = _call(env, token, "tell", {"to": "w-1", "text": "x" * 1001})
    assert response.status_code == 422 and response.json()["field"] == "text"
    response = _call(env, token, "list_workers", {"run_id": "run-0002"})
    assert response.status_code == 422 and response.json()["field"] == "run_id"
    response = env.client.post("/orch/call", json={"tool": "list_workers", "args": [1]}, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 422 and response.json()["field"] == "args"


@pytest.mark.medium
def test_get_orch_tools_lists_the_callers_role(env):
    run = _run(env)
    orch = env.sched.issue_orchestrator_token(run.run_id)
    _, port = _spawn_started(env, run)
    listed = env.client.get("/orch/tools", headers={"Authorization": f"Bearer {orch}"}).json()["tools"]
    # #038 O6: the orchestrator's engine is its run's (claude here): no run_command.
    assert [t["name"] for t in listed] == [s.name for s in tool_specs.tools_for("orchestrator", "claude")]
    assert "run_command" not in [t["name"] for t in listed]
    assert all(set(t) == {"name", "description", "inputSchema"} for t in listed)
    listed = env.client.get("/orch/tools", headers={"Authorization": f"Bearer {port.spec.agent_token}"}).json()["tools"]
    # #038 O5b: the worker's engine (the run's, claude) gets no run_command.
    assert [t["name"] for t in listed] == list(tool_specs.worker_tools("claude"))


@pytest.mark.medium
def test_list_workers_and_plan_list_return_results_with_unread(env):
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    wid, _ = _spawn_started(env, run, "alpha")
    pending = _task(env, run, "beta")
    ledger.file_mail(run.run_id, ledger.SYSTEM_SENDER, "orchestrator", "notice", "hello there", runs_root=env.root)

    response = _call(env, token, "list_workers")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    result = body["result"]
    assert result["workers"] == [{
        "id": wid, "state": "working", "tasks": ledger.get_worker(run.run_id, wid, runs_root=env.root).task_ids,
        "turns": 0, "branch": f"claim/{run.run_id}/{wid}", "stop_requested": False, "approved": False,
    }]
    assert result["unread"] == 1 and result["previews"][0]["preview"] == "hello there"

    result = _call(env, token, "plan_list").json()["result"]
    assert [t["id"] for t in result["tasks"]] == ["TASK-001", pending.id]
    assert set(result["tasks"][0]) == {"id", "title", "status", "assignee", "depends_on", "touches", "outcome"}
    assert result["tasks"][0]["assignee"] == wid
    result = _call(env, token, "plan_list", {"status": "pending"}).json()["result"]
    assert [t["id"] for t in result["tasks"]] == [pending.id]
    result = _call(env, token, "plan_list", {"task_id": pending.id}).json()["result"]
    assert result["task"]["title"] == "beta" and "description" in result["task"] and "amendments" in result["task"]
    result = _call(env, token, "plan_list", {"task_id": "TASK-999"}).json()["result"]
    assert "refused" in result


@pytest.mark.medium
def test_every_catalogued_tool_has_a_real_handler(env):
    """Step T3 wired the last placeholders: every tool of the catalogue has its own handler, and
    none answers "not implemented" (end_run, the one T1 checked as a placeholder, now ends the
    run)."""
    names = {s.name for s in tool_specs.TOOL_SPECS}
    assert set(env.tools._handlers) == names
    for name in names:
        assert env.tools._handlers[name].__name__ == f"_{name}", name
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    response = _call(env, token, "end_run", {})
    assert response.status_code == 200
    assert response.json()["result"]["ended"] == "done"
    assert ledger.get_run(run.run_id, runs_root=env.root).status.value == "done"


@pytest.mark.medium
def test_a_terminal_workers_token_and_a_legacy_runs_token_are_refused(env):
    run = _run(env)
    wid, port = _spawn_started(env, run)
    env.sched.stop_worker(run.run_id, wid, reason="x")
    # Defense in depth: even a token still live for a terminal worker is refused.
    token = env.sched.tokens.issue(run.run_id, wid, "worker")
    response = _call(env, token, "report_progress", {"text": "x"})
    assert response.status_code == 401 and "stopped" in response.json()["error"]

    other = _run(env)
    orch = env.sched.issue_orchestrator_token(other.run_id)
    record = ledger.get_run(other.run_id, runs_root=env.root)
    with ledger._write_txn(env.root) as conn:  # noqa: SLF001 -- test-only: make it a legacy run
        ledger._update_run_row(conn, other.run_id, dataclasses.replace(record, legacy=True))
    response = _call(env, orch, "list_workers")
    assert response.status_code == 401 and "legacy" in response.json()["error"]


# ---------------------------------------------------------------------------
# Request ids (decision 7)
# ---------------------------------------------------------------------------


def _counting(result=None):
    calls = []

    def handler(ctx, args):
        calls.append((ctx.request_id, dict(args)))
        if callable(result):
            return result(len(calls))
        return dict(result or {"done": len(calls)})

    handler.calls = calls
    return handler


@pytest.mark.medium
def test_a_replayed_request_id_returns_the_first_result_and_acts_once(make_env):
    tell = _counting()
    env = make_env(handlers={"tell": tell, "mail": _counting()})
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    args = {"to": "w-x", "text": "hi"}

    first = _call(env, token, "tell", args, request_id="r1").json()["result"]
    again = _call(env, token, "tell", args, request_id="r1").json()["result"]
    assert first["done"] == 1 and "replayed" not in first
    assert again["done"] == 1 and again["replayed"] is True
    assert "unread" in again and "previews" in again
    assert len(tell.calls) == 1 and tell.calls[0][0] == "orchestrator:r1"
    recorded = ledger.lookup_request(run.run_id, "orchestrator:r1", runs_root=env.root)
    assert recorded["kind"] == "tell" and recorded["result"] == {"done": 1}

    other_tool = _call(env, token, "mail", args, request_id="r1").json()["result"]
    assert "refused" in other_tool and "tell" in other_tool["refused"]

    # A request id in the arguments works the same as the body's.
    assert _call(env, token, "tell", dict(args, request_id="r1")).json()["result"]["replayed"] is True
    # Without an id nothing is deduped.
    _call(env, token, "tell", args)
    _call(env, token, "tell", args)
    assert len(tell.calls) == 3


@pytest.mark.medium
def test_request_ids_are_namespaced_per_agent(make_env):
    progress = _counting()
    env = make_env(handlers={"report_progress": progress})
    run = _run(env)
    _, port_a = _spawn_started(env, run, "a")
    _, port_b = _spawn_started(env, run, "b")
    for port in (port_a, port_b):
        assert "replayed" not in _call(env, port.spec.agent_token, "report_progress", {"text": "x"}, request_id="same").json()["result"]
    assert len(progress.calls) == 2
    assert {c[0].split(":")[0] for c in progress.calls} == {port_a.worker_id, port_b.worker_id}


@pytest.mark.medium
def test_a_refusal_is_not_recorded_so_a_retry_is_decided_again(make_env):
    tell = _counting(lambda n: {"refused": "cap"} if n == 1 else {"sent": n})
    env = make_env(handlers={"tell": tell})
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    assert _call(env, token, "tell", {"to": "w", "text": "x"}, request_id="r").json()["result"]["refused"] == "cap"
    assert ledger.lookup_request(run.run_id, "orchestrator:r", runs_root=env.root) is None
    assert _call(env, token, "tell", {"to": "w", "text": "x"}, request_id="r").json()["result"]["sent"] == 2
    third = _call(env, token, "tell", {"to": "w", "text": "x"}, request_id="r").json()["result"]
    assert third["sent"] == 2 and third["replayed"] is True
    assert len(tell.calls) == 2


@pytest.mark.medium
def test_a_mail_tool_that_files_with_its_request_id_files_once(make_env):
    """The mail tools write their request row in the mail's own transaction (T2 wires them); the
    service replays a RequestSeen as the first call's result."""

    def mail(ctx, args):
        record = ledger.file_mail(
            ctx.run_id, ctx.agent_id, "orchestrator", "note", args["text"],
            request_id=ctx.request_id, request_kind=ctx.request_kind,
            request_result=lambda m: {"mailed": m.id}, runs_root=ctx.runs_root,
        )
        return {"mailed": record.id}

    env = make_env(handlers={"mail_orchestrator": mail})
    run = _run(env)
    _, port = _spawn_started(env, run)
    token = port.spec.agent_token
    first = _call(env, token, "mail_orchestrator", {"text": "long note"}, request_id="m1").json()["result"]
    second = _call(env, token, "mail_orchestrator", {"text": "long note"}, request_id="m1").json()["result"]
    assert second["mailed"] == first["mailed"] and second["replayed"] is True
    # A race past the service's own lookup: file_mail's RequestSeen is replayed, nothing filed.
    env.tools._lookup = lambda run_id, namespaced: None  # noqa: SLF001 -- test-only
    third = _call(env, token, "mail_orchestrator", {"text": "long note"}, request_id="m1").json()["result"]
    assert third["mailed"] == first["mailed"] and third["replayed"] is True
    notes = [m for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=env.root) if m.kind == "note"]
    assert len(notes) == 1


@pytest.mark.medium
def test_file_mail_with_a_request_id_writes_its_row_in_the_same_transaction(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    first = ledger.file_mail(run.run_id, "orchestrator", "user", "note", "hi", request_id="orchestrator:a", runs_root=tmp_path)
    assert ledger.lookup_request(run.run_id, "orchestrator:a", runs_root=tmp_path) == {
        "request_id": "orchestrator:a", "kind": "mail", "result": {"mail_id": first.id},
        "created_at": ledger.lookup_request(run.run_id, "orchestrator:a", runs_root=tmp_path)["created_at"],
    }
    with pytest.raises(ledger.RequestSeen) as info:
        ledger.file_mail(run.run_id, "orchestrator", "user", "note", "hi", request_id="orchestrator:a", runs_root=tmp_path)
    assert info.value.request["result"] == {"mail_id": first.id}
    assert len(ledger.list_unread(run.run_id, "user", runs_root=tmp_path)) == 1
    # Without an id, nothing changes from before O5a.
    ledger.file_mail(run.run_id, "orchestrator", "user", "note", "again", runs_root=tmp_path)
    assert len(ledger.list_unread(run.run_id, "user", runs_root=tmp_path)) == 2


@pytest.mark.medium
def test_record_request_keeps_the_first(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    first = ledger.record_request(run.run_id, "orchestrator:x", "tell", {"n": 1}, runs_root=tmp_path)
    second = ledger.record_request(run.run_id, "orchestrator:x", "tell", {"n": 2}, runs_root=tmp_path)
    assert first["result"] == second["result"] == {"n": 1}
    with pytest.raises(ledger.LedgerError):
        ledger.record_request(run.run_id, "orchestrator:y", "tell", {"bad": object()}, runs_root=tmp_path)
    assert ledger.lookup_request(run.run_id, "orchestrator:y", runs_root=tmp_path) is None


@pytest.mark.medium
def test_a_hung_handler_answers_504_at_the_cap_and_its_request_id_replays_it_later(make_env):
    gate = threading.Event()
    entered = threading.Event()

    def hung(ctx, args):
        entered.set()
        assert gate.wait(10)
        return {"closing": "w"}

    env = make_env(handlers={"retry_close": hung}, tool_call_hard_cap_sec=0.3)
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    assert env.tools.wait_sec(tool_specs.get_spec("retry_close")) == 0.3
    response = _call(env, token, "retry_close", {"worker_id": "w"}, request_id="slow-1")
    assert response.status_code == 504
    assert response.json() == {"ok": False, "error": "timed out", "request_id": "slow-1"}
    assert entered.is_set()
    gate.set()
    wait_until(lambda: ledger.lookup_request(run.run_id, "orchestrator:slow-1", runs_root=env.root))
    replay = _call(env, token, "retry_close", {"worker_id": "w"}, request_id="slow-1").json()["result"]
    assert replay["closing"] == "w" and replay["replayed"] is True


@pytest.mark.medium
def test_a_retry_that_arrives_while_the_first_call_runs_waits_and_replays(make_env):
    gate = threading.Event()
    calls = []

    def slow(ctx, args):
        calls.append(1)
        gate.wait(5)
        return {"stopped": "w"}

    env = make_env(handlers={"stop_worker": slow})
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    args = {"worker_id": "w", "reason": "x"}
    first, _ = env.tools.start_call(token, "stop_worker", args, "dup")
    wait_until(lambda: calls)
    second, _ = env.tools.start_call(token, "stop_worker", args, "dup")
    gate.set()
    assert "replayed" not in first.result(5)
    assert second.result(5)["replayed"] is True
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# The MCP server's orchestration mode (decision 5)
# ---------------------------------------------------------------------------


def test_the_mcp_server_lists_the_roles_tools_and_no_overlay_tools():
    worker = mcp_server.list_tools({"token": "t", "role": "worker", "bridge_url": "http://x"})
    # #038 O5b: without an engine, only the tools every engine has.
    assert [t["name"] for t in worker] == list(tool_specs.worker_tools(None))
    for engine in tool_specs.ENGINES:
        listed = mcp_server.list_tools({"token": "t", "role": "worker", "bridge_url": "http://x", "engine": engine})
        assert [t["name"] for t in listed] == list(tool_specs.worker_tools(engine))
    assert all(set(t) == {"name", "description", "inputSchema"} for t in worker)
    orch = mcp_server.list_tools({"token": "t", "role": "orchestrator", "bridge_url": "http://x"})
    # #038 O6: without an engine, only the tools every engine has (run_command is AGY's).
    assert [t["name"] for t in orch] == [s.name for s in tool_specs.tools_for("orchestrator", None)]
    agy_orch = mcp_server.list_tools({"token": "t", "role": "orchestrator", "bridge_url": "http://x", "engine": "agy"})
    assert [t["name"] for t in agy_orch] == list(tool_specs.ORCHESTRATOR_TOOLS)
    overlay = {t["name"] for t in mcp_server.TOOLS_LIST}
    assert not overlay & {t["name"] for t in worker + orch}
    assert mcp_server.list_tools({"token": "t", "role": "admin", "bridge_url": "http://x"}) == []
    assert mcp_server.list_tools(None) is mcp_server.TOOLS_LIST  # the frontline, unchanged


def test_the_mcp_server_reads_its_mode_from_the_environment():
    assert mcp_server.orchestration_env({}) is None
    assert mcp_server.orchestration_env({"SC_AGENT_TOKEN": "  "}) is None
    assert mcp_server.orchestration_env({"SC_AGENT_TOKEN": "tok", "SC_AGENT_ROLE": "worker"}) == {
        "token": "tok", "role": "worker", "bridge_url": "http://127.0.0.1:32123", "engine": None,
    }
    assert mcp_server.orchestration_env({"SC_AGENT_TOKEN": "tok", "SC_AGENT_ENGINE": "agy"})["engine"] == "agy"
    assert mcp_server.orchestration_env({"SC_AGENT_TOKEN": "tok", "SC_BRIDGE_URL": "http://h:1"})["bridge_url"] == "http://h:1"


class FakeHttp:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, body, headers, timeout):
        self.calls.append(SimpleNamespace(url=url, body=json.loads(json.dumps(body)), headers=dict(headers), timeout=timeout))
        answer = self.answers.pop(0) if self.answers else (200, {"ok": True, "result": {}})
        if isinstance(answer, BaseException):
            raise answer
        return answer


def test_the_mcp_server_forwards_a_call_with_the_token_and_the_models_request_id():
    http = FakeHttp((200, {"ok": True, "result": {"workers": [], "unread": 0}}))
    result = mcp_server.orch_call(
        "tell", {"to": "w-1", "text": "hi", "request_id": "mine"}, token="tok", bridge_url="http://h:9/", post=http,
    )
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {"workers": [], "unread": 0}
    call = http.calls[0]
    assert call.url == "http://h:9/orch/call"
    assert call.headers == {"Authorization": "Bearer tok"}
    assert call.body == {"tool": "tell", "args": {"to": "w-1", "text": "hi"}, "request_id": "mine"}
    assert call.timeout == 40

    http = FakeHttp()
    mcp_server.orch_call("ask_orchestrator", {"question": "q"}, token="tok", bridge_url="http://h", post=http)
    assert http.calls[0].timeout == 155  # 145 + 10, under the 160 cap
    rid = http.calls[0].body["request_id"]
    assert len(rid) == 32 and int(rid, 16) >= 0  # a fresh uuid4().hex


def test_the_mcp_server_retries_a_connection_error_with_the_same_request_id():
    http = FakeHttp(mcp_server.OrchConnectionError("refused"), mcp_server.OrchConnectionError("refused"),
                    (200, {"ok": True, "result": {"done": True}}))
    sleeps = []
    result = mcp_server.orch_call("report_done", {"summary": "s"}, token="tok", bridge_url="http://h",
                                  post=http, sleep=sleeps.append, clock=lambda: 0.0)
    assert result["isError"] is False
    assert len(http.calls) == 3 and len({c.body["request_id"] for c in http.calls}) == 1
    assert sleeps == [mcp_server.ORCH_RETRY_INTERVAL_SEC] * 2


@pytest.mark.medium
def test_the_mcp_server_gives_up_after_10_s_naming_the_request_id():
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    http = FakeHttp(*[mcp_server.OrchConnectionError("refused")] * 100)
    result = mcp_server.orch_call("report_done", {"summary": "s", "request_id": "r-77"}, token="tok",
                                  bridge_url="http://h", post=http, sleep=sleep, clock=lambda: now[0])
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "r-77" in text and "Retry" in text and "tok" not in text
    assert 19 <= len(http.calls) <= 22  # every 0.5 s for 10 s
    assert {c.body["request_id"] for c in http.calls} == {"r-77"}


def test_the_mcp_server_does_not_retry_a_timeout_and_maps_http_errors():
    http = FakeHttp(mcp_server.OrchTimeout("slow"))
    result = mcp_server.orch_call("tell", {"to": "w", "text": "x", "request_id": "r1"}, token="tok",
                                  bridge_url="http://h", post=http, sleep=lambda s: None)
    assert result["isError"] is True and "r1" in result["content"][0]["text"] and len(http.calls) == 1

    for status, body, expect in [
        (401, {"ok": False, "error": "unknown or expired agent token"}, "unknown or expired agent token"),
        (403, {"ok": False, "error": "tell is a tool of the orchestrator", "role": "orchestrator"}, "role: orchestrator"),
        (404, {"ok": False, "error": "unknown tool 'x'"}, "unknown tool"),
        (422, {"ok": False, "error": "to is required", "field": "to"}, "field: to"),
        (504, {"ok": False, "error": "timed out", "request_id": "r1"}, "request_id: r1"),
        (503, {"ok": False, "error": "orchestration isn't running"}, "isn't running"),
    ]:
        result = mcp_server.orch_call("tell", {"to": "w", "text": "x", "request_id": "r1"}, token="tok",
                                      bridge_url="http://h", post=FakeHttp((status, body)))
        assert result["isError"] is True, status
        assert expect in result["content"][0]["text"] and f"HTTP {status}" in result["content"][0]["text"]

    result = mcp_server.orch_call("tell", {"to": "w", "text": "x"}, token="tok", bridge_url="http://h",
                                  post=FakeHttp((200, {"ok": True, "result": {"refused": "cap"}})))
    assert result["isError"] is False and json.loads(result["content"][0]["text"]) == {"refused": "cap"}


@pytest.mark.medium
def test_the_mcp_server_through_the_real_bridge(env):
    """orch_call's HTTP layer replaced by the TestClient: the MCP server, the bridge and the
    ToolService end to end."""
    run = _run(env)
    wid, port = _spawn_started(env, run)

    def post(url, body, headers, timeout):
        response = env.client.post(url.replace("http://bridge", ""), json=body, headers=headers)
        return response.status_code, response.json()

    orch = env.sched.issue_orchestrator_token(run.run_id)
    result = mcp_server.orch_call("list_workers", {}, token=orch, bridge_url="http://bridge", post=post)
    assert result["isError"] is False and json.loads(result["content"][0]["text"])["workers"][0]["id"] == wid
    result = mcp_server.orch_call("list_workers", {}, token=port.spec.agent_token, bridge_url="http://bridge", post=post)
    assert result["isError"] is True and "HTTP 403" in result["content"][0]["text"]


@pytest.mark.medium
def test_the_mcp_server_script_serves_the_worker_tools_over_stdio(tmp_path):
    env = dict(os.environ, SC_AGENT_TOKEN="tok-test", SC_AGENT_ROLE="worker", SC_BRIDGE_URL="http://127.0.0.1:1",
               SC_AGENT_ENGINE="agy")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "src" / "mcp_server.py")], cwd=str(tmp_path), env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    try:
        out, err = proc.communicate(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n", timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
    names = [t["name"] for t in json.loads(out.strip().splitlines()[0])["result"]["tools"]]
    assert names == list(tool_specs.worker_tools("agy"))
    assert "tok-test" not in err


# ---------------------------------------------------------------------------
# Each worker session's MCP config (decision 6)
# ---------------------------------------------------------------------------


def _session(tmp_path, engine, token):
    from src.orchestration.worker import WorkerSession

    run = RunRecord(run_id="run-0001", goal="g")
    worker = WorkerRecord(worker_id="w-run-0001-1", name="w", role="author", task_ids=["TASK-001"])
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    spec = PortSpec(run=run, worker=worker, tasks=[TaskRecord(id="TASK-001", title="t")],
                    worktree_path=str(worktree), engine=engine, agent_token=token)
    engine_config = dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
    return WorkerSession(spec, WorkerEvents(), engine_config=engine_config,
                         bridge_config=BridgeConfig(host="127.0.0.1", port=40404))


def _entry_ok(entry, token, engine):
    assert entry == {
        "type": "stdio",
        "command": sys.executable,
        "args": [os.path.abspath(MCP_SERVER_SCRIPT)],
        "env": {"SC_AGENT_TOKEN": token, "SC_AGENT_ROLE": "worker", "SC_BRIDGE_URL": "http://127.0.0.1:40404",
                "SC_AGENT_ENGINE": engine},
    }
    assert os.path.isabs(entry["args"][0]) and entry["args"][0].endswith(os.path.join("src", "mcp_server.py"))


@pytest.mark.medium
def test_a_claude_worker_gets_its_mcp_config_and_allow_list(tmp_path):
    session = _session(tmp_path, "claude", "tok-claude")
    cmd = session._command()
    env = session._prepare_environment()
    path = claude_worker_mcp_config_path(session.config, session.worker_id)
    # #038 O6 decision 1: the login is shared; the MCP config stays in the worker's own folder.
    assert env["CLAUDE_CONFIG_DIR"] == session.config.agents_claude_profile_dir
    assert path == os.path.join(worker_profile_dir(session.config, "claude", session.worker_id), "mcp.json")
    assert not path.startswith(str(tmp_path / "worktree"))
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assert list(data["mcpServers"]) == ["shadow-cursor"]
    _entry_ok(data["mcpServers"]["shadow-cursor"], "tok-claude", "claude")

    i = cmd.index("--strict-mcp-config")
    assert cmd[i + 1: i + 3] == ["--mcp-config", path]
    # #038 O5b: the allow list moved from --allowedTools into the app-owned settings file.
    assert "--allowedTools" not in cmd
    settings_path = claude_worker_settings_path(session.config, session.worker_id)
    assert cmd[cmd.index("--settings") + 1] == settings_path
    settings = json.loads(Path(settings_path).read_text(encoding="utf-8"))
    allowed = [r for r in settings["permissions"]["allow"] if r.startswith("mcp__")]
    # #038 O5b: the Claude worker's tools, without AGY's run_command.
    assert allowed == [f"mcp__shadow-cursor__{n}" for n in tool_specs.worker_tools("claude")]
    assert "mcp__shadow-cursor__run_command" not in allowed
    assert not any("*" in rule for rule in allowed)
    assert "tok-claude" not in " ".join(cmd)
    assert "tok-claude" not in json.dumps(settings)


@pytest.mark.medium
def test_a_claude_worker_without_a_token_gets_no_server_and_a_stale_one_is_removed(tmp_path):
    with_token = _session(tmp_path, "claude", "tok-old")
    with_token._prepare_environment()
    path = claude_worker_mcp_config_path(with_token.config, with_token.worker_id)
    assert os.path.exists(path)
    session = _session(tmp_path, "claude", None)
    cmd = session._command()
    session._prepare_environment()
    assert not os.path.exists(path)
    assert "--strict-mcp-config" in cmd and "--mcp-config" not in cmd and "--allowedTools" not in cmd
    settings = json.loads(Path(claude_worker_settings_path(session.config, session.worker_id)).read_text(encoding="utf-8"))
    assert not any(r.startswith("mcp__") for r in settings["permissions"]["allow"])  # #038 O5b: no rules without a token


@pytest.mark.medium
def test_an_agy_worker_gets_its_mcp_config_and_per_tool_grants(tmp_path):
    session = _session(tmp_path, "agy", "tok-agy")
    env = session._prepare_environment()
    gemini = Path(env["USERPROFILE"]) / ".gemini"
    assert Path(env["USERPROFILE"]) == Path(worker_profile_dir(session.config, "agy", session.worker_id))
    servers = json.loads((gemini / "config" / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]
    assert list(servers) == ["shadow-cursor"]
    _entry_ok(servers["shadow-cursor"], "tok-agy", "agy")
    allow = json.loads((gemini / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))["permissions"]["allow"]
    worktree = os.path.abspath(tmp_path / "worktree").replace(os.sep, "/")
    schemas = str(gemini / "antigravity-cli" / "mcp").replace(os.sep, "/")
    # #038 O5b: write_file on the worktree, and the schema-folder grant with a token.
    assert allow == [f"read_file({worktree})", f"write_file({worktree})", f"read_file({schemas})"] + [
        f"mcp(shadow-cursor/{n})" for n in tool_specs.worker_tools("agy")]
    assert "mcp(shadow-cursor/run_command)" in allow
    assert "mcp(shadow-cursor)" not in allow
    assert "--mcp-config" not in session._command()

    # The next session start without a token: no server, the workspace grant only.
    session = _session(tmp_path, "agy", None)
    session._prepare_environment()
    assert json.loads((gemini / "config" / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"] == {}
    allow = json.loads((gemini / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))["permissions"]["allow"]
    assert allow == [f"read_file({worktree})", f"write_file({worktree})"]


# ---------------------------------------------------------------------------
# No token leaks
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_no_token_leaks_into_events_mail_messages_notifications_transcripts_or_logs(make_env, caplog):
    caplog.set_level(logging.DEBUG)
    gate = threading.Event()
    env = make_env(handlers={"retry_close": lambda ctx, args: (gate.wait(5), {"x": 1})[1]}, tool_call_hard_cap_sec=0.2)
    run = _run(env)
    orch = env.sched.issue_orchestrator_token(run.run_id)
    wid, port = _spawn_started(env, run)
    worker = port.spec.agent_token
    port.stream('{"type": "system", "subtype": "init"}')
    _call(env, orch, "list_workers")
    _call(env, orch, "retry_close", {"worker_id": wid}, request_id="t")  # 504
    gate.set()
    _call(env, worker, "spawn_worker", {"task_ids": ["TASK-001"]})  # 403
    _call(env, worker, "report_progress", {"text": "x" * 600})  # 422
    env.sched.redirect(run.run_id, wid, "switch", urgent=True)
    env.sched.drain(5)
    env.sched.stop_worker(run.run_id, wid, reason="done")
    _call(env, worker, "report_progress", {"text": "x"})  # 401: revoked
    env.sched.shutdown()
    env.sched.drain(5)

    tokens = [orch, worker] + [p.spec.agent_token for p in env.ports.ports if p.spec.agent_token]
    assert len(set(tokens)) >= 3
    dump = json.dumps(ledger.dump_run(run.run_id, runs_root=env.root), default=str)
    transcripts = "".join(p.read_text(encoding="utf-8") for p in env.root.rglob("*.jsonl"))
    logs = caplog.text
    for token in tokens:
        assert token not in dump
        assert token not in transcripts
        assert token not in logs
        for p in env.ports.ports:
            assert token not in repr(p.spec)


# ---------------------------------------------------------------------------
# Fix step F (the O5a review): revoke listeners (B2), request ids recorded in the operation's
# own transaction (S3), the 504's request id (N2)
# ---------------------------------------------------------------------------


def test_the_registry_calls_its_revoke_listeners_whenever_a_token_stops_resolving():
    registry = TokenRegistry()
    calls = []

    def listener():
        calls.append(1)

    registry.add_revoke_listener(listener)
    first = registry.issue("run-0001", "w1", "worker")
    assert calls == []  # a first issue revokes nothing
    registry.issue("run-0001", "w1", "worker")  # a re-issue replaces the first token
    assert registry.resolve(first) is None and len(calls) == 1
    assert registry.revoke("run-0001", "w2") is False and len(calls) == 1  # nothing revoked
    assert registry.revoke("run-0001", "w1") is True and len(calls) == 2
    registry.issue("run-0001", "w1", "worker")
    registry.remove_revoke_listener(listener)
    registry.close()
    assert len(calls) == 2
    # A listener that raises never breaks a revoke.
    other = TokenRegistry()
    other.add_revoke_listener(lambda: 1 / 0)
    token = other.issue("run-0001", "w1", "worker")
    assert other.revoke("run-0001", "w1") is True and other.resolve(token) is None


@pytest.mark.medium
def test_the_504_names_a_request_id_passed_in_args(make_env):
    gate = threading.Event()

    def hung(ctx, args):
        gate.wait(10)
        return {"notified": "x"}

    env = make_env(handlers={"notify_user": hung}, tool_call_hard_cap_sec=0.3)
    run = _run(env)
    token = env.sched.issue_orchestrator_token(run.run_id)
    try:
        response = _call(env, token, "notify_user", {"text": "hi", "request_id": "in-args"})
        assert response.status_code == 504 and response.json()["request_id"] == "in-args"
        # Both given: the body's is the one the call runs under, and the one named.
        response = _call(env, token, "notify_user", {"text": "hi", "request_id": "in-args-2"}, request_id="in-body")
        assert response.status_code == 504 and response.json()["request_id"] == "in-body"
    finally:
        gate.set()


@pytest.mark.medium
def test_the_checked_writers_record_their_request_id_in_their_own_transaction(env):
    run = _run(env)
    wid, _ = _spawn_started(env, run)
    live = ledger.get_worker(run.run_id, wid, runs_root=env.root).task_ids[0]
    pending = _task(env, run, "p")
    root = env.root

    def seen(request_id):
        return ledger.lookup_request(run.run_id, request_id, runs_root=root)

    _, approval = ledger.approve_result_checked(run.run_id, wid, mail_body="ok", request_id="o:a", runs_root=root)
    assert seen("o:a")["kind"] == "approve_result"
    assert seen("o:a")["result"] == {"approved": wid, "mailed": approval.id}
    with pytest.raises(ledger.RequestSeen):
        ledger.approve_result_checked(run.run_id, wid, mail_body="ok", request_id="o:a", runs_root=root)

    redirect = ledger.file_redirect(
        run.run_id, wid, "go", request_id="o:r", request_result=lambda m: {"mailed": m.id, "urgent": False},
        runs_root=root,
    )
    assert seen("o:r")["result"] == {"mailed": redirect.id, "urgent": False} and seen("o:r")["kind"] == "redirect"
    with pytest.raises(ledger.RequestSeen):
        ledger.file_redirect(run.run_id, wid, "go", request_id="o:r", runs_root=root)
    assert len([m for m in ledger.list_mail(run.run_id, wid, runs_root=root) if m.body == "go"]) == 1

    ledger.amend_task_checked(run.run_id, pending.id, note="once", request_id="o:m", runs_root=root)
    with pytest.raises(ledger.RequestSeen):
        ledger.amend_task_checked(run.run_id, pending.id, note="once", request_id="o:m", runs_root=root)
    assert len(ledger.get_task(run.run_id, pending.id, runs_root=root).amendments) == 1

    mails = len(ledger.list_mail(run.run_id, wid, runs_root=root))
    ledger.widen_scope_checked(
        run.run_id, live, touches=["a/**", "z/**"], note="and z", mail_body="widened", request_id="o:w",
        runs_root=root,
    )
    with pytest.raises(ledger.RequestSeen):
        ledger.widen_scope_checked(run.run_id, live, touches=["q/**"], note="x", request_id="o:w", runs_root=root)
    task = ledger.get_task(run.run_id, live, runs_root=root)
    assert task.touches == ["a/**", "z/**"]
    assert [a for a in task.amendments if "scope widened" in a] == [task.amendments[-1]]
    assert task.amendments[-1].endswith(": and z")
    assert len(ledger.list_mail(run.run_id, wid, runs_root=root)) == mails + 1
    assert seen("o:w")["result"] == {"amended": live, "widened": True}


@pytest.mark.medium
def test_a_replay_in_the_crash_window_acts_once_for_redirect_plan_amend_and_approve_result(env, monkeypatch):
    run = _run(env)
    orch = env.sched.issue_orchestrator_token(run.run_id)
    wid, _ = _spawn_started(env, run)
    pending = _task(env, run, "p")

    def crash(*args, **kwargs):  # the record after the call never lands, as a crash would leave it
        raise ledger.LedgerError("simulated crash before the request row was written")

    monkeypatch.setattr(ledger, "record_request", crash)
    calls = [
        ("redirect", {"worker_id": wid, "text": "plan B", "urgent": True}),
        ("plan_amend", {"task_id": pending.id, "note": "once"}),
        ("approve_result", {"worker_id": wid}),
    ]
    for tool, args in calls:
        first = _call(env, orch, tool, args, request_id=f"{tool}-1").json()["result"]
        assert "refused" not in first, (tool, first)
        env.sched.drain(5)
        again = _call(env, orch, tool, args, request_id=f"{tool}-1").json()["result"]
        assert again["replayed"] is True, (tool, again)
    assert len(env.ports.ports_for(wid)) == 2  # one relaunch, not two
    assert len([m for m in ledger.list_mail(run.run_id, wid, runs_root=env.root) if m.body == "plan B"]) == 1
    assert len(ledger.get_task(run.run_id, pending.id, runs_root=env.root).amendments) == 1
    approvals = [m for m in ledger.list_mail(run.run_id, wid, runs_root=env.root) if "approved your result" in m.body]
    assert len(approvals) == 1
