"""Turn finishing and conversation-store session lifecycle for `MiddlemanTurns` (#144, F28).

Job: manages store sessions (`begin_session`, `end_session`, closing-session hold), claims prompt
entries, archives captures, finalizes exchanges onto the timeline `Thread` and `ConversationStore`,
and appends standalone exchange notices.

Threads: all methods run on the Qt thread only.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional, Tuple

from src.config import HistoryConfig
from src.middleman.turns_pointing import ParsedTurnReply, PointingCoordinator
from src.middleman.turns_types import (
    AGENT,
    HANDOFF_CANCELLED_TEXT,
    HANDOFF_FAILED_PREFIX,
    HANDOFF_STATUS_TEXT,
    NO_ANSWER_TEXT,
    STOPPED_NOTE,
    SURFACE,
    TOOL_STATUS_TEXT,
    WRITING_STATUS_TEXT,
    _Exchange,
    _Notice,
    _StoreSession,
)
from src.transcript import (
    OUTCOME_ANSWERED,
    OUTCOME_CANCELLED,
    OUTCOME_ERROR,
    archive_capture,
    local_iso,
    log_once,
)


class TurnFinisher:
    """Manages store sessions and finalizes completed, errored, or cancelled exchanges."""

    def __init__(
        self,
        *,
        thread: Any,
        store: Any,
        history_config: HistoryConfig,
        pointing: PointingCoordinator,
        guard_fn: Callable[..., None],
        open_exchanges_getter: Callable[[], Dict[str, _Exchange]],
        engine_state_getter: Callable[[], Tuple[str, str, Optional[str]]],
        remove_file_fn: Callable[[Optional[str]], None],
        attach_notice_fn: Callable[[_Exchange, _Notice], None],
        waiting_notices_getter: Optional[Callable[[], list[_Notice]]] = None,
    ) -> None:
        self._thread = thread
        self._store = store
        self._history = history_config
        self._pointing = pointing
        self._guard = guard_fn
        self._open_exchanges_getter = open_exchanges_getter
        self._engine_state_getter = engine_state_getter
        self._remove_file = remove_file_fn
        self._attach_notice = attach_notice_fn
        self._waiting_notices_getter = waiting_notices_getter or (lambda: [])

        self.session: Optional[_StoreSession] = None
        self.closing: Optional[_StoreSession] = None
        self.last_session_id: Optional[str] = None

    @property
    def waiting_notices(self) -> list[_Notice]:
        return self._waiting_notices_getter()

    def attach_notice(self, ex: _Exchange, notice: _Notice) -> None:
        ex.notices.append(notice)
        self._thread.add_part(ex.exchange_id, "notice", agent=AGENT, text=notice.text, data=notice.data)

    def session_started(self, info: dict, current_engine: str) -> Tuple[str, Optional[str], Any]:
        """Opens a new store session and claims any unclaimed open non-handoff exchanges (Qt thread)."""
        self.seal_closing()
        if self.session is not None:
            self.end_store_session(self.session)
        engine = info.get("engine") if isinstance(info.get("engine"), str) else current_engine
        model, effort = info.get("model"), info.get("effort")
        session = _StoreSession(None)
        if self._store is not None:
            try:
                session.session_id = self._store.begin_session(
                    AGENT,
                    engine=engine,
                    model=model,
                    effort=effort,
                    previous_session_id=self.last_session_id,
                    raw_stream_path=info.get("raw_stream_path"),
                )
            except Exception as e:  # noqa: BLE001
                log_once(f"middleman turns: could not open a store session: {e}")
        if session.session_id:
            self.last_session_id = session.session_id
        self.session = session
        for ex in list(self._open_exchanges_getter().values()):
            if ex.session is None and not ex.handoff:
                self._guard(self.claim, ex, session)
        return engine, model if isinstance(model, str) and model else None, effort

    def session_ended(self, reason: Any) -> None:
        """Ends or holds the current store session until its interrupted exchanges finish (Qt thread)."""
        session, self.session = self.session, None
        if session is None:
            return
        self.seal_closing()
        open_exchanges = self._open_exchanges_getter()
        waiting = {ex.exchange_id for ex in open_exchanges.values() if ex.session is session or ex.session is None}
        if reason != "idle" and waiting:
            session.waiting = waiting
            self.closing = session
        else:
            self.end_store_session(session)

    def holds(self, session: _StoreSession) -> bool:
        open_exchanges = self._open_exchanges_getter()
        return any(exchange_id in open_exchanges for exchange_id in session.waiting)

    def end_store_session(self, session: _StoreSession) -> None:
        if session.sealed:
            return
        session.sealed = True
        if session.session_id and self._store is not None:
            self._store.end_session(session.session_id)

    def seal_closing(self) -> None:
        session, self.closing = self.closing, None
        if session is not None:
            self.end_store_session(session)

    def seal_closing_if_done(self) -> None:
        if self.closing is not None and not self.holds(self.closing):
            self.seal_closing()

    def shutdown_sessions(self) -> None:
        self._guard(self.seal_closing)
        session, self.session = self.session, None
        if session is not None:
            self._guard(self.end_store_session, session)

    def claim(self, ex: _Exchange, session: Optional[_StoreSession]) -> None:
        """Writes the exchange's prompt entry into `session` once (Qt thread)."""
        if ex.claimed or ex.handoff or self._store is None or session is None:
            return
        ex.claimed = True
        ex.session = session
        if session.session_id is not None:
            self.write_prompt(ex, session.session_id)

    def write_prompt(self, ex: _Exchange, session_id: str) -> None:
        data: Dict[str, Any] = {"engine": ex.engine}
        elevation_notes = getattr(ex, "elevation_notes", None)
        if elevation_notes:
            data["elevation_notes"] = list(elevation_notes)
        self._store.add_entry(
            session_id,
            ex.exchange_id,
            "prompt",
            agent=AGENT,
            text=ex.prompt,
            surface=SURFACE,
            ts=local_iso(ex.submitted_at),
            data=data,
        )

    def add_exchange_notice(self, exchange_id: str, text: str) -> None:
        """Adds a notice to an open or already-finished exchange and writes it to the store (Qt thread)."""
        notice = _Notice(text=text, data=None, ts=local_iso(time.time()), kind="notice")
        ex = self._open_exchanges_getter().get(exchange_id)
        if ex is not None:
            self._attach_notice(ex, notice)
            return
        self._thread.add_part(exchange_id, "notice", agent=AGENT, text=text)
        if self._store is None:
            return
        try:
            session = self.session
            own_session = False
            if session is None or session.session_id is None or session.sealed:
                own_session = True
                engine, model, effort = self._engine_state_getter()
                session = _StoreSession(
                    self._store.begin_session(
                        AGENT,
                        engine=engine,
                        model=model,
                        effort=effort,
                        previous_session_id=self.last_session_id,
                    )
                )
            sid = session.session_id
            if sid:
                self._store.add_entry(
                    sid, exchange_id, "notice", agent=AGENT, text=text, ts=local_iso(time.time())
                )
            if own_session and sid:
                self._store.end_session(sid)
        except Exception as e:
            log_once(f"middleman turns: could not store notice for {exchange_id}: {e}")

    @staticmethod
    def _resolve_outcome(
        reply_info: ParsedTurnReply, error: Optional[str], outcome: Optional[str]
    ) -> Tuple[Optional[str], Optional[str], str, bool, Optional[str], Optional[str]]:
        text = reply_info.text
        card = reply_info.card
        raw_tags = reply_info.raw_tags
        no_answer = False
        if error is None and not (text and text.strip()):
            error, outcome = NO_ANSWER_TEXT, OUTCOME_ERROR
            no_answer = True
            card = None
            raw_tags = None
        resolved_outcome = (outcome or OUTCOME_ERROR) if error is not None else OUTCOME_ANSWERED
        return text, error, resolved_outcome, no_answer, card, raw_tags

    def _archive_look_captures(self, ex: _Exchange) -> None:
        for cap, notice in ex.look_captures:
            path = getattr(cap, "path", None)
            if path:
                archived, _ok = archive_capture(path, self._history.archive_dir, when=ex.submitted_at)
                if archived:
                    if notice.data is None:
                        notice.data = {}
                    notice.data["screenshot"] = archived

    def _add_incomplete_reply(self, ex: _Exchange, kept: str, duration: float) -> None:
        if kept:
            self._thread.add_part(
                ex.exchange_id,
                "reply",
                agent=AGENT,
                text=kept,
                form="long",
                shown_on="panel",
                note=STOPPED_NOTE,
                duration_sec=duration,
                data={"incomplete": True},
            )

    @staticmethod
    def handoff_error_text(error: str, outcome: str, no_answer: bool) -> str:
        if no_answer:
            return NO_ANSWER_TEXT
        if outcome == OUTCOME_CANCELLED:
            return HANDOFF_CANCELLED_TEXT
        return f"{HANDOFF_FAILED_PREFIX}{error}"

    def _archive_prompt_capture(self, ex: _Exchange) -> Optional[str]:
        capture = getattr(ex.context, "capture", None)
        path = getattr(capture, "path", None)
        if not path:
            return None
        archived, _ok = archive_capture(path, self._history.archive_dir, when=ex.submitted_at)
        return archived

    def _finish_handoff(
        self,
        ex: _Exchange,
        text: Optional[str],
        error: Optional[str],
        outcome: str,
        no_answer: bool,
        kept: str,
        duration: float,
        raw_tags: Optional[str],
    ) -> Tuple[Optional[str], str, Optional[str]]:
        if error is not None:
            error = self.handoff_error_text(error, outcome, no_answer)
            self._add_incomplete_reply(ex, kept, duration)
            self._thread.add_part(ex.exchange_id, "error", agent=AGENT, text=error, shown_on="panel")
        else:
            self._thread.add_part(
                ex.exchange_id,
                "reply",
                agent=AGENT,
                text=text,
                form="long",
                shown_on="panel",
                duration_sec=duration,
                data={"tags": raw_tags} if raw_tags else None,
            )
        ex.context.outcome = OUTCOME_ANSWERED
        self._thread.set_state(ex.exchange_id, "answered")
        self._remove_file(ex.copy_path)
        return error, OUTCOME_ANSWERED, None

    def _finish_normal(
        self,
        ex: _Exchange,
        text: Optional[str],
        error: Optional[str],
        outcome: str,
        kept: str,
        duration: float,
        parsed: Any,
        card: Optional[str],
        raw_tags: Optional[str],
    ) -> Optional[str]:
        if error is not None:
            self._add_incomplete_reply(ex, kept, duration)
            self._thread.add_error(ex.context, error, outcome)
        else:
            self._pointing.warn_if_no_frame(ex, parsed, self._attach_notice)
            if card:
                self._thread.add_part(
                    ex.exchange_id, "reply", agent=AGENT, text=card, form="short", shown_on="card"
                )
            self._thread.add_part(
                ex.exchange_id,
                "reply",
                agent=AGENT,
                text=text,
                form="long",
                shown_on="panel",
                duration_sec=duration,
                data={"tags": raw_tags} if raw_tags else None,
            )
            self._thread.set_state(ex.exchange_id, "answered")
            self._pointing.apply_pointing(ex, parsed, card)
        return self._archive_prompt_capture(ex)

    def _resolve_store_session(self, ex: _Exchange) -> Tuple[_StoreSession, bool]:
        session = ex.session or self.session
        if session is None and self.closing is not None and ex.exchange_id in self.closing.waiting:
            session = self.closing
        if session is not None:
            return session, False
        _, model, effort = self._engine_state_getter()
        own = _StoreSession(
            self._store.begin_session(
                AGENT,
                engine=ex.engine,
                model=model,
                effort=effort,
                previous_session_id=self.last_session_id,
            )
        )
        return own, True

    def write_store(
        self,
        ex: _Exchange,
        text: Optional[str],
        error: Optional[str],
        outcome: str,
        duration: float,
        now: float,
        kept: str = "",
        card: Optional[str] = None,
        raw_tags: Optional[str] = None,
    ) -> None:
        if self._store is None:
            return
        session, own_session = self._resolve_store_session(ex)
        sid = session.session_id
        if sid is None:
            return
        store = self._store
        if not ex.handoff and not ex.claimed:
            ex.claimed = True
            self.write_prompt(ex, sid)
        for notice in ex.notices:
            store.add_entry(
                sid, ex.exchange_id, notice.kind, agent=AGENT, text=notice.text, data=notice.data, ts=notice.ts
            )
        data = {"engine": ex.engine, "outcome": outcome}
        if kept:
            store.add_entry(
                sid,
                ex.exchange_id,
                "reply",
                agent=AGENT,
                text=kept,
                form="long",
                shown_on="panel",
                data={**data, "incomplete": True, "note": STOPPED_NOTE},
                duration_sec=duration,
                ts=local_iso(now),
            )
        if error is not None:
            store.add_entry(
                sid,
                ex.exchange_id,
                "error",
                agent=AGENT,
                text=error,
                shown_on="panel",
                data=data,
                duration_sec=duration,
                ts=local_iso(now),
            )
        else:
            if card and not ex.handoff:
                store.add_entry(
                    sid,
                    ex.exchange_id,
                    "reply",
                    agent=AGENT,
                    text=card,
                    form="short",
                    shown_on="card",
                    data=data,
                    ts=local_iso(now),
                )
            reply_data = {**data, "tags": raw_tags} if raw_tags else data
            store.add_entry(
                sid,
                ex.exchange_id,
                "reply",
                agent=AGENT,
                text=text or "",
                form="long",
                shown_on="panel",
                data=reply_data,
                duration_sec=duration,
                ts=local_iso(now),
            )
        if own_session:
            store.end_session(sid)

    def finish(
        self,
        ex: _Exchange,
        *,
        text: Optional[str] = None,
        error: Optional[str] = None,
        outcome: Optional[str] = None,
        sync_stream_timer_fn: Optional[Callable[[], None]] = None,
        on_finished_fn: Callable[[], None],
    ) -> None:
        """Finalizes `ex` once on the timeline, store, and cursor (Qt thread)."""
        if ex.ended:
            return
        ex.ended = True
        self._open_exchanges_getter().pop(ex.exchange_id, None)

        written = ex.text.strip()
        if error is None and written:
            text = written

        reply_info = self._pointing.parse_reply(text, error, written)
        text, error, resolved_outcome, no_answer, card, raw_tags = self._resolve_outcome(
            reply_info, error, outcome
        )
        ex.context.outcome = resolved_outcome
        now = time.time()
        duration = round(max(0.0, now - (ex.started_at or ex.submitted_at)), 3)

        self._archive_look_captures(ex)

        if ex.handoff:
            error, resolved_outcome, screenshot = self._finish_handoff(
                ex, text, error, resolved_outcome, no_answer, reply_info.kept, duration, raw_tags
            )
        else:
            screenshot = self._finish_normal(
                ex, text, error, resolved_outcome, reply_info.kept, duration, reply_info.parsed, card, raw_tags
            )

        self._guard(
            self.write_store,
            ex,
            text,
            error,
            resolved_outcome,
            duration,
            now,
            reply_info.kept,
            card=card,
            raw_tags=raw_tags,
        )
        if screenshot and self._store is not None:
            self._guard(self._store.set_prompt_screenshot, ex.exchange_id, screenshot)
        if sync_stream_timer_fn is not None:
            sync_stream_timer_fn()
        self.seal_closing_if_done()
        on_finished_fn()
