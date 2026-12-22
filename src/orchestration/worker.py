"""
Worker session: one agent process working one worker's task set, in its own worktree (#038).

`WorkerSession` is the production `WorkerPort` (src/orchestration/ports.py, O4a): the scheduler
builds one per worker with a `PortSpec` and its own `WorkerEvents`, starts it, and submits the
brief once `on_started` arrives. It subclasses `BaseCliSession` (src/cli_session.py) for the
resident-process lifecycle -- the FIFO turn queue and the watchdog -- with `auto_restart = False`:
an exit, a turn timeout or a cancel ends the session and is reported, never restarted (plan §2
"Process death has an owner"). A worker sends its brief as one turn and runs with tool authority:
the CLI's own agentic loop inside that turn does the multi-step coding work.

A port reports; the scheduler decides. This module never changes a status: lifecycle moves only
through the scheduler's ledger compare-and-sets. What it writes itself is telemetry, through
`ledger.update_worker_telemetry()` (plan §2 "Telemetry is not lifecycle"), and work-log events.
Turn and token counts are the scheduler's to record (it keeps them on the worker record, so they
carry over a re-brief); this port only reports them as events.

The tool-enabling flags below are exercised only against tests/fake_worker.py and are
UNVERIFIED against a real CLI, as is the `--max-turns` backstop in resident stream-json mode --
both are on the live-gate list (plan §6.2).

#038 O5a (decision 6): a spec with an `agent_token` gets Shadow Cursor's MCP server in
orchestration mode, rewritten at every session start from that token: Claude through
`<profile>/mcp.json` with `--mcp-config`, AGY through its profile's `mcp_config.json` and one
`mcp(shadow-cursor/<tool>)` grant per tool.

#038 O5b (decisions 5-7): the guardrails. A Claude worker runs `--restricted` with an explicit
`--tools` list, `--permission-prompts none` and the app-owned `<profile>/settings.json`
(engine_profiles.agent_claude_settings, rewritten at every start): `dontAsk`, the workspace edit
rules, one allow rule per MCP tool (with a token) and the PreToolUse command hook, which is the
shell allowlist. An AGY worker gets read/write grants on its worktree and no command grant.
Denials are recorded as work-log `tool` events: from a Claude `result`'s `permission_denials` and
from an AGY tool step in state ERROR whose message is a permission problem.

#038 O6 (decision 1): a Claude worker's CLAUDE_CONFIG_DIR is the shared agents login
(`engines/agents/claude`, `python -m src.engine_profiles login agents`); its settings.json and
mcp.json stay in its own profile folder. A turn that fails with "Not logged in" is an event, and
the first one in the app process also an urgent notify naming the login command.

#038 O6 (decision 8): the engine code a worker shares with the orchestrator's session lives in
`AgentSession`, which both `WorkerSession` and `orchestrator_session.OrchestratorSession`
subclass: the command pieces, the stream handling, the denial and not-signed-in reports, the start
check, `pid()` and the explicit-stop semantics. Every orchestration session runs with
`GIT_OPTIONAL_LOCKS=0` (AGENT_GIT_ENV), so a `git status` never takes a tree's `index.lock`.

#038 O5b fix step F (S1): a Claude worker doesn't start unless the command hook, run exactly as the
settings name it, denies a known-bad command within a few seconds
(engine_profiles.check_claude_command_hook, once per app process): a hook that can't start or
hangs would decide nothing, and Claude would then run a command it classifies read-only.
"""

from __future__ import annotations

import dataclasses
import re
import threading
from typing import Any, Callable, Dict, List, Optional

from src.cli_session import BaseCliSession, EngineSignals, TurnContext, log
from src.config import (
    BRIDGE_CONFIG, ENGINE_CONFIG, ORCHESTRATION_CONFIG, BridgeConfig, EngineConfig, OrchestrationConfig,
)
from src.engine_profiles import (
    AGENTS_NOT_LOGGED_IN_NOTICE,
    CLAUDE_AGENT_TOOLS,
    CommandHookCheckError,
    check_claude_command_hook,
    claim_agents_login_notice,
    claude_worker_mcp_config_path,
    claude_worker_settings_path,
    prepare_agy_worker_profile,
    prepare_claude_worker_profile,
    is_claude_not_logged_in,
)
from src.orchestration import ledger
from src.orchestration.brief import render_brief  # noqa: F401 -- re-exported: worker.render_brief
from src.orchestration.ports import PortSpec, WorkerEvents
from src.orchestration.tool_specs import WORKER, worker_tools
from src.transcript import OUTCOME_ERROR

