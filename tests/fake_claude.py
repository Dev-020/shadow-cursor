"""
Stand-in for `claude -p --input-format stream-json --output-format stream-json`, for
tests/test_claude_session.py. Event shapes follow internal notes.
Behaviour is chosen by the question text:
  "error"   -> result with is_error
  "notag"   -> answer without a [POINT] tag
  "slowend" -> assistant answer, then a 1.5 s gap before `result`
  "notloggedin" -> the result an unsigned CLAUDE_CONFIG_DIR produces
  anything else -> answer with a [POINT] tag, echoing the question and whether an image arrived
"""

import json
import os
import sys
import time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

# Record the environment claude was started with, so tests can check the profile was applied
with open("fake_claude_env.json", "w", encoding="utf-8") as f:
    json.dump({k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_DISABLE_CLAUDE_MDS")}, f)

for line in sys.stdin:
    content = json.loads(line)["message"]["content"]
    text = "".join(block.get("text", "") for block in content if block.get("type") == "text")
    question = text.split("User question: ")[-1]
    has_image = any(block.get("type") == "image" for block in content)
    emit({"type": "system", "subtype": "init", "model": "fake-sonnet"})

    if "notloggedin" in question:
        emit({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login"})
        continue

    if "error" in question:
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "API Error: overloaded"})
        continue

    answer = f"answer to {question} image={has_image}"
    if "notag" not in question:
        answer += " [POINT:10,20:thing]"
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
    emit({"type": "system", "subtype": "post_turn_summary"})
    if "slowend" in question:
        time.sleep(1.5)
    emit({"type": "result", "subtype": "success", "is_error": False, "result": answer,
          "duration_api_ms": 1500, "usage": {"input_tokens": 2, "output_tokens": 30}})
