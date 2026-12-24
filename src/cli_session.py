"""
Resident CLI Session Manager for Shadow Cursor.
Drives resident `agy.exe` (Gemini 3.8 Flash) and `claude` (Claude Sonnet 5) processes
over NDJSON streams using existing user subscriptions ($0 per-token API cost).
Thread-safe execution using PyQt6 signals for cross-thread GUI marshaling.

Both sessions share the lifecycle from agy-session.js of an earlier bot project, which runs the
same kind of resident CLI in production (internal notes):
  - one hot process started up front
  - one turn at a time; `result` is the only turn boundary, extra prompts wait in a queue
  - stderr is drained and logged
  - a turn timeout restarts a wedged process
Each prompt carries a screenshot taken by the prompt bar, and the model answers with a
sentence ending in reply tags such as [POINT] or [MARKER] (src/pointing.py).
"""

import sys
import os
import re
import glob
import json
import time
import subprocess
import threading
import collections
import uuid
import base64
import shutil
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List

from PyQt6.QtCore import QObject, pyqtSignal

from src.config import ENGINE_CONFIG, EngineConfig, with_ollama_hint
from src.engine_profiles import CLAUDE_LOGIN_COMMAND, is_claude_not_logged_in, prepare_agy_profile, prepare_claude_profile, prepare_pi_profile
from src.pointing import (
    CLAUDE_POINTING_RULES,
    PI_POINTING_RULES,
    ScreenCapture,
    build_agy_turn_message,
    build_claude_turn_content,
    build_pi_turn_message,
    parse_reply_tags,
)
# What ended a turn, written onto the context before each outcome signal, so the transcript does
# not have to tell "Cancelled." from "No answer after 180s." by reading English (#032)
from src.transcript import OUTCOME_ANSWERED, OUTCOME_CANCELLED, OUTCOME_ERROR, OUTCOME_TIMEOUT, log_once

class EngineSignals(QObject):
    chunk_received = pyqtSignal(str, str)          # (engine_name, text_delta)
    done_received = pyqtSignal(str, str, object)   # (engine_name, response_text, TurnContext or None)
    error_received = pyqtSignal(str, str, object)  # (engine_name, error_text, TurnContext or None)
    turn_started = pyqtSignal(str, object)         # (engine_name, TurnContext or None)
    status_changed = pyqtSignal(str, str)          # (engine_name, short progress text)
    queue_changed = pyqtSignal(str, int)           # (engine_name, prompts waiting behind the current turn)
    # A queued prompt dropped before it ever reached the CLI, so the transcript can still record it
    # (#032). Nothing user-visible hangs off this: the card keeps showing one "Cancelled.".
    turn_discarded = pyqtSignal(str, object)       # (engine_name, TurnContext)

@dataclass
class TurnContext:
    """One prompt from the prompt bar, and what it needs back when the turn finishes."""
    prompt: str
    capture: Optional[ScreenCapture] = None
    submitted_at: float = field(default_factory=time.time)
    outcome: Optional[str] = None  # One of the OUTCOME_* values once the turn has ended
    generation: Optional[int] = None
    surface: str = "capsule"
    exchange_id: str = field(default_factory=lambda: uuid.uuid4().hex)

@dataclass
class CliTurn:
    context: TurnContext
    started_at: float = 0.0
    tools: List[str] = field(default_factory=list)
    model_calls: int = 0
    announced_steps: set = field(default_factory=set)
    unfinished_tools: Dict[Any, str] = field(default_factory=dict)  # step -> tool started but not DONE
    denied_tools: List[str] = field(default_factory=list)  # agy tools that ended in ERROR, denied
    answered: bool = False  # done/error already emitted before the turn's `result`
    response_chunks: List[str] = field(default_factory=list)
    error: Optional[str] = None

@dataclass
class _ProcState:
    """Per-process stderr buffer and readiness tracking for bounded startup retries (#162a)."""
    stderr_lines: collections.deque = field(default_factory=lambda: collections.deque(maxlen=20))
    stderr_thread: Optional[threading.Thread] = None
    result_error: Optional[str] = None
    was_ready: bool = False

_MAX_START_ERROR_LINES = 4
_MAX_START_ERROR_CHARS = 500

def _format_cli_error(
    text: str,
    max_lines: int = _MAX_START_ERROR_LINES,
    max_chars: int = _MAX_START_ERROR_CHARS,
) -> str:
    """Clips a CLI error message or stderr capture to a few readable lines."""
    lines = [line.strip() for line in str(text).splitlines() if line.strip()]
    if not lines:
        return ""
    clipped = "\n".join(lines[:max_lines])
    if len(lines) > max_lines:
        clipped += "\n..."
    if len(clipped) > max_chars:
        clipped = clipped[: max_chars - 3].rstrip() + "..."
    return clipped

def extract_pi_text_blocks(content: Any) -> List[str]:
    """Extracts non-empty text chunks from a Pi assistant message's `content` field."""
    parts: List[str] = []
    if isinstance(content, str) and content:
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                txt = block.get("text", "")
                if txt:
                    parts.append(txt)
            elif isinstance(block, str) and block:
                parts.append(block)
    return parts


def log(msg: str):
    print(f"[Shadow Cursor] {msg}", flush=True)

