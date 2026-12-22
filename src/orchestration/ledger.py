"""
SQLite-backed ledger for the orchestration engine (#038) -- the sole writer of run state.

Plan §3 Q13 (user, 2026-09-24): the ledger's storage is one SQLite database in WAL mode, not a
folder of JSON files. `db_path(runs_root)` resolves it: `%LOCALAPPDATA%\\ShadowCursor\\
orchestration.sqlite` by default, or `<runs_root>/orchestration.sqlite` when a caller (every
test) passes `runs_root`. Large artifacts (worker transcripts, worktrees) stay as files under
`runs_root/runs/<run_id>/`; this module stores only their paths, never their bytes.

Connections are thread-local, one per (thread, db file). Every public write is one transaction
(`BEGIN IMMEDIATE`): the record(s), their event rows and their chat rows commit together or not
at all, and ids (task, run, mail, approval, notification, event/message seq) are allocated inside
that same transaction -- SQLite serializes writers across threads and processes, so a `SELECT
COUNT(*)+1` read immediately before the matching `INSERT`, both inside one `BEGIN IMMEDIATE`
transaction, cannot race. A process-wide Python lock (`_WRITE_LOCK`) is held around each write
transaction too, purely to avoid churning on SQLITE_BUSY between threads in this one process --
readers never take it, and WAL means a reader's snapshot never waits on an open writer.

Ported from the warehouse's `tool/backlog-cli` in spirit (allocated, never caller-chosen, ids;
"never delete, only close with an outcome") -- SQLite itself now provides the crash-safety and
exactly-once machinery the JSON version hand-built (a txn.json journal and roll-forward, file
quarantine, torn-JSONL repair): a `BEGIN IMMEDIATE ... COMMIT` either lands completely or, on any
exception or an unclean process exit before COMMIT, is exactly as if it never started -- there is
nothing left to roll forward.

Every mutation in this module runs under `_WRITE_LOCK` (a module-level `threading.RLock`). That
is sufficient because this module is the *only* writer and it only ever runs inside one OS
process: the main Shadow Cursor app. Worker CLIs (`claude`/`agy`) are separate processes, but
they never touch the database directly -- they call MCP tools that are handled in-process and
route through here (AGENTS.md invariant: "ledger.py is the only writer").
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import os
import re
import sqlite3
import sys
import threading
from enum import Enum
from pathlib import Path
from datetime import datetime, timedelta, timezone

from src.orchestration import policy
from src.orchestration.models import (
    APPROVAL_TRANSITIONS,
    ApprovalRecord,
    ApprovalStatus,
    ChatMessageRecord,
    CloseIntent,
    derive_blocked_task_ids,
    RESUME_MARKS,
    EVENT_CATEGORIES,
    EventRecord,
    latest_attempt,
    MAIL_KINDS,
    MailRecord,
    NotificationRecord,
    RUN_TRANSITIONS,
    RunRecord,
    RunStatus,
    TASK_TRANSITIONS,
    TaskRecord,
    TaskStatus,
    TERMINAL_RUN_STATUSES,
    TERMINAL_TASK_STATUSES,
    TERMINAL_WORKER_STATES,
    TransitionSource,
    WORKER_TRANSITIONS,
    WorkerRecord,
    WorkerState,
)

# A process-wide write lock: every public write function takes it for the duration of its one
# `BEGIN IMMEDIATE` transaction (module docstring). Readers never take it.
_WRITE_LOCK = threading.RLock()

# Telemetry-only fields a worker's own process may update (update_worker_telemetry(), unchanged
# from O1 step 3): lifecycle (`state`, `stop_requested`, `task_ids`, `branch`, `worktree_path`,
# `engine`) moves only through transition()/transaction()'s creation path, never through here.
# #038 O4b (decision 2): the worker process's `pid` and `pid_started` are telemetry too
# (clear_worker_pid() is their compare-and-clear).
_WORKER_TELEMETRY_FIELDS = frozenset(
    {"current_query", "started_at", "tokens", "token_percent", "last_tool", "turns", "pid", "pid_started"}
)


class LedgerError(Exception):
    """Raised for any ledger operation on a run/task/approval/worker that does not exist, for a
    malformed argument (an id that fails central format validation, an unknown field), or for any
    error SQLite itself raises (a CHECK constraint, a foreign-key violation) -- never a raw
    sqlite3.Error escapes this module."""


class IllegalTransition(LedgerError):
    """Raised by transition() (and by resolve_approval's own small table) when a compare-and-set
    fails: the record's current status does not equal `expect`, or (expect, to) is not a legal
    edge for `source` in the relevant plan §2 table. A LedgerError subclass, so existing
    `except ledger.LedgerError` call sites keep working unchanged."""


class _SkipRecord(Exception):
    """Internal-only signal (legacy import, #038 O1 S2): one JSON record under a legacy run
    folder can't become a live row -- empty/unparseable content, a status string that is neither a
    current enum value nor one of the legacy mappings below, or a shape that doesn't match its
    dataclass at all. Always caught by the importer, which skips just that record (logging an
    event against the run it belongs to when the run itself is already known) and moves on --
    never raised out of _import_legacy_runs()."""


# ---------------------------------------------------------------------------
# Central id validation (plan §3 Q13 / review Q5): every id ledger.py itself allocates or takes
# as an argument is checked with `fullmatch` against its format at the API boundary, so a
# malformed value is refused here rather than surfacing as a confusing SQL/path error downstream
# in a caller that turns it into a file path (worker transcripts/worktrees in worker.py/
# worktree.py, out of this step's scope -- see the report). `run_id` covers every function that
# takes one; the mail agent-id shape covers file_mail()'s `to`/`from_` (a mailbox "path" in the
# sense that the old JSON layout built one from it directly; kept just as strict now that it
# doesn't).
# ---------------------------------------------------------------------------

_RUN_ID_RE = re.compile(r"^run-\d{4}$")
_WORKER_ID_RE = re.compile(r"^w-run-\d{4}-\d+$")


def _validate_run_id(run_id) -> None:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise LedgerError(f"invalid run id {run_id!r}: must match 'run-\\d{{4}}'")


def _validate_worker_id_for_run(run_id: str, worker_id) -> None:
    """#038 O1 S3 (S5): "Creating a worker (the None -> STARTING edge) requires
    fullmatch(r"w-<run_id>-\\d+"), with <run_id> equal to the run." Supersedes the O4a deferral --
    checked once, right here, at the one real creation path (_apply_op()'s `expect is None`
    branch for kind="worker"); an arbitrary id passed to claim_task() (a task field, not a worker
    record) or to a telemetry/lifecycle call against an *existing* worker is untouched."""
    if not isinstance(worker_id, str) or not re.fullmatch(rf"w-{re.escape(run_id)}-\d+", worker_id):
        raise LedgerError(
            f"invalid worker id {worker_id!r}: must match 'w-{run_id}-<n>' to be created in "
            f"{run_id!r}"
        )


def _require_agent_id(label: str, value: str, *, allow_system: bool = False) -> None:
    """The only three shapes an agent id may take -- the orchestrator, the user, or a spawned
    worker (`w-<run_id>-<n>`, plan §4). Used by file_mail()'s `to`/`from_`.

    #038 O4a (decision 5): the scheduler's own notices are mail from `"system"`. It is accepted
    only where the caller passes `allow_system=True` -- file_mail()'s sender -- and never as a
    recipient: nothing reads a `system` mailbox."""
    if value in ("orchestrator", "user"):
        return
    if allow_system and value == SYSTEM_SENDER:
        return
    if isinstance(value, str) and _WORKER_ID_RE.fullmatch(value):
        return
    allowed = "'orchestrator', 'user', " + ("'system', " if allow_system else "") + "or 'w-<run_id>-<n>'"
    raise LedgerError(f"invalid {label} {value!r}: must be {allowed}")


# #038 O4a (decision 5): the sender id of the scheduler's own notices. Exempt from the mail rate
# cap (its hops are 0 anyway) but not from the unread cap.
SYSTEM_SENDER = "system"
# #038 O6 (decision 11): the sender id of the user's own mail to the orchestrator (RunHost.feed).
USER_SENDER = "user"


def default_runs_root() -> Path:
    base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    return Path(base) / "ShadowCursor"


def db_path(runs_root: str | Path | None = None) -> Path:
    """Plan §3 Q13: `%LOCALAPPDATA%\\ShadowCursor\\orchestration.sqlite` by default, or
    `<runs_root>/orchestration.sqlite` when a caller (every test) passes `runs_root` -- one
    database per runs_root, so every test gets its own."""
    root = Path(runs_root) if runs_root is not None else default_runs_root()
    return root / "orchestration.sqlite"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# #038 O1 S3 nit: busy_timeout is set once, consistently -- via sqlite3.connect()'s own `timeout`
# kwarg (which itself calls sqlite3_busy_timeout()), not a second, possibly-drifting PRAGMA on top
# of it. 5s matches the previous PRAGMA value.
_BUSY_TIMEOUT_SEC = 5.0


def _read_only(fn):
    """#038 O1 S3 (S6): every public read raises only LedgerError -- never a raw sqlite3.Error.
    Applied to every module-level read function below; write functions already get the same
    guarantee from `_WriteTxn.__exit__` (B1)."""
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except sqlite3.Error as e:
            raise LedgerError(str(e)) from e
    return _wrapped


# ---------------------------------------------------------------------------
# Schema (created at PRAGMA user_version = 1, then walked forward by _MIGRATIONS)
# ---------------------------------------------------------------------------

_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        goal TEXT NOT NULL,
        engine TEXT NOT NULL DEFAULT 'claude',
        status TEXT NOT NULL CHECK (status IN ('active', 'done', 'failed', 'cancelled')),
        created_at TEXT,
        closed_at TEXT,
        base_branch TEXT,
        spawn_count INTEGER NOT NULL DEFAULT 0,
        legacy INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        id TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (
            status IN ('pending', 'in_progress', 'closing', 'complete', 'cancelled', 'failed')
        ),
        depends_on TEXT NOT NULL DEFAULT '[]',
        touches TEXT NOT NULL DEFAULT '[]',
        worker_id TEXT,
        engine TEXT,
        branch TEXT,
        worktree_path TEXT,
        created_at TEXT,
        claimed_at TEXT,
        closed_at TEXT,
        outcome TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        assignee TEXT,
        amendments TEXT NOT NULL DEFAULT '[]',
        retry_of TEXT,
        close_intent_branch TEXT,
        close_intent_tip_sha TEXT,
        close_intent_base_ref TEXT,
        close_intent_base_sha TEXT,
        PRIMARY KEY (run_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workers (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        worker_id TEXT NOT NULL,
        name TEXT NOT NULL,
        role TEXT NOT NULL,
        task_ids TEXT NOT NULL DEFAULT '[]',
        branch TEXT,
        worktree_path TEXT,
        engine TEXT,
        state TEXT NOT NULL CHECK (
            state IN (
                'starting', 'working', 'closing', 'finishing', 'closed', 'interrupted',
                'stopped', 'failed'
            )
        ),
        stop_requested INTEGER NOT NULL DEFAULT 0,
        current_query TEXT NOT NULL DEFAULT '',
        started_at TEXT,
        tokens INTEGER NOT NULL DEFAULT 0,
        token_percent REAL NOT NULL DEFAULT 0.0,
        last_tool TEXT,
        turns INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (run_id, worker_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        seq INTEGER NOT NULL,
        ts TEXT NOT NULL,
        category TEXT NOT NULL,
        text TEXT NOT NULL,
        task_id TEXT,
        worker_id TEXT,
        PRIMARY KEY (run_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        seq INTEGER NOT NULL,
        message_id TEXT NOT NULL,
        sender TEXT NOT NULL,
        text TEXT NOT NULL,
        ts TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'agent',
        task_id TEXT,
        channel TEXT NOT NULL DEFAULT 'run',
        PRIMARY KEY (run_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approvals (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        approval_id TEXT NOT NULL,
        command TEXT NOT NULL,
        description TEXT NOT NULL,
        requester TEXT NOT NULL,
        task_id TEXT,
        status TEXT NOT NULL CHECK (status IN ('waiting', 'approved', 'denied', 'always')),
        scope TEXT,
        created_at TEXT,
        resolved_at TEXT,
        PRIMARY KEY (run_id, approval_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mail (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        id TEXT NOT NULL,
        from_ TEXT NOT NULL,
        to_ TEXT NOT NULL,
        kind TEXT NOT NULL,
        filed_at TEXT NOT NULL,
        body TEXT NOT NULL,
        in_reply_to TEXT,
        hops INTEGER NOT NULL DEFAULT 0,
        delivered_at TEXT,
        read_at TEXT,
        channel TEXT NOT NULL DEFAULT 'run',
        PRIMARY KEY (run_id, id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mail_unread ON mail(run_id, to_, read_at)",
    "CREATE INDEX IF NOT EXISTS idx_mail_rate ON mail(run_id, from_, to_, filed_at)",
    """
    CREATE TABLE IF NOT EXISTS notifications (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        id TEXT NOT NULL,
        text TEXT NOT NULL,
        urgency TEXT NOT NULL DEFAULT 'info',
        created_at TEXT,
        read_at TEXT,
        channel TEXT NOT NULL DEFAULT 'run',
        PRIMARY KEY (run_id, id)
    )
    """,
    # #038 O1 S3 (S1): a place to record a legacy-import failure that has no run row to log an
    # event against -- a whole run skipped because its own run.json couldn't be read/parsed at
    # all (_import_legacy_runs()'s per-run SAVEPOINT rollback). Not run-scoped (no FK): the run
    # this row is about may not exist in `runs` at all.
    """
    CREATE TABLE IF NOT EXISTS meta (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        text TEXT NOT NULL
    )
    """,
]

# events(run_id, seq) and messages(run_id, seq) (plan §3 Q13's named indexes) are each already
# covered by that table's own PRIMARY KEY, which SQLite backs with a unique index -- no separate
# CREATE INDEX is needed for those two.


# ---------------------------------------------------------------------------
# Connections: thread-local, one per (thread, db file). isolation_level=None (autocommit) so this
# module issues every BEGIN IMMEDIATE / COMMIT / ROLLBACK itself (module docstring).
# ---------------------------------------------------------------------------

_LOCAL = threading.local()


def _get_connection(path: Path) -> sqlite3.Connection:
    conns = getattr(_LOCAL, "conns", None)
    if conns is None:
        conns = {}
        _LOCAL.conns = conns
    key = str(path)
    conn = conns.get(key)
    if conn is not None:
        return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=_BUSY_TIMEOUT_SEC, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    _ensure_schema(conn, path)
    conns[key] = conn
    return conn


#038 O2 fix step F (S10): the base schema is version 1 (_SCHEMA_STATEMENTS' CREATE TABLE IF NOT
# EXISTS set, applied once on a brand-new database by _ensure_schema() below). A future schema
# change bumps this and adds its own entry to _MIGRATIONS, keyed on the version it moves *to* --
# see _migrate()'s own docstring.
_SCHEMA_VERSION = 7

# {to_version: [SQL statements] | callable(conn)}. A brand-new database is created at version 1
# (_SCHEMA_STATEMENTS) and then walks these like any older one, so every database reaches the
# same schema by the same statements.
_MIGRATIONS: dict[int, list[str]] = {
    # #038 O4a (step D1): the run's target repository and the user's wall-clock extensions, and
    # the `requests` table -- the idempotency record for request-id-keyed tool calls (spawn first;
    # O5a adds the rest). `result` is JSON text.
    2: [
        "ALTER TABLE runs ADD COLUMN repo TEXT",
        "ALTER TABLE runs ADD COLUMN wall_clock_extra_sec REAL NOT NULL DEFAULT 0.0",
        """
        CREATE TABLE IF NOT EXISTS requests (
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            request_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            result TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (run_id, request_id)
        )
        """,
    ],
    # #038 O4b (step R1, decision 1): what resume needs that lived only in the scheduler's memory
    # -- the worker's spawn brief, a deferred stop's source and reason -- and the worker process's
    # identity (PID and creation time) so resume can kill an orphan left by a hard crash.
    3: [
        "ALTER TABLE workers ADD COLUMN brief TEXT",
        "ALTER TABLE workers ADD COLUMN stop_source TEXT",
        "ALTER TABLE workers ADD COLUMN stop_reason TEXT",
        "ALTER TABLE workers ADD COLUMN pid INTEGER",
        "ALTER TABLE workers ADD COLUMN pid_started INTEGER",
        # Step R3: resume's own mark on a worker it interrupted (WorkerRecord.resume_mark). v3
        # never left the O4b branch, so this step was amended in place rather than adding a v4.
        "ALTER TABLE workers ADD COLUMN resume_mark TEXT",
    ],
    # #038 O5a (step T3, decision 11): when the orchestrator approved the worker's result
    # (approve_result); finish_task is refused without it. A lifecycle field written only by
    # approve_result_checked() and file_redirect() (which clears it).
    4: [
        "ALTER TABLE workers ADD COLUMN result_approved_at TEXT",
    ],
    # #038 O6 (decision 12): the run's orchestrator process (its PID and creation time), so
    # resume can kill an orphaned orchestrator as it does a worker. Telemetry, written only by
    # record_orchestrator_pid() and clear_orchestrator_pid().
    5: [
        "ALTER TABLE runs ADD COLUMN orchestrator_pid INTEGER",
        "ALTER TABLE runs ADD COLUMN orchestrator_pid_started INTEGER",
    ],
    # #062 H0 (Q5, decision 1): the central conversation store (`sessions`, `entries`, and the
    # one-time daily-JSONL import tracker `conversation_imports`). Additive only -- no ALTER on
    # any existing table -- so an older build (at _SCHEMA_VERSION = 5) opening a version-6
    # database returns early in _ensure_schema() at `version >= _SCHEMA_VERSION` and keeps
    # working unchanged (plan §7 rollback path).
    6: [
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            role TEXT NOT NULL,
            engine TEXT,
            model TEXT,
            effort TEXT,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            run_id TEXT,
            previous_session_id TEXT REFERENCES sessions(session_id),
            raw_stream_path TEXT,
            legacy INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES sessions(session_id),
            exchange_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('prompt','reply','thought','tool','status','notice','error')),
            form TEXT CHECK (form IS NULL OR form IN ('short','long')),
            surface TEXT CHECK (surface IS NULL OR surface IN ('capsule','hud')),
            shown_on TEXT CHECK (shown_on IS NULL OR shown_on IN ('card','panel')),
            agent TEXT NOT NULL,
            text TEXT NOT NULL DEFAULT '',
            screenshot_path TEXT,
            tags TEXT,
            data TEXT,
            duration_sec REAL,
            ts TEXT NOT NULL,
            updated_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS conversation_imports (
            file TEXT PRIMARY KEY,
            imported_at TEXT NOT NULL,
            turns INTEGER NOT NULL,
            skipped_lines INTEGER NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_entries_session_seq ON entries(session_id, seq)",
        "CREATE INDEX IF NOT EXISTS idx_entries_exchange_id ON entries(exchange_id)",
        "CREATE INDEX IF NOT EXISTS idx_entries_ts ON entries(ts)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_role_started_at ON sessions(role, started_at)",
    ],
    # #063 MM11 (decisions 1 and 2): the artifacts table for documents written by the middle-man
    # agent. Additive only: an older build (at _SCHEMA_VERSION = 6) opening a version-7 database
    # ignores the table and keeps working unchanged (plan §7 rollback path).
    7: [
        """
        CREATE TABLE IF NOT EXISTS artifacts (
            artifact_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            path TEXT NOT NULL,
            size INTEGER NOT NULL,
            first_line TEXT NOT NULL,
            created_at TEXT NOT NULL,
            exchange_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            PRIMARY KEY (artifact_id, version)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_artifacts_artifact_id ON artifacts(artifact_id)",
        "CREATE INDEX IF NOT EXISTS idx_artifacts_created_at ON artifacts(created_at)",
    ],
}


def _migrate(conn: sqlite3.Connection) -> None:
    """Walks a database forward one schema version at a time, keyed on `PRAGMA user_version`
    (#038 O2 fix step F, S10) -- called by _ensure_schema() on *every* connection, not just a
    brand-new database's creation transaction, so a database left at an old version (by an older
    build of this module) still catches up the next time it's opened by a newer one. Each step is
    either a list of SQL statements or a callable(conn) for anything that needs Python (e.g.
    backfilling a column from existing data); applied in order, one version at a time, with
    `PRAGMA user_version` bumped after each step so a crash mid-migration resumes at the right
    step on the next open rather than re-running (or skipping) one. Must be called with a write
    transaction already open (module docstring: "every public write is one transaction") -- it
    never opens its own."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    while version < _SCHEMA_VERSION:
        step = _MIGRATIONS.get(version + 1)
        if step is None:
            break  # nothing registered for this hop -- stay at `version`, nothing to apply yet
        if callable(step):
            step(conn)
        else:
            for statement in step:
                conn.execute(statement)
        version += 1
        conn.execute(f"PRAGMA user_version = {version}")


def _ensure_schema(conn: sqlite3.Connection, path: Path) -> None:
    """Creates the schema on a brand-new database file, then (still inside that same creation
    transaction) imports any pre-SQLite JSON run folders found under this database's own
    runs_root (`path.parent` -- `db_path()`'s own inverse: `db_path(runs_root) == runs_root /
    "orchestration.sqlite"`) -- HANDOFF_038_O1_sqlite.md S2: "on first open of a database, import
    old JSON run folders found under the runs root". Folding the import into schema creation is
    what makes it a true one-time "first open" step: _get_connection() calls this on every new
    connection, but the `PRAGMA user_version` guard above (and the one repeated here, once the
    lock is held) means the create+import body below runs at most once per database file, ever.

    #038 O2 fix step F (S10): _migrate() is called unconditionally after that (still inside the
    same transaction) so a database already at version 1 -- the common case, every connection
    after the first -- still walks forward through any migration registered above version 1;
    only the guard's early return (this function is a no-op once nothing is pending) keeps that
    cheap on the hot path.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= _SCHEMA_VERSION:
        return
    with _WRITE_LOCK:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= _SCHEMA_VERSION:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            if version == 0:
                for statement in _SCHEMA_STATEMENTS:
                    conn.execute(statement)
                _import_legacy_runs(conn, path.parent)
                conn.execute("PRAGMA user_version = 1")
            _migrate(conn)
        except Exception:
            conn.rollback()
            raise
        else:
            conn.commit()


def _conn(runs_root: str | Path | None) -> sqlite3.Connection:
    """A read connection: no lock, no explicit transaction -- WAL means this never waits on an
    open writer (module docstring)."""
    return _get_connection(db_path(runs_root))


# #038 O1 S3 (S2): databases this thread has successfully opened via open_database() -- see its
# own docstring for why this is tracked separately from _get_connection()'s per-thread cache.
_OPENED_DATABASES: set[str] = set()
_OPEN_DATABASE_LOCK = threading.Lock()


def open_database(runs_root: str | Path | None = None) -> None:
    """#038 O1 S3 (S2): eagerly performs connection, schema creation and the legacy import for
    this runs_root's database, on whichever thread calls it. Without this, the first open happens
    lazily inside whichever thread's read/write is first to touch the ledger -- which, before this
    function existed, could easily be the Qt thread (main.py constructing the dashboard, or a
    click handler's first ledger call), holding `_WRITE_LOCK` for as long as the legacy import
    takes (S2's own measurement: ~6s for 100 old runs) and freezing the UI for that whole time.
    src/main.py calls this once, on a background thread, before the dashboard attaches.

    Idempotent: _ensure_schema()'s own `PRAGMA user_version` guard already makes the schema+import
    work itself a true one-time cost per database file; `_OPENED_DATABASES` adds the same
    idempotency around *failures*, so a database that failed to open doesn't leave a broken
    half-open connection cached against the calling thread (which would otherwise poison every
    later read/write that thread makes, since _get_connection()'s cache is keyed by thread+path
    and a raw sqlite3.Connection isn't safely reusable once a statement on it has raised).

    Any failure -- connecting, creating the schema, or importing legacy runs -- becomes
    LedgerError (never a raw sqlite3.Error/OSError), and this thread's half-open connection (if
    any got as far as being cached) is closed and discarded rather than left behind."""
    path = db_path(runs_root)
    key = str(path)
    with _OPEN_DATABASE_LOCK:
        if key in _OPENED_DATABASES:
            return
        try:
            _get_connection(path)
        except Exception as e:
            conns = getattr(_LOCAL, "conns", None)
            if conns is not None:
                broken = conns.pop(key, None)
                if broken is not None:
                    try:
                        broken.close()
                    except sqlite3.Error:
                        pass
            if isinstance(e, LedgerError):
                raise
            raise LedgerError(f"failed to open database {path}: {e}") from e
        _OPENED_DATABASES.add(key)


def close_connections(runs_root: str | Path | None = None) -> None:
    """#038 O1 S3 nit: closes this thread's open connection to `runs_root`'s database (every
    connection this thread holds, if `runs_root` is omitted). Test-oriented -- production code has
    no reason to close a connection it may need again -- for Windows, where a still-open sqlite3
    connection is a still-open file handle, and (unlike POSIX) Windows refuses to delete a file,
    or a directory containing one, while any handle to it remains open: pytest's `tmp_path`
    teardown would otherwise fail with WinError 32. Connections are thread-local (module
    docstring), so this only ever closes connections opened by the calling thread; also drops the
    matching open_database() bookkeeping, so a later open_database() for the same path doesn't
    treat it as already open."""
    conns = getattr(_LOCAL, "conns", None)
    if conns is None and runs_root is None:
        return
    keys = list(conns.keys()) if runs_root is None else [str(db_path(runs_root))]
    with _OPEN_DATABASE_LOCK:
        for key in keys:
            _OPENED_DATABASES.discard(key)
            if conns is not None:
                conn = conns.pop(key, None)
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass


class _WriteTxn:
    """`with _write_txn(runs_root) as conn:` -- acquires `_WRITE_LOCK`, opens one `BEGIN
    IMMEDIATE` transaction, commits on a clean exit, rolls back and re-raises on any exception
    (including one raised, injected or otherwise, by code running inside the `with` block). A
    plain sqlite3.Error is re-raised as LedgerError (module docstring: "never a raw sqlite3 error
    escapes this module"); IllegalTransition/LedgerError raised inside the block (this module's
    own validation) pass through unchanged; any other exception (e.g. a test's injected
    PermissionError) also passes through unchanged after the rollback."""

    def __init__(self, runs_root):
        self._runs_root = runs_root
        self._conn = None

    def __enter__(self) -> sqlite3.Connection:
        # B1 (#038 O1 S3 review blocker): an outside connection already holding the database (a
        # second app instance, a DB browser) makes BEGIN IMMEDIATE raise `database is locked`
        # once the connect()-level busy_timeout (_BUSY_TIMEOUT_SEC) is exhausted. __enter__
        # raising means Python never calls __exit__, so the naive version left _WRITE_LOCK held
        # forever -- every later writer, including the Qt thread, would hang. Release the lock
        # ourselves on that path and surface a LedgerError instead of a raw sqlite3.Error.
        self._conn = _get_connection(db_path(self._runs_root))
        _WRITE_LOCK.acquire()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as e:
            _WRITE_LOCK.release()
            raise LedgerError(f"failed to begin write transaction: {e}") from e
        except BaseException:
            _WRITE_LOCK.release()
            raise
        return self._conn

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                try:
                    self._conn.commit()
                except sqlite3.Error as e:
                    # B1: a failed commit() leaves the connection mid-transaction -- roll it back
                    # (best effort; a broken connection may refuse even that) so the next writer on
                    # this thread doesn't inherit a half-committed transaction, then surface
                    # LedgerError rather than the raw sqlite3.Error.
                    if self._conn.in_transaction:
                        try:
                            self._conn.rollback()
                        except sqlite3.Error:
                            pass
                    raise LedgerError(f"failed to commit write transaction: {e}") from e
                return False
            self._conn.rollback()
            if issubclass(exc_type, sqlite3.Error):
                raise LedgerError(str(exc)) from exc
            return False
        finally:
            _WRITE_LOCK.release()


def _write_txn(runs_root: str | Path | None = None) -> _WriteTxn:
    return _WriteTxn(runs_root)


def write_txn(runs_root: str | Path | None = None) -> _WriteTxn:
    """Public write transaction context manager (#062 H0 Q5: shared with conversation_store.py)."""
    return _WriteTxn(runs_root)


class _ReadTxn:
    """`with _read_txn(runs_root) as conn:` -- a deferred read transaction (plain `BEGIN`, not
    `BEGIN IMMEDIATE`) for a multi-query read that must see one consistent point in time (#038 O1
    S3): snapshot()/replay()/dump_run() and state.py's refresh()-shaped poll. Without this, each
    individual SELECT a caller issues in autocommit mode (this module's default,
    isolation_level=None) gets whatever the latest commit is *at the moment that statement runs*,
    so a concurrent writer between two of those SELECTs could show e.g. a worker whose task is
    still PENDING. Under WAL, a deferred BEGIN still never blocks a concurrent writer (module
    docstring) -- it only pins *this* connection's own snapshot for the `with` block. No
    `_WRITE_LOCK`: readers never take it."""

    def __init__(self, runs_root):
        self._runs_root = runs_root
        self._conn = None

    def __enter__(self) -> sqlite3.Connection:
        self._conn = _get_connection(db_path(self._runs_root))
        try:
            self._conn.execute("BEGIN")
        except sqlite3.Error as e:
            raise LedgerError(f"failed to begin read transaction: {e}") from e
        return self._conn

    def __exit__(self, exc_type, exc, tb):
        if self._conn.in_transaction:
            try:
                if exc_type is None:
                    self._conn.commit()
                else:
                    self._conn.rollback()
            except sqlite3.Error:
                pass
        if exc_type is not None and issubclass(exc_type, sqlite3.Error):
            raise LedgerError(str(exc)) from exc
        return False


def _read_txn(runs_root: str | Path | None = None) -> _ReadTxn:
    return _ReadTxn(runs_root)


def read_txn(runs_root: str | Path | None = None) -> _ReadTxn:
    """Public deferred read transaction context manager (#062 H0 Q5: shared with
    conversation_store.py)."""
    return _ReadTxn(runs_root)


def _check_run_exists(conn: sqlite3.Connection, run_id: str) -> None:
    row = conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise LedgerError(f"unknown run {run_id!r}")


def _check_run_active(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    """#038 O2 (plan §4 Component B "Ledger carry-overs"): open_task/open_tasks, file_mail,
    request_approval and any task-creating path refuse a run that isn't ACTIVE (notify() stopped
    calling this in O4a, decision 6: see _check_run_not_legacy()), or whose
    `legacy` flag is set (a legacy-imported run predates SQLite and has nothing live -- no
    worktree, no worker -- to write against), with LedgerError. Stricter than
    _check_run_exists(): every caller of this function also wants the "still writable" guarantee,
    not just "the row exists"."""
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise LedgerError(f"unknown run {run_id!r}")
    run = _row_to_run(row)
    if run.legacy:
        raise LedgerError(f"run {run_id} is a legacy (imported) run; writes are refused")
    if run.status != RunStatus.ACTIVE:
        raise LedgerError(f"run {run_id} is {run.status.value}, not active; writes are refused")
    return run


def _check_run_not_legacy(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    """#038 O4a (decision 6): the run exists and isn't a legacy (imported) run, whatever its
    status -- notify()'s check, so the user still hears about teardown after a run has ended."""
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise LedgerError(f"unknown run {run_id!r}")
    run = _row_to_run(row)
    if run.legacy:
        raise LedgerError(f"run {run_id} is a legacy (imported) run; writes are refused")
    return run


def _next_seq_id(
    conn: sqlite3.Connection, run_id: str, table: str, prefix: str, width: int, id_col: str = "id"
) -> str:
    """Allocates the next `<prefix>-<n>` id for `run_id` inside `table`, as the highest existing
    numeric suffix plus one -- not a row COUNT(*) (#038 O1 S3 nit): nothing in this table is ever
    deleted (AGENTS.md invariant), but a legacy import can still leave gaps (an imported run's ids
    keep their own original numbers, and a corrupt/skipped row never took one at all), so COUNT(*)
    could collide with an id that already exists. MAX(...)+1 only ever grows, and this call always
    runs inside an already-open `BEGIN IMMEDIATE` transaction, which SQLite serializes against
    every other writer, in-process or not, so the read-then-insert pair below can't race."""
    row = conn.execute(
        f"SELECT MAX(CAST(SUBSTR({id_col}, LENGTH(?) + 2) AS INTEGER)) FROM {table} WHERE run_id = ?",
        (prefix, run_id),
    ).fetchone()
    n = (row[0] or 0) + 1
    return f"{prefix}-{n:0{width}d}"


_NUMERIC_SUFFIX_ORDER = "CAST(SUBSTR({col}, INSTR({col}, '-') + 1) AS INTEGER)"


def _next_seq(conn: sqlite3.Connection, run_id: str, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table} WHERE run_id = ?", (run_id,)).fetchone()
    return row[0] + 1


def _fmt_status(value) -> str:
    return value.value if hasattr(value, "value") else str(value)


# ---------------------------------------------------------------------------
# Legacy JSON import (HANDOFF_038_O1_sqlite.md step S2): the pre-O1 app wrote one directory per
# run under `%LOCALAPPDATA%\ShadowCursor\runs\<run_id>\` (run.json, tasks/TASK-*.json,
# workers/*.json, events.jsonl, approvals/*.json, transcript.jsonl, mailbox/<agent>/[read/]*.json,
# notifications/*.json) -- see `git show 7271b84:src/orchestration/ledger.py` for the JSON-era
# code this section ports the read side of. Those directories are never deleted or modified here;
# _import_legacy_runs() (called once, from inside _ensure_schema()'s own creation transaction --
# see its docstring) copies whatever it can read into the new tables, marks each imported run
# `legacy=True`, and skips anything it can't parse or recognize, logging an event when there is
# already a run row to log it against.
#
# The status/field mappings below are pre-O1 (pre-dating even the JSON ledger's own transition
# tables in models.py) -- ported unchanged from the JSON version's "O1 legacy read mapping".
# Values that mean the same thing under both enums (e.g. "pending", "failed", "cancelled") need no
# entry: TaskStatus(raw)/RunStatus(raw) already succeed for them.
# ---------------------------------------------------------------------------

_LEGACY_TASK_STATUS = {
    "ready": TaskStatus.PENDING,
    "blocked": TaskStatus.PENDING,
    "claimed": TaskStatus.IN_PROGRESS,
    "running": TaskStatus.IN_PROGRESS,
    "done": TaskStatus.COMPLETE,
    "skipped": TaskStatus.CANCELLED,
}

_LEGACY_RUN_STATUS = {
    "planning": RunStatus.ACTIVE,
    "running": RunStatus.ACTIVE,
}

# Keyed on the *old string value*, not tried against the new enum first: WorkerState also has its
# own "failed" member (a failed start), which means something different from the old status
# "failed" (a worker crash) -- see _legacy_worker_from_dict().
_LEGACY_WORKER_STATE = {
    "running": WorkerState.WORKING,
    "waiting": WorkerState.WORKING,
    "completed": WorkerState.CLOSED,
    "cancelled": WorkerState.STOPPED,
    "failed": WorkerState.INTERRUPTED,
}


def _legacy_read_json(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"{path.name}: empty file")
    return json.loads(text)


def _legacy_task_from_dict(d: dict) -> TaskRecord:
    d = dict(d)
    raw = d.get("status")
    try:
        status = TaskStatus(raw)
    except ValueError:
        try:
            status = _LEGACY_TASK_STATUS[raw]
        except KeyError:
            raise _SkipRecord(f"unknown task status {raw!r}") from None
    d["status"] = status
    raw_intent = d.get("close_intent")
    if raw_intent is not None and not isinstance(raw_intent, CloseIntent):
        d["close_intent"] = CloseIntent(**raw_intent)
    # N4 (#038 O2 fix step F): a pre-O2 legacy record's amendments were `list[dict]` (e.g.
    # {"at": ..., "text": ...}); TaskRecord.amendments is now list[str] (one dated note string
    # each, models.py). Normalize old dict shapes to a string here so an imported task survives
    # update_task()'s type check (_validate_str_list) instead of carrying a dict into a "str"
    # field that just happens to still round-trip through json.dumps/loads unnoticed.
    raw_amendments = d.get("amendments")
    if isinstance(raw_amendments, list):
        normalized_amendments = []
        for a in raw_amendments:
            if isinstance(a, str):
                normalized_amendments.append(a)
            elif isinstance(a, dict):
                at = a.get("at") or a.get("ts") or a.get("date") or ""
                text = a.get("text") or a.get("note") or a.get("body") or ""
                normalized_amendments.append(f"{at}: {text}".strip(": ").strip() or str(a))
            else:
                normalized_amendments.append(str(a))
        d["amendments"] = normalized_amendments
    try:
        return TaskRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed task record: {e}") from e


def _legacy_worker_from_dict(d: dict) -> WorkerRecord:
    d = dict(d)
    if "state" in d:
        try:
            d["state"] = WorkerState(d["state"])
        except ValueError:
            raise _SkipRecord(f"unknown worker state {d['state']!r}") from None
    else:
        # A truly legacy (pre-O1) record: the field was `status`, and task assignment was
        # singular `task_id`, not `task_ids`.
        old_status = d.pop("status", None)
        try:
            d["state"] = _LEGACY_WORKER_STATE[old_status]
        except KeyError:
            raise _SkipRecord(f"unknown legacy worker status {old_status!r}") from None
    task_id = d.pop("task_id", None)
    if task_id is not None and "task_ids" not in d:
        d["task_ids"] = [task_id]
    try:
        return WorkerRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed worker record: {e}") from e


def _legacy_run_from_dict(d: dict, run_id: str) -> RunRecord:
    d = dict(d)
    d["run_id"] = run_id  # the folder name is authoritative, not whatever the file itself claims
    d.pop("legacy", None)  # this importer decides legacy=True itself, below -- never trust the file
    raw = d.get("status")
    try:
        status = RunStatus(raw)
    except ValueError:
        try:
            status = _LEGACY_RUN_STATUS[raw]
        except KeyError:
            raise _SkipRecord(f"unknown run status {raw!r}") from None
    d["status"] = status
    d["legacy"] = True
    try:
        return RunRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed run record: {e}") from e


def _legacy_event_from_dict(d: dict) -> EventRecord:
    try:
        record = EventRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed event: {e}") from e
    if record.category not in EVENT_CATEGORIES:
        raise _SkipRecord(f"unknown event category {record.category!r}")
    return record


def _legacy_message_from_dict(d: dict) -> ChatMessageRecord:
    try:
        return ChatMessageRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed message: {e}") from e


def _legacy_approval_from_dict(d: dict) -> ApprovalRecord:
    d = dict(d)
    try:
        d["status"] = ApprovalStatus(d["status"])
    except (KeyError, ValueError) as e:
        raise _SkipRecord(f"malformed approval: {e}") from e
    try:
        return ApprovalRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed approval: {e}") from e


def _legacy_mail_from_dict(d: dict) -> MailRecord:
    try:
        return MailRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed mail: {e}") from e


def _legacy_notification_from_dict(d: dict) -> NotificationRecord:
    try:
        return NotificationRecord(**d)
    except TypeError as e:
        raise _SkipRecord(f"malformed notification: {e}") from e


def _insert_legacy_run_row(conn: sqlite3.Connection, r: RunRecord) -> None:
    conn.execute(
        "INSERT INTO runs (run_id, goal, engine, status, created_at, closed_at, base_branch, "
        "spawn_count, legacy) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (r.run_id, r.goal, r.engine, r.status.value, r.created_at, r.closed_at, r.base_branch,
         r.spawn_count, 1),
    )


def _insert_legacy_worker_row(conn: sqlite3.Connection, run_id: str, r: WorkerRecord) -> None:
    """The legacy import runs at schema version 1 (_ensure_schema: before _migrate), so a worker
    row is written in the version-1 column set; the v3 columns (#038 O4b) are added after it, NULL
    for every imported worker."""
    values = _worker_to_row_values(r)
    columns = ("run_id", "worker_id") + _WORKER_COLUMNS_V1
    conn.execute(
        f"INSERT INTO workers ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        (run_id, r.worker_id) + tuple(values[c] for c in _WORKER_COLUMNS_V1),
    )


def _insert_legacy_approval_row(conn: sqlite3.Connection, run_id: str, r: ApprovalRecord) -> None:
    conn.execute(
        "INSERT INTO approvals (run_id, approval_id, command, description, requester, task_id, "
        "status, scope, created_at, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, r.approval_id, r.command, r.description, r.requester, r.task_id, r.status.value,
         r.scope, r.created_at, r.resolved_at),
    )


def _insert_legacy_mail_row(conn: sqlite3.Connection, run_id: str, r: MailRecord) -> None:
    conn.execute(
        "INSERT INTO mail (run_id, id, from_, to_, kind, filed_at, body, in_reply_to, hops, "
        "delivered_at, read_at, channel) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, r.id, r.from_, r.to, r.kind, r.filed_at, r.body, r.in_reply_to, r.hops,
         r.delivered_at, r.read_at, r.channel),
    )


def _insert_legacy_notification_row(conn: sqlite3.Connection, run_id: str, r: NotificationRecord) -> None:
    conn.execute(
        "INSERT INTO notifications (run_id, id, text, urgency, created_at, read_at, channel) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, r.id, r.text, r.urgency, r.created_at, r.read_at, r.channel),
    )


def _import_legacy_glob(conn, run_id, run_dir, subdir, glob_pat, from_dict, insert_row, kind_label, *, recursive=False):
    """Reads every `glob_pat` file under `run_dir/subdir` (or its whole subtree, `recursive=True`
    -- the mailbox has a nested `read/` folder), converts it with `from_dict`, and inserts it with
    `insert_row`. A file that can't be read or converted is skipped with a `status` event logged
    against `run_id` -- never a crash (HANDOFF S2: "A corrupt or unknown record is skipped with an
    event, never a crash")."""
    d = run_dir / subdir
    if not d.is_dir():
        return
    paths = d.rglob(glob_pat) if recursive else d.glob(glob_pat)
    for p in sorted(paths):
        if not p.is_file():
            continue
        try:
            record = from_dict(_legacy_read_json(p))
            # #038 O1 S3 (S1): insert_row() runs inside this same try -- a duplicate/otherwise
            # invalid row (sqlite3.IntegrityError, e.g. two legacy files mapping to the same id)
            # is skipped like any other bad record, not left to blow up the whole run's SAVEPOINT
            # in _import_legacy_runs() (which would silently drop the *entire* run, not just this
            # one row).
            insert_row(conn, run_id, record)
        except (_SkipRecord, OSError, ValueError, json.JSONDecodeError, sqlite3.IntegrityError) as e:
            _insert_event(
                conn, run_id, "status",
                f"legacy import: skipped corrupt {kind_label} {p.relative_to(run_dir)}: {e}",
            )
            continue


def _import_legacy_jsonl(conn, run_id, run_dir, filename, from_dict, insert_row, kind_label):
    """Reads a legacy JSONL file (events.jsonl / transcript.jsonl) line by line. A torn or
    unparseable line, or one that fails `from_dict`, is skipped with a logged event -- the rest of
    the file is still imported (mirrors the JSON layer's own torn-line tolerance).

    Two passes, deliberately: every valid line is inserted first, preserving its own original seq
    number, and only *then* are skip events logged for the bad ones. Logging a skip inline (via
    _insert_event(), which allocates the next free seq off the current MAX(seq)) could otherwise
    claim a seq number a not-yet-processed *valid* later line in this same file already owns --
    events.jsonl and this file's own rows share one seq sequence.
    """
    path = run_dir / filename
    if not path.is_file():
        return
    skipped: list[tuple[int, Exception]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            record = from_dict(json.loads(line))
            # #038 O1 S3 (S1): see _import_legacy_glob()'s comment -- insert_row() inside the try
            # too, so a per-row sqlite3.IntegrityError is skipped like any other bad line instead
            # of failing the whole run's SAVEPOINT.
            insert_row(conn, record)
        except (_SkipRecord, ValueError, json.JSONDecodeError, sqlite3.IntegrityError) as e:
            skipped.append((lineno, e))
            continue
    for lineno, e in skipped:
        _insert_event(
            conn, run_id, "status",
            f"legacy import: skipped corrupt {kind_label} at {filename}:{lineno}: {e}",
        )


def _import_legacy_event_row(conn, record: EventRecord, *, run_id: str) -> None:
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, category, text, task_id, worker_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, record.seq, record.ts, record.category, record.text, record.task_id, record.worker_id),
    )


def _import_legacy_message_row(conn, record: ChatMessageRecord, *, run_id: str) -> None:
    conn.execute(
        "INSERT INTO messages (run_id, seq, message_id, sender, text, ts, role, task_id, channel) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, record.seq, record.message_id, record.sender, record.text, record.ts, record.role,
         record.task_id, record.channel),
    )


def _import_one_legacy_run(conn: sqlite3.Connection, run_id: str, run_dir: Path) -> None:
    _insert_legacy_run_row(conn, _legacy_run_from_dict(_legacy_read_json(run_dir / "run.json"), run_id))
    # events.jsonl/transcript.jsonl import first, preserving their own original seq numbers --
    # before anything below that might itself call _insert_event() to log a skipped record (which
    # allocates the *next* free seq via _next_seq()'s MAX(seq)+1). Doing it in the other order
    # would let an early skip-log event claim seq=1 before the legacy file's own seq=1 event is
    # imported, and the later INSERT of the legacy row would then collide on the events table's
    # (run_id, seq) primary key.
    _import_legacy_jsonl(
        conn, run_id, run_dir, "events.jsonl", _legacy_event_from_dict,
        lambda c, r: _import_legacy_event_row(c, r, run_id=run_id), "event",
    )
    _import_legacy_jsonl(
        conn, run_id, run_dir, "transcript.jsonl", _legacy_message_from_dict,
        lambda c, r: _import_legacy_message_row(c, r, run_id=run_id), "message",
    )
    _import_legacy_glob(conn, run_id, run_dir, "tasks", "TASK-*.json", _legacy_task_from_dict, _insert_task_row, "task")
    _import_legacy_glob(conn, run_id, run_dir, "workers", "*.json", _legacy_worker_from_dict, _insert_legacy_worker_row, "worker")
    _import_legacy_glob(conn, run_id, run_dir, "approvals", "*.json", _legacy_approval_from_dict, _insert_legacy_approval_row, "approval")
    _import_legacy_glob(conn, run_id, run_dir, "mailbox", "*.json", _legacy_mail_from_dict, _insert_legacy_mail_row, "mail", recursive=True)
    _import_legacy_glob(conn, run_id, run_dir, "notifications", "*.json", _legacy_notification_from_dict, _insert_legacy_notification_row, "notification")


def _import_legacy_runs(conn: sqlite3.Connection, runs_root: Path) -> None:
    """See _ensure_schema()'s docstring for when this runs. `runs_root` is the same root every
    caller already passes to every ledger function; the pre-SQLite app used it directly as the
    parent of run directories (its own default_runs_root() was `.../ShadowCursor/runs`), so
    `runs_root / "runs"` is exactly where a pre-upgrade install's run folders live, and exactly
    where every test that wants to exercise this places its fixture.

    A run whose run.json itself can't be read or parsed is skipped outright -- there is no run row
    yet to log an event against, and nothing else in that folder can be trusted to belong to a
    real run either. A corrupt or unrecognized record *inside* an otherwise-good run is skipped
    individually, with a status event logged against that (now-imported) run -- see
    _import_legacy_glob()/_import_legacy_jsonl()."""
    legacy_dir = runs_root / "runs"
    if not legacy_dir.is_dir():
        return
    for run_dir in sorted(legacy_dir.iterdir()):
        if not run_dir.is_dir() or not _RUN_ID_RE.fullmatch(run_dir.name):
            continue
        run_json = run_dir / "run.json"
        if not run_json.is_file():
            continue
        run_id = run_dir.name
        # Each run's import runs inside its own SAVEPOINT, nested in the schema-creation
        # transaction _ensure_schema() already holds open: "never a crash" (HANDOFF S2) has to
        # hold even for an exception this module didn't anticipate (not just the enumerated
        # _SkipRecord/OSError/ValueError/JSONDecodeError below) -- without this, one run's
        # unexpected error would roll back the *entire* first-open transaction and the app could
        # never create its database at all.
        conn.execute("SAVEPOINT legacy_run")
        try:
            _import_one_legacy_run(conn, run_id, run_dir)
        except Exception as e:
            conn.execute("ROLLBACK TO legacy_run")
            conn.execute("RELEASE legacy_run")
            # #038 O1 S3 (S1): this run's own run.json (or something it can't recover from) is
            # bad -- there is no run row for it any more (the rollback just undid its insert), so
            # there is nowhere to log an event against it. Reported instead on stderr (where
            # someone starting the app would actually see it) and as a `meta` row (so a later,
            # non-interactive caller -- or a test -- can still find out).
            msg = f"legacy import: skipped whole run {run_id!r} ({run_dir}): {e}"
            print(f"[ledger] {msg}", file=sys.stderr)
            conn.execute("INSERT INTO meta (ts, text) VALUES (?, ?)", (_now_iso(), msg))
            continue
        else:
            conn.execute("RELEASE legacy_run")


# ---------------------------------------------------------------------------
# Row <-> dataclass conversion
# ---------------------------------------------------------------------------


def _row_to_run(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        run_id=row["run_id"], goal=row["goal"], engine=row["engine"],
        status=RunStatus(row["status"]), created_at=row["created_at"], closed_at=row["closed_at"],
        base_branch=row["base_branch"], spawn_count=row["spawn_count"],
        legacy=bool(row["legacy"]), repo=row["repo"],
        wall_clock_extra_sec=float(row["wall_clock_extra_sec"] or 0.0),
        orchestrator_pid=row["orchestrator_pid"] if "orchestrator_pid" in row.keys() else None,
        orchestrator_pid_started=(
            row["orchestrator_pid_started"] if "orchestrator_pid_started" in row.keys() else None
        ),
    )


def _run_to_row_values(r: RunRecord) -> dict:
    return {
        "goal": r.goal, "engine": r.engine, "status": r.status.value, "created_at": r.created_at,
        "closed_at": r.closed_at, "base_branch": r.base_branch, "spawn_count": r.spawn_count,
        "legacy": int(r.legacy), "repo": r.repo, "wall_clock_extra_sec": float(r.wall_clock_extra_sec),
    }


def _row_to_task(row: sqlite3.Row) -> TaskRecord:
    close_cols = (
        "close_intent_branch", "close_intent_tip_sha", "close_intent_base_ref", "close_intent_base_sha",
    )
    close_intent = None
    if any(row[c] is not None for c in close_cols):
        close_intent = CloseIntent(
            branch=row["close_intent_branch"], tip_sha=row["close_intent_tip_sha"],
            base_ref=row["close_intent_base_ref"], base_sha=row["close_intent_base_sha"],
        )
    return TaskRecord(
        id=row["id"], title=row["title"], description=row["description"],
        status=TaskStatus(row["status"]), depends_on=json.loads(row["depends_on"]),
        touches=json.loads(row["touches"]), worker_id=row["worker_id"], engine=row["engine"],
        branch=row["branch"], worktree_path=row["worktree_path"], created_at=row["created_at"],
        claimed_at=row["claimed_at"], closed_at=row["closed_at"], outcome=row["outcome"],
        attempts=row["attempts"], assignee=row["assignee"], amendments=json.loads(row["amendments"]),
        retry_of=row["retry_of"], close_intent=close_intent,
    )


def _task_to_row_values(t: TaskRecord) -> dict:
    ci = t.close_intent
    return {
        "title": t.title, "description": t.description, "status": t.status.value,
        "depends_on": json.dumps(t.depends_on), "touches": json.dumps(t.touches),
        "worker_id": t.worker_id, "engine": t.engine, "branch": t.branch,
        "worktree_path": t.worktree_path, "created_at": t.created_at, "claimed_at": t.claimed_at,
        "closed_at": t.closed_at, "outcome": t.outcome, "attempts": t.attempts,
        "assignee": t.assignee, "amendments": json.dumps(t.amendments), "retry_of": t.retry_of,
        "close_intent_branch": ci.branch if ci else None,
        "close_intent_tip_sha": ci.tip_sha if ci else None,
        "close_intent_base_ref": ci.base_ref if ci else None,
        "close_intent_base_sha": ci.base_sha if ci else None,
    }


def _row_to_worker(row: sqlite3.Row) -> WorkerRecord:
    return WorkerRecord(
        worker_id=row["worker_id"], name=row["name"], role=row["role"],
        task_ids=json.loads(row["task_ids"]), branch=row["branch"],
        worktree_path=row["worktree_path"], engine=row["engine"], state=WorkerState(row["state"]),
        stop_requested=bool(row["stop_requested"]), current_query=row["current_query"],
        started_at=row["started_at"], tokens=row["tokens"], token_percent=row["token_percent"],
        last_tool=row["last_tool"], turns=row["turns"],
        brief=row["brief"], stop_source=row["stop_source"], stop_reason=row["stop_reason"],
        pid=row["pid"], pid_started=row["pid_started"], resume_mark=row["resume_mark"],
        result_approved_at=row["result_approved_at"],
    )


def _worker_to_row_values(w: WorkerRecord) -> dict:
    return {
        "name": w.name, "role": w.role, "task_ids": json.dumps(w.task_ids), "branch": w.branch,
        "worktree_path": w.worktree_path, "engine": w.engine, "state": w.state.value,
        "stop_requested": int(w.stop_requested), "current_query": w.current_query,
        "started_at": w.started_at, "tokens": w.tokens, "token_percent": w.token_percent,
        "last_tool": w.last_tool, "turns": w.turns,
        "brief": w.brief, "stop_source": w.stop_source, "stop_reason": w.stop_reason,
        "pid": w.pid, "pid_started": w.pid_started, "resume_mark": w.resume_mark,
        "result_approved_at": w.result_approved_at,
    }


# The worker columns every insert/update writes, in one order (#038 O4b R1: the v3 columns joined
# the list; building both statements from it keeps them from drifting apart).
_WORKER_COLUMNS = (
    "name", "role", "task_ids", "branch", "worktree_path", "engine", "state", "stop_requested",
    "current_query", "started_at", "tokens", "token_percent", "last_tool", "turns",
    "brief", "stop_source", "stop_reason", "pid", "pid_started", "resume_mark",
    # #038 O5a (schema v4).
    "result_approved_at",
)
# The version-1 worker columns (the legacy import writes these; see _insert_legacy_worker_row).
_WORKER_COLUMNS_V1 = _WORKER_COLUMNS[:14]


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    return EventRecord(
        seq=row["seq"], ts=row["ts"], category=row["category"], text=row["text"],
        task_id=row["task_id"], worker_id=row["worker_id"],
    )


def _row_to_message(row: sqlite3.Row) -> ChatMessageRecord:
    return ChatMessageRecord(
        message_id=row["message_id"], seq=row["seq"], sender=row["sender"], text=row["text"],
        ts=row["ts"], role=row["role"], task_id=row["task_id"], channel=row["channel"],
    )


def _row_to_approval(row: sqlite3.Row) -> ApprovalRecord:
    return ApprovalRecord(
        approval_id=row["approval_id"], command=row["command"], description=row["description"],
        requester=row["requester"], task_id=row["task_id"], status=ApprovalStatus(row["status"]),
        scope=row["scope"], created_at=row["created_at"], resolved_at=row["resolved_at"],
    )


def _row_to_mail(row: sqlite3.Row) -> MailRecord:
    return MailRecord(
        id=row["id"], from_=row["from_"], to=row["to_"], kind=row["kind"], filed_at=row["filed_at"],
        body=row["body"], in_reply_to=row["in_reply_to"], hops=row["hops"],
        delivered_at=row["delivered_at"], read_at=row["read_at"], channel=row["channel"],
    )


def _row_to_notification(row: sqlite3.Row) -> NotificationRecord:
    return NotificationRecord(
        id=row["id"], text=row["text"], urgency=row["urgency"], created_at=row["created_at"],
        read_at=row["read_at"], channel=row["channel"],
    )


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def _max_legacy_run_number(runs_root: str | Path | None) -> int | None:
    """#038 O1 S3 (S1): "Allocate new run ids as the highest numeric id + 1, counting legacy
    folder names on disk too, so ids only go up." A legacy run folder whose own record was
    skipped (a bad run.json -- see _import_legacy_runs()) never got a row in `runs`, but its
    number on disk is still "used" in the sense that a human may go looking for it there, or fix
    it and re-copy it in later -- open_run() should not hand a fresh run that same number."""
    root = Path(runs_root) if runs_root is not None else default_runs_root()
    legacy_dir = root / "runs"
    if not legacy_dir.is_dir():
        return None
    best = None
    for entry in legacy_dir.iterdir():
        if entry.is_dir() and _RUN_ID_RE.fullmatch(entry.name):
            n = int(entry.name.rsplit("-", 1)[1])
            if best is None or n > best:
                best = n
    return best


def open_run(
    goal: str,
    engine: str = "claude",
    *,
    base_branch: str | None = None,
    repo: str | Path | None = None,
    runs_root: str | Path | None = None,
) -> RunRecord:
    """Allocate a run_id (never caller-chosen) and create the run row. Note: `_write_txn`'s
    `__enter__` triggers `_get_connection()` -> `_ensure_schema()` -> the legacy import (below)
    the very first time this runs_root's database is opened, before the `MAX(...)` below runs --
    so a fresh database's id allocation already accounts for any imported legacy runs.

    `base_branch` (#038 O3, plan Q8): the branch checked out in the primary tree when the run
    starts (`worktree.current_branch()`), which every provision, sync and close of this run uses.
    Optional so existing callers keep working; a close on a run without one is refused (O3 C2).
    The ledger never runs git: the caller reads the branch and passes it in.

    `repo` (#038 O4a): the target repository's root, which every provision and close of this run
    uses. Optional for the same reason; a run without both `repo` and `base_branch` can't spawn."""
    if base_branch is not None and (not isinstance(base_branch, str) or not base_branch.strip()):
        raise LedgerError(f"base_branch must be a non-empty branch name or None, got {base_branch!r}")
    if repo is not None:
        if not isinstance(repo, (str, Path)) or not str(repo).strip():
            raise LedgerError(f"repo must be a non-empty path or None, got {repo!r}")
        repo = str(repo)
    with _write_txn(runs_root) as conn:
        # MAX(...)+1, not COUNT(*)+1 (#038 O1 S3 S1): a legacy import's ids keep their own,
        # possibly non-contiguous, original numbers, and a run whose import was skipped entirely
        # never got a row at all -- COUNT(*)+1 could then reuse (collide with, or worse, silently
        # shadow) a number a legacy run already owns, on disk if not in `runs`. MAX(...) of both
        # the table and the legacy folder names, +1, only ever goes up; the while-loop below is
        # belt-and-suspenders against any id it still somehow missed.
        row = conn.execute(
            "SELECT MAX(CAST(SUBSTR(run_id, INSTR(run_id, '-') + 1) AS INTEGER)) FROM runs"
        ).fetchone()
        n = (row[0] or 0) + 1
        legacy_max = _max_legacy_run_number(runs_root)
        if legacy_max is not None and legacy_max >= n:
            n = legacy_max + 1
        while conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (f"run-{n:04d}",)).fetchone():
            n += 1
        run_id = f"run-{n:04d}"
        record = RunRecord(
            run_id=run_id, goal=goal, engine=engine, status=RunStatus.ACTIVE, created_at=_now_iso(),
            base_branch=base_branch, repo=repo,
        )
        values = _run_to_row_values(record)
        conn.execute(
            "INSERT INTO runs (run_id, goal, engine, status, created_at, closed_at, base_branch, "
            "spawn_count, legacy, repo, wall_clock_extra_sec) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, values["goal"], values["engine"], values["status"], values["created_at"],
             values["closed_at"], values["base_branch"], values["spawn_count"], values["legacy"],
             values["repo"], values["wall_clock_extra_sec"]),
        )
        return record


@_read_only
def get_run(run_id: str, *, runs_root: str | Path | None = None, _conn_=None) -> RunRecord:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise LedgerError(f"unknown run {run_id!r}")
    return _row_to_run(row)


@_read_only
def list_runs(
    *, include_legacy: bool = False, runs_root: str | Path | None = None, _conn_=None
) -> list[RunRecord]:
    """#038 O1 S3 nit, for O4b's resume: every run, oldest first -- legacy-imported runs excluded
    by default (they predate SQLite and resume has nothing to reattach to; legacy=True is exactly
    the flag O1 S2 added for this). `_conn_`: inside a caller's read transaction (#038 O7,
    live_runs)."""
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    query = "SELECT * FROM runs"
    if not include_legacy:
        query += " WHERE legacy = 0"
    query += " ORDER BY " + _NUMERIC_SUFFIX_ORDER.format(col="run_id")
    rows = conn.execute(query).fetchall()
    return [_row_to_run(r) for r in rows]


# #038 O1 S3 (S4): update_run()'s whole writable surface -- a planner-style edit to the run's own
# goal or the base branch it was started from. Everything else about a run moves elsewhere:
# `status` through transition(), `spawn_count` only through transaction()'s (run) field op (the
# spawn compare-and-set, plan §2), `legacy` never (decided once, at import, and never again), and
# the identity field `run_id` is never settable at all.
_RUN_PLANNER_FIELDS = frozenset({"goal", "base_branch"})


def update_run(run_id: str, *, runs_root: str | Path | None = None, **fields) -> RunRecord:
    """A generic field-level writer, restricted to _RUN_PLANNER_FIELDS (#038 O1 S3 review S4: the
    previous version silently accepted *any* field name, including `spawn_count`/`legacy`/other
    RunRecord attributes that have no business moving through a free-form writer). Refuses a
    terminal run outright, the same as update_task() does for a terminal task (hard invariant 8) --
    a done/failed/cancelled run's goal and base branch are history, not something to keep editing."""
    _validate_run_id(run_id)
    bad = set(fields) - _RUN_PLANNER_FIELDS
    if bad:
        raise LedgerError(
            f"update_run() cannot set {sorted(bad)}; only {sorted(_RUN_PLANNER_FIELDS)} move "
            "through update_run() -- status moves through transition(), spawn_count only through "
            "transaction()'s spawn compare-and-set, and legacy never"
        )
    with _write_txn(runs_root) as conn:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise LedgerError(f"unknown run {run_id!r}")
        record = _row_to_run(row)
        if record.status in TERMINAL_RUN_STATUSES:
            raise LedgerError(
                f"run {run_id} is terminal ({record.status.value}); update_run() refuses to "
                "touch it"
            )
        if record.legacy:
            # S6 (#038 O2 fix step F): a legacy-imported run predates SQLite and has nothing live
            # to write against -- the same reasoning _check_run_active() already applies to every
            # task-creating path.
            raise LedgerError(f"run {run_id} is a legacy (imported) run; writes are refused")
        updated = dataclasses.replace(record, **fields)
        _update_run_row(conn, run_id, updated)
        return updated


# ---------------------------------------------------------------------------
# transaction() / transition() -- the one legal way any status/state moves (plan §2 "State
# ownership"). Each op is validated and applied directly against the open write transaction; a
# raised exception anywhere rolls the whole `BEGIN IMMEDIATE` back via _WriteTxn.__exit__, so
# there is no separate before/after-image journal to maintain (module docstring).
# ---------------------------------------------------------------------------

# Nit (kept from the JSON version, O1 fix step F1): a record's own identity field is never
# settable through a generic **fields path. Scoped per kind: TaskRecord also carries `worker_id`
# as an ordinary foreign-key field (claim_task's/spawn's assignment), so refusing it there would
# break that legitimate write -- only a kind's *own* identity attribute is refused for that
# kind's ops.
_KIND_IDENTITY_FIELD = {"task": "id", "worker": "worker_id", "run": "run_id"}


def _refuse_identity_keys(kind: str, fields: dict, caller: str) -> None:
    bad = {_KIND_IDENTITY_FIELD[kind]} & set(fields) if kind in _KIND_IDENTITY_FIELD else set()
    if bad:
        raise LedgerError(f"{caller} cannot set identity field(s) {sorted(bad)}")


def _apply_fields(ctor, *args, **kwargs):
    """#038 O1 S3 (S4): "Unknown fields raise LedgerError, in update_run() and in transaction()
    field ops alike." transaction()'s field ops (unlike update_run()/update_task(), which
    pre-filter against their own whitelist) pass a caller's `fields` dict straight to
    dataclasses.replace()/a record constructor -- a typo'd field name would otherwise raise a raw
    TypeError ("unexpected keyword argument"), the one place left in this module where that could
    still escape (module docstring: "never a raw sqlite3.Error [or other stdlib error] escapes
    this module")."""
    try:
        return ctor(*args, **kwargs)
    except TypeError as e:
        raise LedgerError(f"invalid field(s) in transaction() op: {e}") from e


def _checked_resume_mark(worker: WorkerRecord, given: bool) -> WorkerRecord:
    """#038 O4b (step R3): `resume_mark` is resume's bookkeeping on an INTERRUPTED worker. It is
    one of RESUME_MARKS or None, only an INTERRUPTED worker carries one, and any move to another
    state (INTERRUPTED -> WORKING, a terminal state, ...) clears it. `given`: the op set it
    explicitly -- a mark on a worker that won't be INTERRUPTED is refused rather than dropped."""
    mark = worker.resume_mark
    if mark is not None and mark not in RESUME_MARKS:
        raise LedgerError(f"resume_mark must be None or one of {sorted(RESUME_MARKS)}, got {mark!r}")
    if mark is not None and worker.state != WorkerState.INTERRUPTED:
        if given:
            raise LedgerError(
                f"worker {worker.worker_id} would be {worker.state.value}: only an interrupted worker "
                f"carries a resume_mark (got {mark!r})"
            )
        return dataclasses.replace(worker, resume_mark=None)
    return worker


def _resolve_fields(fields: dict, record) -> dict:
    """A field's value may be a callable(record) -> value, resolved here against the record's own
    pre-write state -- e.g. `lambda r: r.spawn_count + 1` -- so a computed update stays race-free
    without a separate read outside the transaction."""
    return {k: (v(record) if callable(v) else v) for k, v in fields.items()}


def _fetch_task(conn, run_id, task_id):
    row = conn.execute("SELECT * FROM tasks WHERE run_id = ? AND id = ?", (run_id, task_id)).fetchone()
    return _row_to_task(row) if row is not None else None


def _fetch_worker(conn, run_id, worker_id):
    row = conn.execute(
        "SELECT * FROM workers WHERE run_id = ? AND worker_id = ?", (run_id, worker_id)
    ).fetchone()
    return _row_to_worker(row) if row is not None else None


def _fetch_run_by_id(conn, run_id, _ignored_id):
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return _row_to_run(row) if row is not None else None


def _update_task_row(conn, run_id, record: TaskRecord) -> None:
    values = _task_to_row_values(record)
    conn.execute(
        "UPDATE tasks SET title=?, description=?, status=?, depends_on=?, touches=?, worker_id=?, "
        "engine=?, branch=?, worktree_path=?, created_at=?, claimed_at=?, closed_at=?, outcome=?, "
        "attempts=?, assignee=?, amendments=?, retry_of=?, close_intent_branch=?, "
        "close_intent_tip_sha=?, close_intent_base_ref=?, close_intent_base_sha=? "
        "WHERE run_id=? AND id=?",
        (
            values["title"], values["description"], values["status"], values["depends_on"],
            values["touches"], values["worker_id"], values["engine"], values["branch"],
            values["worktree_path"], values["created_at"], values["claimed_at"],
            values["closed_at"], values["outcome"], values["attempts"], values["assignee"],
            values["amendments"], values["retry_of"], values["close_intent_branch"],
            values["close_intent_tip_sha"], values["close_intent_base_ref"],
            values["close_intent_base_sha"], run_id, record.id,
        ),
    )


def _insert_task_row(conn, run_id, record: TaskRecord) -> None:
    values = _task_to_row_values(record)
    conn.execute(
        "INSERT INTO tasks (run_id, id, title, description, status, depends_on, touches, "
        "worker_id, engine, branch, worktree_path, created_at, claimed_at, closed_at, outcome, "
        "attempts, assignee, amendments, retry_of, close_intent_branch, close_intent_tip_sha, "
        "close_intent_base_ref, close_intent_base_sha) VALUES "
        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, record.id, values["title"], values["description"], values["status"],
            values["depends_on"], values["touches"], values["worker_id"], values["engine"],
            values["branch"], values["worktree_path"], values["created_at"], values["claimed_at"],
            values["closed_at"], values["outcome"], values["attempts"], values["assignee"],
            values["amendments"], values["retry_of"], values["close_intent_branch"],
            values["close_intent_tip_sha"], values["close_intent_base_ref"],
            values["close_intent_base_sha"],
        ),
    )


def _update_worker_row(conn, run_id, record: WorkerRecord) -> None:
    values = _worker_to_row_values(record)
    assignments = ", ".join(f"{c}=?" for c in _WORKER_COLUMNS)
    conn.execute(
        f"UPDATE workers SET {assignments} WHERE run_id=? AND worker_id=?",
        tuple(values[c] for c in _WORKER_COLUMNS) + (run_id, record.worker_id),
    )


def _insert_worker_row(conn, run_id, record: WorkerRecord) -> None:
    values = _worker_to_row_values(record)
    columns = ("run_id", "worker_id") + _WORKER_COLUMNS
    conn.execute(
        f"INSERT INTO workers ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        (run_id, record.worker_id) + tuple(values[c] for c in _WORKER_COLUMNS),
    )


def _update_run_row(conn, run_id, record: RunRecord) -> None:
    # #038 O1 S3 (S4 nit): `legacy` was computed by _run_to_row_values() but never actually in
    # this statement's SET list, so any write path that ran a RunRecord with a changed `legacy`
    # value through here (dataclasses.replace(..., legacy=...) followed by this call) returned an
    # in-memory record reflecting the new value while silently never persisting it to disk.
    values = _run_to_row_values(record)
    conn.execute(
        "UPDATE runs SET goal=?, engine=?, status=?, created_at=?, closed_at=?, base_branch=?, "
        "spawn_count=?, legacy=?, repo=?, wall_clock_extra_sec=? WHERE run_id=?",
        (values["goal"], values["engine"], values["status"], values["created_at"],
         values["closed_at"], values["base_branch"], values["spawn_count"], values["legacy"],
         values["repo"], values["wall_clock_extra_sec"], run_id),
    )


_KIND_SPECS = {
    "task": {
        "fetch": _fetch_task, "update": _update_task_row, "insert": None,
        "status_attr": "status", "identity_attr": "id",
        "transitions": TASK_TRANSITIONS, "terminal": TERMINAL_TASK_STATUSES,
    },
    "worker": {
        "fetch": _fetch_worker, "update": _update_worker_row, "insert": _insert_worker_row,
        "status_attr": "state", "identity_attr": "worker_id",
        "transitions": WORKER_TRANSITIONS, "terminal": TERMINAL_WORKER_STATES,
    },
    "run": {
        "fetch": _fetch_run_by_id, "update": _update_run_row, "insert": None,
        "status_attr": "status", "identity_attr": "run_id",
        "transitions": RUN_TRANSITIONS, "terminal": TERMINAL_RUN_STATUSES,
    },
}


def _apply_op(conn: sqlite3.Connection, run_id: str, op: dict, source: TransitionSource) -> list:
    """Validates and applies one transaction() op against the open write transaction, returning
    the updated record(s). Raises IllegalTransition/LedgerError, leaving the caller's rollback (on
    the way out of the `with _write_txn()` block) to undo anything this op already wrote."""
    kind = op.get("kind")
    spec = _KIND_SPECS.get(kind)
    if spec is None:
        raise LedgerError(f"unknown transaction kind {kind!r}")

    ids = op.get("ids")
    ids = [ids] if isinstance(ids, str) else list(ids or [])
    if not ids:
        raise LedgerError("transaction() op requires at least one id")
    if kind == "run" and ids != [run_id]:
        raise LedgerError("transaction() kind='run' takes ids=[run_id]")

    fields = dict(op.get("fields") or {})
    _refuse_identity_keys(kind, fields, "transaction()")
    if spec["status_attr"] in fields:
        raise LedgerError(f"transaction() fields cannot include {spec['status_attr']!r}; pass `to` instead")
    stop_fields = sorted({"stop_requested", "stop_source", "stop_reason"} & set(fields))
    if kind == "worker" and stop_fields:
        # N6: stop_requested can be set only through request_stop() -- a transaction op can't
        # clear it (or set it), even as an ordinary field update. #038 O4b: nor its persisted
        # source and reason, which request_stop() writes with it.
        raise LedgerError(
            f"transaction() cannot set {', '.join(stop_fields)}; use request_stop() instead"
        )
    if kind == "worker" and "result_approved_at" in fields:
        # #038 O5a (decision 11): the approval is written only by approve_result_checked() and
        # cleared only by file_redirect(); every state move leaves it as it is.
        raise LedgerError(
            "transaction() cannot set result_approved_at; use approve_result_checked() or "
            "file_redirect() instead"
        )

    has_to = op.get("to") is not None
    to = op.get("to")
    has_expect = "expect" in op
    expect = op.get("expect")

    if has_to:
        allowed = spec["transitions"].get((expect if has_expect else None, to))
        if not allowed or source not in allowed:
            raise IllegalTransition(
                f"{kind} {_fmt_status(expect)} -> {_fmt_status(to)} via {_fmt_status(source)} "
                f"is not a legal transition (plan §2 {kind.capitalize()} table)"
            )
        if expect is None:
            if spec["insert"] is None:
                raise LedgerError(
                    f"transaction() does not create a {kind}; see {kind} creation's own function"
                )
            if kind == "worker":
                for i in ids:
                    _validate_worker_id_for_run(run_id, i)
            for i in ids:
                if spec["fetch"](conn, run_id, i) is not None:
                    raise IllegalTransition(f"{kind} {i!r} already exists; expected no record (creation)")
            updated = []
            for i in ids:
                record = _checked_resume_mark(
                    _apply_fields(WorkerRecord, worker_id=i, state=to, **fields), "resume_mark" in fields,
                )
                spec["insert"](conn, run_id, record)
                updated.append(record)
        else:
            current_records = []
            for i in ids:
                record = spec["fetch"](conn, run_id, i)
                if record is None:
                    raise IllegalTransition(f"unknown {kind} {i!r} in {run_id!r}")
                current = getattr(record, spec["status_attr"])
                if current != expect:
                    raise IllegalTransition(
                        f"{kind} {i} is {_fmt_status(current)}, not {_fmt_status(expect)}; "
                        "stale compare-and-set"
                    )
                current_records.append(record)
            updated = []
            for record in current_records:
                new_record = _apply_fields(
                    dataclasses.replace,
                    record, **{spec["status_attr"]: to}, **_resolve_fields(fields, record)
                )
                if kind == "worker":
                    new_record = _checked_resume_mark(new_record, "resume_mark" in fields)
                spec["update"](conn, run_id, new_record)
                updated.append(new_record)
    else:
        current_records = []
        for i in ids:
            record = spec["fetch"](conn, run_id, i)
            if record is None:
                raise IllegalTransition(f"unknown {kind} {i!r} in {run_id!r}")
            current = getattr(record, spec["status_attr"])
            if has_expect and current != expect:
                raise IllegalTransition(
                    f"{kind} {i} is {_fmt_status(current)}, not {_fmt_status(expect)}; "
                    "stale compare-and-set"
                )
            if current in spec["terminal"]:
                # N6: a field-only op on a terminal record is refused, whether or not `expect`
                # was supplied.
                raise LedgerError(
                    f"{kind} {i} is terminal ({_fmt_status(current)}); transaction() field-only "
                    "ops are refused"
                )
            current_records.append(record)
        updated = []
        for record in current_records:
            new_record = _apply_fields(dataclasses.replace, record, **_resolve_fields(fields, record))
            if kind == "worker":
                new_record = _checked_resume_mark(new_record, "resume_mark" in fields)
            spec["update"](conn, run_id, new_record)
            updated.append(new_record)

    if has_to:
        for record in updated:
            ident = getattr(record, spec["identity_attr"])
            text = f"{kind} {ident}: {_fmt_status(expect)} -> {_fmt_status(to)} ({_fmt_status(source)})"
            _insert_event(
                conn, run_id, "status", text,
                task_id=ident if kind == "task" else None,
                worker_id=ident if kind == "worker" else None,
            )
            _insert_message(conn, run_id, "system", text, channel="status")
    return updated


def transaction(
    run_id: str,
    ops: list[dict],
    *,
    source: TransitionSource,
    runs_root: str | Path | None = None,
    events: list[dict] | None = None,
) -> list:
    """Plan §4 Component A: one all-or-nothing step, applying several compare-and-set transitions
    and field updates across record kinds (run, task, worker) -- e.g. the spawn flow's
    run-ACTIVE-check + spawn_count +1 + tasks PENDING -> IN_PROGRESS + worker creation, or close
    step 4's tasks + worker -> CLOSING, together, in one `BEGIN IMMEDIATE` SQLite transaction: a
    bad op anywhere leaves every record, from every op, untouched (the transaction is never
    committed; see _WriteTxn).

    `ops`: a list of `{"kind", "ids", "expect"?, "to"?, "fields"?}` dicts -- see _apply_op()'s
    body for what `to`/`expect`/`fields` mean. Returns every op's updated records, concatenated in
    order. Raises IllegalTransition/LedgerError, with nothing written, if any op is invalid.

    Review N7: two ops in the same call naming the same (kind, id) are refused outright, before
    either runs -- applying them in sequence within one transaction would silently let the second
    overwrite the first's `expect`/CAS guarantee.

    S6 (#038 O2 fix step F): deliberately does *not* call _check_run_active() -- unlike
    open_task(s)/file_mail/notify/request_approval/update_task/update_task_and_notify/claim_task/
    cancel_task, which all refuse a non-ACTIVE or legacy run. transaction()/transition() are the
    machinery close step 4, stop_worker and stop_run themselves are built from, and all three run
    *after* a run has already left ACTIVE (a stop sets the run CANCELLED/FAILED and then still
    needs to cancel/close out its live tasks and workers; a close still in flight when the run
    ends needs to finish tearing down). Refusing here would make teardown itself impossible right
    when it's needed. The same reasoning is why append_event()/append_message()/mark_delivered()/
    mark_read()/resolve_approval()/request_stop()/update_worker_telemetry() are left open too.

    `events` (#038 O3 C2): extra event rows, each `{"category", "text", "task_id"?,
    "worker_id"?}`, written in the same transaction as the ops, after them -- e.g. the close's
    intent record and its merge SHA, which must commit together with the fields and statuses they
    describe, or not at all.
    """
    if not ops:
        raise LedgerError("transaction() requires at least one op")
    _validate_run_id(run_id)
    extra_events = _checked_extra_events(events, "transaction()")
    _check_distinct_ops(ops, "transaction()")

    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        all_updated = [_apply_op(conn, run_id, op, source) for op in ops]
        for ev in extra_events:
            _insert_event(
                conn, run_id, ev["category"], ev["text"],
                task_id=ev.get("task_id"), worker_id=ev.get("worker_id"),
            )
        return [u for group in all_updated for u in group]


def _checked_extra_events(events, caller: str) -> list[dict]:
    extra_events = list(events or [])
    for ev in extra_events:
        if not isinstance(ev, dict) or not {"category", "text"} <= set(ev) or not set(ev) <= _EVENT_KEYS:
            raise LedgerError(
                f"{caller} events take {sorted(_EVENT_KEYS)} (category and text required), got {ev!r}"
            )
    return extra_events


def _check_distinct_ops(ops: list[dict], caller: str) -> None:
    """Review N7: two ops naming the same (kind, id) in one call are refused outright."""
    seen: set[tuple[str, str]] = set()
    for op in ops:
        kind = op.get("kind")
        ids = op.get("ids")
        ids = [ids] if isinstance(ids, str) else list(ids or [])
        for i in ids:
            key = (kind, i)
            if key in seen:
                raise LedgerError(f"{caller} has two ops on the same {kind} {i!r} in one call")
            seen.add(key)


def transaction_steps(
    run_id: str,
    steps: list[dict],
    *,
    runs_root: str | Path | None = None,
    events: list[dict] | None = None,
) -> list:
    """#038 O4b (decision 3): several transaction() calls, each with its own source, committed as
    **one** write transaction -- for a flow whose one step crosses two edges of the plan §2 tables
    with different sources, e.g. resume's revert of a close that never merged: the tasks CLOSING
    -> IN_PROGRESS (process) and the worker CLOSING -> WORKING (tool) then WORKING -> INTERRUPTED
    (process), so no crash can leave the worker WORKING in between.

    `steps`: a list of `{"source": TransitionSource, "ops": [...]}`, applied in order; each step's
    ops are exactly transaction()'s (each op validated against the tables for that step's source,
    and two ops on the same record within one step refused, as in transaction()). A later step may
    move a record an earlier step moved: its compare-and-set is checked against the state the
    earlier step left. All or nothing: a bad op anywhere writes nothing. `events` are written
    after every step. Returns every step's updated records, concatenated in order."""
    if not steps:
        raise LedgerError("transaction_steps() requires at least one step")
    _validate_run_id(run_id)
    extra_events = _checked_extra_events(events, "transaction_steps()")
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("source"), TransitionSource) or not step.get("ops"):
            raise LedgerError(f"transaction_steps() steps take a TransitionSource `source` and `ops`, got {step!r}")
        _check_distinct_ops(step["ops"], "transaction_steps() step")

    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        all_updated = [
            _apply_op(conn, run_id, op, step["source"]) for step in steps for op in step["ops"]
        ]
        for ev in extra_events:
            _insert_event(
                conn, run_id, ev["category"], ev["text"],
                task_id=ev.get("task_id"), worker_id=ev.get("worker_id"),
            )
        return [u for group in all_updated for u in group]


_EVENT_KEYS = frozenset({"category", "text", "task_id", "worker_id"})


def transition(
    run_id: str,
    kind: str,
    ids: str | list[str],
    *,
    expect,
    to,
    source: TransitionSource,
    runs_root: str | Path | None = None,
    **fields,
) -> list:
    """The one legal way a task's status, a worker's state, or a run's status moves (plan §2). A
    single-op call of transaction(): see transaction()/_apply_op() for the compare-and-set
    contract this enforces -- every record named by `ids` must currently be at `expect` (or, for
    a worker, `expect=None` to create it fresh in `to`), and (expect, to) must be a legal edge for
    `source` in that kind's plan §2 table, all-or-nothing, or nothing is written and
    IllegalTransition is raised.
    """
    return transaction(
        run_id, [{"kind": kind, "ids": ids, "expect": expect, "to": to, "fields": fields}],
        source=source, runs_root=runs_root,
    )


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


def _validate_retry_target(conn: sqlite3.Connection, run_id: str, retry_of: str) -> None:
    """open_tasks()'s retry_of validation (#038 O2, plan §4 Component B "Ledger carry-overs":
    "open_task accepts retry_of atomically ... validating that the target exists in the same run
    and is FAILED or CANCELLED"). planner.retry_task() is the one caller.

    Fix step F (S4): also refuses unless `retry_of` is its own retry chain's *latest* attempt --
    "latest" means the highest numeric id, explicit, never row/list order. Without this, the same
    FAILED task could be retried twice while the first retry was still live (PENDING/IN_PROGRESS),
    giving it two simultaneous attempts racing to satisfy the same dependents. Since this check
    itself is what keeps a chain singly-linked going forward (at most one retry ever points at any
    given id), "does anything already have retry_of == this id" and "is this id the chain's latest
    attempt" are the same question once the check is always enforced here."""
    record = _fetch_task(conn, run_id, retry_of)
    if record is None:
        raise LedgerError(f"retry_of target {retry_of!r} does not exist in {run_id!r}")
    if record.status not in (TaskStatus.FAILED, TaskStatus.CANCELLED):
        raise LedgerError(
            f"retry_of target {retry_of} is {record.status.value}; a retry is only legal from "
            "a FAILED or CANCELLED task"
        )
    later = conn.execute(
        "SELECT id FROM tasks WHERE run_id = ? AND retry_of = ? "
        "ORDER BY CAST(SUBSTR(id, 6) AS INTEGER) DESC LIMIT 1",
        (run_id, retry_of),
    ).fetchone()
    if later is not None:
        raise LedgerError(
            f"task {retry_of} already has a later attempt ({later['id']}); retry_task() only "
            "retries a chain's latest attempt, never an earlier one still in that chain"
        )


# N1 (#038 O2 fix step F): fullmatch (not match) with an explicit [0-9] class (not \d, which also
# matches non-ASCII digits) -- `.match()` with a trailing "$" lets "@0\n" through ("$" matches just
# before a trailing newline even outside MULTILINE mode); fullmatch requires the whole string,
# including that newline, to be consumed.
_BATCH_BACKREF_RE = re.compile(r"@([0-9]+)")


def open_tasks(
    run_id: str,
    entries: list[dict],
    *,
    request_id: str | None = None,
    request_kind: str | None = None,
    request_result=None,
    runs_root: str | Path | None = None,
) -> list[TaskRecord]:
    """Creates every task in `entries` inside one write transaction (module docstring: "every
    public write is one transaction") -- #038 O2 (plan §4 Component B): planner.add_tasks()
    writes a whole validated batch this way, so only a live id collision or a concurrent run
    status change (not a validation failure, already ruled out by the caller) could ever leave a
    partial batch written. Refused (LedgerError, nothing written) on an unknown, non-ACTIVE or
    legacy run -- same guard as open_task() always had implicitly via this function.

    Each entry is a dict: `title` (required), `description`, `touches` -- ordinary open_task()
    fields -- plus:
      - `depends_on`: each item is either an existing task id already in this run, or the string
        "@<i>" naming the i-th *earlier* entry in this same `entries` list (0-based), resolved to
        that entry's freshly allocated id once it exists. `i` must be less than the current
        entry's own index. Ids are allocated one at a time, in list order (the same MAX(...)+1
        allocator open_task() always used), so there is no way to know a later entry's id before
        it is created -- "@<i>" is the wire format that lets a batch's internal edges reference
        each other without a separate id-allocation pass. planner.add_tasks() is what builds
        `entries` in topological order and performs this remapping; it is the only caller that
        ever passes a "@<i>" value.
      - `retry_of`: validated by _validate_retry_target() -- the target must exist in this run
        and be FAILED or CANCELLED.
      - `label`: optional, used only to build the one 'plan' event this call logs (never stored
        on the record) -- planner.add_tasks() passes its batch's local label per task. Omitted
        (as open_task()'s single-entry delegate below always does), no event is logged: an
        ad hoc single open_task() call keeps logging nothing, exactly as before this function
        existed.
      - `amendments`: optional, a list[str] written on the new record at creation (#038 O2 fix
        step F, S5) -- planner.retry_task() uses this so a retry's rationale note lands in the
        *same* transaction as the retry itself, instead of a second update_task() call after the
        fact (which would make "create the retry, then record its note" two separate write
        transactions, one of which could commit without the other).

    N2 (#038 O2 fix step F): a `depends_on` entry that isn't a "@<i>" back-reference must already
    name a task that exists in this run -- open_tasks() is a public ledger function in its own
    right (not just add_tasks()'s implementation detail), so it validates this itself rather than
    trusting every caller to have checked first.

    #038 O5b (decision 10): with a `request_id`, the `requests` row (kind `request_kind`, result
    `request_result(records)` -- a callable, since the result names ids allocated here) is
    written in this same transaction, so the batch and its request id land together or not at
    all. An id already recorded raises RequestSeen and writes nothing: `plan_add` replays it.
    """
    _validate_run_id(run_id)
    _validate_request_args(request_id, request_kind)
    if not entries:
        raise LedgerError("open_tasks() requires at least one entry")
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        _raise_if_seen(conn, run_id, request_id)
        allocated_ids: list[str] = []
        records: list[TaskRecord] = []
        mapping_parts: list[str] = []
        for idx, e in enumerate(entries):
            retry_of = e.get("retry_of")
            if retry_of is not None:
                _validate_retry_target(conn, run_id, retry_of)
            resolved_deps = []
            for d in e.get("depends_on") or []:
                m = _BATCH_BACKREF_RE.fullmatch(d) if isinstance(d, str) else None
                if m:
                    ref_idx = int(m.group(1))
                    if not (0 <= ref_idx < idx):
                        raise LedgerError(
                            f"open_tasks() entry {idx}: back-reference {d!r} must name an "
                            "earlier entry in this same call"
                        )
                    resolved_deps.append(allocated_ids[ref_idx])
                else:
                    if not isinstance(d, str) or _fetch_task(conn, run_id, d) is None:
                        raise LedgerError(f"open_tasks() entry {idx}: unknown dependency {d!r}")
                    resolved_deps.append(d)
            task_id = _next_seq_id(conn, run_id, "tasks", "TASK", 3)
            record = TaskRecord(
                id=task_id, title=e["title"], description=e.get("description", ""),
                status=TaskStatus.PENDING, depends_on=resolved_deps,
                touches=list(e.get("touches") or []), created_at=_now_iso(), retry_of=retry_of,
                amendments=list(e.get("amendments") or []),
            )
            _insert_task_row(conn, run_id, record)
            allocated_ids.append(task_id)
            records.append(record)
            label = e.get("label")
            if label:
                mapping_parts.append(f"{label}->{task_id}")
        if mapping_parts:
            _insert_event(conn, run_id, "plan", "plan: " + ", ".join(mapping_parts))
        _record_in_txn(conn, run_id, request_id, request_kind, request_result, records,
                       default={"added": [r.id for r in records]})
        return records


def open_task(
    run_id: str,
    title: str,
    description: str = "",
    depends_on: list[str] | None = None,
    touches: list[str] | None = None,
    *,
    retry_of: str | None = None,
    runs_root: str | Path | None = None,
) -> TaskRecord:
    """Allocate the next TASK-NNN id and create its record. Never accepts a caller-chosen id. A
    thin single-entry wrapper over open_tasks() (#038 O2); passing `retry_of` links the new task
    back to the FAILED/CANCELLED attempt it replaces (validated by open_tasks(); the one caller is
    planner.retry_task())."""
    return open_tasks(
        run_id,
        [{
            "title": title, "description": description, "depends_on": list(depends_on or []),
            "touches": list(touches or []), "retry_of": retry_of,
        }],
        runs_root=runs_root,
    )[0]


@_read_only
def get_task(
    run_id: str, task_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> TaskRecord:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    row = conn.execute("SELECT * FROM tasks WHERE run_id = ? AND id = ?", (run_id, task_id)).fetchone()
    if row is None:
        raise LedgerError(f"unknown task {task_id!r} in {run_id!r}")
    return _row_to_task(row)


@_read_only
def list_tasks(
    run_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> list[TaskRecord]:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    order = _NUMERIC_SUFFIX_ORDER.format(col="id")
    rows = conn.execute(f"SELECT * FROM tasks WHERE run_id = ? ORDER BY {order}", (run_id,)).fetchall()
    return [_row_to_task(r) for r in rows]


# update_task() is restricted to this whitelist of "planner" fields -- a retry link, an amendment,
# or a plan edit (plan_amend). Every other field on TaskRecord is a lifecycle field (assignee,
# worker_id, close_intent, outcome, closed_at, retry_of) and moves only through
# transaction()/transition(); `status` was already refused, `id` is the identity key (never
# settable at all), and `touches`/`depends_on`/`title`/`description`/`amendments` are the ones a
# planner may still edit directly.
_TASK_PLANNER_FIELDS = frozenset({"title", "description", "depends_on", "touches", "amendments"})


def _validate_str_list(field_name: str, value) -> None:
    """#038 O2 (plan §4 Component B "Ledger carry-overs"): "update_task type checks:
    depends_on/touches must be lists of strings" -- and the same shape for amendments, now that
    each entry is one dated note string (models.py TaskRecord.amendments), not a dict. Rejects a
    tuple (or any other non-list) outright, not just a list with the wrong item type."""
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise LedgerError(f"{field_name} must be a list of strings")


def _update_task_impl(conn: sqlite3.Connection, run_id: str, task_id: str, fields: dict) -> TaskRecord:
    """update_task()'s validated field-write, operating on an already-open write transaction --
    shared with update_task_and_notify() (below) so an amendment's mail lands in the same
    transaction as the task update that triggers it (plan Q11).

    Confirmation-review nits (#038 O1 S2):
    - `depends_on` may change only while the task is still PENDING (plan §4 Component B:
      "amend_task ... depends_on may be rewritten on PENDING tasks"). Once a task is IN_PROGRESS
      or CLOSING, its dependencies already did their job (they gated when it became ready); a
      worker may be mid-flight on it, so silently changing what it depended on would be confusing
      at best and could resurrect a task ready_tasks() already judged ready.
    - `amendments` is append-only: the new list must extend the task's current list (same prefix),
      never shorten or rewrite it -- an amendment already delivered to a worker's brief must not
      be able to quietly disappear.
    """
    record = _fetch_task(conn, run_id, task_id)
    if record is None:
        raise LedgerError(f"unknown task {task_id!r} in {run_id!r}")
    if record.status in TERMINAL_TASK_STATUSES:
        raise LedgerError(
            f"task {task_id} is terminal ({record.status.value}); its outcome is kept forever "
            "(hard invariant 8) -- update_task() refuses to touch it"
        )
    if "depends_on" in fields and record.status != TaskStatus.PENDING:
        raise LedgerError(
            f"task {task_id} is {record.status.value}, not pending; update_task() cannot "
            "change depends_on once a task has started"
        )
    if "touches" in fields and record.status != TaskStatus.PENDING:
        # S2 (#038 O2 fix step F): the same PENDING-only rule as depends_on, now enforced here
        # too (it used to be planner-only, so a caller going straight to update_task() could
        # rewrite a live task's touches out from under its worker). A live task's scope still has
        # exactly one legal path: widen_scope_checked(), which bypasses update_task() entirely
        # (S11) -- it writes the row directly, since this check would otherwise refuse it too.
        raise LedgerError(
            f"task {task_id} is {record.status.value}, not pending; update_task() cannot "
            "change touches once a task has started -- see widen_scope() for a live task"
        )
    for name in ("depends_on", "touches"):
        if name in fields:
            _validate_str_list(name, fields[name])
    if "amendments" in fields:
        new_amendments = fields["amendments"]
        _validate_str_list("amendments", new_amendments)
        old_amendments = record.amendments
        if new_amendments[: len(old_amendments)] != old_amendments:
            raise LedgerError(
                f"task {task_id}'s amendments are append-only; update_task() refuses a value "
                "that is not the existing list plus new entries at the end"
            )
    updated = dataclasses.replace(record, **fields)
    _update_task_row(conn, run_id, updated)
    return updated


def update_task(run_id: str, task_id: str, *, runs_root: str | Path | None = None, **fields) -> TaskRecord:
    """A generic field-level writer, restricted to _TASK_PLANNER_FIELDS. Refuses a terminal task
    outright -- hard invariant 8, "terminal records keep their outcome forever" -- since every
    field this function is still allowed to touch is planner bookkeeping that has no business
    changing once a task is done. See _update_task_impl() for the validation this applies."""
    _validate_run_id(run_id)
    bad = set(fields) - _TASK_PLANNER_FIELDS
    if bad:
        raise LedgerError(
            f"update_task() cannot set {sorted(bad)}; only planner fields "
            f"{sorted(_TASK_PLANNER_FIELDS)} move through update_task() -- lifecycle fields move "
            "only through transaction()/transition()"
        )
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)  # S6 (#038 O2 fix step F): was _check_run_exists()
        return _update_task_impl(conn, run_id, task_id, fields)


def update_task_and_notify(
    run_id: str,
    task_id: str,
    *,
    mail_to: str | None = None,
    mail_kind: str = "notice",
    mail_body: str = "",
    trigger_delivery_id: str | None = None,
    runs_root: str | Path | None = None,
    **fields,
) -> tuple[TaskRecord, "MailRecord | MailRefusal | None"]:
    """update_task()'s field-write plus, when `mail_to` is given, one file_mail() call, both
    inside the same write transaction (#038 O2, plan §4 Component B / plan Q11: "An amendment to
    an IN_PROGRESS task also files mail ... in the same transaction"). planner.amend_task() is the
    one caller: it passes `mail_to=<assignee>` only when the task being amended is IN_PROGRESS, so
    the mail either lands together with the amendment or (on any failure) neither does."""
    _validate_run_id(run_id)
    bad = set(fields) - _TASK_PLANNER_FIELDS
    if bad:
        raise LedgerError(
            f"update_task_and_notify() cannot set {sorted(bad)}; only planner fields "
            f"{sorted(_TASK_PLANNER_FIELDS)} move through it -- lifecycle fields move only "
            "through transaction()/transition()"
        )
    if mail_to is not None:
        _require_agent_id("mail_to", mail_to)
        if mail_kind not in MAIL_KINDS:
            raise LedgerError(f"unknown mail kind {mail_kind!r}")
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)  # S6 (#038 O2 fix step F): was _check_run_exists()
        updated = _update_task_impl(conn, run_id, task_id, fields)
        mail = None
        if mail_to is not None:
            mail = _file_mail_impl(
                conn, run_id, "orchestrator", mail_to, mail_kind, mail_body,
                trigger_delivery_id=trigger_delivery_id,
            )
        return updated, mail


def _list_tasks_rows(conn: sqlite3.Connection, run_id: str) -> list[TaskRecord]:
    """Reads every task for `run_id` off `conn` directly, inside an already-open transaction --
    shared by claim_task's blocked-check and amend_task_checked's/widen_scope_checked's fresh
    re-validation (#038 O2 fix step F, S2), all of which need a transaction-consistent view
    rather than a separate list_tasks() call (its own connection-level read, outside this
    transaction's snapshot)."""
    order = _NUMERIC_SUFFIX_ORDER.format(col="id")
    rows = conn.execute(f"SELECT * FROM tasks WHERE run_id = ? ORDER BY {order}", (run_id,)).fetchall()
    return [_row_to_task(r) for r in rows]


def _is_blocked_rows(conn: sqlite3.Connection, run_id: str, task: TaskRecord) -> bool:
    """True if `task` is derived-blocked (plan §2: "BLOCKED is derived in the projection, never
    stored") -- a thin wrapper around models.derive_blocked_task_ids() for claim_task's guard,
    reading the run's tasks off `conn` directly (#038 O1 S3 nit: inside claim_task's own write
    transaction -- see claim_task()) rather than through a separate list_tasks() call."""
    if not task.depends_on:
        return False
    return task.id in derive_blocked_task_ids(_list_tasks_rows(conn, run_id))


def amend_task_checked(
    run_id: str,
    task_id: str,
    *,
    fields: dict | None = None,
    note: str | None = None,
    validate_depends_on=None,
    mail_kind: str = "notice",
    mail_body: str = "",
    trigger_delivery_id: str | None = None,
    request_id: str | None = None,
    request_kind: str = "plan_amend",
    request_result=None,
    runs_root: str | Path | None = None,
) -> tuple[TaskRecord, "MailRecord | None"]:
    """#038 O2 fix step F (S1, S2): planner.amend_task()'s one atomic write. Fetches the task
    record under the open write transaction ("the locked record" -- SQLite's BEGIN IMMEDIATE
    already serializes every other writer against it) and, from that single fresh read, decides
    everything a stale pre-transaction snapshot used to decide separately and racily:

      - a terminal task is refused outright (hard invariant 8);
      - a CLOSING task is refused too ("closing; wait for the outcome") -- amending mid-close
        would land on whichever side of the merge compare-and-set wins the race;
      - if `fields` includes "depends_on", `validate_depends_on(task_id, new_depends_on,
        all_tasks)` is called with a task list read off this *same* connection (S2: two
        concurrent amends validated against separately-stale snapshots could each look cycle-free
        alone and jointly create one -- see planner._creates_cycle()'s docstring for the retry-
        chain-aware walk this callable performs);
      - the mail decision: IN_PROGRESS mails the task's current assignee (refusing if there isn't
        one -- S1: "refuse amending an IN_PROGRESS task that has no assignee"), PENDING mails no
        one but logs a 'plan' event instead (N7), anything else was already refused above;
      - a MailRefusal (a mail cap reached) *raises* here and rolls back the whole amendment (Q11:
        the worker must learn of it, or the amendment doesn't happen at all) -- unlike file_mail()
        itself, whose MailRefusal-returned-never-raised contract is a policy signal for an
        ordinary caller-initiated message, not for a mail this module decided to attach to a write
        of its own.

    Returns `(updated_task, mail_or_none)`. `fields` is otherwise exactly update_task()'s
    _TASK_PLANNER_FIELDS whitelist (depends_on/touches/title/description); `amendments` is built
    here from `note`, not accepted directly, so the append-only note is always computed against
    the same fresh record everything else in this function reads.

    #038 O5a fix step F (S3): with a `request_id`, the `requests` row (kind `request_kind`, result
    `request_result(updated, mail)`) is written in the same transaction; an id already recorded
    raises RequestSeen and changes nothing.
    """
    _validate_run_id(run_id)
    _validate_request_args(request_id, request_kind)
    fields = dict(fields or {})
    bad = set(fields) - _TASK_PLANNER_FIELDS
    if bad:
        raise LedgerError(
            f"amend_task_checked() cannot set {sorted(bad)}; only planner fields "
            f"{sorted(_TASK_PLANNER_FIELDS)} move through it"
        )
    if mail_kind not in MAIL_KINDS:
        raise LedgerError(f"unknown mail kind {mail_kind!r}")

    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        _raise_if_seen(conn, run_id, request_id)
        record = _fetch_task(conn, run_id, task_id)
        if record is None:
            raise LedgerError(f"unknown task {task_id!r} in {run_id!r}")
        if record.status in TERMINAL_TASK_STATUSES:
            raise LedgerError(
                f"task {task_id} is terminal ({record.status.value}); its outcome is kept "
                "forever (hard invariant 8) -- amend_task() refuses to touch it"
            )
        if record.status == TaskStatus.CLOSING:
            raise LedgerError(f"task {task_id} is closing; wait for the outcome before amending it")

        if note is not None:
            fields["amendments"] = list(record.amendments) + [f"{_now_iso()}: {note}"]

        if "depends_on" in fields and validate_depends_on is not None:
            all_tasks = _list_tasks_rows(conn, run_id)
            validate_depends_on(task_id, fields["depends_on"], all_tasks)

        if not fields:
            raise LedgerError("amend_task_checked() requires at least one field to change")

        mail_to = None
        if record.status == TaskStatus.IN_PROGRESS:
            mail_to = record.assignee
            if mail_to is None:
                raise LedgerError(
                    f"task {task_id} is in_progress with no assignee; amend_task() cannot "
                    "notify a worker that doesn't exist"
                )
            _require_agent_id("mail_to", mail_to)

        updated = _update_task_impl(conn, run_id, task_id, fields)

        mail = None
        if mail_to is not None:
            mail = _file_mail_impl(
                conn, run_id, "orchestrator", mail_to, mail_kind, mail_body,
                trigger_delivery_id=trigger_delivery_id,
            )
            if isinstance(mail, MailRefusal):
                raise LedgerError(
                    f"amendment to {task_id} refused: mail to {mail_to} was refused "
                    f"({mail.reason})"
                )
        else:
            # N7 (#038 O2 fix step F): a PENDING-task amendment used to leave no trace at all
            # (only an IN_PROGRESS one did, via the mail's own "status" event) -- log one here too.
            _insert_event(conn, run_id, "plan", f"amend {task_id}: {mail_body or 'updated'}")

        _record_in_txn(conn, run_id, request_id, request_kind, request_result, updated, mail,
                       default={"amended": task_id})
        return updated, mail


def widen_scope_checked(
    run_id: str,
    task_id: str,
    *,
    touches: list[str],
    validate=None,
    note: str | None = None,
    mail_kind: str = "notice",
    mail_body: str = "",
    trigger_delivery_id: str | None = None,
    request_id: str | None = None,
    request_kind: str = "plan_amend",
    request_result=None,
    runs_root: str | Path | None = None,
) -> tuple[TaskRecord, "MailRecord | None"]:
    """#038 O2 fix step F (S11, plan Q4): widens an IN_PROGRESS task's `touches` -- the
    orchestrator's own scope-widening at close, distinct from an ordinary amend_task() plan edit
    (which only ever touches a PENDING task; update_task()'s own PENDING-only guard on `touches`,
    S2, refuses this path outright). One transaction: the task must be IN_PROGRESS with an
    assignee; `validate(task_id, all_tasks)`, if given, checks the new globs don't overlap another
    IN_PROGRESS task's `touches` when it has a different assignee (planner.widen_scope() reuses
    policy._touches_overlap() for this, the same check may_fan_out() already uses); then a dated
    amendment is appended and the assignee is mailed, atomically with the touches change -- a
    MailRefusal raises and rolls back the whole widen, the same Q11 reasoning as
    amend_task_checked().

    #038 O5a fix step F (S2, S3): `note`, if given, goes into the widen's one dated amendment
    (not a second amendment or a second mail), so plan_amend's touches-plus-note is one write:
    all of it or none. With a `request_id`, the `requests` row (result `request_result(updated,
    mail)`) is written in the same transaction; an id already recorded raises RequestSeen."""
    _validate_run_id(run_id)
    _validate_request_args(request_id, request_kind)
    if note is not None and (not isinstance(note, str) or not note.strip()):
        raise LedgerError("a widen's note must be a non-empty string or None")
    _validate_str_list("touches", touches)
    if not touches:
        raise LedgerError("widen_scope_checked() requires at least one touches glob")
    if mail_kind not in MAIL_KINDS:
        raise LedgerError(f"unknown mail kind {mail_kind!r}")

    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        _raise_if_seen(conn, run_id, request_id)
        record = _fetch_task(conn, run_id, task_id)
        if record is None:
            raise LedgerError(f"unknown task {task_id!r} in {run_id!r}")
        if record.status != TaskStatus.IN_PROGRESS:
            raise LedgerError(
                f"task {task_id} is {record.status.value}, not in_progress; widen_scope() only "
                "widens a live task's scope"
            )
        if record.assignee is None:
            raise LedgerError(
                f"task {task_id} is in_progress with no assignee; widen_scope() cannot notify "
                "a worker that doesn't exist"
            )
        _require_agent_id("mail_to", record.assignee)

        if validate is not None:
            validate(task_id, _list_tasks_rows(conn, run_id))

        amendment = f"{_now_iso()}: scope widened to {list(touches)}"
        if note is not None:
            amendment += f": {note.strip()}"
        updated = dataclasses.replace(
            record, touches=list(touches), amendments=list(record.amendments) + [amendment],
        )
        _update_task_row(conn, run_id, updated)

        mail = _file_mail_impl(
            conn, run_id, "orchestrator", record.assignee, mail_kind, mail_body,
            trigger_delivery_id=trigger_delivery_id,
        )
        if isinstance(mail, MailRefusal):
            raise LedgerError(
                f"widen_scope for {task_id} refused: mail to {record.assignee} was refused "
                f"({mail.reason})"
            )
        _record_in_txn(conn, run_id, request_id, request_kind, request_result, updated, mail,
                       default={"amended": task_id, "widened": True})
        return updated, mail


def claim_task(
    run_id: str,
    task_id: str,
    worker_id: str,
    *,
    source: TransitionSource = TransitionSource.TOOL,
    runs_root: str | Path | None = None,
) -> bool:
    """Atomic (serialized by SQLite's writer lock plus the ledger's own `_WRITE_LOCK`). Returns
    False (never raises -- an unknown task id used to raise past claim_task's own documented
    contract) if the task is unknown, not PENDING (already claimed, mid-close, or terminal --
    claiming it would resurrect a finished task), or blocked.

    #038 O1 S3 nit: the PENDING/blocked checks used to run as separate reads *before* opening the
    write transaction that actually claims the task -- a race window where another writer could
    change the dependency graph (or claim the task itself) in between, making the check stale by
    the time the transition() call underneath re-validated PENDING via its own compare-and-set
    (which only protects against the status changing, not against a dependency completing and
    un-blocking, or a sibling task closing and re-blocking, mid-window). Both checks now run
    inside the same `BEGIN IMMEDIATE` transaction as the claim itself."""
    _validate_run_id(run_id)
    try:
        with _write_txn(runs_root) as conn:
            _check_run_active(conn, run_id)  # S6 (#038 O2 fix step F): was _check_run_exists()
            current = _fetch_task(conn, run_id, task_id)
            if current is None or current.status != TaskStatus.PENDING:
                return False
            if _is_blocked_rows(conn, run_id, current):
                return False
            _apply_op(
                conn, run_id,
                {
                    "kind": "task", "ids": [task_id], "expect": TaskStatus.PENDING,
                    "to": TaskStatus.IN_PROGRESS,
                    "fields": {
                        "worker_id": worker_id, "assignee": worker_id, "claimed_at": _now_iso(),
                    },
                },
                source,
            )
    except LedgerError:
        return False
    return True


def cancel_task(
    run_id: str,
    task_id: str,
    outcome: str = "cancelled",
    *,
    source: TransitionSource = TransitionSource.TOOL,
    runs_root: str | Path | None = None,
) -> TaskRecord:
    """Records are never deleted: a cancelled task keeps its id, its history and its outcome.
    Legal from PENDING only (Q11: "an IN_PROGRESS set is cancelled only as a whole, through a
    transaction" -- stop_worker's job, not this function's). Anything else raises
    IllegalTransition via the compare-and-set's own `expect` check.

    S6 (#038 O2 fix step F): refuses a non-ACTIVE/legacy run too -- calls _apply_op() directly
    (transition()'s own single-op body) inside its own _write_txn(), rather than through
    transition()/transaction(), specifically so an explicit _check_run_active() can run first;
    transaction() itself stays open on a non-active run (only _check_run_exists()), since
    teardown after a run ends still needs it (append_event/mark_*/resolve_approval/request_stop/
    update_worker_telemetry -- see _update_task_impl()'s neighbours for the same reasoning)."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        return _apply_op(
            conn, run_id,
            {
                "kind": "task", "ids": [task_id], "expect": TaskStatus.PENDING,
                "to": TaskStatus.CANCELLED,
                "fields": {"outcome": outcome, "closed_at": _now_iso()},
            },
            source,
        )[0]


def ready_tasks(run_id: str, *, runs_root: str | Path | None = None) -> list[TaskRecord]:
    """PENDING tasks whose every dependency -- or its latest retry, followed through `retry_of`
    (plan §2) -- has reached COMPLETE. A pure read: makes no writes and logs nothing (BLOCKED is
    derived in the projection)."""
    tasks = list_tasks(run_id, runs_root=runs_root)

    def _dependency_met(dep_id: str) -> bool:
        latest = latest_attempt(dep_id, tasks)
        return latest is not None and latest.status == TaskStatus.COMPLETE

    return [
        t
        for t in tasks
        if t.status == TaskStatus.PENDING and all(_dependency_met(dep) for dep in t.depends_on)
    ]


# ---------------------------------------------------------------------------
# Spawn, end and extend a run (#038 O4a step D1): the scheduler's compare-and-sets. Each is one
# write transaction; a refusal raises before anything is written, so it rolls back whole. As
# everywhere in this module, nothing in here runs git: the caller does git outside and passes
# in what it needs (a worktree path is pure path arithmetic).
# ---------------------------------------------------------------------------


class Refused(LedgerError):
    """A checked operation refused for a reason the orchestrator can read and act on (a cap, a
    deadline, a live worker), as opposed to a caller mistake. `reason` is that text."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class SpawnRefused(Refused):
    """spawn_worker_checked() refused. Nothing was written: no spawn counted, no task moved, no
    event."""


class EndRunRefused(Refused):
    """end_run_checked() refused, usually because something in the run is still live."""


_REQUEST_KIND_SPAWN = "spawn"
# #038 O5a: the `requests` kind spawn_worker_checked() records, named for the tool layer.
REQUEST_KIND_SPAWN = _REQUEST_KIND_SPAWN


class RequestSeen(LedgerError):
    """#038 O5a (decision 7): a write keyed by a request id found that id already recorded in the
    run's `requests` table, and did nothing. `request` is the recorded row (`{"request_id",
    "kind", "result", "created_at"}`), for the caller to replay."""

    def __init__(self, request: dict):
        super().__init__(f"request {request.get('request_id')!r} was already recorded (kind {request.get('kind')!r})")
        self.request = request


def _parse_iso(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def run_deadline(run: RunRecord, wall_clock_sec: float) -> datetime | None:
    """Plan Q12's wall-clock deadline: `created_at + wall_clock_sec + wall_clock_extra_sec`, or
    None when the run has no readable `created_at` (no deadline can be computed, so none is
    enforced). There is no timer: spawn_worker_checked() refuses past it, and the scheduler
    notices it lazily."""
    created = _parse_iso(run.created_at)
    if created is None:
        return None
    return created + timedelta(seconds=float(wall_clock_sec) + float(run.wall_clock_extra_sec or 0.0))


def _fetch_request(conn: sqlite3.Connection, run_id: str, request_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM requests WHERE run_id = ? AND request_id = ?", (run_id, request_id)
    ).fetchone()
    if row is None:
        return None
    return {
        "request_id": row["request_id"], "kind": row["kind"], "result": json.loads(row["result"]),
        "created_at": row["created_at"],
    }


@_read_only
def lookup_request(
    run_id: str, request_id: str, *, runs_root: str | Path | None = None
) -> dict | None:
    """The idempotency record for `request_id` in this run: `{"request_id", "kind", "result",
    "created_at"}` (`result` parsed from its JSON), or None if the id was never seen."""
    _validate_run_id(run_id)
    conn = _conn(runs_root)
    _check_run_exists(conn, run_id)
    return _fetch_request(conn, run_id, request_id)


def _validate_request_id(request_id) -> None:
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
        raise LedgerError(f"request_id must be a non-empty string or None, got {request_id!r}")


def _insert_request(conn: sqlite3.Connection, run_id: str, request_id: str, kind: str, result) -> dict:
    """Inserts one `requests` row, keeping the first: an id already recorded is left as it is.
    Returns the recorded row (the first one). `result` must be JSON-serializable."""
    try:
        text = json.dumps(result)
    except (TypeError, ValueError) as e:
        raise LedgerError(f"request {request_id!r}: its result isn't JSON-serializable: {e}") from e
    conn.execute(
        "INSERT OR IGNORE INTO requests (run_id, request_id, kind, result, created_at) VALUES (?, ?, ?, ?, ?)",
        (run_id, request_id, kind, text, _now_iso()),
    )
    return _fetch_request(conn, run_id, request_id)


def record_request(
    run_id: str, request_id: str, kind: str, result, *, runs_root: str | Path | None = None
) -> dict:
    """#038 O5a (decision 7): records a tool call's result under its request id (the tool layer
    namespaces it, "<agent_id>:<request_id>"), keeping the first: when the id is already recorded,
    nothing changes. Returns the recorded row, `{"request_id", "kind", "result", "created_at"}` --
    the first call's, so a caller can tell a race it lost (`result` differs from its own)."""
    _validate_run_id(run_id)
    _validate_request_id(request_id)
    if request_id is None:
        raise LedgerError("record_request needs a request_id")
    if not isinstance(kind, str) or not kind.strip():
        raise LedgerError(f"request kind must be a non-empty string, got {kind!r}")
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        return _insert_request(conn, run_id, request_id, kind, result)


def _validate_request_args(request_id, request_kind) -> None:
    """#038 O5a fix step F (S3): the request-id arguments a checked writer takes."""
    _validate_request_id(request_id)
    if request_id is not None and (not isinstance(request_kind, str) or not request_kind.strip()):
        raise LedgerError(f"request kind must be a non-empty string, got {request_kind!r}")


def _raise_if_seen(conn: sqlite3.Connection, run_id: str, request_id: str | None) -> None:
    """Inside a write transaction: RequestSeen (with the recorded row) when `request_id` is
    already recorded, so the write does nothing and the caller replays."""
    if request_id is not None:
        seen = _fetch_request(conn, run_id, request_id)
        if seen is not None:
            raise RequestSeen(seen)


def _record_in_txn(
    conn: sqlite3.Connection, run_id: str, request_id: str | None, kind: str, request_result, *values, default=None,
) -> None:
    """#038 O5a fix step F (S3): writes the `requests` row in the caller's own write transaction,
    so the write and its request id land together or not at all. The recorded result is
    `request_result(*values)` when it is callable, else `request_result`, else `default`."""
    if request_id is None:
        return
    if callable(request_result):
        result = request_result(*values)
    elif request_result is not None:
        result = request_result
    else:
        result = default
    _insert_request(conn, run_id, request_id, kind, result)


def _worker_touches(conn: sqlite3.Connection, run_id: str, worker: WorkerRecord) -> list[str]:
    globs: list[str] = []
    for task_id in worker.task_ids:
        task = _fetch_task(conn, run_id, task_id)
        if task is not None:
            globs.extend(task.touches)
    return globs


def spawn_worker_checked(
    run_id: str,
    task_ids: list[str],
    *,
    engine: str,
    max_workers: int,
    max_spawns: int,
    wall_clock_sec: float,
    worktree_path=None,
    now: datetime | None = None,
    request_id: str | None = None,
    validate=None,
    brief: str | None = None,
    runs_root: str | Path | None = None,
) -> WorkerRecord:
    """The spawn compare-and-set (plan §2 "Spawn decided by one compare-and-set", §4 Component D
    step 1), in one write transaction.

    With a `request_id` seen before in this run, returns that spawn's worker (as it is now) and
    spawns nothing, whatever has changed since. Otherwise refuses with SpawnRefused -- writing
    nothing at all -- unless every one of these holds:
      - the run is ACTIVE, not legacy, and has both `repo` and `base_branch`;
      - it is before the run's deadline (run_deadline(run, wall_clock_sec), compared with `now`,
        default the current UTC time);
      - `spawn_count < max_spawns` (plan Q12) and fewer than `max_workers` workers are
        non-terminal (Q4);
      - `task_ids` is a non-empty list of distinct ids, and every task exists, is PENDING and is
        ready: each dependency, followed through `retry_of` to its latest attempt, is COMPLETE
        (as ready_tasks() decides);
      - the union of the tasks' `touches` doesn't overlap any non-terminal worker's tasks'
        `touches` (policy._touches_overlap);
      - `validate(run, tasks, all_tasks)`, if given, doesn't raise. It runs under the ledger's
        write lock: no git and nothing slow in it.

    Then, together: the worker id `w-<run_id>-<spawn_count + 1>` is allocated and `spawn_count`
    incremented; the tasks move PENDING -> IN_PROGRESS (source tool) with `assignee`, `worker_id`,
    `branch`, `worktree_path`, `engine` and `claimed_at`; the worker is created STARTING with
    `task_ids`, `branch = claim/<run_id>/<worker_id>`, `worktree_path` and `engine`; and the
    `requests` row is written.

    `worktree_path` is a callable(worker_id) -> path (the caller's pure path arithmetic, e.g.
    `<worktree_root>/<run_id>/<worker_id>`; the ledger doesn't import worktree.py), or None to
    record no path.

    `brief` (#038 O4b, decision 1) is the orchestrator's brief text for the worker, recorded on
    the new worker so a re-brief after a restart still has it."""
    _validate_run_id(run_id)
    _validate_request_id(request_id)
    if brief is not None and not isinstance(brief, str):
        raise LedgerError(f"brief must be a string or None, got {type(brief).__name__}")
    if not isinstance(engine, str) or not engine.strip():
        raise LedgerError(f"engine must be a non-empty string, got {engine!r}")
    if worktree_path is not None and not callable(worktree_path):
        raise LedgerError("worktree_path must be a callable(worker_id) -> path, or None")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    with _write_txn(runs_root) as conn:
        run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run_row is None:
            raise LedgerError(f"unknown run {run_id!r}")
        run = _row_to_run(run_row)

        if request_id is not None:
            seen = _fetch_request(conn, run_id, request_id)
            if seen is not None:
                if seen["kind"] != _REQUEST_KIND_SPAWN:
                    raise LedgerError(
                        f"request {request_id!r} was already used for {seen['kind']!r}, not a spawn"
                    )
                existing = _fetch_worker(conn, run_id, seen["result"].get("worker_id"))
                if existing is None:
                    raise LedgerError(f"request {request_id!r} names a worker that doesn't exist")
                return existing

        if run.legacy:
            raise SpawnRefused(f"run {run_id} is a legacy (imported) run; it can't spawn")
        if run.status != RunStatus.ACTIVE:
            raise SpawnRefused(f"run {run_id} is {run.status.value}, not active; it can't spawn")
        if not run.repo or not run.base_branch:
            missing = " and ".join(
                name for name, value in (("repo", run.repo), ("base branch", run.base_branch))
                if not value
            )
            raise SpawnRefused(
                f"run {run_id} has no {missing} recorded, so it can't spawn a worker (#056 "
                "connects the dashboard's runs to a target repository)"
            )
        deadline = run_deadline(run, wall_clock_sec)
        if deadline is not None and now >= deadline:
            raise SpawnRefused(
                f"run {run_id} passed its wall-clock limit at {deadline.isoformat()}; no new "
                "workers can start unless the user extends the run"
            )
        if run.spawn_count >= max_spawns:
            raise SpawnRefused(
                f"run {run_id} has used its spawn budget ({run.spawn_count} of {max_spawns} "
                "workers spawned)"
            )
        workers = [
            _row_to_worker(r)
            for r in conn.execute("SELECT * FROM workers WHERE run_id = ?", (run_id,)).fetchall()
        ]
        live = [w for w in workers if w.state not in TERMINAL_WORKER_STATES]
        if len(live) >= max_workers:
            raise SpawnRefused(
                f"run {run_id} already has {len(live)} live worker(s) (the limit is {max_workers}): "
                + ", ".join(f"{w.worker_id} ({w.state.value})" for w in live)
            )

        if (
            not isinstance(task_ids, (list, tuple))
            or not task_ids
            or not all(isinstance(t, str) and t for t in task_ids)
        ):
            raise SpawnRefused("spawn needs a non-empty list of task ids")
        task_ids = list(task_ids)
        if len(set(task_ids)) != len(task_ids):
            raise SpawnRefused(f"spawn's task ids repeat an id: {task_ids}")

        all_tasks = _list_tasks_rows(conn, run_id)
        by_id = {t.id: t for t in all_tasks}
        tasks: list[TaskRecord] = []
        for task_id in task_ids:
            task = by_id.get(task_id)
            if task is None:
                raise SpawnRefused(f"task {task_id} doesn't exist in {run_id}")
            if task.status != TaskStatus.PENDING:
                raise SpawnRefused(f"task {task_id} is {task.status.value}, not pending")
            for dep in task.depends_on:
                latest = latest_attempt(dep, all_tasks)
                if latest is None or latest.status != TaskStatus.COMPLETE:
                    state = "missing" if latest is None else latest.status.value
                    via = "" if latest is None or latest.id == dep else f" (latest attempt {latest.id})"
                    raise SpawnRefused(
                        f"task {task_id} isn't ready: its dependency {dep}{via} is {state}"
                    )
            tasks.append(task)

        scope = [glob for task in tasks for glob in task.touches]
        for worker in live:
            overlap = policy._touches_overlap(scope, _worker_touches(conn, run_id, worker))
            if overlap is not None:
                raise SpawnRefused(
                    f"the tasks' touches overlap live worker {worker.worker_id} "
                    f"({worker.state.value}): {overlap}"
                )

        if validate is not None:
            validate(run, tasks, all_tasks)

        worker_id = f"w-{run_id}-{run.spawn_count + 1}"
        branch = f"claim/{run_id}/{worker_id}"
        path = str(worktree_path(worker_id)) if worktree_path is not None else None
        claimed_at = _now_iso()
        name = tasks[0].title + (f" (+{len(tasks) - 1} more)" if len(tasks) > 1 else "")
        ops = [
            {"kind": "run", "ids": [run_id], "fields": {"spawn_count": run.spawn_count + 1}},
            {
                "kind": "task", "ids": task_ids, "expect": TaskStatus.PENDING,
                "to": TaskStatus.IN_PROGRESS,
                "fields": {
                    "assignee": worker_id, "worker_id": worker_id, "branch": branch,
                    "worktree_path": path, "engine": engine, "claimed_at": claimed_at,
                },
            },
            {
                "kind": "worker", "ids": [worker_id], "expect": None, "to": WorkerState.STARTING,
                "fields": {
                    "name": name, "role": "author", "task_ids": task_ids, "branch": branch,
                    "worktree_path": path, "engine": engine, "brief": brief,
                },
            },
        ]
        updated = [r for op in ops for r in _apply_op(conn, run_id, op, TransitionSource.TOOL)]
        worker = updated[-1]
        _insert_event(
            conn, run_id, "status",
            f"spawn {worker_id} ({engine}): {', '.join(task_ids)}", worker_id=worker_id,
        )
        if request_id is not None:
            conn.execute(
                "INSERT INTO requests (run_id, request_id, kind, result, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, request_id, _REQUEST_KIND_SPAWN, json.dumps({"worker_id": worker_id}),
                 _now_iso()),
            )
        return worker


def end_run_checked(
    run_id: str,
    *,
    failed: bool = False,
    reason: str = "",
    source: TransitionSource,
    runs_root: str | Path | None = None,
) -> RunRecord:
    """Plan §2 Run table: ACTIVE -> DONE (`end_run`, source tool) or ACTIVE -> FAILED, with
    `closed_at`, in one transaction. Refused with EndRunRefused -- naming what is live -- while
    any worker isn't terminal or any task is IN_PROGRESS or CLOSING, or when the run has already
    ended. PENDING tasks don't block it; they stay PENDING. `reason`, if given, is logged as an
    event with the transition."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise LedgerError(f"unknown run {run_id!r}")
        run = _row_to_run(row)
        if run.legacy:
            raise EndRunRefused(f"run {run_id} is a legacy (imported) run")
        if run.status != RunStatus.ACTIVE:
            raise EndRunRefused(f"run {run_id} has already ended ({run.status.value})")
        workers = [
            _row_to_worker(r)
            for r in conn.execute("SELECT * FROM workers WHERE run_id = ?", (run_id,)).fetchall()
        ]
        live_workers = [w for w in workers if w.state not in TERMINAL_WORKER_STATES]
        live_tasks = [
            t for t in _list_tasks_rows(conn, run_id)
            if t.status in (TaskStatus.IN_PROGRESS, TaskStatus.CLOSING)
        ]
        if live_workers or live_tasks:
            parts = []
            if live_workers:
                parts.append(
                    "workers " + ", ".join(f"{w.worker_id} ({w.state.value})" for w in live_workers)
                )
            if live_tasks:
                parts.append("tasks " + ", ".join(f"{t.id} ({t.status.value})" for t in live_tasks))
            raise EndRunRefused(f"run {run_id} still has live work: {'; '.join(parts)}")
        to = RunStatus.FAILED if failed else RunStatus.DONE
        [updated] = _apply_op(
            conn, run_id,
            {"kind": "run", "ids": [run_id], "expect": RunStatus.ACTIVE, "to": to,
             "fields": {"closed_at": _now_iso()}},
            source,
        )
        if reason:
            _insert_event(conn, run_id, "status", f"run {run_id} ended ({to.value}): {reason}")
        return updated


def extend_run(
    run_id: str,
    seconds: float,
    *,
    source: TransitionSource,
    runs_root: str | Path | None = None,
) -> RunRecord:
    """Plan Q12 (decision 9): moves an ACTIVE run's wall-clock deadline `seconds` later, by adding
    to `wall_clock_extra_sec`. Refused on a run that isn't ACTIVE or is legacy, and for a
    non-positive or non-finite `seconds`."""
    _validate_run_id(run_id)
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not (0 < float(seconds) < float("inf"))
    ):
        raise LedgerError(f"extend_run() needs a positive number of seconds, got {seconds!r}")
    seconds = float(seconds)
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        [updated] = _apply_op(
            conn, run_id,
            {"kind": "run", "ids": [run_id],
             "fields": {"wall_clock_extra_sec": lambda r: float(r.wall_clock_extra_sec) + seconds}},
            source,
        )
        _insert_event(
            conn, run_id, "status",
            f"run {run_id}: wall-clock limit extended by {seconds:g}s ({_fmt_status(source)})",
        )
        return updated


# ---------------------------------------------------------------------------
# Events (append-only work log)
# ---------------------------------------------------------------------------


def _insert_event(
    conn: sqlite3.Connection,
    run_id: str,
    category: str,
    text: str,
    *,
    task_id: str | None = None,
    worker_id: str | None = None,
) -> EventRecord:
    """Internal: inserts one event row against an already-open write transaction. append_event()
    (the public entry point) opens its own transaction and calls this; _apply_op() calls this
    directly, inside the same transaction as the record it just wrote, so both commit together
    (module docstring: "exactly once")."""
    if category not in EVENT_CATEGORIES:
        raise LedgerError(f"unknown event category {category!r}")
    seq = _next_seq(conn, run_id, "events")
    record = EventRecord(seq=seq, ts=_now_iso(), category=category, text=text, task_id=task_id, worker_id=worker_id)
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, category, text, task_id, worker_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, seq, record.ts, category, text, task_id, worker_id),
    )
    return record


def append_event(
    run_id: str,
    category: str,
    text: str,
    *,
    task_id: str | None = None,
    worker_id: str | None = None,
    runs_root: str | Path | None = None,
) -> EventRecord:
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        return _insert_event(conn, run_id, category, text, task_id=task_id, worker_id=worker_id)


@_read_only
def list_events(
    run_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> list[EventRecord]:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    rows = conn.execute("SELECT * FROM events WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()
    return [_row_to_event(r) for r in rows]


@_read_only
def read_new_events(
    run_id: str, after_seq: int = 0, *, runs_root: str | Path | None = None, _conn_=None
) -> tuple[list[EventRecord], int]:
    """Events with seq > `after_seq`, and the seq to pass next time (the highest seq returned, or
    `after_seq` unchanged if nothing is new). Sequence-based, not byte-offset-based (plan §3 Q13's
    one intended API change) -- for a poller (OrchestrationState.refresh()) that already has
    everything up to `after_seq`."""
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    rows = conn.execute(
        "SELECT * FROM events WHERE run_id = ? AND seq > ? ORDER BY seq", (run_id, after_seq)
    ).fetchall()
    events = [_row_to_event(r) for r in rows]
    new_after = events[-1].seq if events else after_seq
    return events, new_after


# ---------------------------------------------------------------------------
# Workers (swarm telemetry)
# ---------------------------------------------------------------------------

# Everything upsert_worker() may not touch on an existing record: `state` plus the rest of the
# lifecycle surface named by the plan (task_ids, branch, worktree_path, engine) and
# `stop_requested` (its own dedicated setter, request_stop()). What is left for upsert_worker() to
# actually update: name/role, and any telemetry field a caller passes back unchanged
# (update_worker_telemetry() is still the field-scoped way to write those).
_WORKER_LIFECYCLE_FIELDS = frozenset(
    {"state", "stop_requested", "task_ids", "branch", "worktree_path", "engine",
     # #038 O4b (schema v3): the spawn brief and a deferred stop's source and reason.
     "brief", "stop_source", "stop_reason",
     # Step R3: resume's mark on a worker it interrupted, written only by transition()/transaction().
     "resume_mark",
     # #038 O5a (schema v4): the orchestrator's approval, written only by approve_result_checked()
     # and cleared only by file_redirect().
     "result_approved_at"}
)


def upsert_worker(run_id: str, worker: WorkerRecord, *, runs_root: str | Path | None = None) -> WorkerRecord:
    """A generic writer for a worker's *identity* (name/role) -- not its lifecycle surface, which
    moves only through transition()/transaction(). Refuses to create a worker outright: creation
    is transition()'s `(None -> STARTING)` edge, inside a transaction (the spawn compare-and-set,
    plan §2 Worker table). Once a record exists, changing any lifecycle field through this
    function raises LedgerError; the caller must pass back the value already on disk (or use
    transition()/transaction(), or request_stop() for `stop_requested`)."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        existing = _fetch_worker(conn, run_id, worker.worker_id)
        if existing is None:
            raise LedgerError(
                f"upsert_worker cannot create {worker.worker_id!r}; creation is transition()'s/"
                "transaction()'s (None -> STARTING) edge, inside the spawn compare-and-set"
            )
        changed = {f for f in _WORKER_LIFECYCLE_FIELDS if getattr(worker, f) != getattr(existing, f)}
        if changed:
            raise LedgerError(
                f"upsert_worker cannot change {worker.worker_id}'s lifecycle field(s) "
                f"{sorted(changed)}; use transition()/transaction() (or request_stop() for "
                "stop_requested) instead"
            )
        _update_worker_row(conn, run_id, worker)
        return worker


def request_stop(
    run_id: str,
    worker_id: str,
    *,
    source: TransitionSource,
    reason: str = "",
    runs_root: str | Path | None = None,
) -> WorkerRecord:
    """The dedicated setter for `stop_requested` -- the one lifecycle-adjacent field
    upsert_worker() refuses to touch at all. Idempotent: calling it again on an already-requested
    stop is a harmless write (the latest request's source and reason are kept, as the scheduler's
    in-memory copy keeps them). Refuses a terminal worker outright (review item: "request_stop
    on a terminal worker is refused") -- a worker that has already finished has nothing left to
    stop.

    #038 O4b (decision 1): the stop's `source` (its TransitionSource value) and `reason` are
    persisted in the same write, as `stop_source`/`stop_reason`, so a stop deferred during a close
    is applied with its own source after a restart."""
    _validate_run_id(run_id)
    if not isinstance(source, TransitionSource):
        raise LedgerError(f"request_stop() needs a TransitionSource, got {source!r}")
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        record = _fetch_worker(conn, run_id, worker_id)
        if record is None:
            raise LedgerError(f"unknown worker {worker_id!r} in {run_id!r}")
        if record.state in TERMINAL_WORKER_STATES:
            raise LedgerError(
                f"worker {worker_id} is terminal ({record.state.value}); request_stop() is refused"
            )
        updated = dataclasses.replace(
            record, stop_requested=True, stop_source=source.value, stop_reason=str(reason or ""),
        )
        _update_worker_row(conn, run_id, updated)
        _insert_event(
            conn, run_id, "status", f"worker {worker_id}: stop requested ({_fmt_status(source)})",
            worker_id=worker_id,
        )
        return updated


def approve_result_checked(
    run_id: str,
    worker_id: str,
    *,
    mail_body: str,
    trigger_delivery_id: str | None = None,
    request_id: str | None = None,
    request_kind: str = "approve_result",
    request_result=None,
    runs_root: str | Path | None = None,
) -> tuple[WorkerRecord, MailRecord | None]:
    """#038 O5a (decision 11): the orchestrator approves a WORKING worker's result. One write
    transaction: `result_approved_at` is set and the approval mail (from the orchestrator, kind
    `note`, `mail_body`) is filed to the worker, so neither lands without the other. Returns
    `(record, mail)`; an approval already recorded returns `(record, None)` and writes nothing.
    Raises Refused when the worker isn't WORKING or the mail is refused by a cap (then nothing is
    written), LedgerError for an unknown run or worker, or a run that has ended.

    #038 O5a fix step F (S3): with a `request_id`, an approval that files its mail writes the
    `requests` row (result `request_result(record, mail)`) in the same transaction; an id already
    recorded raises RequestSeen and changes nothing. "Already approved" records nothing here."""
    _validate_run_id(run_id)
    _validate_request_args(request_id, request_kind)
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        _raise_if_seen(conn, run_id, request_id)
        record = _fetch_worker(conn, run_id, worker_id)
        if record is None:
            raise LedgerError(f"unknown worker {worker_id!r} in {run_id!r}")
        if record.state != WorkerState.WORKING:
            raise Refused(f"{worker_id} is {record.state.value}, not working; only a working worker's result can be approved")
        if record.result_approved_at is not None:
            return record, None
        mail = _file_mail_impl(
            conn, run_id, "orchestrator", worker_id, "note", mail_body, trigger_delivery_id=trigger_delivery_id,
        )
        if isinstance(mail, MailRefusal):
            raise Refused(f"the approval's mail was refused ({mail.reason}); nothing was approved")
        updated = dataclasses.replace(record, result_approved_at=_now_iso())
        _update_worker_row(conn, run_id, updated)
        _insert_event(conn, run_id, "decision", f"worker {worker_id}: result approved", worker_id=worker_id)
        _record_in_txn(conn, run_id, request_id, request_kind, request_result, updated, mail,
                       default={"approved": worker_id, "mailed": mail.id})
        return updated, mail


def file_redirect(
    run_id: str,
    worker_id: str,
    body: str,
    *,
    trigger_delivery_id: str | None = None,
    request_id: str | None = None,
    request_kind: str = "redirect",
    request_result=None,
    runs_root: str | Path | None = None,
) -> MailRecord | MailRefusal:
    """#038 O5a (decision 11): a redirect's mail from the orchestrator to `worker_id` (kind
    `note`) and, in the same write transaction, the worker's `result_approved_at` cleared: the
    orchestrator changed what it wants, so an earlier approval no longer holds. A MailRefusal (a
    cap) writes nothing, the approval included. Raises LedgerError for an unknown or terminal
    worker, or a run that has ended.

    #038 O5a fix step F (S3): with a `request_id`, the `requests` row (result
    `request_result(mail)`) is written in the same transaction as the mail, as file_mail() does;
    an id already recorded raises RequestSeen and files nothing."""
    _validate_run_id(run_id)
    _validate_request_args(request_id, request_kind)
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        _raise_if_seen(conn, run_id, request_id)
        record = _fetch_worker(conn, run_id, worker_id)
        if record is None:
            raise LedgerError(f"unknown worker {worker_id!r} in {run_id!r}")
        if record.state in TERMINAL_WORKER_STATES:
            raise LedgerError(f"worker {worker_id} is terminal ({record.state.value}); a redirect is refused")
        mail = _file_mail_impl(
            conn, run_id, "orchestrator", worker_id, "note", body, trigger_delivery_id=trigger_delivery_id,
        )
        if isinstance(mail, MailRefusal):
            return mail
        if record.result_approved_at is not None:
            _update_worker_row(conn, run_id, dataclasses.replace(record, result_approved_at=None))
            _insert_event(
                conn, run_id, "decision", f"worker {worker_id}: result approval cleared by a redirect",
                worker_id=worker_id,
            )
        _record_in_txn(conn, run_id, request_id, request_kind, request_result, mail, default={"mailed": mail.id})
        return mail


@_read_only
def get_worker(
    run_id: str, worker_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> WorkerRecord:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    row = conn.execute(
        "SELECT * FROM workers WHERE run_id = ? AND worker_id = ?", (run_id, worker_id)
    ).fetchone()
    if row is None:
        raise LedgerError(f"unknown worker {worker_id!r} in {run_id!r}")
    return _row_to_worker(row)


@_read_only
def list_workers(
    run_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> list[WorkerRecord]:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    rows = conn.execute(
        "SELECT * FROM workers WHERE run_id = ? ORDER BY worker_id", (run_id,)
    ).fetchall()
    return [_row_to_worker(r) for r in rows]


def update_worker_telemetry(
    run_id: str, worker_id: str, *, runs_root: str | Path | None = None, **fields
) -> WorkerRecord:
    """Field-level update restricted to telemetry -- cannot touch lifecycle state (plan §2
    "Telemetry is not lifecycle"). worker.py writes through this only, never through
    upsert_worker/transition() -- the O4a scheduler owns lifecycle."""
    _validate_run_id(run_id)
    bad = set(fields) - _WORKER_TELEMETRY_FIELDS
    if bad:
        raise LedgerError(f"update_worker_telemetry() cannot set {sorted(bad)}; not a telemetry field")
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        record = _fetch_worker(conn, run_id, worker_id)
        if record is None:
            raise LedgerError(f"unknown worker {worker_id!r} in {run_id!r}")
        updated = dataclasses.replace(record, **fields)
        _update_worker_row(conn, run_id, updated)
        return updated


def clear_worker_pid(
    run_id: str, worker_id: str, pid: int, *, runs_root: str | Path | None = None
) -> WorkerRecord:
    """#038 O4b (decision 2): clears the worker's recorded `pid`/`pid_started` telemetry, but only
    while the record still names `pid` -- a compare-and-clear, so stopping an old port never wipes
    the PID a newer port of the same worker (a re-brief, a redirect) has recorded meanwhile. Like
    update_worker_telemetry(), telemetry only, and allowed on a terminal worker. Returns the
    record as it is after the call."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        record = _fetch_worker(conn, run_id, worker_id)
        if record is None:
            raise LedgerError(f"unknown worker {worker_id!r} in {run_id!r}")
        if record.pid is None or record.pid != pid:
            return record
        updated = dataclasses.replace(record, pid=None, pid_started=None)
        _update_worker_row(conn, run_id, updated)
        return updated


def record_orchestrator_pid(
    run_id: str, pid: int, pid_started: int | None, *, runs_root: str | Path | None = None
) -> RunRecord:
    """#038 O6 (decision 12): records the run's orchestrator process -- its PID and creation time
    (None when it couldn't be read: resume then won't kill it) -- when its session starts, the
    way a worker's is recorded. Telemetry, not a status: allowed on any non-legacy run."""
    _validate_run_id(run_id)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise LedgerError(f"invalid process id {pid!r}")
    with _write_txn(runs_root) as conn:
        run = _check_run_not_legacy(conn, run_id)
        conn.execute(
            "UPDATE runs SET orchestrator_pid = ?, orchestrator_pid_started = ? WHERE run_id = ?",
            (pid, pid_started, run_id),
        )
        return dataclasses.replace(run, orchestrator_pid=pid, orchestrator_pid_started=pid_started)


def clear_orchestrator_pid(
    run_id: str, pid: int, *, runs_root: str | Path | None = None
) -> RunRecord:
    """#038 O6 (decision 12): clears the run's recorded orchestrator PID, only while the record
    still names `pid` (a compare-and-clear, as clear_worker_pid: an old session's exit never
    wipes the PID a newer session recorded). Allowed on an ended run. Returns the run as it is
    after the call."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise LedgerError(f"unknown run {run_id!r}")
        run = _row_to_run(row)
        if run.orchestrator_pid is None or run.orchestrator_pid != pid:
            return run
        conn.execute(
            "UPDATE runs SET orchestrator_pid = NULL, orchestrator_pid_started = NULL WHERE run_id = ?",
            (run_id,),
        )
        return dataclasses.replace(run, orchestrator_pid=None, orchestrator_pid_started=None)


# ---------------------------------------------------------------------------
# Approvals (non-blocking gate; the worker process polls, the Qt thread never does)
# ---------------------------------------------------------------------------


def request_approval(
    run_id: str,
    command: str,
    description: str,
    requester: str,
    *,
    task_id: str | None = None,
    runs_root: str | Path | None = None,
) -> str:
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        approval_id = _next_seq_id(conn, run_id, "approvals", "APPROVAL", 3, id_col="approval_id")
        record = ApprovalRecord(
            approval_id=approval_id, command=command, description=description, requester=requester,
            task_id=task_id, status=ApprovalStatus.WAITING, created_at=_now_iso(),
        )
        conn.execute(
            "INSERT INTO approvals (run_id, approval_id, command, description, requester, task_id, "
            "status, scope, created_at, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, approval_id, command, description, requester, task_id, record.status.value,
             None, record.created_at, None),
        )
        return approval_id


@_read_only
def get_approval(
    run_id: str, approval_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> ApprovalRecord:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    row = conn.execute(
        "SELECT * FROM approvals WHERE run_id = ? AND approval_id = ?", (run_id, approval_id)
    ).fetchone()
    if row is None:
        raise LedgerError(f"unknown approval {approval_id!r} in {run_id!r}")
    return _row_to_approval(row)


@_read_only
def list_approvals(
    run_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> list[ApprovalRecord]:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    order = _NUMERIC_SUFFIX_ORDER.format(col="approval_id")
    rows = conn.execute(
        f"SELECT * FROM approvals WHERE run_id = ? ORDER BY {order}", (run_id,)
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def resolve_approval(
    run_id: str,
    approval_id: str,
    decision: ApprovalStatus,
    *,
    scope: str | None = None,
    runs_root: str | Path | None = None,
) -> ApprovalRecord:
    """Its own small table: only a WAITING approval may resolve, and only to
    APPROVED/DENIED/ALWAYS. Rejects re-resolving an already-decided approval, and leaves `scope`
    untouched -- rather than clobbering it with None -- when the caller doesn't supply one."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        row = conn.execute(
            "SELECT * FROM approvals WHERE run_id = ? AND approval_id = ?", (run_id, approval_id)
        ).fetchone()
        if row is None:
            raise LedgerError(f"unknown approval {approval_id!r} in {run_id!r}")
        record = _row_to_approval(row)
        allowed = APPROVAL_TRANSITIONS.get((record.status, decision))
        if not allowed:
            raise IllegalTransition(
                f"approval {approval_id} is {record.status.value}; cannot resolve as {decision.value}"
            )
        updated = dataclasses.replace(
            record, status=decision, resolved_at=_now_iso(), scope=scope if scope is not None else record.scope
        )
        conn.execute(
            "UPDATE approvals SET status=?, scope=?, resolved_at=? WHERE run_id=? AND approval_id=?",
            (updated.status.value, updated.scope, updated.resolved_at, run_id, approval_id),
        )
        return updated


# ---------------------------------------------------------------------------
# Chat transcript
# ---------------------------------------------------------------------------


def _insert_message(
    conn: sqlite3.Connection,
    run_id: str,
    sender: str,
    text: str,
    *,
    role: str = "agent",
    task_id: str | None = None,
    channel: str = "run",
) -> ChatMessageRecord:
    """Internal: inserts one chat row against an already-open write transaction -- see
    _insert_event()'s docstring for why this split exists."""
    seq = _next_seq(conn, run_id, "messages")
    record = ChatMessageRecord(
        message_id=f"MSG-{seq:04d}", seq=seq, sender=sender, text=text, ts=_now_iso(), role=role,
        task_id=task_id, channel=channel,
    )
    conn.execute(
        "INSERT INTO messages (run_id, seq, message_id, sender, text, ts, role, task_id, channel) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, seq, record.message_id, sender, text, record.ts, role, task_id, channel),
    )
    return record


def append_message(
    run_id: str,
    sender: str,
    text: str,
    *,
    role: str = "agent",
    task_id: str | None = None,
    channel: str = "run",
    runs_root: str | Path | None = None,
) -> ChatMessageRecord:
    """`channel` defaults to "run" -- ChatMessageRecord.channel is set on every write -- but the
    mirror (file_mail(), notify(), _apply_op()) passes an explicit non-"run" channel for
    mail/status so it doesn't swamp the main Chat panel feed."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        return _insert_message(conn, run_id, sender, text, role=role, task_id=task_id, channel=channel)


@_read_only
def list_messages(
    run_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> list[ChatMessageRecord]:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    rows = conn.execute("SELECT * FROM messages WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()
    return [_row_to_message(r) for r in rows]


@_read_only
def read_new_messages(
    run_id: str, after_seq: int = 0, *, runs_root: str | Path | None = None, _conn_=None
) -> tuple[list[ChatMessageRecord], int]:
    """Messages with seq > `after_seq`, and the seq to pass next time. See read_new_events()."""
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    rows = conn.execute(
        "SELECT * FROM messages WHERE run_id = ? AND seq > ? ORDER BY seq", (run_id, after_seq)
    ).fetchall()
    messages = [_row_to_message(r) for r in rows]
    new_after = messages[-1].seq if messages else after_seq
    return messages, new_after


# ---------------------------------------------------------------------------
# Mailbox (plan §4 Component A): inter-agent mail. Plan Q3: workers talk only to the orchestrator;
# it relays to other workers when useful. `mail(run_id, to_, read_at)` and
# `mail(run_id, from_, to_, filed_at)` (plan §3 Q13) are the indexed hot paths -- list_unread()'s
# and the rate cap's respectively.
# ---------------------------------------------------------------------------


class MailRefusal:
    """Returned (never raised) by file_mail() when a configured cap refuses a message. Distinct
    from LedgerError, which stays reserved for a caller mistake (an unknown run, mail kind, or
    trigger delivery id) rather than a policy decision the caller is meant to act on."""

    def __init__(self, reason: str):
        self.reason = reason

    def __repr__(self) -> str:
        return f"MailRefusal({self.reason!r})"

    def __eq__(self, other):
        return isinstance(other, MailRefusal) and self.reason == other.reason


# #038 O7 (decision 8): the mirror channel of mail that names none. Mail to or from the user is
# the run's thread; mail with a worker of the run at either end is that worker's room.
MAIL_CHANNEL = "mail"
WORKER_CHANNEL_PREFIX = "worker:"


def worker_channel(worker_id: str) -> str:
    """The Chat room of one worker: `worker:<worker_id>`."""
    return f"{WORKER_CHANNEL_PREFIX}{worker_id}"


def _mail_channel(conn: sqlite3.Connection, run_id: str, from_: str, to: str) -> str:
    """#038 O7 (decision 8): `run` when the user is either end; `worker:<wid>` when either end is
    a worker **of this run** (looked up in its workers, never guessed from the id's shape);
    otherwise `mail` (the orchestrator and `system` between themselves)."""
    if USER_SENDER in (from_, to):
        return "run"
    for end in (to, from_):
        if end in ("orchestrator", SYSTEM_SENDER):
            continue
        if _fetch_worker(conn, run_id, end) is not None:
            return worker_channel(end)
    return MAIL_CHANNEL


def _file_mail_impl(
    conn: sqlite3.Connection,
    run_id: str,
    from_: str,
    to: str,
    kind: str,
    body: str,
    *,
    trigger_delivery_id: str | None = None,
    in_reply_to: str | None = None,
    channel: str | None = None,
    mirror_sender: str | None = None,
    mirror_role: str = "agent",
) -> MailRecord | MailRefusal:
    """file_mail()'s core, operating on an already-open write transaction -- shared with
    update_task_and_notify() (#038 O2) so an amendment's mail lands atomically with the task
    update that triggers it (plan Q11). Caller must already hold the write lock/transaction and
    have validated `kind`/`from_`/`to` and the run's writability. `channel=None` derives it
    (`_mail_channel`, #038 O7 decision 8)."""
    from src.config import ORCHESTRATION_CONFIG  # local import: avoid a config<->ledger cycle

    if channel is None:
        channel = _mail_channel(conn, run_id, from_, to)

    if trigger_delivery_id is not None:
        trigger_row = conn.execute(
            "SELECT hops FROM mail WHERE run_id = ? AND id = ?", (run_id, trigger_delivery_id)
        ).fetchone()
        if trigger_row is None:
            raise LedgerError(f"unknown trigger delivery {trigger_delivery_id!r}")
        hops = trigger_row["hops"] + 1
    else:
        hops = 0

    def _refuse(reason: str) -> MailRefusal:
        _insert_event(conn, run_id, "status", f"mail {from_} -> {to} refused: {reason}")
        return MailRefusal(reason)

    if hops > ORCHESTRATION_CONFIG.mail_hop_cap:
        return _refuse(
            f"hop cap ({ORCHESTRATION_CONFIG.mail_hop_cap}) exceeded: this message would be hop {hops}"
        )

    unread_count = conn.execute(
        "SELECT COUNT(*) FROM mail WHERE run_id = ? AND to_ = ? AND read_at IS NULL", (run_id, to)
    ).fetchone()[0]
    if unread_count >= ORCHESTRATION_CONFIG.mail_unread_cap:
        return _refuse(f"{to}'s unread cap ({ORCHESTRATION_CONFIG.mail_unread_cap}) reached")

    window_start = (
        datetime.now(timezone.utc) - timedelta(seconds=ORCHESTRATION_CONFIG.mail_rate_window_sec)
    ).isoformat()
    # #038 O4a (decision 5): the scheduler's own notices (from `system`) are exempt from the rate
    # cap -- they are the continuation of events that already happened, one per event -- but not
    # from the unread cap above.
    recent = 0 if from_ == SYSTEM_SENDER else conn.execute(
        "SELECT COUNT(*) FROM mail WHERE run_id = ? AND from_ = ? AND to_ = ? AND filed_at >= ?",
        (run_id, from_, to, window_start),
    ).fetchone()[0]
    if recent >= ORCHESTRATION_CONFIG.mail_rate_cap:
        return _refuse(
            f"rate cap ({ORCHESTRATION_CONFIG.mail_rate_cap}/"
            f"{ORCHESTRATION_CONFIG.mail_rate_window_sec:g}s) reached for {from_} -> {to}"
        )

    mail_id = _next_seq_id(conn, run_id, "mail", "MAIL", 4)
    record = MailRecord(
        id=mail_id, from_=from_, to=to, kind=kind, filed_at=_now_iso(), body=body,
        in_reply_to=in_reply_to, hops=hops, channel=channel,
    )
    conn.execute(
        "INSERT INTO mail (run_id, id, from_, to_, kind, filed_at, body, in_reply_to, hops, "
        "delivered_at, read_at, channel) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, mail_id, from_, to, kind, record.filed_at, body, in_reply_to, hops, None, None, channel),
    )
    _insert_event(conn, run_id, "status", f"mail {from_} -> {to} ({kind}): filed")
    _insert_message(conn, run_id, mirror_sender or from_, body, role=mirror_role, channel=channel)
    return record


def file_mail(
    run_id: str,
    from_: str,
    to: str,
    kind: str,
    body: str,
    *,
    trigger_delivery_id: str | None = None,
    in_reply_to: str | None = None,
    channel: str | None = None,
    request_id: str | None = None,
    request_kind: str = "mail",
    request_result=None,
    mirror_sender: str | None = None,
    mirror_role: str = "agent",
    runs_root: str | Path | None = None,
) -> MailRecord | MailRefusal:
    """Files one piece of inter-agent mail to `to`'s mailbox. Returns the filed MailRecord, or a
    MailRefusal (never raises) when a configured cap refuses it.

    #038 O7 (decision 8): `channel=None` (the default) derives the mirror channel: `run` for
    mail to or from the user, `worker:<wid>` for mail with a worker of this run at either end,
    else `mail`. Rows filed before O7 keep `mail`.

    #038 O6 (decision 11): the mail's chat mirror row is written as `mirror_sender` (default: the
    sender) with `mirror_role` -- RunHost.feed mirrors the user's mail as "You" (role "user") on
    the run channel, in the same transaction, so the Chat panel shows it once.

    #038 O5a (decision 7): with a `request_id`, the `requests` row is written in the same
    transaction as the mail, so a mail tool retried with the same id never files twice. An id
    already recorded raises RequestSeen (with the recorded row) and files nothing. The row's kind
    is `request_kind` and its result `request_result(mail)` (a callable) or `{"mail_id": id}`. A
    refusal records nothing: a retry is decided again.

    `trigger_delivery_id` is the id of the mail (or `tell`) delivery that started the *sender's*
    current turn, supplied by the caller (plan §2: "Hops are computed from the caller-supplied
    triggering delivery, never from the agent's in_reply_to, and count tell and mail alike").
    `in_reply_to` is free-form bookkeeping for threading a reply in the UI; it plays no part in
    the hop count. No trigger (a fresh message, not a reply/relay) is hop 0.
    """
    _validate_run_id(run_id)
    if kind not in MAIL_KINDS:
        raise LedgerError(f"unknown mail kind {kind!r}")
    _require_agent_id("from_", from_, allow_system=True)
    _require_agent_id("to", to)

    _validate_request_args(request_id, request_kind)

    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        _raise_if_seen(conn, run_id, request_id)
        record = _file_mail_impl(
            conn, run_id, from_, to, kind, body,
            trigger_delivery_id=trigger_delivery_id, in_reply_to=in_reply_to, channel=channel,
            mirror_sender=mirror_sender, mirror_role=mirror_role,
        )
        if isinstance(record, MailRecord):
            _record_in_txn(
                conn, run_id, request_id, request_kind, request_result if callable(request_result) else None,
                record, default={"mail_id": record.id},
            )
        return record


def file_answer(
    run_id: str,
    question_id: str,
    body: str,
    *,
    trigger_delivery_id: str | None = None,
    request_id: str | None = None,
    request_kind: str = "answer",
    request_result=None,
    runs_root: str | Path | None = None,
) -> MailRecord | MailRefusal:
    """#038 O5a fix step F (S4): the orchestrator's `answer`, as one write transaction. The
    question must be a `question` mail in the orchestrator's mailbox, from a worker of this run
    that isn't terminal, and still unread. In that one transaction the `reply` (from the
    orchestrator to the asking worker, `in_reply_to` the question) is filed, the question is
    marked read by a compare-and-set on `read_at IS NULL`, and, with a `request_id`, the
    `requests` row (result `request_result(reply)`) is written. Of two concurrent answers to one
    question exactly one files a reply; the other is refused ("already answered or marked read").

    Returns the reply, or a MailRefusal (a cap: nothing written, the question stays unread).
    Raises Refused for a question that can't be answered, RequestSeen for a request id already
    recorded (nothing written), LedgerError for a run that has ended."""
    _validate_run_id(run_id)
    _validate_request_args(request_id, request_kind)
    with _write_txn(runs_root) as conn:
        _check_run_active(conn, run_id)
        _raise_if_seen(conn, run_id, request_id)
        row = conn.execute(
            "SELECT * FROM mail WHERE run_id = ? AND id = ? AND to_ = ?", (run_id, question_id, "orchestrator"),
        ).fetchone()
        if row is None:
            raise Refused(f"{question_id} isn't in your mailbox")
        question = _row_to_mail(row)
        if question.kind != "question":
            raise Refused(f"{question_id} is a {question.kind}, not a question")
        worker = _fetch_worker(conn, run_id, question.from_) if question.from_ != SYSTEM_SENDER else None
        if worker is None:
            raise Refused(f"{question_id} isn't from a worker of this run")
        if question.read_at is not None:
            raise Refused(f"{question_id} was already answered or marked read")
        if worker.state in TERMINAL_WORKER_STATES:
            raise Refused(f"{worker.worker_id} is {worker.state.value}; mark {question_id} read instead")
        reply = _file_mail_impl(
            conn, run_id, "orchestrator", worker.worker_id, "reply", body,
            trigger_delivery_id=trigger_delivery_id, in_reply_to=question_id,
        )
        if isinstance(reply, MailRefusal):
            return reply
        now = _now_iso()
        marked = conn.execute(
            "UPDATE mail SET read_at = ?, delivered_at = COALESCE(delivered_at, ?) "
            "WHERE run_id = ? AND id = ? AND read_at IS NULL",
            (now, now, run_id, question_id),
        ).rowcount
        if marked != 1:  # can't happen under the write lock; a reply never lands without it
            raise LedgerError(f"{question_id} changed while it was being answered")
        _record_in_txn(conn, run_id, request_id, request_kind, request_result, reply, default={"mail_id": reply.id})
        return reply


@_read_only
def list_unread(run_id: str, recipient: str, *, runs_root: str | Path | None = None) -> list[MailRecord]:
    """Mail filed to `recipient` not yet read (mark_read()'d) -- delivered or not. Filters on
    exactly (run_id, to_, read_at) -- `idx_mail_unread`'s own column order (#038 O1 S3 nit),
    confirmed with EXPLAIN QUERY PLAN in tests/test_orchestration_ledger.py."""
    _validate_run_id(run_id)
    conn = _conn(runs_root)
    _check_run_exists(conn, run_id)
    order = _NUMERIC_SUFFIX_ORDER.format(col="id")
    rows = conn.execute(
        f"SELECT * FROM mail WHERE run_id = ? AND to_ = ? AND read_at IS NULL ORDER BY {order}",
        (run_id, recipient),
    ).fetchall()
    return [_row_to_mail(r) for r in rows]


@_read_only
def list_mail(
    run_id: str,
    recipient: str,
    *,
    from_: str | None = None,
    read: bool | None = None,
    runs_root: str | Path | None = None,
) -> list[MailRecord]:
    """#038 O4b: every mail filed to `recipient`, in filing order -- read or not (`read=None`),
    only read ones (`read=True`) or only unread ones (`read=False`, the same set as
    list_unread()), optionally only from `from_`. A relaunched worker's brief repeats the
    orchestrator's mail its previous session had already read (decision 11)."""
    _validate_run_id(run_id)
    conn = _conn(runs_root)
    _check_run_exists(conn, run_id)
    where = ["run_id = ?", "to_ = ?"]
    params: list = [run_id, recipient]
    if from_ is not None:
        where.append("from_ = ?")
        params.append(from_)
    if read is True:
        where.append("read_at IS NOT NULL")
    elif read is False:
        where.append("read_at IS NULL")
    order = _NUMERIC_SUFFIX_ORDER.format(col="id")
    rows = conn.execute(
        f"SELECT * FROM mail WHERE {' AND '.join(where)} ORDER BY {order}", tuple(params)
    ).fetchall()
    return [_row_to_mail(r) for r in rows]


def mark_delivered(
    run_id: str, recipient: str, mail_id: str, *, runs_root: str | Path | None = None
) -> MailRecord:
    """Sets `delivered_at` if it isn't already (idempotent: a redelivery after a resume does not
    push a later timestamp over the first one). Separate from mark_read() -- a delivered message
    stays in the unread listing until the recipient actually reads it."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        row = conn.execute(
            "SELECT * FROM mail WHERE run_id = ? AND id = ? AND to_ = ?", (run_id, mail_id, recipient)
        ).fetchone()
        if row is None:
            raise LedgerError(f"unknown mail {mail_id!r} for {recipient!r}")
        record = _row_to_mail(row)
        if record.delivered_at is None:
            record = dataclasses.replace(record, delivered_at=_now_iso())
            conn.execute(
                "UPDATE mail SET delivered_at = ? WHERE run_id = ? AND id = ?",
                (record.delivered_at, run_id, mail_id),
            )
        return record


def mark_read(run_id: str, recipient: str, mail_id: str, *, runs_root: str | Path | None = None) -> MailRecord:
    """Sets `read_at` (and `delivered_at`, if somehow not already set -- reading implies delivery).
    Nothing is ever deleted or moved; the row's `read_at` column is simply set. Raises for an
    unknown mail id, or one already read -- mirroring the old "moved out of the unread listing"
    contract so a double mark_read() is still detectable as a caller bug."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        row = conn.execute(
            "SELECT * FROM mail WHERE run_id = ? AND id = ? AND to_ = ?", (run_id, mail_id, recipient)
        ).fetchone()
        if row is None:
            raise LedgerError(f"unknown or already-read mail {mail_id!r} for {recipient!r}")
        record = _row_to_mail(row)
        if record.read_at is not None:
            raise LedgerError(f"unknown or already-read mail {mail_id!r} for {recipient!r}")
        now = _now_iso()
        updated = dataclasses.replace(record, read_at=now, delivered_at=record.delivered_at or now)
        conn.execute(
            "UPDATE mail SET read_at = ?, delivered_at = ? WHERE run_id = ? AND id = ?",
            (updated.read_at, updated.delivered_at, run_id, mail_id),
        )
        return updated


# ---------------------------------------------------------------------------
# Notifications (plan Q6): "Everything goes to the Chat panel. At urgency >= attention, also a
# tray toast and the ambient status pill." This is the NotificationRecord store only.
# ---------------------------------------------------------------------------


def notify(
    run_id: str,
    text: str,
    *,
    urgency: str = "info",
    channel: str = "run",
    runs_root: str | Path | None = None,
) -> NotificationRecord:
    """Files a NotificationRecord and mirrors it to events / the transcript. Defaults to
    channel="run" (plan Q6: "everything goes to the Chat panel") -- unlike file_mail()'s "mail"
    default, a notification is meant for the user, not routed agent-to-agent chatter.

    #038 O4a (decision 6): accepted on a run that has ended (DONE/FAILED/CANCELLED), so teardown
    after stop_run/end_run can still tell the user about kept claims or pending cleanup. Still
    refused on a legacy (imported) run. file_mail() stays ACTIVE-only."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_not_legacy(conn, run_id)
        notification_id = _next_seq_id(conn, run_id, "notifications", "NOTIFY", 3)
        record = NotificationRecord(
            id=notification_id, text=text, urgency=urgency, created_at=_now_iso(), channel=channel
        )
        conn.execute(
            "INSERT INTO notifications (run_id, id, text, urgency, created_at, read_at, channel) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, notification_id, text, urgency, record.created_at, None, channel),
        )
        _insert_event(conn, run_id, "status", f"notify ({urgency}): {text}")
        _insert_message(conn, run_id, "system", text, channel=channel)
        return record


@_read_only
def list_notifications(
    run_id: str, *, runs_root: str | Path | None = None, _conn_=None
) -> list[NotificationRecord]:
    _validate_run_id(run_id)
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    _check_run_exists(conn, run_id)
    order = _NUMERIC_SUFFIX_ORDER.format(col="id")
    rows = conn.execute(
        f"SELECT * FROM notifications WHERE run_id = ? ORDER BY {order}", (run_id,)
    ).fetchall()
    return [_row_to_notification(r) for r in rows]


@dataclasses.dataclass(frozen=True)
class NewNotification:
    """#038 O7 (decision 1): a notification as `read_new_notifications` returns it -- the row's
    implicit `rowid` (the app-wide cursor, across runs), its run and the record."""

    rowid: int
    run_id: str
    notification: NotificationRecord


@_read_only
def read_new_notifications(
    after_rowid: int = 0, *, runs_root: str | Path | None = None, _conn_=None
) -> tuple[list[NewNotification], int]:
    """#038 O7 (decision 1): every notification of every run whose rowid is above `after_rowid`,
    oldest first, and the cursor to pass next time (the highest rowid returned, or `after_rowid`
    unchanged). The `notifications` table's implicit rowid only grows (nothing is ever deleted),
    so a poller that keeps the cursor sees each notification once."""
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    rows = conn.execute(
        "SELECT rowid AS notification_rowid, * FROM notifications WHERE rowid > ? ORDER BY rowid",
        (int(after_rowid),),
    ).fetchall()
    found = [
        NewNotification(rowid=r["notification_rowid"], run_id=r["run_id"], notification=_row_to_notification(r))
        for r in rows
    ]
    return found, (found[-1].rowid if found else int(after_rowid))


@_read_only
def notification_rowid_max(*, runs_root: str | Path | None = None, _conn_=None) -> int:
    """#038 O7 (decision 1): the highest notification rowid now (0 when there are none) -- the
    cursor an app starts from, so notices from before its launch are never shown again."""
    conn = _conn_ if _conn_ is not None else _conn(runs_root)
    return int(conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM notifications").fetchone()[0])


def mark_notifications_read(run_id: str, *, runs_root: str | Path | None = None) -> int:
    """#038 O7 (decision 7): sets `read_at` on every unread notification of `run_id` (the
    dashboard has shown the run). Allowed on an ended or legacy run: it only records that the
    user has seen them. Returns how many were marked."""
    _validate_run_id(run_id)
    with _write_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        return conn.execute(
            "UPDATE notifications SET read_at = ? WHERE run_id = ? AND read_at IS NULL", (_now_iso(), run_id),
        ).rowcount


# ---------------------------------------------------------------------------
# Snapshot / replay
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class RunState:
    run: RunRecord
    tasks: dict[str, TaskRecord]
    workers: dict[str, WorkerRecord]
    events: list[EventRecord]
    approvals: dict[str, ApprovalRecord]
    messages: list[ChatMessageRecord]


@_read_only
def snapshot(run_id: str, *, runs_root: str | Path | None = None) -> RunState:
    """#038 O1 S3 (S3): one point-in-time read across six tables, wrapped in a single deferred
    read transaction (_read_txn()) -- without it, each of the calls below is its own implicit
    autocommit-mode read (this module's default, isolation_level=None) and could each see a
    *different* commit if a writer runs between them, e.g. a worker whose task is still PENDING
    in the task list this call already fetched a moment earlier."""
    with _read_txn(runs_root) as conn:
        return RunState(
            run=get_run(run_id, runs_root=runs_root, _conn_=conn),
            tasks={t.id: t for t in list_tasks(run_id, runs_root=runs_root, _conn_=conn)},
            workers={w.worker_id: w for w in list_workers(run_id, runs_root=runs_root, _conn_=conn)},
            events=list_events(run_id, runs_root=runs_root, _conn_=conn),
            approvals={a.approval_id: a for a in list_approvals(run_id, runs_root=runs_root, _conn_=conn)},
            messages=list_messages(run_id, runs_root=runs_root, _conn_=conn),
        )


def replay(run_id: str, *, runs_root: str | Path | None = None) -> RunState:
    """Reconstruct run state after a crash or restart.

    Every ledger record already holds latest-state (not a delta), so replay is a snapshot read:
    there is no separate event-sourced reconstruction to run. state.py calls this on
    `attach(run_id)` and then follows events/messages by seq for new activity.
    """
    return snapshot(run_id, runs_root=runs_root)


@dataclasses.dataclass
class RefreshState:
    """#038 O1 S3 (S3): everything OrchestrationState.refresh() needs from one point in time --
    see read_for_refresh()."""
    run: RunRecord
    tasks: dict[str, TaskRecord]
    workers: dict[str, WorkerRecord]
    approvals: dict[str, ApprovalRecord]
    new_events: list[EventRecord]
    event_seq: int
    new_messages: list[ChatMessageRecord]
    message_seq: int


@_read_only
def read_for_refresh(
    run_id: str,
    event_after_seq: int,
    message_after_seq: int,
    *,
    runs_root: str | Path | None = None,
) -> RefreshState:
    """#038 O1 S3 (S3): the one point-in-time read behind OrchestrationState.refresh()'s poll --
    run/tasks/workers/approvals plus new events/messages since the caller's own cursors, all
    inside one deferred read transaction (_read_txn()), same rationale as snapshot(): under a
    concurrent spawn loop (a task moving PENDING -> IN_PROGRESS together with its worker's
    creation, both in one transaction() call), six separate autocommit-mode reads could otherwise
    straddle that commit and show the task still PENDING alongside a worker that already exists,
    or vice versa."""
    _validate_run_id(run_id)
    with _read_txn(runs_root) as conn:
        _check_run_exists(conn, run_id)
        run = get_run(run_id, runs_root=runs_root, _conn_=conn)
        tasks = {t.id: t for t in list_tasks(run_id, runs_root=runs_root, _conn_=conn)}
        workers = {w.worker_id: w for w in list_workers(run_id, runs_root=runs_root, _conn_=conn)}
        approvals = {a.approval_id: a for a in list_approvals(run_id, runs_root=runs_root, _conn_=conn)}
        new_events, event_seq = read_new_events(
            run_id, event_after_seq, runs_root=runs_root, _conn_=conn
        )
        new_messages, message_seq = read_new_messages(
            run_id, message_after_seq, runs_root=runs_root, _conn_=conn
        )
        return RefreshState(
            run=run, tasks=tasks, workers=workers, approvals=approvals,
            new_events=new_events, event_seq=event_seq,
            new_messages=new_messages, message_seq=message_seq,
        )


# ---------------------------------------------------------------------------
# Post-mortem export (HANDOFF_038_O1_sqlite.md step S2): with the per-record JSON gone, there is
# no longer a directory a human (or another tool) can just `cat`/browse to see one run's state --
# `python -m src.orchestration.ledger dump <run_id> [--runs-root ...]` prints (or writes) an
# equivalent readable JSON dump. Read-only; makes no writes.
# ---------------------------------------------------------------------------


def _to_jsonable(obj):
    """dataclasses.asdict() already recurses into nested dataclasses/lists/dicts, but it leaves
    Enum fields (status, state, ...) as Enum instances, which json.dumps() can't serialize -- walk
    the result and swap every Enum for its `.value`."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        obj = dataclasses.asdict(obj)
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, Enum):
        return obj.value
    return obj


def _dump_run_impl(conn: sqlite3.Connection, run_id: str) -> dict:
    """The shared dump body: run, tasks, workers, events, chat messages, approvals, every piece of
    mail (any sender/recipient, read or not -- snapshot()'s RunState doesn't carry mail/
    notifications, since state.py's projection doesn't need them) and notifications, all read
    against the one `conn` the caller supplies (either dump_run()'s own _read_txn(), or the CLI's
    dedicated read-only connection below)."""
    _check_run_exists(conn, run_id)
    order = _NUMERIC_SUFFIX_ORDER.format(col="id")
    mail_rows = conn.execute(f"SELECT * FROM mail WHERE run_id = ? ORDER BY {order}", (run_id,)).fetchall()
    return {
        "run": _to_jsonable(get_run(run_id, _conn_=conn)),
        "tasks": [_to_jsonable(t) for t in list_tasks(run_id, _conn_=conn)],
        "workers": [_to_jsonable(w) for w in list_workers(run_id, _conn_=conn)],
        "events": [_to_jsonable(e) for e in list_events(run_id, _conn_=conn)],
        "messages": [_to_jsonable(m) for m in list_messages(run_id, _conn_=conn)],
        "approvals": [_to_jsonable(a) for a in list_approvals(run_id, _conn_=conn)],
        "mail": [_to_jsonable(_row_to_mail(r)) for r in mail_rows],
        "notifications": [_to_jsonable(n) for n in list_notifications(run_id, _conn_=conn)],
    }


@_read_only
def dump_run(run_id: str, *, runs_root: str | Path | None = None) -> dict:
    """A JSON-serializable snapshot of one run's full state (see _dump_run_impl()). Read-only,
    and -- like snapshot() -- one point-in-time read (#038 O1 S3 S3), via the ordinary
    (read-write-capable, but this call only ever reads) connection cache the rest of this module
    shares. The CLI below opens its own dedicated read-only connection instead."""
    _validate_run_id(run_id)
    with _read_txn(runs_root) as conn:
        return _dump_run_impl(conn, run_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.orchestration.ledger")
    subparsers = parser.add_subparsers(dest="command", required=True)

    dump_parser = subparsers.add_parser("dump", help="dump one run's full ledger state as readable JSON")
    dump_parser.add_argument("run_id")
    dump_parser.add_argument("--runs-root", default=None, help="defaults to %%LOCALAPPDATA%%\\ShadowCursor")
    dump_parser.add_argument("--out", default=None, help="write to this file instead of stdout")

    args = parser.parse_args(argv)
    if args.command == "dump":
        # #038 O1 S3 nits: the dump CLI never creates or writes to the database it's inspecting
        # (sqlite3.connect() against a normal path would silently create an empty file/schema if
        # none existed yet -- exactly wrong for a post-mortem tool) and opens it read-only via a
        # `file:...?mode=ro` URI; a missing database or an unwritable --out path is reported as a
        # plain message, not a traceback.
        try:
            _validate_run_id(args.run_id)
        except LedgerError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        path = db_path(args.runs_root)
        if not path.exists():
            print(f"error: no database found at {path}", file=sys.stderr)
            return 1
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error as e:
            print(f"error: failed to open {path} read-only: {e}", file=sys.stderr)
            return 1
        try:
            conn.execute("BEGIN")
            try:
                data = _dump_run_impl(conn, args.run_id)
            finally:
                conn.rollback()
        except (LedgerError, sqlite3.Error) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        finally:
            conn.close()
        text = json.dumps(data, indent=2, sort_keys=True)
        if args.out:
            try:
                Path(args.out).write_text(text, encoding="utf-8")
            except OSError as e:
                print(f"error: could not write {args.out}: {e}", file=sys.stderr)
                return 1
        else:
            print(text)
        return 0
    return 1  # pragma: no cover -- argparse's `required=True` already refuses anything else


if __name__ == "__main__":
    raise SystemExit(main())
