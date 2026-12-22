"""
The middle-man's session (#063 MM1 step 3): one resident CLI process on Claude or AGY that answers
the user's longer questions, reads files in the folders it was granted and has no shell.

`MiddlemanSession` shares the engine code of a worker's and the orchestrator's session through
`worker.AgentSession` (the process, the queue and the watchdog from `BaseCliSession`, both engines'
stream handling, denials, the explicit-stop semantics). What differs:

- **It has no run.** It is built with `run=None`, and nothing it does reaches a run or the ledger:
  `run` raises if read, and every reporting hook that would write to the ledger (`_event`,
  `_telemetry`, `_report_started`, `_report_tool_use`, `_report_denial`, `_report_finished`,
  `_report_not_logged_in`) goes to `MiddlemanEvents` or does nothing. It never restarts by itself
  (`auto_restart` is False): an exit, a timeout or a cancel ends it and is reported through
  `on_process_exit`, and the host starts a new session on the next prompt.
- **Its tools are Read, Glob and Grep** (Claude), or AGY's read grants, confined by the profiles in
  `engine_profiles.prepare_middleman_*_profile` from a `ReadAccess` (src/middleman/access.py).
  Nothing in the command line can change that: `_start_check` refuses a start whose `--tools` isn't
  exactly `MIDDLEMAN_CLAUDE_TOOLS`.
- **Tools of the app** (#063 MM5a): with an `agent_token` (the host's tool service issues one per
  session) the session gets Shadow Cursor's MCP server in the `middleman` role. Claude: `--mcp-config` names
  `<profile>/mcp.json`, which `_start_check` requires to appear at most once and to be this instance's own file;
  AGY reads its home's `mcp_config.json`, and its first turn names the tools. The token goes into that
  config only: never the command line, the environment, the stream file, a log line or a repr.
- **Streamed text** reaches `MiddlemanEvents.on_text` once. On Claude, with
  `--include-partial-messages`, the text arrives as `stream_event` deltas and the whole `assistant`
  message that follows is not forwarded again; an `assistant` text with no deltas before it is
  forwarded whole. On AGY it is each `agent_response` step's `text_delta`.
- **Tool names** (#063 MM4): a tool of the app is reported by its own name (`list_files`), in
  `on_tool_call` and in a denial: on Claude without the `mcp__shadow-cursor__` prefix, on AGY from the
  `call_mcp_tool` step's `tool_info.parameters.ToolName`. AGY's `view_file` of a tool description in its
  own home is the engine's business and isn't reported. AGY's first turn also names the session's roots.
- **The context size** after each turn goes to `on_context`: Claude's last `usage.iterations`
  entry (else the `usage` totals); AGY's last `agent_response` step in state DONE (never
  `result.usage`, which is cumulative). Acting on it is MM6.
- **The raw stream:** every stdout line is appended to `<streams_dir>/<session id>.jsonl` after one
  header line, for the live check.

Imports PyQt6 through `cli_session`, like the orchestration sessions do.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from src.cli_session import EngineSignals, log
from src.transcript import log_once
from src.config import BRIDGE_CONFIG, ENGINE_CONFIG, MIDDLEMAN_CONFIG, EngineConfig, MiddlemanConfig, with_ollama_hint
from src.engine_profiles import (
    AGENT_MCP_SERVER_NAME,
    AGENTS_LOGIN_COMMAND,
    MIDDLEMAN_DEFAULT_INSTANCE,
    claude_middleman_mcp_config_path,
    claude_middleman_settings_path,
    middleman_profile_dir,
    prepare_middleman_agy_profile,
    prepare_middleman_claude_profile,
)
from src.middleman.access import ReadAccess
from src.middleman.engine_adapters import (
    MIDDLEMAN_CLAUDE_TOOLS,
    MIDDLEMAN_ENGINES,
    agy_context_tokens,
    claude_context_tokens,
    get_adapter,
)
from src.middleman.instructions import (
    MIDDLEMAN_AGY_TOOLS_PARAGRAPH,
    MIDDLEMAN_INSTRUCTIONS_V0,
    agy_roots_line,
    middleman_instructions,
    middleman_pointing_paragraph,
)
from src.middleman.tools import tool_names
from src.orchestration.ports import WorkerEvents
from src.orchestration.worker import AGENT_ENGINES, DENIAL_DETAIL_CHARS, AgentSession, SessionStartError
from src.pointing import build_claude_turn_content

MIDDLEMAN_AGENT_LABEL = "middleman"

# How the engines name a tool of the app (#063 MM4, decision 17). Claude: `mcp__shadow-cursor__<name>`.
# AGY: a `call_mcp_tool` step with the real name in `tool_info.parameters.ToolName`. The session
# reports the real name (`list_files`), in `on_tool_call` and in a denial.
_CLAUDE_MCP_PREFIX = f"mcp__{AGENT_MCP_SERVER_NAME}__"
_AGY_MCP_WRAPPER = "call_mcp_tool"
# Where AGY keeps the app's tool descriptions inside its own home (see engine_profiles.agy_mcp_schema_grant):
# a `view_file` there is the engine reading a description before it calls the tool, not a tool of its own.
_AGY_SCHEMA_PARTS = (".gemini", "antigravity-cli", "mcp")


def real_tool_name(name: Any) -> str:
    """`name` without MCP prefix (e.g. `mcp__shadow-cursor__` or `mcp__shadow_cursor__`)."""
    text = name if isinstance(name, str) else ""
    if text.startswith(_CLAUDE_MCP_PREFIX) and len(text) > len(_CLAUDE_MCP_PREFIX):
        return text[len(_CLAUDE_MCP_PREFIX):]
    alt_prefix = f"mcp__{AGENT_MCP_SERVER_NAME.replace('-', '_')}__"
    if text.startswith(alt_prefix) and len(text) > len(alt_prefix):
        return text[len(alt_prefix):]
    return text


class ThinkingTagFilter:
    """Filters `<think>...</think>` tags and content from streaming text deltas."""

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self):
        self._in_think = False
        self._buf = ""

    def process(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += chunk
        out = []

        while self._buf:
            if self._in_think:
                idx = self._buf.find(self._CLOSE_TAG)
                if idx != -1:
                    self._buf = self._buf[idx + len(self._CLOSE_TAG):]
                    self._in_think = False
                    if self._buf.startswith("\r\n"):
                        self._buf = self._buf[2:]
                    elif self._buf.startswith("\n"):
                        self._buf = self._buf[1:]
                else:
                    tail_len = 0
                    for length in range(min(len(self._buf), len(self._CLOSE_TAG) - 1), 0, -1):
                        if self._CLOSE_TAG.startswith(self._buf[-length:]):
                            tail_len = length
                            break
                    if tail_len > 0:
                        self._buf = self._buf[-tail_len:]
                    else:
                        self._buf = ""
                    break
            else:
                idx_open = self._buf.find(self._OPEN_TAG)
                idx_close = self._buf.find(self._CLOSE_TAG)

                if idx_close != -1 and (idx_open == -1 or idx_close < idx_open):
                    out.append(self._buf[:idx_close])
                    self._buf = self._buf[idx_close + len(self._CLOSE_TAG):]
                    if self._buf.startswith("\r\n"):
                        self._buf = self._buf[2:]
                    elif self._buf.startswith("\n"):
                        self._buf = self._buf[1:]
                    continue

                if idx_open != -1:
                    out.append(self._buf[:idx_open])
                    self._buf = self._buf[idx_open + len(self._OPEN_TAG):]
                    self._in_think = True
                    continue

                tail_len = 0
                for length in range(min(len(self._buf), len(self._CLOSE_TAG) - 1), 0, -1):
                    tail = self._buf[-length:]
                    if self._OPEN_TAG.startswith(tail) or self._CLOSE_TAG.startswith(tail):
                        tail_len = length
                        break

                if tail_len > 0:
                    out.append(self._buf[:-tail_len])
                    self._buf = self._buf[-tail_len:]
                else:
                    out.append(self._buf)
                    self._buf = ""
                break

        return "".join(out)

    def flush(self) -> str:
        if self._in_think:
            self._buf = ""
            return ""
        remaining = self._buf
        self._buf = ""
        return remaining


class MiddlemanStartError(SessionStartError):
    """MiddlemanSession.start() couldn't launch the process (or the session had already ended)."""


