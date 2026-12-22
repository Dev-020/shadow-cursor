"""
#063 MM5a step 2: `src/middleman/service.py`, the middle-man's own tool service (brief decisions
1, 2, 4, 7): one token per session, a call that is validated and run on the service's executor, a
refusal as a result with `on_refusal` called once, and no token anywhere it could leak.

Fake sessions only: a handful of temp files for the real file tools, plain callables for the rest.
The bridge's routes are in tests/test_bridge_middleman.py.
Run: python -m pytest tests/test_middleman_service.py
"""

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from src.config import ORCHESTRATION_CONFIG
from src.middleman import service as service_module
from src.middleman.access import ReadAccess, build_read_access
from src.middleman.files import Refused
from src.middleman.service import (
    DENIAL_DETAIL_CHARS,
    Forbidden,
    InvalidArguments,
    MiddlemanToolService,
    ToolServiceClosed,
    UnknownTool,
    Unauthorized,
)
from src.middleman.tools import TOOL_SPECS, ToolSpec, get_spec, tools_for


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


@pytest.fixture
def service():
    made = []

    def make(*args, **kwargs):
        svc = MiddlemanToolService(*args, **kwargs)
        made.append(svc)
        return svc

    yield make
    for svc in made:
        svc.shutdown()


def claude_tool(name="peek"):
    return ToolSpec(
        name=name, description="a tool for Claude", engines=("claude",),
        input_schema={"type": "object", "properties": {"x": {"type": "integer"}}, "required": [], "additionalProperties": False},
    )


# ---- tokens and sessions -----------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_session_on_agy_gets_a_token_and_two_sessions_get_different_ones(service, access):
    svc = service()
    first = svc.open_session("agy", access)
    second = svc.open_session("agy", access)
    assert isinstance(first, str) and isinstance(second, str)
    assert first != second
    assert len(first) >= 43 and all(ch.isalnum() or ch in "-_" for ch in first)  # token_urlsafe(32)


