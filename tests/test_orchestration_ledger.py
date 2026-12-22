"""
SQLite-backed orchestration ledger (src/orchestration/ledger.py, #038 O1 step 1). No Qt, no CLI
needed. Run: python -m pytest tests/test_orchestration_ledger.py
"""

import dataclasses
import json
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.orchestration import ledger, policy
from ledger_test_helpers import close_task_for_tests
from src.orchestration.models import (
    ApprovalStatus,
    derive_blocked_task_ids,
    RunRecord,
    RunStatus,
    TaskRecord,
    TaskStatus,
    TransitionSource,
    WorkerRecord,
    WorkerState,
)

pytestmark = pytest.mark.medium


def _create_working_worker(run_id, worker_id, runs_root, *, name=None, role="author", task_ids=None):
    """O1 fix step F1 SF1: upsert_worker() no longer creates a worker -- creation is
    transition()'s (None -> STARTING) edge, inside a transaction (the future spawn compare-and-
    set). Tests that just need *a* WORKING worker on disk go through the real edges here rather
    than constructing a WorkerRecord by hand and upserting it."""
    ledger.transition(
        run_id, "worker", [worker_id], expect=None, to=WorkerState.STARTING,
        source=TransitionSource.TOOL, name=name or worker_id, role=role,
        task_ids=list(task_ids or []), runs_root=runs_root,
    )
    return ledger.transition(
        run_id, "worker", [worker_id], expect=WorkerState.STARTING, to=WorkerState.WORKING,
        source=TransitionSource.PROCESS, runs_root=runs_root,
    )[0]


def test_open_run_allocates_the_database_and_a_run_row(tmp_path):
    run = ledger.open_run("do the thing", engine="claude", runs_root=tmp_path)

    assert run.run_id == "run-0001"
    assert run.engine == "claude"
    assert run.status == RunStatus.ACTIVE
    assert ledger.db_path(tmp_path) == tmp_path / "orchestration.sqlite"
    assert ledger.db_path(tmp_path).is_file()
    assert ledger.get_run(run.run_id, runs_root=tmp_path) == run


def test_db_path_defaults_to_localappdata_shadowcursor(monkeypatch, tmp_path):
    """Plan §3 Q13: `%LOCALAPPDATA%\\ShadowCursor\\orchestration.sqlite` when no runs_root is
    given; `<runs_root>/orchestration.sqlite` when one is (every test)."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert ledger.db_path(None) == tmp_path / "ShadowCursor" / "orchestration.sqlite"
    assert ledger.db_path(tmp_path / "custom") == tmp_path / "custom" / "orchestration.sqlite"


def test_the_schema_declares_the_tables_and_indexes_plan_q13_names(tmp_path):
    ledger.open_run("goal", runs_root=tmp_path)  # forces schema creation
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        # #038 O4a D1: a new database is created at version 1 and walked to _SCHEMA_VERSION
        # (#038 O4b R1: 3; #038 O5a T3: 4; #038 O6 R2: 5; #062 H0: 6; #063 MM11: now 7).
        assert conn.execute("PRAGMA user_version").fetchone()[0] == ledger._SCHEMA_VERSION == 7
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {
            "runs", "tasks", "workers", "events", "messages", "approvals", "mail", "notifications",
            "requests",
        } <= tables
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_mail_unread" in indexes
        assert "idx_mail_rate" in indexes
    finally:
        conn.close()


def test_open_run_allocates_sequential_non_colliding_ids(tmp_path):
    runs = [ledger.open_run(f"goal {i}", runs_root=tmp_path) for i in range(3)]
    assert [r.run_id for r in runs] == ["run-0001", "run-0002", "run-0003"]


def test_transition_cancels_a_run(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.CANCELLED,
        source=TransitionSource.USER, runs_root=tmp_path,
    )
    assert ledger.get_run(run.run_id, runs_root=tmp_path).status == RunStatus.CANCELLED


def test_update_run_refuses_a_status_field(tmp_path):
    """#038 O1 step 3: the generic writers lose their status argument -- status moves only
    through transition()."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_run(run.run_id, status=RunStatus.DONE, runs_root=tmp_path)


def test_update_run_refuses_its_own_identity_field_via_transaction(tmp_path):
    """Review item: "identity keys are refused in every field update, including update_run,
    whose guard is missing today." update_run()'s own signature (`run_id` is a named positional
    parameter, not part of **fields) means Python itself already refuses `update_run(run.run_id,
    run_id="run-9999", ...)` with a TypeError before this module's code ever runs -- there is no
    reachable bypass through that function to test. ledger.py still calls
    `_refuse_identity_keys("run", fields, "update_run()")` there for defense in depth (consistent
    with every other generic writer) in case that signature ever changes. What *is* reachable
    through the public API is the same identity-key guard applied to a `run`-kind transaction()
    field op, whose `fields` dict has no such Python-level protection -- covered here."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.transaction(
            run.run_id,
            [{"kind": "run", "ids": [run.run_id], "fields": {"run_id": "run-9999"}}],
            source=TransitionSource.TOOL, runs_root=tmp_path,
        )
    assert ledger.get_run(run.run_id, runs_root=tmp_path).run_id == run.run_id


def test_open_task_allocates_next_id_never_caller_chosen(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    t1 = ledger.open_task(run.run_id, "first", runs_root=tmp_path)
    t2 = ledger.open_task(run.run_id, "second", runs_root=tmp_path)

    assert t1.id == "TASK-001"
    assert t2.id == "TASK-002"
    assert t1.status == TaskStatus.PENDING


def test_open_task_id_allocation_never_collides_under_a_thread_pool(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)

    def make(i):
        return ledger.open_task(run.run_id, f"task {i}", runs_root=tmp_path)

    with ThreadPoolExecutor(max_workers=16) as pool:
        records = list(pool.map(make, range(50)))

    ids = [r.id for r in records]
    assert len(set(ids)) == 50
    assert sorted(ids) == [f"TASK-{n:03d}" for n in range(1, 51)]
    assert len(ledger.list_tasks(run.run_id, runs_root=tmp_path)) == 50


def test_claim_task_has_exactly_one_winner_across_concurrent_claimers(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "contested", runs_root=tmp_path)

    def try_claim(worker_id):
        return ledger.claim_task(run.run_id, task.id, worker_id, runs_root=tmp_path)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(try_claim, [f"worker-{i}" for i in range(20)]))

    assert results.count(True) == 1
    claimed = ledger.get_task(run.run_id, task.id, runs_root=tmp_path)
    assert claimed.status == TaskStatus.IN_PROGRESS
    assert claimed.worker_id is not None


def test_claim_task_refuses_an_already_terminal_task(tmp_path):
    """Round 2 review: claim_task bypassed the terminal guard added to close_task/cancel_task --
    an agent-callable MCP tool (plan Component 6, Phase 5) could resurrect a finished task."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "done", runs_root=tmp_path)

    assert ledger.claim_task(run.run_id, task.id, "worker-x", runs_root=tmp_path) is False
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.COMPLETE


def test_claim_task_refuses_a_blocked_task(tmp_path):
    """TaskStatus has no stored BLOCKED member (plan §2: derived, never stored) -- claim_task
    recomputes it inline (ledger._is_blocked -> models.derive_blocked_task_ids) instead of
    reading a persisted flag, so the refusal itself is unweakened; only the *stored* status
    changes (see the PENDING assertion below, was BLOCKED before #038 O1 step 2)."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    base = ledger.open_task(run.run_id, "base", runs_root=tmp_path)
    dependent = ledger.open_task(run.run_id, "dependent", depends_on=[base.id], runs_root=tmp_path)
    ledger.claim_task(run.run_id, base.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, base.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)
    assert ledger.get_task(run.run_id, dependent.id, runs_root=tmp_path).status == TaskStatus.PENDING

    assert ledger.claim_task(run.run_id, dependent.id, "worker-x", runs_root=tmp_path) is False


def test_claim_task_returns_false_for_an_unknown_task_id(tmp_path):
    """#051 item 3: the docstring promised "never raises" but an unknown id raised past it --
    fixed by returning False like every other refusal."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    assert ledger.claim_task(run.run_id, "TASK-999", "worker-x", runs_root=tmp_path) is False