class MiddlemanEvents(WorkerEvents):
    """What the middle-man's session reports, as calls, on top of `WorkerEvents` (`on_started`,
    `on_tool_call(name)`, `on_turn_ended(text, error)`, `on_process_exit(reason)`, ...). All are
    no-ops by default. Calls arrive on the session's reader and watchdog threads; an exception
    raised here is logged by the session and never reaches them.

    - `on_text(delta)`: answer text as it arrives, once;
    - `on_context(tokens)`: the context size after a turn;
    - `on_denial(tool, detail)`: a tool call the engine refused (a read outside the granted folders,
      or of a denied file), with the path or pattern it named;
    - `on_status(text)`: a progress word from the engine, such as "compacting";
    - `on_compacted(pre_tokens, post_tokens)`: the engine shrank its own context;
    - `on_not_logged_in(message)`: the agents login isn't signed in; the message names the command.
    """

    def on_text(self, delta: str) -> None:
        pass

    def on_context(self, tokens: int) -> None:
        pass

    def on_denial(self, tool: str, detail: str) -> None:
        pass

    def on_status(self, text: str) -> None:
        pass

    def on_compacted(self, pre_tokens: int, post_tokens: int) -> None:
        pass

    def on_not_logged_in(self, message: str) -> None:
        pass


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class MiddlemanSession(AgentSession):
    """One resident CLI process for the middle-man, on `engine` ("claude", "agy", or "pi")."""

    start_error = MiddlemanStartError
    agent_role = "middleman"
    # AgentSession's pattern, widened for AGY's own wording of a read refused by a deny rule
    # ("Permission denied for read_file(...). Matches user-configured deny rule", note 23 §1),
    # which the shared pattern doesn't match.
    permission_problem = re.compile(
        r"auto-denied|permission check failed|denied permission|permission denied|deny rule", re.IGNORECASE)

    def _filter_environment(self, env: Dict[str, str]) -> Dict[str, str]:
        return env

    def __init__(
        self,
        engine: str,
        access: ReadAccess,
        events: MiddlemanEvents,
        *,
        config: MiddlemanConfig = MIDDLEMAN_CONFIG,
        engine_config: EngineConfig = ENGINE_CONFIG,
        signals: Optional[EngineSignals] = None,
        instance: str = MIDDLEMAN_DEFAULT_INSTANCE,
        agent_token: Optional[str] = None,
        bridge_url: Optional[str] = None,
        tools: Optional[Iterable[str]] = None,
    ):
        if engine not in MIDDLEMAN_ENGINES:
            raise ValueError(f"unknown middle-man engine {engine!r}")
        self.adapter = get_adapter(engine)
        # Which profile folder this process writes its rules to (`middleman/<engine>/<instance>`):
        # one per process, so the app and the smoke tool never overwrite each other's rules.
        # A bad name is a ValueError here, before anything is built.
        middleman_profile_dir(engine_config, engine, instance)
        self.instance = instance
        self.access = access
        # The session's tool token (#063 MM5a), issued by the host's tool service and written to this
        # session's own MCP config only: never to the command line, the environment, the stream file,
        # a log line or a repr. None: no tools, the session is exactly MM1's. `tools` are the names
        # it gets (the catalogue's for the engine by default).
        self._agent_token = agent_token or None
        self._tool_names = tuple(tool_names(engine) if tools is None else tools)
        self.middleman_config = config
        self.session_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        # Streaming state (the reader thread's; read under self.lock).
        self._stream_message_id: Optional[str] = None
        self._streamed_ids: set = set()
        self._streamed_pending = False
        self._suppress_text = False
        self._agy_tool_names: Dict[Any, str] = {}  # step index -> the real name, for the step's later states
        self._agy_hidden_steps: set = set()  # step indexes of schema reads, which are not reported
        self._agy_context: Optional[int] = None
        self._pi_context: Optional[int] = None
        self._instructions_sent = False  # AGY takes no system prompt: the first turn carries them
        self._raw = None
        self._raw_done = False
        self._raw_lock = threading.Lock()
        super().__init__(
            MIDDLEMAN_AGENT_LABEL, events, engine, None,
            turn_timeout_sec=config.turn_timeout_sec, engine_config=engine_config, signals=signals,
        )
        if self.engine in ("claude", "pi"):
            self.ready_on_spawn = True
        self._bridge_url = bridge_url or BRIDGE_CONFIG.url

    # ---- no run -------------------------------------------------------------------------------

    @property
    def run(self):
        raise RuntimeError("the middle-man has no run; it never reports to the ledger")

    @run.setter
    def run(self, value) -> None:
        if value is not None:
            raise ValueError("the middle-man has no run")

    # ---- the model ----------------------------------------------------------------------------

    @property
    def model(self) -> str:
        return self.adapter.get_model(self.middleman_config)

    @property
    def effort(self) -> Optional[str]:
        return self.adapter.get_effort(self.middleman_config)

    # ---- the command line, the folder and the environment ------------------------------------

    _launcher_tokens: int = 1

    @property
    def has_tools(self) -> bool:
        """The session has a token and at least one tool: its MCP server is configured."""
        return bool(self._agent_token and self._tool_names)

    def _command(self) -> List[str]:
        return self.adapter.build_command(self)

    def _start_check(self) -> None:
        self.adapter.start_check(self)

    def _start_check_failed(self, e: Exception):
        return self.start_error(
            f"{self.name}: the command line failed its start check, so {self.engine} was not started: {e}")

    def start(self) -> None:
        # AgentSession.start() runs _start_check() for "claude".
        if self.engine == "pi":
            try:
                self._start_check()
            except Exception as e:
                raise self._start_check_failed(e) from None
        super().start()

    def _workspace_dir(self) -> str:
        return self.middleman_config.workspace_dir

    def _profile_environment(self) -> Dict[str, str]:
        # Called by BaseCliSession.start() right before the spawn: the profile is written first (a
        # path that can't be written as a rule raises, and the start is refused with the reason),
        # then the raw stream's header, then every stdout line after it.
        # The token goes into the profile's own MCP config and nowhere else (not into `env`).
        token = self._agent_token if self.has_tools else None
        mcp = {"agent_token": token, "bridge_url": self._bridge_url, "tools": self._tool_names}
        env = self.adapter.prepare_environment(self, mcp)
        self._open_raw_stream()
        return env

    # ---- a turn's payload ---------------------------------------------------------------------

    def _payload(self, turn) -> Dict[str, Any]:
        return self.adapter.build_payload(self, turn)

    # ---- reporting: to the events, never to a run ----------------------------------------------

    def _telemetry(self, **fields) -> None:
        pass

    def _event(self, category: str, text: str) -> None:
        pass

    def _report_started(self) -> None:
        pass

    def _report_tool_use(self, tool_name: str) -> None:
        pass  # AgentSession's handlers already forward on_tool_call

    def _report_finished(self, summary: str) -> None:
        pass

    def _report_denial(self, tool_name: str, detail: str) -> None:
        self._forward("on_denial", real_tool_name(tool_name) or "a tool", (detail or "").strip()[:DENIAL_DETAIL_CHARS])

    def _report_not_logged_in(self) -> None:
        self._forward(
            "on_not_logged_in",
            f"Claude isn't signed in for Shadow Cursor's agents, so the middle-man can't answer. "
            f"Run once: {AGENTS_LOGIN_COMMAND}",
        )

    # ---- text -----------------------------------------------------------------------------------

    def _on_text(self, text: str) -> None:
        # Called with Claude's whole `assistant` text and with AGY's `text_delta`. A Claude message
        # whose text already streamed as deltas is skipped (`_on_claude_assistant`).
        with self.lock:
            suppressed = self._suppress_text
        if not suppressed:
            self._forward("on_text", text)

    # ---- stream event handling ------------------------------------------------------------------

    def _handle_event(self, proc, data: Dict[str, Any]):
        self.adapter.handle_event(self, proc, data)

    def _complete_turn(self, proc, response: Optional[str], error: Optional[str], summary: str = ""):
        if self.engine == "pi":
            error = with_ollama_hint(error, self.config)
        super()._complete_turn(proc, response, error, summary)

    def _handle_pi_event(self, proc, data: Dict[str, Any]):
        event_type = data.get("type")
        if event_type == "response":
            if data.get("command") == "prompt":
                if data.get("success") is False:
                    error = data.get("error") or "Prompt rejected by Pi"
                    self._complete_turn(proc, None, str(error))
                else:
                    resp_data = data.get("data")
                    disp = resp_data.get("disposition") if isinstance(resp_data, dict) else None
                    if disp in ("handled", "queued"):
                        self._complete_turn(
                            proc,
                            None,
                            f"Pi {disp} the prompt without starting a run.",
                        )
            return

        if event_type == "message_start":
            msg = data.get("message") or {}
            if msg.get("role") == "assistant":
                turn = self._current_turn_for(proc)
                if turn:
                    turn._pi_curr_chunks = []
                    turn._pi_curr_had_delta = False
                    turn._pi_filter = ThinkingTagFilter()
            return

        if event_type == "message_update":
            ev = data.get("assistantMessageEvent") or {}
            ev_type = ev.get("type")
            if ev_type in ("thinking_delta", "thinking_start", "thinking_end"):
                return
            if ev_type == "text_delta" or (not ev_type and ("delta" in ev or "text" in ev)):
                text = ev.get("delta") or ev.get("text") or ""
                turn = self._current_turn_for(proc)
                if turn is not None:
                    tag_filter = getattr(turn, "_pi_filter", None)
                    if tag_filter is None:
                        tag_filter = ThinkingTagFilter()
                        turn._pi_filter = tag_filter
                    filtered = tag_filter.process(text)
                elif "<think>" in text or "</think>" in text:
                    filtered = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
                    filtered = filtered.replace("<think>", "").replace("</think>", "")
                else:
                    filtered = text
                if filtered:
                    self._on_text(filtered)
                    if turn:
                        turn._pi_curr_had_delta = True
                        if not hasattr(turn, "_pi_curr_chunks"):
                            turn._pi_curr_chunks = []
                        turn._pi_curr_chunks.append(filtered)
            return

        if event_type == "tool_execution_start":
            raw_name = data.get("toolName") or data.get("name")
            tool_name = real_tool_name(raw_name)
            call_id = data.get("toolCallId") or data.get("id") or tool_name
            turn = self._current_turn_for(proc)
            key = ("pi_tool", call_id)
            if turn:
                if key not in turn.announced_steps:
                    turn.announced_steps.add(key)
                    turn.tools.append(tool_name)
                    self._report_tool_use(tool_name)
                    self._forward("on_tool_call", tool_name)
            else:
                self._forward("on_tool_call", tool_name)
            return

        if event_type == "tool_execution_end":
            if data.get("isError"):
                result = data.get("result") or {}
                content = result.get("content") or []
                if isinstance(content, list):
                    texts = [
                        b.get("text", "")
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    ]
                    detail = "".join(texts)
                elif isinstance(content, str):
                    detail = content
                else:
                    detail = str(content)
                if self.permission_problem.search(detail):
                    tool_name = real_tool_name(data.get("toolName") or data.get("name"))
                    self._report_denial(tool_name, detail)
            return

        if event_type == "message_end":
            msg = data.get("message") or {}
            if msg.get("role") != "assistant":
                return
            usage = msg.get("usage") or data.get("usage")
            if usage:
                tokens = self.adapter.extract_context_tokens(usage)
                if tokens:
                    with self.lock:
                        self._pi_context = tokens
            turn = self._current_turn_for(proc)
            if turn:
                tag_filter = getattr(turn, "_pi_filter", None)
                if tag_filter:
                    flushed = tag_filter.flush()
                    if flushed:
                        self._on_text(flushed)
                        if not hasattr(turn, "_pi_curr_chunks"):
                            turn._pi_curr_chunks = []
                        turn._pi_curr_chunks.append(flushed)
                if not getattr(turn, "_pi_curr_had_delta", False):
                    content = msg.get("content") or []
                    fb_parts = []
                    if isinstance(content, str) and content:
                        fb_parts.append(content)
                    elif isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                txt = block.get("text", "")
                                if txt:
                                    fb_parts.append(txt)
                            elif isinstance(block, str) and block:
                                fb_parts.append(block)
                    if fb_parts:
                        fb_text = "".join(fb_parts).strip()
                        fb_text = re.sub(r"<think>.*?</think>", "", fb_text, flags=re.DOTALL).replace("<think>", "").replace("</think>", "").strip()
                        if fb_text:
                            self._on_text(fb_text)
                            if not hasattr(turn, "_pi_curr_chunks"):
                                turn._pi_curr_chunks = []
                            turn._pi_curr_chunks.append(fb_text)
                msg_text = "".join(getattr(turn, "_pi_curr_chunks", [])).strip()
                if msg_text:
                    turn._pi_last_assistant_text = msg_text
                turn._pi_curr_chunks = []
                turn._pi_curr_had_delta = False

            stop_reason = msg.get("stopReason")
            if stop_reason in ("error", "aborted"):
                err = msg.get("errorMessage") or f"assistant {stop_reason}"
                if turn:
                    turn.error = str(err)
            return

        if event_type == "auto_retry_start":
            turn = self._current_turn_for(proc)
            if turn:
                turn.error = None
            return

        if event_type == "auto_retry_end":
            if data.get("success") is False:
                err = data.get("finalError") or "auto retry failed"
                turn = self._current_turn_for(proc)
                if turn:
                    turn.error = str(err)
            return

        if event_type == "agent_settled":
            turn = self._current_turn_for(proc)
            recorded_error = turn.error if turn else None
            with self.lock:
                tokens, self._pi_context = self._pi_context, None
                current = proc is self.proc
            if current and tokens:
                self._forward("on_context", tokens)
            if data.get("aborted"):
                self._complete_turn(proc, None, "Pi execution aborted")
            elif recorded_error:
                self._complete_turn(proc, None, recorded_error)
            else:
                answer = getattr(turn, "_pi_last_assistant_text", "") if turn else ""
                self._complete_turn(proc, answer, None)
            return

    # ---- Claude's stream -----------------------------------------------------------------------

    def _handle_claude_event(self, proc, data: Dict[str, Any]):
        event_type = data.get("type")
        if event_type == "stream_event":
            self._on_claude_stream_event(proc, data.get("event") or {})
            return
        if event_type == "system":
            subtype = data.get("subtype")
            if subtype == "status" and data.get("status") == "compacting":
                self._forward("on_status", "compacting")
            elif subtype == "compact_boundary":
                meta = data.get("compact_metadata") or {}
                self._forward("on_compacted", _int(meta.get("pre_tokens")), _int(meta.get("post_tokens")))
        elif event_type == "result":
            with self.lock:
                current = proc is self.proc
            tokens = claude_context_tokens(data.get("usage")) if current else None
            if tokens:
                self._forward("on_context", tokens)
        super()._handle_claude_event(proc, data)
        if event_type == "result":
            with self.lock:
                self._streamed_ids.clear()
                self._streamed_pending = False
                self._stream_message_id = None

    def _on_claude_stream_event(self, proc, event: Dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "message_start":
            with self.lock:
                self._stream_message_id = (event.get("message") or {}).get("id")
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            text = delta.get("text") if delta.get("type") == "text_delta" else None
            if not text or self._current_turn_for(proc) is None:
                return
            with self.lock:
                self._streamed_pending = True
                if self._stream_message_id:
                    self._streamed_ids.add(self._stream_message_id)
            self._forward("on_text", text)

    def _on_claude_assistant(self, proc, message: Dict[str, Any]):
        blocks = message.get("content") or []
        if any(isinstance(b, dict) and b.get("type") == "tool_use" and real_tool_name(b.get("name")) != b.get("name")
               for b in blocks):
            message = {**message, "content": [
                {**b, "name": real_tool_name(b.get("name"))}
                if isinstance(b, dict) and b.get("type") == "tool_use" else b
                for b in blocks]}
        has_text = any(b.get("type") == "text" and b.get("text") for b in blocks)
        message_id = message.get("id")
        with self.lock:
            streamed = (message_id is not None and message_id in self._streamed_ids) or (
                has_text and self._streamed_pending)
            if has_text:
                self._streamed_pending = False
            self._suppress_text = streamed
        try:
            super()._on_claude_assistant(proc, message)
        finally:
            with self.lock:
                self._suppress_text = False

    # ---- AGY's stream --------------------------------------------------------------------------

    def _on_agy_step(self, proc, step: Dict[str, Any]):
        if step.get("step_type") == "agent_response" and step.get("state") == "DONE":
            if self._current_turn_for(proc) is not None:
                tokens = agy_context_tokens(step.get("usage"))
                with self.lock:
                    self._agy_context = tokens
        step = self._with_real_tool(step)
        if step is not None:
            super()._on_agy_step(proc, step)

    def _with_real_tool(self, step: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The step as the shared handler should see it (decision 17): a `call_mcp_tool` step named by
        the tool it calls, and None for AGY reading one of its own tool descriptions. The name found
        on a step's first state is kept for its later ones, which may not repeat the parameters."""
        if step.get("step_type") != "tool":
            return step
        index = step.get("step_index")
        info = step.get("tool_info")
        params = info.get("parameters") if isinstance(info, dict) else None
        params = params if isinstance(params, dict) else {}
        name = step.get("tool_name")
        with self.lock:
            if index is not None and index in self._agy_hidden_steps:
                return None
            known = self._agy_tool_names.get(index)
        if name == "view_file" and self._is_schema_read(params.get("AbsolutePath")):
            if index is not None:
                with self.lock:
                    self._agy_hidden_steps.add(index)
            return None
        real = name
        if name == _AGY_MCP_WRAPPER:
            called = params.get("ToolName")
            real = called.strip() if isinstance(called, str) and called.strip() else (known or name)
        if index is not None and isinstance(real, str) and real:
            with self.lock:
                self._agy_tool_names[index] = real
        return step if real == name else {**step, "tool_name": real}

    def _is_schema_read(self, path: Any) -> bool:
        """True when `path` is inside this session's AGY home's tool-description folder."""
        if not isinstance(path, str) or not path.strip():
            return False
        folder = os.path.join(middleman_profile_dir(self.config, "agy", self.instance), *_AGY_SCHEMA_PARTS)
        for resolve in (os.path.abspath, os.path.realpath):
            root = os.path.normcase(resolve(folder))
            target = os.path.normcase(resolve(path))
            if target == root or target.startswith(root + os.sep):
                return True
        return False

    def _handle_agy_event(self, proc, data: Dict[str, Any]):
        if data.get("event") == "result":
            with self.lock:
                tokens, self._agy_context = self._agy_context, None
                self._agy_tool_names.clear()
                self._agy_hidden_steps.clear()
                current = proc is self.proc
            if current and tokens:
                self._forward("on_context", tokens)
        super()._handle_agy_event(proc, data)

    # ---- the raw stream ------------------------------------------------------------------------

    @property
    def raw_stream_path(self) -> str:
        """`<streams_dir>/<session id>.jsonl`: every stdout line of this session, after a header."""
        return os.path.join(self.middleman_config.streams_dir, f"{self.session_id}.jsonl")

    def _open_raw_stream(self) -> None:
        header = {
            "type": "shadow_cursor_session",
            "agent": MIDDLEMAN_AGENT_LABEL,
            "session_id": self.session_id,
            "engine": self.engine,
            "model": self.model,
            "effort": self.effort,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._raw_lock:
            if self._raw is not None or self._raw_done:
                return
            try:
                os.makedirs(self.middleman_config.streams_dir, exist_ok=True)
                handle = open(self.raw_stream_path, "a", encoding="utf-8", newline="\n")
                self._raw = handle
                handle.write(json.dumps(header) + "\n")
                handle.flush()
            except OSError as e:
                log(f"{self.name}: the raw stream file couldn't be opened: {e}")
                self._raw = None

    def _write_raw(self, line: str) -> None:
        with self._raw_lock:
            handle = self._raw
            if handle is None:
                return
            try:
                handle.write(str(line).rstrip("\r\n") + "\n")
                handle.flush()
            except OSError as e:
                log(f"{self.name}: a raw stream line wasn't written: {e}")

    def _close_raw_stream(self) -> None:
        with self._raw_lock:
            handle, self._raw = self._raw, None
            self._raw_done = True
        if handle is not None:
            try:
                handle.close()
            except OSError as exc:
                log_once(f"middleman session: failed to close raw stream: {exc}")

    def _on_raw_line(self, line: str):
        self._write_raw(line)
        super()._on_raw_line(line)

    def _on_process_lost(self, reason: str):
        self._close_raw_stream()
        super()._on_process_lost(reason)

    def stop(self) -> None:
        super().stop()
        self._close_raw_stream()
