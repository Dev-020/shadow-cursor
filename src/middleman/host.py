"""
The middle-man's host (#063 MM1 step 4): starts the session on the first prompt, feeds it one
prompt at a time, stops it after `idle_stop_sec` of nothing to do, and ends it on a cancel, an
engine switch or a loss. Qt-free: importing this module imports no PyQt6 (the real session, which
does, is imported only inside the default `session_factory`, the way RunHost builds an
OrchestratorSession).

What the caller sees:

- `submit(prompt, capture=None, exchange_id=None)` returns `{"queued": True}` or
  `{"refused": "<reason>"}`. The first prompt of a session builds the read access
  (`access.build_read_access`) and the session, starts it, and hands the prompt over once the
  session says it is ready. A start failure is a refusal whose reason has no token or environment
  value; an `AccessError` is passed on as its own message, since it says which folder or line to fix.
- A **listener** (any object with these methods; missing ones are skipped) receives
  `on_session_started(info)`, `on_session_ended(reason)`, `on_turn_started(context)`,
  `on_text(context, delta)`, `on_tool(context, name)`, `on_denial(context, tool, detail)`,
  `on_status(context, text)`, `on_turn_ended(context, text, error)`, `on_context(tokens)` and
  `on_notice(text)`. `context` is the turn's `TurnContext`. Calls arrive on the session's threads
  (or the caller's, for a refusal and for what `cancel` and `switch_engine` end). An exception in
  a listener is logged and never reaches the session or the caller. After `shutdown()` the host
  calls the listener no more.
- **One turn in flight.** The host keeps the queue and gives the session a prompt only when the
  previous turn has ended, so `on_turn_started` is exact and a cancel knows what it drops.
- **A lost session** (the process exited, or a turn timed out): `on_session_ended(reason)`, then
  every turn that was running or queued ends with `on_turn_ended(context, None, error)`, and the
  next `submit` starts a new session. A new session after any end (loss, idle stop, cancel, engine
  switch) first sends `on_notice(NEW_SESSION_NOTICE)`: it starts with an empty context. The very
  first session sends none. MM6 replaces this.
- **No folder to read:** when the read access has no roots, each session start sends
  `on_notice(NO_ROOTS_NOTICE)` once.
- **Start timeout:** a session that hasn't reported it is ready within `start_timeout_sec` is
  stopped, the prompts waiting for it end with an error saying the engine didn't start in time, and
  `on_session_ended("start timeout")` follows; the next `submit` starts a new session. It uses the
  same injectable clock and timer as the idle stop; a firing after the session started, was
  replaced, or the host was shut down does nothing.
- **Idle stop:** `idle_stop_sec` after a turn ends with nothing running or queued, the session is
  stopped (`on_session_ended("idle")`). The clock and the timer are injectable. A timer that fires
  late, early, or after the host is busy again or shut down does nothing (or waits out the rest).
- **Tools** (#063 MM5a): with a tool service (`tools=`) each session start asks it for a token and every end of
  the session closes it, before `on_session_ended` is heard; a tool's refusal reaches the listener as `on_denial`
  for the running turn. A service that can't issue a token refuses the start. See `MiddlemanHost.__init__`.
- **Locks:** the host's lock guards its state only. It is never held while calling a session
  method, the access builder, the session factory, a timer start or a listener: the host decides
  under the lock and acts outside it. `_start_lock` serializes only two threads starting a session,
  and the listener is never called while a thread holds it either.
- **The listener's order.** Every listener call is *queued* under the lock, in the order the state
  changed, and the queue is drained by one thread at a time with no lock held (`_drain`): a thread
  that finds a drain already running leaves its notifications for it and returns. So the listener
  hears the state's order whatever threads made the changes: a turn's `on_turn_started` is never
  after its `on_turn_ended`, a session's `on_session_ended` is always before the next session's
  `on_session_started`, and a listener that calls back into the host (`submit`, `cancel`,
  `switch_engine`, `shutdown`) from inside a callback can't deadlock; what that produces is
  delivered after the current call, in order. `shutdown()` drops what is still queued. A call
  returns before the notifications it queued are delivered when another thread is draining.
"""

from __future__ import annotations

import base64
import collections
import inspect
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from src import screen_capture
from src.config import (
    ENGINE_CONFIG, HISTORY_CONFIG, MIDDLEMAN_CONFIG, ORCHESTRATION_CONFIG,
    EngineConfig, HistoryConfig, MiddlemanConfig, OrchestrationConfig,
)
from src.middleman.access import AccessError, ReadAccess, build_read_access
from src.middleman.artifacts import ArtifactRefusal
from src.middleman.figures import FigureRefusal
from src.middleman.engine_adapters import MIDDLEMAN_ENGINES, get_adapter
from src.transcript import archive_capture, log_once

HOST_ENGINES = MIDDLEMAN_ENGINES

NEW_SESSION_NOTICE = "A new session started; it doesn't remember the earlier conversation yet."
NO_ROOTS_NOTICE = "The middle-man has no folder to read files from in this session."
TARGET_CHANGED_NOTICE = "The target folder changed, so the session restarted."

