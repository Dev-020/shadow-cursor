"""
Planner: the Orchestrator Agent's task store (#038 Phase O2, plan §4 Component B).

`planner.py` is the only API the orchestrator (through tools, from O5a on) uses to add, amend,
retry, cancel and inspect tasks. It calls no model -- the agent does the planning. It is thin
because the ledger already enforces the rules (status tables, compare-and-set, append-only
amendments, terminal-task refusals): this module validates input, maps a batch's local labels to
ledger-allocated ids, and routes every write through ledger.py's public API (open_tasks(),
amend_task_checked(), widen_scope_checked(), cancel_task()) -- never around it.

Fix step F (Opus review of f5a6940..c98a6c3): every status-dependent decision that used to be
made from a pre-transaction read here (amend_task's terminal/CLOSING/mail-to check, its
depends_on cycle check) now happens *inside* the ledger's write transaction, using a fresh,
locked read (see ledger.amend_task_checked()/widen_scope_checked()) -- this module still performs
the same validation, but as a callable the ledger invokes with transaction-fresh data, or as a
best-effort pre-check kept only to raise a friendlier PlannerError in the common, non-racing case
(the ledger's own fresh check is what's authoritative; see amend_task()'s docstring).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import PureWindowsPath, Path

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger
from src.orchestration.models import (
    latest_attempt,
    TaskRecord,
    TaskStatus,
    TERMINAL_TASK_STATUSES,
)


class PlannerError(Exception):
    """Raised by add_tasks()/amend_task()/retry_task()/cancel_task()/widen_scope() when this
    module's own validation refuses the call; nothing is written. A ledger-level failure this
    module did not itself validate (an unknown run, a run that isn't ACTIVE) propagates as
    ledger.LedgerError instead, undisguised."""


@dataclass
class PlannedTask:
    """One task as the orchestrator named it in a add_tasks() batch -- `label` and `depends_on`
    are the batch's own local labels (e.g. "T1"), not ledger ids, until add_tasks() resolves
    them. `depends_on` may also already be a real, existing task id (a batch task depending on
    work from an earlier plan)."""

    label: str
    title: str
    description: str = ""
    depends_on: list[str] = field(default_factory=list)
    touches: list[str] = field(default_factory=list)


class AddTasksResult(list):
    """add_tasks()'s return value: list[TaskRecord] (the historical shape -- every existing
    caller, including `[task] = add_tasks(...)` and `records[0].id`, keeps working unchanged)
    plus `.label_map` (#038 O2 fix step F, S9: "add_tasks returns the label -> id mapping"), the
    batch's local label -> allocated id mapping, carried alongside it rather than replacing it."""

    def __init__(self, records, label_map: dict[str, str]):
        super().__init__(records)
        self.label_map = dict(label_map)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Graph validation -- salvaged from git show ea88900:src/orchestration/planner.py
# (_escapes_repo, _topological_order, _validate_plan), adapted for O2: add_tasks() validates a
# batch against the run's *existing* tasks too, not just the batch's own local ids, and
# _escapes_repo() gains the drive-relative "C:foo" check the old version left open, then (fix
# step F, S7) is made purely lexical.
# ---------------------------------------------------------------------------

# S7 (#038 O2 fix step F): a "~", "$" or "%" anywhere in a path segment is refused -- shell/env
# expansion markers a glob has no business containing (repo-relative globs are matched literally
# against a diff's file list, never expanded).
_EXPANSION_MARKERS = ("~", "$", "%")


def _escapes_repo(glob_pattern, repo_root: Path) -> bool:
    """True if a `touches` glob could reach outside `repo_root`, decided **purely lexically** --
    no filesystem access, ever (S7: `Path.resolve()` on a UNC glob like `\\\\host\\share\\x` was
    measured making a real SMB name-lookup + NTLM auth attempt against `host`, an agent-chosen
    string, taking ~2.7s against a non-existent host and reaching out over the network for a
    string that was never supposed to touch a filesystem at all).

    Refuses: a non-string or blank/whitespace-only pattern; any NUL or other control character;
    any drive, UNC, device (`\\\\?\\`, `\\\\.\\`) or root prefix (PureWindowsPath.drive/.root
    together catch "C:foo" (drive-relative -- the gap the pre-O2 planner left open), "C:/Windows",
    "D:\\x", "\\Windows\\x", "/etc/passwd", "\\\\server\\share\\x" and their `\\\\?\\`/`//?/`
    device-path spellings alike -- **every** absolute pattern is refused now, even one whose own
    text happens to resolve inside `repo_root`, since an absolute glob can never match a
    repo-relative diff path anyway); a "~"/"$"/"%" expansion marker in any segment; and any ".."
    segment that nets the pattern below the repo root. `repo_root` is accepted for API stability
    (every caller already has it in hand) but is not itself consulted -- there is nothing left to
    resolve against.
    """
    if not isinstance(glob_pattern, str):
        return True
    if not glob_pattern.strip():
        return True
    if any(ord(c) < 32 or ord(c) == 127 for c in glob_pattern):
        return True
    normalized = glob_pattern.replace("\\", "/")
    pure = PureWindowsPath(normalized)
    if pure.drive or pure.root:
        return True
    depth = 0
    for part in pure.parts:
        if any(marker in part for marker in _EXPANSION_MARKERS):
            return True
        if part == "..":
            depth -= 1
            if depth < 0:
                return True
        else:
            depth += 1
    return False


# S9 (#038 O2 fix step F): a label is a short, plain token -- never shaped like a real "TASK-NNN"
# id (ambiguous: does a depends_on entry equal to an existing id mean "that existing task" or "the
# batch entry someone happened to label the same way"?) and never starting with "@" (the batch
# back-reference wire format's own sigil, ledger._BATCH_BACKREF_RE) -- the charset below already
# excludes "@" outright, so no separate check is needed for that half of the rule.
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
_TASK_ID_SHAPE_RE = re.compile(r"^TASK-\d+$", re.IGNORECASE)
_MAX_TITLE_LEN = 200
_MAX_DESCRIPTION_LEN = 20_000


def _validate_entry_shape(entry: PlannedTask) -> None:
    if not _LABEL_RE.fullmatch(entry.label):
        raise PlannerError(
            f"invalid task label {entry.label!r}: must match {_LABEL_RE.pattern} (letters, "
            "digits, '_', '.', '-', 1-32 characters)"
        )
    if _TASK_ID_SHAPE_RE.fullmatch(entry.label):
        raise PlannerError(
            f"invalid task label {entry.label!r}: shaped like a real task id (TASK-<n>), refused "
            "to avoid ambiguity with an existing or future id"
        )
    if not entry.title.strip():
        raise PlannerError(f"task {entry.label!r}: title must not be blank")
    if len(entry.title) > _MAX_TITLE_LEN:
        raise PlannerError(
            f"task {entry.label!r}: title is {len(entry.title)} chars, over the "
            f"{_MAX_TITLE_LEN}-char bound"
        )
    if len(entry.description) > _MAX_DESCRIPTION_LEN:
        raise PlannerError(
            f"task {entry.label!r}: description is {len(entry.description)} chars, over the "
            f"{_MAX_DESCRIPTION_LEN}-char bound"
        )


def _coerce_str_list(label, field_name: str, value) -> list[str]:
    """S9 (#038 O2 fix step F): `depends_on`/`touches` must already be a list[str] -- a bare
    string used to be silently iterated into one character per "dependency" (`for d in "T1"`)."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise PlannerError(
            f"task {label!r}: {field_name} must be a list of strings, got {value!r}"
        )
    return list(value)


def _normalize_entries(tasks) -> list[PlannedTask]:
    if not isinstance(tasks, list):
        raise PlannerError("add_tasks() requires a list of task entries")
    entries: list[PlannedTask] = []
    for item in tasks:
        if isinstance(item, PlannedTask):
            entry = item
        elif isinstance(item, dict):
            label = item.get("label") or item.get("id") or item.get("local_id")
            title = item.get("title")
            if not label or not title:
                raise PlannerError(f"malformed task entry (needs at least a label and a title): {item!r}")
            entry = PlannedTask(
                label=str(label),
                title=str(title),
                description=str(item.get("description", "")),
                depends_on=_coerce_str_list(label, "depends_on", item.get("depends_on")),
                touches=_coerce_str_list(label, "touches", item.get("touches")),
            )
        else:
            raise PlannerError(f"malformed task entry (expected a dict or PlannedTask): {item!r}")
        _validate_entry_shape(entry)
        entries.append(entry)
    return entries


def _topological_order_for_batch(
    batch: list[tuple[str, list[str]]],
    existing_by_id: dict[str, TaskRecord],
    id_alias: dict[str, str] | None = None,
) -> list[str]:
    """Kahn/DFS topological sort by local label, over the union of the batch's own labels and
    every id in `existing_by_id` that a dependency resolves to. Assumes every dependency already
    resolves to a batch label or an existing id (the caller checks that first, so a dangling
    reference is never confused with a cycle).

    In real use a cycle can only ever form within the batch's own new edges: an existing task's
    `depends_on` is fixed at its own creation time, when nothing in *this* batch existed yet, so
    it can never point forward into the batch. `id_alias` (optional: {predicted future id ->
    batch label}) is what lets add_tasks()'s second, defensive pass still catch it if an existing
    task's `depends_on` was made to reference one of *this* batch's about-to-be-allocated ids
    anyway (only reachable by rigging the ledger directly, bypassing add_tasks() -- the way
    tests/test_orchestration_ledger.py's retry tests rig `retry_of` via a raw transaction() field
    op); without an alias, such a reference resolves to an ("existing", ref) node with no further
    edges (nothing in `existing_by_id` has that id yet) and is silently inert.

    S8 (#038 O2 fix step F): visits the batch in the caller's own list order (not a set's
    iteration order, which depends on PYTHONHASHSEED for strings) -- among independent tasks with
    no dependency edge forcing an order, id allocation must still be deterministic across runs
    and hosts.
    """
    id_alias = id_alias or {}
    label_order = [label for label, _ in batch]
    labels = set(label_order)
    deps_by_label = dict(batch)

    def node_key(ref: str) -> tuple[str, str]:
        if ref in labels:
            return ("batch", ref)
        if ref in id_alias:
            return ("batch", id_alias[ref])
        return ("existing", ref)

    def out_edges(key: tuple[str, str]) -> list[tuple[str, str]]:
        kind, ref = key
        if kind == "batch":
            return [node_key(d) for d in deps_by_label[ref]]
        task = existing_by_id.get(ref)
        return [node_key(d) for d in task.depends_on] if task is not None else []

    state: dict[tuple[str, str], int] = {}  # 0 = visiting, 1 = done
    order: list[str] = []

    def visit(key: tuple[str, str]) -> None:
        mark = state.get(key)
        if mark == 1:
            return
        if mark == 0:
            raise PlannerError(f"cyclic dependency detected involving {key[1]!r}")
        state[key] = 0
        for edge in out_edges(key):
            visit(edge)
        state[key] = 1
        if key[0] == "batch":
            order.append(key[1])

    for label in label_order:
        visit(("batch", label))
    return order


def _predict_next_task_number(existing_by_id: dict[str, TaskRecord]) -> int:
    """Mirrors ledger._next_seq_id()'s MAX(numeric suffix)+1 allocator for the "TASK-NNN" id
    shape, purely so add_tasks()'s second cycle-safety pass (below) can guess the ids
    ledger.open_tasks() is about to allocate, before it allocates them. A guess, not a
    reservation: if it turns out wrong (a legacy import leaving gaps -- see ledger.py's own
    `_max_legacy_run_number`), the only consequence is that the defensive pass fails to catch an
    already-vanishingly-rare rigged cycle; it can never reject a legitimate batch, since the alias
    it builds from this guess only matches a `depends_on` entry that happens to equal the guessed
    string exactly."""
    best = 0
    for task_id in existing_by_id:
        m = re.fullmatch(r"TASK-(\d+)", task_id)
        if m:
            best = max(best, int(m.group(1)))
    return best + 1


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def add_tasks(
    run_id: str,
    tasks: list[dict] | list[PlannedTask],
    *,
    repo_root: str | Path,
    request_id: str | None = None,
    request_kind: str | None = None,
    request_result=None,
    runs_root: str | Path | None = None,
) -> AddTasksResult:
    """Validates a whole batch of planned tasks, then writes it as one ledger write
    (ledger.open_tasks() -- module docstring: "every public write is one transaction"): ids
    allocated in dependency order, local labels remapped to the real ids ledger.py allocates, and
    one 'plan' event listing the label -> id mapping.

    Validated, in order, before anything is written:
      - each entry's shape (S9): label matches [A-Za-z0-9_.-]{1,32} and isn't shaped like an
        existing/future "TASK-NNN" id; title is non-blank and <= 200 chars; description
        <= 20,000 chars; depends_on/touches are each a list[str] (never a bare string);
      - unique labels within the batch;
      - the batch's size is within ORCHESTRATION_CONFIG.max_plan_tasks, and the run's total task
        count (existing + this batch) is within ORCHESTRATION_CONFIG.max_run_tasks (N6);
      - every `depends_on` entry resolves to a label in this batch or an existing task in the run;
      - every `touches` glob stays inside `repo_root` (see _escapes_repo());
      - no dependency cycle, within the batch or reaching through existing tasks.

    A failed validation raises PlannerError; nothing is written. A ledger-level failure this
    function did not itself validate (unknown run, or a run that is not ACTIVE / is legacy)
    propagates as ledger.LedgerError from ledger.open_tasks(), undisguised.

    Returns an AddTasksResult: list[TaskRecord] (unchanged from before), with a `.label_map`
    attribute (S9: "add_tasks returns the label -> id mapping") giving the batch's local label ->
    allocated id mapping directly, without the caller having to re-derive it from the plan event
    text or positional order.

    #038 O5b (decision 10): `request_id`/`request_kind`/`request_result` go to ledger.open_tasks(),
    which records the request in the batch's own transaction; `request_result` receives this
    function's AddTasksResult (the created records, with `.label_map`). An id already recorded
    raises ledger.RequestSeen before anything is validated or written, so a replay is never
    refused by a check the first call's own tasks would now fail (the run's task bound).
    """
    if request_id is not None:
        seen = ledger.lookup_request(run_id, request_id, runs_root=runs_root)
        if seen is not None:
            raise ledger.RequestSeen(seen)
    entries = _normalize_entries(tasks)
    if not entries:
        raise PlannerError("add_tasks() requires at least one task")

    max_tasks = ORCHESTRATION_CONFIG.max_plan_tasks
    if len(entries) > max_tasks:
        raise PlannerError(f"batch has {len(entries)} tasks, more than the bound of {max_tasks}")

    labels = [e.label for e in entries]
    if len(set(labels)) != len(labels):
        dupes = sorted({label for label in labels if labels.count(label) > 1})
        raise PlannerError(f"duplicate task label(s) in batch: {dupes}")
    label_set = set(labels)

    root = Path(repo_root)
    existing = ledger.list_tasks(run_id, runs_root=runs_root)
    existing_by_id = {t.id: t for t in existing}

    max_run_tasks = ORCHESTRATION_CONFIG.max_run_tasks
    if len(existing) + len(entries) > max_run_tasks:
        raise PlannerError(
            f"run would have {len(existing) + len(entries)} tasks "
            f"({len(existing)} existing + {len(entries)} new), more than the run bound of "
            f"{max_run_tasks} (N6)"
        )

    for e in entries:
        for dep in e.depends_on:
            if dep not in label_set and dep not in existing_by_id:
                raise PlannerError(f"task {e.label!r} depends_on unknown id/label {dep!r}")
        for glob_pattern in e.touches:
            if _escapes_repo(glob_pattern, root):
                raise PlannerError(f"task {e.label!r} touches {glob_pattern!r}, outside the repository")

    batch_edges = [(e.label, e.depends_on) for e in entries]
    order = _topological_order_for_batch(batch_edges, existing_by_id)

    # Second, defensive pass: catch a cycle that only exists because an *existing* task's
    # depends_on references one of this batch's about-to-be-allocated ids (see
    # _topological_order_for_batch()'s docstring -- real usage can't produce this on its own).
    next_n = _predict_next_task_number(existing_by_id)
    predicted_ids = {label: f"TASK-{next_n + i:03d}" for i, label in enumerate(order)}
    id_alias = {task_id: label for label, task_id in predicted_ids.items()}
    _topological_order_for_batch(batch_edges, existing_by_id, id_alias)

    by_label = {e.label: e for e in entries}
    position = {label: i for i, label in enumerate(order)}

    ledger_entries = []
    for label in order:
        e = by_label[label]
        resolved_deps = [f"@{position[dep]}" if dep in label_set else dep for dep in e.depends_on]
        ledger_entries.append(
            {
                "label": label, "title": e.title, "description": e.description,
                "depends_on": resolved_deps, "touches": list(e.touches),
            }
        )

    def _as_result(records) -> AddTasksResult:
        return AddTasksResult(records, {label: r.id for label, r in zip(order, records)})

    recorded = None
    if request_result is not None:
        recorded = (lambda records: request_result(_as_result(records))) if callable(request_result) else request_result
    records = ledger.open_tasks(
        run_id, ledger_entries, request_id=request_id, request_kind=request_kind, request_result=recorded,
        runs_root=runs_root,
    )
    return _as_result(records)


def _canonical_attempt(task_id: str, existing_by_id: dict[str, TaskRecord]) -> str:
    """S3 (#038 O2 fix step F): resolves `task_id` to its retry chain's *latest* attempt, the id
    ready_tasks()/derive_blocked_task_ids() actually wait on (models.latest_attempt()) -- falls
    back to `task_id` itself if it isn't in `existing_by_id` (a dangling reference; not this
    function's problem, the dangling-dependency check catches that separately)."""
    latest = latest_attempt(task_id, list(existing_by_id.values()))
    return latest.id if latest is not None else task_id


def _reaches(
    start: str, target: str, existing_by_id: dict[str, TaskRecord], seen: set[str]
) -> bool:
    """True if `target` is reachable from `start` by walking existing tasks' (fixed) `depends_on`
    edges -- amend_task()'s cycle check: would adding `target`'s new dependencies make `target`
    reachable from itself?

    S3 (#038 O2 fix step F): every id visited is first resolved to its retry chain's latest
    attempt (_canonical_attempt()) before being compared to `target` or walked further --
    ready_tasks()/derive_blocked_task_ids() treat a dependency as satisfied only when its *latest*
    attempt completes, so an edge that (via retry_of) eventually reaches `target`'s current
    attempt is a live cycle even when the *original*, now-superseded task's own fixed depends_on
    never literally names it. `target` itself needs no such resolution: this function is only
    ever called to validate a depends_on change on a PENDING task, and a task accepts a
    depends_on change only while PENDING (ledger._update_task_impl) -- a PENDING task has never
    itself been retried (only FAILED/CANCELLED tasks can be), so it is always already its own
    chain's latest attempt by construction.
    """
    current_id = _canonical_attempt(start, existing_by_id)
    if current_id == target:
        return True
    if current_id in seen:
        return False
    seen.add(current_id)
    task = existing_by_id.get(current_id)
    if task is None:
        return False
    return any(_reaches(dep, target, existing_by_id, seen) for dep in task.depends_on)


def _creates_cycle(task_id: str, new_depends_on: list[str], existing_by_id: dict[str, TaskRecord]) -> bool:
    return any(_reaches(dep, task_id, existing_by_id, set()) for dep in new_depends_on)


def _validate_amend_depends_on(task_id: str, new_depends_on: list[str], all_tasks: list[TaskRecord]) -> None:
    """The `validate_depends_on` callable amend_task() passes into ledger.amend_task_checked()
    (S2): called from *inside* the ledger's write transaction with a fresh, transaction-consistent
    `all_tasks`, so two concurrent amends can't each validate against a separately-stale snapshot
    and jointly create a cycle neither one alone would have."""
    existing_by_id = {t.id: t for t in all_tasks}
    for dep in new_depends_on:
        if dep not in existing_by_id:
            raise PlannerError(f"task {task_id} depends_on unknown id {dep!r}")
    if _creates_cycle(task_id, list(new_depends_on), existing_by_id):
        raise PlannerError(f"task {task_id}'s new depends_on would create a dependency cycle")


def amend_task(
    run_id: str,
    task_id: str,
    *,
    note: str | None = None,
    depends_on: list[str] | None = None,
    touches: list[str] | None = None,
    repo_root: str | Path | None = None,
    trigger_delivery_id: str | None = None,
    request_id: str | None = None,
    request_kind: str = "plan_amend",
    request_result=None,
    runs_root: str | Path | None = None,
) -> TaskRecord:
    """`note` is appended to `amendments` (dated), never overwritten. `depends_on`/`touches` may
    change only on a PENDING task (re-validated: dependencies resolve, no cycles -- including
    through a retry chain, S3 -- `touches` inside the repo); refused outright on a terminal task,
    and on a CLOSING one too (fix step F, S1: amending mid-close would land on whichever side of
    the merge compare-and-set wins the race -- "closing; wait for the outcome"). An amendment to
    an IN_PROGRESS task also files one mail from "orchestrator" to the task's assignee, in the
    same ledger write as the amendment itself (plan Q11: "the worker must learn of it"); refused
    if that task has no assignee to notify (S1).

    `repo_root` is required only when `touches` is given (there is no other way to check "inside
    the repo" -- see the report's open-questions note: the brief's amend_task() signature does not
    list `repo_root`, but the very next rule requires it for a `touches` change).

    Fix step F (S1/S2): the checks above are the *authoritative* ones -- they run inside
    ledger.amend_task_checked()'s write transaction, against a record it fetches fresh there, not
    against the pre-read below. The pre-read exists only so the common, non-racing case raises a
    friendlier PlannerError instead of a bare LedgerError; a genuine race (this read went stale
    between here and the ledger's own fresh check a moment later) still gets caught, just as a
    ledger.LedgerError instead.

    #038 O5a fix step F (S3): `request_id`/`request_kind`/`request_result` pass through to
    ledger.amend_task_checked(), which records the request in the amendment's own transaction
    (RequestSeen for an id already recorded).
    """
    if note is None and depends_on is None and touches is None:
        raise PlannerError("amend_task() requires at least one of note/depends_on/touches")

    task = ledger.get_task(run_id, task_id, runs_root=runs_root)
    if task.status in TERMINAL_TASK_STATUSES:
        raise PlannerError(f"task {task_id} is terminal ({task.status.value}); amend_task() is refused")
    if task.status == TaskStatus.CLOSING:
        raise PlannerError(f"task {task_id} is closing; wait for the outcome before amending it")

    fields: dict = {}
    if depends_on is not None or touches is not None:
        if task.status != TaskStatus.PENDING:
            raise PlannerError(
                f"task {task_id} is {task.status.value}, not pending; depends_on/touches can "
                "only be amended on a PENDING task"
            )
        if depends_on is not None:
            fields["depends_on"] = list(depends_on)
        if touches is not None:
            if repo_root is None:
                raise PlannerError("amend_task() cannot validate touches without repo_root")
            root = Path(repo_root)
            for glob_pattern in touches:
                if _escapes_repo(glob_pattern, root):
                    raise PlannerError(f"task {task_id} touches {glob_pattern!r}, outside the repository")
            fields["touches"] = list(touches)

    if task.status == TaskStatus.IN_PROGRESS and task.assignee is None:
        raise PlannerError(
            f"task {task_id} is in_progress with no assignee; amend_task() cannot notify a "
            "worker that doesn't exist"
        )

    updated, _mail = ledger.amend_task_checked(
        run_id, task_id,
        fields=fields,
        note=note,
        validate_depends_on=_validate_amend_depends_on if depends_on is not None else None,
        mail_kind="notice",
        mail_body=f"task {task_id} was amended: {note or 'see depends_on/touches'}",
        trigger_delivery_id=trigger_delivery_id,
        request_id=request_id, request_kind=request_kind, request_result=request_result,
        runs_root=runs_root,
    )
    return updated


def retry_task(run_id: str, failed_id: str, *, note: str | None = None, runs_root=None) -> TaskRecord:
    """A new task copying the failed one's title, description, `depends_on` and `touches`, with
    `retry_of=failed_id`, in one transaction (ledger.open_tasks() -- also writing `note`, if any,
    as the new task's first amendment, and a 'plan' event, in that *same* transaction: fix step F
    S5/N7, see the entry's `amendments`/`label` below). Refused unless the original is FAILED or
    CANCELLED, and (fix step F, S4) unless `failed_id` is its own chain's *latest* attempt --
    otherwise a task could be retried again while an earlier retry was still live, giving it two
    simultaneous attempts. Any number of *sequential* retries; "the latest retry" is the highest
    id with that `retry_of` chain, so it's deterministic.
    """
    original = ledger.get_task(run_id, failed_id, runs_root=runs_root)
    if original.status not in (TaskStatus.FAILED, TaskStatus.CANCELLED):
        raise PlannerError(
            f"task {failed_id} is {original.status.value}; retry_task() is only legal from a "
            "FAILED or CANCELLED task"
        )

    entry = {
        "title": original.title, "description": original.description,
        "depends_on": list(original.depends_on), "touches": list(original.touches),
        "retry_of": failed_id, "label": f"retry-of-{failed_id}",
    }
    if note:
        entry["amendments"] = [f"{_now_iso()}: retry: {note}"]

    try:
        [retry] = ledger.open_tasks(run_id, [entry], runs_root=runs_root)
    except ledger.LedgerError as e:
        # S4's "not the chain's latest attempt" refusal (and any other ledger-level refusal of
        # this specific call, e.g. a race that changed `original`'s status between the read above
        # and this write) is still retry_task()'s own business rule from the caller's point of
        # view -- surfaced as PlannerError, consistent with the FAILED/CANCELLED check above.
        raise PlannerError(str(e)) from e
    return retry


def cancel_task(run_id: str, task_id: str, *, reason: str, runs_root=None) -> TaskRecord:
    """PENDING only (plan Q11). An IN_PROGRESS task is refused with a message pointing at
    stop_worker (the whole-worker-set cancel, O4a) -- plan_cancel never cancels part of a worker's
    live task set."""
    try:
        return ledger.cancel_task(run_id, task_id, outcome=reason, runs_root=runs_root)
    except ledger.IllegalTransition as exc:
        current = ledger.get_task(run_id, task_id, runs_root=runs_root)
        if current.status == TaskStatus.IN_PROGRESS:
            raise PlannerError(
                f"task {task_id} is in progress; cancel_task() only cancels a PENDING task -- "
                "use stop_worker to cancel an in-progress task's whole worker set"
            ) from exc
        raise PlannerError(str(exc)) from exc


def widen_scope(
    run_id: str,
    task_id: str,
    touches: list[str],
    *,
    repo_root: str | Path,
    note: str | None = None,
    trigger_delivery_id: str | None = None,
    request_id: str | None = None,
    request_kind: str = "plan_amend",
    request_result=None,
    runs_root: str | Path | None = None,
) -> TaskRecord:
    """#038 O2 fix step F (S11, plan Q4): widens an IN_PROGRESS task's `touches` -- the
    orchestrator's own scope-widening at close (a worker discovers, mid-task, that it needs to
    touch more than it originally declared), distinct from amend_task()'s plan-edit `touches`
    change (PENDING only). One transaction (ledger.widen_scope_checked()): the new globs are
    validated the same way add_tasks()/amend_task() validate `touches` (S7, purely lexical,
    repo-relative only); refused if they overlap the `touches` of any *other* IN_PROGRESS task
    that has a different assignee (reusing policy._touches_overlap() -- the same check
    may_fan_out() already uses to decline overlapping fan-out); a dated amendment is appended and
    the assignee is mailed, atomically with the touches change (Q11) -- a mail refusal rolls the
    whole widen back, the same as amend_task()'s (S1).

    #038 O5a fix step F (S2): a `note` joins the widen's own amendment and its one mail, in the
    same transaction -- plan_amend's touches-plus-note is all or nothing. `request_id` and kin
    pass through to ledger.widen_scope_checked() (S3).
    """
    if not touches:
        raise PlannerError("widen_scope() requires at least one touches glob")
    root = Path(repo_root)
    for glob_pattern in touches:
        if _escapes_repo(glob_pattern, root):
            raise PlannerError(f"widen_scope: {glob_pattern!r} is outside the repository")

    def _validate_no_overlap(tid: str, all_tasks: list[TaskRecord]) -> None:
        from src.orchestration import policy  # local import: avoid a planner<->policy import cycle

        me = next((t for t in all_tasks if t.id == tid), None)
        if me is None:
            raise PlannerError(f"unknown task {tid!r}")
        for other in all_tasks:
            if other.id == tid or other.status != TaskStatus.IN_PROGRESS:
                continue
            if other.assignee == me.assignee:
                continue
            overlap = policy._touches_overlap(touches, other.touches)
            if overlap:
                raise PlannerError(
                    f"widen_scope: {tid} would touch {overlap}, already claimed by {other.id} "
                    f"({other.assignee})"
                )

    if note is not None and not note.strip():
        note = None
    body = f"task {task_id}'s scope was widened to include: {', '.join(touches)}"
    if note is not None:
        body += f"\n\nFrom the orchestrator: {note.strip()}"
    updated, _mail = ledger.widen_scope_checked(
        run_id, task_id,
        touches=list(touches),
        validate=_validate_no_overlap,
        note=note,
        mail_kind="notice",
        mail_body=body,
        trigger_delivery_id=trigger_delivery_id,
        request_id=request_id, request_kind=request_kind, request_result=request_result,
        runs_root=runs_root,
    )
    return updated


def list_tasks(run_id: str, *, status: TaskStatus | None = None, runs_root=None) -> list[TaskRecord]:
    """Advisory read. `status`, if given, filters to that one TaskStatus."""
    tasks = ledger.list_tasks(run_id, runs_root=runs_root)
    if status is None:
        return tasks
    return [t for t in tasks if t.status == status]


def get_task(run_id: str, task_id: str, *, runs_root=None) -> TaskRecord:
    return ledger.get_task(run_id, task_id, runs_root=runs_root)


def ready_tasks(run_id: str, *, runs_root=None) -> list[TaskRecord]:
    """Advisory: PENDING tasks whose every dependency (or its latest retry) is COMPLETE.
    ledger.ready_tasks() already follows `retry_of` and, by omission (BLOCKED tasks never have
    every dependency met), excludes derived-BLOCKED tasks -- reused directly, not reimplemented."""
    return ledger.ready_tasks(run_id, runs_root=runs_root)