class BaseCliSession:
    """
    A resident CLI process that answers prompts one at a time.
    Subclasses provide the command, the stdin payload and the stdout event handling.
    """
    ready_on_spawn = False  # True when the CLI accepts input without announcing readiness first
    permission_problem: Optional[re.Pattern] = None  # stderr lines matching this are logged as denials
    turns_per_session = 0   # Restart the process after this many turns; 0 = never
    # #038 O4a: False for orchestration sessions (workers, the orchestrator). Then an exit, a turn
    # timeout or cancel_all() never starts a new process: the session ends and _on_process_lost()
    # reports it, because who restarts a worker (and with what brief) is the scheduler's decision
    # (plan §2 "Process death has an owner"). The frontline sessions keep True.
    auto_restart = True

    # #162a: a CLI that exits before it proves ready is started at most twice (one retry)
    # for the waiting prompts, then every waiting prompt fails with the CLI's own message.
    MAX_START_ATTEMPTS = 2

    def __init__(self, name: str, signals: EngineSignals, config: EngineConfig = ENGINE_CONFIG):
        self.name = name
        self.signals = signals
        self.config = config
        self.proc: Optional[subprocess.Popen] = None
        self.is_ready = False
        self.reader_thread: Optional[threading.Thread] = None
        self.lock = threading.RLock()
        self.pending: collections.deque = collections.deque()
        self.current: Optional[CliTurn] = None
        self.watchdog: Optional[threading.Timer] = None
        self.spawned_at = 0.0
        self.stopping = False
        self.had_process = False  # a process was spawned at least once (auto_restart False: never again by submit)
        self.turns_in_session = 0
        self.generation = 0
        self.last_start_error: Optional[str] = None  # Why the last start() could not spawn, if it couldn't
        self._proc_states: Dict[subprocess.Popen, _ProcState] = {}
        self._start_failures = 0
        self._cancel_gen = 0
        self._exiting_proc: Optional[subprocess.Popen] = None  # proc whose _on_exit() owns a pre-ready wait/stderr join (#162a)
        self._exiting_turn: Optional[CliTurn] = None  # unanswered turn held across _on_exit()'s wait (#162a)

    # ---- subclass hooks --------------------------------------------------

    @property
    def model(self) -> str:
        """The model this engine answers with, as the transcript records it (#032)."""
        raise NotImplementedError

    @property
    def effort(self) -> Optional[str]:
        """Reasoning effort where the CLI has one; None where the tier is part of the model name."""
        return None

    def _command(self) -> List[str]:
        raise NotImplementedError

    def _workspace_dir(self) -> str:
        raise NotImplementedError

    def _prepare_environment(self) -> Dict[str, str]:
        """Writes the engine's profile and returns environment overrides for the process (#017)."""
        return {}

    def _filter_environment(self, env: Dict[str, str]) -> Dict[str, str]:
        """A hook called after merging os.environ and _prepare_environment() to allow
        subclasses to adjust or remove keys (decision 10). A no-op here."""
        return env

    def _payload(self, turn: CliTurn) -> Dict[str, Any]:
        raise NotImplementedError

    def _handle_event(self, proc: subprocess.Popen, data: Dict[str, Any]):
        raise NotImplementedError

    def _on_raw_line(self, line: str):
        """Every non-empty stdout line, stripped, before it is parsed (#038 O4a: a worker's
        transcript). A no-op here."""

    def _on_process_lost(self, reason: str):
        """With auto_restart False: the process is gone and the session has ended without a
        restart. `reason` is "exit", "timeout" or "cancelled". Never called after an explicit
        stop(). A no-op here."""

    # ---- outcomes --------------------------------------------------------

    def _emit_done(self, context: Optional[TurnContext], text: str):
        """The turn's one success. Labels the context first, so the transcript knows how it ended."""
        if context is not None:
            context.outcome = OUTCOME_ANSWERED
        self.signals.done_received.emit(self.name, text, context)

    def _mark_proc_ready(self, proc: subprocess.Popen):
        """Records that `proc` proved it started cleanly; resets the startup failure count."""
        with self.lock:
            if proc is not self.proc:
                return
            state = self._proc_states.get(proc)
            if state is not None:
                state.was_ready = True
            self._start_failures = 0
            self.last_start_error = None

    def _record_result_error(self, proc: subprocess.Popen, error: Optional[str]):
        """Stores a CLI `result` error on `proc` for pre-ready failure reporting (#162a)."""
        if not error:
            return
        text = str(error).strip()
        if not text:
            return
        with self.lock:
            state = self._proc_states.get(proc)
            if state is not None and not state.result_error:
                state.result_error = text

    def _build_start_error(self, state: Optional[_ProcState], code: Optional[int]) -> str:
        """Builds a short startup error preferring the CLI's result error, then stderr, then exit code."""
        if state is not None and state.result_error:
            msg = _format_cli_error(state.result_error)
            if msg:
                return f"{self.name} failed to start: {msg}"
        if state is not None and state.stderr_lines:
            msg = _format_cli_error("\n".join(list(state.stderr_lines)))
            if msg:
                return f"{self.name} failed to start: {msg}"
        return f"{self.name} exited before it was ready (code {code})."

    def _emit_error(self, context: Optional[TurnContext], text: str, outcome: str = OUTCOME_ERROR):
        if context is not None:
            context.outcome = outcome
        self.signals.error_received.emit(self.name, text, context)

    # ---- lifecycle -------------------------------------------------------

    def start(self):
        with self.lock:
            if self.stopping or self._exiting_proc is not None:
                return
            if self.proc is not None:
                if self.proc.poll() is None:
                    return
                # Dead proc replaced directly: drop its state so _proc_states never leaks (#162a).
                self._proc_states.pop(self.proc, None)
            workspace = self._workspace_dir()
            os.makedirs(workspace, exist_ok=True)
            cmd = self._command()
            self.is_ready = False
            self.spawned_at = time.time()
            self.turns_in_session = 0
            self.generation += 1
            try:
                # A profile that cannot be written must not fall back to the user's own CLI setup
                env = dict(os.environ, **self._prepare_environment())
                env = self._filter_environment(env)
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                    cwd=workspace,
                    env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            except Exception as e:
                log(f"{self.name}: failed to prepare its profile or spawn {cmd[0]}: {e}")
                self.last_start_error = str(e)
                failed = list(self.pending)
                self.pending.clear()
                for turn in failed:
                    self._emit_error(turn.context, f"Failed to start {self.name}: {e}")
                self._emit_queue()
                return

            state = _ProcState()
            self._proc_states[proc] = state
            self.proc = proc
            self.had_process = True
            self.last_start_error = None
            self.is_ready = self.ready_on_spawn
            self.reader_thread = threading.Thread(target=self._stdout_loop, args=(proc,), daemon=True)
            self.reader_thread.start()
            stderr_thread = threading.Thread(target=self._stderr_loop, args=(proc, state), daemon=True)
            state.stderr_thread = stderr_thread
            stderr_thread.start()
            log(f"{self.name}: starting session in {workspace}")
            self._pump()

    def stop(self):
        with self.lock:
            self.stopping = True
            self._cancel_gen += 1
            self._cancel_watchdog()
            proc = self.proc
            self.proc = None
            self.is_ready = False
            if proc is not None:
                self._proc_states.pop(proc, None)
        self._kill(proc)

    def suspend(self) -> bool:
        """
        Frees the process while keeping the session usable, unlike stop() which retires it
        for good. The next prompt starts a fresh process, paying a cold start once (#018 AC #2).

        Refuses while a turn is running or queued: a resident engine is only idle memory when
        it has nothing to do, and dropping queued work to save memory is not a trade worth making.
        Returns True when a process was actually released.
        """
        with self.lock:
            if self.stopping or self.current is not None or self.pending:
                return False
            proc = self.proc
            if proc is None:
                return False
            self.proc = None
            self.is_ready = False
            self._proc_states.pop(proc, None)
            self._cancel_watchdog()
        self._kill(proc)
        log(f"{self.name}: suspended while inactive; the next prompt will start it again")
        return True

    def cancel_all(self):
        """Drops the running turn and everything queued, then restarts the CLI (neither has an in-band
        interrupt). With auto_restart False the session ends instead, and _on_process_lost("cancelled")
        reports it."""
        with self.lock:
            turn = self.current or self._exiting_turn
            self.current = None
            self._exiting_turn = None
            dropped = list(self.pending)
            self.pending.clear()
            self._cancel_watchdog()
            proc = self.proc
            self.proc = None
            self.is_ready = False
            state = self._proc_states.pop(proc, None) if proc is not None else None
            in_pre_ready_retry = (self._start_failures > 0 or self._exiting_proc is not None) and (state is None or not state.was_ready)
            self._start_failures = 0
            self._cancel_gen += 1
            stopped = self.stopping
            if not self.auto_restart:
                self.stopping = True  # the session has ended: start() and submit() no longer spawn
        self._kill(proc)
        log(f"{self.name}: cancelled by user, " + ("restarting session" if (self.auto_restart and not in_pre_ready_retry)
                                                   else ("stopping retry" if self.auto_restart else "session ended"))
            + (f" ({len(dropped)} queued prompt(s) dropped)" if dropped else ""))
        if turn and not turn.answered:
            self._emit_error(turn.context, "Cancelled.", OUTCOME_CANCELLED)
        # Queued prompts never reached the CLI and have no answer to show, but they were
        # submitted, so they still get a record (#032)
        self._discard(dropped)
        if self.auto_restart and not in_pre_ready_retry:
            self.start()
        elif not self.auto_restart and not stopped:
            self._on_process_lost("cancelled")

    def _discard(self, dropped: List[CliTurn]):
        """Records queued prompts that will never reach the CLI (#032), then publishes the queue length."""
        for queued in dropped:
            queued.context.outcome = OUTCOME_CANCELLED
            self.signals.turn_discarded.emit(self.name, queued.context)
        self._emit_queue()

    @staticmethod
    def _kill(proc: Optional[subprocess.Popen]):
        if not proc:
            return
        try:
            proc.kill()
        except Exception as exc:  # noqa: BLE001 -- best-effort process kill during teardown
            log_once(f"cli_session: failed to kill process: {exc}")

    # ---- sending ---------------------------------------------------------

    def submit(self, context: TurnContext) -> bool:
        lost = None
        with self.lock:
            if not self.auto_restart and self.proc is not None and self.proc.poll() is not None:
                # #038 O4a: the process has exited but the reader thread hasn't reached _on_exit
                # yet (or never will, if a grandchild still holds the pipe). A session that never
                # restarts must not spawn a fresh, blank process here: the prompt is refused and
                # the loss is reported now, once -- _on_exit detaches the process, so the reader's
                # own _on_exit for it later returns early.
                lost = self.proc
            else:
                self.pending.append(CliTurn(context=context))
                if self._exiting_proc is None:
                    reader_alive = self.reader_thread is not None and self.reader_thread.is_alive()
                    if not self.proc or (self.proc.poll() is not None and not reader_alive):
                        if self.auto_restart or not self.had_process:
                            self.start()
                        # else: a process existed and none is attached (a recycle between its detach
                        # and its start()): the turn waits in the queue for that start(), and nothing
                        # is spawned here.
                    # For auto_restart=True with a dead self.proc whose reader thread is still alive,
                    # leave it for _stdout_loop's _on_exit() so the attempt is counted and
                    # _proc_states is not leaked (#162a).
                self._pump()
                self._emit_queue()
        if lost is not None:
            log(f"{self.name}: the process has exited; a prompt was refused (no restart)")
            self._on_exit(lost)
            return False
        return True

    def send(self, prompt: str) -> bool:
        return self.submit(TurnContext(prompt=prompt))

    def is_busy(self) -> bool:
        with self.lock:
            return self.current is not None or self._exiting_turn is not None or bool(self.pending)

    def _pump(self):
        """Writes the next queued prompt if the CLI is ready and idle. Caller holds the lock."""
        while not self.current and self.pending and self.is_ready and self.proc and self.proc.poll() is None:
            turn = self.pending.popleft()
            turn.context.generation = self.generation
            try:
                payload = json.dumps(self._payload(turn)) + "\n"
            except Exception as e:
                # Payload construction failure is NOT a dead process: fail this turn now and keep going (#162a).
                log(f"{self.name}: failed to build prompt payload: {e}")
                self._emit_error(turn.context, f"Could not send prompt to {self.name}: {e}")
                self._emit_queue()
                continue
            try:
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except Exception as e:
                # On a ready_on_spawn process that has not proven ready yet, a write failure means
                # it died at start: re-queue the turn so _on_exit can retry once or surface stderr.
                state = self._proc_states.get(self.proc)
                if self.auto_restart and self.ready_on_spawn and state is not None and not state.was_ready:
                    log(f"{self.name}: failed to write prompt before ready, deferring to exit handler: {e}")
                    self.pending.appendleft(turn)
                    return
                # A dead process is restarted by the exit handler; this turn cannot be retried safely
                log(f"{self.name}: failed to write prompt: {e}")
                self._emit_error(turn.context, f"Could not send prompt to {self.name}: {e}")
                self._emit_queue()
                return
            self._begin_turn(turn)
            return

    def _begin_turn(self, turn: CliTurn):
        """Marks `turn` active, arms its watchdog, and notifies listeners."""
        turn.started_at = time.time()
        self.current = turn
        self._arm_watchdog(turn)
        self.signals.turn_started.emit(self.name, turn.context)
        self.signals.status_changed.emit(self.name, "Thinking...")
        self._emit_queue()

    def _emit_queue(self):
        self.signals.queue_changed.emit(self.name, len(self.pending))

    # ---- timeout ---------------------------------------------------------

    def _arm_watchdog(self, turn: CliTurn):
        self._cancel_watchdog()
        self.watchdog = threading.Timer(self.config.turn_timeout_sec, self._on_timeout, args=(turn,))
        self.watchdog.daemon = True
        self.watchdog.start()

    def _cancel_watchdog(self):
        if self.watchdog:
            self.watchdog.cancel()
            self.watchdog = None

    def _on_timeout(self, turn: CliTurn):
        with self.lock:
            if self.current is not turn:
                return
            self.current = None
            self.watchdog = None
            proc = self.proc
            self.proc = None
            self.is_ready = False
            if proc is not None:
                self._proc_states.pop(proc, None)
            stopped = self.stopping
            dropped: List[CliTurn] = []
            if not self.auto_restart:
                self.stopping = True  # the session has ended: start() and submit() no longer spawn
                dropped = list(self.pending)
                self.pending.clear()
        log(f"{self.name}: no result after {self.config.turn_timeout_sec:.0f}s "
            f"(tools so far: {turn.tools or 'none'}), "
            + ("restarting session" if self.auto_restart else "session ended"))
        self._kill(proc)
        if not turn.answered:
            restarted = f" Restarted {self.name}." if self.auto_restart else ""
            self._emit_error(turn.context,
                             f"No answer after {self.config.turn_timeout_sec:.0f}s.{restarted}",
                             OUTCOME_TIMEOUT)
        if self.auto_restart:
            self.start()
            self._emit_queue()
            return
        self._discard(dropped)
        if not stopped:
            self._on_process_lost("timeout")

    # ---- reading ---------------------------------------------------------

    def _stderr_loop(self, proc: subprocess.Popen, state: Optional[_ProcState] = None):
        if proc.stderr is None:
            return
        for line in proc.stderr:
            line = line.strip()
            if line:
                if state is not None:
                    state.stderr_lines.append(line)
                # Headless permission denials and startup failures only show up here
                if self.permission_problem and self.permission_problem.search(line):
                    log(f"{self.name}: PERMISSION DENIED (stderr): {line[:300]}")
                else:
                    log(f"{self.name} stderr: {line[:300]}")

    def _stdout_loop(self, proc: subprocess.Popen):
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            self._on_raw_line(line)
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            self._handle_event(proc, data)
        self._on_exit(proc)

    def _current_turn_for(self, proc: subprocess.Popen) -> Optional[CliTurn]:
        with self.lock:
            if proc is not self.proc:
                return None
            return self.current

    def _answer_early(self, proc: subprocess.Popen, text: str):
        """Shows the answer before `result` arrives; the queue still waits for `result`."""
        turn = self._current_turn_for(proc)
        if turn and not turn.answered:
            turn.answered = True
            log(f"{self.name}: answer ready after {time.time() - turn.started_at:.1f}s")
            self._emit_done(turn.context, text)

    def _complete_turn(self, proc: subprocess.Popen, response: Optional[str], error: Optional[str], summary: str = ""):
        """Ends the current turn at its `result` event: emit the outcome, recycle if due, send the next prompt."""
        with self.lock:
            if proc is not self.proc:
                return
            turn = self.current
            self.current = None
            self._cancel_watchdog()
            if error is None:
                state = self._proc_states.get(proc)
                if state is not None:
                    state.was_ready = True
                self._start_failures = 0
                self.last_start_error = None
            if turn is not None:
                self.turns_in_session += 1
            # Detach a process due for recycling in the same critical section, so a prompt
            # submitted right now cannot be written to the process that is about to be killed
            recycle_proc = None
            if turn is not None and self.turns_per_session and self.turns_in_session >= self.turns_per_session and not self.stopping:
                log(f"{self.name}: {self.turns_in_session} turns in this session, starting a fresh one")
                recycle_proc = self.proc
                self.proc = None
                self.is_ready = False
                self._proc_states.pop(recycle_proc, None)

        if turn:
            outcome = "failed" if error is not None else "done"
            log(f"{self.name}: turn {outcome} in {time.time() - turn.started_at:.1f}s, "
                f"{turn.model_calls} model call(s), tools={turn.tools or 'none'}" + (f", {summary}" if summary else ""))
            if not turn.answered:
                if error is not None:
                    self._emit_error(turn.context, error)
                else:
                    self._emit_done(turn.context, response or "")

        if recycle_proc:
            self._kill(recycle_proc)
            self.start()

        with self.lock:
            self._pump()
            self._emit_queue()

    def _on_exit(self, proc: subprocess.Popen):
        with self.lock:
            if proc is not self.proc:
                return  # Replaced by a restart, recycle, cancel or stop
            code = proc.poll()
            state = self._proc_states.pop(proc, None)
            was_ready = state.was_ready if state is not None else self.is_ready
            self.proc = None
            self.is_ready = False
            self._cancel_watchdog()
            turn = self.current
            self.current = None
            stopped = self.stopping
            cancel_gen = self._cancel_gen
            dropped: List[CliTurn] = []
            if not self.auto_restart:
                self.stopping = True  # the session has ended: start() and submit() no longer spawn
                dropped = list(self.pending)
                self.pending.clear()
            elif not was_ready and not stopped:
                # Count the failure before releasing the lock so a racing submit() cannot bypass the cap.
                self._start_failures += 1
                failures = self._start_failures
                self._exiting_proc = proc
                # Keep an unanswered turn accounted for across the unlocked wait/stderr join so
                # is_busy() stays True and cancel_all() (direct or via EnginePool) handles it (#162a).
                if turn is not None and not turn.answered:
                    self._exiting_turn = turn
                    turn = None

        if self.auto_restart and not was_ready and not stopped:
            try:
                if code is None:
                    try:
                        code = proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
                stderr_thread = state.stderr_thread if state is not None else None
                if stderr_thread is not None and stderr_thread is not threading.current_thread():
                    stderr_thread.join(timeout=1.0)
                reason = self._build_start_error(state, code)
            except BaseException:
                with self.lock:
                    if self._exiting_proc is proc:
                        self._exiting_proc = None
                        self._exiting_turn = None
                raise
            log(f"{self.name}: process exited before ready (code {code}): {reason}")
            to_fail: List[CliTurn] = []
            with self.lock:
                if self._exiting_proc is not proc:
                    return
                self._exiting_proc = None
                held_turn = self._exiting_turn
                self._exiting_turn = None
                if self.stopping or self._cancel_gen != cancel_gen:
                    # If a new prompt arrived after cancel while _exiting_proc deferred spawning, start it.
                    if not self.stopping and self.pending and self.proc is None:
                        self.start()
                    return
                self.last_start_error = reason
                has_waiting = bool(self.pending) or (held_turn is not None and not held_turn.answered)
                if not has_waiting:
                    if failures >= self.MAX_START_ATTEMPTS:
                        self._start_failures = 0
                    self._emit_queue()
                    return
                if failures < self.MAX_START_ATTEMPTS:
                    if held_turn is not None and not held_turn.answered:
                        self.pending.appendleft(held_turn)
                    # Call start() under self.lock so cancel_all() cannot race between the check and spawn (#162a).
                    self.start()
                    return
                if held_turn is not None and not held_turn.answered:
                    to_fail.append(held_turn)
                to_fail.extend(self.pending)
                self.pending.clear()
                # Reset so the next prompt is not stuck and tries again with current settings.
                self._start_failures = 0
            for failed_turn in to_fail:
                self._emit_error(failed_turn.context, reason)
            self._emit_queue()
            return

        log(f"{self.name}: process exited (code {code})")
        if turn and not turn.answered:
            self._emit_error(turn.context, f"{self.name} exited before answering (code {code}).")
        if self.auto_restart:
            if not stopped:
                with self.lock:
                    restart = bool(self.pending) and not self.stopping and self._cancel_gen == cancel_gen
                if restart:
                    self.start()
            self._emit_queue()
        if not self.auto_restart:
            self._discard(dropped)
            if not stopped:
                self._on_process_lost("exit")

