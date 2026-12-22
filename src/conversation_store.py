"""
Central conversation store (#062 phase H0) -- Qt-free synchronous API over the `sessions` and
`entries` tables in `orchestration.sqlite`.

Schema ownership stays in `src/orchestration/ledger.py` (migration 6, Q5), and this module reuses
the ledger's connections and transactions (`write_txn`, `read_txn`, and `LedgerError`) rather than
opening its own `sqlite3.Connection`. Every write runs in one `BEGIN IMMEDIATE` transaction under
the ledger's process-wide write lock; every read runs in a WAL snapshot without taking the write
lock.
"""

from __future__ import annotations

import collections
import functools
import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from src import config as app_config
from src.config import HISTORY_CONFIG, HistoryConfig
from src.orchestration import ledger
from src.orchestration.ledger import LedgerError, read_txn, write_txn
from src.orchestration.orchestrator import orchestrator_transcript_path
from src.transcript import OUTCOME_ANSWERED, TurnRecord, local_iso, log_once

ROLES: tuple[str, ...] = ("frontline", "middleman")
ALL_SESSION_ROLES: tuple[str, ...] = ("frontline", "middleman", "orchestrator", "worker")
KINDS: tuple[str, ...] = ("prompt", "reply", "thought", "tool", "status", "notice", "error")
ENTRY_KINDS: tuple[str, ...] = KINDS
FORMS: tuple[str, ...] = ("short", "long")
SURFACES: tuple[str, ...] = ("capsule", "hud")
SHOWN_ON: tuple[str, ...] = ("card", "panel")

_DAILY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")


@dataclass
class ImportResult:
    files_imported: int = 0
    turns_imported: int = 0
    skipped_lines: int = 0
    imported_files: list[str] = field(default_factory=list)


@dataclass
class SessionInfo:
    session_id: str
    role: str
    engine: str | None = None
    model: str | None = None
    effort: str | None = None
    started_at: str = ""
    ended_at: str | None = None
    run_id: str | None = None
    previous_session_id: str | None = None
    raw_stream_path: str | None = None
    legacy: bool = False
    source: str = "store"


@dataclass
class Entry:
    seq: int
    session_id: str
    exchange_id: str
    kind: str
    agent: str
    text: str = ""
    form: str | None = None
    surface: str | None = None
    shown_on: str | None = None
    screenshot_path: str | None = None
    tags: dict[str, Any] | None = None
    data: dict[str, Any] | None = None
    duration_sec: float | None = None
    ts: str = ""
    updated_at: str | None = None


@dataclass
class Exchange:
    exchange_id: str
    session_id: str
    role: str | None = None
    prompt: Entry | None = None
    entries: list[Entry] = field(default_factory=list)


def _store_op(fn):
    """Ensures no raw sqlite3.Error escapes this module (matching ledger.py's guarantee)."""
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except sqlite3.Error as e:
            raise LedgerError(str(e)) from e
    return _wrapped


def _validate_role(role: Any) -> None:
    if not isinstance(role, str) or role not in ROLES:
        raise LedgerError(f"invalid role {role!r}: must be one of {ROLES}")


def _validate_kind(kind: Any) -> None:
    if not isinstance(kind, str) or kind not in KINDS:
        raise LedgerError(f"invalid kind {kind!r}: must be one of {KINDS}")


def _validate_form(form: Any) -> None:
    if form is not None and (not isinstance(form, str) or form not in FORMS):
        raise LedgerError(f"invalid form {form!r}: must be None or one of {FORMS}")


def _validate_surface(surface: Any) -> None:
    if surface is not None and (not isinstance(surface, str) or surface not in SURFACES):
        raise LedgerError(f"invalid surface {surface!r}: must be None or one of {SURFACES}")


def _validate_shown_on(shown_on: Any) -> None:
    if shown_on is not None and (not isinstance(shown_on, str) or shown_on not in SHOWN_ON):
        raise LedgerError(f"invalid shown_on {shown_on!r}: must be None or one of {SHOWN_ON}")