REASON_TEXT = {
    "exit": "The middle-man's process exited before it answered.",
    "timeout": "The middle-man didn't answer in time, so it was stopped.",
    "ended": "The middle-man's session had already ended.",
}
TOOLS_UNAVAILABLE_TEXT = "The middle-man's tools aren't available."
REFUSAL_TEXT_CAP = 300


def log(msg: str) -> None:
    print(f"[Shadow Cursor] {msg}", flush=True)


class _DefaultTimer:
    """threading.Timer as the host's idle timer: `start()` and `cancel()`, a daemon thread."""

    def __init__(self, interval: float, function: Callable[[], None]):
        self._timer = threading.Timer(interval, function)
        self._timer.daemon = True

    def start(self) -> None:
        self._timer.start()

    def cancel(self) -> None:
        self._timer.cancel()


def _default_context_factory(prompt: str, capture, exchange_id: Optional[str]):
    from src.cli_session import TurnContext  # PyQt6 through cli_session: only when a turn is made

    if exchange_id:
        return TurnContext(prompt=prompt, capture=capture, exchange_id=exchange_id)
    return TurnContext(prompt=prompt, capture=capture)


def default_session_factory(config: MiddlemanConfig, engine_config: EngineConfig, instance: str = "app"):
    """`factory(engine, access, events, agent_token=None, bridge_url=None)` that builds the real
    MiddlemanSession (imported here, since src.middleman.session imports PyQt6). `instance` names its
    profile folder. The host calls it with the three positional arguments only, and adds
    `agent_token=` only for a session whose tool service issued a token (#063 MM5a)."""

    def factory(engine: str, access: ReadAccess, events, agent_token: Optional[str] = None,
                bridge_url: Optional[str] = None):
        from src.middleman.session import MiddlemanSession

        return MiddlemanSession(engine, access, events, config=config, engine_config=engine_config,
                                instance=instance, agent_token=agent_token, bridge_url=bridge_url)

    return factory


def _one_line(text: str, limit: int = REFUSAL_TEXT_CAP) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit].rstrip() + " ..."


def failure_reason(error: BaseException) -> str:
    """Why a start failed, for the user: an `AccessError` as its own message (it names the folder
    or line to fix), a start error or an OS error by its text, anything else by its type alone.
    The session never holds a token, and nothing here quotes the environment."""
    if isinstance(error, AccessError):
        return _one_line(error)
    if isinstance(error, (ValueError, OSError, RuntimeError)):
        return _one_line(f"The middle-man couldn't start: {error}")
    return f"The middle-man couldn't start ({type(error).__name__})."


class _SessionEvents:
    """The events object one session reports to: routes each call to the host, tagged with the
    session's generation so a stale session's late events are dropped. It has every method the
    session calls on a MiddlemanEvents (a test checks that), without subclassing it, so building
    one imports no PyQt6."""

    def __init__(self, host: "MiddlemanHost", generation: int):
        self._host = host
        self._generation = generation

    def on_started(self):
        self._host._on_started(self._generation)

    def on_text(self, delta):
        self._host._on_turn_event(self._generation, "on_text", delta)

    def on_tool_call(self, name):
        self._host._on_turn_event(self._generation, "on_tool", name)

    def on_denial(self, tool, detail):
        self._host._on_turn_event(self._generation, "on_denial", tool, detail)

    def on_status(self, text):
        self._host._on_turn_event(self._generation, "on_status", text)

    def on_context(self, tokens):
        self._host._on_context(self._generation, tokens)

    def on_compacted(self, pre_tokens, post_tokens):
        self._host._on_compacted(self._generation, pre_tokens, post_tokens)

    def on_not_logged_in(self, message):
        self._host._on_session_notice(self._generation, message)

    def on_turn_ended(self, text, error):
        self._host._on_turn_ended(self._generation, text, error)

    def on_process_exit(self, reason):
        self._host._on_session_lost(self._generation, reason)

    # reported by the session, not used by the host
    def on_model_turn(self):
        pass

    def on_usage(self, tokens):
        pass

    def on_stream_line(self, raw):
        pass