class PiSession(BaseCliSession):
    """
    Resident Pi session (Ollama).
    Protocol:
      in   {"type":"prompt", "message":"...", "images":[b64]}
      out  {"type":"message_update", "assistantMessageEvent":{"type":"text_delta", "text":"..."}} / {"type":"result"}
    PiSesssion uses screenshot pixels for pointing coordinates and has no tools.
    Runs under its own isolated profile (PI_CODING_AGENT_DIR) and is restarted every N turns.
    """
    ready_on_spawn = True

    def __init__(self, signals: EngineSignals, config: EngineConfig = ENGINE_CONFIG):
        super().__init__("pi", signals, config)
        self.turns_per_session = config.pi_turns

    @property
    def model(self) -> str:
        return self.config.pi_model

    @property
    def effort(self) -> Optional[str]:
        return self.config.pi_effort
    
    @staticmethod
    def _kill(proc: Optional[subprocess.Popen]):
        if not proc:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            proc.kill()
        except Exception as exc:  # noqa: BLE001 -- best-effort process tree kill during teardown
            log_once(f"cli_session: failed to kill pi process: {exc}")

    def _command(self) -> List[str]:
        # CreateProcess only appends .exe; npm installs pi as pi.cmd, so resolve it via PATHEXT
        pi = shutil.which(self.config.pi_bin) or self.config.pi_bin
        provider = getattr(self.config, "pi_provider", None) or "ollama"
        return [
            pi,
            "--mode", "rpc",
            "--provider", provider,
            "--model", self.config.pi_model,
            "--no-context-files",
            "--no-skills",
            "--no-extensions",
            "--no-prompt-templates",
            "--no-session",
            "--offline",
            "--system-prompt", PI_POINTING_RULES,
            "--no-tools",
        ]

    def _workspace_dir(self) -> str:
        return os.path.join(self.config.profiles_dir, "pi")

    def _prepare_environment(self) -> Dict[str, str]:
        env = prepare_pi_profile(self.config)
        if self.config.pi_ollama_endpoint:
            env["OLLAMA_HOST"] = self.config.pi_ollama_endpoint
        return env

    def _complete_turn(self, proc: subprocess.Popen, response: Optional[str], error: Optional[str], summary: str = ""):
        super()._complete_turn(proc, response, with_ollama_hint(error, self.config), summary)

    def _payload(self, turn: CliTurn) -> Dict[str, Any]:
        images = []
        if turn.context.capture:
            with open(turn.context.capture.path, "rb") as f:
                b64_str = base64.standard_b64encode(f.read()).decode("ascii")
                images.append({
                    "type": "image",
                    "data": b64_str,
                    "mimeType": "image/jpeg",
                })
        exchange_id = getattr(turn.context, "exchange_id", None) or uuid.uuid4().hex
        message = build_pi_turn_message(turn.context.prompt, turn.context.capture)
        return {
            "id": f"req_{exchange_id}",
            "type": "prompt",
            "message": message,
            "images": images,
        }

    def _handle_event(self, proc: subprocess.Popen, data: Dict[str, Any]):
        event_type = data.get("type")
        if event_type == "response":
            self._handle_response(proc, data)
        elif event_type in ("agent_start", "turn_start"):
            self._mark_proc_ready(proc)
        elif event_type == "message_update":
            self._handle_message_update(proc, data)
        elif event_type == "message_end":
            self._handle_message_end(proc, data)
        elif event_type == "agent_settled":
            self._handle_agent_settled(proc, data)
        elif event_type == "result":
            self._handle_result(proc, data)

    def _handle_response(self, proc: subprocess.Popen, data: Dict[str, Any]) -> None:
        if data.get("command") != "prompt":
            return
        if data.get("success") is False:
            if data.get("error"):
                self._record_result_error(proc, str(data.get("error")))
            error = data.get("error") or "Prompt rejected by Pi"
            self._complete_turn(proc, None, str(error))
        elif data.get("success") is True:
            self._mark_proc_ready(proc)

    def _handle_message_update(self, proc: subprocess.Popen, data: Dict[str, Any]) -> None:
        ev = data.get("assistantMessageEvent") or {}
        ev_type = ev.get("type")
        if ev_type == "text_delta" or not ev_type:
            text = ev.get("delta") or ev.get("text") or ""
            if text:
                self.signals.chunk_received.emit(self.name, text)
                turn = self._current_turn_for(proc) or self.current
                if turn:
                    turn.response_chunks.append(text)
        elif ev_type in ("thinking_delta", "thinking_start", "thinking_end", "text_end"):
            pass

    def _handle_message_end(self, proc: subprocess.Popen, data: Dict[str, Any]) -> None:
        msg = data.get("message") or {}
        if msg.get("role") != "assistant":
            return
        turn = self._current_turn_for(proc) or self.current
        if msg.get("stopReason") == "error":
            err_msg = msg.get("errorMessage") or data.get("errorMessage") or msg.get("error")
            if turn:
                turn.error = str(err_msg or "assistant error")
            if err_msg:
                self._record_result_error(proc, str(err_msg))
        if turn and not turn.response_chunks:
            turn.response_chunks.extend(extract_pi_text_blocks(msg.get("content") or []))

    def _handle_agent_settled(self, proc: subprocess.Popen, data: Dict[str, Any]) -> None:
        turn = self._current_turn_for(proc) or self.current
        recorded_error = turn.error if turn else None
        if data.get("aborted"):
            self._complete_turn(proc, None, "Pi execution aborted")
        elif recorded_error:
            self._complete_turn(proc, None, recorded_error)
        else:
            accumulated = "".join(turn.response_chunks).strip() if turn else ""
            self._complete_turn(proc, accumulated, None)

    def _handle_result(self, proc: subprocess.Popen, data: Dict[str, Any]) -> None:
        result = data.get("result") or {}
        status = result.get("status")
        response = (result.get("response") or "").strip()
        if status == "SUCCESS":
            self._complete_turn(proc, response, None)
            return
        if result.get("error"):
            self._record_result_error(proc, str(result.get("error")))
        reason = result.get("error") or status or "unknown error"
        log(f"pi: TURN FAILED ({status}): {reason}")
        self._complete_turn(proc, None, str(reason)[:300])

    def _on_raw_line(self, line: str):
        if "agent_settled" in line:
            log(f"pi: agent settled")

