"""
The Orchestrator Agent's session: one resident CLI process per ACTIVE run (#038 O6, plan §4
Component F; brief internal notes decision 8).

`OrchestratorSession` is a `WorkerPort` (src/orchestration/ports.py) that `RunHost`
(src/orchestration/orchestrator.py) builds, attaches with `Scheduler.attach_orchestrator` and
starts. It shares the engine code with a worker's session through `worker.AgentSession`: the
command pieces, both engines' stream handling, the denial and not-signed-in reports, the command
hook's start check, `pid()` and the explicit-stop semantics. Like a worker's, it never restarts
itself (`auto_restart = False`): an exit or a turn timeout ends it and is reported to its events.

What is the orchestrator's own:

- its profile, `orchestrator.prepare_orchestrator_profile`, written at its start with its token:
  on Claude the session folder `engines/orchestrator/claude/<run>/` (settings.json, mcp.json,
  roots.json) and the shared agents login as CLAUDE_CONFIG_DIR; on AGY its home
  `engines/orchestrator/agy/<run>/`;
- its command line: on Claude the worker's guardrail flags plus `--add-dir` for each read root and
  no `--max-turns` (`orchestrator.claude_orchestrator_flags`); on AGY the worker's;
- its cwd, the workspace `runs/<run>/orchestrator/`;
- the start check on the hook's roots-file form (`check_claude_command_hook(roots_file=...)`);
- its turn timeout, `OrchestrationConfig.orchestrator_turn_timeout_sec`;
- its transcript: every stream line to `runs/<run>/transcripts/orchestrator.jsonl`, appended
  across sessions, after a header line per session (no token in it: the token is only in the
  profile's MCP config);
- its replies in Chat (live check, issue 8): the final text of the session's first turn, and of
  any turn that dealt with new mail from the user, is posted to the run's Chat as the
  orchestrator's message. Its other turns stay in the transcript and the work log;
- a failed turn (live check, issue 18): an `error` event and an urgent notice quoting the error
  (token blanked, one line, capped), once per distinct error per session. Not signed in files its
  own notice instead; a turn timeout is reported through `on_process_exit`.

Imports PyQt6 (through `cli_session`): `RunHost` imports this module only when it builds a real
session, behind its injectable `session_factory`.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from src.cli_session import EngineSignals, log
from src.engine_profiles import is_claude_not_logged_in
from src.config import BRIDGE_CONFIG, ENGINE_CONFIG, ORCHESTRATION_CONFIG, BridgeConfig, EngineConfig, OrchestrationConfig
from src.orchestration import ledger
from src.orchestration.orchestrator import (
    ORCHESTRATOR_ENGINES,
    OrchestratorSpec,
    claude_orchestrator_flags,
    orchestrator_transcript_path,
    prepare_orchestrator_profile,
    workspace_dir,
)
from src.orchestration.ports import WorkerEvents
from src.orchestration.worker import AgentSession, SessionStartError

AGENT_LABEL = "orchestrator"
# Live check (issue 8): how the orchestrator's replies appear in the run's Chat.
CHAT_SENDER = "Orchestrator"
CHAT_ROLE = "orchestrator"
REPLY_MAX_CHARS = 4000
# Issue 18: how much of a failed turn's error its urgent notice quotes.
TURN_ERROR_MAX_CHARS = 300
TURN_FAILED_NOTICE = (
    "The orchestrator's turn failed: {error}. Its mail waits; restart the orchestrator once that is fixed."
)


class OrchestratorStartError(SessionStartError):
    """OrchestratorSession.start() couldn't launch the process (or the session had already
    ended)."""


class OrchestratorSession(AgentSession):
    """One resident CLI process for `spec.run`'s orchestrator, on `spec.engine`."""

    start_error = OrchestratorStartError
    agent_role = "orchestrator"

    def __init__(
        self,
        spec: OrchestratorSpec,
        events: WorkerEvents,
        *,
        config: OrchestrationConfig = ORCHESTRATION_CONFIG,
        engine_config: EngineConfig = ENGINE_CONFIG,
        signals: Optional[EngineSignals] = None,
        bridge_config: BridgeConfig = BRIDGE_CONFIG,
        hook_check: Optional[Callable[..., Any]] = None,
    ):
        if spec.engine not in ORCHESTRATOR_ENGINES:
            raise ValueError(f"unknown orchestrator engine {spec.engine!r}")
        self.spec = spec
        self.run_id = spec.run.run_id
        self.orchestration_config = config
        self.profile = None  # the OrchestratorProfile, once start() has written it
        self._transcript = None
        self._transcript_done = False
        self._transcript_lock = threading.Lock()
        # Issue 8: the user's mail this session has already answered (read or delivered when it
        # started, or dealt with by a turn whose reply was posted), and whether its first turn
        # (the brief's: start or resume) is still to be posted.
        self._reply_lock = threading.Lock()
        self._answered_mail: set[str] = set()
        self._first_reply_pending = True
        # Issue 18: the (sanitized) errors this session instance has already filed a notice for,
        # so a persistent error doesn't notify again on every mail-triggered turn.
        self._failed_turn_errors: set[str] = set()
        super().__init__(
            f"orchestrator-{self.run_id}", events, spec.engine, spec.run,
            turn_timeout_sec=config.orchestrator_turn_timeout_sec, engine_config=engine_config,
            runs_root=spec.runs_root, signals=signals, bridge_config=bridge_config, hook_check=hook_check,
        )

    # ---- the command line and the environment ---------------------------------

    def _command(self) -> List[str]:
        if self.profile is None:
            raise RuntimeError("the orchestrator's profile isn't written yet")
        if self.engine == "claude":
            return [*self._claude_base_command(), *claude_orchestrator_flags(self.profile)]
        return self._agy_command()

    def _workspace_dir(self) -> str:
        if self.profile is not None:
            return self.profile.workspace
        return str(workspace_dir(self.run_id, runs_root=self.spec.runs_root))

    def _profile_environment(self) -> Dict[str, str]:
        # Called by BaseCliSession.start() right before the spawn, after the start check: the
        # transcript's header for this session goes first, then every stream line after it.
        self._open_transcript()
        return dict(self.profile.env) if self.profile is not None else {}

    def _start_check(self) -> None:
        self._hook_check(roots_file=self.profile.roots_file)

    def start(self) -> None:
        """Writes the profile (with the session's token), then starts as a worker's session does:
        the start check on Claude, the spawn, `on_started` from another thread. Raises
        OrchestratorStartError when the profile can't be written, the check fails or the process
        can't start; the error never carries the token."""
        with self.lock:
            if self.stopping:
                raise self.start_error(f"{self.name}: the session has been stopped or has ended")
        try:
            self.profile = prepare_orchestrator_profile(
                self.spec.run, self.engine, engine_config=self.config, runs_root=self.spec.runs_root,
                worktree_root=self.spec.worktree_root, agent_token=self.spec.agent_token,
                bridge_url=self._bridge_url, list_chores=self.spec.list_chores,
            )
        except Exception as e:  # noqa: BLE001 -- any failure to write the profile refuses the start
            raise self.start_error(
                f"{self.name}: its profile couldn't be written ({type(e).__name__}: {_safe(e, self.spec.agent_token)})"
            ) from None
        with self._reply_lock:
            self._answered_mail = self._user_mail_seen()
            self._first_reply_pending = True
        try:
            super().start()
        except Exception:
            self._close_transcript()
            raise

    def stop(self) -> None:
        super().stop()
        self._close_transcript()

    # ---- replies in Chat (live check, issue 8) --------------------------------------------------

    def _complete_turn(self, proc, response: Optional[str], error: Optional[str], summary: str = ""):
        with self.lock:
            is_current = proc is self.proc and self.current is not None
        if is_current and error is None:
            self._post_reply(response)
        elif is_current and not (self.engine == "claude" and is_claude_not_logged_in(error)):
            # Not signed in files its own notice (AgentSession._report_not_logged_in).
            self._report_turn_failed(error)
        super()._complete_turn(proc, response, error, summary)

    def _report_turn_failed(self, error: str) -> None:
        """Live check (issue 18): a turn that ended in an error reached no one -- the scheduler
        only delivers the next mail. An `error` event and an urgent notice with the error's text
        (token blanked, one line, at most TURN_ERROR_MAX_CHARS), at most once per distinct error
        per session instance. A turn timeout never comes here (cli_session._on_timeout ends the
        session without completing the turn); on_process_exit reports it."""
        text = _one_line(_scrub(error or "unknown error", self.spec.agent_token), TURN_ERROR_MAX_CHARS)
        with self._reply_lock:
            if text in self._failed_turn_errors:
                return
            self._failed_turn_errors.add(text)
        self._event("error", f"{self._agent_label}'s turn failed: {text}")
        try:
            ledger.notify(self.run_id, TURN_FAILED_NOTICE.format(error=text.rstrip(". ")), urgency="urgent",
                          runs_root=self.spec.runs_root)
        except ledger.LedgerError as e:
            log(f"{self.name}: the failed turn's notice wasn't recorded: {e}")

    def _user_mail_seen(self) -> set[str]:
        """The user's mail to the orchestrator that has reached it: delivered or read."""
        try:
            mails = ledger.list_mail(self.run_id, AGENT_LABEL, from_=ledger.USER_SENDER, runs_root=self.spec.runs_root)
        except ledger.LedgerError as e:
            log(f"{self.name}: the user's mail couldn't be listed: {e}")
            return set()
        return {m.id for m in mails if m.read_at or m.delivered_at}

    def _post_reply(self, text: Optional[str]) -> None:
        """Posts the turn's final text to the run's Chat when the turn is the session's first
        (it answers the hand-off or says what it resumed) or it dealt with new mail from the user.
        A turn that ended in an error posts nothing, and leaves the first turn still pending."""
        text = (text or "").strip()
        seen = self._user_mail_seen()
        with self._reply_lock:
            new = seen - self._answered_mail
            first = self._first_reply_pending
            self._first_reply_pending = False
            self._answered_mail |= seen
        if not text or not (first or new):
            return
        text = _scrub(text, self.spec.agent_token)  # N6: the token never reaches Chat
        if len(text) > REPLY_MAX_CHARS:
            text = text[:REPLY_MAX_CHARS].rstrip() + " …"
        try:
            ledger.append_message(self.run_id, CHAT_SENDER, text, role=CHAT_ROLE, channel="run",
                                  runs_root=self.spec.runs_root)
        except ledger.LedgerError as e:
            log(f"{self.name}: its reply wasn't posted to Chat: {e}")

    # ---- the transcript (decision 8) ----------------------------------------

    def transcript_path(self) -> str:
        return str(orchestrator_transcript_path(self.run_id, runs_root=self.spec.runs_root))

    def _open_transcript(self) -> None:
        header = {
            "type": "shadow_cursor_session",
            "agent": AGENT_LABEL,
            "run_id": self.run_id,
            "engine": self.engine,
            "model": self.model,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._transcript_lock:
            if self._transcript is not None or self._transcript_done:
                return
            try:
                path = self.transcript_path()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                self._transcript = open(path, "a", encoding="utf-8", newline="\n")
                self._transcript.write(json.dumps(header) + "\n")
                self._transcript.flush()
            except OSError as e:
                log(f"{self.name}: the transcript couldn't be opened: {e}")
                self._transcript = None

    def _write_transcript(self, line: str) -> None:
        with self._transcript_lock:
            handle = self._transcript
            if handle is None:
                return
            try:
                handle.write(str(line).rstrip("\r\n") + "\n")
                handle.flush()
            except OSError as e:
                log(f"{self.name}: a transcript line wasn't written: {e}")

    def _close_transcript(self) -> None:
        with self._transcript_lock:
            handle, self._transcript = self._transcript, None
            self._transcript_done = True
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _on_raw_line(self, line: str):
        self._write_transcript(line)
        super()._on_raw_line(line)

    def _on_process_lost(self, reason: str):
        self._close_transcript()
        super()._on_process_lost(reason)

    # ---- reporting ------------------------------------------------------------

    @property
    def _agent_label(self) -> str:
        return AGENT_LABEL

    def _event(self, category: str, text: str) -> None:
        # Every event this session records (its finish line quotes a turn's error, a denial the
        # command) has the token blanked, should the CLI ever echo it.
        super()._event(category, _scrub(text, self.spec.agent_token))


def _scrub(text: str, token: Optional[str]) -> str:
    """`text` with the token (should one ever appear in it) blanked out."""
    text = str(text)
    if token:
        text = text.replace(token, "[token]")
    return text


def _safe(error: Exception, token: Optional[str]) -> str:
    """An exception's text with the token (should one ever appear in it) blanked out."""
    return _scrub(str(error), token)


def _one_line(text: str, limit: int) -> str:
    """`text` on one line (every run of whitespace, newlines included, one space), cut to about
    `limit` characters."""
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return text
