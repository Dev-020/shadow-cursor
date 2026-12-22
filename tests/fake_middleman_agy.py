"""
Stand-in for agy.exe as the middle-man's session runs it (#063 MM1 step 3), beside tests/fake_agy.py
(which a worker's and the frontline's tests use and which stays as it is): it accepts exactly
`--input-format stream-json --output-format stream-json --model <model>` and refuses any other
flag, and its answers carry what the middle-man's session reads: `text_delta`s, and token usage on
each `agent_response` step in state DONE.

Behaviour is chosen by the message text:
  "READ_DENIED" -> a read_file tool step that ends in ERROR with AGY's deny-rule message, then an answer
  "EXIT"        -> the process exits mid-turn
  "HANG"        -> never answers
  "MCP_LIST <folder>"            -> calls the app's list_files tool through the real MCP server named in
                                    its home's mcp_config.json (#063 MM5a), answers with what came back
  "MCP_SEARCH <folder>|<text>"   -> the same with search_files
  "TOOL_NAMES"  -> the tool steps of an MCP-using turn (#063 MM4, decision 17): AGY reading a tool's
                   description (a view_file under its home's .gemini/antigravity-cli/mcp), `call_mcp_tool`
                   for list_files, a view_file of an ordinary file, then `call_mcp_tool` for search_files
                   that ends in a denial whose ERROR step does not repeat the parameters
  "ECHO"        -> answers with the whole message it was sent (streamed as one delta)
  anything else -> two streamed deltas, a tool step, one more delta, then SUCCESS

The numbers are fixed so tests can check the context size: the last DONE `agent_response` step
sums to 11,040 (2,000 + 9,000 + 40), while `result.usage` is cumulative and far larger.
"""

import argparse
import json
import os
import subprocess
import sys

LAST_STEP_USAGE = {"input_tokens": 2000, "cache_read_tokens": 9000, "output_tokens": 40, "thinking_tokens": 5}
CUMULATIVE_USAGE = {"input_tokens": 99999, "cache_read_tokens": 99999, "output_tokens": 99999}
NORMAL_PARTS = ["Hello ", "from AGY, ", "done."]
NORMAL_TEXT = "".join(NORMAL_PARTS)


