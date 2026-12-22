"""
Table-shape test for the plan §2 "State ownership" status tables (#038 O1 step 2).

src/orchestration/models.py encodes TASK_TRANSITIONS, WORKER_TRANSITIONS and RUN_TRANSITIONS as
data: (from, to) -> the set of TransitionSource values allowed to make that move. This file
re-derives each table directly from internal notes §2's three markdown tables and
asserts the encoded dict is exactly that -- not a superset, not a subset -- plus the three
TERMINAL_* sets. `ledger.transition()` itself (the code that checks a live transition against
these tables) is step 3; this only guards the tables' shape.
Run: python -m pytest tests/test_orchestration_models.py
"""

import os
import random
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.orchestration.models import (
    RUN_TRANSITIONS,
    TASK_TRANSITIONS,
    TERMINAL_RUN_STATUSES,
    TERMINAL_TASK_STATUSES,
    TERMINAL_WORKER_STATES,
    WORKER_TRANSITIONS,
    RunStatus,
    TaskRecord,
    TaskStatus,
    TransitionSource,
    WorkerState,
    _latest_attempt,
    derive_blocked_task_ids,
)

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER
PROCESS = TransitionSource.PROCESS
POLICY = TransitionSource.POLICY


def test_task_table_matches_plan_section_2_exactly():
    expected = {
        (None, TaskStatus.PENDING): {TOOL},
        (TaskStatus.PENDING, TaskStatus.IN_PROGRESS): {TOOL},
        (TaskStatus.IN_PROGRESS, TaskStatus.PENDING): {PROCESS},
        (TaskStatus.IN_PROGRESS, TaskStatus.CLOSING): {TOOL},
        (TaskStatus.CLOSING, TaskStatus.COMPLETE): {TOOL},
        (TaskStatus.CLOSING, TaskStatus.IN_PROGRESS): {TOOL, PROCESS},
        (TaskStatus.PENDING, TaskStatus.CANCELLED): {TOOL, USER},
        (TaskStatus.IN_PROGRESS, TaskStatus.CANCELLED): {TOOL, USER, POLICY},
        (TaskStatus.IN_PROGRESS, TaskStatus.FAILED): {TOOL},
    }
    assert {k: set(v) for k, v in TASK_TRANSITIONS.items()} == expected

    # CANCELLED is deliberately illegal from CLOSING (plan §2 note).
    assert (TaskStatus.CLOSING, TaskStatus.CANCELLED) not in TASK_TRANSITIONS


def test_task_terminal_statuses_are_exactly_the_ones_with_no_outgoing_edge():
    assert TERMINAL_TASK_STATUSES == {TaskStatus.COMPLETE, TaskStatus.CANCELLED, TaskStatus.FAILED}
    froms = {frm for frm, _ in TASK_TRANSITIONS if frm is not None}
    assert TERMINAL_TASK_STATUSES.isdisjoint(froms)


def test_worker_table_matches_plan_section_2_exactly():
    expected = {
        (None, WorkerState.STARTING): {TOOL},
        (WorkerState.STARTING, WorkerState.WORKING): {PROCESS},
        (WorkerState.STARTING, WorkerState.FAILED): {PROCESS},
        (WorkerState.STARTING, WorkerState.STOPPED): {USER, TOOL},
        (WorkerState.WORKING, WorkerState.CLOSING): {TOOL},
        (WorkerState.CLOSING, WorkerState.WORKING): {TOOL},
        (WorkerState.CLOSING, WorkerState.FINISHING): {TOOL},
        (WorkerState.FINISHING, WorkerState.CLOSED): {TOOL, PROCESS},
        (WorkerState.WORKING, WorkerState.INTERRUPTED): {PROCESS},
        (WorkerState.INTERRUPTED, WorkerState.WORKING): {TOOL},
        (WorkerState.INTERRUPTED, WorkerState.FINISHING): {PROCESS},
        (WorkerState.INTERRUPTED, WorkerState.STOPPED): {TOOL, USER, POLICY},
        (WorkerState.WORKING, WorkerState.STOPPED): {TOOL, USER, POLICY},
    }
    assert {k: set(v) for k, v in WORKER_TRANSITIONS.items()} == expected


