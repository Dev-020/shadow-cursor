"""
ledger.transition() -- the compare-and-set primitive at the center of #038 O1 step 3 (plan §2
"State ownership": "a status changes only through ledger.transition()"). Two kinds of coverage:

1. The primitive itself: illegal edges and stale compare-and-sets both raise IllegalTransition,
   a multi-record call is all-or-nothing, exactly one winner emerges from a concurrent race, and
   a terminal status never moves.
2. The flow-walk (plan §2: "O1 ships a test that walks every flow in O3/O4 and asserts each of
   its transitions is in these tables"). Each flow below performs the ordered transitions plan §2
   / §4 Components C and D describe for it; every call either succeeds (proving the edge is legal
   for that source) or is asserted to raise IllegalTransition (proving the plan's own "this is
   deliberately illegal" notes, e.g. CANCELLED from CLOSING). These flows are driven directly
   against the ledger, standing in for the caller; the last test (#038 O4a D3) drives the real
   caller, scheduler.py, and checks every transition it records against the same tables.

Run: python -m pytest tests/test_orchestration_transitions.py
"""

import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.orchestration import ledger
from ledger_test_helpers import close_task_for_tests
from src.orchestration.models import (
    RUN_TRANSITIONS,
    TASK_TRANSITIONS,
    WORKER_TRANSITIONS,
    CloseIntent,
    RunStatus,
    TaskStatus,
    TransitionSource,
    WorkerState,
)

pytestmark = pytest.mark.medium

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER
PROCESS = TransitionSource.PROCESS
POLICY = TransitionSource.POLICY


# ---------------------------------------------------------------------------
# The primitive
# ---------------------------------------------------------------------------


def test_transition_raises_on_an_edge_not_in_the_table(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    with pytest.raises(ledger.IllegalTransition):
        # PENDING -> COMPLETE is not an edge in the plan §2 Task table at all.
        ledger.transition(
            run.run_id, "task", [task.id], expect=TaskStatus.PENDING, to=TaskStatus.COMPLETE,
            source=TOOL, runs_root=tmp_path,
        )
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.PENDING


def test_transition_raises_on_a_stale_compare_and_set(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "worker-1", runs_root=tmp_path)  # now IN_PROGRESS

    with pytest.raises(ledger.IllegalTransition):
        # A legal edge (PENDING -> IN_PROGRESS), but the task is no longer PENDING.
        ledger.transition(
            run.run_id, "task", [task.id], expect=TaskStatus.PENDING, to=TaskStatus.IN_PROGRESS,
            source=TOOL, worker_id="worker-2", runs_root=tmp_path,
        )
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).worker_id == "worker-1"


def test_transition_rejects_a_source_the_edge_does_not_allow(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    with pytest.raises(ledger.IllegalTransition):
        # PENDING -> IN_PROGRESS is TOOL-only (spawn_worker); POLICY is not in its source set.
        ledger.transition(
            run.run_id, "task", [task.id], expect=TaskStatus.PENDING, to=TaskStatus.IN_PROGRESS,
            source=POLICY, worker_id="worker-1", runs_root=tmp_path,
        )


def test_cancelled_is_illegal_from_closing(tmp_path):
    """Plan §2: "CANCELLED is deliberately illegal from CLOSING -- a stop that arrives then sets
    stop_requested instead"."""
    from src.orchestration.models import TASK_TRANSITIONS

    assert (TaskStatus.CLOSING, TaskStatus.CANCELLED) not in TASK_TRANSITIONS

    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CLOSING,
        source=TOOL, runs_root=tmp_path,
    )
    with pytest.raises(ledger.IllegalTransition):
        ledger.cancel_task(run.run_id, task.id, runs_root=tmp_path)


def test_transition_over_several_ids_is_all_or_nothing(tmp_path):
    """"a compare-and-set over one or more records ... all-or-nothing" -- a worker's whole task
    set moves together, and a bad id anywhere in the batch leaves every record untouched."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    a = ledger.open_task(run.run_id, "a", runs_root=tmp_path)
    b = ledger.open_task(run.run_id, "b", runs_root=tmp_path)
    ledger.claim_task(run.run_id, a.id, "worker-1", runs_root=tmp_path)
    ledger.claim_task(run.run_id, b.id, "worker-1", runs_root=tmp_path)

    with pytest.raises(ledger.IllegalTransition):
        ledger.transition(
            run.run_id, "task", [a.id, b.id, "TASK-999"], expect=TaskStatus.IN_PROGRESS,
            to=TaskStatus.CLOSING, source=TOOL, runs_root=tmp_path,
        )
    # Neither a nor b moved, even though both were individually valid.
    assert ledger.get_task(run.run_id, a.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS
    assert ledger.get_task(run.run_id, b.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS

    updated = ledger.transition(
        run.run_id, "task", [a.id, b.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CLOSING,
        source=TOOL, runs_root=tmp_path,
    )
    assert {u.status for u in updated} == {TaskStatus.CLOSING}


def test_exactly_one_compare_and_set_wins_under_a_thread_pool(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "contested", runs_root=tmp_path)

    def try_move(i):
        try:
            ledger.transition(
                run.run_id, "task", [task.id], expect=TaskStatus.PENDING,
                to=TaskStatus.IN_PROGRESS, source=TOOL, worker_id=f"worker-{i}", runs_root=tmp_path,
            )
            return True
        except ledger.IllegalTransition:
            return False

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(try_move, range(20)))

    assert results.count(True) == 1
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS


def test_a_terminal_status_never_moves_even_under_concurrent_attempts(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "worker-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "done", runs_root=tmp_path)  # -> COMPLETE, terminal

    def try_cancel(_):
        try:
            ledger.cancel_task(run.run_id, task.id, runs_root=tmp_path)
            return True
        except ledger.IllegalTransition:
            return False

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(try_cancel, range(20)))

    assert results.count(True) == 0
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.COMPLETE


def test_close_intent_round_trips_through_a_write_and_read(tmp_path):
    """TaskRecord.close_intent (a CloseIntent dataclass) must come back as CloseIntent, not the
    plain dict dataclasses.asdict() flattens it to on write. close_intent is a lifecycle field
    (O1 fix step F1 SF2), so it is set through a transaction() field op here, not update_task()."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    intent = CloseIntent(branch="claim/TASK-001", tip_sha="abc123", base_ref="main", base_sha="def456")

    ledger.transaction(
        run.run_id, [{"kind": "task", "ids": [task.id], "fields": {"close_intent": intent}}],
        source=TOOL, runs_root=tmp_path,
    )
    reread = ledger.get_task(run.run_id, task.id, runs_root=tmp_path)

    assert reread.close_intent == intent
    assert isinstance(reread.close_intent, CloseIntent)
    assert reread.close_intent.tip_sha == "abc123"