def parse_args(argv):
    p = argparse.ArgumentParser(prog="fake_middleman_agy", add_help=False, allow_abbrev=False)
    p.add_argument("--input-format")
    p.add_argument("--output-format")
    p.add_argument("--model")
    return p.parse_args(argv)


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def call_mcp_tool(tool, arguments):
    """What AGY does with an MCP server from its home's `.gemini/config/mcp_config.json`: starts it
    (its command, args and env as written there), initialises it, lists its tools and calls one, over
    stdio. Returns `(tool names, the call's result)`. The token is only ever in that server's env."""
    path = os.path.join(os.environ["USERPROFILE"], ".gemini", "config", "mcp_config.json")
    with open(path, encoding="utf-8") as handle:
        entry = json.load(handle)["mcpServers"]["shadow-cursor"]
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
    ]
    process = subprocess.run(
        [entry["command"], *entry["args"]], input="".join(json.dumps(r) + "\n" for r in requests),
        env=dict(os.environ, **entry["env"]), capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    replies = {r["id"]: r for r in map(json.loads, process.stdout.strip().splitlines()) if r.get("id") is not None}
    names = [t["name"] for t in replies[2]["result"]["tools"]]
    return names, replies[3]["result"]


def step(index, step_type, state, **fields):
    emit({"event": "step_update", "step_update": {"step_index": index, "step_type": step_type, "state": state, **fields}})


args = parse_args(sys.argv[1:])
if args.input_format != "stream-json" or args.output_format != "stream-json" or not args.model:
    sys.exit("fake_middleman_agy: the flags must be --input-format stream-json --output-format stream-json --model <m>")

emit({"event": "init", "conversation_id": "fake-conv", "init": {"permission_mode": "request-review"}})

for line in sys.stdin:
    message = json.loads(line)["message"]["content"]

    if "EXIT" in message:
        sys.exit(3)

    if "HANG" in message:
        continue

    if "MCP_LIST " in message or "MCP_SEARCH " in message or "MCP_FETCH " in message:
        if "MCP_LIST " in message:
            tool, arguments = "list_files", {"folder": message.split("MCP_LIST ", 1)[1].strip(), "depth": 2}
        elif "MCP_SEARCH " in message:
            folder, _, text = message.split("MCP_SEARCH ", 1)[1].partition("|")
            tool, arguments = "search_files", {"folder": folder.strip(), "text": text.strip()}
        else:
            tool, arguments = "fetch_url", {"url": message.split("MCP_FETCH ", 1)[1].strip()}
        step(1, "tool", "ACTIVE", tool_name=tool, tool_info={"parameters": arguments})
        names, result = call_mcp_tool(tool, arguments)
        step(1, "tool", "DONE", tool_name=tool)
        answer = json.dumps({"tools": names, "tool": tool, "is_error": result["isError"],
                             "text": result["content"][0]["text"]})
        step(2, "agent_response", "ACTIVE", text_delta=answer)
        step(2, "agent_response", "DONE", usage=dict(LAST_STEP_USAGE))
        emit({"event": "result", "result": {"status": "SUCCESS", "response": answer, "usage": dict(CUMULATIVE_USAGE)}})
        continue

    if "TOOL_NAMES" in message:
        schema = os.path.join(os.environ["USERPROFILE"], ".gemini", "antigravity-cli", "mcp", "shadow-cursor",
                              "list_files.json")
        step(1, "tool", "ACTIVE", tool_name="view_file", tool_info={"parameters": {"AbsolutePath": schema}})
        step(1, "tool", "DONE", tool_name="view_file")
        step(2, "tool", "ACTIVE", tool_name="call_mcp_tool", tool_info={"parameters": {
            "ServerName": "shadow-cursor", "ToolName": "list_files", "Arguments": {"folder": "C:/work/repo"}}})
        step(2, "tool", "DONE", tool_name="call_mcp_tool")
        step(3, "tool", "ACTIVE", tool_name="view_file", tool_info={"parameters": {"AbsolutePath": "C:/work/repo/notes.txt"}})
        step(3, "tool", "DONE", tool_name="view_file")
        step(4, "tool", "ACTIVE", tool_name="call_mcp_tool", tool_info={"parameters": {
            "ServerName": "shadow-cursor", "ToolName": "search_files", "Arguments": {"folder": "C:/outside"}}})
        step(4, "tool", "ERROR", tool_name="call_mcp_tool", tool_info={"error": {
            "message": "Permission denied for read_file(C:\\outside). Matches user-configured deny rule"}})
        step(5, "agent_response", "ACTIVE", text_delta="Done.")
        step(5, "agent_response", "DONE", usage=dict(LAST_STEP_USAGE))
        emit({"event": "result", "result": {"status": "SUCCESS", "response": "Done.", "usage": dict(CUMULATIVE_USAGE)}})
        continue

    if "ECHO" in message:
        step(1, "agent_response", "ACTIVE", text_delta=message)
        step(1, "agent_response", "DONE", usage=dict(LAST_STEP_USAGE))
        emit({"event": "result", "result": {"status": "SUCCESS", "response": message, "usage": dict(CUMULATIVE_USAGE)}})
        continue

    if "READ_DENIED" in message:
        step(1, "tool", "ACTIVE", tool_name="read_file", tool_info={"parameters": {"AbsolutePath": "C:/work/repo/.env"}})
        step(1, "tool", "ERROR", tool_name="read_file", tool_info={"error": {
            "message": "Permission denied for read_file(C:\\work\\repo\\.env). Matches user-configured deny rule"}})
        step(2, "agent_response", "ACTIVE", text_delta="I can't read that file.")
        step(2, "agent_response", "DONE", usage=dict(LAST_STEP_USAGE))
        emit({"event": "result", "result": {"status": "SUCCESS", "response": "I can't read that file.",
                                            "usage": dict(CUMULATIVE_USAGE)}})
        continue

    step(1, "agent_response", "ACTIVE", text_delta=NORMAL_PARTS[0])
    step(1, "agent_response", "ACTIVE", text_delta=NORMAL_PARTS[1])
    step(1, "agent_response", "DONE", usage={"input_tokens": 500, "cache_read_tokens": 300, "output_tokens": 10})
    step(2, "tool", "ACTIVE", tool_name="list_dir", tool_info={"parameters": {"DirectoryPath": "C:/work/repo"}})
    step(2, "tool", "DONE", tool_name="list_dir")
    step(3, "agent_response", "ACTIVE", text_delta=NORMAL_PARTS[2])
    step(3, "agent_response", "DONE", usage=dict(LAST_STEP_USAGE))
    emit({"event": "result", "result": {"status": "SUCCESS", "response": NORMAL_TEXT, "usage": dict(CUMULATIVE_USAGE)}})
