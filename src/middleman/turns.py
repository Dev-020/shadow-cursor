"""
The middle-man's turn controller (#063 MM3 step 1): the one object between the Qt side (the HUD)
and `MiddlemanHost`. It takes a HUD prompt, puts it on the timeline thread, hands it to the host,
and turns the host's callbacks into timeline updates and conversation-store writes.

Streaming (#063 MM4): the text the agent writes arrives through `on_text` and is gathered per exchange
(`_Exchange.text`). A timer, running only while some exchange is streaming, shows it every
`STREAM_INTERVAL_MS` as the exchange's partial reply (`thread.set_partial(id, "middleman", shown)`),
only when the shown text changed. `shown` is the running text cut by `stream_text.streamable`, so a
formula that hasn't closed yet is held back. When the exchange ends, the finished reply is the whole
running text (the engines' own final text holds only the last message), or the host's text when nothing
streamed. A turn that ends in an error or a cancel after some text keeps that text as an incomplete
reply (note "Stopped before it finished."), followed by the error. Each tool the agent uses is a `tool`
part and a `tool` entry, stored with the notices in arrival order. Nothing partial reaches the store.

Threads (the rules this module exists to keep):

- The host's listener runs on the host's and the session's threads. `_Listener` only emits one Qt
  signal, queued, so every `Thread` (the timeline model) and every `ConversationStore` call happens
  in `_on_event` on the Qt thread, in the order the host reported.
- `host.submit`, `cancel`, `switch_engine` and `shutdown` are never called on the Qt thread: one
  worker thread of this controller runs them in order. `submit` can run the read-rule walk and
  spawn the engine, which takes seconds. The Qt thread calls the host once, in `__init__`, for
  `state()` (a lock-guarded dict read); after that it reads a cache that the worker refreshes.
- A refusal, or an exception, from `host.submit` comes back through the same signal, so it ends
  its exchange in order with the host's own reports.

Every exchange ends (`answered`, `error` or `cancelled`) on every path, and is written to the store
once, in order: prompt, notices, then the reply or the error. The prompt entry claims the exchange's
place on the timeline (the timeline read orders exchanges by their first entry), so it is written as
soon as the exchange has a store session: at submit when one is open, otherwise when the exchange's
turn starts. The rest is written when the exchange ends, into the session of its prompt entry. The
prompt entry has no screenshot path at first: the capture is archived when the exchange ends, which
is when `set_prompt_screenshot` fills the path in. The paths: the host's
`on_turn_ended`; a refused or failed `submit`; a cancel the host did not report within `settle_ms`
(the reconcile after `cancel()`); and `shutdown()`, which ends what is still open itself because the
host reports nothing after its own shutdown.

A `[DEEPER]` hand-off (#063 MM9, `submit_deeper`) is an exchange the frontline already made: the
controller adds nothing to the thread and writes no prompt entry, sets the exchange's state by id,
puts the middle-man's parts on it, and ends it `answered` whatever happens (a failure is an error
part, and the frontline's short answer stands). It sends the middle-man a copy of the frontline's
screenshot, made at once on the Qt thread and deleted when the exchange ends, on every path. The
copy is named `deeper-<epoch ms>.jpg`, outside the `screen-*.jpg` that the capture folder's sweep
archives, so the sweep can't take a copy whose hand-off is still waiting; what a crash left behind is
deleted by the worker thread when it starts (`_clean_leftover_copies`).

Store sessions: one per middle-man CLI session (`begin_session` on `on_session_started`, chained
through `previous_session_id` to the one before it in this process, `end_session` on
`on_session_ended`). A session that ended because of a cancel or a loss stays open for the store
until the exchanges the host is about to end with it are written, so they land in it. An exchange
that ends with no session open (a refusal, a failed start) gets a session of its own, ended at
once; it is not part of the `previous_session_id` chain, which links real engine sessions only.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal

from src.cli_session import TurnContext
from src.config import (
    ENGINE_CONFIG,
    HISTORY_CONFIG,
    MIDDLEMAN_CONFIG,
    ORCHESTRATION_CONFIG,
    EngineConfig,
    HistoryConfig,
    MiddlemanConfig,
)
from src.middleman.artifacts import open_artifact
from src.middleman.engine_adapters import MIDDLEMAN_ENGINES as ENGINES, get_adapter
from src.middleman.host import MiddlemanHost
from src.middleman.turns_artifacts import ArtifactCoordinator
from src.middleman.turns_deeper import DeeperCoordinator
from src.middleman.turns_elevation import ElevationCoordinator
from src.middleman.turns_finish import TurnFinisher
from src.middleman.turns_notices import NoticeCoordinator
from src.middleman.turns_pointing import PointingCoordinator
from src.middleman.turns_stream import StreamCoordinator
from src.middleman.turns_types import (
    AGENT,
    CANCELLED_PREFIX,
    CLOSING_TEXT,
    HANDOFF_CANCELLED_TEXT,
    HANDOFF_FAILED_PREFIX,
    HANDOFF_STATUS_TEXT,
    NO_ANSWER_TEXT,
    RECONCILED_TEXT,
    STOPPED_NOTE,
    STREAM_INTERVAL_MS,
    SURFACE,
    TOOL_STATUS_TEXT,
    WRITING_STATUS_TEXT,
    _Exchange,
    _Notice,
    _StagedElevation,
    _StoreSession,
)
from src.middleman.turns_worker import TurnWorker, remove_file
from src.pointing import ScreenCapture
from src.transcript import (
    OUTCOME_ANSWERED,
    OUTCOME_CANCELLED,
    OUTCOME_ERROR,
    local_iso,
    log,
    log_once,
)



def _engine_view(config: MiddlemanConfig, engine: str):
    try:
        adapter = get_adapter(engine)
        return adapter.get_model(config), adapter.get_effort(config)
    except ValueError:
        return config.claude_model, config.claude_effort


@dataclass
class _Collaborators:
    pointing: PointingCoordinator
    notices: NoticeCoordinator
    finisher: TurnFinisher
    elevation: ElevationCoordinator
    stream: StreamCoordinator
    artifact: ArtifactCoordinator
    deeper: DeeperCoordinator
    host: Any
    worker: TurnWorker


def _build_collaborators(
    *,
    parent: QObject,
    thread: Any,
    store: Any,
    config: MiddlemanConfig,
    history: HistoryConfig,
    engine_config: EngineConfig,
    run_host: Any,
    orchestrator_enabled: bool,
    command_queue: Optional[Any],
    show_card: Optional[Callable[[str], None]],
    stream_interval_ms: int,
    host_factory: Optional[Callable[[Any], Any]],
    listener: _Listener,
    join_timeout_sec: float,
    started_ms: int,
    send_fn: Callable[..., None],
    guard_fn: Callable[..., None],
    snapshot_fn: Callable[[], Optional[dict]],
    artifacts_getter: Callable[[], Any],
    open_exchanges_getter: Callable[[], Dict[str, _Exchange]],
    session_exchange_ids_getter: Callable[[], set],
    engine_state_getter: Callable[[], tuple],
    engine_getter: Callable[[], str],
    closed_getter: Callable[[], bool],
    stopping_getter: Callable[[], bool],
    clean_leftover_copies_fn: Callable[[], None],
    remove_file_fn: Callable[[Optional[str]], None],
) -> _Collaborators:
    pointing = PointingCoordinator(
        command_queue=command_queue,
        show_card=show_card,
        history_config=history,
        guard_fn=guard_fn,
    )
    notices = NoticeCoordinator(thread=thread, open_exchanges_getter=open_exchanges_getter)
    finisher = TurnFinisher(
        thread=thread,
        store=store,
        history_config=history,
        pointing=pointing,
        guard_fn=guard_fn,
        open_exchanges_getter=open_exchanges_getter,
        engine_state_getter=engine_state_getter,
        remove_file_fn=remove_file_fn,
        attach_notice_fn=notices.attach_notice,
        waiting_notices_getter=lambda: notices.waiting_notices,
    )
    elevation = ElevationCoordinator(
        config=config,
        thread=thread,
        store=store,
        run_host=run_host,
        orchestrator_enabled=orchestrator_enabled,
        artifacts_getter=artifacts_getter,
        send_fn=send_fn,
        session_getter=lambda: finisher.session,
        last_session_id_getter=lambda: finisher.last_session_id,
        engine_state_getter=engine_state_getter,
        open_exchanges_getter=open_exchanges_getter,
        session_exchange_ids_getter=session_exchange_ids_getter,
    )
    stream = StreamCoordinator(
        parent=parent,
        thread=thread,
        stream_interval_ms=stream_interval_ms,
        guard_fn=guard_fn,
        open_exchanges_getter=open_exchanges_getter,
        closed_getter=closed_getter,
    )
    artifact = ArtifactCoordinator(
        artifacts_getter=artifacts_getter,
        send_fn=send_fn,
        add_exchange_notice_fn=finisher.add_exchange_notice,
    )
    host = (host_factory or (lambda l: MiddlemanHost(l, config=config)))(listener)
    worker = TurnWorker(
        host=host,
        engine_config=engine_config,
        started_ms=started_ms,
        join_timeout_sec=join_timeout_sec,
        guard_fn=guard_fn,
        send_fn=send_fn,
        snapshot_fn=snapshot_fn,
        stopping_getter=stopping_getter,
        clean_leftover_fn=clean_leftover_copies_fn,
        remove_file_fn=remove_file_fn,
    )
    deeper = DeeperCoordinator(
        open_exchanges_getter=open_exchanges_getter,
        engine_getter=engine_getter,
        copy_capture_fn=lambda cap, _ex_id: worker.copy_capture(cap, engine_getter()),
        consume_pending_notes_fn=elevation.consume_pending_notes,
    )
    return _Collaborators(
        pointing=pointing,
        notices=notices,
        finisher=finisher,
        elevation=elevation,
        stream=stream,
        artifact=artifact,
        deeper=deeper,
        host=host,
        worker=worker,
    )


class _Listener:
    """What the host calls, on its own threads. It emits a signal and does nothing else. It has no
    `on_context`: the host skips a listener method that doesn't exist (MM6 adds it)."""

    def __init__(self, turns: "MiddlemanTurns"):
        self._turns = turns

    def on_session_started(self, info):
        self._turns._send("session_started", dict(info) if isinstance(info, dict) else {})

    def on_session_ended(self, reason):
        self._turns._send("session_ended", reason)

    def on_turn_started(self, context):
        self._turns._send("turn_started", context)

    def on_text(self, context, delta):
        self._turns._send("text", context, delta)

    def on_tool(self, context, name):
        self._turns._send("tool", context, name)

    def on_denial(self, context, tool, detail):
        self._turns._send("denial", context, tool, detail)

    def on_status(self, context, text):
        self._turns._send("status", context, text)

    def on_turn_ended(self, context, text, error):
        self._turns._send("turn_ended", context, text, error)

    def on_notice(self, text):
        self._turns._send("notice", text)

    def on_look(self, context, capture, refused):
        self._turns._send("look", context, capture, refused)

    def on_elevation(self, context, goal, notes, target, refused=None, artifacts=None):
        if refused is None:
            self._turns._send("elevation", context, goal, notes, target, artifacts)

    def on_artifact(self, context, record):
        self._turns._send("artifact", context, record)


