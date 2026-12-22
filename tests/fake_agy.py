"""
Stand-in for agy.exe speaking the stream-json protocol, for tests/test_agy_session.py.
Behaviour is chosen by the prompt text:
  "hang"   -> never answers (exercises the turn timeout)
  "fail"   -> result with status ERROR
  "exit"   -> process exits mid-turn
  "denyanswer" -> a denied command, then an answer anyway
  "deny"   -> a denied command and an empty reply, like headless agy without a grant
  anything else -> one tool step, one model call, then SUCCESS echoing the prompt
"""

import json
import os
import sys
import time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

time.sleep(0.2)  # startup delay: prompts written before init must still be answered
# Record the environment agy was started with, so tests can check the profile was applied
with open("fake_agy_env.json", "w", encoding="utf-8") as f:
    json.dump({k: os.environ.get(k) for k in ("USERPROFILE", "HOME", "TEMP", "TMP")}, f)
emit({"event": "init", "conversation_id": "fake-conv", "init": {"permission_mode": "request-review"}})

denied = []  # like agy: each kind of denial so far in the process, listed once, repeated with every result

for line in sys.stdin:
    message = json.loads(line)["message"]["content"].split("User question: ")[-1]
    if "hang" in message:
        continue
    if "exit" in message:
        sys.exit(3)
    if "deny" in message:
        emit({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE",
              "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "whoami"}}}})
        sys.stderr.write('jetski: no output produced - a tool required the "command" permission that headless mode '
                         "cannot prompt for, so it was auto-denied.\n")
        sys.stderr.flush()
        if {"action": "command", "display_name": "RunCommand"} not in denied:
            denied.append({"action": "command", "display_name": "RunCommand"})
        response = "I cannot run commands. [POINT:none]" if "denyanswer" in message else ""
        emit({"event": "result", "result": {"status": "SUCCESS", "response": response, "denied_actions": list(denied)}})
        continue
    if "fail" in message:
        emit({"event": "result", "result": {"status": "ERROR", "response": "", "error": "Agent execution terminated due to error."}})
        continue
    emit({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE",
          "tool_name": "view_file", "tool_info": {"parameters": {"AbsolutePath": "C:/x/screen-1.jpg"}}}})
    emit({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "DONE", "tool_name": "view_file"}})
    time.sleep(0.1)
    emit({"event": "step_update", "step_update": {"step_index": 2, "step_type": "agent_response", "state": "DONE",
          "text_delta": "ok", "duration_seconds": 0.1, "usage": {"input_tokens": 10}}})
    emit({"event": "result", "result": {"status": "SUCCESS", "response": f"echo: {message} [POINT:1,2:thing]"}})
