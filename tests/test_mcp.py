"""
Test script for Shadow Cursor MCP Server.
Spawns src/mcp_server.py as a subprocess and exercises MCP JSON-RPC 2.0 stdio communication.
"""

import subprocess
import json
import sys
import time

def run_test():
    print("Launching src/mcp_server.py subprocess...")
    proc = subprocess.Popen(
        [sys.executable, "src/mcp_server.py"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8"
    )

    def send_recv(req: dict) -> dict:
        line = json.dumps(req) + "\n"
        proc.stdin.write(line)
        proc.stdin.flush()
        resp_line = proc.stdout.readline()
        if not resp_line:
            err = proc.stderr.read()
            raise RuntimeError(f"Server exited or returned empty stdout! stderr: {err}")
        return json.loads(resp_line.strip())

    try:
        # 1. Test initialize
        print("1. Testing 'initialize'...")
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "clientInfo": {"name": "test-client", "version": "1.0"}
            }
        }
        res1 = send_recv(init_req)
        assert res1.get("id") == 1, f"Expected id 1, got {res1}"
        assert "serverInfo" in res1.get("result", {}), f"Missing serverInfo: {res1}"
        print("   ✅ Initialize successful:", res1["result"]["serverInfo"])

        # 2. Test notifications/initialized
        print("2. Sending 'notifications/initialized'...")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        print("   ✅ Initialized notification sent.")

        # 3. Test tools/list
        print("3. Testing 'tools/list'...")
        tools_req = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list"
        }
        res2 = send_recv(tools_req)
        tools = res2.get("result", {}).get("tools", [])
        tool_names = [t["name"] for t in tools]
        print(f"   ✅ Tools declared ({len(tools)}):", tool_names)
        assert "point" in tool_names
        assert "caption" in tool_names
        assert "screenshot" in tool_names
        assert "place_markers" in tool_names
        assert "draw_shapes" in tool_names
        assert "clear" in tool_names
        assert "status" in tool_names

        # 4. Test tools/call: status
        print("4. Testing 'tools/call' -> status...")
        status_req = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "status",
                "arguments": {}
            }
        }
        res3 = send_recv(status_req)
        content = res3.get("result", {}).get("content", [{}])[0].get("text", "")
        print("   ✅ Status response:", content.replace("\n", " "))
        assert "online" in content

        # 5. Test tools/call: point
        print("5. Testing 'tools/call' -> point...")
        point_req = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "point",
                "arguments": {
                    "x": 600,
                    "y": 400,
                    "label": "MCP Server Verified!",
                    "duration": 2.5
                }
            }
        }
        res4 = send_recv(point_req)
        content4 = res4.get("result", {}).get("content", [{}])[0].get("text", "")
        print("   ✅ Point response:", content4.replace("\n", " "))
        assert "cursor_dispatched" in content4

        print("\n🎉 ALL MCP SERVER TESTS PASSED SUCCESSFULLY!")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except Exception:
            proc.kill()

if __name__ == "__main__":
    run_test()


# ---- middle-man mode (#063 MM5a step 3, decision 17) ----------------------------------------------------
#
# Pytest cases beside the script above. The server's HTTP layer is replaced by a fake `post`, or the
# script is run over stdio against a tiny local HTTP server on a free port (never 32123).

import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from src import mcp_server  # noqa: E402
from src.middleman import tools as mm_tools  # noqa: E402


class _FakeHttp:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, body, headers, timeout):
        self.calls.append(SimpleNamespace(url=url, body=json.loads(json.dumps(body)), headers=dict(headers), timeout=timeout))
        answer = self.answers.pop(0) if self.answers else (200, {"ok": True, "result": {}})
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _mm_env(engine="agy"):
    return {"token": "tok-mm", "role": "middleman", "bridge_url": "http://h:9/", "engine": engine}


