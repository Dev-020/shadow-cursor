"""
Test-only helpers for driving the orchestration ledger (#038) past states that only O3's
worktree/merge machinery (not yet built) normally reaches.

#038 O1 S2 confirmation-review nit: close_task_for_tests() used to live in src/orchestration/
ledger.py even though nothing in src/ calls it -- production code has no business shipping a
test double for its own close operation. Moved here, the one place tests import it from.
"""

from __future__ import annotations

from datetime import datetime, timezone

from src.orchestration import ledger
from src.orchestration.models import TaskRecord, TaskStatus, TransitionSource, WorkerRecord, WorkerState


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def close_task_for_tests(
    run_id: str,
    task_id: str,
    outcome: str,
    *,
    status: TaskStatus = TaskStatus.COMPLETE,
    source: TransitionSource = TransitionSource.TOOL,
    runs_root=None,
) -> TaskRecord:
    """Stands in for "claim, then reach a terminal outcome" wherever a test needs a task past
    IN_PROGRESS without driving the full close-step-4 transaction itself (the real close operation
    is O3's worktree/merge machinery plus the close-step-4 transaction, plan §4 Component C).
    COMPLETE is a two-hop close (IN_PROGRESS -> CLOSING -> COMPLETE, plan §2's close step 4);
    FAILED is direct (IN_PROGRESS -> FAILED) -- there is no CLOSING hop for a failure. An
    already-terminal task, or one that was never claimed (still PENDING), raises IllegalTransition:
    the compare-and-set's own `expect` check.
    """
    if status == TaskStatus.COMPLETE:
        ledger.transition(
            run_id, "task", [task_id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CLOSING,
            source=source, runs_root=runs_root,
        )
        return ledger.transition(
            run_id, "task", [task_id], expect=TaskStatus.CLOSING, to=TaskStatus.COMPLETE,
            source=source, outcome=outcome, closed_at=_now_iso(), runs_root=runs_root,
        )[0]
    if status == TaskStatus.FAILED:
        return ledger.transition(
            run_id, "task", [task_id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.FAILED,
            source=source, outcome=outcome, closed_at=_now_iso(), runs_root=runs_root,
        )[0]
    raise ledger.LedgerError(
        f"close_task_for_tests cannot reach {status} directly; see cancel_task for CANCELLED"
    )


def start_worker_for_tests(
    run_id: str,
    worker_id: str,
    task_ids: list[str],
    *,
    name: str = "worker",
    role: str = "author",
    runs_root=None,
) -> WorkerRecord:
    """Stands in for O4a's spawn (#038 O3 C2): a WORKING worker holding `task_ids`, each moved
    PENDING -> IN_PROGRESS with this worker as assignee. Uses transaction() ops and legal plan §2
    transitions only, the shape spawn's compare-and-set will have: the spawn count, the tasks and
    the worker's creation in one transaction (source tool), then STARTING -> WORKING when the
    session starts (source process)."""
    ledger.transaction(
        run_id,
        [
            {"kind": "run", "ids": [run_id], "fields": {"spawn_count": lambda r: r.spawn_count + 1}},
            {
                "kind": "task", "ids": list(task_ids), "expect": TaskStatus.PENDING,
                "to": TaskStatus.IN_PROGRESS,
                "fields": {"assignee": worker_id, "worker_id": worker_id, "claimed_at": _now_iso()},
            },
            {
                "kind": "worker", "ids": [worker_id], "expect": None, "to": WorkerState.STARTING,
                "fields": {
                    "name": name, "role": role, "task_ids": list(task_ids),
                    "branch": f"claim/{run_id}/{worker_id}",
                },
            },
        ],
        source=TransitionSource.TOOL, runs_root=runs_root,
    )
    return ledger.transition(
        run_id, "worker", [worker_id], expect=WorkerState.STARTING, to=WorkerState.WORKING,
        source=TransitionSource.PROCESS, runs_root=runs_root,
    )[0]
