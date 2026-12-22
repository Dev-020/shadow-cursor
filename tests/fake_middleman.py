"""
Stand-in for the middle-man's Claude CLI (`claude -p --input-format stream-json --output-format
stream-json --include-partial-messages ...`), for tests/test_middleman_session.py and the host and
smoke tests. It accepts exactly the flags MiddlemanSession puts on the command line (#063 MM1
step 3) and refuses any other, the way the real CLI refuses an unknown option, and it checks their
values: `--tools` is exactly Read,Glob,Grep, `--permission-prompts` is none, and `--settings` names
a JSON object that exists when the process starts (the session writes it before spawning).

Behaviour is chosen by the text of the prompt (its text blocks):
  "READ_DENIED" -> a Read tool use, then a result whose `permission_denials` lists it
  "COMPACT"     -> a `compacting` status and a `compact_boundary`, then a normal answer
  "NOT_LOGGED_IN" -> a result with is_error and Claude's "Not logged in" text
  "EXIT"        -> the process exits mid-turn, without a result
  "HANG"        -> never answers
  "NO_DELTAS"   -> the whole `assistant` message with no `stream_event` deltas before it
  "TWO_MESSAGES" -> a streamed message that uses a tool, then a second streamed message
  "SPLIT"       -> one streamed message that arrives as two `assistant` events sharing its id (a
                   thinking block first, then the text)
  "NO_IDS"      -> streamed deltas with no `message_start`, then an `assistant` message with no id
  "NO_ITERATIONS" -> a normal answer whose usage has no `iterations`
  "MCP_TOOL"    -> a tool of the app (`mcp__shadow-cursor__list_files`) and a Read in one message, then a
                   result whose `permission_denials` lists the app's tool (#063 MM4, decision 17)
  "ECHO"        -> answers with the types of the content blocks and the text, streamed
  anything else -> a few `stream_event` text deltas, the whole `assistant` message, then a
                   `result` whose usage has `iterations`
A message with an image block answers "IMAGE_SEEN" (the block must be a base64 JPEG).

The usage numbers are fixed so tests can check the context size: the last entry of `iterations`
sums to 9,760 (5 + 200 + 9,500 + 55) while the totals in `usage` are larger (cumulative).
"""

import argparse
import json
import sys

TOOLS = "Read,Glob,Grep,WebSearch,WebFetch"
NORMAL_PARTS = ["Hello from ", "the middle-man, ", "in three parts."]
NORMAL_TEXT = "".join(NORMAL_PARTS)
LAST_ITERATION = {"input_tokens": 5, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 9500,
                  "output_tokens": 55}
TOTAL_USAGE = {"input_tokens": 12, "cache_creation_input_tokens": 400, "cache_read_input_tokens": 19000,
               "output_tokens": 110}


def parse_args(argv):
    p = argparse.ArgumentParser(prog="fake_middleman", add_help=False, allow_abbrev=False)
    p.add_argument("-p", "--print", action="store_true")
    p.add_argument("--input-format")
    p.add_argument("--output-format")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--restricted", action="store_true")
    p.add_argument("--tools")
    p.add_argument("--settings")
    p.add_argument("--permission-prompts", choices=["host", "none"])
    p.add_argument("--strict-mcp-config", action="store_true")
    p.add_argument("--disable-slash-commands", action="store_true")
    p.add_argument("--no-session-persistence", action="store_true")
    p.add_argument("--include-partial-messages", action="store_true")
    p.add_argument("--mcp-config")
    p.add_argument("--system-prompt")
    p.add_argument("--add-dir", action="append")
    return p.parse_args(argv)


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def stream_event(event):
    emit({"type": "stream_event", "event": event, "session_id": "fake", "parent_tool_use_id": None})


def stream_message(message_id, parts):
    """The stream_event lines of one text message: start, one block with the deltas, stop."""
    stream_event({"type": "message_start", "message": {"id": message_id, "role": "assistant", "content": []}})
    stream_event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    for part in parts:
        stream_event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": part}})
    stream_event({"type": "content_block_stop", "index": 0})
    stream_event({"type": "message_stop"})