class AgySession(BaseCliSession):
    """
    Resident agy session.
    Protocol (agy >= 1.1.22, see agy-session.js of an earlier bot project):
      in   {"event":"user","message":{"role":"user","content":"..."}}
      out  {"event":"init"} / {"event":"step_update"} / {"event":"result"}
    agy stream-json takes text only, so the screenshot is passed as a file path the model opens.
    agy runs in its own profile without --dangerously-skip-permissions: it may open files in
    its working folder (where the screenshot is) and nothing else (#017, internal notes).
    """
    # agy writes every log line with this prefix whatever its severity; real severity is the glog letter
    _GLOG_ERROR = re.compile(r"\bE\d{4} \d{2}:\d{2}:\d{2}\.\d+\s+\d+\s+\S+\]\s*(.+)$")
    # Ported from agy-session.js of an earlier bot project _notePermissionProblem
    permission_problem = re.compile(r"auto-denied|permission check failed|denied permission", re.IGNORECASE)
    _GENERIC_LOG_ERRORS = re.compile(
        r"run ended with error|Agent execution terminated due to error|not logged into Antigravity|Clearcut responded"
    )

    def __init__(self, signals: EngineSignals, config: EngineConfig = ENGINE_CONFIG):
        super().__init__("agy", signals, config)
        self.conversation_id: Optional[str] = None
        # `denied_actions` in each result lists every denial so far in this process, not just this turn's
        self.denials_seen = 0

    @property
    def model(self) -> str:
        return self.config.agy_model  # The tier (flash-medium) is part of the model name, so no effort

    def _command(self) -> List[str]:
        return [
            self.config.agy_bin,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model", self.config.agy_model,
        ]

    def _workspace_dir(self) -> str:
        return self.config.workspace_dir

    def _prepare_environment(self) -> Dict[str, str]:
        return prepare_agy_profile(self.config)

    def _payload(self, turn: CliTurn) -> Dict[str, Any]:
        message = build_agy_turn_message(turn.context.prompt, turn.context.capture)
        return {"event": "user", "message": {"role": "user", "content": message}}

    def _handle_event(self, proc: subprocess.Popen, data: Dict[str, Any]):
        event = data.get("event")
        if event == "init":
            with self.lock:
                if proc is not self.proc:
                    return
                self.is_ready = True
                self.denials_seen = 0
                state = self._proc_states.get(proc)
                if state is not None:
                    state.was_ready = True
                self._start_failures = 0
                self.last_start_error = None
                self.conversation_id = data.get("conversation_id")
                mode = (data.get("init") or {}).get("permission_mode", "unknown")
                log(f"agy: ready in {time.time() - self.spawned_at:.1f}s "
                    f"(model {self.config.agy_model}, conversation {self.conversation_id}, permission_mode={mode})")
                if mode == "always-proceed":
                    log("agy: WARNING: tools are auto-approved (permission_mode=always-proceed); "
                        "the profile or command no longer restricts them")
                self._pump()
        elif event == "step_update":
            self._on_step(proc, data.get("step_update") or {})
        elif event == "result":
            result = data.get("result") or {}
            status = result.get("status")
            denied = self._new_denials(proc, result.get("denied_actions"))
            # agy lists each kind of denial once per process, so a repeat only shows as a tool that never finished
            blocked = self._unfinished_tools(proc)
            turn = self._current_turn_for(proc)
            blocked += [n for n in (turn.denied_tools if turn else []) if n not in blocked]
            response = (result.get("response") or "").strip()
            if status == "SUCCESS" and not response and (denied or blocked):
                # A denied tool ends the turn with no text; say why instead of showing nothing
                names = ", ".join(blocked or denied)
                self._complete_turn(proc, None, f"AGY tried to use {names}, which Shadow Cursor blocks.")
            elif status == "SUCCESS":
                self._complete_turn(proc, response, None)
            else:
                detail = self._last_agy_log_error()
                result_err = result.get("error")
                reason = result_err or status or "unknown error"
                log(f"agy: TURN FAILED ({status}): {reason}" + (f" | agy log: {detail}" if detail else ""))
                # Prefer a real error message for startup failure reporting; bare status lets stderr win.
                self._record_result_error(proc, detail or result_err)
                self._complete_turn(proc, None, detail or reason)

    def _unfinished_tools(self, proc: subprocess.Popen) -> List[str]:
        turn = self._current_turn_for(proc)
        if not turn or not turn.unfinished_tools:
            return []
        names = list(dict.fromkeys(turn.unfinished_tools.values()))
        log(f"agy: PERMISSION DENIED (never ran: {', '.join(names)})")
        return names

    def _new_denials(self, proc: subprocess.Popen, denied_actions: Any) -> List[str]:
        """Logs the denials this turn added to agy's running list and returns their tool names."""
        if not isinstance(denied_actions, list):
            return []
        with self.lock:
            if proc is not self.proc:
                return []
            if len(denied_actions) < self.denials_seen:
                self.denials_seen = 0  # list restarted; treat everything as new
            fresh = denied_actions[self.denials_seen:]
            self.denials_seen = len(denied_actions)
        names = []
        for item in fresh:
            action = item.get("action") if isinstance(item, dict) else item
            display = item.get("display_name") if isinstance(item, dict) else None
            log(f"agy: PERMISSION DENIED ({action} / {display})")
            name = display or action or "a tool"
            if name not in names:
                names.append(str(name))
        return names

    def _on_step(self, proc: subprocess.Popen, step: Dict[str, Any]):
        turn = self._current_turn_for(proc)
        if not turn:
            return

        step_type = step.get("step_type")
        state = step.get("state")
        elapsed = time.time() - turn.started_at

        if step_type == "tool":
            tool_name = step.get("tool_name") or "tool"
            tool_info = step.get("tool_info") or {}
            step_key = step.get("step_index")
            if state == "ACTIVE" and step_key not in turn.announced_steps:
                turn.announced_steps.add(step_key)
                turn.unfinished_tools[step_key] = tool_name
                turn.tools.append(tool_name)
                params = tool_info.get("parameters") or {}
                log(f"agy:   {elapsed:5.1f}s -> {tool_name} {json.dumps(params)[:160]}")
                self.signals.status_changed.emit("agy", self._describe_tool(tool_name, params))
            # agy 1.2.9 ends a denied tool in state ERROR with the reason in tool_info.error
            # (internal notes §3): it finished, with an error, rather than
            # "never ran".
            if state in ("DONE", "ERROR"):
                turn.unfinished_tools.pop(step_key, None)
            if state == "ERROR" or (state == "DONE" and tool_info.get("error")):
                err = tool_info.get("error") or {}
                if not isinstance(err, dict):
                    err = {"message": str(err)}
                message = err.get("message") or err.get("type") or "unknown error"
                if self.permission_problem.search(str(message)):
                    log(f"agy: PERMISSION DENIED (tool error, {tool_name}): {str(message)[:200]}")
                    if state == "ERROR" and tool_name not in turn.denied_tools:
                        # Still named in the turn's "which Shadow Cursor blocks" answer, as it was
                        # while an ERROR step counted as a tool that never finished.
                        turn.denied_tools.append(tool_name)
                else:
                    log(f"agy:   tool error ({tool_name}): {str(message)[:200]}")

        elif step_type == "agent_response":
            delta = step.get("text_delta")
            if delta:
                self.signals.chunk_received.emit("agy", delta)
            if state == "DONE":
                turn.model_calls += 1
                usage = step.get("usage") or {}
                log(f"agy:   {elapsed:5.1f}s model call {turn.model_calls} took "
                    f"{float(step.get('duration_seconds') or 0):.1f}s "
                    f"({usage.get('input_tokens', 0)} in, {usage.get('cache_read_tokens', 0)} cached, "
                    f"{usage.get('output_tokens', 0)} out of which {usage.get('thinking_tokens', 0)} thinking)")
                self.signals.status_changed.emit("agy", "Thinking...")

    def _describe_tool(self, tool_name: str, params: Dict[str, Any]) -> str:
        if tool_name == "view_file":
            path = str(params.get("AbsolutePath", ""))
            if os.path.basename(path).startswith("screen-"):
                return "Looking at your screen..."
            return f"Reading {os.path.basename(path) or 'a file'}..."
        if tool_name == "call_mcp_tool":
            return f"Calling {params.get('ServerName', '?')}/{params.get('ToolName', '?')}..."
        return f"Using {tool_name}..."

    def _last_agy_log_error(self) -> Optional[str]:
        """
        agy puts the real reason for a failed turn only in its own log file
        (agy-session.js of an earlier bot project _lastAgyLogError). Several agy processes can
        share the log directory, so only files for this session's workspace are read.
        Every failure path returns None: a diagnostic must never break the session.
        """
        try:
            workspace_marker = f"workspaceDirs=[{self.config.workspace_dir}]".lower()
            candidates = sorted(
                glob.glob(os.path.join(self.config.agy_log_dir, "cli-*.log")),
                key=os.path.getmtime, reverse=True
            )[:10]
            for path in candidates:
                if os.path.getmtime(path) < self.spawned_at - 5:
                    break
                with open(path, "rb") as f:
                    size = os.fstat(f.fileno()).st_size
                    head = f.read(64 * 1024).decode("utf-8", "replace").lower()
                    if workspace_marker not in head:
                        continue
                    f.seek(max(0, size - 64 * 1024))
                    lines = f.read().decode("utf-8", "replace").splitlines()
                start = 0
                for i in range(len(lines) - 1, -1, -1):
                    if "sending message" in lines[i]:
                        start = i
                        break
                for line in reversed(lines[start:]):
                    match = self._GLOG_ERROR.search(line)
                    if match and not self._GENERIC_LOG_ERRORS.search(match.group(1)):
                        return match.group(1).strip()[:300]
                return None
        except Exception as exc:  # noqa: BLE001 -- best-effort diagnostic log scan; fall back to None
            log_once(f"cli_session: could not read agy glog: {exc}")
            return None
        return None