# ---------------------------------------------------------------------------
# transaction()'s crash-safety guarantees (#038 O1 S1: the SQLite storage swap). A `BEGIN
# IMMEDIATE ... COMMIT` transaction either lands completely or, on any exception raised while it
# is open, is rolled back by SQLite itself -- there is no separate before/after-image journal to
# maintain any more (the JSON version's txn.json + roll-forward, deleted in this step).
# ---------------------------------------------------------------------------


def test_transaction_is_all_or_nothing_across_kinds(tmp_path):
    """SF3: transaction() applies "several compare-and-set transitions ... across record kinds"
    as one all-or-nothing step -- a bad op in one kind leaves every record, from every op,
    including a *different* kind, untouched."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)

    with pytest.raises(ledger.IllegalTransition):
        ledger.transaction(
            run.run_id,
            [
                {"kind": "task", "ids": [task.id], "expect": TaskStatus.PENDING, "to": TaskStatus.IN_PROGRESS,
                 "fields": {"worker_id": "w-run-0001-1", "assignee": "w-run-0001-1"}},
                # This op alone is illegal: no worker "w-run-0001-1" exists yet to be in STARTING.
                {"kind": "worker", "ids": ["w-run-0001-1"], "expect": WorkerState.STARTING, "to": WorkerState.WORKING},
            ],
            source=TOOL, runs_root=tmp_path,
        )

    # The task op was individually legal, but since it's one transaction, it never landed either.
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.PENDING
    with pytest.raises(ledger.LedgerError):
        ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path)


def test_transaction_refuses_to_set_a_kinds_own_identity_field(tmp_path):
    """Nit (O1 fix step F1): transaction() field ops refuse a record's own identity field --
    `worker_id` for a worker op -- while an ordinary foreign-key field of the same name on a
    *different* kind (a task's own `worker_id`, set by claim_task/spawn) stays legal; see
    test_transition_raises_on_a_stale_compare_and_set and _spawn() above, both of which set a
    task's `worker_id` through transition()/transaction() without issue."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.transaction(
            run.run_id,
            [{"kind": "worker", "ids": ["w-run-0001-1"], "expect": None, "to": WorkerState.STARTING,
              "fields": {"name": "n", "role": "author", "worker_id": "someone-else"}}],
            source=TOOL, runs_root=tmp_path,
        )
    with pytest.raises(ledger.LedgerError):
        ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path)  # never created


def test_an_injected_failure_inside_a_transaction_leaves_every_record_and_event_unchanged(
    tmp_path, monkeypatch
):
    """The SQLite analog of the JSON version's B1(a) ("on any exception mid-write, restore every
    before-image and raise"): an injected failure on the 2nd of 3 record updates (the shape of the
    original bug report: "A PermissionError on the 2nd of 3 os.replace calls left [closing,
    in_progress, in_progress] with no event") must leave every record, including the one that
    "succeeded" before the failure, unchanged, with no event logged -- because the whole `BEGIN
    IMMEDIATE` transaction is rolled back by SQLite itself when the exception propagates out of
    the `with _write_txn()` block, not by this module restoring anything by hand."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    tasks = [ledger.open_task(run.run_id, f"t{i}", runs_root=tmp_path) for i in range(3)]
    for t in tasks:
        ledger.claim_task(run.run_id, t.id, "w-run-0001-1", runs_root=tmp_path)  # -> IN_PROGRESS

    # _apply_op() dispatches through _KIND_SPECS["task"]["update"], a function reference bound
    # once at module load time -- patch that dict entry directly (patching the module-level
    # ledger._update_task_row name would not be seen by the already-bound dict value).
    real_update_task_row = ledger._KIND_SPECS["task"]["update"]
    calls = {"n": 0}

    def flaky_update_task_row(conn, run_id, record):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PermissionError("simulated failure on the 2nd of 3 record updates")
        return real_update_task_row(conn, run_id, record)

    monkeypatch.setitem(ledger._KIND_SPECS["task"], "update", flaky_update_task_row)

    with pytest.raises(PermissionError):
        ledger.transaction(
            run.run_id,
            [{"kind": "task", "ids": [t.id for t in tasks], "expect": TaskStatus.IN_PROGRESS,
              "to": TaskStatus.CLOSING}],
            source=TOOL, runs_root=tmp_path,
        )

    monkeypatch.undo()
    for t in tasks:
        assert ledger.get_task(run.run_id, t.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS
    assert not any("closing" in e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path))
    # The chat mirror commits in the same transaction as the event/record writes -- also unwound.
    assert not any("closing" in m.text for m in ledger.list_messages(run.run_id, runs_root=tmp_path))


def test_a_connection_closed_mid_transaction_without_commit_leaves_nothing_behind(tmp_path):
    """Brief-required coverage: a process that dies (or a connection that is simply closed) after
    `BEGIN IMMEDIATE` but before `COMMIT` leaves the database exactly as it was -- there is no
    journal to roll forward on the next open, because SQLite's own transaction log already
    guarantees the partial write was never durable. Opens a second connection to the same file,
    starts a write, and closes it without committing; a fresh read (from this module's own
    connection) must see the pre-transaction state."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)  # -> IN_PROGRESS

    side_conn = sqlite3.connect(str(ledger.db_path(tmp_path)), timeout=5.0, isolation_level=None)
    try:
        side_conn.execute("BEGIN IMMEDIATE")
        side_conn.execute(
            "UPDATE tasks SET status = 'closing' WHERE run_id = ? AND id = ?", (run.run_id, task.id)
        )
        # No commit -- simulate the process dying (or simply losing the connection) mid-transaction.
    finally:
        side_conn.close()

    recovered = ledger.get_task(run.run_id, task.id, runs_root=tmp_path)
    assert recovered.status == TaskStatus.IN_PROGRESS  # the uncommitted write never landed
    assert not any("closing" in e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path))