# The engines an orchestration session (a worker or the orchestrator) runs on.
AGENT_ENGINES = ("claude", "agy")
WORKER_ENGINES = AGENT_ENGINES

# The built-in tools a Claude worker has (#038 O5b decision 5): no PowerShell (the command hook
# is the shell allowlist, on Bash) and no Task or other agent-spawning tool. Since #038 O6 the
# tuple lives in engine_profiles, shared with the orchestrator's session.
CLAUDE_WORKER_TOOLS = CLAUDE_AGENT_TOOLS

# How much of a denied command or path a denial event quotes (decision 7).
DENIAL_DETAIL_CHARS = 120

# #038 O6: set in the environment of every orchestration session process (the orchestrator and
# every worker, both engines), so a `git status` from the agent's shell never takes a tree's
# `index.lock` -- the orchestrator reads in the primary tree, where a close may be merging.
AGENT_GIT_ENV = {"GIT_OPTIONAL_LOCKS": "0"}


def denial_detail(tool_input: Any) -> str:
    """What a denied Claude tool call was for, for its work-log event: the command, else the file
    or path it named, else the pattern; "" when none is a string."""
    if not isinstance(tool_input, dict):
        return ""
    for key in ("command", "file_path", "notebook_path", "path", "pattern"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


class SessionStartError(RuntimeError):
    """An orchestration session's start() couldn't launch the process (or the session had
    already ended)."""


class WorkerStartError(SessionStartError):
    """WorkerSession.start() couldn't launch the process (or the session had already ended)."""


def claude_usage_tokens(usage: Dict[str, Any]) -> int:
    """Tokens a Claude `result` reports for its turn: input, output and both cache counts
    (Anthropic's `input_tokens` excludes cached input, so the four together are what the turn
    processed)."""
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return sum(int(usage.get(k) or 0) for k in keys)


def agy_usage_tokens(usage: Dict[str, Any]) -> int:
    """Tokens one AGY model call reports: input (which, on Gemini, includes cached input) plus
    output (which includes thinking)."""
    return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)