class MiddlemanHost:
    def __init__(
        self,
        listener: Any = None,
        *,
        config: MiddlemanConfig = MIDDLEMAN_CONFIG,
        orchestration_config: OrchestrationConfig = ORCHESTRATION_CONFIG,
        engine_config: EngineConfig = ENGINE_CONFIG,
        history_config: HistoryConfig = HISTORY_CONFIG,
        capture_fn: Optional[Callable] = None,
        session_factory: Optional[Callable[[str, ReadAccess, Any], Any]] = None,
        access_builder: Optional[Callable[[MiddlemanConfig, OrchestrationConfig], ReadAccess]] = None,
        context_factory: Optional[Callable[[str, Any, Optional[str]], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        timer_factory: Optional[Callable[[float, Callable[[], None]], Any]] = None,
        instance: str = "app",
        tools: Any = None,
        elevation_target: Optional[Callable[[], dict]] = None,
        artifacts: Any = None,
    ):
        """`instance` names the profile folder the real sessions write their rules to
        (`middleman/<engine>/<instance>`; the app's is `app`). It doesn't apply to a
        `session_factory` passed in, which builds its own sessions.

        `tools` is the middle-man's tool service (`src.middleman.service.MiddlemanToolService`;
        #063 MM5a, decisions 3 and 4), or None. With one, each session start asks it for a token
        (`open_session(engine, access, on_refusal)`) and hands it to the session factory as
        `agent_token=`; with none, or when the service has no tool for the engine (`None`), the session is
        built exactly as before, with the factory's three arguments. Every end of a session closes its
        token: a cancel, an engine switch, an idle stop, a loss, a start failure, a start timeout and a
        shutdown, and a factory or a start that raised after the token was issued. The token stops
        resolving **before** `on_session_ended` reaches the listener (the close is queued ahead of
        it in the same order as the state change). If the service can't issue a token (it raises) the
        session doesn't start: the prompt is refused with TOOLS_UNAVAILABLE_TEXT. A refusal by a tool is
        delivered as `on_denial(context, tool, detail)` for the running turn, the way an engine's own
        refusal is. The host never calls the service with its lock held."""
        self._listener = listener
        self._config = config
        self._orchestration_config = orchestration_config
        self._engine_config = engine_config
        self._history_config = history_config
        self._capture_fn = capture_fn or screen_capture.capture_cursor_monitor_to_file
        self._session_factory = session_factory or default_session_factory(config, engine_config, instance)
        self._tools = tools
        self._elevation_target = elevation_target
        self._artifacts = artifacts
        self._access_builder = access_builder or build_read_access
        self._context_factory = context_factory or _default_context_factory
        self._clock = clock
        self._timer_factory = timer_factory or _DefaultTimer
        self._lock = threading.RLock()
        self._start_lock = threading.RLock()
        self._engine = str(config.engine).strip().lower()
        self._session = None
        self._generation = 0
        self._ready = False
        self._pending: collections.deque = collections.deque()
        self._running = None
        self._elevation_proposed_in_turn = False
        self._last_context: Optional[int] = None
        self._roots: tuple = ()
        self._started_before = False
        self._notices_for_start: List[str] = []
        self._idle_token = 0
        self._idle_timer = None
        self._start_timer = None
        self._start_since = 0.0
        self._idle_since = 0.0
        self._session_info = None
        self._token: Optional[str] = None  # the current session's tool token; never in a log or a repr
        self._closed = False
        self._outbox: collections.deque = collections.deque()  # (name, args), in state order
        self._draining = False
        self._starting = threading.local()  # how deep this thread is inside `_start_lock`

    # ---- the caller's entries --------------------------------------------------------------------

    def submit(self, prompt: str, capture=None, exchange_id: Optional[str] = None) -> Dict[str, Any]:
        """Queues one prompt: `{"queued": True}`, or `{"refused": reason}` (the middle-man is off,
        shut down or on an unknown engine, or its session couldn't start)."""
        with self._lock:
            refusal = self._refusal_locked()
        if refusal:
            return {"refused": refusal}
        context = self._context_factory(prompt, capture, exchange_id)
        if self._enqueue_on_live_session(context):
            self._pump()
            self._drain()
            return {"queued": True}
        # The listener is told after `_start_lock` is released: what a failed start queued (the
        # prompts that arrived while it started) is drained below, not inside the lock.
        depth = getattr(self._starting, "depth", 0)
        self._starting.depth = depth + 1
        try:
            with self._start_lock:
                if self._enqueue_on_live_session(context):  # another thread started it while we waited
                    result = None
                else:
                    result = self._start_session(context)
        finally:
            self._starting.depth = depth
        if result is None:
            self._pump()
            result = {"queued": True}
        self._drain()
        return result

    def cancel(self) -> int:
        """Ends the running turn and the queue. On these engines that ends the session; the next
        `submit` starts a new one. Returns how many turns it ended."""
        return self._end_session("cancelled", "Cancelled.")

    def end_session_for_target_change(self) -> int:
        """Ends the running turn and the queue when the target folder changes. Returns how many turns it ended."""
        with self._lock:
            had_session = self._session is not None
        dropped = self._end_session("target_changed", "Cancelled: the target folder changed.")
        if had_session:
            with self._lock:
                self._queue_locked("on_notice", TARGET_CHANGED_NOTICE)
            self._drain()
        return dropped

    def switch_engine(self, engine: str) -> Dict[str, Any]:
        """`claude`, `agy`, or `pi`: stops the session (what was running or queued ends as cancelled), and
        the next `submit` starts on the new engine. The same engine again changes nothing."""
        wanted = str(engine).strip().lower()
        if wanted not in MIDDLEMAN_ENGINES:
            return {"refused": f"Unknown engine {engine!r}: the middle-man runs on {', '.join(MIDDLEMAN_ENGINES[:-1])} or {MIDDLEMAN_ENGINES[-1]}."}
        with self._lock:
            if self._closed:
                return {"refused": "The middle-man has been shut down."}
            if wanted == self._engine:
                return {"engine": wanted}
            self._engine = wanted
        self._end_session("switched", "Cancelled: the engine was switched.")
        return {"engine": wanted}

    def shutdown(self) -> None:
        """Stops the session and its timers. Safe to call twice. The listener is not called
        again, not even for what was running or queued."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            session = self._session
            self._session = None
            self._ready = False
            self._pending.clear()
            self._running = None
            token = self._take_token_locked()
            self._outbox.clear()  # nothing more is delivered
            timers = self._take_session_timers_locked()
        self._close_token(token)
        self._cancel_timers(timers)
        self._stop_session(session)

    def state(self) -> Dict[str, Any]:
        """The engine, the model and effort it would run with, whether a turn is running, how many
        prompts wait behind it, the last context size (None before a turn of this session ends) and
        the roots of the current or last session (empty before the first)."""
        with self._lock:
            engine = self._engine
            adapter = get_adapter(engine) if engine in MIDDLEMAN_ENGINES else None
            return {
                "engine": engine,
                "model": adapter.get_model(self._config) if adapter else None,
                "effort": adapter.get_effort(self._config) if adapter else None,
                "running": self._running is not None,
                "queued": len(self._pending),
                "context": self._last_context,
                "roots": list(self._roots),
                "session": self._session is not None,
            }

    # ---- starting ----------------------------------------------------------------------------------

    def _refusal_locked(self) -> Optional[str]:
        if self._closed:
            return "The middle-man has been shut down."
        if not self._config.enabled:
            return "The middle-man is turned off."
        if self._engine not in MIDDLEMAN_ENGINES:
            return f"The middle-man's engine {self._engine!r} isn't one of {', '.join(MIDDLEMAN_ENGINES)}."
        return None

    def _enqueue_on_live_session(self, context) -> bool:
        with self._lock:
            if self._closed or self._session is None:
                return False
            self._pending.append(context)
            timer = self._take_idle_timer_locked()
        self._cancel_timer(timer)
        return True

    def _start_session(self, context) -> Dict[str, Any]:
        with self._lock:
            refusal = self._refusal_locked()
            engine = self._engine
        if refusal:
            return {"refused": refusal}
        try:
            access = self._access_builder(self._config, self._orchestration_config)
        except Exception as e:  # noqa: BLE001 -- any failure to build the rules refuses the start
            return {"refused": failure_reason(e)}
        with self._lock:
            self._generation += 1
            generation = self._generation
        token = None
        if self._tools is not None:  # fail closed: a session that should have tools and can't get its token doesn't start
            try:
                token = self._tools.open_session(
                    engine,
                    access,
                    lambda tool, detail: self._on_tool_refusal(generation, tool, detail),
                    look=lambda: self._do_look(generation, engine),
                    elevate=lambda args: self._do_propose_elevation(generation, args),
                    artifacts=lambda tool, args: self._do_artifacts(generation, tool, args),
                )
            except Exception as e:  # noqa: BLE001 -- the reason names nothing the service said
                log(f"middleman host: the tool service refused a session ({type(e).__name__})")
                return {"refused": TOOLS_UNAVAILABLE_TEXT}
        try:
            events = _SessionEvents(self, generation)
            session = (self._session_factory(engine, access, events) if token is None
                       else self._session_factory(engine, access, events, agent_token=token))
        except Exception as e:  # noqa: BLE001 -- any factory failure refuses the start
            self._close_token(token)
            return {"refused": failure_reason(e)}
        notices = []
        shut_down = False
        with self._lock:
            if self._closed:
                shut_down = True
            else:
                prior = self._started_before
                if self._started_before:
                    notices.append(NEW_SESSION_NOTICE)
                if access.reads_nothing:
                    notices.append(NO_ROOTS_NOTICE)
                self._started_before = True
                self._session = session
                self._token = token
                self._ready = False
                self._notices_for_start = notices
                self._pending.append(context)
                self._last_context = None
                self._roots = tuple(access.roots)
                self._session_info = (engine, access)
        if shut_down:
            self._close_token(token)  # a session that never came up leaves no token behind
            return {"refused": "The middle-man has been shut down."}
        try:
            session.start()
        except Exception as e:  # noqa: BLE001 -- a refused start: the reason, never a secret
            return self._start_failed(generation, session, context, failure_reason(e), prior)
        self._arm_start_timeout(generation)
        return {"queued": True}

    def _arm_start_timeout(self, generation: int) -> None:
        """A session that hasn't reported `on_started` within `start_timeout_sec` is stopped and
        its waiting prompts fail (`_on_start_timeout`)."""
        timer = None
        with self._lock:
            if self._current(generation) and not self._ready:
                self._start_since = self._clock()
                timer = self._timer_factory(
                    float(self._config.start_timeout_sec), lambda: self._on_start_timeout(generation))
                self._start_timer = timer
        if timer is not None:
            timer.start()

    def _on_start_timeout(self, generation: int) -> None:
        rearm = None
        with self._lock:
            if self._closed or not self._current(generation) or self._ready:
                return
            remaining = float(self._config.start_timeout_sec) - (self._clock() - self._start_since)
            if remaining > 0.001:  # the timer fired early: wait out the rest
                rearm = self._timer_factory(remaining, lambda: self._on_start_timeout(generation))
                self._start_timer = rearm
            else:
                session = self._session
                self._session = None
                self._ready = False
                dropped = list(self._pending)
                self._running = None
                self._pending.clear()
                timers = self._take_session_timers_locked()
                token = self._take_token_locked()
                self._queue_locked("on_session_ended", "start timeout")
                seconds = f"{float(self._config.start_timeout_sec):g}"
                error = (f"The middle-man's engine didn't start within {seconds} seconds, so the prompt "
                         f"wasn't answered. Try again.")
                for context in dropped:
                    self._queue_locked("on_turn_ended", context, None, error)
        if rearm is not None:
            rearm.start()
            return
        self._close_token(token)
        self._cancel_timers(timers)
        self._stop_session(session)
        self._drain()

    def _start_failed(self, generation: int, session, context, reason: str, prior: bool) -> Dict[str, Any]:
        with self._lock:
            current = self._generation == generation and self._session is session
            token = self._take_token_locked(queue=False) if current else None
            if current:
                self._session = None
                self._ready = False
                self._started_before = prior  # a session that never started isn't an earlier one
                others = [c for c in self._pending if c is not context]
                self._pending.clear()
                for other in others:  # delivered by the caller's `_drain`, once `_start_lock` is free
                    self._queue_locked("on_turn_ended", other, None, reason)
        self._close_token(token)  # (an end that came first closed it already)
        if not current:  # ended meanwhile (a cancel, a switch or a shutdown): that already reported
            return {"queued": True}
        self._stop_session(session)
        return {"refused": reason}

    # ---- the session's events ----------------------------------------------------------------------

    def _current(self, generation: int) -> bool:
        return self._generation == generation and self._session is not None

    def _on_started(self, generation: int) -> None:
        with self._lock:
            if not self._current(generation) or self._ready:
                return
            self._ready = True
            start_timer, self._start_timer = self._start_timer, None
            session = self._session
            notices = self._notices_for_start
            self._notices_for_start = []
            engine, access = self._session_info
            info = {
                "engine": engine,
                "model": getattr(session, "model", None),
                "effort": getattr(session, "effort", None),
                "roots": list(access.roots),
                "reads_nothing": access.reads_nothing,
                "session_id": getattr(session, "session_id", None),
                "raw_stream_path": getattr(session, "raw_stream_path", None),
            }
            for notice in notices:
                self._queue_locked("on_notice", notice)
            self._queue_locked("on_session_started", info)
        self._cancel_timer(start_timer)
        self._pump()
        self._drain()

    def _pump(self) -> None:
        """Hands the next waiting prompt to the session when it is ready and no turn is running."""
        with self._lock:
            if self._closed or self._session is None or not self._ready or self._running is not None:
                return
            if not self._pending:
                return
            context = self._pending.popleft()
            self._running = context
            self._elevation_proposed_in_turn = False
            session = self._session
            generation = self._generation
            self._queue_locked("on_turn_started", context)
        self._drain()  # the listener hears the turn start before the session is handed it
        try:
            accepted = session.submit(context)
        except Exception as e:  # noqa: BLE001 -- session submit failure transitions to lost session
            log(f"middleman host: the session refused a prompt ({type(e).__name__}: {e})")
            accepted = False
        if accepted is False:
            self._on_session_lost(generation, "ended")

    def _on_turn_event(self, generation: int, name: str, *args) -> None:
        with self._lock:
            context = self._running if self._current(generation) else None
            if context is not None:
                self._queue_locked(name, context, *args)
        self._drain()

    def _on_context(self, generation: int, tokens: int) -> None:
        with self._lock:
            if not self._current(generation):
                return
            self._last_context = tokens
            self._queue_locked("on_context", tokens)
        self._drain()

    def _on_compacted(self, generation: int, pre_tokens: int, post_tokens: int) -> None:
        with self._lock:
            if not self._current(generation):
                return
            self._last_context = post_tokens
            self._queue_locked(
                "on_notice", f"The engine compacted its context ({pre_tokens:,} to {post_tokens:,} tokens).")
        self._drain()

    def _on_session_notice(self, generation: int, message: str) -> None:
        with self._lock:
            if not self._current(generation):
                return
            self._queue_locked("on_notice", message)
        self._drain()

    def _on_turn_ended(self, generation: int, text, error) -> None:
        timer = stale = None
        with self._lock:
            if not self._current(generation):
                return
            context = self._running
            self._running = None
            self._elevation_proposed_in_turn = False
            if context is not None:
                self._queue_locked("on_turn_ended", context, text, error)
                if not self._pending:
                    timer, stale = self._arm_idle_locked()
        self._cancel_timer(stale)
        if timer is not None:
            timer.start()
        self._pump()
        self._drain()

    def _on_session_lost(self, generation: int, reason: str) -> None:
        with self._lock:
            if not self._current(generation):
                return
            session = self._session
            self._session = None
            self._ready = False
            dropped = ([self._running] if self._running is not None else []) + list(self._pending)
            self._running = None
            self._elevation_proposed_in_turn = False
            self._pending.clear()
            timers = self._take_session_timers_locked()
            token = self._take_token_locked()
            self._queue_locked("on_session_ended", reason)
            error = REASON_TEXT.get(reason, f"The middle-man's session ended ({reason}).")
            for context in dropped:
                self._queue_locked("on_turn_ended", context, None, error)
        self._close_token(token)
        self._cancel_timers(timers)
        self._stop_session(session)
        self._drain()

    # ---- ending on purpose --------------------------------------------------------------------------

    def _end_session(self, reason: str, error: str) -> int:
        with self._lock:
            session = self._session
            if session is None:
                return 0
            self._session = None
            self._ready = False
            dropped = ([self._running] if self._running is not None else []) + list(self._pending)
            self._running = None
            self._elevation_proposed_in_turn = False
            self._pending.clear()
            timers = self._take_session_timers_locked()
            token = self._take_token_locked()
            self._queue_locked("on_session_ended", reason)
            for context in dropped:
                self._queue_locked("on_turn_ended", context, None, error)
        self._close_token(token)
        self._cancel_timers(timers)
        self._stop_session(session)
        self._drain()
        return len(dropped)

    @staticmethod
    def _stop_session(session) -> None:
        if session is None:
            return
        try:
            session.stop()
        except Exception as e:  # noqa: BLE001 -- best-effort session stop; failure is logged
            log(f"middleman host: stopping the session raised {type(e).__name__}: {e}")

    # ---- the tool token ------------------------------------------------------------------------------

    def _take_token_locked(self, queue: bool = True) -> Optional[str]:
        """The current session's token, forgotten by the host. Called in the same critical section
        as the state change that ends the session; the caller closes it with `_close_token` outside the
        lock. The close is also queued ahead of `on_session_ended` (when `queue`), so the listener never
        hears a session end while its token still resolves, whichever thread delivers the queue."""
        token, self._token = self._token, None
        if token is not None and queue:
            self._queue_locked("_close_token", token)
        return token

    def _close_token(self, token: Optional[str]) -> None:
        """Closes `token` in the tool service (safe twice, and with None); never with the host's lock held."""
        if token is None or self._tools is None:
            return
        try:
            self._tools.close_session(token)
        except Exception as e:  # noqa: BLE001 -- best-effort token close; failure is logged
            log(f"middleman host: closing a tool session raised {type(e).__name__}")

    def _on_tool_refusal(self, generation: int, tool: str, detail: str) -> None:
        """A tool refused a path: told to the listener as the engine's own refusal is, for the running
        turn of that session (dropped when the session is stale or no turn is running)."""
        self._on_turn_event(generation, "on_denial", tool, detail)

    def _do_look(self, generation: int, engine: str) -> dict:
        """The host's callable for the `look` tool (#063 MM5b, decisions 2, 4, 8)."""
        with self._lock:
            context = self._running if self._current(generation) else None
        if context is None:
            return {"refused": "No question is being answered, so no screenshot was taken."}

        if self._config.look_requires_toggle and context.capture is None:
            refusal = "The user hasn't allowed screenshots for this question. Ask them to turn the HUD's camera on and ask again."
            with self._lock:
                if not (self._current(generation) and self._running is context):
                    return {"refused": "No question is being answered, so no screenshot was taken."}
                self._queue_locked("on_look", context, None, refusal)
            self._drain()
            return {"refused": refusal}

        adapter = get_adapter(engine)
        folder = adapter.capture_folder(self._engine_config)
        try:
            capture = self._capture_fn(
                folder,
                max_dimension=self._engine_config.screenshot_max_dimension,
                jpeg_quality=self._engine_config.screenshot_jpeg_quality,
                keep=self._engine_config.screenshots_to_keep,
                archive_dir=self._history_config.archive_dir,
                stale_after_sec=self._history_config.capture_stale_after_sec,
            )
            if capture is None:
                raise ValueError("no screenshot captured")
        except Exception as e:
            refusal = f"The screenshot failed: {e}"
            with self._lock:
                if not (self._current(generation) and self._running is context):
                    return {"refused": "No question is being answered, so no screenshot was taken."}
                self._queue_locked("on_look", context, None, refusal)
            self._drain()
            return {"refused": refusal}

        with self._lock:
            if not (self._current(generation) and self._running is context):
                if capture is not None and getattr(capture, "path", None):
                    try:
                        archive_capture(capture.path, self._history_config.archive_dir)
                    except Exception as exc:  # noqa: BLE001 -- best-effort archive of stale capture
                        log_once(f"middleman host: could not archive stale capture: {exc}")
                return {"refused": "No question is being answered, so no screenshot was taken."}
            self._queue_locked("on_look", context, capture, None)
        self._drain()

        if not adapter.sees_images(self._engine_config, self._config):
            return {"note": "The model in use can't see images, so this screenshot can't be shown to you."}

        return adapter.format_look_result(capture)

    def _do_propose_elevation(self, generation: int, args: dict) -> dict:
        """The host's callable for the `propose_elevation` tool (#063 MM10)."""
        def _refusal(ctx, reason: str) -> dict:
            with self._lock:
                self._queue_locked("on_elevation", ctx, None, None, None, reason)
            self._drain()
            return {"refused": reason}

        with self._lock:
            context = self._running if self._current(generation) else None
        if context is None:
            return _refusal(None, "No question is being answered, so nothing was proposed.")

        if self._elevation_target is None:
            return _refusal(context, "Shadow Cursor's orchestrator isn't available. Tell the user it can't be handed over now.")

        with self._lock:
            if not (self._current(generation) and self._running is context):
                return _refusal(None, "No question is being answered, so nothing was proposed.")
            if self._elevation_proposed_in_turn:
                return _refusal(context, "You already proposed one in this answer.")

        target = self._elevation_target()
        if isinstance(target, dict) and "refused" in target:
            return _refusal(context, target["refused"])

        goal = str(args.get("goal") or "")
        notes = str(args.get("notes") or "")

        raw_artifacts = args.get("artifacts")
        checked_artifacts = []
        if raw_artifacts:
            if not isinstance(raw_artifacts, list):
                return _refusal(context, "artifacts must be a list of artifact IDs.")
            store = self._artifacts() if callable(self._artifacts) else self._artifacts
            if store is None:
                return _refusal(context, "Artifact store is not available.")
            for aid in raw_artifacts:
                if not isinstance(aid, str) or not aid.strip():
                    return _refusal(context, f"Invalid artifact ID: {aid!r}")
                rec = store.get(aid.strip())
                if rec is None:
                    return _refusal(context, f"Unknown artifact ID: {aid}")
                checked_artifacts.append(rec)

        with self._lock:
            if not (self._current(generation) and self._running is context):
                return _refusal(None, "No question is being answered, so nothing was proposed.")
            if self._elevation_proposed_in_turn:
                return _refusal(context, "You already proposed one in this answer.")
            self._elevation_proposed_in_turn = True
            self._queue_locked("on_elevation", context, goal, notes, target, None, checked_artifacts or None)
        self._drain()
        return {
            "proposed": True,
            "note": "The user sees a card and decides. Nothing has started. Say in your answer what you proposed and that it waits for their approval.",
        }

    def _do_artifacts(self, generation: int, tool: str, args: dict) -> dict:
        """The host's callable for artifact tools (#063 MM11, decisions 7, 8)."""
        with self._lock:
            context = self._running if self._current(generation) else None
            session = self._session if self._current(generation) else None
        if context is None:
            return {"refused": "No question is being answered, so nothing was written."}
        store = self._artifacts() if callable(self._artifacts) else self._artifacts
        if store is None:
            return {"refused": "Artifacts aren't available in this session."}

        exchange_id = getattr(context, "exchange_id", "") or ""
        session_id = getattr(session, "session_id", "") or ""

        try:
            if tool == "create_artifact":
                title = args.get("title", "")
                content = args.get("content", "")
                record = store.create(
                    title,
                    content,
                    exchange_id=exchange_id,
                    session_id=session_id,
                )
                with self._lock:
                    if not (self._current(generation) and self._running is context):
                        return {"refused": "No question is being answered, so nothing was written."}
                    self._queue_locked("on_artifact", context, record)
                self._drain()
                return {
                    "artifact_id": record.artifact_id,
                    "title": record.title,
                    "version": record.version,
                }

            elif tool == "update_artifact":
                artifact_id = args.get("artifact_id", "")
                content = args.get("content", "")
                record = store.update(
                    artifact_id,
                    content,
                    exchange_id=exchange_id,
                    session_id=session_id,
                )
                with self._lock:
                    if not (self._current(generation) and self._running is context):
                        return {"refused": "No question is being answered, so nothing was written."}
                    self._queue_locked("on_artifact", context, record)
                self._drain()
                return {
                    "artifact_id": record.artifact_id,
                    "title": record.title,
                    "version": record.version,
                }

            elif tool == "create_figure":
                title = args.get("title", "")
                spec = args.get("spec", {})
                record = store.create_figure(
                    title,
                    spec,
                    exchange_id=exchange_id,
                    session_id=session_id,
                )
                with self._lock:
                    if not (self._current(generation) and self._running is context):
                        return {"refused": "No question is being answered, so nothing was written."}
                    self._queue_locked("on_artifact", context, record)
                self._drain()
                return {
                    "artifact_id": record.artifact_id,
                    "title": record.title,
                    "version": record.version,
                }

            elif tool == "update_figure":
                artifact_id = args.get("artifact_id", "")
                spec = args.get("spec", {})
                record = store.update_figure(
                    artifact_id,
                    spec,
                    exchange_id=exchange_id,
                    session_id=session_id,
                )
                with self._lock:
                    if not (self._current(generation) and self._running is context):
                        return {"refused": "No question is being answered, so nothing was written."}
                    self._queue_locked("on_artifact", context, record)
                self._drain()
                return {
                    "artifact_id": record.artifact_id,
                    "title": record.title,
                    "version": record.version,
                }

            elif tool == "list_artifacts":
                limit = args.get("limit", 20)
                records = store.list(limit=limit)
                items = [
                    {
                        "artifact_id": r.artifact_id,
                        "kind": r.kind,
                        "title": r.title,
                        "version": r.version,
                        "date": r.created_at,
                        "created_at": r.created_at,
                        "first_line": r.first_line,
                    }
                    for r in records
                ]
                return {"artifacts": items}

            elif tool == "read_artifact":
                artifact_id = args.get("artifact_id", "")
                version = args.get("version")
                record = store.get(artifact_id, version=version)
                if record is None:
                    ver_str = f" version {version}" if version is not None else ""
                    return {"refused": f"Artifact '{artifact_id}'{ver_str} not found."}
                if not Path(record.path).resolve().is_relative_to(store.folder.resolve()):
                    return {"refused": f"Artifact '{artifact_id}' path resolves outside artifacts directory."}
                if record.kind == "figure":
                    import json
                    json_path = Path(record.path).with_suffix(".json")
                    if not json_path.is_file():
                        return {"refused": f"Figure '{artifact_id}' spec file is missing."}
                    with open(json_path, "r", encoding="utf-8") as f:
                        spec_content = json.load(f)
                    return {
                        "artifact_id": record.artifact_id,
                        "kind": "figure",
                        "title": record.title,
                        "version": record.version,
                        "spec": spec_content,
                    }
                else:
                    import os
                    if not os.path.isfile(record.path):
                        return {"refused": f"Document '{artifact_id}' file is missing."}
                    with open(record.path, "r", encoding="utf-8") as f:
                        content = f.read()
                    return {
                        "artifact_id": record.artifact_id,
                        "kind": "document",
                        "title": record.title,
                        "version": record.version,
                        "content": content,
                    }

            else:
                return {"refused": f"Unknown artifact tool: {tool}"}

        except (ArtifactRefusal, FigureRefusal) as e:
            return {"refused": str(e)}
        except Exception as e:
            return {"refused": str(e)}

    # ---- the idle stop -----------------------------------------------------------------------------

    def _take_idle_timer_locked(self):
        """Disarms the idle timer (a late firing finds a stale token and does nothing); returns it
        for the caller to cancel outside the lock."""
        self._idle_token += 1
        timer, self._idle_timer = self._idle_timer, None
        return timer

    def _take_session_timers_locked(self) -> list:
        """Disarms the idle timer and the start timer; returns them for the caller to cancel
        outside the lock."""
        timers = [self._take_idle_timer_locked(), self._start_timer]
        self._start_timer = None
        return [t for t in timers if t is not None]

    @staticmethod
    def _cancel_timers(timers) -> None:
        for timer in timers:
            MiddlemanHost._cancel_timer(timer)

    def _arm_idle_locked(self):
        """`(new, stale)`: a new idle timer for `idle_stop_sec`, unstarted, and the one it replaces
        (or None). The caller cancels the stale one and starts the new one outside the lock."""
        stale = self._take_idle_timer_locked()
        token = self._idle_token
        self._idle_since = self._clock()
        self._idle_timer = self._timer_factory(float(self._config.idle_stop_sec), lambda: self._on_idle(token))
        return self._idle_timer, stale

    @staticmethod
    def _cancel_timer(timer) -> None:
        if timer is None:
            return
        try:
            timer.cancel()
        except Exception as e:  # noqa: BLE001 -- best-effort timer cancel; failure is logged
            log(f"middleman host: cancelling the idle timer raised {type(e).__name__}: {e}")

    def _on_idle(self, token: int) -> None:
        rearm = None
        with self._lock:
            if (self._closed or token != self._idle_token or self._session is None
                    or self._running is not None or self._pending):
                return
            remaining = float(self._config.idle_stop_sec) - (self._clock() - self._idle_since)
            if remaining > 0.001:  # the timer fired early: wait out the rest
                rearm = self._timer_factory(remaining, lambda: self._on_idle(token))
                self._idle_timer = rearm
            else:
                session = self._session
                self._session = None
                self._ready = False
                self._take_idle_timer_locked()
                token = self._take_token_locked()
                self._queue_locked("on_session_ended", "idle")
        if rearm is not None:
            rearm.start()
            return
        self._close_token(token)
        self._stop_session(session)
        self._drain()

    # ---- the listener ------------------------------------------------------------------------------

    def _queue_locked(self, name: str, *args) -> None:
        """Queues one listener call. Called with `_lock` held, in the same critical section as the
        state change it reports, so the queue is in the order the state changed."""
        if self._closed or self._listener is None:
            return
        self._outbox.append((name, args))

    def _drain(self) -> None:
        """Delivers the queued listener calls, in order, on this thread, with no lock held. One
        thread drains at a time: a thread that finds a drain running (another thread's, or this
        thread's own, when a listener calls back into the host) leaves its calls in the queue and
        returns, and the draining thread delivers them. Does nothing while this thread is inside
        `_start_lock`; `submit` drains once it is out. After `shutdown()` the queue is dropped."""
        if getattr(self._starting, "depth", 0):
            return
        with self._lock:
            if self._draining:
                return
            self._draining = True
        try:
            while True:
                with self._lock:
                    if self._closed or not self._outbox:
                        self._outbox.clear()
                        self._draining = False
                        return
                    name, args = self._outbox.popleft()
                self._deliver(name, args)
        except BaseException:  # a listener's KeyboardInterrupt or the like: leave the drain usable
            with self._lock:
                self._draining = False
            raise

    def _deliver(self, name: str, args: tuple) -> None:
        if name == "_close_token":  # internal: closes a session's token in order, before its end is heard
            self._close_token(args[0])
            return
        try:
            handler = getattr(self._listener, name, None)
            if handler is not None:
                call_args = args
                if name == "on_elevation":
                    try:
                        sig = inspect.signature(handler)
                        has_refusal = len(args) >= 5 and args[4] is not None
                        for count in range(len(args), 4 if has_refusal else 3, -1):
                            try:
                                candidate = args[:count]
                                sig.bind(*candidate)
                                call_args = candidate
                                break
                            except TypeError:
                                continue
                        else:
                            return
                    except Exception as exc:  # noqa: BLE001 -- fall back to full args when signature inspection fails
                        log_once(f"middleman host: could not inspect on_elevation signature: {exc}")
                handler(*call_args)
        except Exception as e:  # noqa: BLE001 -- a listener bug never reaches the session or the caller
            log(f"middleman host: the listener's {name} raised {type(e).__name__}: {e}")
