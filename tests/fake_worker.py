"""
Stand-in for a Claude-engine worker CLI (`claude -p --input-format stream-json
--output-format stream-json ...`, tools enabled), for tests/test_orchestration_worker.py and the
Phase 3 gate. Event shapes follow internal notes, same as
fake_claude.py, but the payload is a text-only task brief (no image) and the worker is expected
to use tools before answering. Behaviour is chosen by the brief text:
  "FAIL_TASK" -> a result with is_error
  "EXIT_TASK" -> the process exits mid-turn, without a result (#038 O4a: a lost process)
  "HANG_TASK" -> never answers (#038 O4a: the worker turn timeout)
  "DENY_TASK" -> one denied Bash call and one denied Write, listed in the result's
                 `permission_denials` (#038 O5b decision 7, note 21 §2)
  anything else -> one Bash tool_use, one Edit tool_use, then a successful result

It accepts WorkerSession's real Claude flags (#038 O5b decision 5), and the orchestrator
session's `--add-dir` (#038 O6), and refuses any other, the way the real CLI refuses an unknown
option. Given `--settings`, the file must exist and hold a JSON
object when the process starts: the session writes it before spawning.
"""

import argparse
import json
import sys


def parse_args(argv):
    p = argparse.ArgumentParser(prog="fake_worker", add_help=False)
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
    p.add_argument("--mcp-config")
    p.add_argument("--disable-slash-commands", action="store_true")
    p.add_argument("--no-session-persistence", action="store_true")
    p.add_argument("--max-turns", type=int)
    # #038 O6: the orchestrator's session adds one --add-dir per read root.
    p.add_argument("--add-dir", action="append")
    return p.parse_args(argv)


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


args = parse_args(sys.argv[1:])
if args.settings is not None:
    with open(args.settings, encoding="utf-8") as f:
        if not isinstance(json.load(f), dict):
            sys.exit("fake_worker: --settings is not a JSON object")

for line in sys.stdin:
    content = json.loads(line)["message"]["content"]
    brief = "".join(block.get("text", "") for block in content if block.get("type") == "text")

    emit({"type": "system", "subtype": "init", "model": "fake-worker"})

    if "EXIT_TASK" in brief:
        sys.exit(3)

    if "HANG_TASK" in brief:
        continue

    if "FAIL_TASK" in brief:
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "fake worker: task intentionally failed"})
        continue

    if "DENY_TASK" in brief:
        emit({"type": "assistant", "message": {"id": "m1", "content": [
            {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "curl http://example.invalid"}},
        ]}})
        emit({"type": "assistant", "message": {"id": "m2", "content": [
            {"type": "tool_use", "id": "tu-2", "name": "Write", "input": {"file_path": "C:/outside/x.txt"}},
        ]}})
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "I was not allowed to.",
              "permission_denials": [
                  {"tool_name": "Bash", "tool_use_id": "tu-1", "tool_input": {"command": "curl http://example.invalid"}},
                  {"tool_name": "Write", "tool_use_id": "tu-2", "tool_input": {"file_path": "C:/outside/x.txt"}},
              ]})
        continue

    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "npm run build"}},
    ]}})
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "src/render/frame.ts"}},
    ]}})
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Fixed the import and reran the build; it passes now."},
    ]}})
    emit({"type": "result", "subtype": "success", "is_error": False,
          "result": "Fixed the import and reran the build; it passes now.",
          "duration_api_ms": 2500, "usage": {"input_tokens": 400, "output_tokens": 120}})