class AgentSession(BaseCliSession):
    """#038 O6 (decision 8): what a worker's and the orchestrator's sessions share -- the engine
    command pieces, the stream handling of both engines, the denial and not-signed-in reports,
    the command hook's start check, `pid()`, and the explicit-stop semantics (no event after an
    explicit stop, never a restart). `WorkerSession` and `OrchestratorSession`
    (src/orchestration/orchestrator_session.py) subclass it.

    A subclass provides `_command`, `_workspace_dir`, `_profile_environment` (its profile, written
    at every start; `_prepare_environment` adds AGENT_GIT_ENV), `_start_check` (the hook check for
    Claude) and the reporting hooks `_telemetry`, `_event`, `_report_started` and
    `_agent_label`."""

    auto_restart = False
    # Which of OrchestrationConfig's model settings the session uses (live check, issue 17).
    agent_role = "worker"
    permission_problem = re.compile(r"auto-denied|permission check failed|denied permission", re.IGNORECASE)
    start_error = SessionStartError

    def __init__(
        self,
        name: str,
        events: WorkerEvents,
        engine: str,
        run,
        *,
        turn_timeout_sec: float,
        engine_config: EngineConfig = ENGINE_CONFIG,
        runs_root=None,
        signals: Optional[EngineSignals] = None,
        bridge_config: BridgeConfig = BRIDGE_CONFIG,
        hook_check: Optional[Callable[..., Any]] = None,
    ):
        self.events = events
        self.engine = engine
        self.run = run
        self._runs_root = runs_root
        self._bridge_url = bridge_config.url
        # The command hook's start check for a Claude session (S1); tests inject their own.
        self._hook_check = hook_check if hook_check is not None else check_claude_command_hook
        # Claude buffers stdin until the first message (as ClaudeSession does), so it is ready as
        # soon as it is spawned; agy announces readiness itself with its `init` event.
        self.ready_on_spawn = self.engine == "claude"
        session_config = dataclasses.replace(engine_config, turn_timeout_sec=turn_timeout_sec)
        super().__init__(name, signals or EngineSignals(), session_config)
        self._started_fired = False
        self._stopped_explicitly = False
        # tool_use ids of the Claude denials already recorded, so a `result` that repeats an
        # earlier turn's denials doesn't record them twice.
        self._denials_recorded: set = set()

    @property
    def model(self) -> str:
        """Orchestration's own model for this engine and role (live check, issue 17), never the
        prompt bar's."""
        oc = getattr(self, "orchestration_config", ORCHESTRATION_CONFIG)
        return getattr(oc, f"{self.agent_role}_{self.engine}_model")

    @property
    def effort(self) -> Optional[str]:
        oc = getattr(self, "orchestration_config", ORCHESTRATION_CONFIG)
        return getattr(oc, f"{self.agent_role}_claude_effort") if self.engine == "claude" else None

    # ---- the command line and the environment ---------------------------------

    def _claude_base_command(self) -> List[str]:
        """The start of every orchestration Claude command line: headless stream-json, the model
        and effort. The guardrail flags follow (the subclass's)."""
        return [
            self.config.claude_bin,
            "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--model", self.model,
            "--effort", self.effort,
        ]

    def _agy_command(self) -> List[str]:
        return [
            self.config.agy_bin,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model", self.model,
        ]

    def _profile_environment(self) -> Dict[str, str]:
        """Writes the session's profile and returns its environment overrides (the subclass's)."""
        return {}

    def _prepare_environment(self) -> Dict[str, str]:
        env = dict(self._profile_environment())
        env.update(AGENT_GIT_ENV)
        return env

    def _filter_environment(self, env: Dict[str, str]) -> Dict[str, str]:
        from src.engine_profiles import sanitize_agent_env
        return sanitize_agent_env(env, self.config)

    def _payload(self, turn) -> Dict[str, Any]:
        brief = turn.context.prompt
        if self.engine == "claude":
            return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": brief}]}}
        return {"event": "user", "message": {"role": "user", "content": brief}}

    # ---- the port surface ---------------------------------------------------

    def _start_check(self) -> None:
        """Raises when the session must not start (the Claude command hook's start check)."""

    def _start_check_failed(self, e: Exception):
        why = str(e) if isinstance(e, CommandHookCheckError) else f"the check failed ({type(e).__name__})"
        return self.start_error(
            f"{self.name}: the command hook failed its start check, so {self.engine} was not "
            f"started: {why}"
        )

    def start(self) -> None:
        """Launches the process; raises `start_error` if it can't (or the session has already
        been stopped or has ended). `on_started` follows from another thread: for Claude right
        after the spawn (the CLI reads its first message before it says anything), for AGY on its
        `init` event."""
        with self.lock:
            if self.stopping:
                raise self.start_error(f"{self.name}: the session has been stopped or has ended")
        if self.engine == "claude":
            # S1: never start a Claude session whose command hook can't answer; it would decide
            # nothing and Claude would run read-only commands with no check at all.
            try:
                self._start_check()
            except Exception as e:  # noqa: BLE001 -- any failure of the check refuses the start
                raise self._start_check_failed(e) from None
        super().start()
        with self.lock:
            error = self.last_start_error if self.proc is None else None
        if error is not None:
            raise self.start_error(f"{self.name}: could not start {self.engine}: {error}")
        if self.ready_on_spawn:
            threading.Thread(target=self._fire_started, daemon=True, name=f"{self.name}-started").start()

    def submit(self, prompt) -> bool:
        """Queues one turn: a prompt string (or, for BaseCliSession callers, a TurnContext). A
        submit to a session that was stopped or has ended is dropped and returns False: an
        orchestration port never restarts. So is one to a process that has exited before its
        reader thread reported it: the loss is reported then (on_process_exit, once) and nothing
        is spawned."""
        context = prompt if isinstance(prompt, TurnContext) else TurnContext(prompt=str(prompt))
        with self.lock:
            if self.stopping:
                log(f"{self.name}: the session has ended; a prompt was dropped")
                return False
        return super().submit(context)

    def stop(self) -> None:
        """Kills the process for good. No event follows an explicit stop."""
        with self.lock:
            self._stopped_explicitly = True
        super().stop()

    def pid(self) -> Optional[int]:
        """The running CLI process's PID (the root of its process tree), or None when no
        process is running (#038 O4b: recorded by the scheduler for orphan cleanup at resume)."""
        with self.lock:
            proc = self.proc
        if proc is None or proc.poll() is not None:
            return None
        return proc.pid

    # ---- forwarding to WorkerEvents ------------------------------------------

    def _forward(self, name: str, *args) -> None:
        """Calls events.<name>(*args) unless the session was stopped explicitly. An exception in
        the handler is logged, never raised into the reader thread."""
        if self._stopped_explicitly:
            return
        try:
            getattr(self.events, name)(*args)
        except Exception as e:  # noqa: BLE001 -- a handler bug must not kill the reader thread
            log(f"{self.name}: events.{name} raised {type(e).__name__}: {e}")

    def _fire_started(self) -> None:
        with self.lock:
            if self._started_fired or self.stopping:
                return
            self._started_fired = True
        self._report_started()
        self._forward("on_started")

    def _on_raw_line(self, line: str):
        self._forward("on_stream_line", line)

    def _on_text(self, text: str) -> None:
        """Answer text from either engine's stream: Claude's whole `assistant` text, AGY's
        `text_delta`. The default emits it on the session's `chunk_received` signal; the middle-man's
        session (#063) overrides it to deliver the text to its own events."""
        self.signals.chunk_received.emit(self.name, text)

    def _on_process_lost(self, reason: str):
        if reason in ("exit", "timeout"):
            self._forward("on_process_exit", reason)
        else:
            # cancel_all() isn't part of the port: nothing the scheduler calls leads here.
            log(f"{self.name}: session ended ({reason})")

    def _complete_turn(self, proc, response: Optional[str], error: Optional[str], summary: str = ""):
        with self.lock:
            is_current = proc is self.proc and self.current is not None
        super()._complete_turn(proc, response, error, summary)
        if is_current and error is not None and self.engine == "claude" and is_claude_not_logged_in(error):
            self._report_not_logged_in()
        if is_current:
            if error is not None:
                self._forward("on_turn_ended", None, error)
            else:
                self._forward("on_turn_ended", response or "", None)

    # ---- ledger reporting (telemetry and work-log events only) ---------------

    @property
    def _agent_label(self) -> str:
        """How the session's events name it."""
        return self.name

    def _telemetry(self, **fields) -> None:
        """Telemetry for the session's own record (a worker's); nothing by default."""

    def _event(self, category: str, text: str) -> None:
        try:
            ledger.append_event(self.run.run_id, category, text, runs_root=self._runs_root)
        except ledger.LedgerError as e:
            log(f"{self.name}: event not recorded: {e}")

    def _report_started(self):
        self._event("status", f"{self._agent_label} started")

    def _report_not_logged_in(self) -> None:
        """#038 O6 (decision 1): the shared agents login isn't signed in. An event on the run each
        time, and one urgent notify per app process naming the login command."""
        self._event("error", f"{self._agent_label}: {AGENTS_NOT_LOGGED_IN_NOTICE}")
        if claim_agents_login_notice():
            try:
                ledger.notify(self.run.run_id, AGENTS_NOT_LOGGED_IN_NOTICE, urgency="urgent", runs_root=self._runs_root)
            except ledger.LedgerError as e:
                log(f"{self.name}: the not-signed-in notify wasn't recorded: {e}")

    def _report_tool_use(self, tool_name: str):
        self._event("tool", f"{self._agent_label} used {tool_name}")
        self._telemetry(current_query=tool_name, last_tool=tool_name)

    def _report_denial(self, tool_name: str, detail: str) -> None:
        """One work-log event per denied tool call (#038 O5b decision 7):
        "<agent> was denied <tool>: <command or path, 120 chars>"."""
        text = f"{self._agent_label} was denied {tool_name or 'a tool'}"
        detail = (detail or "").strip()
        if detail:
            text += f": {detail[:DENIAL_DETAIL_CHARS]}"
        self._event("tool", text)

    def _report_claude_denials(self, denials: Any) -> None:
        """A Claude `result`'s `permission_denials`: one entry per denied call (note 21 §2), with
        `tool_name`, `tool_use_id` and `tool_input`."""
        if not isinstance(denials, list):
            return
        for denial in denials:
            if not isinstance(denial, dict):
                continue
            use_id = denial.get("tool_use_id")
            if use_id is not None:
                with self.lock:
                    if use_id in self._denials_recorded:
                        continue
                    self._denials_recorded.add(use_id)
            self._report_denial(str(denial.get("tool_name") or "a tool"), denial_detail(denial.get("tool_input")))

    def _report_finished(self, summary: str):
        # Telemetry only. Whether an error or an exit means INTERRUPTED, STOPPED or nothing at all
        # is the scheduler's decision, from on_turn_ended / on_process_exit and what it asked for
        # itself (plan §2 Worker table); this port reports and never decides (the O1 TODO(O4a)).
        self._telemetry(current_query=summary)
        self._event("status", f"{self._agent_label} finished: {summary}")

    # ---- outcomes (BaseCliSession hooks) -----------------------------------

    def _emit_done(self, context, text: str):
        self._report_finished(text[:200] if text else "done")
        super()._emit_done(context, text)

    def _emit_error(self, context, text: str, outcome: str = OUTCOME_ERROR):
        self._report_finished(text[:200] if text else "error")
        super()._emit_error(context, text, outcome)

    # ---- protocol events ----------------------------------------------------

    def _handle_event(self, proc, data: Dict[str, Any]):
        if self.engine == "claude":
            self._handle_claude_event(proc, data)
        else:
            self._handle_agy_event(proc, data)

    def _handle_claude_event(self, proc, data: Dict[str, Any]):
        event_type = data.get("type")
        if event_type == "system" and data.get("subtype") == "init":
            with self.lock:
                if proc is not self.proc:
                    return
                self.is_ready = True
                self._pump()
        elif event_type == "assistant":
            self._on_claude_assistant(proc, data.get("message") or {})
        elif event_type == "result":
            with self.lock:
                if proc is not self.proc:
                    return
            self._report_claude_denials(data.get("permission_denials"))
            tokens = claude_usage_tokens(data.get("usage") or {})
            if tokens > 0:
                self._forward("on_usage", tokens)
            if data.get("subtype") == "success" and not data.get("is_error"):
                self._complete_turn(proc, (data.get("result") or "").strip(), None)
            else:
                reason = data.get("result") or data.get("subtype") or "unknown error"
                self._complete_turn(proc, None, str(reason)[:300])

    def _on_claude_assistant(self, proc, message: Dict[str, Any]):
        turn = self._current_turn_for(proc)
        if not turn:
            return
        # One model turn per assistant message. The CLI can split one API response into several
        # `assistant` events that share its message id, so a repeated id isn't counted twice.
        message_id = message.get("id")
        key = ("message", message_id)
        if message_id is None or key not in turn.announced_steps:
            if message_id is not None:
                turn.announced_steps.add(key)
            turn.model_calls += 1
            self._forward("on_model_turn")
        for block in message.get("content", []):
            if block.get("type") == "tool_use":
                tool_name = block.get("name") or "tool"
                turn.tools.append(tool_name)
                self._report_tool_use(tool_name)
                self._forward("on_tool_call", tool_name)
        text = "".join(b.get("text", "") for b in message.get("content", []) if b.get("type") == "text").strip()
        if text:
            self._on_text(text)

    def _handle_agy_event(self, proc, data: Dict[str, Any]):
        event = data.get("event")
        if event == "init":
            with self.lock:
                if proc is not self.proc:
                    return
                self.is_ready = True
            self._fire_started()
            with self.lock:
                self._pump()
        elif event == "step_update":
            self._on_agy_step(proc, data.get("step_update") or {})
        elif event == "result":
            result = data.get("result") or {}
            if result.get("status") == "SUCCESS":
                self._complete_turn(proc, (result.get("response") or "").strip(), None)
            else:
                reason = result.get("error") or result.get("status") or "unknown error"
                self._complete_turn(proc, None, str(reason)[:300])

    def _on_agy_step(self, proc, step: Dict[str, Any]):
        turn = self._current_turn_for(proc)
        if not turn:
            return
        step_type = step.get("step_type")
        step_key = step.get("step_index")
        if step_type == "tool" and step.get("state") == "ACTIVE":
            if step_key not in turn.announced_steps:
                turn.announced_steps.add(step_key)
                tool_name = step.get("tool_name") or "tool"
                turn.tools.append(tool_name)
                self._report_tool_use(tool_name)
                self._forward("on_tool_call", tool_name)
        elif step_type == "tool" and step.get("state") == "ERROR":
            # agy 1.2.9 reports a denied tool as a step in state ERROR (note 21 §3).
            if ("error", step_key) in turn.announced_steps:
                return
            turn.announced_steps.add(("error", step_key))
            error = (step.get("tool_info") or {}).get("error") or {}
            message = str(error.get("message") or error.get("type") or "") if isinstance(error, dict) else str(error)
            tool_name = step.get("tool_name") or "tool"
            if self.permission_problem.search(message):
                first_line = message.strip().splitlines()[0] if message.strip() else ""
                self._report_denial(tool_name, first_line)
            else:
                log(f"{self.name}: tool error ({tool_name}): {message[:200]}")
        elif step_type == "agent_response":
            # One `agent_response` step is one model call (AgySession logs its usage as "model
            # call N"). It counts as a model turn the first time the step is seen, ACTIVE or DONE,
            # so the scheduler's cap applies before the call's output is used.
            if ("model", step_key) not in turn.announced_steps:
                turn.announced_steps.add(("model", step_key))
                turn.model_calls += 1
                self._forward("on_model_turn")
            if step.get("state") == "DONE" and ("usage", step_key) not in turn.announced_steps:
                turn.announced_steps.add(("usage", step_key))
                tokens = agy_usage_tokens(step.get("usage") or {})
                if tokens > 0:
                    self._forward("on_usage", tokens)
            delta = step.get("text_delta")
            if delta:
                self._on_text(delta)