def test_claim_task_returns_false_rather_than_raising_when_already_claimed(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    assert ledger.claim_task(run.run_id, task.id, "worker-a", runs_root=tmp_path) is True
    assert ledger.claim_task(run.run_id, task.id, "worker-b", runs_root=tmp_path) is False


def test_close_task_and_cancel_task_never_delete_the_record(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    done = ledger.open_task(run.run_id, "done me", runs_root=tmp_path)
    cancelled = ledger.open_task(run.run_id, "cancel me", runs_root=tmp_path)

    ledger.claim_task(run.run_id, done.id, "w-run-0001-1", runs_root=tmp_path)  # close needs IN_PROGRESS
    close_task_for_tests(run.run_id, done.id, "shipped it", runs_root=tmp_path)
    ledger.cancel_task(run.run_id, cancelled.id, "no longer needed", runs_root=tmp_path)  # legal from PENDING too

    remaining = {t.id: t for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    assert remaining[done.id].status == TaskStatus.COMPLETE
    assert remaining[done.id].outcome == "shipped it"
    assert remaining[cancelled.id].status == TaskStatus.CANCELLED
    assert remaining[cancelled.id].outcome == "no longer needed"
    assert set(remaining) == {done.id, cancelled.id}


def test_ready_tasks_respects_depends_on(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    base = ledger.open_task(run.run_id, "base", runs_root=tmp_path)
    dependent = ledger.open_task(run.run_id, "dependent", depends_on=[base.id], runs_root=tmp_path)
    independent = ledger.open_task(run.run_id, "independent", runs_root=tmp_path)

    ready_ids = {t.id for t in ledger.ready_tasks(run.run_id, runs_root=tmp_path)}
    assert ready_ids == {base.id, independent.id}

    ledger.claim_task(run.run_id, base.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, base.id, "base done", runs_root=tmp_path)
    ready_ids = {t.id for t in ledger.ready_tasks(run.run_id, runs_root=tmp_path)}
    assert ready_ids == {dependent.id, independent.id}


def test_ready_tasks_excludes_claimed_or_running_tasks(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)

    assert ledger.ready_tasks(run.run_id, runs_root=tmp_path) == []


def test_append_event_seq_is_monotonic_and_ordered(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    e1 = ledger.append_event(run.run_id, "plan", "planned the work", runs_root=tmp_path)
    e2 = ledger.append_event(run.run_id, "decision", "declined fan-out", runs_root=tmp_path)
    e3 = ledger.append_event(run.run_id, "tool", "ran pytest", runs_root=tmp_path)

    assert [e.seq for e in (e1, e2, e3)] == [1, 2, 3]
    events = ledger.list_events(run.run_id, runs_root=tmp_path)
    assert [e.text for e in events] == ["planned the work", "declined fan-out", "ran pytest"]


def test_append_event_rejects_unknown_category(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.append_event(run.run_id, "gossip", "nope", runs_root=tmp_path)


def test_upsert_worker_refuses_to_create_a_worker(tmp_path):
    """O1 fix step F1 SF1: upsert_worker() "refuses to create a worker (creation is the
    (None -> STARTING) edge, inside a transaction)" -- there is no unrestricted creation path any
    more, even before the O4a spawn compare-and-set exists to be the real caller."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    worker = WorkerRecord(worker_id="w-run-0001-1", name="Web Researcher", role="researcher",
                           state=WorkerState.WORKING)
    with pytest.raises(ledger.LedgerError):
        ledger.upsert_worker(run.run_id, worker, runs_root=tmp_path)
    assert ledger.list_workers(run.run_id, runs_root=tmp_path) == []


def test_upsert_worker_updates_identity_fields_on_an_existing_record(tmp_path):
    """remove_worker() is deleted in #038 O1 step 3 (AGENTS.md: nothing is ever deleted); this
    test now only covers upsert_worker's own contract -- identity fields (name/role) on a record
    that already exists (created the real way, through transition())."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    created = _create_working_worker(run.run_id, "w-run-0001-1", tmp_path, name="Web Researcher", role="researcher")
    assert [w.worker_id for w in ledger.list_workers(run.run_id, runs_root=tmp_path)] == ["w-run-0001-1"]

    renamed = dataclasses.replace(created, name="Renamed")
    ledger.upsert_worker(run.run_id, renamed, runs_root=tmp_path)
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).name == "Renamed"


def test_upsert_worker_refuses_to_change_lifecycle_state_on_an_existing_record(tmp_path):
    """#038 O1 step 3: the generic writers lose their status argument -- a worker's `state` moves
    only through transition(), closing the bug the plan names directly ("worker.py's stdout
    thread overwrites whole records today (B2)")."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    worker = _create_working_worker(run.run_id, "w-run-0001-1", tmp_path, name="n", role="author")

    moved = dataclasses.replace(worker, state=WorkerState.CLOSED)
    with pytest.raises(ledger.LedgerError):
        ledger.upsert_worker(run.run_id, moved, runs_root=tmp_path)
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.WORKING


def test_upsert_worker_refuses_to_change_other_lifecycle_fields_on_an_existing_record(tmp_path):
    """O1 fix step F1 SF1 widens the refusal from just `state` to the whole lifecycle surface:
    stop_requested, task_ids, branch, worktree_path, engine -- these move only through
    transition()/transaction() (or, for stop_requested, request_stop())."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    worker = _create_working_worker(
        run.run_id, "w-run-0001-1", tmp_path, name="n", role="author", task_ids=["TASK-001"]
    )

    for field, value in [
        ("stop_requested", True),
        ("task_ids", ["TASK-999"]),
        ("branch", "claim/TASK-001"),
        ("worktree_path", "C:/tmp/worktree"),
        ("engine", "agy"),
    ]:
        with pytest.raises(ledger.LedgerError):
            ledger.upsert_worker(run.run_id, dataclasses.replace(worker, **{field: value}), runs_root=tmp_path)
        unchanged = ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path)
        assert getattr(unchanged, field) == getattr(worker, field)


def test_request_stop_sets_stop_requested_and_a_stale_copy_cannot_undo_it(tmp_path):
    """O1 fix step F1 SF1: request_stop() "a field-level setter under the lock that logs an
    event, and that a stale copy can't undo" -- upsert_worker() refuses stop_requested outright
    (see the lifecycle-fields test above), so a caller holding an old WorkerRecord from before the
    stop can no longer pass it back through upsert_worker() and silently clear the flag."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    worker = _create_working_worker(run.run_id, "w-run-0001-1", tmp_path, name="n", role="author")
    assert worker.stop_requested is False

    stopped = ledger.request_stop(run.run_id, "w-run-0001-1", source=TransitionSource.USER, runs_root=tmp_path)
    assert stopped.stop_requested is True
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).stop_requested is True

    # A stale, pre-stop copy of the record can no longer be used to undo it.
    with pytest.raises(ledger.LedgerError):
        ledger.upsert_worker(run.run_id, worker, runs_root=tmp_path)
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).stop_requested is True

    status_events = [e for e in ledger.list_events(run.run_id, runs_root=tmp_path) if "stop requested" in e.text]
    assert len(status_events) == 1


def test_approval_round_trip(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    approval_id = ledger.request_approval(
        run.run_id, "git push origin main", "writes to a shared remote", "w-run-0001-1", runs_root=tmp_path
    )

    pending = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)
    assert pending.status == ApprovalStatus.WAITING

    resolved = ledger.resolve_approval(
        run.run_id, approval_id, ApprovalStatus.APPROVED, scope="once", runs_root=tmp_path
    )
    assert resolved.status == ApprovalStatus.APPROVED
    assert resolved.resolved_at is not None
    assert ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path) == resolved


def test_append_message_ordering(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.append_message(run.run_id, "operator", "go ahead", role="user", runs_root=tmp_path)
    ledger.append_message(run.run_id, "orchestrator", "on it", runs_root=tmp_path)

    messages = ledger.list_messages(run.run_id, runs_root=tmp_path)
    assert [m.text for m in messages] == ["go ahead", "on it"]
    assert [m.seq for m in messages] == [1, 2]


def test_snapshot_and_replay_are_identical(tmp_path):
    run = ledger.open_run("build the widget", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "step one", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    _create_working_worker(run.run_id, "w-run-0001-1", tmp_path, name="Author", role="author")
    ledger.append_event(run.run_id, "plan", "starting", runs_root=tmp_path)
    approval_id = ledger.request_approval(run.run_id, "rm -rf build/", "cleanup", "w-run-0001-1", runs_root=tmp_path)
    ledger.append_message(run.run_id, "orchestrator", "hello", runs_root=tmp_path)

    live = ledger.snapshot(run.run_id, runs_root=tmp_path)
    rebuilt = ledger.replay(run.run_id, runs_root=tmp_path)

    assert live == rebuilt
    assert rebuilt.tasks[task.id].worker_id == "w-run-0001-1"
    assert rebuilt.approvals[approval_id].status == ApprovalStatus.WAITING


def test_unknown_run_raises_ledger_error(tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.get_run("run-9999", runs_root=tmp_path)


def test_unknown_task_raises_ledger_error(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.get_task(run.run_id, "TASK-999", runs_root=tmp_path)


# ---------------------------------------------------------------------------
# #038 O1 S1 (the SQLite storage swap): seq/id allocation is a live `SELECT` against the database
# on every call, not a process-memory cache re-derived from a file scan -- so there is no cache to
# go stale across a "process restart", and no id-reuse hazard from a deleted run directory (a run
# row is never deleted; see test_open_run_never_reuses_an_id below). What these tests now cover:
# that seq allocation is correct across a simulated reconnect (a fresh thread-local connection,
# standing in for a real process restart), and that ids only ever grow.
# ---------------------------------------------------------------------------


def test_seq_allocation_is_correct_after_a_simulated_reconnect(tmp_path):
    """No in-memory cache survives a process restart to go stale, because there is no in-memory
    cache: _next_seq() reads MAX(seq) straight from the database every time. Dropping this
    thread's cached connection and reopening stands in for what a real restart would do."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.append_event(run.run_id, "plan", "one", runs_root=tmp_path)
    ledger.append_event(run.run_id, "plan", "two", runs_root=tmp_path)

    ledger._LOCAL.conns.clear()  # drop this thread's connection; the next call reopens it fresh

    third = ledger.append_event(run.run_id, "plan", "three", runs_root=tmp_path)
    assert third.seq == 3
    assert [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path)] == [
        "one", "two", "three",
    ]


def test_open_run_never_reuses_an_id_since_nothing_is_deleted(tmp_path):
    """AGENTS.md invariant, now enforced by the schema itself: a run row is never deleted, so
    open_run()'s `COUNT(*) + 1` allocation only ever grows -- there is no directory to remove and
    no id-reuse hazard to guard against (the JSON version's #051 item 4 fix)."""
    first = ledger.open_run("goal one", runs_root=tmp_path)
    second = ledger.open_run("goal two", runs_root=tmp_path)
    assert [first.run_id, second.run_id] == ["run-0001", "run-0002"]

    third = ledger.open_run("goal three", runs_root=tmp_path)
    assert third.run_id == "run-0003"
    # Every earlier run is still readable -- nothing about allocating a new one touched it.
    assert ledger.get_run(first.run_id, runs_root=tmp_path).goal == "goal one"


def test_release_claim_is_deleted(tmp_path):
    """O1 fix step F1 SF8: "delete release_claim" -- the step-1 `.claim` marker file it cleaned up
    is already gone (retired in O1 step 3), and nothing in this codebase calls it any more."""
    assert not hasattr(ledger, "release_claim")


def test_claiming_again_after_a_process_source_revert_supports_retry(tmp_path):
    """Blocker 3 (retitled #038 O1 step 3): a task can be claimed again after being returned to
    PENDING. Previously this used release_claim() to free the step-1 `.claim` marker file; that
    marker and release_claim's real work are retired in step 3 (transition()'s own
    compare-and-set, under the process-wide ledger lock, already makes claim_task's "exactly one
    winner" guarantee -- see ledger.claim_task's docstring). What "releases" a claim now is a
    legal transition back to PENDING -- here, the process-source revert plan §2 specifies for a
    failed spawn (IN_PROGRESS -> PENDING). release_claim() itself is deleted in O1 fix step F1
    SF8 (see test_release_claim_is_deleted above); there is nothing left to call here."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "flaky", runs_root=tmp_path)

    assert ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path) is True
    assert ledger.claim_task(run.run_id, task.id, "worker-2", runs_root=tmp_path) is False

    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.PENDING,
        source=TransitionSource.PROCESS, worker_id=None, assignee=None, runs_root=tmp_path,
    )

    assert ledger.claim_task(run.run_id, task.id, "worker-3", runs_root=tmp_path) is True
    claimed = ledger.get_task(run.run_id, task.id, runs_root=tmp_path)
    assert claimed.worker_id == "worker-3"


# retry_task() is deleted in #038 O1 step 3 (plan §4 Component A: "a retry is a new task", left
# to planner.py in O2). Its two tests are gone with it; see
# test_orchestration_ledger.py::test_a_retried_dependency_leaves_its_dependent_pending_not_ready
# below for the replacement, modelling a retry directly against open_task()/update_task().


def test_close_task_refuses_to_silently_overwrite_a_terminal_outcome(tmp_path):
    """Should-fix 6: TERMINAL_TASK_STATUSES was defined but never enforced, so a second close
    silently destroyed the first attempt's diagnosis. #038 O1 step 3: close_task now goes through
    transition(), so a task must be IN_PROGRESS (claimed) before it can close at all, and the old
    ad hoc terminal guard is just the compare-and-set's `expect` check -- IllegalTransition (a
    LedgerError subclass) instead of a bespoke message."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "first outcome", runs_root=tmp_path)

    with pytest.raises(ledger.LedgerError):
        close_task_for_tests(run.run_id, task.id, "OVERWRITTEN", runs_root=tmp_path)

    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).outcome == "first outcome"