def test_worker_terminal_states_match_plan_section_2():
    assert TERMINAL_WORKER_STATES == {WorkerState.CLOSED, WorkerState.STOPPED, WorkerState.FAILED}
    froms = {frm for frm, _ in WORKER_TRANSITIONS if frm is not None}
    assert TERMINAL_WORKER_STATES.isdisjoint(froms)


def test_run_table_matches_plan_section_2_exactly():
    expected = {
        (None, RunStatus.ACTIVE): {TOOL, USER},
        (RunStatus.ACTIVE, RunStatus.DONE): {TOOL},
        (RunStatus.ACTIVE, RunStatus.FAILED): {TOOL, USER},
        (RunStatus.ACTIVE, RunStatus.CANCELLED): {USER},
    }
    assert {k: set(v) for k, v in RUN_TRANSITIONS.items()} == expected


def test_run_terminal_statuses_match_plan_section_2():
    assert TERMINAL_RUN_STATUSES == {RunStatus.DONE, RunStatus.FAILED, RunStatus.CANCELLED}
    froms = {frm for frm, _ in RUN_TRANSITIONS if frm is not None}
    assert TERMINAL_RUN_STATUSES.isdisjoint(froms)


def test_every_transition_source_set_is_non_empty_and_a_subset_of_the_four_named_sources():
    all_sources = {TOOL, USER, PROCESS, POLICY}
    for table in (TASK_TRANSITIONS, WORKER_TRANSITIONS, RUN_TRANSITIONS):
        for edge, sources in table.items():
            assert sources, f"{edge} has no allowed source"
            assert set(sources) <= all_sources, f"{edge} has a source outside tool/user/process/policy"


def test_derive_blocked_task_ids_is_linear_on_a_two_wide_ladder():
    """SF4 (#038 O1 F2, review of a881e91..c6b48d2): derive_blocked_task_ids() walked each
    dependency chain from scratch for every task, so a diamond-shaped graph -- where many tasks
    share the same ancestors -- re-walked those shared ancestors once per descendant. On a "two
    -wide ladder" (task i PENDING, depends_on=[i-1, i-2], none of them dead) that recursion is
    Fibonacci-shaped: `any()` can't short-circuit on a False answer, so every level re-explores
    both branches down to the shared root. This is also the realistic worst case -- most of a
    run's life nothing is actually FAILED/CANCELLED, so most `claim_task` calls hit exactly this
    "everything's still alive" shape. Measured directly against the unmemoised algorithm (kept
    here only as a local replica so the fix can't accidentally delete the evidence): 4.2ms at
    n=15, 17.7ms at n=18, 47ms at n=20, 124ms at n=22 -- doubling every ~1.4 tasks, matching the
    review's 4.6s-at-40-tasks report. models._dependency_is_dead() now takes a `memo` dict shared
    across the whole derive_blocked_task_ids() call, so each task's dead/alive answer is computed
    once, making the whole derivation linear. This asserts correctness (nothing is blocked -- the
    ladder has no dead root) and a tightened bound (#038 O1 S2 nit: the original 2s ceiling was
    loose enough to hide a regression back to the exponential algorithm at this size -- it would
    still pass). Measured on this machine: median 0.5ms, max 0.7ms over 10 runs at n=200 (see
    HANDOFF_038_O1_sqlite.md's S2 report for this run's numbers). 200ms is ~280x that measured
    max, and the exponential version would take *minutes* at n=200 (doubling every ~1.4 tasks from
    124ms at n=22), so this bound still can't flake under full-suite load while it would reliably
    catch a regression."""
    n = 200
    tasks = [TaskRecord(id="t0", title="t0", status=TaskStatus.PENDING)]
    tasks.append(TaskRecord(id="t1", title="t1", status=TaskStatus.PENDING, depends_on=["t0"]))
    for i in range(2, n):
        tasks.append(
            TaskRecord(
                id=f"t{i}", title=f"t{i}", status=TaskStatus.PENDING,
                depends_on=[f"t{i - 1}", f"t{i - 2}"],
            )
        )

    start = time.perf_counter()
    blocked = derive_blocked_task_ids(tasks)
    elapsed = time.perf_counter() - start
    print(f"\nderive_blocked_task_ids median-shaped call: {elapsed * 1000:.3f}ms for {n} tasks")

    assert blocked == frozenset()  # nothing is dead, so nothing is derived-blocked
    assert elapsed < 0.2, f"derive_blocked_task_ids took {elapsed * 1000:.1f}ms for {n} tasks"