@pytest.mark.usefixtures("orchestrator_on")
def test_the_listing_in_middleman_mode_is_the_catalogue_for_the_engine():
    agy = mcp_server.list_tools(_mm_env("agy"))
    assert [t["name"] for t in agy] == [
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert agy == mm_tools.mcp_tool_list("agy")
    assert [t["name"] for t in mcp_server.list_tools(_mm_env("claude"))] == [
        "look", "propose_elevation", "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert mcp_server.list_tools({**_mm_env(), "engine": None}) == []  # no engine: no tool
    overlay = {t["name"] for t in mcp_server.TOOLS_LIST}
    assert not overlay & {t["name"] for t in agy}  # never the overlay tools


def test_mcp_clear_tool_description_matches_decision_15():
    clear_tool = next(t for t in mcp_server.TOOLS_LIST if t["name"] == "clear")
    assert clear_tool["description"] == (
        "Removes the markers, highlights and captions this caller drew and stops the pointer's "
        "flight if this caller started it; does not change the pointer's thinking or approval state."
    )



def test_the_environment_of_a_middleman_session_is_read_like_any_agents():
    env = mcp_server.orchestration_env({"SC_AGENT_TOKEN": "tok", "SC_AGENT_ROLE": "middleman",
                                        "SC_BRIDGE_URL": "http://h:1", "SC_AGENT_ENGINE": "agy"})
    assert env == {"token": "tok", "role": "middleman", "bridge_url": "http://h:1", "engine": "agy"}


def test_a_middleman_call_posts_to_mm_call_with_the_token_and_no_request_id():
    http = _FakeHttp((200, {"ok": True, "result": {"entries": [], "hidden": False}}))
    result = mcp_server.mm_call("list_files", {"folder": "C:\\work\\repo", "depth": 2}, token="tok-mm",
                                bridge_url="http://h:9/", post=http)
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {"entries": [], "hidden": False}
    [call] = http.calls
    assert call.url == "http://h:9/mm/call"
    assert call.headers == {"Authorization": "Bearer tok-mm"}
    assert call.body == {"tool": "list_files", "args": {"folder": "C:\\work\\repo", "depth": 2}}
    assert call.timeout == 40  # the spec's 30 s plus 10, under the 160 cap


def test_call_tool_routes_the_middleman_role_to_mm_call_and_the_others_as_before(monkeypatch):
    seen = []
    monkeypatch.setattr(mcp_server, "mm_call", lambda *a, **k: seen.append(("mm", a, k)) or {"isError": False})
    monkeypatch.setattr(mcp_server, "orch_call", lambda *a, **k: seen.append(("orch", a, k)) or {"isError": False})
    mcp_server.call_tool(_mm_env(), "list_files", {"folder": "C:\\x\\y"})
    mcp_server.call_tool({"token": "t", "role": "worker", "bridge_url": "http://h"}, "tell", {})
    mcp_server.call_tool({"token": "t", "role": "orchestrator", "bridge_url": "http://h"}, "plan_list", {})
    assert [kind for kind, _, _ in seen] == ["mm", "orch", "orch"]
    assert seen[0][2] == {"token": "tok-mm", "bridge_url": "http://h:9/"}


def test_a_refusal_is_a_normal_result_the_model_reads():
    reason = "Not allowed: that path is outside the folders you may read."
    http = _FakeHttp((200, {"ok": True, "result": {"refused": reason}}))
    result = mcp_server.mm_call("list_files", {"folder": "C:\\x\\y"}, token="t", bridge_url="http://h", post=http)
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {"refused": reason}


@pytest.mark.parametrize("status,body,fragment", [
    (401, {"ok": False, "error": "unknown or expired token"}, "HTTP 401: unknown or expired token"),
    (403, {"ok": False, "error": "x is not a tool of this session's engine", "engine": "agy"}, "HTTP 403"),
    (404, {"ok": False, "error": "unknown tool 'x'"}, "HTTP 404: unknown tool"),
    (422, {"ok": False, "error": "depth must be at most 5", "field": "depth"}, "HTTP 422: depth must be at most 5 (field: depth)"),
    (503, {"ok": False, "error": "the middle-man's tools aren't running"}, "HTTP 503"),
    (500, {"ok": False, "error": "the list_files tool failed: RuntimeError"}, "HTTP 500: the list_files tool failed"),
])
def test_an_http_error_is_an_error_result_with_the_bridges_message_and_is_not_retried(status, body, fragment):
    http = _FakeHttp((status, body))
    sleeps = []
    result = mcp_server.mm_call("list_files", {"folder": "C:\\x\\y"}, token="tok-secret", bridge_url="http://h", post=http,
                                sleep=sleeps.append)
    assert result["isError"] is True and fragment in result["content"][0]["text"]
    assert len(http.calls) == 1 and sleeps == []
    assert "tok-secret" not in result["content"][0]["text"]


def test_a_504_is_reported_as_timed_out_with_no_request_id():
    http = _FakeHttp((504, {"ok": False, "error": "timed out"}))
    result = mcp_server.mm_call("search_files", {"folder": "C:\\x\\y", "text": "a"}, token="t", bridge_url="http://h", post=http)
    text = result["content"][0]["text"]
    assert result["isError"] is True and "timed out" in text and "request_id" not in text and "request id" not in text


def test_a_slow_bridge_is_a_timeout_result_without_a_retry():
    http = _FakeHttp(mcp_server.OrchTimeout("slow"))
    result = mcp_server.mm_call("list_files", {"folder": "C:\\x\\y"}, token="t", bridge_url="http://h", post=http)
    assert result["isError"] is True and "timed out" in result["content"][0]["text"] and len(http.calls) == 1


def test_a_refused_connection_is_retried_for_ten_seconds_then_reported():
    http = _FakeHttp(mcp_server.OrchConnectionError("refused"), mcp_server.OrchConnectionError("refused"),
                     (200, {"ok": True, "result": {"done": True}}))
    sleeps = []
    result = mcp_server.mm_call("list_files", {"folder": "C:\\x\\y"}, token="t", bridge_url="http://h", post=http,
                                sleep=sleeps.append, clock=lambda: 0.0)
    assert result["isError"] is False and len(http.calls) == 3
    assert sleeps == [mcp_server.ORCH_RETRY_INTERVAL_SEC] * 2

    http = _FakeHttp(*[mcp_server.OrchConnectionError("refused")] * 100)
    ticks = iter(range(0, 1000))
    result = mcp_server.mm_call("list_files", {"folder": "C:\\x\\y"}, token="tok-secret", bridge_url="http://h", post=http,
                                sleep=lambda s: None, clock=lambda: float(next(ticks)) * 3.0)
    assert result["isError"] is True and "Couldn't reach the Shadow Cursor app" in result["content"][0]["text"]
    assert 2 <= len(http.calls) <= 6 and "tok-secret" not in result["content"][0]["text"]


def test_an_unknown_tool_name_still_goes_to_the_bridge_to_be_refused_there():
    http = _FakeHttp((404, {"ok": False, "error": "unknown tool 'x'"}))
    result = mcp_server.mm_call("x", {}, token="t", bridge_url="http://h", post=http)
    assert http.calls[0].timeout == 40 and result["isError"] is True  # the default 30 s plus 10


def test_the_other_modes_are_untouched():
    assert mcp_server.list_tools(None) is mcp_server.TOOLS_LIST
    worker = mcp_server.list_tools({"token": "t", "role": "worker", "bridge_url": "http://h", "engine": "agy"})
    assert "list_files" not in {t["name"] for t in worker} and "report_done" in {t["name"] for t in worker}
    assert mcp_server.list_tools({"token": "t", "role": "admin", "bridge_url": "http://h"}) == []


def _serve(tmp_path, env_extra, lines):
    env = dict(os.environ, **env_extra)
    proc = subprocess.Popen(
        [sys.executable, str(_ROOT / "src" / "mcp_server.py")], cwd=str(tmp_path), env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    try:
        out, err = proc.communicate("".join(json.dumps(line) + "\n" for line in lines), timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    return [json.loads(line) for line in out.strip().splitlines()], err


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_the_script_in_middleman_mode_lists_its_tools_over_stdio(tmp_path):
    replies, err = _serve(tmp_path, {"SC_AGENT_TOKEN": "tok-script", "SC_AGENT_ROLE": "middleman",
                                     "SC_BRIDGE_URL": "http://127.0.0.1:1", "SC_AGENT_ENGINE": "agy"},
                          [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    assert [t["name"] for t in replies[0]["result"]["tools"]] == [
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    assert "tok-script" not in err


@pytest.mark.medium
def test_the_script_in_middleman_mode_imports_nothing_of_orchestration():
    """The script runs as `__main__` with a middle-man token and answers a listing; afterwards no
    `src.orchestration` module is loaded in that process."""
    code = "\n".join([
        "import sys, runpy, io, json",
        "sys.stdin = io.StringIO(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}) + chr(10))",
        "runpy.run_path('src/mcp_server.py', run_name='__main__')",
        "print(sorted(m for m in sys.modules if m.startswith('src.orchestration')))",
    ])
    env = dict(os.environ, SC_AGENT_TOKEN="tok", SC_AGENT_ROLE="middleman", SC_BRIDGE_URL="http://127.0.0.1:1",
               SC_AGENT_ENGINE="agy")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(_ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "[]"
    assert "list_files" in out.stdout


@pytest.mark.medium
def test_the_script_calls_a_tool_over_http_and_never_prints_the_token(tmp_path):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(length))))
            body = json.dumps({"ok": True, "result": {"entries": [{"path": "C:\\a\\b.txt"}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)  # a free port, never the bridge's
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        replies, err = _serve(tmp_path, {"SC_AGENT_TOKEN": "tok-script-2", "SC_AGENT_ROLE": "middleman",
                                         "SC_BRIDGE_URL": f"http://127.0.0.1:{server.server_address[1]}",
                                         "SC_AGENT_ENGINE": "agy"},
                              [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "list_files", "arguments": {"folder": "C:\\a"}}}])
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [("/mm/call", "Bearer tok-script-2", {"tool": "list_files", "args": {"folder": "C:\\a"}})]
    result = replies[0]["result"]
    assert result["isError"] is False and json.loads(result["content"][0]["text"])["entries"][0]["path"] == "C:\\a\\b.txt"
    assert "tok-script-2" not in err and "tok-script-2" not in json.dumps(replies)


# ---- the review's fix: the middle-man's result is sent as the form the cap is counted on (#063 MM5a fix round) -----


@pytest.mark.medium
def test_the_text_the_model_receives_is_at_most_the_file_tools_cap(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from src.middleman import files
    from src.middleman.access import build_read_access

    user = tmp_path / "users" / "dev"
    (user / "AppData" / "Local" / "ShadowCursor").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("HOME", str(user))
    root = Path(os.path.realpath(tmp_path)) / "work" / "big"
    root.mkdir(parents=True)
    for index in range(600):
        (root / f"file_number_{index:04d}.txt").write_text(f"needle here {index}\n", encoding="utf-8")
    access = build_read_access(NS(read_roots=(str(root),)), NS(target_repo=None))
    for tool, result in (("list_files", files.list_files(access, str(root))),
                         ("search_files", files.search_files(access, str(root), "needle", max_results=200))):
        assert result["truncated"] is True
        http = _FakeHttp((200, {"ok": True, "result": result}))
        reply = mcp_server.mm_call(tool, {}, token="t", bridge_url="http://h", post=http)
        text = reply["content"][0]["text"]
        assert reply["isError"] is False and len(text) <= files.RESULT_MAX_CHARS, (tool, len(text))
        assert json.loads(text) == result  # compact, and the same content


def test_only_the_middleman_path_changed_the_other_modes_still_send_indented_json():
    http = _FakeHttp((200, {"ok": True, "result": {"workers": [{"id": "w-1"}]}}))
    result = mcp_server.orch_call("list_workers", {}, token="t", bridge_url="http://h", post=http)
    assert result["content"][0]["text"] == json.dumps({"workers": [{"id": "w-1"}]}, indent=2, ensure_ascii=False)
    assert "\n  " in result["content"][0]["text"]
    mm = mcp_server.mm_call("list_files", {"folder": "C:/x/y"}, token="t", bridge_url="http://h",
                            post=_FakeHttp((200, {"ok": True, "result": {"entries": [{"path": "a"}]}})))
    assert mm["content"][0]["text"] == json.dumps({"entries": [{"path": "a"}]}, ensure_ascii=False)
    assert "\n" not in mm["content"][0]["text"]


# ---- MM5b: look tool support in MCP server ------------------------------------------------------------------------


def test_mm_call_look_with_image_base64_returns_image_and_text_blocks():
    http = _FakeHttp((200, {
        "ok": True,
        "result": {
            "image_base64": "aGVsbG8=",
            "mime_type": "image/jpeg",
            "width": 1280,
            "height": 720,
        },
    }))
    reply = mcp_server.mm_call("look", {}, token="t", bridge_url="http://h", post=http)
    assert reply["isError"] is False
    assert len(reply["content"]) == 2
    assert reply["content"][0] == {"type": "image", "data": "aGVsbG8=", "mimeType": "image/jpeg"}
    assert reply["content"][1] == {
        "type": "text",
        "text": "Screenshot of the monitor under the mouse, 1280×720 pixels. Point with pixel coordinates in this image.",
    }


def test_mm_call_look_with_path_returns_view_file_text_block():
    http = _FakeHttp((200, {
        "ok": True,
        "result": {
            "path": "C:\\work\\screens\\shot.jpg",
        },
    }))
    reply = mcp_server.mm_call("look", {}, token="t", bridge_url="http://h", post=http)
    assert reply["isError"] is False
    assert len(reply["content"]) == 1
    assert reply["content"][0] == {
        "type": "text",
        "text": "Screenshot saved. Open it with view_file: C:\\work\\screens\\shot.jpg",
    }


def test_mm_call_look_refused_keeps_single_compact_text_block():
    http = _FakeHttp((200, {
        "ok": True,
        "result": {
            "refused": "Camera is off.",
        },
    }))
    reply = mcp_server.mm_call("look", {}, token="t", bridge_url="http://h", post=http)
    assert reply["isError"] is False
    assert reply["content"] == [{
        "type": "text",
        "text": '{"refused": "Camera is off."}',
    }]



# ---- draw_shapes and the effects option (#082 P1) -------------------------------------------------------

def _tool(name):
    return next(t for t in mcp_server.TOOLS_LIST if t["name"] == name)


def test_draw_shapes_is_listed_with_a_one_of_schema_per_kind():
    tool = _tool("draw_shapes")
    schema = tool["inputSchema"]
    assert schema["required"] == ["shapes"]
    variants = schema["properties"]["shapes"]["items"]["oneOf"]
    assert [v["properties"]["kind"] for v in variants] == [{"const": "marker"}, {"const": "highlight"}, {"const": "note"},
                                                                  {"const": "line"}, {"const": "arrow"}, {"const": "path"},
                                                                  {"const": "ellipse"}, {"const": "mark"}, {"const": "spotlight"}]
    assert all("kind" in v["required"] for v in variants)
    for name in ("clear_existing", "duration", "effects"):
        assert name in schema["properties"]
    for word in ("marker", "highlight", "note", "line", "arrow", "path", "ellipse", "mark", "spotlight", "clear_existing", "duration"):
        assert word in tool["description"]


def test_draw_shapes_is_in_the_tool_list_a_client_gets():
    assert "draw_shapes" in [t["name"] for t in mcp_server.list_tools(None)]


def test_place_markers_no_longer_claims_pulsing_pins_and_takes_effects():
    tool = _tool("place_markers")
    assert "pulsing" not in tool["description"] and "persistent" not in tool["description"]
    assert 'effects: ["pulse"]' in tool["description"]
    assert "effects" in tool["inputSchema"]["properties"]


def test_effects_pass_through_to_the_bridge(monkeypatch):
    seen = []
    monkeypatch.setattr(mcp_server, "bridge_request", lambda endpoint, method="GET", payload=None: seen.append((endpoint, payload)) or {})
    mcp_server.handle_tool_call("place_markers", {"markers": [{"x": 1, "y": 2}], "effects": ["pulse", {"kind": "glow"}]})
    mcp_server.handle_tool_call("draw_shapes", {"shapes": [], "effects": ["fade"], "duration": 5, "clear_existing": False})
    mcp_server.handle_tool_call("draw_shapes", {"shapes": []})
    assert seen[0] == ("cursors", {"markers": [{"x": 1, "y": 2}], "clear_existing": True, "effects": ["pulse", {"kind": "glow"}]})
    assert seen[1] == ("shapes", {"shapes": [], "clear_existing": False, "duration": 5.0, "effects": ["fade"]})
    assert seen[2] == ("shapes", {"shapes": [], "clear_existing": True})


def test_the_schemas_state_the_bridges_limits():
    from src.bridge import ShapesPayload, MultiCursorPayload
    from src.config import MAX_EFFECTS, VISUAL_CONFIG
    assert _tool("draw_shapes")["inputSchema"]["properties"]["shapes"]["maxItems"] == VISUAL_CONFIG.max_items_per_command
    assert ShapesPayload.model_fields["shapes"].metadata[0].max_length == VISUAL_CONFIG.max_items_per_command
    for name, model in (("draw_shapes", ShapesPayload), ("place_markers", MultiCursorPayload)):
        stated = _tool(name)["inputSchema"]["properties"]["effects"]["maxItems"]
        assert stated == MAX_EFFECTS
        assert any(getattr(m, "max_length", None) == stated for m in model.model_fields["effects"].metadata)


def test_draw_shapes_stroke_schemas_match_the_bridge_and_are_forwarded(monkeypatch):
    from src.bridge import PathShape
    from src.config import VISUAL_CONFIG
    variants = {v["properties"]["kind"]["const"]: v for v in _tool("draw_shapes")["inputSchema"]["properties"]["shapes"]["items"]["oneOf"]}
    for kind in ("line", "arrow"):
        assert variants[kind]["required"] == ["kind", "from", "to"]
        assert variants[kind]["properties"]["heads"]["enum"] == ["none", "start", "end", "both"]
    assert variants["path"]["required"] == ["kind", "points"]
    stated = variants["path"]["properties"]["points"]
    assert stated["maxItems"] == VISUAL_CONFIG.max_points_per_path and stated["minItems"] == 2
    assert any(getattr(m, "max_length", None) == stated["maxItems"] for m in PathShape.model_fields["points"].metadata)
    assert all(v["properties"]["width"]["enum"] == ["thin", "normal", "thick"] for v in variants.values() if "width" in v["properties"])

    seen = []
    monkeypatch.setattr(mcp_server, "bridge_request", lambda endpoint, method="GET", payload=None: seen.append((endpoint, payload)) or {})
    strokes = [{"kind": "arrow", "from": [1, 2], "to": [3, 4]}, {"kind": "path", "points": [[0, 0], [5, 5]], "closed": False}]
    mcp_server.handle_tool_call("draw_shapes", {"shapes": strokes})
    assert seen == [("shapes", {"shapes": strokes, "clear_existing": True})]


def test_draw_shapes_new_kind_schemas_match_the_bridge_and_are_forwarded(monkeypatch):
    from src.bridge import EllipseShape, MarkShape, SpotlightShape
    variants = {v["properties"]["kind"]["const"]: v for v in _tool("draw_shapes")["inputSchema"]["properties"]["shapes"]["items"]["oneOf"]}
    assert variants["ellipse"]["required"] == ["kind", "x", "y", "rx"]
    assert variants["mark"]["required"] == ["kind", "x", "y", "w", "h"]
    assert variants["spotlight"]["required"] == ["kind", "x", "y"]
    assert variants["mark"]["properties"]["style"]["enum"] == ["underline", "strike"]
    assert variants["ellipse"]["properties"]["rx"]["maximum"] == 4000 and variants["ellipse"]["properties"]["ry"]["maximum"] == 4000
    assert variants["spotlight"]["properties"]["r"]["minimum"] == 16 and variants["spotlight"]["properties"]["r"]["maximum"] == 4000
    for model, kind in ((EllipseShape, "ellipse"), (MarkShape, "mark"), (SpotlightShape, "spotlight")):
        assert set(variants[kind]["properties"]) == set(model.model_fields)
    assert "label" not in variants["spotlight"]["properties"] and "color" not in variants["spotlight"]["properties"]

    seen = []
    monkeypatch.setattr(mcp_server, "bridge_request", lambda endpoint, method="GET", payload=None: seen.append((endpoint, payload)) or {})
    shapes = [{"kind": "ellipse", "x": 1, "y": 2, "rx": 30}, {"kind": "mark", "x": 1, "y": 2, "w": 30, "h": 9, "style": "strike"},
              {"kind": "spotlight", "x": 1, "y": 2, "r": 50}]
    mcp_server.handle_tool_call("draw_shapes", {"shapes": shapes})
    assert seen == [("shapes", {"shapes": shapes, "clear_existing": True})]


def test_initialize_reports_package_version(monkeypatch):
    import io
    import src
    monkeypatch.setattr(src, "__version__", "9.9.9")
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(req))
    monkeypatch.setattr(sys, "stdout", out)
    mcp_server.main()
    resp = json.loads(out.getvalue().strip())
    assert resp["result"]["serverInfo"]["version"] == "9.9.9"


@pytest.mark.medium
def test_mcp_server_started_by_path_from_outside_root_reports_version(tmp_path):
    import os
    import src
    script = os.path.abspath(mcp_server.__file__)
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
    proc = subprocess.run(
        [sys.executable, script],
        input=req,
        text=True,
        capture_output=True,
        cwd=str(tmp_path),
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    resp = json.loads(proc.stdout.strip())
    assert resp["result"]["serverInfo"]["version"] == src.__version__


@pytest.mark.parametrize(
    "bridge_url,expect_token",
    [
        ("http://127.0.0.1:32123", True),
        ("http://localhost:32123", True),
        ("http://[::1]:32123", True),
        ("http://evil.example:32123", False),
        ("https://192.168.1.50:32123", False),
        ("http://127.0.0.1.evil.example:32123", False),
        ("file:///etc/passwd", False),
    ],
)
def test_bridge_request_sends_token_only_to_loopback_urls(monkeypatch, capsys, bridge_url, expect_token):
    import urllib.request
    from src.config import BRIDGE_TOKEN_ENV, BRIDGE_TOKEN_HEADER

    secret = "secret-bridge-token-f10"
    monkeypatch.setenv(BRIDGE_TOKEN_ENV, secret)
    monkeypatch.setenv("SC_BRIDGE_URL", bridge_url)
    seen_headers = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"status": "online"}'

    # Reason for adapter: capture outgoing Request headers without opening a socket.
    def fake_urlopen(req, timeout=10):
        seen_headers.append({k.lower(): v for k, v in req.header_items()})
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    res = mcp_server.bridge_request("status", method="GET")
    assert res == {"status": "online"}
    assert len(seen_headers) == 1
    header_key = BRIDGE_TOKEN_HEADER.lower()
    if expect_token:
        assert seen_headers[0].get(header_key) == secret
    else:
        assert header_key not in seen_headers[0]
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_bridge_request_401_message_says_authentication_failed_without_token(monkeypatch, capsys):
    import io
    import urllib.error
    import urllib.request
    from src.config import BRIDGE_TOKEN_ENV

    secret = "secret-401-token-f10"
    monkeypatch.setenv(BRIDGE_TOKEN_ENV, secret)
    monkeypatch.setenv("SC_BRIDGE_URL", "http://127.0.0.1:32123")

    def fake_urlopen(req, timeout=10):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    res = mcp_server.bridge_request("status", method="GET")
    assert res["status"] == "error"
    assert res["http_status"] == 401
    assert "authentication failed" in res["message"].lower()
    assert secret not in res["message"]
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_mm_call_read_artifact_figure_returns_image_and_spec_text_with_figure_caption():
    spec = {"x": {"min": 0, "max": 5}, "functions": [{"expr": "sin(x)"}]}
    payload = {
        "artifact_id": "fig-123",
        "kind": "figure",
        "title": "Sine Plot",
        "version": 2,
        "spec": spec,
        "image_base64": "ZmFrZS1wbmc=",
        "mime_type": "image/png",
    }
    http = _FakeHttp((200, {"ok": True, "result": payload}))
    result = mcp_server.mm_call("read_artifact", {"artifact_id": "fig-123"}, token="t", bridge_url="http://h", post=http)
    assert result["isError"] is False
    content = result["content"]
    assert len(content) == 2
    assert content[0] == {"type": "image", "data": "ZmFrZS1wbmc=", "mimeType": "image/png"}
    text = content[1]["text"]
    assert text.startswith("Rendered figure 'Sine Plot' v2.\n")
    assert "Screenshot" not in text
    meta = json.loads(text.split("\n", 1)[1])
    assert meta == {
        "artifact_id": "fig-123",
        "kind": "figure",
        "title": "Sine Plot",
        "version": 2,
        "spec": spec,
    }


def test_mm_call_look_keeps_screenshot_caption():
    http = _FakeHttp((200, {"ok": True, "result": {
        "image_base64": "anBlZw==",
        "mime_type": "image/jpeg",
        "width": 1280,
        "height": 720,
    }}))
    result = mcp_server.mm_call("look", {}, token="t", bridge_url="http://h", post=http)
    assert result["isError"] is False
    assert result["content"][0] == {"type": "image", "data": "anBlZw==", "mimeType": "image/jpeg"}
    assert "Screenshot of the monitor under the mouse, 1280×720 pixels." in result["content"][1]["text"]


def test_mm_call_read_artifact_agy_figure_keeps_image_path_and_spec():
    payload = {
        "artifact_id": "fig-456",
        "kind": "figure",
        "title": "AGY Plot",
        "version": 1,
        "spec": {"x": {"min": 0, "max": 1}},
        "image_path": "C:\\tmp\\agy\\figure-s1.png",
        "note": "Rendered figure saved. Open it with view_file: C:\\tmp\\agy\\figure-s1.png",
    }
    http = _FakeHttp((200, {"ok": True, "result": payload}))
    result = mcp_server.mm_call("read_artifact", {"artifact_id": "fig-456"}, token="t", bridge_url="http://h", post=http)
    assert result["isError"] is False
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "text"
    assert json.loads(result["content"][0]["text"]) == payload