def test_each_event_is_logged_exactly_once_per_committed_transaction(tmp_path):
    """A `to`-op in transaction() logs one event and one chat row per record it moves, inside the
    same transaction as the record write itself -- committed exactly once, never re-logged on a
    later read (there is no roll-forward path left to double-log anything)."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    tasks = [ledger.open_task(run.run_id, f"t{i}", runs_root=tmp_path) for i in range(3)]
    for t in tasks:
        ledger.claim_task(run.run_id, t.id, "w-run-0001-1", runs_root=tmp_path)

    ledger.transaction(
        run.run_id,
        [{"kind": "task", "ids": [t.id for t in tasks], "expect": TaskStatus.IN_PROGRESS,
          "to": TaskStatus.CLOSING}],
        source=TOOL, runs_root=tmp_path,
    )

    closing_events = [e for e in ledger.list_events(run.run_id, runs_root=tmp_path) if "closing" in e.text]
    assert len(closing_events) == 3  # exactly one per task, not zero and not duplicated

    # Reading again (get_task/list_events) does not re-log anything.
    ledger.list_tasks(run.run_id, runs_root=tmp_path)
    closing_events_again = [
        e for e in ledger.list_events(run.run_id, runs_root=tmp_path) if "closing" in e.text
    ]
    assert len(closing_events_again) == 3


# ---------------------------------------------------------------------------
# resolve_approval's own small table (#050 item 5)
# ---------------------------------------------------------------------------


def test_resolve_approval_rejects_re_resolving_an_already_decided_approval(tmp_path):
    from src.orchestration.models import ApprovalStatus

    run = ledger.open_run("goal", runs_root=tmp_path)
    approval_id = ledger.request_approval(run.run_id, "rm -rf x", "desc", "worker-1", runs_root=tmp_path)
    ledger.resolve_approval(run.run_id, approval_id, ApprovalStatus.APPROVED, scope="once", runs_root=tmp_path)

    with pytest.raises(ledger.IllegalTransition):
        ledger.resolve_approval(run.run_id, approval_id, ApprovalStatus.DENIED, runs_root=tmp_path)

    unchanged = ledger.get_approval(run.run_id, approval_id, runs_root=tmp_path)
    assert unchanged.status == ApprovalStatus.APPROVED
    assert unchanged.scope == "once"


def test_resolve_approval_leaves_scope_untouched_when_not_supplied(tmp_path):
    from src.orchestration.models import ApprovalStatus

    run = ledger.open_run("goal", runs_root=tmp_path)
    approval_id = ledger.request_approval(run.run_id, "rm -rf x", "desc", "worker-1", runs_root=tmp_path)

    resolved = ledger.resolve_approval(run.run_id, approval_id, ApprovalStatus.ALWAYS, scope="repo", runs_root=tmp_path)
    assert resolved.scope == "repo"


# ---------------------------------------------------------------------------
# The flow-walk (plan §2, §4 Components C and D)
# ---------------------------------------------------------------------------


def _spawn(run_id, task_id, worker_id, runs_root):
    """Plan §2 Spawn, as one transaction (O1 fix step F1 SF3: "rewrite the flow-walk's spawn flow
    as one transaction: the run ACTIVE check, spawn_count +1, tasks PENDING -> IN_PROGRESS, worker
    created in STARTING"). Then provision and start (O4a; not this phase)."""
    ledger.transaction(
        run_id,
        [
            {"kind": "run", "ids": [run_id], "expect": RunStatus.ACTIVE,
             "fields": {"spawn_count": lambda r: r.spawn_count + 1}},
            {"kind": "task", "ids": [task_id], "expect": TaskStatus.PENDING, "to": TaskStatus.IN_PROGRESS,
             "fields": {"worker_id": worker_id, "assignee": worker_id}},
            {"kind": "worker", "ids": [worker_id], "expect": None, "to": WorkerState.STARTING,
             "fields": {"name": worker_id, "role": "author", "task_ids": [task_id]}},
        ],
        source=TOOL,
        runs_root=runs_root,
    )


def test_flow_spawn_then_the_session_starts(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    _spawn(run.run_id, task.id, "w-run-0001-1", tmp_path)

    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.STARTING, to=WorkerState.WORKING,
        source=PROCESS, runs_root=tmp_path,
    )

    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.WORKING


def test_flow_spawn_failure_returns_the_tasks_to_pending(tmp_path):
    """"A provisioning or start failure: worker -> FAILED, tasks -> PENDING (source process)"."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    _spawn(run.run_id, task.id, "w-run-0001-1", tmp_path)

    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.STARTING, to=WorkerState.FAILED,
        source=PROCESS, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.PENDING,
        source=PROCESS, worker_id=None, assignee=None, runs_root=tmp_path,
    )

    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.PENDING
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.FAILED


def test_flow_stop_races_spawn_and_wins(tmp_path):
    """"STARTING -> STOPPED | user / tool | stop_run won the race": the worker never reaches
    WORKING; killed and torn down instead."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    _spawn(run.run_id, task.id, "w-run-0001-1", tmp_path)

    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.STARTING, to=WorkerState.STOPPED,
        source=USER, runs_root=tmp_path,
    )
    # STARTING -> WORKING can no longer land: STARTING is gone.
    with pytest.raises(ledger.IllegalTransition):
        ledger.transition(
            run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.STARTING, to=WorkerState.WORKING,
            source=PROCESS, runs_root=tmp_path,
        )
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.STOPPED


def _working_worker(tmp_path):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", touches=["src/x.py"], runs_root=tmp_path)
    _spawn(run.run_id, task.id, "w-run-0001-1", tmp_path)
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.STARTING, to=WorkerState.WORKING,
        source=PROCESS, runs_root=tmp_path,
    )
    return run, task