# ---------------------------------------------------------------------------
# #038 O1 S2 confirmation-review nit: BLOCKED memoisation on cyclic graphs. _dependency_is_dead()'s
# `memo` must never cache a result that was computed using the cycle guard's guessed `False` --
# see its docstring. Verified here by comparing derive_blocked_task_ids() against a from-scratch
# reimplementation with no cross-task memo at all (so it cannot have this bug by construction),
# across many random small graphs that include cycles.
# ---------------------------------------------------------------------------


def _unmemoized_dependency_is_dead(dep_id, by_id, retry_by_of, visiting) -> bool:
    """A deliberately unmemoised reimplementation of _dependency_is_dead()'s logic -- the ground
    truth this test checks the real (memoised) function against. Recomputes every node fresh on
    every call, so it cannot suffer the "cached a guess" bug by construction, at the cost of being
    exponential (fine at the small sizes this test uses)."""
    if dep_id in visiting:
        return False
    latest = _latest_attempt(dep_id, by_id, retry_by_of)
    if latest is None:
        return False
    if latest.status == TaskStatus.COMPLETE:
        return False
    if latest.status in TERMINAL_TASK_STATUSES:
        return True
    if latest.status != TaskStatus.PENDING:
        return False
    visiting = visiting | {dep_id}
    return any(
        _unmemoized_dependency_is_dead(d, by_id, retry_by_of, visiting) for d in latest.depends_on
    )


def _unmemoized_derive_blocked_task_ids(tasks) -> frozenset:
    by_id = {t.id: t for t in tasks}
    retry_by_of = {t.retry_of: t for t in tasks if t.retry_of}
    return frozenset(
        t.id
        for t in tasks
        if t.status == TaskStatus.PENDING
        and any(
            _unmemoized_dependency_is_dead(dep, by_id, retry_by_of, set()) for dep in t.depends_on
        )
    )


def _random_task_graph(rng: random.Random, n: int) -> list:
    """A random small task graph that may contain dependency cycles (the planner is specified to
    reject these -- this exercises _dependency_is_dead()'s "should never happen" fallback path,
    per its own docstring, on purpose)."""
    statuses = [
        TaskStatus.PENDING, TaskStatus.PENDING, TaskStatus.PENDING,
        TaskStatus.FAILED, TaskStatus.COMPLETE, TaskStatus.CANCELLED,
    ]
    ids = [f"t{i}" for i in range(n)]
    tasks = []
    for i in range(n):
        deps = [d for d in ids if d != ids[i] and rng.random() < 0.5]
        tasks.append(
            TaskRecord(id=ids[i], title=ids[i], status=rng.choice(statuses), depends_on=deps)
        )
    return tasks


def test_blocked_memoisation_matches_the_unmemoised_version_on_random_cyclic_graphs():
    """#038 O1 S2 confirmation-review nit: before this step's fix, the memoised
    derive_blocked_task_ids() could cache a result computed from the cycle guard's guess (see
    _dependency_is_dead()'s docstring) and hand that wrong, cached answer to an unrelated task that
    reached the same node through a different, cycle-free path. Reproduced directly against the
    pre-fix algorithm: 8 divergences in 2000 random trials at n=3..7 (seed 1). This test runs the
    *current* (fixed) derive_blocked_task_ids() against the always-correct unmemoised
    reimplementation above across many random cyclic graphs and asserts they never disagree."""
    rng = random.Random(20260924)
    for _trial in range(3000):
        n = rng.randint(3, 8)
        tasks = _random_task_graph(rng, n)
        assert derive_blocked_task_ids(tasks) == _unmemoized_derive_blocked_task_ids(tasks)