def test_cancel_task_refuses_to_silently_overwrite_a_terminal_outcome(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "done first", runs_root=tmp_path)

    with pytest.raises(ledger.LedgerError):
        ledger.cancel_task(run.run_id, task.id, runs_root=tmp_path)

    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).outcome == "done first"


def test_cancel_task_refuses_an_in_progress_task(tmp_path):
    """O1 fix step F1 SF8: cancel_task() is now PENDING-only -- Q11: "an IN_PROGRESS set is
    cancelled only as a whole, through a transaction" (stop_worker's job). A single claimed task
    can no longer be cancelled through this function; see
    test_a_dead_dependency_blocks_rather_than_silently_strands_its_dependent for the transaction
    that replaces it."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)

    with pytest.raises(ledger.IllegalTransition):
        ledger.cancel_task(run.run_id, task.id, runs_root=tmp_path)
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS


def test_update_task_refuses_a_terminal_task(tmp_path):
    """O1 fix step F1 SF2, hard invariant 8: "terminal records keep their outcome forever" --
    update_task() refuses to touch a terminal task at all, even for a planner-only field."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "done", runs_root=tmp_path)

    with pytest.raises(ledger.LedgerError):
        ledger.update_task(run.run_id, task.id, title="renamed after the fact", runs_root=tmp_path)
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).title == "t"