def result(text, *, iterations=True, **extra):
    usage = dict(TOTAL_USAGE)
    if iterations:
        usage["iterations"] = [{"input_tokens": 1, "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 100, "output_tokens": 2}, dict(LAST_ITERATION)]
    emit({"type": "result", "subtype": "success", "is_error": False, "result": text,
          "duration_api_ms": 900, "usage": usage, **extra})


def check_args(args):
    if args.tools != TOOLS:
        sys.exit(f"fake_middleman: --tools must be {TOOLS}, got {args.tools!r}")
    if args.permission_prompts != "none":
        sys.exit("fake_middleman: --permission-prompts must be none")
    if not (args.restricted and args.strict_mcp_config and args.disable_slash_commands
            and args.no_session_persistence and args.include_partial_messages):
        sys.exit("fake_middleman: a guardrail flag is missing")
    if not args.system_prompt:
        sys.exit("fake_middleman: --system-prompt is missing")
    if args.settings is None:
        sys.exit("fake_middleman: --settings is missing")
    with open(args.settings, encoding="utf-8") as f:
        if not isinstance(json.load(f), dict):
            sys.exit("fake_middleman: --settings is not a JSON object")


args = parse_args(sys.argv[1:])
check_args(args)

for line in sys.stdin:
    content = json.loads(line)["message"]["content"]
    text = "".join(block.get("text", "") for block in content if block.get("type") == "text")
    images = [block for block in content if block.get("type") == "image"]

    emit({"type": "system", "subtype": "init", "model": args.model})

    if "EXIT" in text:
        sys.exit(3)

    if "HANG" in text:
        continue

    if "NOT_LOGGED_IN" in text:
        emit({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in \u00b7 Please run /login"})
        continue

    if images:
        source = images[0].get("source") or {}
        if source.get("type") != "base64" or source.get("media_type") != "image/jpeg" or not source.get("data"):
            sys.exit("fake_middleman: the image block isn't a base64 JPEG")
        stream_message("msg_img", ["IMAGE_", "SEEN"])
        emit({"type": "assistant", "message": {"id": "msg_img", "content": [{"type": "text", "text": "IMAGE_SEEN"}]}})
        result("IMAGE_SEEN")
        continue

    if "READ_DENIED" in text:
        path = "C:/outside/secret.txt"
        emit({"type": "assistant", "message": {"id": "msg_deny", "content": [
            {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"file_path": path}}]}})
        result("I can't read that file.", permission_denials=[
            {"tool_name": "Read", "tool_use_id": "tu-1", "tool_input": {"file_path": path}}])
        continue

    if "COMPACT" in text:
        emit({"type": "system", "subtype": "status", "status": "compacting"})
        emit({"type": "system", "subtype": "compact_boundary",
              "compact_metadata": {"trigger": "auto", "pre_tokens": 195223, "post_tokens": 50204,
                                   "duration_ms": 14338}})
        emit({"type": "system", "subtype": "status", "status": None})

    if "ECHO" in text:
        kinds = ",".join(block.get("type", "?") for block in content)
        answer = f"blocks={kinds}; text={text}"
        stream_message("msg_echo", [answer])
        emit({"type": "assistant", "message": {"id": "msg_echo", "content": [{"type": "text", "text": answer}]}})
        result(answer)
        continue

    if "MCP_TOOL" in text:
        emit({"type": "assistant", "message": {"id": "msg_mcp", "content": [
            {"type": "tool_use", "id": "tu-m1", "name": "mcp__shadow-cursor__list_files",
             "input": {"folder": "C:/work/repo"}},
            {"type": "tool_use", "id": "tu-m2", "name": "Read", "input": {"file_path": "C:/work/repo/a.txt"}}]}})
        result("Listed.", permission_denials=[
            {"tool_name": "mcp__shadow-cursor__list_files", "tool_use_id": "tu-m1",
             "tool_input": {"folder": "C:/outside"}}])
        continue

    if "NO_DELTAS" in text:
        emit({"type": "assistant", "message": {"id": "msg_nd", "content": [{"type": "text", "text": NORMAL_TEXT}]}})
        result(NORMAL_TEXT)
        continue

    if "TWO_MESSAGES" in text:
        stream_message("msg_a", ["Let me ", "look."])
        emit({"type": "assistant", "message": {"id": "msg_a", "content": [
            {"type": "text", "text": "Let me look."},
            {"type": "tool_use", "id": "tu-9", "name": "Read", "input": {"file_path": "C:/work/repo/a.txt"}}]}})
        stream_message("msg_b", ["It says ", "hello."])
        emit({"type": "assistant", "message": {"id": "msg_b", "content": [{"type": "text", "text": "It says hello."}]}})
        result("Let me look. It says hello.")
        continue

    if "NO_IDS" in text:
        for part in NORMAL_PARTS:
            stream_event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": part}})
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text": NORMAL_TEXT}]}})
        result(NORMAL_TEXT)
        continue

    if "SPLIT" in text:
        stream_message("msg_s", NORMAL_PARTS)
        emit({"type": "assistant", "message": {"id": "msg_s", "content": [
            {"type": "thinking", "thinking": "hm", "signature": "x"}]}})
        emit({"type": "assistant", "message": {"id": "msg_s", "content": [{"type": "text", "text": NORMAL_TEXT}]}})
        result(NORMAL_TEXT)
        continue

    stream_message("msg_main", NORMAL_PARTS)
    emit({"type": "assistant", "message": {"id": "msg_main", "content": [{"type": "text", "text": NORMAL_TEXT}]}})
    result(NORMAL_TEXT, iterations="NO_ITERATIONS" not in text)