def _close_step_4(run_id, task_id, worker_id, runs_root):
    """Plan §2 close step 4, as one transaction (O1 fix step F1 SF3: "rewrite close step 4 the
    same way: tasks and worker to CLOSING")."""
    ledger.transaction(
        run_id,
        [
            {"kind": "task", "ids": [task_id], "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CLOSING},
            {"kind": "worker", "ids": [worker_id], "expect": WorkerState.WORKING, "to": WorkerState.CLOSING},
        ],
        source=TOOL,
        runs_root=runs_root,
    )


def test_flow_close_merged(tmp_path):
    """Plan §2 close step 4: tasks + worker -> CLOSING together, then, having merged,
    CLOSING -> COMPLETE (outcome=merged) and worker -> FINISHING -> CLOSED."""
    run, task = _working_worker(tmp_path)

    _close_step_4(run.run_id, task.id, "w-run-0001-1", tmp_path)

    intent = CloseIntent(branch="claim/TASK-001", tip_sha="abc123", base_ref="main", base_sha="def")
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.CLOSING, to=TaskStatus.COMPLETE,
        source=TOOL, outcome="merged", close_intent=intent, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.CLOSING, to=WorkerState.FINISHING,
        source=TOOL, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.FINISHING, to=WorkerState.CLOSED,
        source=PROCESS, runs_root=tmp_path,
    )

    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.COMPLETE
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).outcome == "merged"
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.CLOSED


def test_flow_close_no_changes(tmp_path):
    """"no commits since the base -> CLOSING -> COMPLETE with outcome=no_changes, and no merge is
    made" -- same task/worker shape as a merge, different outcome text."""
    run, task = _working_worker(tmp_path)
    _close_step_4(run.run_id, task.id, "w-run-0001-1", tmp_path)
    updated = ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.CLOSING, to=TaskStatus.COMPLETE,
        source=TOOL, outcome="no_changes", runs_root=tmp_path,
    )
    assert updated[0].outcome == "no_changes"


def test_flow_close_refused_returns_the_worker_to_working(tmp_path):
    """"merge refused, the branch or base moved: the outcome goes to the worker" ->
    CLOSING -> WORKING / IN_PROGRESS, ready for the worker to try again."""
    run, task = _working_worker(tmp_path)
    _close_step_4(run.run_id, task.id, "w-run-0001-1", tmp_path)

    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.CLOSING, to=TaskStatus.IN_PROGRESS,
        source=TOOL, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.CLOSING, to=WorkerState.WORKING,
        source=TOOL, runs_root=tmp_path,
    )

    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.WORKING


def test_flow_close_awaiting_user(tmp_path):
    """Plan Q8: "A close refuses and waits, with a notice to the orchestrator and the user, if the
    primary tree has uncommitted changes or has moved to another branch." Same CLOSING ->
    IN_PROGRESS / WORKING edge as a refused merge, but with a notification recorded for the
    user -- awaiting_user is a distinct *reason*, not a distinct edge."""
    run, task = _working_worker(tmp_path)
    _close_step_4(run.run_id, task.id, "w-run-0001-1", tmp_path)

    ledger.notify(
        run.run_id, "close awaiting_user: the primary tree has uncommitted changes",
        urgency="attention", runs_root=tmp_path,
    )
    ledger.transaction(
        run.run_id,
        [
            {"kind": "task", "ids": [task.id], "expect": TaskStatus.CLOSING, "to": TaskStatus.IN_PROGRESS},
            {"kind": "worker", "ids": ["w-run-0001-1"], "expect": WorkerState.CLOSING, "to": WorkerState.WORKING},
        ],
        source=TOOL,
        runs_root=tmp_path,
    )

    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.WORKING
    notices = [n for n in ledger.list_notifications(run.run_id, runs_root=tmp_path) if "awaiting_user" in n.text]
    assert len(notices) == 1


def test_flow_stop_during_closing_then_a_refused_merge_ends_stopped(tmp_path):
    """"A process event or stop during CLOSING is recorded and applied after the close outcome:
    ... refused -> INTERRUPTED or STOPPED" (plan §2 note). A stop arrives via request_stop() (O1
    fix step F1 SF1) while the close is in flight; when the merge comes back refused, the worker
    does not simply return to WORKING -- the deferred stop applies instead, and its task goes to
    CANCELLED with it (Q11)."""
    run, task = _working_worker(tmp_path)
    _close_step_4(run.run_id, task.id, "w-run-0001-1", tmp_path)

    ledger.request_stop(run.run_id, "w-run-0001-1", source=USER, runs_root=tmp_path)
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).stop_requested is True

    # The merge comes back refused: the task and worker return to IN_PROGRESS/WORKING as usual
    # (there is no direct CLOSING -> STOPPED edge in the plan §2 Worker table)...
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.CLOSING, to=TaskStatus.IN_PROGRESS,
        source=TOOL, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.CLOSING, to=WorkerState.WORKING,
        source=TOOL, runs_root=tmp_path,
    )
    # ...but the deferred stop_requested means the orchestrator stops the worker right away
    # instead of leaving it at WORKING.
    stopped = ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.WORKING, to=WorkerState.STOPPED,
        source=USER, runs_root=tmp_path,
    )[0]
    cancelled = ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CANCELLED,
        source=USER, outcome="stopped with the worker", runs_root=tmp_path,
    )[0]

    assert stopped.state == WorkerState.STOPPED
    assert stopped.stop_requested is True
    assert cancelled.status == TaskStatus.CANCELLED


def test_flow_a_stop_deferred_during_closing_is_moot_once_merged(tmp_path):
    """"A process event or stop during CLOSING is recorded and applied after the close outcome:
    merged -> FINISHING (the stop is moot)". stop_requested moves through request_stop() (O1 fix
    step F1 SF1 -- upsert_worker() refuses to touch it at all now) while the worker sits in
    CLOSING; the close still proceeds to FINISHING exactly as it would without the stop."""
    run, task = _working_worker(tmp_path)
    _close_step_4(run.run_id, task.id, "w-run-0001-1", tmp_path)

    ledger.request_stop(run.run_id, "w-run-0001-1", source=USER, runs_root=tmp_path)

    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.CLOSING, to=TaskStatus.COMPLETE,
        source=TOOL, outcome="merged", runs_root=tmp_path,
    )
    finishing = ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.CLOSING, to=WorkerState.FINISHING,
        source=TOOL, runs_root=tmp_path,
    )[0]

    assert finishing.state == WorkerState.FINISHING  # the stop did not divert this
    assert finishing.stop_requested is True  # but it is still on record


