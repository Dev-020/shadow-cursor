"""
Pure dataclasses and enums for the orchestration ledger (#038).

No I/O, no Qt — importable by tests without a display. Field names on TaskRecord,
WorkerRecord and EventRecord are chosen to match the dashboard widgets they eventually
feed (SwarmCard.__init__ in src/inspector_views.py, WorkLogEntry._get_category_icon,
StepNodeState in src/task_widget.py) so the projection layer (src/orchestration/state.py,
not yet built) can pass ledger records through with minimal translation.

O1 (plan §2 "State ownership"): a status changes only through `ledger.transition()`
(step 3), which checks the legal-transition tables below against one of four named
sources. The tables are encoded here, as data, exactly as plan §2 states them -- see
TASK_TRANSITIONS / WORKER_TRANSITIONS / RUN_TRANSITIONS and their TERMINAL_* sets.
`transition()` enforcement itself is step 3; this phase only makes the tables exist and
ripples the renamed enums through their readers/writers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class TransitionSource(Enum):
    """The four, and only four, named sources of a status change (plan §2)."""

    TOOL = "tool"  # an agent's tool call: plan_add, spawn_worker, finish_task, ...
    USER = "user"  # a user action: Swarm stop, an approval click, stop run
    PROCESS = "process"  # a process event: exit, timeout, a spawn's provisioning/start failing
    POLICY = "policy"  # a limit the user configured: turn cap, spawn count, wall-clock limit


class TaskStatus(Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    CLOSING = "closing"
    COMPLETE = "complete"
    CANCELLED = "cancelled"
    FAILED = "failed"


# Statuses that never transition further. A record in one of these states keeps its
# outcome text forever — see AGENTS.md invariant "records are never deleted".
TERMINAL_TASK_STATUSES = frozenset({TaskStatus.COMPLETE, TaskStatus.CANCELLED, TaskStatus.FAILED})

# The Task table (plan §2 "Task"). Keys are (from, to); `from=None` is a creation edge.
# CANCELLED is deliberately illegal from CLOSING -- a stop that arrives during a close sets
# stop_requested instead (applied after the close outcome); see plan §2 note.
TASK_TRANSITIONS: dict[tuple[TaskStatus | None, TaskStatus], frozenset[TransitionSource]] = {
    (None, TaskStatus.PENDING): frozenset({TransitionSource.TOOL}),  # plan_add
    (TaskStatus.PENDING, TaskStatus.IN_PROGRESS): frozenset({TransitionSource.TOOL}),  # spawn_worker
    (TaskStatus.IN_PROGRESS, TaskStatus.PENDING): frozenset({TransitionSource.PROCESS}),  # spawn failed
    (TaskStatus.IN_PROGRESS, TaskStatus.CLOSING): frozenset({TransitionSource.TOOL}),  # close step 4
    (TaskStatus.CLOSING, TaskStatus.COMPLETE): frozenset({TransitionSource.TOOL}),  # merged / no_changes
    (TaskStatus.CLOSING, TaskStatus.IN_PROGRESS): frozenset(
        {TransitionSource.TOOL, TransitionSource.PROCESS}
    ),  # merge refused, base/branch moved, or resume found an intent without a merge
    (TaskStatus.PENDING, TaskStatus.CANCELLED): frozenset(
        {TransitionSource.TOOL, TransitionSource.USER}
    ),  # plan_cancel, stop_run
    (TaskStatus.IN_PROGRESS, TaskStatus.CANCELLED): frozenset(
        {TransitionSource.TOOL, TransitionSource.USER, TransitionSource.POLICY}
    ),  # stop_worker / stop_run for the whole set, or a turn-cap stop
    (TaskStatus.IN_PROGRESS, TaskStatus.FAILED): frozenset({TransitionSource.TOOL}),  # gave up
}


class WorkerState(Enum):
    STARTING = "starting"
    WORKING = "working"
    CLOSING = "closing"
    FINISHING = "finishing"
    CLOSED = "closed"
    INTERRUPTED = "interrupted"
    STOPPED = "stopped"
    FAILED = "failed"


TERMINAL_WORKER_STATES = frozenset({WorkerState.CLOSED, WorkerState.STOPPED, WorkerState.FAILED})

# WorkerRecord.resume_mark's values (#038 O4b), besides None. See WorkerRecord.
RESUME_MARKS = frozenset({"interrupted", "reverted", "left"})

# The Worker table (plan §2 "Worker"). FAILED means a failed start (STARTING -> FAILED only) --
# a crash or exit mid-task is WORKING -> INTERRUPTED, not FAILED (plan §4 Component A: "d8345d2's
# FAILED (a worker crash) maps to INTERRUPTED; the table's own FAILED means a failed start").
WORKER_TRANSITIONS: dict[tuple[WorkerState | None, WorkerState], frozenset[TransitionSource]] = {
    (None, WorkerState.STARTING): frozenset({TransitionSource.TOOL}),  # created in the spawn CAS
    (WorkerState.STARTING, WorkerState.WORKING): frozenset({TransitionSource.PROCESS}),  # session started
    (WorkerState.STARTING, WorkerState.FAILED): frozenset({TransitionSource.PROCESS}),  # provision/start failed
    (WorkerState.STARTING, WorkerState.STOPPED): frozenset(
        {TransitionSource.USER, TransitionSource.TOOL}
    ),  # stop_run won the race against a still-starting worker
    (WorkerState.WORKING, WorkerState.CLOSING): frozenset({TransitionSource.TOOL}),  # close step 4
    (WorkerState.CLOSING, WorkerState.WORKING): frozenset({TransitionSource.TOOL}),  # merge refused / moved
    (WorkerState.CLOSING, WorkerState.FINISHING): frozenset({TransitionSource.TOOL}),  # merged / no_changes
    (WorkerState.FINISHING, WorkerState.CLOSED): frozenset(
        {TransitionSource.TOOL, TransitionSource.PROCESS}
    ),  # process stopped, transcript saved, teardown done
    (WorkerState.WORKING, WorkerState.INTERRUPTED): frozenset({TransitionSource.PROCESS}),  # exit or timeout
    (WorkerState.INTERRUPTED, WorkerState.WORKING): frozenset({TransitionSource.TOOL}),  # resume / re-brief
    (WorkerState.INTERRUPTED, WorkerState.FINISHING): frozenset(
        {TransitionSource.PROCESS}
    ),  # resume found the close already merged
    (WorkerState.INTERRUPTED, WorkerState.STOPPED): frozenset(
        {TransitionSource.TOOL, TransitionSource.USER, TransitionSource.POLICY}
    ),
    (WorkerState.WORKING, WorkerState.STOPPED): frozenset(
        {TransitionSource.TOOL, TransitionSource.USER, TransitionSource.POLICY}
    ),  # stop, or the turn cap; its tasks go to CANCELLED
}


class RunStatus(Enum):
    ACTIVE = "active"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_RUN_STATUSES = frozenset({RunStatus.DONE, RunStatus.FAILED, RunStatus.CANCELLED})

# The Run table (plan §2 "Run").
RUN_TRANSITIONS: dict[tuple[RunStatus | None, RunStatus], frozenset[TransitionSource]] = {
    (None, RunStatus.ACTIVE): frozenset({TransitionSource.TOOL, TransitionSource.USER}),  # refused on detached HEAD
    (RunStatus.ACTIVE, RunStatus.DONE): frozenset({TransitionSource.TOOL}),  # end_run
    (RunStatus.ACTIVE, RunStatus.FAILED): frozenset({TransitionSource.TOOL, TransitionSource.USER}),
    (RunStatus.ACTIVE, RunStatus.CANCELLED): frozenset({TransitionSource.USER}),  # stop run
}


@dataclass
class CloseIntent:
    """Recorded on a task at close step 4 so a resume (after a process death) can tell whether
    the close it finds mid-flight already merged (plan §2, close decided by one compare-and-set)."""

    branch: str | None = None
    tip_sha: str | None = None
    base_ref: str | None = None
    base_sha: str | None = None


@dataclass
class TaskRecord:
    id: str
    title: str
    description: str = ""
    status: TaskStatus = TaskStatus.PENDING
    depends_on: list[str] = field(default_factory=list)
    # Declared file globs this task will touch, used by policy.may_fan_out's overlap check.
    touches: list[str] = field(default_factory=list)
    worker_id: str | None = None
    engine: str | None = None
    branch: str | None = None
    worktree_path: str | None = None
    created_at: str | None = None
    claimed_at: str | None = None
    closed_at: str | None = None
    outcome: str | None = None
    attempts: int = 0
    # Who/what this task is assigned to right now (a worker_id once spawned).
    assignee: str | None = None
    # Amendments delivered to an IN_PROGRESS task's worker (plan Q11), append-only and dated.
    # Each entry is one dated note string (e.g. "2026-09-25T12:00:00+00:00: widen the scope to
    # include tests"), not a structured dict -- #038 O2 (plan §4 Component B): ledger.py's
    # update_task() type-checks this as a list[str], planner.amend_task() is what stamps the
    # timestamp on before appending.
    amendments: list[str] = field(default_factory=list)
    # Set on a retry: a new task's id, pointing at the failed attempt it replaces. ready_tasks()
    # treats a dependency as met when the task *or its latest retry* is COMPLETE (plan §2).
    retry_of: str | None = None
    # The close intent recorded before a merge is attempted (plan §2 "Close decided by one CAS").
    close_intent: CloseIntent | None = None


def latest_attempt(task_id: str, tasks: list["TaskRecord"]):
    """Public helper: follow `retry_of` forward from `task_id` to the newest task that replaced
    it, if any -- plan §2: "ready_tasks treats a dependency as met when the task *or its latest
    retry* is COMPLETE". `ledger.ready_tasks()` uses this directly; `derive_blocked_task_ids()`
    below uses the same walk through its own internal `_latest_attempt` (which takes the indices
    pre-built, since it recurses)."""
    by_id = {t.id: t for t in tasks}
    retry_by_of = {t.retry_of: t for t in tasks if t.retry_of}
    return _latest_attempt(task_id, by_id, retry_by_of)


def _latest_attempt(task_id: str, by_id: dict[str, "TaskRecord"], retry_by_of: dict[str, "TaskRecord"]):
    """Follow `retry_of` forward from `task_id` to the newest task that replaced it, if any.
    `retry_of` points backward (a retry's own field names the attempt it replaces), so finding
    the *latest* attempt means walking the reverse index `retry_by_of` (old id -> its retry)
    until a task with no further retry is reached."""
    current = by_id.get(task_id)
    seen: set[str] = set()
    while current is not None and current.id in retry_by_of and current.id not in seen:
        seen.add(current.id)
        current = retry_by_of[current.id]
    return current


def _dependency_is_dead(
    dep_id: str,
    by_id: dict[str, "TaskRecord"],
    retry_by_of: dict[str, "TaskRecord"],
    visiting: set[str],
    memo: dict[str, bool],
) -> tuple[bool, bool]:
    """Returns `(dead, provisional)`. `dead` is True if `dep_id` (or its latest retry) can never
    reach COMPLETE: it is itself terminal and not COMPLETE, or it is PENDING and transitively
    blocked behind a dead dependency of its own (plan §2 O1 step 3: BLOCKED is derived and
    transitive, e.g. a fails -> b blocked -> c blocked). `visiting` guards a dependency cycle (the
    planner is specified to reject these; this is just a non-crashing fallback -- see #051 item 2).

    SF4 (O1 F2): without `memo`, a diamond- or ladder-shaped dependency graph re-walks the same
    shared ancestors once per descendant that reaches them, which is exponential in the graph's
    depth (4.6s at 40 tasks in the review's measurement). `memo` caches each dep_id's *fully
    resolved* answer so every node's dead/alive status is computed at most once per call to
    `derive_blocked_task_ids()`, making the whole derivation linear in the number of tasks + edges.

    Confirmation-review nit (#038 O1 S2): the cycle guard's `False` (returned when `dep_id in
    visiting`) is only a guess for the duration of the recursion that is still resolving `dep_id`
    higher up the call stack -- it must never be cached as `dep_id`'s answer (the docstring already
    said so), but the *old* code still cached the answer of any node whose own `any()` was computed
    using that guess, one level up. On a real cyclic graph (dependency cycles are a "should never
    happen" fallback, not the common case, but the planner's own rejection of them isn't in place
    yet) that let a wrong `False`/`True` get memoized and then reused by an unrelated task that
    reaches the same node through a different, cycle-free path. `provisional=True` marks a result
    that depended on such a guess, so it is returned to the caller but never written to `memo`; it
    also propagates through `any()`: a `False` produced by combining a provisional sub-result with
    other `False`s is itself provisional (a later-resolved cycle node could have flipped it to
    True), while a `True` is never provisional (the guard only ever contributes `False`, so a True
    always came from a genuinely terminal dependency)."""
    if dep_id in memo:
        return memo[dep_id], False
    if dep_id in visiting:
        return False, True  # cycle guard: a guess, not a resolved answer for dep_id
    latest = _latest_attempt(dep_id, by_id, retry_by_of)
    if latest is None:
        result, provisional = False, False  # a dangling depends_on entry is not this function's problem
    elif latest.status == TaskStatus.COMPLETE:
        result, provisional = False, False
    elif latest.status in TERMINAL_TASK_STATUSES:  # FAILED or CANCELLED, COMPLETE excluded above
        result, provisional = True, False
    elif latest.status != TaskStatus.PENDING:
        result, provisional = False, False  # IN_PROGRESS / CLOSING: still alive, just not done yet
    else:
        visiting = visiting | {dep_id}
        sub_results = [
            _dependency_is_dead(d, by_id, retry_by_of, visiting, memo) for d in latest.depends_on
        ]
        result = any(dead for dead, _ in sub_results)
        # A True is always trustworthy (see docstring); a False is provisional only if it was
        # possibly influenced by an unresolved cycle guess -- and only when that guess could still
        # have changed the outcome, i.e. the overall answer here is False.
        provisional = (not result) and any(prov for _, prov in sub_results)
    if not provisional:
        memo[dep_id] = result
    return result, provisional


def derive_blocked_task_ids(tasks: list["TaskRecord"]) -> frozenset[str]:
    """The set of PENDING task ids that can never become ready: plan §2 "BLOCKED is derived in
    the projection, never stored". A task is blocked if any dependency -- followed through
    `retry_of` to its latest attempt -- is dead (FAILED/CANCELLED and not superseded by a
    COMPLETE retry) or is itself blocked, walked transitively. Pure function, no I/O: callers
    (`ledger.ready_tasks()`, `state.py`'s projection) supply the task list they already have.

    SF4 (O1 F2): a `memo` dict is shared across every task's walk in this call, so shared
    ancestors are resolved once instead of once per descendant -- see `_dependency_is_dead`.
    """
    by_id = {t.id: t for t in tasks}
    retry_by_of = {t.retry_of: t for t in tasks if t.retry_of}
    memo: dict[str, bool] = {}
    return frozenset(
        t.id
        for t in tasks
        if t.status == TaskStatus.PENDING
        and any(
            _dependency_is_dead(dep, by_id, retry_by_of, set(), memo)[0] for dep in t.depends_on
        )
    )


@dataclass
class WorkerRecord:
    worker_id: str
    name: str
    role: str
    # -- lifecycle --
    task_ids: list[str] = field(default_factory=list)
    branch: str | None = None
    worktree_path: str | None = None
    engine: str | None = None
    state: WorkerState = WorkerState.STARTING
    stop_requested: bool = False
    # #038 O4b (schema v3, decision 1): what a crash would otherwise lose from the scheduler's
    # memory. `brief` is the orchestrator's spawn brief (written in the spawn compare-and-set, so a
    # re-brief after a restart isn't empty); `stop_source` (a TransitionSource value) and
    # `stop_reason` are written with `stop_requested` by request_stop(), so a deferred stop is
    # applied with its own source after a restart. None on a record from before v3.
    brief: str | None = None
    stop_source: str | None = None
    stop_reason: str | None = None
    # #038 O4b (step R3): resume's own bookkeeping on an INTERRUPTED worker, written in the same
    # transaction as the interruption (or revert) it describes, so a resume cut short still knows
    # next time who interrupted the worker. One of RESUME_MARKS or None: "interrupted" (resume
    # interrupted it; a re-brief is owed), "reverted" (the same, after resume put back a close
    # that never merged: the re-brief says finish_task must be called again), "left" (a re-brief
    # failed; the worker is left to the orchestrator). Only INTERRUPTED carries one: the ledger
    # clears it on every transition to another state. Lifecycle, not telemetry: only
    # transition()/transaction() write it.
    resume_mark: str | None = None
    # #038 O5a (schema v4, decision 11): when the orchestrator approved this worker's result
    # (approve_result), an ISO time, else None. finish_task is refused without it. Lifecycle, not
    # telemetry: written only by ledger.approve_result_checked() and cleared only by a redirect
    # (ledger.file_redirect()); every state move -- a close outcome that sends the work back, a
    # re-brief, resume -- leaves it as it is.
    result_approved_at: str | None = None
    # -- telemetry (kept separate from lifecycle; see update_worker_telemetry(), step 3) --
    current_query: str = ""
    started_at: str | None = None
    tokens: int = 0
    token_percent: float = 0.0
    last_tool: str | None = None
    turns: int = 0
    # #038 O4b (decision 2): the worker process's PID and its creation time
    # (worktree._process_identity), recorded when the port reports on_started and cleared when the
    # scheduler stops the port. Resume kills a recorded process only while both still match, so a
    # reused PID is never killed.
    pid: int | None = None
    pid_started: int | None = None


# Categories match WorkLogEntry._get_category_icon (src/inspector_views.py). "thinking" added in
# O1 step 4 (#052 item 3) so the Work Log's Thinking filter (WorkLogEntry._matches_filter, which
# already special-cases category == "thinking") can match events append_event() is asked to log.
EVENT_CATEGORIES = frozenset({"plan", "decision", "tool", "status", "error", "approval", "thinking"})


@dataclass
class EventRecord:
    seq: int
    ts: str
    category: str
    text: str
    task_id: str | None = None
    worker_id: str | None = None


class ApprovalStatus(Enum):
    WAITING = "waiting"
    APPROVED = "approved"
    DENIED = "denied"
    ALWAYS = "always"


# resolve_approval's own small table (#050 item 5, plan §4 Component A): a WAITING approval may
# resolve to APPROVED/DENIED/ALWAYS and nothing else -- in particular, an already-resolved
# approval cannot be re-resolved (the bug that let a double-click or a race silently clear
# `scope`). Every source may resolve an approval; only the (from, to) shape is restricted here.
APPROVAL_TRANSITIONS: dict[tuple[ApprovalStatus, ApprovalStatus], frozenset[TransitionSource]] = {
    (ApprovalStatus.WAITING, ApprovalStatus.APPROVED): frozenset(TransitionSource),
    (ApprovalStatus.WAITING, ApprovalStatus.DENIED): frozenset(TransitionSource),
    (ApprovalStatus.WAITING, ApprovalStatus.ALWAYS): frozenset(TransitionSource),
}


@dataclass
class ApprovalRecord:
    approval_id: str
    command: str
    description: str
    requester: str
    task_id: str | None = None
    status: ApprovalStatus = ApprovalStatus.WAITING
    scope: str | None = None
    created_at: str | None = None
    resolved_at: str | None = None


@dataclass
class ChatMessageRecord:
    message_id: str
    seq: int
    sender: str
    text: str
    ts: str
    role: str = "agent"  # "agent" | "user" — matches MessageBubble(role=...) in src/chat_widget.py
    task_id: str | None = None
    # Which channel this message belongs to (#052 item 2): defaults to the run's main channel so
    # the mail/notification mirror (plan §4 Component A, step 4) doesn't swamp the Chat panel.
    channel: str = "run"


@dataclass
class RunRecord:
    run_id: str
    goal: str
    engine: str = "claude"
    status: RunStatus = RunStatus.ACTIVE
    created_at: str | None = None
    closed_at: str | None = None
    # The branch checked out in the primary tree when the run started (plan Q8: "recorded on the
    # run at start"); sync and merge both use it. Wired up by O3/O4; O1 (fix step F1 SF3) only
    # adds the field so ledger.transaction()'s spawn/close flows have somewhere to read it from.
    base_branch: str | None = None
    # A lifetime total of workers spawned for this run (plan Q12: "at most 5 workers spawned per
    # run ... every new worker counts"), incremented inside the spawn transaction. Not a
    # concurrency count -- that's max_workers (Q4).
    spawn_count: int = 0
    # True for a run imported from the pre-O1 JSON layout (HANDOFF_038_O1_sqlite.md step S2:
    # "on first open of a database, import old JSON run folders ... mark imported runs
    # legacy=True, so a later resume can skip them"). False for every run created by open_run().
    legacy: bool = False
    # #038 O4a: the target repository's root (the agents' workspace, plan Q8). A run without one,
    # or without a base_branch, can't spawn (#056 wires the dashboard's runs to a repo).
    repo: str | None = None
    # #038 O4a (plan Q12): seconds the user added to the run's wall-clock limit with extend_run().
    # The deadline is created_at + OrchestrationConfig.run_wall_clock_sec + this.
    wall_clock_extra_sec: float = 0.0
    # #038 O6 (decision 12, schema v5): the run's orchestrator process -- its PID and creation
    # time, recorded when its session starts and cleared when it exits or is detached -- so a
    # resume after a hard crash can kill an orphaned orchestrator the way it kills a worker's.
    # Telemetry: written only by ledger.record_orchestrator_pid / clear_orchestrator_pid.
    orchestrator_pid: int | None = None
    orchestrator_pid_started: int | None = None


# Allowed values for MailRecord.kind (plan §4 Component A).
MAIL_KINDS = frozenset({"note", "question", "reply", "report", "notice", "outcome"})


@dataclass
class MailRecord:
    """An inter-agent message routed through the orchestrator (plan §4 Component A, step 4's
    mailbox: `runs/<run>/mailbox/<recipient>/<id>.json`, never deleted)."""

    id: str
    from_: str
    to: str
    kind: str
    filed_at: str
    body: str
    in_reply_to: str | None = None
    # Hops are computed from the caller-supplied triggering delivery, never from in_reply_to, and
    # count `tell` as well as `mail` (plan §4 Component A).
    hops: int = 0
    delivered_at: str | None = None
    read_at: str | None = None
    channel: str = "run"


@dataclass
class NotificationRecord:
    """User-facing notice (plan Q6): everything goes to the Chat panel; at urgency >= "attention"
    also a tray toast and the ambient status pill (coalesced to at most one toast a minute)."""

    id: str
    text: str
    urgency: str = "info"  # "info" | "attention" | "urgent" (plan Q6)
    created_at: str | None = None
    read_at: str | None = None
    channel: str = "run"