class ClaudeSession(BaseCliSession):
    """
    Resident Claude Code session (internal notes).
    Protocol:
      in   {"type":"user","message":{"role":"user","content":[image block, text block]}}
      out  {"type":"system","subtype":"init"} / {"type":"assistant"} / {"type":"result"}
    No tools and no MCP servers: the screenshot arrives inline, so one model call answers.
    Runs under its own CLAUDE_CONFIG_DIR so the user's CLAUDE.md and plugins stay out (#017);
    that profile needs a one-time login (CLAUDE_LOGIN_COMMAND).
    """
    ready_on_spawn = True  # `init` is only emitted after the first message; stdin buffers until then

    def __init__(self, signals: EngineSignals, config: EngineConfig = ENGINE_CONFIG):
        super().__init__("claude", signals, config)
        self.turns_per_session = config.claude_turns_per_session
        self.logged_init = False
        self.logged_login_hint = False

    @property
    def model(self) -> str:
        return self.config.claude_model

    @property
    def effort(self) -> Optional[str]:
        return self.config.claude_effort

    def _command(self) -> List[str]:
        return [
            self.config.claude_bin,
            "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",  # Required by Claude Code for stream-json output
            "--model", self.config.claude_model,
            "--effort", self.config.claude_effort,
            "--tools", "",
            "--strict-mcp-config",
            # Skip the profile's user settings and the skills/plugins the login syncs into it (#017)
            "--setting-sources", "project,local",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--system-prompt", CLAUDE_POINTING_RULES,
        ]

    def _workspace_dir(self) -> str:
        return self.config.claude_workspace_dir

    def _prepare_environment(self) -> Dict[str, str]:
        return prepare_claude_profile(self.config)

    def start(self):
        self.logged_init = False
        super().start()

    def _payload(self, turn: CliTurn) -> Dict[str, Any]:
        content = build_claude_turn_content(turn.context.prompt, turn.context.capture)
        return {"type": "user", "message": {"role": "user", "content": content}}

    def _handle_event(self, proc: subprocess.Popen, data: Dict[str, Any]):
        event_type = data.get("type")
        if event_type == "system" and data.get("subtype") == "init":
            self._mark_proc_ready(proc)
            if not self.logged_init:
                self.logged_init = True
                log(f"claude: session ready (model {data.get('model')}, effort {self.config.claude_effort})")
        elif event_type == "assistant":
            self._on_assistant(proc, data.get("message") or {})
        elif event_type == "result":
            api_ms = data.get("duration_api_ms")
            usage = data.get("usage") or {}
            summary = (f"api {api_ms} ms, {usage.get('input_tokens', 0)} in, "
                       f"{usage.get('cache_read_input_tokens', 0)} cached, {usage.get('output_tokens', 0)} out")
            if data.get("subtype") == "success" and not data.get("is_error"):
                self._complete_turn(proc, (data.get("result") or "").strip(), None, summary)
            else:
                explicit_reason = data.get("result") or "; ".join(map(str, data.get("errors") or []))
                reason = explicit_reason or data.get("subtype") or "unknown error"
                log(f"claude: TURN FAILED ({data.get('subtype')}): {str(reason)[:300]}")
                if is_claude_not_logged_in(str(reason)):
                    reason = f"Claude isn't signed in for Shadow Cursor yet. Run once: {CLAUDE_LOGIN_COMMAND}"
                    explicit_reason = reason
                    if not self.logged_login_hint:
                        self.logged_login_hint = True
                        log(f"claude: profile {self.config.claude_profile_dir} is not signed in; run {CLAUDE_LOGIN_COMMAND}")
                if explicit_reason:
                    self._record_result_error(proc, str(explicit_reason)[:300])
                else:
                    # Subtype-only pre-ready error: wait briefly for exit so _on_exit() can join
                    # stderr and surface the CLI's own message instead of the bare subtype (#162a).
                    with self.lock:
                        state = self._proc_states.get(proc)
                        defer = (
                            self.auto_restart
                            and not self.stopping
                            and proc is self.proc
                            and state is not None
                            and not state.was_ready
                        )
                    if defer:
                        try:
                            proc.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            pass
                        else:
                            return
                self._complete_turn(proc, None, str(reason)[:300], summary)

    def _on_assistant(self, proc: subprocess.Popen, message: Dict[str, Any]):
        turn = self._current_turn_for(proc)
        if not turn:
            return
        turn.model_calls += 1
        text = "".join(block.get("text", "") for block in message.get("content", []) if block.get("type") == "text").strip()
        for block in message.get("content", []):
            if block.get("type") == "tool_use":
                turn.tools.append(block.get("name") or "tool")
        if text:
            self.signals.chunk_received.emit("claude", text)
            # Reply tags mark a finished answer, so show it without waiting ~1s for `result`
            if parse_reply_tags(text).found_tag:
                self._answer_early(proc, text)