class MiddlemanTurns(QObject):
    """See the module docstring. Create it on the Qt thread and call everything but the listener
    from there.

    `thread` is the timeline `Thread`; `store` a `ConversationStore` or None; `overlay` anything
    with `set_cursor_state(state, elapsed=None)` or None; `engine_pool` anything with `is_busy()`
    or None (the frontline's pool, for the cursor); `host_factory(listener)` returns the host.
    """

    state_changed = pyqtSignal()
    _event = pyqtSignal(str, object)

    def __init__(
        self,
        thread: Any,
        store: Any = None,
        overlay: Any = None,
        engine_pool: Any = None,
        *,
        command_queue: Optional[Any] = None,
        show_card: Optional[Callable[[str], None]] = None,
        run_host: Optional[Any] = None,
        orchestrator_enabled: Optional[bool] = None,
        artifacts: Optional[Any] = None,
        config: MiddlemanConfig = MIDDLEMAN_CONFIG,
        history_config: Optional[HistoryConfig] = None,
        engine_config: Optional[EngineConfig] = None,
        host_factory: Optional[Callable[[Any], Any]] = None,
        settle_ms: int = 2000,
        join_timeout_sec: float = 5.0,
        stream_interval_ms: int = STREAM_INTERVAL_MS,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._thread = thread
        self._store = store
        self._overlay = overlay
        self._engine_pool = engine_pool
        self._command_queue = command_queue
        self._show_card = show_card
        self._orchestrator_enabled = (
            ORCHESTRATION_CONFIG.enabled if orchestrator_enabled is None else bool(orchestrator_enabled)
        )
        self._run_host = run_host if self._orchestrator_enabled else None
        self._artifacts = artifacts
        self._config = config
        if history_config is None:
            history_config = getattr(store, "config", None) or HISTORY_CONFIG
        self._history = history_config
        self._engine_config = engine_config or ENGINE_CONFIG
        self._started_ms = int(time.time() * 1000)  # a copy named for an earlier time is a leftover
        self._settle_ms = int(settle_ms)

        self._open: Dict[str, _Exchange] = {}  # in submit order
        self._session_exchange_ids: set = set()
        self._switches_pending = 0
        self._closed = False
        self._stopping = False

        self._engine = str(config.engine).strip().lower()
        self._model, self._effort = _engine_view(self._config, self._engine)
        self._published: Optional[tuple] = None

        colls = _build_collaborators(
            parent=self, thread=thread, store=store, config=config, history=self._history,
            engine_config=self._engine_config, run_host=self._run_host,
            orchestrator_enabled=self._orchestrator_enabled, command_queue=command_queue,
            show_card=show_card, stream_interval_ms=stream_interval_ms, host_factory=host_factory,
            listener=_Listener(self), join_timeout_sec=join_timeout_sec, started_ms=self._started_ms,
            send_fn=self._send, guard_fn=self._guard, snapshot_fn=self._snapshot,
            artifacts_getter=lambda: self._artifacts, open_exchanges_getter=lambda: self._open,
            session_exchange_ids_getter=lambda: self._session_exchange_ids,
            engine_state_getter=lambda: (self._engine, self._model, self._effort),
            engine_getter=lambda: self._engine, closed_getter=lambda: self._closed,
            stopping_getter=lambda: self._stopping,
            clean_leftover_copies_fn=self._clean_leftover_copies,
            remove_file_fn=lambda p: self._remove_file(p),
        )
        self._pointing, self._notices, self._finisher = colls.pointing, colls.notices, colls.finisher
        self._elevation_coord = colls.elevation
        self._elevations = colls.elevation.elevations
        self._pending_elevation_notes = colls.elevation.pending_notes
        self._stream, self._stream_timer = colls.stream, colls.stream.timer
        self._artifact_coord, self._deeper = colls.artifact, colls.deeper
        self._host, self._worker_runner = colls.host, colls.worker

        self._elevation_coord.clean_leftover_elevations()
        self._event.connect(self._on_event, Qt.ConnectionType.QueuedConnection)
        self._apply_snapshot(self._snapshot(), engine_too=True)
        self._published = self._state_key()
        self._worker_runner.start()

    # ---- state the HUD reads ----------------------------------------------------------------------

    @property
    def engine(self) -> str:
        return self._engine

    @property
    def model(self) -> str:
        return self._model

    @property
    def effort(self) -> Optional[str]:
        return self._effort

    @property
    def busy(self) -> bool:
        """True while any exchange of the middle-man hasn't ended (queued, starting or running)."""
        return bool(self._open)

    @property
    def _last_frame(self) -> Optional[ScreenCapture]:
        return self._pointing.last_frame

    @_last_frame.setter
    def _last_frame(self, value: Optional[ScreenCapture]) -> None:
        self._pointing.last_frame = value

    @property
    def _session(self) -> Optional[_StoreSession]:
        return self._finisher.session

    @property
    def _closing(self) -> Optional[_StoreSession]:
        return self._finisher.closing

    @property
    def _waiting_notices(self) -> list[_Notice]:
        return self._notices.waiting_notices

    @property
    def _worker(self):
        return self._worker_runner.thread

    @property
    def _join_timeout(self) -> float:
        return self._worker_runner._join_timeout

    @_join_timeout.setter
    def _join_timeout(self, value: float) -> None:
        self._worker_runner._join_timeout = float(value)

    def _state_key(self) -> tuple:
        return (self._engine, self._model, self._effort, bool(self._open))

    def _publish_state(self) -> None:
        key = self._state_key()
        if key != self._published:
            self._published = key
            self.state_changed.emit()

    def _snapshot(self) -> Optional[dict]:
        try:
            state = self._host.state()
            return state if isinstance(state, dict) else None
        except Exception as e:  # noqa: BLE001
            log(f"middleman turns: the host's state raised {type(e).__name__}: {e}")
            return None

    def _apply_snapshot(self, state: Optional[dict], *, engine_too: bool) -> None:
        if not state or not engine_too:
            return
        engine = state.get("engine")
        if isinstance(engine, str) and engine:
            self._engine = engine
        model = state.get("model")
        if isinstance(model, str) and model:
            self._model = model
        elif isinstance(engine, str) and engine:
            self._model = _engine_view(self._config, engine)[0]
        if "effort" in state:
            self._effort = state.get("effort")

    # ---- the caller's entries (Qt thread) ---------------------------------------------------------

    def submit(self, prompt: str, capture: Any = None) -> bool:
        """Puts the prompt on the timeline and hands it to the host (on the worker thread). False for
        an empty prompt or after `shutdown()`. The exchange then ends on its own, whatever happens."""
        text = (prompt or "").strip() if isinstance(prompt, str) else ""
        if not text or self._closed:
            return False
        context = TurnContext(prompt=text, capture=capture, surface=SURFACE)
        ex = _Exchange(
            exchange_id=context.exchange_id, context=context, engine=self._engine, prompt=text,
            capture=capture, submitted_at=context.submitted_at,
        )
        self._thread.add_prompt(context, self._engine, target=AGENT)
        self._open[ex.exchange_id] = ex
        self._session_exchange_ids.add(ex.exchange_id)

        notes_to_send = self._elevation_coord.consume_pending_notes()
        if notes_to_send:
            prefix = "\n".join(notes_to_send)
            prompt_to_send = f"{prefix}\n\n{text}"
            ex.elevation_notes = notes_to_send
        else:
            prompt_to_send = text

        if self._session is not None:  # a session is open: the exchange claims its place now
            self._guard(self._finisher.claim, ex, self._session)
        self._set_cursor_thinking()
        self._worker_runner.enqueue(("submit", ex.exchange_id, prompt_to_send, capture))
        self._publish_state()
        return True

    def submit_deeper(self, context: Any, short_answer: str, *, capture: Any = None) -> bool:
        """The frontline's `[DEEPER]` hand-off (#063 MM9, decisions 4 to 8)."""
        if self._closed:
            return False
        built = self._deeper.build(context, short_answer, capture)
        if built is None:
            return False
        ex, prompt_to_send, copied_cap = built
        self._open[ex.exchange_id] = ex
        self._session_exchange_ids.add(ex.exchange_id)
        self._thread.set_state(ex.exchange_id, "running", HANDOFF_STATUS_TEXT, restart_clock=True)
        self._set_cursor_thinking()
        self._worker_runner.enqueue(("submit", ex.exchange_id, prompt_to_send, copied_cap))
        self._publish_state()
        return True

    @staticmethod
    def _remove_file(path: Optional[str]) -> None:
        remove_file(path)

    def cancel(self) -> bool:
        """Ends the running turn and everything queued behind it (the host ends the session). False
        when nothing was open. The exchanges end through the host's reports."""
        if self._closed or not self._open:
            return False
        self._worker_runner.enqueue(("cancel", list(self._open)))
        return True

    def switch_engine(self, engine: Optional[str] = None) -> bool:
        """Switches to the next engine in ENGINES (claude -> agy -> pi -> claude), or to `engine` if given.
        Refused (False) while any exchange is open: a switch ends the session, which would kill the answer being waited for."""
        if self._closed or self._open:
            return False
        if engine is not None:
            target = str(engine).strip().lower()
            if target not in ENGINES:
                return False
        else:
            idx = ENGINES.index(self._engine) if self._engine in ENGINES else 0
            target = ENGINES[(idx + 1) % len(ENGINES)]
        if target == self._engine:
            return True
        self._engine = target
        self._model, self._effort = _engine_view(self._config, target)
        self._switches_pending += 1
        self._worker_runner.enqueue(("switch", target))
        self._publish_state()
        return True

    def shutdown(self) -> None:
        """Ends what is still open (as cancelled, written to the store), ends the store session,
        stops the host and the worker thread (a bounded wait), and silences the listener. Safe to
        call twice. Call it before the conversation store stops."""
        if self._closed:
            return
        self._closed = True
        self._stopping = True
        self._stream.stop()
        for ex in list(self._open.values()):
            self._guard(self._finish, ex, error=CLOSING_TEXT, outcome=OUTCOME_CANCELLED)
        self._elevation_coord.cleanup_on_shutdown()
        self._finisher.shutdown_sessions()
        self._worker_runner.shutdown()

    # ---- the worker thread ------------------------------------------------------------------------

    def _send(self, name: str, *args: Any) -> None:
        """Called from any thread: queues one event for `_on_event` on the Qt thread."""
        if self._closed:
            return
        try:
            self._event.emit(name, args)
        except RuntimeError:  # the QObject is gone
            pass

    def _clean_leftover_copies(self) -> None:
        self._worker_runner.clean_leftover_copies()

    # ---- the events (Qt thread) -------------------------------------------------------------------

    def _on_event(self, name: str, args: tuple) -> None:
        if self._closed:
            return
        handlers = {
            "session_started": self._h_session_started,
            "session_ended": self._finisher.session_ended,
            "state": self._h_state,
            "turn_started": self._h_turn_started,
            "text": self._h_text,
            "tool": lambda ctx, tool: self._notices.handle_tool(self._exchange_of(ctx), tool),
            "status": lambda ctx, txt: self._notices.handle_status(self._exchange_of(ctx), txt),
            "notice": self._h_notice,
            "denial": lambda ctx, tool, detail: self._notices.handle_denial(self._exchange_of(ctx), tool, detail),
            "look": lambda ctx, cap, ref: self._pointing.handle_look(self._exchange_of(ctx), cap, ref, self._notices.attach_notice),
            "artifact": lambda ctx, rec: (ex := self._exchange_of(ctx)) and self._artifact_coord.handle_artifact(ex, rec, self._notices.attach_notice),
            "elevation": lambda ctx, g, n, t, a=None: (ex := self._exchange_of(ctx)) and self._elevation_coord.handle_elevation(ex, g, n, t, a),
            "artifact_open_failed": self._artifact_coord.handle_open_failed,
            "artifact_save_result": self._artifact_coord.handle_save_result,
            "elevation_approved": lambda ex_id, elev_id, res: self._elevation_coord.handle_approved(ex_id, elev_id, res, closed=self._closed),
            "turn_ended": self._h_turn_ended,
            "refused": self._h_refused,
            "cancel_done": self._h_cancel_done,
        }
        self._guard(handlers[name], *args)

    @staticmethod
    def _guard(fn: Callable, *args: Any, **kwargs: Any) -> None:
        """A slot must not raise: PyQt aborts the process on an exception that escapes one."""
        try:
            fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001
            log_once(f"middleman turns: {getattr(fn, '__name__', 'a handler')} raised {type(e).__name__}: {e}")

    def _exchange_of(self, context: Any) -> Optional[_Exchange]:
        exchange_id = getattr(context, "exchange_id", None)
        return self._open.get(exchange_id) if isinstance(exchange_id, str) else None

    def _h_session_started(self, info: dict) -> None:
        engine, model, effort = self._finisher.session_started(info, self._engine)
        self._session_exchange_ids = {ex.exchange_id for ex in self._open.values()}
        self._engine = engine
        if model:
            self._model = model
        if isinstance(effort, str) or effort is None:
            self._effort = effort
        self._publish_state()

    def _h_state(self, state: Optional[dict], switch_done: bool) -> None:
        if switch_done:
            self._switches_pending = max(0, self._switches_pending - 1)
        # A snapshot taken before a switch ran must not undo it on the badge.
        self._apply_snapshot(state, engine_too=self._switches_pending == 0)
        self._publish_state()

    def _h_turn_started(self, context: Any) -> None:
        ex = self._exchange_of(context)
        if ex is None:
            return
        self._session_exchange_ids.add(ex.exchange_id)
        ex.started_at = time.time()
        if ex.session is None:  # one claimed at submit keeps the session its prompt entry is in
            ex.session = self._session
        if not ex.handoff:
            self._guard(self._finisher.claim, ex, ex.session)
        if ex.handoff:  # the exchange is the frontline's: set by id, and the status stays the hand-off's
            self._thread.set_state(ex.exchange_id, "running", HANDOFF_STATUS_TEXT)
        else:
            self._thread.mark_started(ex.context, target=AGENT)
        self._notices.flush_waiting_notices(ex)

    def _h_text(self, context: Any, delta: Any) -> None:
        """Text the agent wrote: added to the exchange's running text (a blank line first when a tool
        call came since the last text); the timer shows it. Nothing is written to the thread here."""
        ex = self._exchange_of(context)
        if ex is not None:
            self._stream.handle_text(ex, delta, self._notices.set_activity)

    def _flush_stream(self) -> None:
        """One tick: flushes changed streaming exchanges to the thread model."""
        self._stream.flush()

    def _h_notice(self, text: Any) -> None:
        self._notices.handle_notice(text)

    def approve_elevation(self, exchange_id: str, elevation_id: str) -> None:
        """Approves a pending elevation proposal (#063 MM10, decision 9)."""
        self._elevation_coord.approve(exchange_id, elevation_id, closed=self._closed)

    def open_artifact(self, exchange_id: str, artifact_id: str, version: int) -> None:
        """Opens an artifact QuickLook preview (or default app fallback) off the Qt thread (#063 MM11)."""
        self._artifact_coord.open_artifact(exchange_id, artifact_id, version, closed=self._closed, opener=open_artifact)

    def save_artifact(self, exchange_id: str, artifact_id: str, version: int, target_path: str) -> None:
        """Saves the artifact source file to target_path off the Qt thread (#063 MM11)."""
        self._artifact_coord.save_artifact(exchange_id, artifact_id, version, target_path, closed=self._closed)

    def decline_elevation(self, exchange_id: str, elevation_id: str) -> None:
        """Declines a pending elevation proposal (#063 MM10, decision 10)."""
        self._elevation_coord.decline(exchange_id, elevation_id, closed=self._closed)

    def _h_turn_ended(self, context: Any, text: Any, error: Any) -> None:
        ex = self._exchange_of(context)
        if ex is None:
            return
        if error:
            error_text = str(error)
            outcome = OUTCOME_CANCELLED if error_text.startswith(CANCELLED_PREFIX) else OUTCOME_ERROR
            self._finish(ex, error=error_text, outcome=outcome)
        else:
            self._finish(ex, text=text if isinstance(text, str) else None)

    def _h_refused(self, exchange_id: str, reason: str) -> None:
        ex = self._open.get(exchange_id)
        if ex is not None:
            self._finish(ex, error=reason, outcome=OUTCOME_ERROR)

    def _h_cancel_done(self, ids: list) -> None:
        """The host ended everything it held when the cancel ran. What it didn't report within
        `settle_ms` (its reports arrive on other threads) is ended here, as cancelled."""
        QTimer.singleShot(self._settle_ms, lambda: self._guard(self._reconcile, ids))

    def _reconcile(self, ids: list) -> None:
        if self._closed:
            return
        for exchange_id in ids:
            ex = self._open.get(exchange_id)
            if ex is not None:
                self._finish(ex, error=RECONCILED_TEXT, outcome=OUTCOME_CANCELLED)

    # ---- ending an exchange -----------------------------------------------------------------------

    def _finish(self, ex: _Exchange, *, text: Optional[str] = None, error: Optional[str] = None,
                outcome: Optional[str] = None) -> None:
        """The one place an exchange ends: the thread model first (what the user sees), then the
        store, then the cursor. Once per exchange."""
        self._finisher.finish(
            ex,
            text=text,
            error=error,
            outcome=outcome,
            sync_stream_timer_fn=self._stream.sync_timer,
            on_finished_fn=self._on_exchange_finished,
        )

    def _on_exchange_finished(self) -> None:
        self._set_cursor_after_turn()
        self._publish_state()

    # ---- the overlay's cursor ---------------------------------------------------------------------

    def _set_cursor_thinking(self) -> None:
        if self._overlay is not None:
            self._guard(self._overlay.set_cursor_state, "thinking", elapsed=0.0)

    def _set_cursor_after_turn(self) -> None:
        """"idle" once no middle-man exchange is open and the frontline isn't busy either."""
        if self._overlay is None or self._open:
            return
        busy = False
        if self._engine_pool is not None:
            try:
                busy = bool(self._engine_pool.is_busy())
            except Exception:  # noqa: BLE001
                busy = False
        if not busy:
            self._guard(self._overlay.set_cursor_state, "idle")
