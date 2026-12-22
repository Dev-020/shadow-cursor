"""
Fake Pi CLI for automated tests. Mimics authentic `pi --mode rpc` JSONL protocol (pi 1.1.0).
Supports frontline tests (Where is the button? -> point) and middle-man tests
(streaming text deltas, tool calls, context usage tokens, error, retry, and abort cases).
"""

import json
import sys
import time
from typing import Any, Dict, List


def run_fake_pi():
    """Main loop for the fake Pi CLI: accepts prompts and streams an authentic sequence of events."""
    try:
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue

            ptype = payload.get("type")
            if ptype == "abort":
                sys.exit(0)
            elif ptype == "get_session_stats":
                print(json.dumps({
                    "type": "response",
                    "command": "get_session_stats",
                    "success": True,
                    "data": {"contextUsage": {"tokens": 150}}
                }), flush=True)
                continue
            elif ptype == "compact":
                print(json.dumps({"type": "response", "command": "compact", "success": True}), flush=True)
                continue
            elif ptype != "prompt":
                continue

            req_id = payload.get("id", "req-1")
            raw_msg = payload.get("message", "")
            prompt_text = raw_msg if isinstance(raw_msg, str) else str(raw_msg)
            images = payload.get("images") or []

            if "REJECT_PROMPT" in prompt_text:
                print(json.dumps({
                    "id": req_id,
                    "type": "response",
                    "command": "prompt",
                    "success": False,
                    "error": "Prompt rejected by Pi"
                }), flush=True)
                continue

            if "DISPOSITION_HANDLED" in prompt_text or "DISPOSITION_QUEUED" in prompt_text:
                disp = "handled" if "DISPOSITION_HANDLED" in prompt_text else "queued"
                print(json.dumps({
                    "id": req_id,
                    "type": "response",
                    "command": "prompt",
                    "success": True,
                    "data": {"disposition": disp}
                }), flush=True)
                continue

            # 1. response acknowledgement
            print(json.dumps({
                "id": req_id,
                "type": "response",
                "command": "prompt",
                "success": True,
                "data": {"disposition": "started"}
            }), flush=True)

            # 2. agent_start
            print(json.dumps({"type": "agent_start"}), flush=True)

            if "HANG" in prompt_text:
                continue

            # 3. turn_start
            print(json.dumps({"type": "turn_start"}), flush=True)

            # 4. system message start & end
            sys_msg = {
                "role": "system",
                "content": "",
                "sections": {"preamble": "fake_pi"},
                "timestamp": int(time.time() * 1000)
            }
            print(json.dumps({"type": "message_start", "message": sys_msg}), flush=True)
            print(json.dumps({"type": "message_end", "message": sys_msg}), flush=True)

            # 5. user message start & end
            user_content = [{"type": "text", "text": prompt_text}]
            for img in images:
                user_content.append({
                    "type": "image",
                    "data": img.get("data", ""),
                    "mimeType": img.get("mimeType", "image/jpeg")
                })
            user_msg = {
                "role": "user",
                "content": user_content,
                "timestamp": int(time.time() * 1000)
            }
            print(json.dumps({"type": "message_start", "message": user_msg}), flush=True)
            print(json.dumps({"type": "message_end", "message": user_msg}), flush=True)

            if "ABORT" in prompt_text:
                print(json.dumps({"type": "turn_end", "message": {"role": "assistant"}, "toolResults": []}), flush=True)
                print(json.dumps({"type": "agent_end", "messages": [], "willRetry": False}), flush=True)
                print(json.dumps({"type": "agent_settled", "aborted": True}), flush=True)
                continue

            if "RETRY_FAIL" in prompt_text:
                print(json.dumps({
                    "type": "message_start",
                    "message": {"role": "assistant", "content": [], "stopReason": "pending"}
                }), flush=True)
                print(json.dumps({
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "stopReason": "error",
                        "errorMessage": "transient failure",
                        "usage": {"input": 100, "output": 10, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 110, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
                    }
                }), flush=True)
                print(json.dumps({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 2, "delayMs": 5, "errorMessage": "transient failure"}), flush=True)
                print(json.dumps({"type": "auto_retry_end", "success": False, "attempt": 1, "finalError": "retry limit exceeded"}), flush=True)
                print(json.dumps({"type": "turn_end", "message": {"role": "assistant"}, "toolResults": []}), flush=True)
                print(json.dumps({"type": "agent_end", "messages": [], "willRetry": False}), flush=True)
                print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
                continue

            if "RETRY" in prompt_text:
                print(json.dumps({
                    "type": "message_start",
                    "message": {"role": "assistant", "content": [], "stopReason": "pending"}
                }), flush=True)
                print(json.dumps({
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "stopReason": "error",
                        "errorMessage": "529 overloaded",
                        "usage": {"input": 100, "output": 10, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 110, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
                    }
                }), flush=True)
                print(json.dumps({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 2, "delayMs": 5, "errorMessage": "529 overloaded"}), flush=True)
                print(json.dumps({"type": "auto_retry_end", "success": True, "attempt": 1}), flush=True)
                # Successful attempt
                retry_ans = "Retried and succeeded."
                print(json.dumps({"type": "message_start", "message": {"role": "assistant", "content": [], "stopReason": "pending"}}), flush=True)
                print(json.dumps({"type": "message_update", "usage": {"input": 120, "output": 15, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 135, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}, "assistantMessageEvent": {"type": "text_start", "contentIndex": 0}}), flush=True)
                print(json.dumps({"type": "message_update", "usage": {"input": 120, "output": 15, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 135, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}, "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": retry_ans}}), flush=True)
                print(json.dumps({"type": "message_update", "usage": {"input": 120, "output": 15, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 135, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}, "assistantMessageEvent": {"type": "text_end", "contentIndex": 0, "content": retry_ans}}), flush=True)
                print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": retry_ans}], "stopReason": "stop", "usage": {"input": 120, "output": 15, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 135, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}}}), flush=True)
                print(json.dumps({"type": "turn_end", "message": {"role": "assistant"}, "toolResults": []}), flush=True)
                print(json.dumps({"type": "agent_end", "messages": [], "willRetry": False}), flush=True)
                print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
                continue

            if "FAIL" in prompt_text or "ERROR" in prompt_text:
                print(json.dumps({
                    "type": "message_start",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "stopReason": "pending",
                        "timestamp": int(time.time() * 1000)
                    }
                }), flush=True)
                print(json.dumps({
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "stopReason": "error",
                        "errorMessage": "Pi execution failed: simulated error",
                        "usage": {"input": 100, "output": 10, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 110, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}},
                        "timestamp": int(time.time() * 1000)
                    }
                }), flush=True)
                print(json.dumps({"type": "turn_end", "message": {"role": "assistant"}, "toolResults": []}), flush=True)
                print(json.dumps({"type": "agent_end", "messages": [], "willRetry": False}), flush=True)
                print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
                continue

            # Usage
            if "USAGE:" in prompt_text:
                try:
                    parts = prompt_text.split("USAGE:")[1].splitlines()[0].strip().split(",")
                    inp = int(parts[0])
                    out = int(parts[1])
                    usage = {"input": inp, "output": out, "cacheRead": 0, "cacheWrite": 0, "totalTokens": inp + out, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
                except Exception:
                    usage = {"input": 1200, "output": 80, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 1280, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
            else:
                usage = {"input": 1200, "output": 80, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 1280, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}

            # Tool calling scenarios
            tools_to_call = []
            if "MULTI_TOOL" in prompt_text:
                tools_to_call = ["read_file", "look"]
            elif "TOOL_CALL:look" in prompt_text or "TOOL_LOOK" in prompt_text:
                tools_to_call = ["look"]
            elif "TOOL_CALL:read_file" in prompt_text or "TOOL_DENIED" in prompt_text or "read_file" in prompt_text:
                tools_to_call = ["read_file"]
            elif "TOOL_CALL:" in prompt_text:
                tname = prompt_text.split("TOOL_CALL:")[1].split()[0].strip()
                tools_to_call = [tname]

            if tools_to_call:
                # Assistant turn with tool calls
                for i, tname in enumerate(tools_to_call):
                    full_tool_name = f"mcp__shadow_cursor__{tname}"
                    call_id = f"call_{tname}_{i+1}"
                    print(json.dumps({
                        "type": "message_start",
                        "message": {"role": "assistant", "content": [], "stopReason": "pending"}
                    }), flush=True)
                    print(json.dumps({
                        "type": "message_update",
                        "usage": {"input": 500, "output": 20, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 520, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}},
                        "assistantMessageEvent": {
                            "type": "toolcall_start",
                            "contentIndex": 0,
                            "id": call_id,
                            "toolName": full_tool_name
                        }
                    }), flush=True)
                    print(json.dumps({
                        "type": "message_update",
                        "usage": {"input": 500, "output": 20, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 520, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}},
                        "assistantMessageEvent": {
                            "type": "toolcall_delta",
                            "contentIndex": 0,
                            "delta": "{}"
                        }
                    }), flush=True)
                    print(json.dumps({
                        "type": "message_update",
                        "usage": {"input": 500, "output": 20, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 520, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}},
                        "assistantMessageEvent": {
                            "type": "toolcall_end",
                            "contentIndex": 0,
                            "toolCall": {"type": "toolCall", "id": call_id, "name": full_tool_name, "arguments": {}}
                        }
                    }), flush=True)
                    print(json.dumps({
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "id": call_id, "name": full_tool_name, "arguments": {}}],
                            "stopReason": "toolUse",
                            "usage": {"input": 500, "output": 20, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 520, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
                        }
                    }), flush=True)

                    is_denial = "TOOL_DENIED" in prompt_text and tname == "read_file"
                    if is_denial:
                        res_content = [{"type": "text", "text": "Permission check failed: access denied to secret file"}]
                        is_error = True
                    else:
                        res_content = [{"type": "text", "text": f"{tname} result ok"}]
                        is_error = False

                    print(json.dumps({
                        "type": "tool_execution_start",
                        "toolCallId": call_id,
                        "toolName": full_tool_name,
                        "args": {}
                    }), flush=True)
                    time.sleep(0.002)
                    print(json.dumps({
                        "type": "tool_execution_end",
                        "toolCallId": call_id,
                        "toolName": full_tool_name,
                        "result": {"content": res_content},
                        "isError": is_error,
                        "durationMs": 5
                    }), flush=True)
                    print(json.dumps({
                        "type": "message_start",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": call_id,
                            "toolName": full_tool_name,
                            "content": res_content,
                            "isError": is_error
                        }
                    }), flush=True)
                    print(json.dumps({
                        "type": "message_end",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": call_id,
                            "toolName": full_tool_name,
                            "content": res_content,
                            "isError": is_error
                        }
                    }), flush=True)
                    print(json.dumps({
                        "type": "turn_end",
                        "message": {"role": "assistant"},
                        "toolResults": [{
                            "role": "toolResult",
                            "toolCallId": call_id,
                            "toolName": full_tool_name,
                            "content": res_content,
                            "isError": is_error
                        }]
                    }), flush=True)

                # Next turn for response
                print(json.dumps({"type": "turn_start"}), flush=True)

            # Determine answer
            if "Where is the button?" in prompt_text:
                answer = "The button is on the right. [POINT:100,100:Button]"
            elif "ANSWER:" in prompt_text:
                answer = prompt_text.split("ANSWER:")[1].splitlines()[0].strip()
            elif tools_to_call:
                answer = f"I executed {', '.join(tools_to_call)} and gathered the information."
            else:
                answer = "Hello from Pi middle-man."

            # Assistant response message
            print(json.dumps({
                "type": "message_start",
                "message": {
                    "role": "assistant",
                    "content": [],
                    "stopReason": "pending"
                }
            }), flush=True)
            print(json.dumps({
                "type": "message_update",
                "usage": usage,
                "assistantMessageEvent": {"type": "text_start", "contentIndex": 0}
            }), flush=True)
            for char in answer:
                print(json.dumps({
                    "type": "message_update",
                    "usage": usage,
                    "assistantMessageEvent": {
                        "type": "text_delta",
                        "contentIndex": 0,
                        "delta": char
                    }
                }), flush=True)
            print(json.dumps({
                "type": "message_update",
                "usage": usage,
                "assistantMessageEvent": {"type": "text_end", "contentIndex": 0, "content": answer}
            }), flush=True)
            print(json.dumps({
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": answer}],
                    "stopReason": "stop",
                    "usage": usage
                }
            }), flush=True)
            print(json.dumps({
                "type": "turn_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": answer}]},
                "toolResults": []
            }), flush=True)
            print(json.dumps({
                "type": "agent_end",
                "messages": [],
                "willRetry": False
            }), flush=True)
            print(json.dumps({
                "type": "agent_settled",
                "aborted": False
            }), flush=True)

    except Exception as e:
        print(json.dumps({"type": "response", "command": "prompt", "success": False, "error": str(e)}), flush=True)


if __name__ == "__main__":
    run_fake_pi()
