"""
Stand-in for `hermes chat -q ... --format stream-json`, for tests/test_hermes_session.py.
Follows the NDJSON format emitted by `hermes_cli/stream_json.py`.
"""

import sys
import json
import time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

if len(sys.argv) <= 1 or sys.argv[1] != "chat":
    # Emulate the crash if invoked bare
    sys.stderr.write("prompt_toolkit.output.win32.NoConsoleScreenBufferError: bare invocation\n")
    sys.exit(1)

args = sys.argv[2:]
query = ""
has_image = "--image" in args
session_id = "session_auto_123"

for i, arg in enumerate(args):
    if arg == "-q" and i + 1 < len(args):
        query = args[i + 1]
    elif arg == "--resume" and i + 1 < len(args):
        session_id = args[i + 1]

if "User question: " in query:
    question = query.split("User question: ")[-1]
else:
    question = query

emit({"type": "system", "subtype": "init", "model": "fake-nemotron", "session_id": session_id})

if "error" in question:
    emit({"type": "result", "exit_code": 1, "error": "API Error: overloaded", "text": "Failed", "session_id": session_id})
    sys.exit(1)

if "hang" in question:
    time.sleep(10)
    sys.exit(0)

answer = f"answer to {question} session={session_id} image={has_image} [POINT:10,20:target]"
emit({"type": "text", "text": answer})
emit({"type": "result", "exit_code": 0, "text": answer, "tokens": {"total": 42}, "duration_ms": 50, "session_id": session_id})
sys.exit(0)