class WorkerSession(AgentSession):
    """One resident CLI process for one worker (`spec.worker`) and its whole task set.
    `spec.engine` selects claude or agy."""

    start_error = WorkerStartError

    def __init__(
        self,
        spec: PortSpec,
        events: WorkerEvents,
        *,
        config: OrchestrationConfig = ORCHESTRATION_CONFIG,
        engine_config: EngineConfig = ENGINE_CONFIG,
        runs_root=None,
        signals: Optional[EngineSignals] = None,
        bridge_config: BridgeConfig = BRIDGE_CONFIG,
        hook_check: Optional[Callable[[str], Any]] = None,
    ):
        if spec.engine not in WORKER_ENGINES:
            raise ValueError(f"unknown worker engine {spec.engine!r}")
        self.spec = spec
        self.worker_id = spec.worker.worker_id
        self.worktree_path = str(spec.worktree_path)
        self.orchestration_config = config
        # Work-log events name the task when the worker has exactly one; the worker id always.
        self._event_task_id = spec.tasks[0].id if len(spec.tasks) == 1 else None
        # A worker does real multi-step work inside one turn: its own timeout (salvaged, b6f3c90),
        # not the frontline's 180 s pointing-answer backstop.
        super().__init__(
            self.worker_id, events, spec.engine, spec.run,
            turn_timeout_sec=config.worker_turn_timeout_sec, engine_config=engine_config,
            runs_root=runs_root, signals=signals, bridge_config=bridge_config, hook_check=hook_check,
        )

    def max_turns_remaining(self) -> int:
        """The `--max-turns` backstop: the worker's turn budget minus the turns it already used,
        at least 1. The scheduler's own turn cap (on_model_turn) is the real limit."""
        return max(1, int(self.orchestration_config.worker_max_turns) - int(self.spec.turns_used))

    def _command(self) -> List[str]:
        if self.engine == "claude":
            # #038 O5a (decision 6): the agent MCP server from the profile's mcp.json. #038 O5b
            # (decision 5): the app-owned settings (the allow rules and the command hook). Both
            # are written by _prepare_environment, which runs after this, at every session start.
            mcp = []
            if self.spec.agent_token:
                mcp = ["--mcp-config", claude_worker_mcp_config_path(self.config, self.worker_id)]
            return [
                *self._claude_base_command(),
                # Ignores user, project and local settings, so a .claude/settings*.json the worker
                # writes is never loaded; only --settings below applies (note 21 §4).
                "--restricted",
                # Unlike the frontline (ClaudeSession's `--tools ""`): a worker gets the file tools
                # and Bash, whose every call the settings' PreToolUse hook checks. No PowerShell.
                "--tools", ",".join(CLAUDE_WORKER_TOOLS),
                "--settings", claude_worker_settings_path(self.config, self.worker_id),
                # Nothing to ask: anything that would prompt is denied at once (note 21 §2).
                "--permission-prompts", "none",
                "--strict-mcp-config",  # only the agent server below, never the user's
                *mcp,
                "--disable-slash-commands",
                "--no-session-persistence",
                # A backstop behind the scheduler's turn cap. UNVERIFIED against the real CLI in
                # resident stream-json mode (whether it counts per query or per process): on the
                # live-gate list.
                "--max-turns", str(self.max_turns_remaining()),
            ]
        return self._agy_command()

    def _workspace_dir(self) -> str:
        return self.worktree_path

    def _profile_environment(self) -> Dict[str, str]:
        # Profiles are keyed by worker id: one per live process, never shared (O4a).
        # #038 O5a: rewritten at every session start from this session's token (none: no server).
        # #038 O5b (decision 8): the MCP rules and grants are this engine's worker tools only
        # (run_command is AGY's; a Claude worker's shell is Bash under the command hook).
        token = self.spec.agent_token
        tools = worker_tools(self.engine)
        if self.engine == "claude":
            return prepare_claude_worker_profile(
                self.config, self.worker_id, self.worktree_path,
                agent_token=token, bridge_url=self._bridge_url, tools=tools, role=WORKER, engine="claude",
            )
        return prepare_agy_worker_profile(
            self.config, self.worker_id, self.worktree_path,
            agent_token=token, bridge_url=self._bridge_url, tools=tools, role=WORKER, engine="agy",
        )

    def _start_check(self) -> None:
        self._hook_check(self.worktree_path)

    def start_task(self) -> None:
        """Submits this worker's brief (render_brief(spec)). The scheduler submits it itself after
        on_started; this is the shortcut for a caller driving a session directly."""
        self.submit(render_brief(self.spec))

    # ---- ledger reporting (telemetry and work-log events only) ---------------

    @property
    def _agent_label(self) -> str:
        return self.worker_id

    def _telemetry(self, **fields) -> None:
        try:
            ledger.update_worker_telemetry(self.run.run_id, self.worker_id, runs_root=self._runs_root, **fields)
        except ledger.LedgerError as e:
            log(f"{self.worker_id}: telemetry not recorded: {e}")

    def _event(self, category: str, text: str) -> None:
        try:
            ledger.append_event(
                self.run.run_id, category, text, task_id=self._event_task_id,
                worker_id=self.worker_id, runs_root=self._runs_root,
            )
        except ledger.LedgerError as e:
            log(f"{self.worker_id}: event not recorded: {e}")

    def _report_started(self):
        titles = "; ".join(t.title for t in self.spec.tasks) or self.worker_id
        self._telemetry(current_query=titles, started_at=_now_iso())
        self._event("status", f"{self.worker_id} started")


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