def test_update_task_refuses_lifecycle_fields(tmp_path):
    """O1 fix step F1 SF2: update_task() "allows only planner fields (title, description,
    depends_on, touches, amendments)"; assignee/worker_id/close_intent/outcome/closed_at/retry_of
    move only through transaction()/transition()."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)

    for field, value in [
        ("assignee", "w-run-0001-1"), ("worker_id", "w-run-0001-1"), ("outcome", "done"),
        ("closed_at", "2026-01-01T00:00:00+00:00"), ("retry_of", "TASK-999"),
    ]:
        with pytest.raises(ledger.LedgerError):
            ledger.update_task(run.run_id, task.id, **{field: value}, runs_root=tmp_path)


def test_a_dead_dependency_blocks_rather_than_silently_strands_its_dependent(tmp_path):
    """Should-fix 5: only COMPLETE satisfied a dependency, so a FAILED/CANCELLED dependency made
    ready_tasks() return [] forever with no record of why -- a scheduler would then see "nothing
    ready, nothing running" and report the stalled run as complete.

    #038 O1 step 3: ready_tasks() makes no writes (plan §2: "BLOCKED is derived in the projection,
    never stored"), so the old "work log still records why" assertion is gone -- sync_blocked_
    tasks(), the only thing that ever logged it, is deleted; nothing replaces that log entry in
    this phase. What still holds, unweakened: ready_tasks() never returns the dependent, and the
    *why* is now available on demand from derive_blocked_task_ids() instead of the work log.

    O1 fix step F1 SF8: cancel_task() is now PENDING-only (Q11: an IN_PROGRESS set is cancelled
    only as a whole, through a transaction), so `base` -- claimed, hence IN_PROGRESS -- is
    cancelled here via a transaction (stop_worker's real shape), not cancel_task()."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    base = ledger.open_task(run.run_id, "base", runs_root=tmp_path)
    dependent = ledger.open_task(run.run_id, "dependent", depends_on=[base.id], runs_root=tmp_path)

    ledger.claim_task(run.run_id, base.id, "w-run-0001-1", runs_root=tmp_path)
    ledger.transaction(
        run.run_id,
        [{"kind": "task", "ids": [base.id], "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CANCELLED,
          "fields": {"outcome": "stopped with the worker"}}],
        source=TransitionSource.USER, runs_root=tmp_path,
    )

    assert ledger.ready_tasks(run.run_id, runs_root=tmp_path) == []
    blocked = ledger.get_task(run.run_id, dependent.id, runs_root=tmp_path)
    assert blocked.status == TaskStatus.PENDING
    assert dependent.id in derive_blocked_task_ids(ledger.list_tasks(run.run_id, runs_root=tmp_path))


def test_blocking_is_derived_transitively_across_a_multi_hop_chain(tmp_path):
    """Restores the multi-hop coverage #038 O1 step 2 lost (hand-over note 1): a fails -> b
    blocked -> c blocked, asserted on the *derivation* (models.derive_blocked_task_ids(), and
    claim_task's refusal / ready_tasks()'s exclusion, both backed by it) rather than on a stored
    status or a logged event -- there is no BLOCKED status and no blocked-decision log entry any
    more (both retired with sync_blocked_tasks() in step 3)."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    a = ledger.open_task(run.run_id, "a", runs_root=tmp_path)
    b = ledger.open_task(run.run_id, "b", depends_on=[a.id], runs_root=tmp_path)
    c = ledger.open_task(run.run_id, "c", depends_on=[b.id], runs_root=tmp_path)

    ledger.claim_task(run.run_id, a.id, "worker-a", runs_root=tmp_path)
    close_task_for_tests(run.run_id, a.id, "oops", status=TaskStatus.FAILED, runs_root=tmp_path)

    tasks = ledger.list_tasks(run.run_id, runs_root=tmp_path)
    tasks_by_id = {t.id: t.status for t in tasks}
    assert tasks_by_id[b.id] == TaskStatus.PENDING  # stored status is plain PENDING throughout
    assert tasks_by_id[c.id] == TaskStatus.PENDING

    assert derive_blocked_task_ids(tasks) == {b.id, c.id}  # both derived-blocked, transitively
    assert ledger.claim_task(run.run_id, b.id, "worker-b", runs_root=tmp_path) is False
    assert ledger.claim_task(run.run_id, c.id, "worker-c", runs_root=tmp_path) is False
    assert ledger.ready_tasks(run.run_id, runs_root=tmp_path) == []


def test_a_retried_dependency_leaves_its_dependent_pending_not_ready(tmp_path):
    """retry_task() is deleted (plan §4 Component A: "a retry is a new task"); a retry is modelled
    directly, the way planner.py (O2) is specified to build one: a fresh task via open_task(),
    linked back with a field-only transaction() op setting retry_of (O1 fix step F1 SF2:
    retry_of is a lifecycle field, out of update_task()'s planner-only whitelist -- it moves only
    through transaction()/transition() now). ready_tasks() follows retry_of to the latest attempt
    (plan §2: "a dependency as met when the task or its latest retry is COMPLETE")."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    base = ledger.open_task(run.run_id, "base", runs_root=tmp_path)
    dependent = ledger.open_task(run.run_id, "dependent", depends_on=[base.id], runs_root=tmp_path)
    ledger.claim_task(run.run_id, base.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, base.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)
    assert ledger.get_task(run.run_id, dependent.id, runs_root=tmp_path).status == TaskStatus.PENDING
    assert dependent.id in derive_blocked_task_ids(ledger.list_tasks(run.run_id, runs_root=tmp_path))

    retry = ledger.open_task(run.run_id, "base retry", runs_root=tmp_path)
    ledger.transaction(
        run.run_id, [{"kind": "task", "ids": [retry.id], "fields": {"retry_of": base.id}}],
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    ready_ids = {t.id for t in ledger.ready_tasks(run.run_id, runs_root=tmp_path)}

    # dependent still isn't ready -- it waits on the retry (base's latest attempt) to COMPLETE.
    assert ledger.get_task(run.run_id, dependent.id, runs_root=tmp_path).status == TaskStatus.PENDING
    assert ready_ids == {retry.id}
    # ... and it is no longer derived-blocked: the retry is alive (PENDING, not dead).
    assert dependent.id not in derive_blocked_task_ids(ledger.list_tasks(run.run_id, runs_root=tmp_path))

    ledger.claim_task(run.run_id, retry.id, "worker-2", runs_root=tmp_path)
    close_task_for_tests(run.run_id, retry.id, "fixed", runs_root=tmp_path)  # the retry succeeds

    # Now dependent is ready -- satisfied by base's *retry* reaching COMPLETE, not base itself
    # (base.id, its own status, is still FAILED).
    ready_ids = {t.id for t in ledger.ready_tasks(run.run_id, runs_root=tmp_path)}
    assert dependent.id in ready_ids
    assert ledger.get_task(run.run_id, base.id, runs_root=tmp_path).status == TaskStatus.FAILED


def test_may_fan_out_dependency_arm_never_fires_on_a_real_ready_tasks_output(tmp_path):
    """Should-fix 4: documents (with a real ledger-backed example) that may_fan_out's
    dependency-edge arm cannot trigger when fed ready_tasks()'s own output, since readiness
    already excludes any task with an unresolved dependency. The touches-overlap arm is the one
    that actually explains a declined fan-out in that pipeline."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    base = ledger.open_task(run.run_id, "base", touches=["src/shared.py"], runs_root=tmp_path)
    dependent = ledger.open_task(
        run.run_id, "dependent", depends_on=[base.id], touches=["src/shared.py"], runs_root=tmp_path
    )

    # Only "base" is ready; "dependent" is excluded by readiness itself, not by may_fan_out.
    ready = ledger.ready_tasks(run.run_id, runs_root=tmp_path)
    assert [t.id for t in ready] == [base.id]
    assert policy.may_fan_out(ready) == (True, "")

    ledger.claim_task(run.run_id, base.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, base.id, "done", runs_root=tmp_path)
    sibling = ledger.open_task(run.run_id, "sibling", touches=["src/shared.py"], runs_root=tmp_path)
    ready = ledger.ready_tasks(run.run_id, runs_root=tmp_path)
    assert {t.id for t in ready} == {dependent.id, sibling.id}

    # Now both are ready with no dependency edge between them -- touches overlap is what fires.
    ok, reason = policy.may_fan_out(ready)
    assert ok is False
    assert dependent.id in reason and sibling.id in reason




# ---------------------------------------------------------------------------
# #038 O1 S1 (the SQLite storage swap): the JSON version's quarantine machinery (an unrecognized
# status string moved a record's file to `.corrupt` and logged an event; an empty/truncated file
# did the same) is deleted along with the rest of the JSON layer. Its job -- refusing to store an
# unrecognized status at all -- is now the schema's: every status/state column has a CHECK
# constraint naming exactly the current enum's values, so an attempt to write anything else fails
# at the INSERT/UPDATE, before it is ever readable, rather than being quarantined after the fact.
# Legacy JSON runs (pre-O1 status strings on disk) are imported in S2, not this step -- see
# internal notes §Step S2; there is no JSON to read in S1 at all.
# ---------------------------------------------------------------------------


def test_a_status_outside_the_current_enum_is_refused_by_the_schema_not_quarantined(tmp_path):
    """What the JSON version's per-record quarantine used to catch after the fact, the schema's
    CHECK constraint now refuses outright: a raw SQL write of an unrecognized task status raises
    (wrapped as LedgerError, never a raw sqlite3 error -- see test_sqlite_errors_surface_as_
    ledger_error below), and the good row alongside it is unaffected."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    good = ledger.open_task(run.run_id, "keep me", runs_root=tmp_path)
    conn = ledger._conn(tmp_path)

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tasks (run_id, id, title, status) VALUES (?, ?, ?, ?)",
            (run.run_id, "TASK-999", "bad", "not-a-real-status"),
        )

    tasks = ledger.list_tasks(run.run_id, runs_root=tmp_path)
    assert [t.id for t in tasks] == [good.id]  # the rejected write never landed


def test_sqlite_errors_surface_as_ledger_error(tmp_path, monkeypatch):
    """Module contract: "errors from SQLite surface as LedgerError, never raw sqlite3 errors."
    Forces a real sqlite3.IntegrityError inside a public write's transaction (an update_run() call
    whose write violates the runs.status CHECK constraint) and asserts it comes out as
    LedgerError, not sqlite3.IntegrityError."""
    run = ledger.open_run("goal", runs_root=tmp_path)

    def _bad_update_run(conn, run_id, record):
        conn.execute("UPDATE runs SET status = 'not-a-real-status' WHERE run_id = ?", (run_id,))

    monkeypatch.setattr(ledger, "_update_run_row", _bad_update_run)

    with pytest.raises(ledger.LedgerError) as excinfo:
        ledger.update_run(run.run_id, goal="renamed", runs_root=tmp_path)
    assert not isinstance(excinfo.value, sqlite3.Error)

    monkeypatch.undo()
    # The failed write rolled back -- the run's goal is unchanged.
    assert ledger.get_run(run.run_id, runs_root=tmp_path).goal == "goal"


# ---------------------------------------------------------------------------
# Central id validation (review Q5): every run id ledger.py takes as an argument is checked with
# `fullmatch` against `run-\d{4}` at the API boundary, so a malformed value is refused here with a
# clear LedgerError rather than surfacing as a confusing SQL miss downstream. Worker-id validation
# for paths worker.py/worktree.py build (transcripts, worktrees) lives in those modules, out of
# this step's file list -- see the report.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_run_id", ["run-1", "run-99999", "RUN-0001", "run-0001x", "", "../etc"])
def test_a_malformed_run_id_is_refused_at_the_api_boundary(tmp_path, bad_run_id):
    with pytest.raises(ledger.LedgerError):
        ledger.get_run(bad_run_id, runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.open_task(bad_run_id, "t", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.append_event(bad_run_id, "plan", "x", runs_root=tmp_path)


# ---------------------------------------------------------------------------
# transaction()/transition()'s SQLite atomicity guarantees, replacing the JSON version's hand-
# built crash journal (txn.json + roll-forward): see test_orchestration_transitions.py for
# "an injected failure leaves every record unchanged" and "a connection closed mid-transaction
# without commit leaves nothing behind".
# ---------------------------------------------------------------------------


def test_a_reader_completes_promptly_while_a_writer_holds_a_transaction_open(tmp_path, monkeypatch):
    """The Qt-thread guarantee (plan §3 Q13: "readers never take the Python write lock ... WAL
    snapshots mean they never wait on a writer"). A background thread's write transaction is held
    open (via an injected delay inside the event insert every write already goes through) while
    the main thread does an ordinary read; the read must return promptly, not after the writer
    releases its transaction."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)

    real_insert_event = ledger._insert_event
    writer_in_transaction = threading.Event()
    release_writer = threading.Event()

    def slow_insert_event(conn, *args, **kwargs):
        writer_in_transaction.set()
        release_writer.wait(timeout=2)
        return real_insert_event(conn, *args, **kwargs)

    monkeypatch.setattr(ledger, "_insert_event", slow_insert_event)

    def writer():
        ledger.append_event(run.run_id, "plan", "slow write", runs_root=tmp_path)

    t = threading.Thread(target=writer)
    t.start()
    assert writer_in_transaction.wait(timeout=2), "writer never reached its open transaction"

    start = time.perf_counter()
    read_back = ledger.get_task(run.run_id, task.id, runs_root=tmp_path)
    elapsed = time.perf_counter() - start

    release_writer.set()
    t.join(timeout=2)

    assert read_back.id == task.id
    assert elapsed < 0.5, f"reader blocked for {elapsed * 1000:.0f}ms behind an open writer"


# ---------------------------------------------------------------------------
# Performance (brief-required): open_task, notify, file_mail, list_unread and a refresh()-shaped
# read must each stay well under one frame (16ms) on a run with 100 tasks and 300 mails, so the
# Qt-thread poll (state.py's refresh(), ticking every 500ms) never steals frame budget from the
# 60 FPS overlay. A generous 50ms bound is asserted so this doesn't flake under full-suite load or
# a slow disk; medians are collected and printed (run with `-s` to see them) for the report.
# ---------------------------------------------------------------------------


def test_hot_paths_stay_well_under_one_frame_on_a_100_task_300_mail_run(tmp_path, monkeypatch):
    import statistics

    from src.config import ORCHESTRATION_CONFIG

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", 100_000)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_cap", 100_000)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_window_sec", 3600.0)

    run = ledger.open_run("perf", runs_root=tmp_path)
    for i in range(100):
        ledger.open_task(run.run_id, f"task {i}", runs_root=tmp_path)
    recipient = f"w-{run.run_id}-1"
    for i in range(300):
        ledger.file_mail(run.run_id, "orchestrator", recipient, "note", f"mail {i}", runs_root=tmp_path)

    def _median(fn, reps=25):
        samples = []
        for _ in range(reps):
            start = time.perf_counter()
            fn()
            samples.append(time.perf_counter() - start)
        return statistics.median(samples)

    n = {"i": 0}

    def _open_task():
        n["i"] += 1
        ledger.open_task(run.run_id, f"extra {n['i']}", runs_root=tmp_path)

    def _notify():
        ledger.notify(run.run_id, "status update", runs_root=tmp_path)

    def _file_mail():
        ledger.file_mail(run.run_id, "orchestrator", recipient, "note", "hi", runs_root=tmp_path)

    def _list_unread():
        ledger.list_unread(run.run_id, recipient, runs_root=tmp_path)

    def _refresh_shaped_read():
        ledger.get_run(run.run_id, runs_root=tmp_path)
        ledger.list_tasks(run.run_id, runs_root=tmp_path)
        ledger.list_workers(run.run_id, runs_root=tmp_path)
        ledger.list_approvals(run.run_id, runs_root=tmp_path)
        ledger.read_new_events(run.run_id, 0, runs_root=tmp_path)
        ledger.read_new_messages(run.run_id, 0, runs_root=tmp_path)

    medians = {
        "open_task": _median(_open_task),
        "notify": _median(_notify),
        "file_mail": _median(_file_mail),
        "list_unread": _median(_list_unread),
        "refresh_shaped_read": _median(_refresh_shaped_read),
    }
    print("\n#038 O1 S1 hot-path medians (100 tasks, 300+ mails):")
    for name, seconds in medians.items():
        print(f"  {name}: {seconds * 1000:.2f}ms")

    for name, seconds in medians.items():
        assert seconds < 0.05, f"{name} median was {seconds * 1000:.1f}ms, expected well under 50ms"


# ---------------------------------------------------------------------------
# #038 O1 S3 -- review fixes (Opus review of 7271b84..d7912f1). One regression test per fix.
# ---------------------------------------------------------------------------


def test_write_lock_is_released_when_begin_fails(tmp_path, monkeypatch):
    """B1 (blocker): an outside connection already holding the database (a second app instance, a
    DB browser) used to make a ledger write hang forever -- BEGIN IMMEDIATE raised inside
    __enter__, which never ran __exit__, so _WRITE_LOCK stayed held. Now it raises LedgerError
    promptly and releases the lock, so a write from this same thread afterward still succeeds."""
    monkeypatch.setattr(ledger, "_BUSY_TIMEOUT_SEC", 0.2)
    ledger.open_run("warm up", runs_root=tmp_path)  # creates the db file + this thread's connection
    path = ledger.db_path(tmp_path)

    outside = sqlite3.connect(str(path), timeout=0.1)
    outside.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(ledger.LedgerError):
            ledger.open_run("blocked", runs_root=tmp_path)
    finally:
        outside.rollback()
        outside.close()

    # The lock was released, not left held -- a write now succeeds instead of hanging.
    run = ledger.open_run("after release", runs_root=tmp_path)
    assert run.run_id is not None


def test_a_duplicate_legacy_row_is_skipped_individually_not_the_whole_run(tmp_path):
    """S1: a per-row sqlite3.IntegrityError (two legacy files mapping to the same id) used to blow
    up the whole run's SAVEPOINT in _import_legacy_runs(), silently dropping every other record
    that run had -- not just the bad one."""
    run_dir = tmp_path / "runs" / "run-0001"

    def _write_task(p, tid, title):
        p.write_text(
            json.dumps({
                "id": tid, "title": title, "description": "", "status": "ready",
                "depends_on": [], "touches": [], "worker_id": None, "engine": None,
                "branch": None, "worktree_path": None, "created_at": "2025-01-01T00:00:00+00:00",
                "claimed_at": None, "closed_at": None, "outcome": None, "attempts": 0,
                "assignee": None, "amendments": [], "retry_of": None, "close_intent": None,
            }),
            encoding="utf-8",
        )

    (run_dir / "tasks").mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({
            "run_id": "run-0001", "goal": "g", "engine": "claude", "status": "active",
            "created_at": "2025-01-01T00:00:00+00:00", "closed_at": None, "base_branch": None,
            "spawn_count": 0,
        }),
        encoding="utf-8",
    )
    _write_task(run_dir / "tasks" / "TASK-001.json", "TASK-001", "original")
    _write_task(run_dir / "tasks" / "TASK-001b.json", "TASK-001", "duplicate")  # same id, sorts after
    _write_task(run_dir / "tasks" / "TASK-002.json", "TASK-002", "unrelated")

    run = ledger.get_run("run-0001", runs_root=tmp_path)  # triggers the import
    assert run.legacy is True  # the run itself still imported

    tasks = {t.id: t for t in ledger.list_tasks("run-0001", runs_root=tmp_path)}
    assert tasks.keys() == {"TASK-001", "TASK-002"}
    assert tasks["TASK-001"].title == "original"  # sorts first -- wins the PK

    events = ledger.list_events("run-0001", runs_root=tmp_path)
    skip_texts = " ".join(e.text for e in events if e.category == "status")
    assert "legacy import" in skip_texts and "TASK-001b" in skip_texts


def test_a_skipped_whole_run_is_reported_on_stderr_and_in_meta(tmp_path, capsys):
    """S1: a run whose own run.json can't be parsed has no run row to log an event against --
    reported instead on stderr and as a `meta` table row."""
    good_dir = tmp_path / "runs" / "run-0001"
    good_dir.mkdir(parents=True)
    (good_dir / "run.json").write_text(
        '{"run_id": "run-0001", "goal": "g", "engine": "claude", "status": "active", '
        '"created_at": null, "closed_at": null, "base_branch": null, "spawn_count": 0}',
        encoding="utf-8",
    )
    bad_dir = tmp_path / "runs" / "run-0002"
    bad_dir.mkdir(parents=True)
    (bad_dir / "run.json").write_text("{not json at all", encoding="utf-8")

    ledger.get_run("run-0001", runs_root=tmp_path)  # triggers the import

    err = capsys.readouterr().err
    assert "run-0002" in err

    rows = ledger._conn(tmp_path).execute("SELECT text FROM meta").fetchall()
    assert any("run-0002" in r["text"] for r in rows)


def test_new_run_ids_never_reuse_a_skipped_legacy_runs_number(tmp_path):
    """S1: "allocate new run ids as the highest numeric id + 1, counting legacy folder names on
    disk too" -- run-0002's own run.json is unreadable, so it's skipped entirely and never gets a
    row in `runs`, but its folder name on disk must still count against future allocation."""
    good_dir = tmp_path / "runs" / "run-0001"
    good_dir.mkdir(parents=True)
    (good_dir / "run.json").write_text(
        '{"run_id": "run-0001", "goal": "g", "engine": "claude", "status": "active", '
        '"created_at": null, "closed_at": null, "base_branch": null, "spawn_count": 0}',
        encoding="utf-8",
    )
    bad_dir = tmp_path / "runs" / "run-0002"
    bad_dir.mkdir(parents=True)
    (bad_dir / "run.json").write_text("{not json at all", encoding="utf-8")

    new_run = ledger.open_run("brand new", runs_root=tmp_path)

    assert new_run.run_id == "run-0003"


def test_open_database_is_idempotent(tmp_path, monkeypatch):
    """S2: open_database() connects/creates-schema/imports eagerly, and a second call is a cheap
    no-op -- it must not re-run _get_connection() (and so not re-attempt the schema/import work)
    at all the second time."""
    calls = {"n": 0}
    real_get_connection = ledger._get_connection

    def _counting(path):
        calls["n"] += 1
        return real_get_connection(path)

    monkeypatch.setattr(ledger, "_get_connection", _counting)

    ledger.open_database(tmp_path)
    assert calls["n"] == 1
    ledger.open_database(tmp_path)
    assert calls["n"] == 1  # short-circuited before touching _get_connection again

    run = ledger.open_run("goal", runs_root=tmp_path)
    assert run.run_id == "run-0001"


def test_open_database_surfaces_setup_errors_as_ledger_error_and_recovers(tmp_path, monkeypatch):
    """S2: a connection/schema failure becomes LedgerError, and doesn't leave this runs_root's
    database wedged as "already open" or poisoned by a broken cached connection -- a later,
    ordinary call still succeeds."""
    def _boom(conn, path):
        raise sqlite3.OperationalError("schema boom")

    monkeypatch.setattr(ledger, "_ensure_schema", _boom)
    with pytest.raises(ledger.LedgerError):
        ledger.open_database(tmp_path)
    monkeypatch.undo()

    ledger.open_database(tmp_path)  # must not raise, and must not be treated as already-opened-ok
    run = ledger.open_run("goal", runs_root=tmp_path)
    assert run.run_id == "run-0001"


def test_snapshot_is_one_point_in_time_under_a_concurrent_spawn_loop(tmp_path):
    """S3: snapshot()'s several reads used to be separate autocommit-mode calls -- a concurrent
    writer's spawn transaction (a task PENDING -> IN_PROGRESS together with its worker's creation,
    both in one ledger transaction()) could land between two of them, so a snapshot could show a
    worker that already exists for a task still showing PENDING. Wrapped in one deferred read
    transaction now, that combination is impossible, not just unlikely -- this holds even if the
    race window this test tries to hit isn't."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    tasks = [ledger.open_task(run.run_id, f"t{i}", runs_root=tmp_path) for i in range(30)]

    stop = threading.Event()
    violations = []

    def spawn_loop():
        for i, task in enumerate(tasks):
            worker_id = f"w-{run.run_id}-{i + 1}"
            ledger.transaction(
                run.run_id,
                [
                    {"kind": "task", "ids": [task.id], "expect": TaskStatus.PENDING,
                     "to": TaskStatus.IN_PROGRESS,
                     "fields": {"worker_id": worker_id, "assignee": worker_id}},
                    {"kind": "worker", "ids": [worker_id], "expect": None, "to": WorkerState.STARTING,
                     "fields": {"name": worker_id, "role": "author", "task_ids": [task.id]}},
                ],
                source=TransitionSource.TOOL, runs_root=tmp_path,
            )
        stop.set()

    def snapshot_loop():
        while not stop.is_set():
            state = ledger.snapshot(run.run_id, runs_root=tmp_path)
            for worker_id, worker in state.workers.items():
                for task_id in worker.task_ids:
                    task = state.tasks.get(task_id)
                    if task is not None and task.status == TaskStatus.PENDING:
                        violations.append((worker_id, task_id))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(spawn_loop)
        f2 = pool.submit(snapshot_loop)
        f1.result()
        f2.result()

    assert violations == []


def test_read_for_refresh_returns_new_events_and_messages_since_the_given_seq(tmp_path):
    """S3: the bundled read behind OrchestrationState.refresh()."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.append_event(run.run_id, "tool", "first", runs_root=tmp_path)
    ledger.append_message(run.run_id, "orchestrator", "hi", runs_root=tmp_path)

    state = ledger.read_for_refresh(run.run_id, 0, 0, runs_root=tmp_path)

    assert state.run.run_id == run.run_id
    assert [e.text for e in state.new_events] == ["first"]
    assert [m.text for m in state.new_messages] == ["hi"]

    again = ledger.read_for_refresh(
        run.run_id, state.event_seq, state.message_seq, runs_root=tmp_path
    )
    assert again.new_events == []
    assert again.new_messages == []


def test_update_run_rejects_unknown_fields(tmp_path):
    """S4: update_run() used to accept *any* field name -- including spawn_count/legacy/engine,
    none of which belong to a free-form planner-style writer."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_run(run.run_id, engine="agy", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_run(run.run_id, spawn_count=5, runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_run(run.run_id, legacy=True, runs_root=tmp_path)


def test_update_run_refuses_a_terminal_run(tmp_path):
    """S4: a done/failed/cancelled run's goal and base branch are history, not something
    update_run() should keep letting a caller rewrite."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    with pytest.raises(ledger.LedgerError):
        ledger.update_run(run.run_id, goal="renamed", runs_root=tmp_path)


def test_update_run_still_allows_goal_and_base_branch(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    updated = ledger.update_run(
        run.run_id, goal="renamed", base_branch="develop", runs_root=tmp_path
    )
    assert updated.goal == "renamed"
    assert updated.base_branch == "develop"


def test_open_run_records_the_base_branch_and_keeps_it_optional(tmp_path):
    """#038 O3 C1 (plan Q8): the base branch is recorded on the run at start. The keyword stays
    optional for existing callers; a close on a run without one is refused (O3 C2)."""
    with_base = ledger.open_run("goal", base_branch="main", runs_root=tmp_path)
    assert with_base.base_branch == "main"
    assert ledger.get_run(with_base.run_id, runs_root=tmp_path).base_branch == "main"

    without = ledger.open_run("goal", runs_root=tmp_path)
    assert ledger.get_run(without.run_id, runs_root=tmp_path).base_branch is None


@pytest.mark.parametrize("bad", ["", "   ", 7])
def test_open_run_refuses_an_empty_base_branch(tmp_path, bad):
    with pytest.raises(ledger.LedgerError):
        ledger.open_run("goal", base_branch=bad, runs_root=tmp_path)
    assert ledger.list_runs(runs_root=tmp_path) == []


def test_transaction_field_op_with_an_unknown_field_raises_ledger_error_not_typeerror(tmp_path):
    """S4: "Unknown fields raise LedgerError, in update_run() and in transaction() field ops
    alike" -- transaction()'s generic field ops used to pass a caller's `fields` straight to
    dataclasses.replace(), so a typo'd field name raised a raw TypeError instead."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.transaction(
            run.run_id,
            [{"kind": "run", "ids": [run.run_id], "fields": {"not_a_real_field": 1}}],
            source=TransitionSource.TOOL, runs_root=tmp_path,
        )


def test_update_run_row_persists_legacy(tmp_path):
    """S4 nit: _update_run_row()'s UPDATE statement omitted `legacy` from its SET clause -- a
    record with a changed `legacy` value came back from a call looking right in memory, but the
    database itself silently kept the old value."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with ledger._write_txn(tmp_path) as conn:
        record = dataclasses.replace(ledger.get_run(run.run_id, runs_root=tmp_path), legacy=True)
        ledger._update_run_row(conn, run.run_id, record)
    assert ledger.get_run(run.run_id, runs_root=tmp_path).legacy is True


def test_creating_a_worker_with_an_invalid_id_is_refused(tmp_path):
    """S5: worker-id validation at creation -- fullmatch(r"w-<run_id>-\\d+")."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.transition(
            run.run_id, "worker", ["not-a-valid-id"], expect=None, to=WorkerState.STARTING,
            source=TransitionSource.TOOL, name="n", role="author", runs_root=tmp_path,
        )
    with pytest.raises(ledger.LedgerError):
        # right shape, but for a different run
        ledger.transition(
            run.run_id, "worker", ["w-run-9999-1"], expect=None, to=WorkerState.STARTING,
            source=TransitionSource.TOOL, name="n", role="author", runs_root=tmp_path,
        )
    assert ledger.list_workers(run.run_id, runs_root=tmp_path) == []