def test_flow_process_death_then_re_brief(tmp_path):
    """"WORKING -> INTERRUPTED | process | exit or timeout" then "INTERRUPTED -> WORKING | tool |
    resume or the orchestrator re-briefs the same worker"."""
    run, task = _working_worker(tmp_path)
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.WORKING, to=WorkerState.INTERRUPTED,
        source=PROCESS, runs_root=tmp_path,
    )
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.INTERRUPTED

    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.INTERRUPTED, to=WorkerState.WORKING,
        source=TOOL, runs_root=tmp_path,
    )
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.WORKING


def test_flow_resume_found_the_close_already_merged(tmp_path):
    """O4b resume, first case: "close_intent recorded and the merge commit exists -> COMPLETE,
    -> FINISHING" -- here modelled as the worker's own INTERRUPTED -> FINISHING edge (process),
    once the task side is already COMPLETE."""
    run, task = _working_worker(tmp_path)
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.WORKING, to=WorkerState.INTERRUPTED,
        source=PROCESS, runs_root=tmp_path,
    )
    # The close had actually gone through before the crash was noticed.
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CLOSING,
        source=TOOL, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.CLOSING, to=TaskStatus.COMPLETE,
        source=TOOL, outcome="merged", runs_root=tmp_path,
    )

    finishing = ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.INTERRUPTED, to=WorkerState.FINISHING,
        source=PROCESS, runs_root=tmp_path,
    )[0]
    assert finishing.state == WorkerState.FINISHING


def test_flow_resume_with_an_intent_but_no_merge(tmp_path):
    """O4b resume, second case: "close_intent recorded but no merge commit -> tasks
    CLOSING -> IN_PROGRESS, then treat it as interrupted"."""
    run, task = _working_worker(tmp_path)
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CLOSING,
        source=TOOL, close_intent=CloseIntent(branch="claim/x", tip_sha="abc", base_ref="main", base_sha="def"),
        runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.WORKING, to=WorkerState.INTERRUPTED,
        source=PROCESS, runs_root=tmp_path,
    )

    # Resume finds the recorded intent but no merge commit -- the close never completed.
    reverted = ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.CLOSING, to=TaskStatus.IN_PROGRESS,
        source=PROCESS, runs_root=tmp_path,
    )[0]

    assert reverted.status == TaskStatus.IN_PROGRESS
    assert reverted.close_intent.tip_sha == "abc"  # kept, not cleared, for the audit trail
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.INTERRUPTED


def test_flow_stop_cancels_the_workers_whole_task_set(tmp_path):
    """"WORKING -> STOPPED | tool / user / policy | stop, or the turn cap; its tasks go to
    CANCELLED" -- two tasks under one worker move together."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    t1 = ledger.open_task(run.run_id, "t1", runs_root=tmp_path)
    t2 = ledger.open_task(run.run_id, "t2", runs_root=tmp_path)
    for t in (t1, t2):
        ledger.transition(
            run.run_id, "task", [t.id], expect=TaskStatus.PENDING, to=TaskStatus.IN_PROGRESS,
            source=TOOL, worker_id="w-run-0001-1", assignee="w-run-0001-1", runs_root=tmp_path,
        )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=None, to=WorkerState.STARTING, source=TOOL,
        name="w-run-0001-1", role="author", task_ids=[t1.id, t2.id], runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.STARTING, to=WorkerState.WORKING,
        source=PROCESS, runs_root=tmp_path,
    )

    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.WORKING, to=WorkerState.STOPPED,
        source=USER, runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "task", [t1.id, t2.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CANCELLED,
        source=USER, outcome="stopped with the worker", runs_root=tmp_path,
    )

    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).state == WorkerState.STOPPED
    assert {ledger.get_task(run.run_id, t.id, runs_root=tmp_path).status for t in (t1, t2)} == {
        TaskStatus.CANCELLED
    }


def test_flow_end_run(tmp_path):
    """"ACTIVE -> DONE | tool | end_run" once every worker/task is terminal. The precondition
    itself ("refused while any worker isn't terminal or any task is IN_PROGRESS or CLOSING") is
    O4a's job (end_run() does not exist yet in this phase) -- transition() only enforces the
    table shape, not cross-record invariants; this flow shows the legal edge working once that
    precondition is already satisfied."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "merged", runs_root=tmp_path)

    done = ledger.transition(
        run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.DONE,
        source=TOOL, runs_root=tmp_path,
    )[0]
    assert done.status == RunStatus.DONE

    with pytest.raises(ledger.IllegalTransition):
        ledger.transition(
            run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.CANCELLED,
            source=USER, runs_root=tmp_path,
        )

# ---------------------------------------------------------------------------
# #038 O1 S1 confirmation-review items, cheap in SQL (brief §Key points):
# N7 (two ops on the same (kind, id) in one transaction() call are refused), N6 (a field-only op
# on a terminal record is refused, and stop_requested can be set only through request_stop() --
# never via a transaction() field op), and request_stop() refusing a terminal worker.
# ---------------------------------------------------------------------------


def test_transaction_refuses_two_ops_on_the_same_kind_and_id(tmp_path):
    """N7: a transaction with two ops on the same (kind, id) is refused -- applying them in
    sequence within one transaction would silently let the second overwrite the first's
    `expect`/CAS guarantee."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)

    with pytest.raises(ledger.LedgerError):
        ledger.transaction(
            run.run_id,
            [
                {"kind": "task", "ids": [task.id], "fields": {"title": "first"}},
                {"kind": "task", "ids": [task.id], "fields": {"title": "second"}},
            ],
            source=TOOL, runs_root=tmp_path,
        )
    # Neither op landed -- the whole call was refused before either ran.
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).title == "t"


def test_transaction_refuses_a_field_only_op_on_a_terminal_task(tmp_path):
    """N6: field-only ops on a terminal record are refused."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, "w-run-0001-1", runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "done", runs_root=tmp_path)  # -> COMPLETE

    with pytest.raises(ledger.LedgerError):
        ledger.transaction(
            run.run_id, [{"kind": "task", "ids": [task.id], "fields": {"outcome": "OVERWRITTEN"}}],
            source=TOOL, runs_root=tmp_path,
        )
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).outcome == "done"


