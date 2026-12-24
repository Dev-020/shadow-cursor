"""
In-memory conversation model and store-backed thread paging (#062 phase H1).

Qt signals and `QObject`s only -- no widgets, so this module can be exercised without a display.
Each `Thread` holds the exchanges for one target (e.g. `"frontline"`), ordered oldest first,
bounded to `max_in_memory` on live appends, and pages older exchanges from `conversation_store` on
a short-lived background reader thread that closes its own thread-local SQLite connection before
returning results to the Qt thread.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PyQt6.QtCore import QObject, Qt, pyqtSignal

from src import conversation_store
from src.orchestration import ledger
from src.orchestration.ledger import LedgerError
from src.orchestration.orchestrator import describe_hand_off
from src.transcript import log_once

AGENT_NAMES: dict[str, str] = {
    "frontline": "Frontline",
    "middleman": "Middle-man",
}

EXCHANGE_STATES: tuple[str, ...] = ("queued", "running", "answered", "error", "cancelled")

# What an exchange that was stored with a prompt and never an answer shows (a crash cut it short).
NO_ANSWER_RECORDED_TEXT = "No answer was recorded."


@dataclass
class Part:
    """One reply or error part of an exchange (`thought`, `tool`, and `notice` reserved for #063)."""

    kind: str
    agent: str = "frontline"
    form: str | None = None
    shown_on: str | None = None
    text: str = ""
    note: str = ""
    duration_sec: float | None = None
    data: dict[str, Any] | None = None
    partial: bool = False
    state: str = ""
    result_text: str = ""


def part_label(part: Part) -> str:
    """Human-readable header label for a part in the reading panel."""
    agent_name = AGENT_NAMES.get(part.agent, part.agent.capitalize() if part.agent else "Frontline")
    if part.kind == "error":
        return f"Error · {agent_name}"
    if part.kind == "reply":
        form_name = "Long" if part.form == "long" else "Short"
        if part.shown_on == "card":
            return f"{form_name} · {agent_name} · shown on card"
        if part.shown_on == "panel":
            return f"{form_name} · {agent_name} · shown in panel"
        return f"{form_name} · {agent_name}"
    if part.kind == "elevation":
        return "Proposed for the orchestrator"
    if part.kind == "artifact":
        if part.data and isinstance(part.data, dict) and part.data.get("artifact", {}).get("kind") == "figure":
            return "Figure"
        return "Document"
    kind_name = part.kind.capitalize() if part.kind else "Part"
    return f"{kind_name} · {agent_name}"


@dataclass
class Exchange:
    """One prompt and its reply/error parts in a conversation thread."""

    exchange_id: str
    target: str = "frontline"
    engine: str = ""
    prompt: str = ""
    surface: str = "capsule"
    has_screenshot: bool = False
    submitted_at: float = 0.0
    state: str = "queued"
    status: str = ""
    started_at: float | None = None
    parts: list[Part] = field(default_factory=list)
    first_seq: int | None = None

    def visible_parts(self, *, include_collapsed: bool = False) -> list[Part]:
        """Every part, except that a short reply is collapsed when a long reply exists."""
        if include_collapsed:
            return list(self.parts)
        has_long_reply = any(p.kind == "reply" and p.form == "long" for p in self.parts)
        if not has_long_reply:
            return list(self.parts)
        return [p for p in self.parts if not (p.kind == "reply" and p.form == "short")]


def _parse_iso_timestamp(ts: str | None) -> float:
    if not ts or not isinstance(ts, str):
        return 0.0
    try:
        return datetime.fromisoformat(ts.strip()).timestamp()
    except ValueError:
        return 0.0


def _describe_overlay_command(command: dict[str, Any]) -> str:
    action = command.get("action")
    if action == "cursor":
        return f'point ({command.get("x")}, {command.get("y")}) "{command.get("label", "")}"'
    if action == "cursors":
        markers = command.get("markers")
        return f"{len(markers) if isinstance(markers, list) else 0} marker(s)"
    if action == "highlight":
        regions = command.get("regions")
        return f"{len(regions) if isinstance(regions, list) else 0} highlight(s)"
    if action == "shapes":
        shapes = command.get("shapes")
        return f"{len(shapes) if isinstance(shapes, list) else 0} shape(s)"
    if action == "caption":
        text = command.get("text")
        return f'caption "{text[:40] if isinstance(text, str) else ""}"'
    return str(action)


def _store_prompt_metadata(
    store_exchange: conversation_store.Exchange,
) -> tuple[str, str, bool, float, int | None]:
    prompt_entry = store_exchange.prompt
    prompt_text = prompt_entry.text if prompt_entry is not None else ""
    surface = (
        prompt_entry.surface
        if prompt_entry is not None and prompt_entry.surface
        else "capsule"
    )
    has_screenshot = bool(prompt_entry.screenshot_path) if prompt_entry is not None else False
    if prompt_entry is not None:
        submitted_at = _parse_iso_timestamp(prompt_entry.ts)
    elif store_exchange.entries:
        submitted_at = _parse_iso_timestamp(store_exchange.entries[0].ts)
    else:
        submitted_at = 0.0

    all_entries: list[conversation_store.Entry] = []
    if prompt_entry is not None:
        all_entries.append(prompt_entry)
    all_entries.extend(store_exchange.entries)
    seqs = [e.seq for e in all_entries if e.seq is not None]
    first_seq = min(seqs) if seqs else None
    return prompt_text, surface, has_screenshot, submitted_at, first_seq


def _collect_elevation_decisions(
    entries: list[conversation_store.Entry],
) -> dict[str, dict[str, Any]]:
    decisions: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry.kind != "notice" or not isinstance(entry.data, dict):
            continue
        dec = entry.data.get("elevation_decision")
        if isinstance(dec, dict) and "id" in dec:
            decisions[str(dec["id"])] = dec
    return decisions


def _resolve_elevation_decision(
    elev_id: str,
    elevation_decisions: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    dec = elevation_decisions.get(elev_id)
    if dec is None:
        return "expired", ""
    decision = dec.get("decision")
    if decision == "approved":
        res = dec.get("result", {})
        elev_result = describe_hand_off(res) if isinstance(res, dict) else ""
        if isinstance(res, dict) and ("refused" in res or res.get("unavailable")):
            return "refused", elev_result
        return "approved", elev_result
    if decision == "declined":
        return "declined", ""
    return "expired", ""


def _store_elevation_part(
    entry: conversation_store.Entry,
    data: dict[str, Any],
    elevation_decisions: dict[str, dict[str, Any]],
) -> Part:
    raw_elev = data.get("elevation")
    elev_dict = raw_elev if isinstance(raw_elev, dict) else {}
    elev_state, elev_result = _resolve_elevation_decision(
        str(elev_dict.get("id", "")), elevation_decisions
    )
    elev_dict["state"] = elev_state
    elev_dict["result_text"] = elev_result
    return Part(
        kind="elevation",
        agent="middleman",
        form=entry.form,
        shown_on=entry.shown_on,
        text=elev_dict.get("goal", "") or (entry.text or ""),
        note=str(elev_dict.get("notes") or ""),
        duration_sec=entry.duration_sec,
        data=data,
        state=elev_state,
        result_text=elev_result,
    )


def _store_artifact_part(entry: conversation_store.Entry, data: dict[str, Any]) -> Part:
    raw_art = data.get("artifact")
    art_dict = raw_art if isinstance(raw_art, dict) else {}
    return Part(
        kind="artifact",
        agent="middleman",
        form=entry.form,
        shown_on=entry.shown_on,
        text=art_dict.get("title", "") or (entry.text or ""),
        note="",
        duration_sec=entry.duration_sec,
        data=data,
    )


def _is_tags_only_reply(
    entry: conversation_store.Entry, data: dict[str, Any] | None
) -> bool:
    if entry.kind != "reply" or data is None:
        return False
    if "display_text" not in data or data.get("display_text") != "":
        return False
    tags = data.get("tags")
    return bool(data.get("overlay_commands") or (isinstance(tags, dict) and tags.get("found_tag")))


def _reply_or_error_state(
    kind: str, data: dict[str, Any] | None
) -> str:
    raw_outcome = data.get("outcome") if data is not None else None
    if isinstance(raw_outcome, str) and raw_outcome in EXCHANGE_STATES:
        return raw_outcome
    return "answered" if kind == "reply" else "error"


def _store_reply_or_error_part(
    entry: conversation_store.Entry,
    data: dict[str, Any] | None,
    effective_target: str,
    surface: str,
) -> tuple[Part, str]:
    form = (entry.form or "short") if entry.kind == "reply" else None
    shown_on = entry.shown_on
    if shown_on is None and (entry.agent == "frontline" or entry.agent is None):
        shown_on = "panel" if surface == "hud" else "card"
    part_text = entry.text
    note = data["note"] if data is not None and isinstance(data.get("note"), str) else ""
    if _is_tags_only_reply(entry, data):
        part_text = ""
        raw_commands = data.get("overlay_commands") if data is not None else None
        if not note and isinstance(raw_commands, list):
            note = ", ".join(
                _describe_overlay_command(cmd)
                for cmd in raw_commands
                if isinstance(cmd, dict)
            )
    part = Part(
        kind=entry.kind,
        agent=entry.agent or effective_target,
        form=form,
        shown_on=shown_on,
        text=part_text,
        note=note,
        duration_sec=entry.duration_sec,
        data=data,
    )
    return part, _reply_or_error_state(entry.kind, data)


def _entry_to_store_part(
    entry: conversation_store.Entry,
    data: dict[str, Any] | None,
    effective_target: str,
    surface: str,
    elevation_decisions: dict[str, dict[str, Any]],
) -> tuple[Part | None, str | None]:
    if entry.kind == "notice" and data is not None:
        if "elevation_decision" in data:
            return None, None
        if "elevation" in data:
            return _store_elevation_part(entry, data, elevation_decisions), None
        if "artifact" in data:
            return _store_artifact_part(entry, data), None
    if entry.kind in ("thought", "tool", "notice"):
        return (
            Part(
                kind=entry.kind,
                agent=entry.agent or effective_target,
                form=entry.form,
                shown_on=entry.shown_on,
                text=entry.text or "",
                note="",
                duration_sec=entry.duration_sec,
                data=data,
            ),
            None,
        )
    if entry.kind in ("reply", "error"):
        return _store_reply_or_error_part(entry, data, effective_target, surface)
    return None, None


def _update_engine_and_prompt(
    data: dict[str, Any] | None, engine: str, prompt_text: str
) -> tuple[str, str]:
    if data is None:
        return engine, prompt_text
    raw_engine = data.get("engine")
    if isinstance(raw_engine, str) and raw_engine and not engine:
        engine = raw_engine
    if not prompt_text and isinstance(data.get("prompt"), str):
        prompt_text = data["prompt"]
    return engine, prompt_text


def _prompt_engine_fallback(
    prompt_entry: conversation_store.Entry | None, engine: str
) -> str:
    if engine or prompt_entry is None or not isinstance(prompt_entry.data, dict):
        return engine
    raw_engine = prompt_entry.data.get("engine")
    return raw_engine if isinstance(raw_engine, str) else engine


def _no_answer_part(effective_target: str, surface: str) -> Part:
    shown_on = ("panel" if surface == "hud" else "card") if effective_target == "frontline" else "panel"
    return Part(
        kind="error",
        agent=effective_target,
        shown_on=shown_on,
        text=NO_ANSWER_RECORDED_TEXT,
    )


def exchange_from_store(
    store_exchange: conversation_store.Exchange,
    target: str = "frontline",
) -> Exchange:
    """Converts a `conversation_store.Exchange` row group into a conversation `Exchange`."""
    effective_target = store_exchange.role or target
    prompt_entry = store_exchange.prompt
    prompt_text, surface, has_screenshot, submitted_at, first_seq = _store_prompt_metadata(
        store_exchange
    )
    parts: list[Part] = []
    engine = ""
    state = "queued"
    elevation_decisions = _collect_elevation_decisions(store_exchange.entries)

    for entry in store_exchange.entries:
        if entry.kind == "status":
            continue
        data = entry.data if isinstance(entry.data, dict) else None
        engine, prompt_text = _update_engine_and_prompt(data, engine, prompt_text)
        part, new_state = _entry_to_store_part(
            entry, data, effective_target, surface, elevation_decisions
        )
        if part is not None:
            parts.append(part)
        if new_state is not None:
            state = new_state

    engine = _prompt_engine_fallback(prompt_entry, engine)

    # A prompt with no reply and no error: the exchange was cut short (a crash) and nothing will
    # ever finish it, so it is shown as ended rather than "queued" forever (#063 MM4, decision 3).
    # `Thread._on_load_finished` never lets this replace an exchange the thread already holds.
    if prompt_entry is not None and not any(p.kind in ("reply", "error") for p in parts):
        parts.append(_no_answer_part(effective_target, surface))
        state = "error"

    return Exchange(
        exchange_id=store_exchange.exchange_id,
        target=effective_target,
        engine=engine,
        prompt=prompt_text,
        surface=surface,
        has_screenshot=has_screenshot,
        submitted_at=submitted_at,
        state=state,
        status="",
        started_at=None,
        parts=parts,
        first_seq=first_seq,
    )


class Thread(QObject):
    """The exchanges for one target, ordered oldest first, with live updates and store paging."""

    exchange_added = pyqtSignal(str)
    exchange_updated = pyqtSignal(str)
    older_loaded = pyqtSignal(list)
    trimmed = pyqtSignal(list)
    _load_finished = pyqtSignal(object, object)

    def __init__(
        self,
        target: str = "frontline",
        *,
        reader: Callable[[int | None, int], list[conversation_store.Exchange]] | None = None,
        closer: Callable[[], None] | None = None,
        page_size: int = 30,
        max_in_memory: int = 200,
        run_async: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.target = target
        self.reader = reader
        self.closer = closer
        self.page_size = page_size
        self.max_in_memory = max_in_memory
        self.run_async = run_async

        self.exchanges: list[Exchange] = []
        self._by_id: dict[str, Exchange] = {}
        self._running_by_engine: dict[tuple[str, str], str] = {}
        self.has_older: bool = reader is not None
        self._loading: bool = False
        self._load_before_seq: int | None = None

        self._load_finished.connect(
            self._on_load_finished,
            Qt.ConnectionType.QueuedConnection,
        )

    def get(self, exchange_id: str) -> Exchange | None:
        """Returns the in-memory `Exchange` with `exchange_id`, or `None`."""
        return self._by_id.get(exchange_id)

    def exchange(self, exchange_id: str) -> Exchange | None:
        """Alias for `get(exchange_id)`."""
        return self._by_id.get(exchange_id)

    # ---- live updates ----------------------------------------------------

    def add_prompt(self, context: Any, engine: str = "", *, target: str | None = None) -> Exchange | None:
        """Appends a new `'queued'` exchange for `context` and emits `exchange_added` (plus
        `trimmed` when appending past `max_in_memory`)."""
        if context is None:
            return None
        raw_id = getattr(context, "exchange_id", None)
        exchange_id = (
            raw_id.strip()
            if isinstance(raw_id, str) and raw_id.strip()
            else uuid.uuid4().hex
        )
        existing = self._by_id.get(exchange_id)
        if existing is not None:
            return existing

        prompt = getattr(context, "prompt", "") or ""
        raw_surface = getattr(context, "surface", "capsule")
        surface = raw_surface if isinstance(raw_surface, str) and raw_surface else "capsule"
        capture = getattr(context, "capture", None)
        raw_submitted = getattr(context, "submitted_at", None)
        submitted_at = (
            float(raw_submitted)
            if isinstance(raw_submitted, (int, float)) and not isinstance(raw_submitted, bool)
            else time.time()
        )

        if target is not None:
            ex_target = target
        elif self.target in conversation_store.ROLES:
            ex_target = self.target
        else:
            ex_target = "frontline"

        ex = Exchange(
            exchange_id=exchange_id,
            target=ex_target,
            engine=engine or "",
            prompt=prompt,
            surface=surface,
            has_screenshot=capture is not None,
            submitted_at=submitted_at,
            state="queued",
            status="",
            started_at=None,
            parts=[],
            first_seq=None,
        )
        self.exchanges.append(ex)
        self._by_id[exchange_id] = ex
        self.exchange_added.emit(exchange_id)

        if self.max_in_memory > 0 and len(self.exchanges) > self.max_in_memory:
            excess = len(self.exchanges) - self.max_in_memory
            dropped = self.exchanges[:excess]
            del self.exchanges[:excess]
            dropped_ids: list[str] = []
            for old in dropped:
                dropped_ids.append(old.exchange_id)
                self._by_id.pop(old.exchange_id, None)
                if old.engine and self._running_by_engine.get((old.target, old.engine)) == old.exchange_id:
                    del self._running_by_engine[(old.target, old.engine)]
            if dropped_ids:
                if self.reader is not None:
                    self.has_older = True
                self.trimmed.emit(dropped_ids)

        return ex

    def mark_started(self, context: Any, target: str | None = None) -> None:
        """Marks `context`'s exchange `'running'`, sets `started_at` and status `'Thinking...'`,
        and remembers that its engine is running this exchange."""
        if context is None:
            return
        exchange_id = getattr(context, "exchange_id", None)
        if not isinstance(exchange_id, str):
            return
        ex = self._by_id.get(exchange_id)
        if ex is None:
            return
        effective_target = target if target is not None else ex.target
        ex.state = "running"
        if ex.started_at is None:
            ex.started_at = time.time()
        ex.status = "Thinking..."
        if ex.engine:
            self._running_by_engine[(effective_target, ex.engine)] = ex.exchange_id
        self.exchange_updated.emit(ex.exchange_id)

    def set_status(self, engine: str, text: str, target: str = "frontline") -> None:
        """Updates the live status text of `engine`'s currently running exchange in place."""
        if not isinstance(engine, str) or not engine:
            return
        key = (target, engine)
        exchange_id = self._running_by_engine.get(key)
        if exchange_id is None:
            return
        ex = self._by_id.get(exchange_id)
        if ex is None or ex.state != "running":
            self._running_by_engine.pop(key, None)
            return
        ex.status = text
        self.exchange_updated.emit(ex.exchange_id)

    def _finish_exchange(self, context: Any) -> Exchange | None:
        if context is None:
            return None
        exchange_id = getattr(context, "exchange_id", None)
        if not isinstance(exchange_id, str):
            return None
        ex = self._by_id.get(exchange_id)
        if ex is None:
            return None
        if ex.engine and self._running_by_engine.get((ex.target, ex.engine)) == ex.exchange_id:
            self._running_by_engine.pop((ex.target, ex.engine), None)
        return ex

    def add_reply(
        self,
        context: Any,
        text: str,
        *,
        shown_on: str,
        note: str = "",
        duration_sec: float | None = None,
    ) -> None:
        """Appends a short reply part, sets state to `'answered'`, and clears the live status."""
        ex = self._finish_exchange(context)
        if ex is None:
            return
        reply_part = Part(
            kind="reply",
            agent=ex.target,
            form="short",
            shown_on=shown_on,
            text=text,
            note=note,
            duration_sec=duration_sec,
        )
        replaced = False
        for idx, p in enumerate(ex.parts):
            if p.kind == "reply" and p.agent == ex.target and p.partial:
                ex.parts[idx] = reply_part
                replaced = True
                break
        if not replaced:
            ex.parts.append(reply_part)
        ex.state = "answered"
        ex.status = ""
        self.exchange_updated.emit(ex.exchange_id)

    def add_error(
        self,
        context: Any,
        text: str,
        outcome: str | None = None,
    ) -> None:
        """Appends an error part and sets state to `'cancelled'` or `'error'`."""
        ex = self._finish_exchange(context)
        if ex is None:
            return
        effective_outcome = outcome or getattr(context, "outcome", None)
        ex.parts.append(
            Part(
                kind="error",
                agent=ex.target,
                form=None,
                shown_on="panel" if ex.surface == "hud" else "card",
                text=text,
            )
        )
        ex.state = "cancelled" if effective_outcome == "cancelled" else "error"
        ex.status = ""
        self.exchange_updated.emit(ex.exchange_id)

    def add_part(
        self,
        exchange_id: str,
        kind: str,
        *,
        agent: str,
        text: str = "",
        form: str | None = None,
        shown_on: str | None = None,
        note: str = "",
        duration_sec: float | None = None,
        data: dict[str, Any] | None = None,
        state: str = "",
        result_text: str = "",
    ) -> Part | None:
        """Appends a part of any kind to exchange_id and emits exchange_updated.
        Does not change the exchange's state.
        A reply from an agent that has a partial reply in this exchange replaces that partial part,
        in place. A `tool`, `notice`, or `elevation` part from an agent that has a partial reply is placed before it.
        """
        ex = self._by_id.get(exchange_id)
        if ex is None:
            return None

        if kind == "elevation" and not state:
            state = "pending"

        if kind == "elevation" and data is not None and isinstance(data, dict):
            elev = data.get("elevation")
            if isinstance(elev, dict):
                elev.setdefault("state", state)
                elev.setdefault("result_text", result_text)

        if kind == "notice" and data is not None and isinstance(data, dict) and "artifact" in data:
            kind = "artifact"
            art = data.get("artifact")
            if isinstance(art, dict) and art.get("title"):
                text = art["title"]

        part = Part(
            kind=kind,
            agent=agent,
            form=form,
            shown_on=shown_on,
            text=text,
            note=note,
            duration_sec=duration_sec,
            data=data,
            partial=False,
            state=state,
            result_text=result_text,
        )

        replaced = False
        if kind == "reply":
            for idx, p in enumerate(ex.parts):
                if p.kind == "reply" and p.agent == agent and p.partial:
                    ex.parts[idx] = part
                    replaced = True
                    break

        if not replaced:
            insert_at = len(ex.parts)
            if kind in ("tool", "notice", "elevation", "artifact"):
                # Tool lines, notices and elevation cards sit above the answer while it streams (and after a restart,
                # where the store reads them first): before that agent's partial reply, if it has one.
                for idx, p in enumerate(ex.parts):
                    if p.kind == "reply" and p.agent == agent and p.partial:
                        insert_at = idx
                        break
            ex.parts.insert(insert_at, part)

        self.exchange_updated.emit(ex.exchange_id)
        return part

    def set_elevation_state(
        self,
        exchange_id: str,
        elevation_id: str,
        state: str,
        result_text: str = "",
    ) -> None:
        """Sets the state of an elevation part in `exchange_id` and emits `exchange_updated`."""
        if state not in ("pending", "approving", "approved", "refused", "declined", "expired"):
            return
        ex = self._by_id.get(exchange_id)
        if ex is None:
            return
        for p in ex.parts:
            if p.kind == "elevation":
                p_id = None
                if p.data and isinstance(p.data, dict):
                    elev = p.data.get("elevation")
                    if isinstance(elev, dict):
                        p_id = elev.get("id")
                    elif "id" in p.data:
                        p_id = p.data.get("id")
                if p_id is not None and str(p_id) == str(elevation_id):
                    p.state = state
                    p.result_text = result_text
                    if p.data and isinstance(p.data, dict) and isinstance(p.data.get("elevation"), dict):
                        p.data["elevation"]["state"] = state
                        p.data["elevation"]["result_text"] = result_text
                    self.exchange_updated.emit(ex.exchange_id)
                    return

    def set_partial(
        self,
        exchange_id: str,
        agent: str,
        text: str,
        *,
        form: str = "long",
    ) -> None:
        """Creates that agent's partial reply part or updates its text, and emits exchange_updated."""
        ex = self._by_id.get(exchange_id)
        if ex is None:
            return

        for p in ex.parts:
            if p.kind == "reply" and p.agent == agent and p.partial:
                p.text = text
                p.form = form
                self.exchange_updated.emit(ex.exchange_id)
                return

        part = Part(
            kind="reply",
            agent=agent,
            form=form,
            text=text,
            partial=True,
        )
        ex.parts.append(part)
        self.exchange_updated.emit(ex.exchange_id)

    def set_state(
        self,
        exchange_id: str,
        state: str,
        status: str = "",
        *,
        restart_clock: bool = False,
    ) -> None:
        """Sets the exchange state and status line, and emits exchange_updated. `restart_clock`
        makes a `'running'` exchange count from now instead of from its first start: a [DEEPER]
        hand-off (#063 MM9) runs in an exchange the frontline started minutes earlier, and its
        status line must count from the hand-off."""
        ex = self._by_id.get(exchange_id)
        if ex is None:
            return
        if state not in EXCHANGE_STATES:
            return
        ex.state = state
        if state == "running" and (ex.started_at is None or restart_clock):
            ex.started_at = time.time()
        if state in ("answered", "error", "cancelled") and ex.engine:
            if self._running_by_engine.get((ex.target, ex.engine)) == ex.exchange_id:
                self._running_by_engine.pop((ex.target, ex.engine), None)
        ex.status = status
        self.exchange_updated.emit(ex.exchange_id)

    # ---- paging from the store -------------------------------------------

    def _oldest_seq(self) -> int | None:
        seqs = [ex.first_seq for ex in self.exchanges if ex.first_seq is not None]
        return min(seqs) if seqs else None

    def load_latest(self) -> None:
        """Loads the newest page of exchanges from the store."""
        if self.reader is None or self._loading:
            return
        self._start_load(before_seq=None)

    def load_older(self) -> None:
        """Loads the next older page of exchanges before the smallest `first_seq` in memory."""
        if self.reader is None or self._loading or not self.has_older:
            return
        self._start_load(before_seq=self._oldest_seq())

    def _start_load(self, before_seq: int | None) -> None:
        if self.reader is None or self._loading:
            return
        self._loading = True
        self._load_before_seq = before_seq
        limit = self.page_size
        reader = self.reader
        closer = self.closer

        if not self.run_async:
            records = None
            err: Exception | None = None
            try:
                records = reader(before_seq, limit)
            except Exception as e:  # noqa: BLE001 -- reader error is forwarded to _on_load_finished
                err = e
            self._on_load_finished(records, err)
            return

        effective_closer = closer if closer is not None else ledger.close_connections

        def _worker() -> None:
            records = None
            err: Exception | None = None
            try:
                try:
                    records = reader(before_seq, limit)
                except Exception as e:  # noqa: BLE001 -- reader error is forwarded to _on_load_finished
                    err = e
            finally:
                try:
                    effective_closer()
                except Exception as close_err:  # noqa: BLE001 -- best-effort reader close; logged once
                    log_once(f"conversation: could not close reader connection: {close_err}")
            try:
                self._load_finished.emit(records, err)
            except RuntimeError:
                pass

        threading.Thread(
            target=_worker,
            daemon=True,
            name=f"ShadowCursorThreadReader-{self.target}",
        ).start()

    def _on_load_finished(self, records: Any, err: Any) -> None:
        self._loading = False
        if err is not None:
            if isinstance(err, LedgerError):
                log_once(f"conversation: could not read {self.target} exchanges: {err}")
            else:
                log_once(f"conversation: unexpected reader error for {self.target}: {err}")
            return
        if records is None:
            return

        page = list(records)
        if len(page) < self.page_size:
            self.has_older = False

        new_exchanges: list[Exchange] = []
        for store_ex in page:
            converted = exchange_from_store(store_ex, self.target)
            existing = self._by_id.get(converted.exchange_id)
            if existing is not None:
                if existing.first_seq is None and converted.first_seq is not None:
                    existing.first_seq = converted.first_seq
                continue
            self._by_id[converted.exchange_id] = converted
            new_exchanges.append(converted)

        if not new_exchanges and self.has_older:
            next_before = self._oldest_seq()
            if next_before is not None and next_before != self._load_before_seq:
                self._start_load(before_seq=next_before)
                return

        if new_exchanges:
            self.exchanges[:0] = new_exchanges
        self.older_loaded.emit([ex.exchange_id for ex in new_exchanges])


class Conversations(QObject):
    """Registry of per-target `Thread`s, created on demand via `thread(target)`.

    A bare `Conversations()` (neither `runs_root` nor `reader_factory` given) creates in-memory
    threads with `reader=None` and never opens or touches a database.
    """

    def __init__(
        self,
        *,
        runs_root: str | Path | None = None,
        reader_factory: Callable[[str], Any] | None = None,
        page_size: int = 30,
        max_in_memory: int = 200,
        run_async: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.runs_root = runs_root
        self.reader_factory = reader_factory
        self.page_size = page_size
        self.max_in_memory = max_in_memory
        self.run_async = run_async
        self._threads: dict[str, Thread] = {}

    def _make_reader_and_closer(
        self,
        target: str,
    ) -> tuple[Callable[[int | None, int], list[conversation_store.Exchange]] | None, Callable[[], None] | None]:
        if self.reader_factory is not None:
            built = self.reader_factory(target)
            if isinstance(built, tuple) and len(built) == 2:
                return built[0], built[1]
            closer = (
                (lambda _root=self.runs_root: ledger.close_connections(_root))
                if self.runs_root is not None
                else None
            )
            return built, closer

        if self.runs_root is not None:
            root = self.runs_root
            if target == "timeline":
                query_kwargs: dict[str, Any] = {"timeline": True}
            elif target in conversation_store.ROLES:
                query_kwargs = {"role": target}
            else:
                return None, None

            def _reader(
                before_seq: int | None,
                limit: int,
                _kwargs: dict[str, Any] = query_kwargs,
                _root: str | Path = root,
            ) -> list[conversation_store.Exchange]:
                return conversation_store.exchanges(
                    **_kwargs,
                    before_seq=before_seq,
                    limit=limit,
                    runs_root=_root,
                )

            def _closer(_root: str | Path = root) -> None:
                ledger.close_connections(_root)

            return _reader, _closer

        return None, None

    def thread(self, target: str = "frontline") -> Thread:
        """Returns the `Thread` for `target`, creating it on demand."""
        existing = self._threads.get(target)
        if existing is not None:
            return existing
        reader, closer = self._make_reader_and_closer(target)
        created = Thread(
            target,
            reader=reader,
            closer=closer,
            page_size=self.page_size,
            max_in_memory=self.max_in_memory,
            run_async=self.run_async,
            parent=self,
        )
        self._threads[target] = created
        return created

    def timeline(self) -> Thread:
        """Returns the one Thread whose target is 'timeline', creating it on demand."""
        return self.thread("timeline")