def test_creating_a_worker_with_a_valid_id_succeeds(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    worker_id = f"w-{run.run_id}-1"
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=None, to=WorkerState.STARTING,
        source=TransitionSource.TOOL, name="n", role="author", runs_root=tmp_path,
    )
    assert ledger.get_worker(run.run_id, worker_id, runs_root=tmp_path).worker_id == worker_id


def test_read_errors_surface_only_as_ledger_error(tmp_path, monkeypatch):
    """S6: a raw sqlite3.Error from inside a public read function must surface as LedgerError, not
    escape this module unwrapped."""
    class _BoomConn:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError("boom")

    run = ledger.open_run("goal", runs_root=tmp_path)
    monkeypatch.setattr(ledger, "_conn", lambda runs_root: _BoomConn())

    with pytest.raises(ledger.LedgerError):
        ledger.get_run(run.run_id, runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.list_tasks(run.run_id, runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.list_workers(run.run_id, runs_root=tmp_path)


def test_claim_task_blocked_check_reads_off_the_open_write_transaction(tmp_path, monkeypatch):
    """Nit: claim_task()'s blocked check used to run as a separate read (list_tasks()) *before*
    the write transaction that claims the task -- a race window where another writer could change
    the dependency graph in between. It now reads the run's tasks off the same connection inside
    its own BEGIN IMMEDIATE (_is_blocked_rows()); confirmed here by making the public list_tasks()
    blow up and checking claim_task still works correctly (for both the unblocked and the blocked
    case) without ever calling it."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    base = ledger.open_task(run.run_id, "base", runs_root=tmp_path)
    dependent = ledger.open_task(run.run_id, "dependent", depends_on=[base.id], runs_root=tmp_path)
    unblocked = ledger.open_task(run.run_id, "no dependencies", runs_root=tmp_path)
    ledger.claim_task(run.run_id, base.id, f"w-{run.run_id}-1", runs_root=tmp_path)
    close_task_for_tests(
        run.run_id, base.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path
    )  # base terminally failed with no retry -- dependent is now derived-BLOCKED

    def _boom(*a, **k):
        raise AssertionError("claim_task must not call the public list_tasks()")

    monkeypatch.setattr(ledger, "list_tasks", _boom)

    assert ledger.claim_task(
        run.run_id, unblocked.id, f"w-{run.run_id}-2", runs_root=tmp_path
    ) is True
    assert ledger.claim_task(
        run.run_id, dependent.id, f"w-{run.run_id}-3", runs_root=tmp_path
    ) is False


def test_task_ids_allocate_as_max_plus_one_not_count_plus_one(tmp_path):
    """Nit: ids allocated as max + 1, not count + 1 -- proven with a deliberate gap the way a
    legacy import can leave one (an imported run's own original, possibly non-contiguous, task
    numbers)."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.open_task(run.run_id, "t1", runs_root=tmp_path)  # TASK-001
    with ledger._write_txn(tmp_path) as conn:
        ledger._insert_task_row(
            conn, run.run_id, TaskRecord(id="TASK-050", title="gap", status=TaskStatus.PENDING)
        )

    next_task = ledger.open_task(run.run_id, "t2", runs_root=tmp_path)

    assert next_task.id == "TASK-051"  # MAX(50, 1) + 1, not COUNT(*) + 1 == "TASK-003"


def test_task_listing_orders_by_numeric_suffix_not_lexicographically(tmp_path):
    """Nit: ordering by the numeric part, so TASK-1000 sorts after TASK-999."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with ledger._write_txn(tmp_path) as conn:
        ledger._insert_task_row(
            conn, run.run_id, TaskRecord(id="TASK-999", title="a", status=TaskStatus.PENDING)
        )
        ledger._insert_task_row(
            conn, run.run_id, TaskRecord(id="TASK-1000", title="b", status=TaskStatus.PENDING)
        )

    ids = [t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)]

    assert ids == ["TASK-999", "TASK-1000"]  # not the lexicographic "TASK-1000", "TASK-999"


def test_list_unread_query_plan_uses_the_mail_unread_index(tmp_path):
    """Nit: list_unread() uses idx_mail_unread -- checked with EXPLAIN QUERY PLAN."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    conn = ledger._conn(tmp_path)

    plan = conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM mail WHERE run_id = ? AND to_ = ? AND read_at IS NULL",
        (run.run_id, "orchestrator"),
    ).fetchall()

    plan_text = " ".join(str(tuple(row)) for row in plan)
    assert "idx_mail_unread" in plan_text


def test_busy_timeout_is_set_once_via_connect_not_a_second_pragma(tmp_path):
    """Nit: busy_timeout is set once, consistently -- via sqlite3.connect()'s own `timeout` kwarg,
    which itself calls sqlite3_busy_timeout(); not a second PRAGMA that could drift from it."""
    ledger.open_run("goal", runs_root=tmp_path)
    conn = ledger._conn(tmp_path)

    value = conn.execute("PRAGMA busy_timeout").fetchone()[0]

    assert value == int(ledger._BUSY_TIMEOUT_SEC * 1000)


def test_list_runs_excludes_legacy_by_default(tmp_path):
    """Nit: list_runs(include_legacy=False), for O4b's resume."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with ledger._write_txn(tmp_path) as conn:
        ledger._insert_legacy_run_row(
            conn, RunRecord(run_id="run-0099", goal="old", status=RunStatus.ACTIVE)
        )

    non_legacy = [r.run_id for r in ledger.list_runs(runs_root=tmp_path)]
    assert non_legacy == [run.run_id]

    everything = {r.run_id for r in ledger.list_runs(include_legacy=True, runs_root=tmp_path)}
    assert everything == {run.run_id, "run-0099"}


# ---------------------------------------------------------------------------
# Fix step F (#038 O2, Opus review of f5a6940..c98a6c3): S6 (non-ACTIVE/legacy refusals on the
# remaining write paths), S10 (_migrate), N1/N2 (open_tasks' backref regex and dependency
# validation), N4 (legacy amendments normalized to strings).
# ---------------------------------------------------------------------------


def test_claim_task_refuses_a_non_active_run(tmp_path):
    """S6: claim_task() now checks _check_run_active() (was _check_run_exists()) -- a task left
    PENDING on a run that's since ended must not still be claimable."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    assert ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path) is False
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.PENDING


def test_cancel_task_refuses_a_non_active_run(tmp_path):
    """S6: cancel_task() now explicitly checks _check_run_active() before its own CAS."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    with pytest.raises(ledger.LedgerError):
        ledger.cancel_task(run.run_id, task.id, runs_root=tmp_path)
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.PENDING


def test_update_task_refuses_a_non_active_run(tmp_path):
    """S6: update_task() now checks _check_run_active() (was _check_run_exists())."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    with pytest.raises(ledger.LedgerError):
        ledger.update_task(run.run_id, task.id, title="renamed", runs_root=tmp_path)


def test_update_task_and_notify_refuses_a_non_active_run(tmp_path):
    """S6: update_task_and_notify() now checks _check_run_active() (was _check_run_exists())."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    with pytest.raises(ledger.LedgerError):
        ledger.update_task_and_notify(run.run_id, task.id, title="renamed", runs_root=tmp_path)


def test_update_run_refuses_a_legacy_run(tmp_path):
    """S6: update_run() now refuses a legacy-imported run, the same way it already refused a
    terminal one."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with ledger._write_txn(tmp_path) as conn:  # noqa: SLF001 -- test-only, marks the run legacy
        record = dataclasses.replace(ledger.get_run(run.run_id, runs_root=tmp_path), legacy=True)
        ledger._update_run_row(conn, run.run_id, record)
    with pytest.raises(ledger.LedgerError):
        ledger.update_run(run.run_id, goal="renamed", runs_root=tmp_path)


def test_amend_task_checked_refuses_a_non_active_run(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    with pytest.raises(ledger.LedgerError):
        ledger.amend_task_checked(run.run_id, task.id, note="x", runs_root=tmp_path)


def test_widen_scope_checked_refuses_a_non_active_run(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    _create_working_worker(run.run_id, "w-run-0001-1", tmp_path, task_ids=[task.id])
    ledger.transaction(
        run.run_id, [{"kind": "task", "ids": [task.id], "expect": TaskStatus.PENDING,
                       "to": TaskStatus.IN_PROGRESS, "fields": {"assignee": "w-run-0001-1"}}],
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TransitionSource.TOOL, runs_root=tmp_path,
    )
    with pytest.raises(ledger.LedgerError):
        ledger.widen_scope_checked(run.run_id, task.id, touches=["src/a.py"], runs_root=tmp_path)


def test_migrate_runs_a_registered_step_and_bumps_user_version(tmp_path, monkeypatch):
    """S10: _migrate(conn), keyed on PRAGMA user_version, walks a database forward one step at a
    time. Confirmed with a fake next step (adding a column) that the base schema never runs on its
    own, and that pre-existing data survives untouched. #038 O4a D1: the real schema is now at
    version 2, so the fake step is registered one version above whatever the current one is."""
    run = ledger.open_run("goal", runs_root=tmp_path)  # creates the db at the current version
    path = ledger.db_path(tmp_path)
    current = ledger._SCHEMA_VERSION
    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == current

        monkeypatch.setattr(ledger, "_SCHEMA_VERSION", current + 1)
        monkeypatch.setattr(
            ledger, "_MIGRATIONS",
            {**ledger._MIGRATIONS, current + 1: ["ALTER TABLE runs ADD COLUMN probe_marker TEXT"]},
        )

        conn.execute("BEGIN IMMEDIATE")
        ledger._migrate(conn)
        conn.commit()

        assert conn.execute("PRAGMA user_version").fetchone()[0] == current + 1
        cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        assert "probe_marker" in cols
        row = conn.execute("SELECT goal FROM runs WHERE run_id = ?", (run.run_id,)).fetchone()
        assert row[0] == "goal"
    finally:
        conn.close()


def test_open_tasks_backref_regex_requires_a_full_match(tmp_path):
    """N1: "@0\\n" must not be treated as a back-reference -- `.match()` with a trailing "$" lets
    a trailing newline slip through even outside MULTILINE mode; fullmatch() (with an explicit
    [0-9] class, not \\d) does not."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.open_tasks(
            run.run_id, [{"title": "a"}, {"title": "b", "depends_on": ["@0\n"]}], runs_root=tmp_path
        )


def test_open_tasks_refuses_an_unknown_non_backref_dependency(tmp_path):
    """N2: open_tasks() is a public ledger function in its own right and must not accept a
    dangling depends_on id just because add_tasks() (its one real caller) happens to check first."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.open_task(run.run_id, "a", depends_on=["TASK-999"], runs_root=tmp_path)


def test_legacy_import_normalizes_dict_amendments_to_strings(tmp_path):
    """N4: a pre-O2 legacy task's amendments were list[dict]; TaskRecord.amendments is now
    list[str] (models.py) -- the legacy importer must normalize old records to match, not just
    let a dict silently ride along inside a "string" field."""
    run_dir = tmp_path / "runs" / "run-0007"
    (run_dir / "tasks").mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({"run_id": "run-0007", "goal": "g", "status": "done"}), encoding="utf-8"
    )
    (run_dir / "tasks" / "TASK-001.json").write_text(
        json.dumps({
            "id": "TASK-001", "title": "t", "status": "pending",
            "amendments": [{"at": "2026-01-01", "text": "old dict amendment"}],
        }),
        encoding="utf-8",
    )
    [task] = ledger.list_tasks("run-0007", runs_root=tmp_path)
    assert all(isinstance(a, str) for a in task.amendments)
    assert task.amendments == ["2026-01-01: old dict amendment"]