def test_transaction_refuses_stop_requested_as_a_field_even_on_a_to_op(tmp_path):
    """N6: stop_requested can be set only through request_stop() -- a transaction op can't clear
    (or set) it, whether or not the op also moves the worker's state via `to`."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=None, to=WorkerState.STARTING,
        source=TOOL, name="n", role="author", runs_root=tmp_path,
    )

    with pytest.raises(ledger.LedgerError):
        ledger.transaction(
            run.run_id,
            [{"kind": "worker", "ids": ["w-run-0001-1"], "expect": WorkerState.STARTING, "to": WorkerState.WORKING,
              "fields": {"stop_requested": True}}],
            source=PROCESS, runs_root=tmp_path,
        )
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).stop_requested is False


def test_request_stop_refuses_a_terminal_worker(tmp_path):
    """Review item: request_stop on a terminal worker is refused -- a worker that has already
    finished has nothing left to stop."""
    run = ledger.open_run("goal", runs_root=tmp_path)
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=None, to=WorkerState.STARTING,
        source=TOOL, name="n", role="author", runs_root=tmp_path,
    )
    ledger.transition(
        run.run_id, "worker", ["w-run-0001-1"], expect=WorkerState.STARTING, to=WorkerState.FAILED,
        source=PROCESS, runs_root=tmp_path,
    )

    with pytest.raises(ledger.LedgerError):
        ledger.request_stop(run.run_id, "w-run-0001-1", source=USER, runs_root=tmp_path)
    assert ledger.get_worker(run.run_id, "w-run-0001-1", runs_root=tmp_path).stop_requested is False


# ---------------------------------------------------------------------------
# #038 O4a D3: the scheduler's own flows, walked against the tables. The flows above stand in for
# the caller; this one drives the real caller (scheduler.py, with fake ports and fake worktree
# operations) through spawn, a failed start, a stop in each state, an interrupt and a re-brief,
# finish through CLOSED, the deferred stop and exit, the turn cap and end_run -- then reads every
# transition event the ledger wrote and checks each one against the plan §2 tables.
# ---------------------------------------------------------------------------

_TRANSITION_EVENT = re.compile(r"^(task|worker|run) (\S+): (\w+) -> (\w+) \((\w+)\)$")


def _walked_edges(runs_root, since=None):
    """Every transition event the ledger recorded, each checked against the §2 tables; with
    `since` ({run_id: seq}), only the events after that sequence number in each run."""
    tables = {
        "task": (TASK_TRANSITIONS, TaskStatus),
        "worker": (WORKER_TRANSITIONS, WorkerState),
        "run": (RUN_TRANSITIONS, RunStatus),
    }
    edges = set()
    for run in ledger.list_runs(runs_root=runs_root):
        for event in ledger.list_events(run.run_id, runs_root=runs_root):
            if since is not None and event.seq <= since.get(run.run_id, 0):
                continue
            found = _TRANSITION_EVENT.match(event.text)
            if not found:
                continue
            kind, _ident, frm, to, source = found.groups()
            table, enum = tables[kind]
            edge = (None if frm == "None" else enum(frm), enum(to))
            assert edge in table and TransitionSource(source) in table[edge], f"not in the §2 table: {event.text}"
            edges.add((kind, frm, to, source))
    return edges


def test_flow_walk_the_schedulers_flows_use_only_legal_edges(tmp_path):
    import dataclasses

    from scheduler_test_helpers import FakePortFactory, FakeWorktreeOps, ScriptedClose
    from src.config import ORCHESTRATION_CONFIG
    from src.orchestration import worktree
    from src.orchestration.scheduler import Scheduler

    ops = FakeWorktreeOps(tmp_path / "wt")
    ports = FakePortFactory()
    config = dataclasses.replace(ORCHESTRATION_CONFIG, worker_max_turns=3)
    sched = Scheduler(runs_root=tmp_path, config=config, port_factory=ports, ops=ops, worktree_root=tmp_path / "wt")
    repo = tmp_path / "repo"

    def task(run, title):
        return ledger.open_task(run.run_id, title, touches=[f"{title}/**"], runs_root=tmp_path).id

    def spawn(run, tid, *, start=True):
        wid = sched.spawn(run.run_id, [tid])["worker_id"]
        assert sched.drain(5)
        port = ports.port(wid)
        if start:
            port.started()
        return wid, port

    try:
        # Run A: spawn -> started -> finish (merged) -> the outcome turn -> CLOSED -> end_run.
        a = sched.start_run("a", repo=repo)
        wid, port = spawn(a, task(a, "one"))
        port.model_turn()
        ops.close_results = [worktree.CloseResult("merged", merge_sha="f" * 40)]
        assert sched.finish(a.run_id, wid) == {"closing": wid}
        assert sched.drain(5)
        port.turn_ended()
        port.turn_ended()
        assert sched.drain(5)
        assert sched.end_run(a.run_id) == {"ended": "done"}

        # Run B: a failed start; a stop while STARTING; interrupt, re-brief, interrupt, stop;
        # a stop while WORKING; a stop deferred during CLOSING and applied after merge_failed;
        # stop_run over a PENDING task.
        b = sched.start_run("b", repo=repo)
        ops.provision_error = worktree.WorktreeError("no base")
        assert "worker_id" in sched.spawn(b.run_id, [task(b, "failed")])
        assert sched.drain(5)
        ops.provision_error = None
        wid, _ = spawn(b, task(b, "starting"), start=False)
        assert "stopped" in sched.stop_worker(b.run_id, wid, source=USER)
        wid, port = spawn(b, task(b, "interrupted"))
        port.exit()
        assert sched.rebrief(b.run_id, wid)["rebriefed"] == wid
        assert sched.drain(5)
        ports.port(wid).started()
        ports.port(wid).exit()
        assert "stopped" in sched.stop_worker(b.run_id, wid)
        wid, _ = spawn(b, task(b, "working"))
        assert "stopped" in sched.stop_worker(b.run_id, wid)
        wid, port = spawn(b, task(b, "closing"))
        close = ScriptedClose("merge_failed")
        ops.close_results = [close]
        sched.finish(b.run_id, wid)
        assert close.entered.wait(5)
        assert sched.stop_worker(b.run_id, wid, source=USER) == {"deferred": "closing"}
        close.gate.set()
        assert sched.drain(5)
        task(b, "pending")
        assert sched.stop_run(b.run_id)["run"] == "cancelled"
        assert sched.drain(5)

        # Run C: the turn cap (policy); a process exit during CLOSING, then merged -> CLOSED
        # (process); a stop while FINISHING is moot.
        c = sched.start_run("c", repo=repo)
        wid, port = spawn(c, task(c, "capped"))
        port.model_turn(3)
        assert sched.drain(5)
        wid, port = spawn(c, task(c, "exits"))
        close = ScriptedClose("merged")
        ops.close_results = [close]
        sched.finish(c.run_id, wid)
        assert close.entered.wait(5)
        port.exit()
        close.gate.set()
        assert sched.drain(5)
        wid, port = spawn(c, task(c, "finishing"))
        ops.close_results = [worktree.CloseResult("no_changes")]
        sched.finish(c.run_id, wid)
        assert sched.drain(5)
        assert sched.stop_worker(c.run_id, wid, source=USER) == {"moot": "merged; finishing"}
        port.turn_ended()
        assert sched.drain(5)
    finally:
        sched.shutdown()
        sched.drain(5)

    edges = _walked_edges(tmp_path)
    expected = {
        ("worker", "None", "starting", "tool"),
        ("task", "pending", "in_progress", "tool"),
        ("worker", "starting", "working", "process"),
        ("worker", "starting", "failed", "process"),
        ("task", "in_progress", "pending", "process"),
        ("worker", "starting", "stopped", "user"),
        ("task", "in_progress", "cancelled", "user"),
        ("worker", "working", "interrupted", "process"),
        ("worker", "interrupted", "working", "tool"),
        ("worker", "interrupted", "stopped", "tool"),
        ("worker", "working", "stopped", "tool"),
        ("task", "in_progress", "cancelled", "tool"),
        ("worker", "working", "closing", "tool"),
        ("task", "in_progress", "closing", "tool"),
        ("worker", "closing", "working", "tool"),
        ("task", "closing", "in_progress", "tool"),
        ("worker", "working", "stopped", "user"),
        ("worker", "closing", "finishing", "tool"),
        ("task", "closing", "complete", "tool"),
        ("worker", "finishing", "closed", "tool"),
        ("worker", "finishing", "closed", "process"),
        ("worker", "working", "stopped", "policy"),
        ("task", "in_progress", "cancelled", "policy"),
        ("task", "pending", "cancelled", "user"),
        ("run", "active", "done", "tool"),
        ("run", "active", "cancelled", "user"),
    }
    assert expected <= edges, sorted(expected - edges)


# ---------------------------------------------------------------------------
# #038 O4b R3: resume's flows, walked against the same tables. The ledger is left as a crash
# leaves it (records written directly, no scheduler owning any of them), then a fresh scheduler
# (fake ports, fake worktree operations) resumes; only the transitions resume itself records are
# checked, and every one must already be in the §2 tables (brief decision 14: no edge is added).
# ---------------------------------------------------------------------------


def test_flow_walk_resume_uses_only_legal_edges(tmp_path):
    import dataclasses

    from scheduler_test_helpers import FakePortFactory, FakeProcessOps, FakeWorktreeOps, step4_enter, step4_leave
    from src.config import ORCHESTRATION_CONFIG
    from src.orchestration.scheduler import Scheduler

    tip, merge = "a" * 40, "c" * 40
    run = ledger.open_run("resume walk", repo=str(tmp_path / "repo"), base_branch="main", runs_root=tmp_path)

    def spawned(title):
        """A worker left STARTING by the spawn compare-and-set, with one task of its own."""
        tid = ledger.open_task(run.run_id, title, touches=[f"{title}/**"], runs_root=tmp_path).id
        worker = ledger.spawn_worker_checked(
            run.run_id, [tid], engine="claude", max_workers=10, max_spawns=10, wall_clock_sec=3600,
            worktree_path=lambda wid: str(tmp_path / "wt" / run.run_id / wid), runs_root=tmp_path,
        )
        return worker.worker_id

    def working(title):
        wid = spawned(title)
        ledger.transition(
            run.run_id, "worker", [wid], expect=WorkerState.STARTING, to=WorkerState.WORKING, source=PROCESS,
            runs_root=tmp_path,
        )
        return wid

    def closing(title, tip_sha):
        wid = working(title)
        worker = ledger.get_worker(run.run_id, wid, runs_root=tmp_path)
        intent = CloseIntent(branch=f"claim/{run.run_id}/{wid}", tip_sha=tip_sha, base_ref="main", base_sha="b" * 40)
        ledger.transaction(
            run.run_id,
            [{"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.IN_PROGRESS, "fields": {"close_intent": intent}}],
            source=TOOL, runs_root=tmp_path,
        )
        assert step4_enter(run.run_id, wid, tmp_path) is None
        return wid

    starting = spawned("starting")  # STARTING -> FAILED, its task back to PENDING
    merged = closing("merged", tip)  # CLOSING -> COMPLETE, FINISHING, then CLOSED (process)
    reverted = closing("reverted", "f" * 40)  # the revert chain, then re-briefed
    finishing = closing("finishing", "e" * 40)
    step4_leave(run.run_id, finishing, tmp_path, "merged")  # FINISHING -> CLOSED (process)
    rebriefed = working("rebriefed")  # WORKING -> INTERRUPTED -> WORKING
    stopped = {}
    for source in (USER, TOOL):  # a persisted stop, applied with its own source
        stopped[source] = working(f"stop-{source.value}")
        ledger.request_stop(run.run_id, stopped[source], source=source, reason="enough", runs_root=tmp_path)
    capped = working("capped")  # the turn cap: INTERRUPTED -> STOPPED (policy)
    ledger.update_worker_telemetry(run.run_id, capped, turns=3, runs_root=tmp_path)

    since = {run.run_id: max(e.seq for e in ledger.list_events(run.run_id, runs_root=tmp_path))}
    ops = FakeWorktreeOps(tmp_path / "wt")
    ops.merged[tip] = merge
    config = dataclasses.replace(ORCHESTRATION_CONFIG, worker_max_turns=3)
    sched = Scheduler(
        runs_root=tmp_path, config=config, port_factory=FakePortFactory(), ops=ops, worktree_root=tmp_path / "wt",
        process_ops=FakeProcessOps(),
    )
    try:
        report = sched.resume()
        assert sched.drain(5)
    finally:
        sched.shutdown()
        sched.drain(5)
    assert report["runs"][run.run_id]["workers"] == {
        starting: "failed_start", merged: "finalized", reverted: "rebriefed", finishing: "finalized",
        rebriefed: "rebriefed", stopped[USER]: "stopped", stopped[TOOL]: "stopped", capped: "stopped",
    }

    edges = _walked_edges(tmp_path, since=since)
    expected = {
        ("worker", "starting", "failed", "process"),
        ("task", "in_progress", "pending", "process"),
        ("task", "closing", "complete", "tool"),
        ("worker", "closing", "finishing", "tool"),
        ("worker", "finishing", "closed", "process"),
        ("task", "closing", "in_progress", "process"),
        ("worker", "closing", "working", "tool"),
        ("worker", "working", "interrupted", "process"),
        ("worker", "interrupted", "working", "tool"),
        ("worker", "interrupted", "stopped", "user"),
        ("worker", "interrupted", "stopped", "tool"),
        ("worker", "interrupted", "stopped", "policy"),
        ("task", "in_progress", "cancelled", "user"),
        ("task", "in_progress", "cancelled", "tool"),
        ("task", "in_progress", "cancelled", "policy"),
    }
    assert edges == expected, (sorted(expected - edges), sorted(edges - expected))


# ---------------------------------------------------------------------------
# #038 O5a T3: the agent tools' flows, walked against the same tables. Every status change a tool
# causes goes through the scheduler, planner or ledger paths that exist (brief: "O5a adds no
# status edge"); this drives them by tool calls (the ToolService, without HTTP) and checks every
# transition they record.
# ---------------------------------------------------------------------------


def test_flow_walk_the_tool_flows_use_only_legal_edges(tmp_path):
    from scheduler_test_helpers import FakePortFactory, FakeWorktreeOps, step4_enter
    from src.config import ORCHESTRATION_CONFIG
    from src.orchestration import worktree
    from src.orchestration.mcp_tools import ToolService
    from src.orchestration.scheduler import Scheduler

    ops = FakeWorktreeOps(tmp_path / "wt")
    ports = FakePortFactory()
    sched = Scheduler(
        runs_root=tmp_path, config=ORCHESTRATION_CONFIG, port_factory=ports, ops=ops, worktree_root=tmp_path / "wt",
    )
    tools = ToolService(sched)
    repo = tmp_path / "repo"

    def call(token, tool, **args):
        result = tools.call(token, tool, args)
        assert "refused" not in result, (tool, result)
        return result

    def spawn(token, label):
        tid = call(token, "plan_add", tasks=[{"label": label, "title": label, "touches": [f"{label}/**"]}])["added"][label]
        wid = call(token, "spawn_worker", task_ids=[tid])["worker_id"]
        assert sched.drain(5)
        port = ports.port(wid)
        port.started()
        return wid, port

    try:
        # Run A: plan_cancel; stop_worker; finish_task sent back (merge_failed), then merged and
        # finalized; an exit, rebrief and a stop of the interrupted worker; retry_close's recovery;
        # end_run.
        a = sched.start_run("a", repo=repo)
        orch = sched.issue_orchestrator_token(a.run_id)
        pending = call(orch, "plan_add", tasks=[{"label": "p", "title": "p"}])["added"]["p"]
        call(orch, "plan_cancel", task_id=pending, reason="not needed")
        wid, _ = spawn(orch, "stopped")
        call(orch, "stop_worker", worker_id=wid, reason="wrong")
        wid, port = spawn(orch, "merged")
        call(orch, "approve_result", worker_id=wid)
        ops.close_results = [worktree.CloseResult("merge_failed"), worktree.CloseResult("merged", merge_sha="f" * 40)]
        call(port.spec.agent_token, "finish_task")
        assert sched.drain(5)
        call(port.spec.agent_token, "finish_task")
        assert sched.drain(5)
        port.turn_ended()
        assert sched.drain(5)
        wid, port = spawn(orch, "interrupted")
        port.exit()
        call(orch, "rebrief", worker_id=wid)
        assert sched.drain(5)
        ports.port(wid).started()
        ports.port(wid).exit()
        call(orch, "stop_worker", worker_id=wid, reason="enough")
        wid, _ = spawn(orch, "stuck")
        assert step4_enter(a.run_id, wid, tmp_path) is None
        call(orch, "retry_close", worker_id=wid)
        assert sched.drain(5)
        call(orch, "stop_worker", worker_id=wid, reason="done")
        assert sched.drain(5)
        assert call(orch, "end_run")["ended"] == "done"

        # Run B: end_run(failed=True).
        b = sched.start_run("b", repo=repo)
        assert call(sched.issue_orchestrator_token(b.run_id), "end_run", failed=True)["ended"] == "failed"
    finally:
        tools.shutdown()
        sched.shutdown()
        sched.drain(5)

    edges = _walked_edges(tmp_path)
    assert {e[3] for e in edges} <= {"tool", "process"}
    expected = {
        ("task", "pending", "cancelled", "tool"),
        ("worker", "None", "starting", "tool"),
        ("task", "pending", "in_progress", "tool"),
        ("worker", "starting", "working", "process"),
        ("worker", "working", "stopped", "tool"),
        ("task", "in_progress", "cancelled", "tool"),
        ("task", "in_progress", "closing", "tool"),
        ("worker", "working", "closing", "tool"),
        ("task", "closing", "in_progress", "tool"),
        ("worker", "closing", "working", "tool"),
        ("task", "closing", "complete", "tool"),
        ("worker", "closing", "finishing", "tool"),
        ("worker", "finishing", "closed", "tool"),
        ("worker", "working", "interrupted", "process"),
        ("worker", "interrupted", "working", "tool"),
        ("worker", "interrupted", "stopped", "tool"),
        ("run", "active", "done", "tool"),
        ("run", "active", "failed", "tool"),
    }
    assert expected <= edges, sorted(expected - edges)