class HermesSession(BaseCliSession):
    """
    Hermes Agent session.
    Hermes is invoked via one-shot stream-json CLI calls for the prompt bar,
    maintaining session continuity via `--resume <session_id>` while preserving
    0 MB idle memory and preventing context bloat by recycling after N turns.
    """
    ready_on_spawn = True

    def __init__(self, signals: EngineSignals, config: EngineConfig = ENGINE_CONFIG):
        super().__init__("hermes", signals, config)
        self.current_session_id: Optional[str] = None
        self.turns_per_session = config.hermes_turns_per_session

    @property
    def model(self) -> str:
        return self.config.hermes_model

    @property
    def effort(self) -> Optional[str]:
        return self.config.hermes_effort

    def _command(self) -> List[str]:
        return [self.config.hermes_bin]

    def _cli_prefix(self) -> List[str]:
        return [self.config.hermes_bin, "chat"]

    def _workspace_dir(self) -> str:
        return self.config.hermes_workspace_dir

    def _prepare_environment(self) -> Dict[str, str]:
        from src.engine_profiles import prepare_hermes_profile
        return prepare_hermes_profile(self.config)

    def _payload(self, turn: CliTurn) -> Dict[str, Any]:
        return {}

    def start(self):
        """Prepares the workspace and marks Hermes ready without spawning a bare interactive process."""
        with self.lock:
            if self.stopping:
                return
            workspace = self._workspace_dir()
            os.makedirs(workspace, exist_ok=True)
            self._prepare_environment()
            if self.generation == 0:
                self.generation += 1
            self.is_ready = True
            log(f"{self.name}: session ready in {workspace}")
            self._pump()

    def suspend(self) -> bool:
        """Suspends the session when switching away to another engine."""
        with self.lock:
            if self.stopping or self.current is not None or self.pending:
                return False
            self.is_ready = False
        log(f"{self.name}: suspended while inactive; the next prompt will start it again")
        return True

    def cancel_all(self):
        with self.lock:
            self.current_session_id = None
            self.turns_in_session = 0
            self.generation += 1
        super().cancel_all()

    def _build_turn_prompt(self, turn: CliTurn) -> str:
        from src.pointing import HERMES_POINTING_RULES
        if turn.context.capture is None:
            no_screen = "No screenshot is available for this question. End with [POINT:none]."
            return f"{HERMES_POINTING_RULES}\n\n{no_screen}\n\nUser question: {turn.context.prompt}"
        return f"{HERMES_POINTING_RULES}\n\nUser question: {turn.context.prompt}"

    def _build_turn_command(self, turn: CliTurn) -> List[str]:
        full_prompt = self._build_turn_prompt(turn)

        cmd = list(self._cli_prefix())
        if self.current_session_id:
            cmd.extend(["--resume", self.current_session_id])

        cmd.extend([
            "-q", full_prompt,
            "--format", "stream-json",
            "-m", self.config.hermes_model,
            "--yolo",
        ])
        if self.config.hermes_effort:
            cmd.extend(["--reasoning", self.config.hermes_effort])
        if turn.context.capture:
            cmd.extend(["--image", turn.context.capture.path])
        return cmd

    def _pump(self):
        with self.lock:
            if self.current or not self.pending or not self.is_ready:
                return
            turn = self.pending.popleft()
            turn.context.generation = self.generation
            self._begin_turn(turn)

        # Build one-shot command
        cmd = self._build_turn_command(turn)

        def run_one_shot():
            try:
                env = dict(os.environ, **self._prepare_environment())
                env = self._filter_environment(env)
                with self.lock:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        bufsize=1,
                        cwd=self._workspace_dir(),
                        env=env,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    )
                    state = _ProcState()
                    self._proc_states[proc] = state
                    self.proc = proc

                # Drain stderr in a background thread so it doesn't block the pipe and logs warnings
                stderr_thread = threading.Thread(target=self._stderr_loop, args=(proc, state), daemon=True)
                state.stderr_thread = stderr_thread
                stderr_thread.start()

                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                        self._handle_event(proc, data)
                    except json.JSONDecodeError:
                        continue

                proc.wait()
                self._on_exit(proc)
            except Exception as e:
                log(f"{self.name}: execution failed: {e}")
                self._emit_error(turn.context, f"Hermes execution failed: {e}")
                with self.lock:
                    self.current = None
                    self.proc = None
                    self._cancel_watchdog()
                    self._pump()
                    self._emit_queue()

        threading.Thread(target=run_one_shot, daemon=True, name="HermesOneShot").start()

    def _on_timeout(self, turn: CliTurn):
        with self.lock:
            if self.current is not turn:
                return
            self.current_session_id = None
            self.turns_in_session = 0
            self.generation += 1
        super()._on_timeout(turn)

    def _on_exit(self, proc: subprocess.Popen):
        with self.lock:
            if proc is not self.proc:
                return
            code = proc.poll()
            state = self._proc_states.pop(proc, None)
            self.proc = None
            self._cancel_watchdog()
            turn = self.current
            self.current = None
            if code != 0:
                # Clear session if the run crashed or resume failed
                if turn is not None or self.current_session_id is not None or self.turns_in_session > 0:
                    self.current_session_id = None
                    self.turns_in_session = 0
                    self.generation += 1
        if turn and not turn.answered and state is not None:
            stderr_thread = state.stderr_thread
            if stderr_thread is not None and stderr_thread is not threading.current_thread():
                stderr_thread.join(timeout=1.0)
        log(f"{self.name}: process exited (code {code})")
        if turn and not turn.answered:
            if state is not None and (state.result_error or state.stderr_lines):
                err_msg = self._build_start_error(state, code)
            else:
                err_msg = f"{self.name} exited before answering (code {code})."
            self._emit_error(turn.context, err_msg)
        with self.lock:
            self._pump()
            self._emit_queue()

    def _handle_event(self, proc, data: Dict[str, Any]):
        event_type = data.get("type")
        sid = data.get("session_id")
        if sid:
            with self.lock:
                self.current_session_id = sid

        if event_type == "text":
            text = data.get("text", "")
            if text:
                self.signals.chunk_received.emit(self.name, text)
        elif event_type == "result":
            if data.get("exit_code", 0) != 0 or data.get("error"):
                err = data.get("error") or f"Hermes exited with code {data.get('exit_code')}"
                if data.get("error"):
                    self._record_result_error(proc, str(data.get("error")))
                with self.lock:
                    if proc is self.proc:
                        self.current_session_id = None
                        self.turns_in_session = -1
                        self.generation += 1
                self._complete_turn(proc, None, err)
            else:
                response = data.get("text", "").strip()
                tokens = data.get("tokens", {})
                duration_ms = data.get("duration_ms", 0)
                summary = f"{duration_ms} ms, {tokens.get('total', 0)} tokens"
                self._complete_turn(proc, response, None, summary)

    def _complete_turn(self, proc: subprocess.Popen, response: Optional[str], error: Optional[str], summary: str = ""):
        with self.lock:
            if proc is self.proc and self.turns_per_session and (self.turns_in_session + 1) >= self.turns_per_session:
                log(f"{self.name}: reached {self.turns_per_session} turns in this session, recycling to prevent context bloat")
                self.current_session_id = None
                self.turns_in_session = -1
                self.generation += 1
        super()._complete_turn(proc, response, error, summary)