def _encode_json_field(label: str, value: dict[str, Any] | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as e:
            raise LedgerError(f"invalid {label} JSON {value!r}: {e}") from e
        if not isinstance(parsed, dict):
            raise LedgerError(f"invalid {label} JSON {value!r}: must encode a JSON object")
        return value
    raise LedgerError(f"invalid {label} {value!r}: must be a dict, JSON str, or None")


def _parse_json_field(label: str, raw: str | None) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise LedgerError(f"corrupt {label} JSON in entries row: {e}") from e
    if not isinstance(parsed, dict):
        raise LedgerError(f"corrupt {label} JSON in entries row: expected object")
    return parsed


def _row_to_session(row: sqlite3.Row) -> SessionInfo:
    return SessionInfo(
        session_id=row["session_id"],
        role=row["role"],
        engine=row["engine"],
        model=row["model"],
        effort=row["effort"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        run_id=row["run_id"],
        previous_session_id=row["previous_session_id"],
        raw_stream_path=row["raw_stream_path"],
        legacy=bool(row["legacy"]),
        source="store",
    )


def _row_to_entry(row: sqlite3.Row) -> Entry:
    return Entry(
        seq=int(row["seq"]),
        session_id=row["session_id"],
        exchange_id=row["exchange_id"],
        kind=row["kind"],
        agent=row["agent"],
        text=row["text"],
        form=row["form"],
        surface=row["surface"],
        shown_on=row["shown_on"],
        screenshot_path=row["screenshot_path"],
        tags=_parse_json_field("tags", row["tags"]),
        data=_parse_json_field("data", row["data"]),
        duration_sec=float(row["duration_sec"]) if row["duration_sec"] is not None else None,
        ts=row["ts"],
        updated_at=row["updated_at"],
    )


@_store_op
def open_session(
    role: str,
    *,
    session_id: str | None = None,
    engine: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    run_id: str | None = None,
    previous_session_id: str | None = None,
    raw_stream_path: str | None = None,
    legacy: bool = False,
    started_at: str | None = None,
    runs_root: str | Path | None = None,
) -> str:
    """Opens a new conversation session row and returns its allocated `session_id` (uuid4 hex)."""
    _validate_role(role)
    if session_id is not None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise LedgerError(f"invalid session_id {session_id!r}: must be a non-empty string")
    else:
        session_id = uuid.uuid4().hex

    if started_at is None:
        started_at = local_iso(time.time())
    elif not isinstance(started_at, str) or not started_at.strip():
        raise LedgerError(f"invalid started_at {started_at!r}: must be a non-empty ISO string")

    raw_path_str = str(raw_stream_path) if raw_stream_path is not None else None

    with write_txn(runs_root) as conn:
        if previous_session_id is not None:
            if not isinstance(previous_session_id, str) or not previous_session_id.strip():
                raise LedgerError(f"invalid previous_session_id {previous_session_id!r}")
            prev = conn.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (previous_session_id,)
            ).fetchone()
            if prev is None:
                raise LedgerError(f"unknown previous_session_id {previous_session_id!r}")

        conn.execute(
            """
            INSERT INTO sessions (
                session_id, role, engine, model, effort, started_at, ended_at,
                run_id, previous_session_id, raw_stream_path, legacy
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
            """,
            (
                session_id,
                role,
                engine,
                model,
                effort,
                started_at,
                run_id,
                previous_session_id,
                raw_path_str,
                1 if legacy else 0,
            ),
        )
    return session_id


@_store_op
def close_session(
    session_id: str,
    ended_at: str | None = None,
    *,
    runs_root: str | Path | None = None,
) -> None:
    """Marks `session_id`'s `ended_at` timestamp."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise LedgerError(f"invalid session_id {session_id!r}: must be a non-empty string")
    if ended_at is None:
        ended_at = local_iso(time.time())
    elif not isinstance(ended_at, str) or not ended_at.strip():
        raise LedgerError(f"invalid ended_at {ended_at!r}: must be a non-empty ISO string")

    with write_txn(runs_root) as conn:
        row = conn.execute(
            "SELECT ended_at FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise LedgerError(f"unknown session_id {session_id!r}")
        if row["ended_at"] is not None:
            return
        conn.execute(
            "UPDATE sessions SET ended_at = ? WHERE session_id = ?",
            (ended_at, session_id),
        )


@_store_op
def add_entry(
    session_id: str,
    exchange_id: str,
    kind: str,
    *,
    agent: str,
    text: str = "",
    form: str | None = None,
    surface: str | None = None,
    shown_on: str | None = None,
    screenshot_path: str | Path | None = None,
    tags: dict[str, Any] | str | None = None,
    data: dict[str, Any] | str | None = None,
    duration_sec: float | None = None,
    ts: str | None = None,
    runs_root: str | Path | None = None,
) -> int:
    """Appends one entry to `session_id` and returns its allocated `seq`."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise LedgerError(f"invalid session_id {session_id!r}: must be a non-empty string")
    if not isinstance(exchange_id, str) or not exchange_id.strip():
        raise LedgerError(f"invalid exchange_id {exchange_id!r}: must be a non-empty string")
    _validate_kind(kind)
    _validate_form(form)
    _validate_surface(surface)
    _validate_shown_on(shown_on)
    if not isinstance(agent, str) or not agent.strip():
        raise LedgerError(f"invalid agent {agent!r}: must be a non-empty string")
    if not isinstance(text, str):
        raise LedgerError(f"invalid text {text!r}: must be a string")
    if duration_sec is not None and (
        isinstance(duration_sec, bool) or not isinstance(duration_sec, (int, float))
    ):
        raise LedgerError(f"invalid duration_sec {duration_sec!r}: must be a number or None")
    tags_str = _encode_json_field("tags", tags)
    data_str = _encode_json_field("data", data)
    if ts is None:
        ts = local_iso(time.time())
    elif not isinstance(ts, str) or not ts.strip():
        raise LedgerError(f"invalid ts {ts!r}: must be a non-empty ISO string")

    screenshot_str = str(screenshot_path) if screenshot_path is not None else None
    duration_val = float(duration_sec) if duration_sec is not None else None

    with write_txn(runs_root) as conn:
        sess = conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if sess is None:
            raise LedgerError(f"unknown session_id {session_id!r}")

        cur = conn.execute(
            """
            INSERT INTO entries (
                session_id, exchange_id, kind, form, surface, shown_on,
                agent, text, screenshot_path, tags, data, duration_sec, ts, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                session_id,
                exchange_id,
                kind,
                form,
                surface,
                shown_on,
                agent,
                text,
                screenshot_str,
                tags_str,
                data_str,
                duration_val,
                ts,
            ),
        )
        return int(cur.lastrowid)


@_store_op
def update_entry(
    seq: int,
    *,
    text: str | None = None,
    data: dict[str, Any] | str | None = None,
    duration_sec: float | None = None,
    runs_root: str | Path | None = None,
) -> None:
    """Updates an entry in place (e.g. a live status line) and sets `updated_at`."""
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise LedgerError(f"invalid entry seq {seq!r}: must be a positive int")

    assignments: list[str] = []
    params: list[Any] = []

    if text is not None:
        if not isinstance(text, str):
            raise LedgerError(f"invalid text {text!r}: must be a string")
        assignments.append("text = ?")
        params.append(text)

    if data is not None:
        data_str = _encode_json_field("data", data)
        assignments.append("data = ?")
        params.append(data_str)

    if duration_sec is not None:
        if isinstance(duration_sec, bool) or not isinstance(duration_sec, (int, float)):
            raise LedgerError(f"invalid duration_sec {duration_sec!r}: must be a number")
        assignments.append("duration_sec = ?")
        params.append(float(duration_sec))

    assignments.append("updated_at = ?")
    params.append(local_iso(time.time()))
    params.append(seq)

    with write_txn(runs_root) as conn:
        cur = conn.execute(
            f"UPDATE entries SET {', '.join(assignments)} WHERE seq = ?",
            params,
        )
        if cur.rowcount == 0:
            raise LedgerError(f"unknown entry seq {seq!r}")


@_store_op
def update_prompt_screenshot(
    exchange_id: str,
    screenshot_path: str | Path,
    *,
    runs_root: str | Path | None = None,
) -> None:
    """Sets `screenshot_path` on the prompt entry of `exchange_id` and `updated_at`, like
    `update_entry` but addressed by exchange (the writer's caller never learns an entry's `seq`)."""
    if not isinstance(exchange_id, str) or not exchange_id.strip():
        raise LedgerError(f"invalid exchange_id {exchange_id!r}: must be a non-empty string")
    if screenshot_path is None or not str(screenshot_path).strip():
        raise LedgerError(f"invalid screenshot_path {screenshot_path!r}: must be a path")
    with write_txn(runs_root) as conn:
        cur = conn.execute(
            "UPDATE entries SET screenshot_path = ?, updated_at = ? WHERE exchange_id = ? AND kind = 'prompt'",
            (str(screenshot_path), local_iso(time.time()), exchange_id),
        )
        if cur.rowcount == 0:
            raise LedgerError(f"no prompt entry for exchange {exchange_id!r}")


@_store_op
def get_session(
    session_id: str,
    *,
    runs_root: str | Path | None = None,
) -> SessionInfo | None:
    """Returns the `SessionInfo` for `session_id`, or `None` if no such session exists."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise LedgerError(f"invalid session_id {session_id!r}: must be a non-empty string")
    with read_txn(runs_root) as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        return _row_to_session(row)


@_store_op
def exchanges(
    *,
    session_id: str | None = None,
    role: str | None = None,
    before_seq: int | None = None,
    limit: int = 50,
    timeline: bool = False,
    runs_root: str | Path | None = None,
) -> list[Exchange]:
    """Returns the newest `limit` exchanges before `before_seq`, ordered oldest first."""
    if not isinstance(timeline, bool):
        raise LedgerError(f"invalid timeline {timeline!r}: must be a bool")
    if timeline and session_id is not None:
        raise LedgerError("cannot combine timeline=True with session_id")
    if role is not None:
        _validate_role(role)
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        raise LedgerError(f"invalid session_id {session_id!r}: must be a non-empty string")
    if before_seq is not None and (isinstance(before_seq, bool) or not isinstance(before_seq, int)):
        raise LedgerError(f"invalid before_seq {before_seq!r}: must be an int or None")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise LedgerError(f"invalid limit {limit!r}: must be an int")
    if limit <= 0:
        return []

    if timeline:
        roles_placeholders = ", ".join("?" for _ in ROLES)
        where_outer: list[str] = []
        outer_params: list[Any] = []
        if role is not None:
            where_outer.append("role = ?")
            outer_params.append(role)
        if before_seq is not None:
            where_outer.append("first_seq < ?")
            outer_params.append(before_seq)
        where_outer_sql = f"WHERE {' AND '.join(where_outer)}" if where_outer else ""

        params = [*ROLES, *outer_params, limit]

        with read_txn(runs_root) as conn:
            group_rows = conn.execute(
                f"""
                SELECT exchange_id, session_id, role, first_seq
                FROM (
                    SELECT e.exchange_id, e.session_id, s.role, MIN(e.seq) AS first_seq
                    FROM entries e
                    JOIN sessions s ON s.session_id = e.session_id
                    WHERE s.role IN ({roles_placeholders})
                    GROUP BY e.exchange_id
                )
                {where_outer_sql}
                ORDER BY first_seq DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

            if not group_rows:
                return []

            ordered_groups = list(reversed(group_rows))
            exchange_map: dict[str, Exchange] = {}
            for row in ordered_groups:
                exchange_map[row["exchange_id"]] = Exchange(
                    exchange_id=row["exchange_id"],
                    session_id=row["session_id"],
                    role=row["role"],
                )

            unique_exchange_ids = [row["exchange_id"] for row in ordered_groups]
            exchange_placeholders = ", ".join("?" for _ in unique_exchange_ids)
            entry_rows = conn.execute(
                f"""
                SELECT e.* FROM entries e
                JOIN sessions s ON s.session_id = e.session_id
                WHERE e.exchange_id IN ({exchange_placeholders})
                  AND s.role IN ({roles_placeholders})
                ORDER BY e.seq ASC
                """,
                [*unique_exchange_ids, *ROLES],
            ).fetchall()

            for erow in entry_rows:
                ex = exchange_map.get(erow["exchange_id"])
                if ex is None:
                    continue
                entry = _row_to_entry(erow)
                if entry.kind == "prompt" and ex.prompt is None:
                    ex.prompt = entry
                else:
                    ex.entries.append(entry)

            return list(exchange_map.values())

    where_clauses: list[str] = []
    params: list[Any] = []
    if session_id is not None:
        where_clauses.append("e.session_id = ?")
        params.append(session_id)
    if role is not None:
        where_clauses.append("s.role = ?")
        params.append(role)
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    having_sql = ""
    if before_seq is not None:
        having_sql = "HAVING MIN(e.seq) < ?"
        params.append(before_seq)

    params.append(limit)

    with read_txn(runs_root) as conn:
        group_rows = conn.execute(
            f"""
            SELECT e.session_id, e.exchange_id, s.role, MIN(e.seq) AS first_seq
            FROM entries e
            JOIN sessions s ON s.session_id = e.session_id
            {where_sql}
            GROUP BY e.session_id, e.exchange_id, s.role
            {having_sql}
            ORDER BY first_seq DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

        if not group_rows:
            return []

        ordered_groups = list(reversed(group_rows))
        exchange_map: dict[tuple[str, str], Exchange] = {}
        for row in ordered_groups:
            key = (row["session_id"], row["exchange_id"])
            exchange_map[key] = Exchange(
                exchange_id=row["exchange_id"],
                session_id=row["session_id"],
                role=row["role"],
            )

        unique_session_ids = list({row["session_id"] for row in ordered_groups})
        unique_exchange_ids = list({row["exchange_id"] for row in ordered_groups})
        session_placeholders = ", ".join("?" for _ in unique_session_ids)
        exchange_placeholders = ", ".join("?" for _ in unique_exchange_ids)
        entry_rows = conn.execute(
            f"""
            SELECT * FROM entries
            WHERE session_id IN ({session_placeholders})
              AND exchange_id IN ({exchange_placeholders})
            ORDER BY seq ASC
            """,
            [*unique_session_ids, *unique_exchange_ids],
        ).fetchall()

        for erow in entry_rows:
            key = (erow["session_id"], erow["exchange_id"])
            ex = exchange_map.get(key)
            if ex is None:
                continue
            entry = _row_to_entry(erow)
            if entry.kind == "prompt" and ex.prompt is None:
                ex.prompt = entry
            else:
                ex.entries.append(entry)

        return list(exchange_map.values())


def _insert_imported_exchange(
    conn: sqlite3.Connection,
    session_id: str,
    record: dict[str, Any],
    *,
    surface: str = "capsule",
    shown_on: str = "card",
) -> str:
    """Inserts one frontline turn's prompt and reply/error entries inside an open write_txn."""
    raw_id = record.get("id")
    exchange_id = (
        raw_id.strip()
        if isinstance(raw_id, str) and raw_id.strip()
        else uuid.uuid4().hex
    )
    submitted_at = record["submitted_at"].strip()
    raw_completed = record.get("completed_at")
    completed_at = (
        raw_completed.strip()
        if isinstance(raw_completed, str) and raw_completed.strip()
        else submitted_at
    )

    screenshot_obj = record.get("screenshot")
    screenshot_path: str | None = None
    if isinstance(screenshot_obj, dict):
        raw_path = screenshot_obj.get("path")
        if isinstance(raw_path, str) and raw_path:
            screenshot_path = raw_path
    elif isinstance(record.get("screenshot_path"), str) and record.get("screenshot_path"):
        screenshot_path = record["screenshot_path"]

    conn.execute(
        """
        INSERT INTO entries (
            session_id, exchange_id, kind, form, surface, shown_on,
            agent, text, screenshot_path, tags, data, duration_sec, ts, updated_at
        ) VALUES (?, ?, 'prompt', NULL, ?, NULL, 'frontline', ?, ?, NULL, NULL, NULL, ?, NULL)
        """,
        (
            session_id,
            exchange_id,
            surface,
            record["prompt"],
            screenshot_path,
            submitted_at,
        ),
    )

    raw_duration = record.get("duration_sec")
    duration_val = (
        float(raw_duration)
        if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool)
        else None
    )
    raw_tags = record.get("tags")
    tags_str = _encode_json_field("tags", raw_tags) if isinstance(raw_tags, dict) else None
    data_str = _encode_json_field("data", record)

    outcome = record.get("outcome")
    if outcome == OUTCOME_ANSWERED:
        kind = "reply"
        form: str | None = "short"
        display_text = record.get("display_text")
        reply_text = record.get("reply")
        text = (
            display_text
            if isinstance(display_text, str) and display_text != ""
            else (reply_text if isinstance(reply_text, str) else "")
        )
    else:
        kind = "error"
        form = None
        err_text = record.get("error")
        out_text = record.get("outcome")
        text = (
            err_text
            if isinstance(err_text, str) and err_text != ""
            else (out_text if isinstance(out_text, str) and out_text != "" else "error")
        )

    conn.execute(
        """
        INSERT INTO entries (
            session_id, exchange_id, kind, form, surface, shown_on,
            agent, text, screenshot_path, tags, data, duration_sec, ts, updated_at
        ) VALUES (?, ?, ?, ?, NULL, ?, 'frontline', ?, NULL, ?, ?, ?, ?, NULL)
        """,
        (
            session_id,
            exchange_id,
            kind,
            form,
            shown_on,
            text,
            tags_str,
            data_str,
            duration_val,
            completed_at,
        ),
    )
    return exchange_id


@_store_op
def import_daily_transcripts(
    transcripts_dir: str | Path | None,
    *,
    runs_root: str | Path | None = None,
) -> ImportResult:
    """One-time idempotent import of `<transcripts_dir>/<YYYY-MM-DD>.jsonl` files into the store.

    Runs one transaction per daily file. Each day becomes one `legacy` frontline session per
    engine seen that day, and each valid turn becomes an exchange (`prompt` + `reply`/`error`,
    with `data` holding the original record dict). Corrupt lines are skipped and counted in
    `skipped_lines`; unreadable files are logged once and left unmarked. Daily files are never
    modified, moved, or deleted.
    """
    if runs_root is None:
        ledger.default_runs_root()

    result = ImportResult()
    if transcripts_dir is None:
        return result
    dir_path = Path(transcripts_dir)
    try:
        if not dir_path.is_dir():
            return result
        daily_files = sorted(
            (
                p
                for p in dir_path.iterdir()
                if p.is_file() and _DAILY_FILE_RE.fullmatch(p.name)
            ),
            key=lambda p: p.name,
        )
    except OSError as e:
        log_once(f"conversation_store: could not scan {dir_path}: {e}")
        return result

    for file_path in daily_files:
        with read_txn(runs_root) as conn:
            already = conn.execute(
                "SELECT 1 FROM conversation_imports WHERE file = ?",
                (file_path.name,),
            ).fetchone()
        if already is not None:
            continue

        try:
            raw_text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            log_once(f"conversation_store: could not read {file_path}: {e}")
            continue

        valid_turns: list[dict[str, Any]] = []
        file_skipped = 0
        for raw_line in raw_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                file_skipped += 1
                continue
            if not isinstance(parsed, dict):
                file_skipped += 1
                continue
            prompt_val = parsed.get("prompt")
            submitted_val = parsed.get("submitted_at")
            if (
                not isinstance(prompt_val, str)
                or not isinstance(submitted_val, str)
                or not submitted_val.strip()
            ):
                file_skipped += 1
                continue
            valid_turns.append(parsed)

        with write_txn(runs_root) as conn:
            already = conn.execute(
                "SELECT 1 FROM conversation_imports WHERE file = ?",
                (file_path.name,),
            ).fetchone()
            if already is not None:
                continue

            turns_by_engine: dict[str | None, list[dict[str, Any]]] = {}
            for turn in valid_turns:
                raw_engine = turn.get("engine")
                engine_key = (
                    raw_engine.strip()
                    if isinstance(raw_engine, str) and raw_engine.strip()
                    else None
                )
                turns_by_engine.setdefault(engine_key, []).append(turn)

            session_id_by_engine: dict[str | None, str] = {}
            for engine_key, engine_turns in turns_by_engine.items():
                first_turn = engine_turns[0]
                last_turn = engine_turns[-1]
                started_at = first_turn["submitted_at"].strip()
                raw_last_completed = last_turn.get("completed_at")
                ended_at = (
                    raw_last_completed.strip()
                    if isinstance(raw_last_completed, str) and raw_last_completed.strip()
                    else last_turn["submitted_at"].strip()
                )
                model = next(
                    (
                        t["model"]
                        for t in engine_turns
                        if isinstance(t.get("model"), str) and t["model"].strip()
                    ),
                    None,
                )
                effort = next(
                    (
                        t["effort"]
                        for t in engine_turns
                        if isinstance(t.get("effort"), str) and t["effort"].strip()
                    ),
                    None,
                )
                sid = uuid.uuid4().hex
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, role, engine, model, effort, started_at, ended_at,
                        run_id, previous_session_id, raw_stream_path, legacy
                    ) VALUES (?, 'frontline', ?, ?, ?, ?, ?, NULL, NULL, ?, 1)
                    """,
                    (
                        sid,
                        engine_key,
                        model,
                        effort,
                        started_at,
                        ended_at,
                        str(file_path),
                    ),
                )
                session_id_by_engine[engine_key] = sid

            for turn in valid_turns:
                raw_engine = turn.get("engine")
                engine_key = (
                    raw_engine.strip()
                    if isinstance(raw_engine, str) and raw_engine.strip()
                    else None
                )
                sid = session_id_by_engine[engine_key]
                _insert_imported_exchange(conn, sid, turn)

            conn.execute(
                """
                INSERT INTO conversation_imports (file, imported_at, turns, skipped_lines)
                VALUES (?, ?, ?, ?)
                """,
                (file_path.name, local_iso(time.time()), len(valid_turns), file_skipped),
            )

        result.files_imported += 1
        result.turns_imported += len(valid_turns)
        result.skipped_lines += file_skipped
        result.imported_files.append(file_path.name)

    return result


@_store_op
def frontline_turns(
    day: str,
    *,
    runs_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Returns the original turn record dicts for frontline exchanges whose prompt falls on `day`
    (`"YYYY-MM-DD"`), ordered oldest first by prompt `seq`."""
    if not isinstance(day, str) or not day.strip():
        raise LedgerError(f"invalid day {day!r}: must be a non-empty YYYY-MM-DD string")
    day_prefix = day.strip()

    with read_txn(runs_root) as conn:
        rows = conn.execute(
            """
            SELECT p.session_id, p.exchange_id, r.data
            FROM entries p
            JOIN sessions s ON s.session_id = p.session_id
            JOIN entries r ON r.session_id = p.session_id AND r.exchange_id = p.exchange_id
            WHERE s.role = 'frontline'
              AND p.kind = 'prompt'
              AND p.ts >= ? AND p.ts <= ?
              AND SUBSTR(p.ts, 1, ?) = ?
              AND r.kind IN ('reply', 'error')
              AND r.data IS NOT NULL
            ORDER BY p.seq ASC, r.seq ASC
            """,
            (day_prefix, f"{day_prefix}\uffff", len(day_prefix), day_prefix),
        ).fetchall()

        seen_exchanges: set[tuple[str, str]] = set()
        records: list[dict[str, Any]] = []
        for row in rows:
            key = (row["session_id"], row["exchange_id"])
            if key in seen_exchanges:
                continue
            parsed = _parse_json_field("data", row["data"])
            if parsed is not None:
                seen_exchanges.add(key)
                records.append(parsed)
        return records


@_store_op
def is_day_imported(
    day: str,
    transcripts_dir: str | Path | None = None,
    *,
    runs_root: str | Path | None = None,
) -> bool:
    """True when `<day>.jsonl` is marked in `conversation_imports`, or when no such file exists in
    `transcripts_dir` (defaults to `HISTORY_CONFIG.transcripts_dir`)."""
    if not isinstance(day, str) or not day.strip():
        raise LedgerError(f"invalid day {day!r}: must be a non-empty YYYY-MM-DD string")
    file_name = f"{day.strip()}.jsonl"

    with read_txn(runs_root) as conn:
        row = conn.execute(
            "SELECT 1 FROM conversation_imports WHERE file = ?",
            (file_name,),
        ).fetchone()
        if row is not None:
            return True

    if transcripts_dir is None:
        transcripts_dir = app_config.HISTORY_CONFIG.transcripts_dir
    return not (Path(transcripts_dir) / file_name).is_file()


def _normalize_roles_filter(roles: Iterable[str] | str | None) -> set[str] | None:
    if roles is None:
        return None
    if isinstance(roles, str):
        items = [roles]
    elif isinstance(roles, Iterable):
        items = list(roles)
    else:
        raise LedgerError(f"invalid roles filter {roles!r}: must be a role or iterable of roles")

    normalized: set[str] = set()
    for role in items:
        if not isinstance(role, str) or role not in ALL_SESSION_ROLES:
            raise LedgerError(
                f"invalid role {role!r}: must be one of {ALL_SESSION_ROLES}"
            )
        normalized.add(role)
    return normalized


@_store_op
def list_sessions(
    *,
    roles: Iterable[str] | str | None = None,
    run_id: str | None = None,
    runs_root: str | Path | None = None,
) -> list[SessionInfo]:
    """Lists sessions across the store (`source='store'`) and the orchestration ledger's runs and
    workers (`source='ledger'`), newest first (`started_at` descending)."""
    role_set = _normalize_roles_filter(roles)
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise LedgerError(f"invalid run_id {run_id!r}: must be a non-empty string or None")
    if role_set is not None and not role_set:
        return []

    root_path = Path(runs_root) if runs_root is not None else ledger.default_runs_root()
    out: list[SessionInfo] = []

    with read_txn(runs_root) as conn:
        if role_set is None or (role_set & set(ROLES)):
            where_clauses: list[str] = []
            params: list[Any] = []
            if run_id is not None:
                where_clauses.append("run_id = ?")
                params.append(run_id)
            if role_set is not None:
                store_roles = sorted(role_set & set(ROLES))
                placeholders = ", ".join("?" for _ in store_roles)
                where_clauses.append(f"role IN ({placeholders})")
                params.extend(store_roles)
            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            store_rows = conn.execute(
                f"SELECT * FROM sessions {where_sql} ORDER BY started_at DESC",
                params,
            ).fetchall()
            for row in store_rows:
                out.append(_row_to_session(row))

        want_orchestrator = role_set is None or "orchestrator" in role_set
        want_worker = role_set is None or "worker" in role_set
        if want_orchestrator or want_worker:
            runs = ledger.list_runs(include_legacy=True, runs_root=runs_root, _conn_=conn)
            for run in runs:
                if run_id is not None and run.run_id != run_id:
                    continue
                if want_orchestrator:
                    out.append(
                        SessionInfo(
                            session_id=f"{run.run_id}/orchestrator",
                            role="orchestrator",
                            engine=run.engine,
                            model=None,
                            effort=None,
                            started_at=run.created_at or "",
                            ended_at=run.closed_at,
                            run_id=run.run_id,
                            previous_session_id=None,
                            raw_stream_path=str(
                                orchestrator_transcript_path(run.run_id, runs_root=runs_root)
                            ),
                            legacy=bool(run.legacy),
                            source="ledger",
                        )
                    )
                if want_worker:
                    workers = ledger.list_workers(run.run_id, runs_root=runs_root, _conn_=conn)
                    for worker in workers:
                        out.append(
                            SessionInfo(
                                session_id=f"{run.run_id}/{worker.worker_id}",
                                role="worker",
                                engine=worker.engine,
                                model=None,
                                effort=None,
                                started_at=worker.started_at or run.created_at or "",
                                ended_at=None,
                                run_id=run.run_id,
                                previous_session_id=None,
                                raw_stream_path=str(
                                    root_path
                                    / "runs"
                                    / run.run_id
                                    / "transcripts"
                                    / f"{worker.worker_id}.jsonl"
                                ),
                                legacy=bool(run.legacy),
                                source="ledger",
                            )
                        )

    out.sort(key=lambda s: s.started_at or "", reverse=True)
    return out


class ConversationStore:
    """Background single-writer for frontline conversation turns (#062 phase H0, step 3).

    All SQLite writes run on one daemon writer thread so the Qt thread never blocks on disk or lock
    contention. On `stop()`, the writer drains queued turns, closes any sessions it opened in this
    run, and closes its thread-local SQLite connection before exiting.
    """

    def __init__(
        self,
        config: HistoryConfig = HISTORY_CONFIG,
        *,
        runs_root: str | Path | None = None,
    ) -> None:
        self.config = config
        self.runs_root = runs_root
        self._cond = threading.Condition()
        self._queue: collections.deque[tuple[str, Any]] = collections.deque()
        self._unfinished: int = 0
        self._thread: threading.Thread | None = None
        self._started: bool = False
        self._stopped: bool = False
        self._sessions_by_gen: dict[tuple[str, int], str] = {}
        self._current_session_by_engine: dict[str, str] = {}
        self._last_ts_by_session: dict[str, str] = {}
        self._open_sessions: set[str] = set()

    def start(self) -> None:
        """Starts the daemon writer thread and queues the startup import + stale-session cleanup."""
        with self._cond:
            if self._started and not self._stopped:
                return
            self._started = True
            self._stopped = False
            self._queue.appendleft(("_startup", None))
            self._unfinished += 1
            thread = threading.Thread(
                target=self._writer_loop,
                daemon=True,
                name="ShadowCursorConversationStoreWriter",
            )
            self._thread = thread
            thread.start()

    def record_turn(self, record: TurnRecord, context: Any = None) -> None:
        """Enqueues one frontline turn for the background writer. No-op when `record_transcript` is off."""
        if not self.config.record_transcript:
            return
        generation = getattr(context, "generation", None) if context is not None else None
        raw_surface = getattr(context, "surface", None) if context is not None else None
        surface = (
            raw_surface
            if isinstance(raw_surface, str) and raw_surface in SURFACES
            else "capsule"
        )
        with self._cond:
            if self._stopped:
                return
            self._queue.append(("_turn", (record, generation, surface)))
            self._unfinished += 1
            self._cond.notify_all()

    def begin_session(
        self,
        role: str,
        *,
        engine: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        previous_session_id: str | None = None,
        raw_stream_path: str | Path | None = None,
    ) -> str | None:
        """Allocates a session id and enqueues opening the session on the background writer thread.
        Returns the session id at once, or None if record_transcript is off.
        """
        if not self.config.record_transcript:
            return None
        session_id = uuid.uuid4().hex
        started_at = local_iso(time.time())
        raw_path_str = str(raw_stream_path) if raw_stream_path is not None else None
        with self._cond:
            if self._stopped:
                return None
            self._open_sessions.add(session_id)
            self._last_ts_by_session[session_id] = started_at
            self._queue.append(
                (
                    "_begin_session",
                    (
                        session_id,
                        role,
                        engine,
                        model,
                        effort,
                        previous_session_id,
                        raw_path_str,
                        started_at,
                    ),
                )
            )
            self._unfinished += 1
            self._cond.notify_all()
        return session_id

    def end_session(self, session_id: str) -> None:
        """Enqueues closing the session on the background writer thread. No-op if record_transcript is off."""
        if not self.config.record_transcript:
            return
        if not isinstance(session_id, str) or not session_id.strip():
            log_once(f"conversation_store: end_session invalid session_id {session_id!r}")
            return
        with self._cond:
            if self._stopped:
                return
            self._queue.append(("_end_session", session_id))
            self._unfinished += 1
            self._cond.notify_all()

    def add_entry(
        self,
        session_id: str,
        exchange_id: str,
        kind: str,
        *,
        agent: str,
        text: str = "",
        form: str | None = None,
        surface: str | None = None,
        shown_on: str | None = None,
        screenshot_path: str | Path | None = None,
        tags: dict[str, Any] | str | None = None,
        data: dict[str, Any] | str | None = None,
        duration_sec: float | None = None,
        ts: str | None = None,
    ) -> None:
        """Enqueues adding one entry on the background writer thread. No-op if record_transcript is off."""
        if not self.config.record_transcript:
            return
        with self._cond:
            if self._stopped:
                return
            self._queue.append(
                (
                    "_add_entry",
                    (
                        session_id,
                        exchange_id,
                        kind,
                        agent,
                        text,
                        form,
                        surface,
                        shown_on,
                        screenshot_path,
                        tags,
                        data,
                        duration_sec,
                        ts,
                    ),
                )
            )
            self._unfinished += 1
            self._cond.notify_all()

    def set_prompt_screenshot(self, exchange_id: str, screenshot_path: str | Path) -> None:
        """Enqueues setting the screenshot path on the prompt entry of `exchange_id` (written earlier
        through `add_entry` without one, because the capture is only archived when the turn ends).
        It goes through the same queue as `add_entry`, so it runs after that entry. No-op if
        record_transcript is off."""
        if not self.config.record_transcript:
            return
        with self._cond:
            if self._stopped:
                return
            self._queue.append(("_set_prompt_screenshot", (exchange_id, screenshot_path)))
            self._unfinished += 1
            self._cond.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        """Waits until the writer queue is empty and all queued jobs have finished."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            if not self._started or self._stopped:
                return self._unfinished == 0
            while self._unfinished > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def stop(self, timeout: float = 5.0) -> None:
        """Drains the queue, closes sessions opened in this run, closes the writer's SQLite
        connection on the writer thread, and joins the thread. Safe to call twice."""
        with self._cond:
            if not self._started or self._stopped:
                return
            self._stopped = True
            thread = self._thread
            self._queue.append(("_stop", None))
            self._unfinished += 1
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def is_day_imported(
        self,
        day: str,
        transcripts_dir: str | Path | None = None,
        *,
        runs_root: str | Path | None = None,
    ) -> bool:
        """True when `<day>.jsonl` is marked in `conversation_imports`, or when no such file exists in
        `transcripts_dir` (defaults to `self.config.transcripts_dir`)."""
        effective_dir = (
            transcripts_dir if transcripts_dir is not None else self.config.transcripts_dir
        )
        effective_root = runs_root if runs_root is not None else self.runs_root
        return is_day_imported(day, effective_dir, runs_root=effective_root)

    def frontline_turns(
        self,
        day: str,
        *,
        runs_root: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        """Returns the original turn record dicts for frontline exchanges on `day`."""
        effective_root = runs_root if runs_root is not None else self.runs_root
        return frontline_turns(day, runs_root=effective_root)

    def _writer_loop(self) -> None:
        try:
            while True:
                with self._cond:
                    while not self._queue:
                        self._cond.wait()
                    kind, payload = self._queue.popleft()

                should_exit = False
                try:
                    if kind == "_stop":
                        should_exit = True
                        self._close_run_sessions()
                    elif kind == "_startup":
                        self._run_startup()
                    elif kind == "_turn":
                        record, generation, surface = payload
                        self._write_turn(record, generation, surface)
                    elif kind == "_begin_session":
                        (
                            session_id,
                            role,
                            engine,
                            model,
                            effort,
                            previous_session_id,
                            raw_stream_path,
                            started_at,
                        ) = payload
                        self._do_begin_session(
                            session_id,
                            role,
                            engine,
                            model,
                            effort,
                            previous_session_id,
                            raw_stream_path,
                            started_at,
                        )
                    elif kind == "_end_session":
                        self._do_end_session(payload)
                    elif kind == "_set_prompt_screenshot":
                        self._do_set_prompt_screenshot(*payload)
                    elif kind == "_add_entry":
                        (
                            session_id,
                            exchange_id,
                            kind_val,
                            agent,
                            text,
                            form,
                            surface,
                            shown_on,
                            screenshot_path,
                            tags,
                            data,
                            duration_sec,
                            ts,
                        ) = payload
                        self._do_add_entry(
                            session_id,
                            exchange_id,
                            kind_val,
                            agent,
                            text,
                            form,
                            surface,
                            shown_on,
                            screenshot_path,
                            tags,
                            data,
                            duration_sec,
                            ts,
                        )
                except Exception as e:  # noqa: BLE001 -- writer never raises out of its loop
                    log_once(f"conversation_store: writer job {kind} failed: {e}")
                finally:
                    with self._cond:
                        self._unfinished -= 1
                        if self._unfinished <= 0:
                            self._unfinished = 0
                            self._cond.notify_all()

                if should_exit:
                    return
        finally:
            try:
                ledger.close_connections(self.runs_root)
            except Exception as e:  # noqa: BLE001 -- best-effort writer connection close; logged once
                log_once(f"conversation_store: could not close writer connection: {e}")

    def _do_begin_session(
        self,
        session_id: str,
        role: str,
        engine: str | None,
        model: str | None,
        effort: str | None,
        previous_session_id: str | None,
        raw_stream_path: str | None,
        started_at: str,
    ) -> None:
        if self.runs_root is None:
            ledger.default_runs_root()
        try:
            open_session(
                role,
                session_id=session_id,
                engine=engine,
                model=model,
                effort=effort,
                previous_session_id=previous_session_id,
                raw_stream_path=raw_stream_path,
                started_at=started_at,
                runs_root=self.runs_root,
            )
        except Exception as e:
            log_once(f"conversation_store: begin_session failed: {e}")
            with self._cond:
                self._open_sessions.discard(session_id)
                self._last_ts_by_session.pop(session_id, None)

    def _do_end_session(self, session_id: str) -> None:
        if self.runs_root is None:
            ledger.default_runs_root()
        try:
            close_session(session_id, runs_root=self.runs_root)
        except Exception as e:
            log_once(f"conversation_store: end_session {session_id!r} failed: {e}")
        finally:
            with self._cond:
                self._open_sessions.discard(session_id)
                self._last_ts_by_session.pop(session_id, None)

    def _do_add_entry(
        self,
        session_id: str,
        exchange_id: str,
        kind: str,
        agent: str,
        text: str,
        form: str | None,
        surface: str | None,
        shown_on: str | None,
        screenshot_path: str | Path | None,
        tags: dict[str, Any] | str | None,
        data: dict[str, Any] | str | None,
        duration_sec: float | None,
        ts: str | None,
    ) -> None:
        if self.runs_root is None:
            ledger.default_runs_root()
        try:
            add_entry(
                session_id,
                exchange_id,
                kind,
                agent=agent,
                text=text,
                form=form,
                surface=surface,
                shown_on=shown_on,
                screenshot_path=screenshot_path,
                tags=tags,
                data=data,
                duration_sec=duration_sec,
                ts=ts,
                runs_root=self.runs_root,
            )
            with self._cond:
                if session_id in self._open_sessions:
                    self._last_ts_by_session[session_id] = ts or local_iso(time.time())
        except Exception as e:
            log_once(f"conversation_store: add_entry failed: {e}")

    def _do_set_prompt_screenshot(self, exchange_id: str, screenshot_path: str | Path) -> None:
        if self.runs_root is None:
            ledger.default_runs_root()
        try:
            update_prompt_screenshot(exchange_id, screenshot_path, runs_root=self.runs_root)
        except Exception as e:
            log_once(f"conversation_store: set_prompt_screenshot failed: {e}")

    def _run_startup(self) -> None:
        try:
            import_daily_transcripts(self.config.transcripts_dir, runs_root=self.runs_root)
        except Exception as e:  # noqa: BLE001 -- best-effort startup import; logged once
            log_once(f"conversation_store: daily transcript import failed: {e}")
        self._close_stale_sessions()

    def _close_stale_sessions(self) -> None:
        if self.runs_root is None:
            ledger.default_runs_root()
        placeholders = ", ".join("?" for _ in ROLES)
        with write_txn(self.runs_root) as conn:
            rows = conn.execute(
                f"""
                SELECT s.session_id,
                       COALESCE(
                           (SELECT e.ts FROM entries e WHERE e.session_id = s.session_id ORDER BY e.seq DESC LIMIT 1),
                           s.started_at
                       ) AS close_ts
                FROM sessions s
                WHERE s.role IN ({placeholders}) AND s.ended_at IS NULL
                """,
                ROLES,
            ).fetchall()
            with self._cond:
                open_sids = set(self._open_sessions)
            for row in rows:
                sid = row["session_id"]
                if sid in open_sids:
                    continue
                conn.execute(
                    "UPDATE sessions SET ended_at = ? WHERE session_id = ?",
                    (row["close_ts"], sid),
                )

    _close_stale_frontline_sessions = _close_stale_sessions

    def _write_turn(
        self,
        record: TurnRecord,
        generation: int | None,
        surface: str,
    ) -> None:
        if self.runs_root is None:
            ledger.default_runs_root()
        record_dict = record.to_json_dict()
        engine = (record.engine or "").strip() or "unknown"
        submitted_at = record_dict["submitted_at"].strip()
        raw_completed = record_dict.get("completed_at")
        completed_at = (
            raw_completed.strip()
            if isinstance(raw_completed, str) and raw_completed.strip()
            else submitted_at
        )

        gen_val = (
            int(generation)
            if isinstance(generation, int) and not isinstance(generation, bool)
            else None
        )

        if gen_val is not None and (engine, gen_val) in self._sessions_by_gen:
            session_id = self._sessions_by_gen[(engine, gen_val)]
            need_new_session = False
        elif gen_val is None and engine in self._current_session_by_engine:
            session_id = self._current_session_by_engine[engine]
            need_new_session = False
        else:
            session_id = uuid.uuid4().hex
            need_new_session = True

        prev_sid = self._current_session_by_engine.get(engine) if need_new_session else None

        with write_txn(self.runs_root) as conn:
            if need_new_session:
                if prev_sid is not None and prev_sid in self._open_sessions:
                    prev_ended = self._last_ts_by_session.get(prev_sid) or submitted_at
                    conn.execute(
                        "UPDATE sessions SET ended_at = ? WHERE session_id = ?",
                        (prev_ended, prev_sid),
                    )
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, role, engine, model, effort, started_at, ended_at,
                        run_id, previous_session_id, raw_stream_path, legacy
                    ) VALUES (?, 'frontline', ?, ?, ?, ?, NULL, NULL, ?, NULL, 0)
                    """,
                    (
                        session_id,
                        engine,
                        record.model or None,
                        record.effort,
                        submitted_at,
                        prev_sid,
                    ),
                )
            _insert_imported_exchange(
                conn,
                session_id,
                record_dict,
                surface=surface,
                shown_on="panel" if surface == "hud" else "card",
            )

        with self._cond:
            if need_new_session:
                if prev_sid is not None:
                    self._open_sessions.discard(prev_sid)
                if gen_val is not None:
                    self._sessions_by_gen[(engine, gen_val)] = session_id
                self._current_session_by_engine[engine] = session_id
                self._open_sessions.add(session_id)
            self._last_ts_by_session[session_id] = completed_at

    def _close_run_sessions(self) -> None:
        try:
            if not self._open_sessions:
                return
            if self.runs_root is None:
                ledger.default_runs_root()
            with write_txn(self.runs_root) as conn:
                for sid in list(self._open_sessions):
                    ended_at = self._last_ts_by_session.get(sid) or local_iso(time.time())
                    conn.execute(
                        "UPDATE sessions SET ended_at = ? WHERE session_id = ? AND ended_at IS NULL",
                        (ended_at, sid),
                    )
        finally:
            self._open_sessions.clear()
            self._sessions_by_gen.clear()
            self._current_session_by_engine.clear()
            self._last_ts_by_session.clear()