@pytest.mark.medium
def test_a_session_on_claude_gets_a_token_now_and_an_unknown_engine_gets_none(service, access):
    svc = service()
    claude_token = svc.open_session("claude", access)
    assert isinstance(claude_token, str)
    assert [spec.name for spec in svc.tools_for(claude_token)] == [
        "look", "propose_elevation", "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    for engine in (None, "", "gemini"):
        assert svc.open_session(engine, access) is None


@pytest.mark.medium
def test_the_catalogue_is_a_parameter_so_a_test_can_give_claude_a_tool(service, access):
    svc = service(specs=(*TOOL_SPECS, claude_tool()))
    token = svc.open_session("claude", access)
    assert isinstance(token, str)
    assert [spec.name for spec in svc.tools_for(token)] == [
        "look", "propose_elevation", "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure", "peek",
    ]
    assert [spec.name for spec in svc.tools_for(svc.open_session("agy", access))] == [
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert [spec.name for spec in svc.tools_for(svc.open_session("pi", access))] == [
        "list_files", "search_files", "fetch_url", "web_search", "read_file", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert service(specs=()).open_session("agy", access) is None


@pytest.mark.medium
def test_a_token_resolves_to_its_engines_tools_and_to_its_own_access(service, repo, access):
    svc = service()
    token = svc.open_session("agy", access)
    assert svc.tools_for(token) == tools_for("agy")
    other = ReadAccess()  # a second session reading nothing
    nothing = svc.open_session("agy", other)
    assert svc.call(token, "list_files", {"folder": str(repo)})["entries"]
    assert svc.call(nothing, "list_files", {"folder": str(repo)}) == {"refused": service_module.files.REASON_NOT_ALLOWED}


@pytest.mark.medium
@pytest.mark.parametrize("bad", [None, "", "nope", 5, b"x", ["a"], {"t": 1}])
def test_a_missing_or_unknown_token_is_refused(service, access, bad):
    svc = service()
    svc.open_session("agy", access)
    with pytest.raises(Unauthorized):
        svc.tools_for(bad)
    with pytest.raises(Unauthorized):
        svc.call(bad, "list_files", {"folder": "C:\\x\\y"})


@pytest.mark.medium
def test_a_closed_token_stops_resolving_and_the_other_sessions_go_on(service, access):
    svc = service()
    one = svc.open_session("agy", access)
    two = svc.open_session("agy", access)
    svc.close_session(one)
    with pytest.raises(Unauthorized):
        svc.tools_for(one)
    with pytest.raises(Unauthorized):
        svc.call(one, "list_files", {"folder": "C:\\x\\y"})
    assert svc.tools_for(two)


@pytest.mark.medium
def test_closing_twice_an_unknown_token_none_and_a_non_string_is_safe(service, access):
    svc = service()
    token = svc.open_session("agy", access)
    svc.close_session(token)
    svc.close_session(token)
    svc.close_session("never-issued")
    svc.close_session(None)
    svc.close_session(5)
    svc.close_session(b"bytes")
    assert repr(svc) == "MiddlemanToolService(0 session(s))"


@pytest.mark.medium
def test_after_shutdown_nothing_resolves_and_open_session_raises(service, access):
    svc = service()
    token = svc.open_session("agy", access)
    svc.shutdown()
    svc.shutdown()  # twice is safe
    with pytest.raises(Unauthorized):
        svc.tools_for(token)
    with pytest.raises(Unauthorized):
        svc.call(token, "list_files", {"folder": "C:\\x\\y"})
    for engine in ("agy", "claude", None):  # an engine with no tool raises too: the service is gone
        with pytest.raises(ToolServiceClosed):
            svc.open_session(engine, access)
    svc.close_session(token)  # still safe
    assert "shut down" in repr(svc)


@pytest.mark.medium
def test_after_shutdown_a_submitted_job_is_refused_as_an_unknown_token_and_runs_nothing(service, access):
    svc = service()
    svc.shutdown()
    ran = []
    future = svc.submit(lambda: ran.append(1))
    with pytest.raises(Unauthorized):
        future.result(timeout=2)
    future, _ = svc.start_call("x", "list_files", {})
    with pytest.raises(Unauthorized):
        future.result(timeout=2)
    assert ran == []


# ---- a call ---------------------------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_call_runs_the_file_tool_on_the_sessions_access(service, repo, access):
    svc = service()
    token = svc.open_session("agy", access)
    listing = svc.call(token, "list_files", {"folder": str(repo), "depth": 2})
    assert [Path(e["path"]).relative_to(repo).as_posix() for e in listing["entries"]] == ["src", "src/app.py"]
    assert listing["hidden"] is True  # .env is left out
    found = svc.call(token, "search_files", {"folder": str(repo), "text": "TODO"})
    assert found["matches"] == [{"path": str(repo / "src" / "app.py"), "line": 2, "text": "# TODO: fix"}]


@pytest.mark.medium
@pytest.mark.parametrize("tool,args,field", [
    ("list_files", {}, "folder"),
    ("list_files", {"folder": 5}, "folder"),
    ("list_files", {"folder": "C:\\x\\y", "depth": 9}, "depth"),
    ("list_files", {"folder": "C:\\x\\y", "extra": 1}, "extra"),
    ("search_files", {"folder": "C:\\x\\y"}, "text"),
    ("search_files", {"folder": "C:\\x\\y", "text": "a", "max_results": 0}, "max_results"),
])
def test_invalid_arguments_are_refused_with_the_field_before_any_handler_runs(service, access, tool, args, field):
    ran = []
    svc = service(handlers={tool: lambda a, b: ran.append(1)})
    token = svc.open_session("agy", access)
    with pytest.raises(InvalidArguments) as info:
        svc.call(token, tool, args)
    assert info.value.status == 422 and info.value.extra["field"] == field
    assert info.value.body()["field"] == field and info.value.body()["ok"] is False
    assert ran == []


@pytest.mark.medium
def test_an_argument_the_schema_cannot_judge_is_a_422_with_its_field_too(service, repo, access):
    svc = service()
    token = svc.open_session("agy", access)
    with pytest.raises(InvalidArguments) as info:
        svc.call(token, "search_files", {"folder": str(repo), "text": "x", "name": "src/*.py"})
    assert info.value.extra["field"] == "name"


@pytest.mark.medium
@pytest.mark.parametrize("tool", ["plan_add", "run_command", "", None, 5])
def test_an_unknown_tool_is_a_404(service, access, tool):
    svc = service()
    token = svc.open_session("agy", access)
    with pytest.raises(UnknownTool) as info:
        svc.call(token, tool, {})
    assert info.value.status == 404


@pytest.mark.medium
def test_look_tool_without_look_callable_returns_refusal_and_no_on_refusal(service, access):
    refusals = []
    svc = service()
    token = svc.open_session("claude", access, on_refusal=lambda tool, detail: refusals.append((tool, detail)))
    res = svc.call(token, "look", {})
    assert res == {"refused": "Screenshots aren't available in this session."}
    assert refusals == []


@pytest.mark.medium
def test_look_tool_calls_session_look_callable(service, access):
    refusals = []
    svc = service()
    token = svc.open_session(
        "claude",
        access,
        on_refusal=lambda tool, detail: refusals.append((tool, detail)),
        look=lambda: {"image_base64": "fakeb64", "mime_type": "image/jpeg", "width": 800, "height": 600},
    )
    res = svc.call(token, "look", {})
    assert res == {"image_base64": "fakeb64", "mime_type": "image/jpeg", "width": 800, "height": 600}
    assert refusals == []


@pytest.mark.medium
def test_look_tool_refusal_does_not_call_on_refusal(service, access):
    refusals = []
    svc = service()
    token = svc.open_session(
        "agy",
        access,
        on_refusal=lambda tool, detail: refusals.append((tool, detail)),
        look=lambda: {"refused": "Camera off"},
    )
    res = svc.call(token, "look", {})
    assert res == {"refused": "Camera off"}
    assert refusals == []


@pytest.mark.medium
def test_look_tool_can_be_overridden_by_custom_handler(service, access):
    svc = service(handlers={"look": lambda acc, args: {"custom": True}})
    token = svc.open_session("claude", access, look=lambda: {"look": False})
    assert svc.call(token, "look", {}) == {"custom": True}


@pytest.mark.medium
def test_propose_elevation_tool_without_elevate_callable_returns_refusal_and_no_on_refusal(service, access):
    refusals = []
    svc = service()
    token = svc.open_session("claude", access, on_refusal=lambda tool, detail: refusals.append((tool, detail)))
    res = svc.call(token, "propose_elevation", {"goal": "Fix bug"})
    assert res == {"refused": "Shadow Cursor's orchestrator isn't available. Tell the user it can't be handed over now."}
    assert refusals == []


@pytest.mark.medium
def test_propose_elevation_tool_calls_session_elevate_callable(service, access):
    refusals = []
    svc = service()
    token = svc.open_session(
        "claude",
        access,
        on_refusal=lambda tool, detail: refusals.append((tool, detail)),
        elevate=lambda args: {"proposed": True, "goal": args["goal"]},
    )
    res = svc.call(token, "propose_elevation", {"goal": "Fix bug"})
    assert res == {"proposed": True, "goal": "Fix bug"}
    assert refusals == []


@pytest.mark.medium
def test_propose_elevation_tool_refusal_does_not_call_on_refusal(service, access):
    refusals = []
    svc = service()
    token = svc.open_session(
        "agy",
        access,
        on_refusal=lambda tool, detail: refusals.append((tool, detail)),
        elevate=lambda args: {"refused": "No repo"},
    )
    res = svc.call(token, "propose_elevation", {"goal": "Fix bug"})
    assert res == {"refused": "No repo"}
    assert refusals == []


@pytest.mark.medium
def test_propose_elevation_tool_can_be_overridden_by_custom_handler(service, access):
    svc = service(handlers={"propose_elevation": lambda acc, args: {"custom": True}})
    token = svc.open_session("claude", access, elevate=lambda args: {"proposed": False})
    assert svc.call(token, "propose_elevation", {"goal": "Fix bug"}) == {"custom": True}


@pytest.mark.medium
def test_artifact_tool_without_artifacts_callable_returns_refusal_and_no_on_refusal(service, access):
    refusals = []
    svc = service()
    token = svc.open_session("claude", access, on_refusal=lambda tool, detail: refusals.append((tool, detail)))
    res = svc.call(token, "create_artifact", {"title": "Doc", "content": "# Hello"})
    assert res == {"refused": "Artifacts aren't available in this session."}
    assert refusals == []


@pytest.mark.medium
def test_artifact_tool_calls_session_artifacts_callable(service, access):
    refusals = []
    svc = service()
    token = svc.open_session(
        "claude",
        access,
        on_refusal=lambda tool, detail: refusals.append((tool, detail)),
        artifacts=lambda tool, args: {"tool": tool, "created": True},
    )
    res = svc.call(token, "create_artifact", {"title": "Doc", "content": "# Hello"})
    assert res == {"tool": "create_artifact", "created": True}
    assert refusals == []


@pytest.mark.medium
def test_artifact_tool_refusal_does_not_call_on_refusal(service, access):
    refusals = []
    svc = service()
    token = svc.open_session(
        "agy",
        access,
        on_refusal=lambda tool, detail: refusals.append((tool, detail)),
        artifacts=lambda tool, args: {"refused": "Cap exceeded"},
    )
    res = svc.call(token, "create_artifact", {"title": "Doc", "content": "# Hello"})
    assert res == {"refused": "Cap exceeded"}
    assert refusals == []


@pytest.mark.medium
def test_artifact_tool_can_be_overridden_by_custom_handler(service, access):
    svc = service(handlers={"create_artifact": lambda acc, args: {"custom": True}})
    token = svc.open_session("claude", access, artifacts=lambda tool, args: {"custom": False})
    assert svc.call(token, "create_artifact", {"title": "Doc", "content": "# Hello"}) == {"custom": True}


@pytest.mark.medium
def test_a_tool_the_callers_engine_does_not_have_is_a_403(service, access):
    svc = service(specs=(*TOOL_SPECS, claude_tool()))
    agy = svc.open_session("agy", access)
    claude = svc.open_session("claude", access)
    with pytest.raises(Forbidden) as info:
        svc.call(agy, "peek", {})
    assert info.value.status == 403 and info.value.extra["engine"] == "agy"
    with pytest.raises(Forbidden):
        svc.call(claude, "list_files", {"folder": "C:\\x\\y"})


@pytest.mark.medium
def test_a_handler_added_for_a_tool_is_called_with_the_access_and_the_checked_arguments(service, access):
    seen = []
    svc = service(specs=(*TOOL_SPECS, claude_tool()), handlers={"peek": lambda acc, args: seen.append((acc, args)) or {"ok": 1}})
    token = svc.open_session("claude", access)
    assert svc.call(token, "peek", {"x": 3}) == {"ok": 1}
    assert seen == [(access, {"x": 3})]


@pytest.mark.medium
def test_a_spec_with_no_handler_is_an_unknown_tool(service, access):
    svc = service(specs=(*TOOL_SPECS, claude_tool()))
    token = svc.open_session("claude", access)
    with pytest.raises(UnknownTool):
        svc.call(token, "peek", {})


@pytest.mark.medium
def test_a_handler_that_raises_propagates_for_the_route_to_make_a_500(service, access):
    svc = service(handlers={"list_files": lambda a, b: (_ for _ in ()).throw(RuntimeError("boom"))})
    token = svc.open_session("agy", access)
    with pytest.raises(RuntimeError, match="boom"):
        svc.call(token, "list_files", {"folder": "C:\\x\\y"})
    future, _ = svc.start_call(token, "list_files", {"folder": "C:\\x\\y"})
    with pytest.raises(RuntimeError):
        future.result(timeout=5)


@pytest.mark.medium
def test_request_id_is_accepted_and_ignored(service, access):
    runs = []
    svc = service(handlers={"list_files": lambda a, b: runs.append(1) or {"n": len(runs)}})
    token = svc.open_session("agy", access)
    for request_id in ("r-1", "r-1", None, 5, "", ["x"]):
        svc.call(token, "list_files", {"folder": "C:\\x\\y"}, request_id)
    assert len(runs) == 6  # no replay: the same id ran again
    future, _ = svc.start_call(token, "list_files", {"folder": "C:\\x\\y"}, "r-1")
    assert future.result(timeout=5) == {"n": 7}
    with pytest.raises(InvalidArguments):  # and it is no argument of a tool
        svc.call(token, "list_files", {"folder": "C:\\x\\y", "request_id": "r-1"})


# ---- a refusal ----------------------------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_refused_path_is_a_result_with_the_reason_and_nothing_else(service, repo, access):
    svc = service()
    token = svc.open_session("agy", access)
    for folder in (str(repo / ".env"), str(repo / "nothing-here" / ".env"), str(repo.parent), "relative\\path"):
        result = svc.call(token, "list_files", {"folder": folder})
        assert list(result) == ["refused"]
        assert isinstance(result["refused"], str) and result["refused"]
        assert folder not in result["refused"]
    existing = svc.call(token, "list_files", {"folder": str(repo / ".env")})
    missing = svc.call(token, "list_files", {"folder": str(repo / ".env.local")})
    assert existing == missing  # no hint whether it exists


@pytest.mark.medium
def test_on_refusal_is_called_once_per_refused_call_with_the_tool_and_the_path_asked_for(service, repo, access):
    told = []
    svc = service()
    token = svc.open_session("agy", access, on_refusal=lambda tool, detail: told.append((tool, detail)))
    svc.call(token, "list_files", {"folder": str(repo / ".env")})
    assert told == [("list_files", str(repo / ".env")[:DENIAL_DETAIL_CHARS])]
    svc.call(token, "search_files", {"folder": str(repo.parent), "text": "x"})
    assert told[1] == ("search_files", str(repo.parent)[:DENIAL_DETAIL_CHARS])
    svc.call(token, "list_files", {"folder": str(repo)})  # served: no refusal
    assert len(told) == 2
    res = svc.call(token, "fetch_url", {"url": "http://127.0.0.1:32123/"})
    assert list(res) == ["refused"] and res["refused"]
    assert told[2] == ("fetch_url", "http://127.0.0.1:32123/")


@pytest.mark.medium
def test_the_detail_is_stripped_and_cut_to_the_denial_length(service, access):
    told = []
    long = "C:\\" + "d" * 300
    svc = service(handlers={"list_files": lambda a, b: (_ for _ in ()).throw(Refused("no", "  " + long + "  "))})
    token = svc.open_session("agy", access, on_refusal=lambda tool, detail: told.append(detail))
    assert svc.call(token, "list_files", {"folder": "C:\\x\\y"}) == {"refused": "no"}
    assert told == [long[:DENIAL_DETAIL_CHARS]] and len(told[0]) == 120


@pytest.mark.medium
def test_a_refusal_with_no_path_has_an_empty_detail(service, access):
    told = []
    svc = service(handlers={"list_files": lambda a, b: (_ for _ in ()).throw(Refused("no"))})
    token = svc.open_session("agy", access, on_refusal=lambda tool, detail: told.append(detail))
    svc.call(token, "list_files", {"folder": "C:\\x\\y"})
    assert told == [""]


@pytest.mark.medium
def test_a_session_with_no_listener_still_gets_the_refusal_result(service, repo, access):
    svc = service()
    token = svc.open_session("agy", access)
    assert "refused" in svc.call(token, "list_files", {"folder": str(repo / ".env")})


@pytest.mark.medium
def test_an_on_refusal_that_raises_neither_fails_the_call_nor_leaks(service, repo, access, caplog):
    def broken(tool, detail):
        raise ValueError("listener bug " + detail)

    svc = service()
    token = svc.open_session("agy", access, on_refusal=broken)
    with caplog.at_level(logging.DEBUG):
        result = svc.call(token, "list_files", {"folder": str(repo / ".env")})
    assert list(result) == ["refused"]
    assert token not in caplog.text and token not in json.dumps(result)
    assert any("ValueError" in record.getMessage() for record in caplog.records)
    assert "listener bug" not in caplog.text  # the type only


@pytest.mark.medium
def test_on_refusal_is_called_outside_the_services_lock(service, repo, access):
    svc = service()
    inside = []

    def listener(tool, detail):
        # the service's own entry points take the lock: from the callback they must not deadlock
        svc.close_session("nothing")
        inside.append(repr(svc))

    token = svc.open_session("agy", access, on_refusal=listener)
    svc.call(token, "list_files", {"folder": str(repo / ".env")})
    assert inside == ["MiddlemanToolService(1 session(s))"]


# ---- the executor and the wait --------------------------------------------------------------------------------


@pytest.mark.medium
def test_start_call_runs_on_the_services_own_threads_and_gives_the_wait(service, repo, access):
    svc = service()
    token = svc.open_session("agy", access)
    names = []
    svc2 = service(handlers={"list_files": lambda a, b: names.append(threading.current_thread().name) or {}})
    token2 = svc2.open_session("agy", access)
    future, wait = svc2.start_call(token2, "list_files", {"folder": str(repo)})
    assert future.result(timeout=5) == {}
    assert names and names[0].startswith("mm-tools") and names[0] != threading.current_thread().name
    assert wait == 35.0  # the spec's 30 s plus the 5 s margin
    future, wait = svc.start_call(token, "nothing-like-it", {})
    assert wait == 150.0  # no spec: the hard cap
    with pytest.raises(UnknownTool):
        future.result(timeout=5)


def test_the_wait_follows_the_orchestration_services_rule(service):
    from src.orchestration.mcp_tools import ToolService

    shape = SimpleNamespace(config=ORCHESTRATION_CONFIG)
    svc = service()
    long = ToolSpec(name="long", description="d", engines=("agy",), input_schema={}, timeout_sec=400)
    short = ToolSpec(name="short", description="d", engines=("agy",), input_schema={}, timeout_sec=2)
    for spec in (get_spec("list_files"), get_spec("search_files"), long, short, None):
        assert svc.wait_sec(spec) == ToolService.wait_sec(shape, spec), spec
    assert service_module.TOOL_CALL_HARD_CAP_SEC == ORCHESTRATION_CONFIG.tool_call_hard_cap_sec
    assert service(hard_cap_sec=8).wait_sec(get_spec("list_files")) == 8.0


@pytest.mark.medium
def test_four_calls_run_at_once_and_a_fifth_waits(service, access):
    svc = service()
    started = threading.Semaphore(0)
    release = threading.Event()

    def handler(acc, args):
        started.release()
        release.wait(10)
        return {}

    svc._handlers["list_files"] = handler
    token = svc.open_session("agy", access)
    futures = [svc.start_call(token, "list_files", {"folder": "C:\\x\\y"})[0] for _ in range(5)]
    for _ in range(4):
        assert started.acquire(timeout=5)
    assert not started.acquire(timeout=0.3)  # the fifth is queued behind the four threads
    release.set()
    for future in futures:
        assert future.result(timeout=5) == {}
    assert service_module.MAX_THREADS == 4


@pytest.mark.medium
def test_a_call_running_when_its_session_closes_finishes_and_new_calls_are_refused(service, access):
    svc = service()
    inside = threading.Event()
    release = threading.Event()
    told = []

    def handler(acc, args):
        inside.set()
        release.wait(10)
        raise Refused("late refusal", "C:\\late\\path")

    svc._handlers["list_files"] = handler
    token = svc.open_session("agy", access, on_refusal=lambda tool, detail: told.append(detail))
    future, _ = svc.start_call(token, "list_files", {"folder": "C:\\x\\y"})
    assert inside.wait(5)
    svc.close_session(token)
    with pytest.raises(Unauthorized):
        svc.call(token, "list_files", {"folder": "C:\\x\\y"})  # a new call: refused
    release.set()
    assert future.result(timeout=5) == {"refused": "late refusal"}  # the running call finishes
    assert told == []  # and tells a session that has ended nothing


@pytest.mark.medium
def test_a_call_running_at_shutdown_is_not_waited_for(service, access):
    svc = service()
    inside = threading.Event()
    release = threading.Event()
    svc._handlers["list_files"] = lambda a, b: (inside.set(), release.wait(10), {"done": 1})[2]
    token = svc.open_session("agy", access)
    future, _ = svc.start_call(token, "list_files", {"folder": "C:\\x\\y"})
    assert inside.wait(5)
    svc.shutdown()  # returns at once
    release.set()
    assert future.result(timeout=5) == {"done": 1}


# ---- no token anywhere it could leak ---------------------------------------------------------------------------------


@pytest.mark.medium
def test_no_token_is_in_a_repr_an_exception_a_log_record_or_a_result(service, repo, access, caplog):
    svc = service(handlers={"search_files": lambda a, b: (_ for _ in ()).throw(RuntimeError("handler bug"))})
    token = svc.open_session("agy", access, on_refusal=lambda tool, detail: None)
    other = svc.open_session("agy", access)
    texts = [repr(svc), str(svc)]
    session = svc._sessions[token]
    texts += [repr(session), str(session)]
    results = []
    with caplog.at_level(logging.DEBUG):
        results.append(svc.call(token, "list_files", {"folder": str(repo / ".env")}))
        results.append(svc.call(token, "list_files", {"folder": str(repo)}))
        for tool, args in (("nope", {}), ("list_files", {}), ("search_files", {"folder": str(repo), "text": "x"})):
            with pytest.raises(Exception) as info:
                svc.call(token, tool, args)
            texts += [repr(info.value), str(info.value), repr(getattr(info.value, "extra", ""))]
            if hasattr(info.value, "body"):
                results.append(info.value.body())
        svc.close_session(token)
        with pytest.raises(Unauthorized) as info:
            svc.call(token, "list_files", {"folder": str(repo)})
        texts += [repr(info.value), str(info.value)]
        with pytest.raises(Unauthorized) as info:
            svc.tools_for("another-token-value")
        texts += [str(info.value)]
    texts += [caplog.text, json.dumps(results)]
    for text in texts:
        assert token not in text and other not in text and "another-token-value" not in text
    assert "another-token-value" not in repr(info.value)


# ---- what the module imports -----------------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_service_imports_nothing_of_orchestration_or_qt():
    code = "; ".join([
        "import sys",
        "before = set(sys.modules)",
        "import src.middleman.service",
        "new = sorted(m for m in set(sys.modules) - before if m == 'src' or m.startswith('src.'))",
        "print(new, any(m.startswith('PyQt') for m in sys.modules))",
    ])
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ("['src', 'src.middleman', 'src.middleman.access', 'src.middleman.files', "
                                  "'src.middleman.service', 'src.middleman.tools'] False")


def test_the_denial_length_is_the_one_the_session_cuts_to():
    from src.orchestration import worker

    assert service_module.DENIAL_DETAIL_CHARS == worker.DENIAL_DETAIL_CHARS == 120