class EnginePool:
    """
    Manages resident sessions and routes prompts to the active engine.
    """
    def __init__(self, config: EngineConfig = ENGINE_CONFIG):
        self.signals = EngineSignals()
        self.config = config
        self.engines: Dict[str, BaseCliSession] = {
            "claude": ClaudeSession(self.signals, config),
            "agy": AgySession(self.signals, config),
            "hermes": HermesSession(self.signals, config),
            "pi": PiSession(self.signals, config),
        }
        # Claude by default: ~2 s per pointing answer vs ~60 s on AGY (internal notes). User choice 2026-09-17.
        self.active_engine_key = "claude"
        self._recycle_pending: set[str] = set()

    def start(self):
        """Warms the active engine at app launch so the first prompt does not pay for startup."""
        self.get_active_engine().start()

    def get_active_engine(self) -> BaseCliSession:
        return self.engines[self.active_engine_key]

    def set_active_engine(self, key: str):
        """
        Switches engines, warming the new one. Unless `keep_inactive_engine_resident` is set,
        the engine being left is suspended so only the active one holds memory (#018 AC #2):
        roughly 290 MB for agy or 380 MB for Claude (internal notes).
        The cost is a cold start on the first prompt after a switch.
        """
        if key not in self.engines:
            return
        previous_key = self.active_engine_key
        self.active_engine_key = key
        self.get_active_engine().start()
        if previous_key != key and not self.config.keep_inactive_engine_resident:
            self.engines[previous_key].suspend()

    def toggle_engine(self) -> str:
        keys = list(self.engines.keys())
        idx = keys.index(self.active_engine_key)
        self.set_active_engine(keys[(idx + 1) % len(keys)])
        return self.active_engine_key

    def recycle_when_idle(self, key: str) -> bool:
        if key not in self.engines:
            return False
        session = self.engines[key]
        if not session.is_busy():
            self._recycle_pending.discard(key)
            session.suspend()
            return True
        else:
            self._recycle_pending.add(key)
            return False

    def send_prompt(self, context: TurnContext) -> bool:
        if self.active_engine_key in self._recycle_pending:
            self._recycle_pending.discard(self.active_engine_key)
            active = self.get_active_engine()
            if not active.is_busy():
                active.suspend()
        return self.get_active_engine().submit(context)

    def is_busy(self) -> bool:
        return self.get_active_engine().is_busy()

    def any_busy(self) -> bool:
        """True if any frontline engine has a running or queued prompt."""
        return any(eng.is_busy() for eng in self.engines.values())

    def cancel_active(self):
        self.get_active_engine().cancel_all()

    def cancel_all(self) -> int:
        """Cancels every busy frontline engine without restarting idle ones (#162b)."""
        cancelled = 0
        for eng in self.engines.values():
            if eng.is_busy():
                eng.cancel_all()
                cancelled += 1
        return cancelled

    def shutdown(self):
        for eng in self.engines.values():
            eng.stop()
