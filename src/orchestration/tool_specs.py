"""
The agent tool catalogue (#038 O5a, plan §4 Component E; brief decision 3). Pure data.

Standard library only: `src/mcp_server.py` imports this module in its orchestration mode to list
an agent's tools, and it must not pull in the ledger, the scheduler or Qt.

Each `ToolSpec` has:

- `name`, and `roles`: "orchestrator" and/or "worker";
- `description`: one line on what the tool does **and what it costs the recipient** (a turn now,
  or nothing until its next turn), then how to use it;
- `input_schema`: the JSON schema of its arguments. The bridge checks arguments against it by
  hand (type, required, length; `mcp_tools.validate_args`), so the schemas use only the keywords
  that check understands: `type`, `properties`, `required`, `additionalProperties`, `items`,
  `enum`, `minLength`/`maxLength`, `minItems`/`maxItems`, `minimum`/`maximum`;
- `timeout_sec`: how long one call may take, at most `MAX_TIMEOUT_SEC` (150 s; AGY ends an MCP
  call at 180 s). The bridge waits `min(timeout_sec + 5, tool_call_hard_cap_sec)`;
- `mutating`: the call changes something, so it takes an optional `request_id`, and a retried
  call with the same id returns the first call's result instead of acting twice (decision 7).
  Read-only tools (`plan_list`, `list_workers`, `read_mail`) take none;
- `engines` (#038 O5b decision 8): the engines whose sessions get the tool, or None for every
  engine. `run_command` is AGY's shell (a Claude session's shell is its Bash tool, checked by the
  command hook), so it is `("agy",)`; since #038 O6 (decision 7) it serves both roles, the
  orchestrator's roots coming from `orchestrator.orchestrator_roots`. `worker_tools(engine)` is what a worker on that engine gets:
  its brief, its Claude allow rules or AGY grants, its MCP listing and the bridge all use it.

Not agent tools (decision 3; O5b decision 9): `extend_run` (only the user raises a limit, Q12),
`allow_protected` on `retry_close`/`close_chore` (protected paths wait for the user, Q10),
`request_approval`/`await_approval` (they wait for the approval-to-UI design, Q1). The
orchestrator has no ask tool: depth cap 1 is structural.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ORCHESTRATOR = "orchestrator"
WORKER = "worker"
ROLES = (ORCHESTRATOR, WORKER)

# AGY ends an MCP call at 180 s (O0 finding); no tool may take longer than this.
MAX_TIMEOUT_SEC = 150
DEFAULT_TIMEOUT_SEC = 30
ASK_TIMEOUT_SEC = 145
OPEN_CHORE_TIMEOUT_SEC = 70
# run_command (#038 O5b decision 8): the spec's budget, and the longest a command may run
# (`timeout_sec`'s maximum; OrchestrationConfig.run_command_timeout_sec defaults to the same).
RUN_COMMAND_TIMEOUT_SEC = 145
RUN_COMMAND_MAX_SEC = 120
COMMAND_MAX_CHARS = 4_000

# The MCP server and the bridge name the server this way; Claude's allow rules are
# `mcp__<server>__<tool>`, AGY's grants `mcp(<server>/<tool>)`.
MCP_SERVER_NAME = "shadow-cursor"

# Length limits the brief sets (decisions 9-12).
TELL_MAX_CHARS = 1_000
MAIL_MAX_CHARS = 8_000
QUESTION_MAX_CHARS = 2_000
ANSWER_MAX_CHARS = 8_000
PROGRESS_MAX_CHARS = 500
REPORT_MAX_CHARS = 4_000
BRIEF_MAX_CHARS = 20_000
REDIRECT_MAX_CHARS = 8_000
NOTIFY_MAX_CHARS = 1_000
REASON_MAX_CHARS = 1_000
NOTE_MAX_CHARS = 8_000
ID_MAX_CHARS = 200

TASK_STATUSES = ("pending", "in_progress", "closing", "complete", "cancelled", "failed")
URGENCIES = ("info", "attention", "urgent")
ENGINES = ("claude", "agy")

REQUEST_ID_PROPERTY = {
    "type": "string",
    "minLength": 1,
    "maxLength": ID_MAX_CHARS,
    "description": (
        "Optional. An id of your choosing for this call. If you retry a call that failed or timed "
        "out, pass the same request_id: a call already carried out returns its first result (with "
        "\"replayed\": true) and does nothing again."
    ),
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    roles: tuple[str, ...]
    description: str
    input_schema: dict[str, Any] = field(hash=False)
    timeout_sec: int = DEFAULT_TIMEOUT_SEC
    mutating: bool = True
    engines: tuple[str, ...] | None = None

    def allows(self, role: str) -> bool:
        return role in self.roles

    def serves(self, engine: str | None) -> bool:
        """The tool is offered to a session on `engine`. A tool for some engines only is never
        offered when the engine isn't known (fail closed)."""
        return self.engines is None or (engine is not None and engine in self.engines)

    def offered_to(self, role: str, engine: str | None) -> bool:
        return self.allows(role) and self.serves(engine)

    def mcp_entry(self) -> dict[str, Any]:
        """The MCP `tools/list` entry: name, description and `inputSchema`."""
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema}


def _string(description: str, *, max_length: int = ID_MAX_CHARS, min_length: int = 1) -> dict:
    return {"type": "string", "minLength": min_length, "maxLength": max_length, "description": description}


def _string_list(description: str, *, min_items: int = 0, max_items: int | None = None) -> dict:
    schema: dict[str, Any] = {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": 500},
        "description": description,
    }
    if min_items:
        schema["minItems"] = min_items
    if max_items is not None:
        schema["maxItems"] = max_items
    return schema


def _spec(
    name: str,
    roles: tuple[str, ...],
    description: str,
    properties: dict | None = None,
    required: tuple[str, ...] = (),
    *,
    mutating: bool = True,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    engines: tuple[str, ...] | None = None,
) -> ToolSpec:
    props = dict(properties or {})
    if mutating:
        props["request_id"] = dict(REQUEST_ID_PROPERTY)
    schema = {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}
    return ToolSpec(
        name=name, roles=tuple(roles), description=description, input_schema=schema,
        timeout_sec=timeout_sec, mutating=mutating, engines=tuple(engines) if engines is not None else None,
    )


_O = (ORCHESTRATOR,)
_W = (WORKER,)
_BOTH = (ORCHESTRATOR, WORKER)

_WORKER_ID = _string("The worker's id, e.g. w-run-0001-1 (see list_workers).")
_TASK_ID = _string("The task's id, e.g. TASK-003 (see plan_list).")

_TASK_ENTRY = {
    "type": "object",
    "properties": {
        "label": _string(
            "Your label for this task within the batch (letters, digits, '_', '.', '-'; not shaped "
            "like TASK-<n>). Other entries' depends_on may name it.", max_length=32,
        ),
        "title": _string("A short title.", max_length=200),
        "description": _string("What to do, in full. The worker reads it in its brief.", max_length=20_000, min_length=0),
        "depends_on": _string_list("Labels in this batch, or existing task ids, that must be complete first."),
        "touches": _string_list(
            "Repo-relative globs of the files this task may change (its scope). Two running "
            "workers may not hold overlapping touches."
        ),
    },
    "required": ["label", "title"],
    "additionalProperties": False,
}


TOOL_SPECS: tuple[ToolSpec, ...] = (
    # ---- the orchestrator: task store --------------------------------------------------------
    _spec(
        "plan_add", _O,
        "Adds a batch of tasks to the run's task store; costs no agent anything (no worker is "
        "started). Ids are allocated in dependency order and returned against your labels.",
        {"tasks": {"type": "array", "items": _TASK_ENTRY, "minItems": 1, "description": "The tasks to add."}},
        ("tasks",),
    ),
    _spec(
        "plan_amend", _O,
        "Amends a task: appends a dated note, rewrites depends_on or touches on a pending task, "
        "or widens an in-progress task's touches (its worker's scope). An amendment to an "
        "in-progress task is mailed to its worker, read at its next turn (costs it no turn now).",
        {
            "task_id": _TASK_ID,
            "note": _string("A note appended to the task's amendments.", max_length=NOTE_MAX_CHARS),
            "depends_on": _string_list("The task's new dependencies (pending tasks only)."),
            "touches": _string_list("The task's new touches; on an in-progress task, the widened scope."),
        },
        ("task_id",),
    ),
    _spec(
        "plan_cancel", _O,
        "Cancels a pending task; costs no agent anything. Refused on an in-progress task: stop "
        "its worker with stop_worker instead, which cancels the worker's whole task set.",
        {"task_id": _TASK_ID, "reason": _string("Why it is cancelled.", max_length=REASON_MAX_CHARS)},
        ("task_id", "reason"),
    ),
    _spec(
        "plan_retry", _O,
        "Adds a new task that retries a failed one (retry_of points at it); tasks that depended on "
        "the failed task wait for the retry instead. Costs no agent anything.",
        {"failed_id": _string("The failed task's id."), "note": _string("What to do differently.", max_length=NOTE_MAX_CHARS)},
        ("failed_id",),
    ),
    _spec(
        "plan_list", _O,
        "Lists the run's tasks as compact rows (id, title, status, assignee, depends_on, touches, "
        "outcome), optionally only those in one status; with task_id, that one task in full, "
        "description and amendments included. Reads only; costs nothing.",
        {
            "status": {"type": "string", "enum": list(TASK_STATUSES), "description": "Only tasks in this status."},
            "task_id": _string("Show this one task in full."),
        },
        mutating=False,
    ),
    # ---- the orchestrator: workers -----------------------------------------------------------
    _spec(
        "spawn_worker", _O,
        "Starts a new worker on a set of pending, ready tasks in its own worktree; it starts "
        "working at once (its first turn). Counts against the run's spawn budget (5 per run) and "
        "the 3-running cap. Returns its worker id; a start failure arrives later as a notice. Don't "
        "wait for the worker: end your turn, and its report arrives as mail that starts your next one.",
        {
            "task_ids": _string_list("The tasks the worker takes, as one set.", min_items=1, max_items=20),
            "brief": _string(
                "Your instructions for this worker, added to its brief under the tasks.",
                max_length=BRIEF_MAX_CHARS, min_length=0,
            ),
            "engine": {"type": "string", "enum": list(ENGINES), "description": "The worker's engine; default the run's."},
        },
        ("task_ids",),
    ),
    _spec(
        "list_workers", _O,
        "Lists the run's workers as compact rows (id, state, tasks, turns, branch, stop_requested, "
        "approved). Reads only; costs nothing.",
        mutating=False,
    ),
    _spec(
        "stop_worker", _O,
        "Stops a worker and cancels its whole task set: its process is killed now, mid-turn if "
        "need be, and it costs no further turns. While its work is closing, the stop waits for the "
        "close outcome.",
        {"worker_id": _WORKER_ID, "reason": _string("Why it is stopped.", max_length=REASON_MAX_CHARS)},
        ("worker_id", "reason"),
    ),
    _spec(
        "rebrief", _O,
        "Restarts an interrupted worker in its existing worktree with a fresh session: its brief, "
        "\"you were interrupted\", your note and its unread mail (a turn for it now). Same worker, "
        "no spawn counted.",
        {"worker_id": _WORKER_ID, "note": _string("Added to its brief.", max_length=NOTE_MAX_CHARS, min_length=0)},
        ("worker_id",),
    ),
    # ---- the orchestrator: mail -------------------------------------------------------------
    _spec(
        "tell", _O,
        "Sends a short line to one of your workers and delivers it: a turn for the worker now if "
        "it is idle, or shown at its next turn if it is busy. For anything longer, use mail.",
        {
            "to": _WORKER_ID,
            "text": _string("The message.", max_length=TELL_MAX_CHARS),
        },
        ("to", "text"),
    ),
    _spec(
        "mail", _O,
        "Files a longer message in one of your worker's mailbox without delivering it: it is read "
        "at the worker's next turn and costs it nothing now.",
        {
            "to": _WORKER_ID,
            "text": _string("The message.", max_length=MAIL_MAX_CHARS),
        },
        ("to", "text"),
    ),
    _spec(
        "answer", _O,
        "Answers a worker's question (a question mail to you): the worker gets it at once if it "
        "is still waiting in ask_orchestrator, otherwise it is delivered as the worker's next turn. "
        "Marks the question read.",
        {
            "question_id": _string("The question's mail id, e.g. MAIL-0007."),
            "text": _string("Your answer.", max_length=ANSWER_MAX_CHARS),
        },
        ("question_id", "text"),
    ),
    _spec(
        "read_mail", _BOTH,
        "Returns your unread mail in full, oldest first (up to 20 items or 30,000 characters, with "
        "a count of the rest). Marks nothing read; costs nothing.",
        mutating=False,
    ),
    _spec(
        "mark_mail_read", _BOTH,
        "Marks mail in your own mailbox read once you have dealt with it; read mail stops counting "
        "as unread. Costs nothing. An id that isn't yours is refused by name; the others are still "
        "marked.",
        {"ids": _string_list("The mail ids to mark read.", min_items=1, max_items=100)},
        ("ids",),
    ),
    # ---- the orchestrator: decisions --------------------------------------------------------
    _spec(
        "approve_result", _O,
        "Approves a working worker's result: mails it to write its session log if its conventions "
        "ask for one, commit, and call finish_task, and delivers that (a turn for it). Without "
        "this, its finish_task is refused.",
        {"worker_id": _WORKER_ID, "note": _string("Added to the approval mail.", max_length=NOTE_MAX_CHARS, min_length=0)},
        ("worker_id",),
    ),
    _spec(
        "redirect", _O,
        "Changes what a worker is doing: mails it the new direction and delivers it (a turn if "
        "idle, else at its next turn). urgent=true on a busy worker kills its turn and restarts it "
        "with the redirect (a turn now). Clears any approval you gave its result.",
        {
            "worker_id": _WORKER_ID,
            "text": _string("The new direction.", max_length=REDIRECT_MAX_CHARS),
            "urgent": {"type": "boolean", "description": "Stop its current turn and restart it now."},
        },
        ("worker_id", "text"),
    ),
    _spec(
        "retry_close", _O,
        "Re-drives a worker's close: after one that returned awaiting_user or awaiting_lock (once "
        "the user has cleaned the tree or approved), or to recover a worker left closing with no "
        "close in flight ({\"recovering\": id}). Returns at once; the outcome arrives as a notice "
        "(a turn for you).",
        {"worker_id": _WORKER_ID},
        ("worker_id",),
    ),
    _spec(
        "notify_user", _O,
        "Tells the user something in the Chat panel; at urgency attention or urgent also a toast. "
        "Costs no agent anything; use it for what the user must know or decide.",
        {
            "text": _string("The message.", max_length=NOTIFY_MAX_CHARS),
            "urgency": {"type": "string", "enum": list(URGENCIES), "description": "Default info."},
        },
        ("text",),
    ),
    _spec(
        "open_chore", _O,
        "Opens a chore worktree for your own edits to the repository (every write to the primary "
        "tree goes through a worktree and its close). Waits up to a minute; returns its path and "
        "branch, or {\"pending\": true} with the result sent later as a notice.",
        {"purpose": _string("What the chore is for.", max_length=REASON_MAX_CHARS)},
        ("purpose",),
        timeout_sec=OPEN_CHORE_TIMEOUT_SEC,
    ),
    _spec(
        "close_chore", _O,
        "Closes a chore: verifies and merges its commits into the base branch like a worker's "
        "close. Returns {\"closing\": id} at once; the outcome arrives as a notice (a turn for you).",
        {"chore_id": _string("The chore's id, from open_chore.")},
        ("chore_id",),
    ),
    _spec(
        "end_run", _O,
        "Ends the run: done, or failed with failed=true. Refused while any worker isn't finished "
        "or any task is in progress or closing. Costs no agent anything.",
        {
            "failed": {"type": "boolean", "description": "End the run as failed."},
            "reason": _string("Why (shown to the user).", max_length=REASON_MAX_CHARS, min_length=0),
        },
    ),
    # ---- the worker --------------------------------------------------------------------------
    _spec(
        "tell_orchestrator", _W,
        "Sends a short line to the orchestrator and delivers it: a turn for it now if it is idle, "
        "or shown at its next turn if it is busy. No answer is expected; for a longer message use "
        "mail_orchestrator.",
        {"text": _string("The message.", max_length=TELL_MAX_CHARS)},
        ("text",),
    ),
    _spec(
        "ask_orchestrator", _W,
        "Asks the orchestrator a question and waits for the answer (a turn for it now), up to "
        "timeout_sec (default 120). Returns at once with status busy or unavailable when it can't "
        "take a question: then use mail_orchestrator instead, or ask later. On timeout the answer "
        "arrives later as mail. One question at a time.",
        {
            "question": _string("The question.", max_length=QUESTION_MAX_CHARS),
            "timeout_sec": {
                "type": "integer", "minimum": 5, "maximum": 140,
                "description": "How long to wait for the answer (5-140 seconds, default 120).",
            },
        },
        ("question",),
        timeout_sec=ASK_TIMEOUT_SEC,
    ),
    _spec(
        "mail_orchestrator", _W,
        "Files a longer message in the orchestrator's mailbox without delivering it: it is read at "
        "the orchestrator's next turn and costs it nothing now.",
        {"text": _string("The message.", max_length=MAIL_MAX_CHARS)},
        ("text",),
    ),
    _spec(
        "report_progress", _W,
        "Posts a progress line to your room in the user's Work Log. No mail and no delivery: it "
        "costs the orchestrator nothing.",
        {"text": _string("The progress line.", max_length=PROGRESS_MAX_CHARS)},
        ("text",),
    ),
    _spec(
        "report_done", _W,
        "Reports what you did, once your work is committed: filed to the orchestrator and delivered "
        "(a turn for it). Then wait for its decision; it approves your result or redirects you.",
        {"summary": _string("What you did and how it was checked.", max_length=REPORT_MAX_CHARS)},
        ("summary",),
    ),
    _spec(
        "finish_task", _W,
        "Asks for your committed work to be merged into the base branch, after the orchestrator "
        "approved your result. Returns {\"closing\"} at once; end your turn: the close's outcome "
        "arrives as your next turn. Refused before approval.",
    ),
    _spec(
        "run_command", _BOTH,
        "Runs one allowed command in your folder, without a shell, and returns its exit code and "
        "the tails of its output; costs no agent a turn. No chaining, redirection, $ or ~, and globs "
        "aren't expanded by a shell (ls *.py passes *.py to ls as is). Allowed: git status, log, diff, show, "
        "ls-files, rev-parse, blame, grep, branch (listing), add, rm, mv, restore, commit, merge; "
        "python -m pytest; ls, cat, head, tail, wc, grep, pwd, echo, mkdir, touch, rm without -r; "
        "paths inside your folders (reading commands may also use folders you may read). Anything "
        "else is refused with the reason.",
        {
            "command": _string("The command line, e.g. git commit -m \"fix the parser\".", max_length=COMMAND_MAX_CHARS),
            "cwd": _string(
                "Where to run it: a worker gives a folder relative to its worktree's root (default: the "
                "root); the orchestrator a folder relative to its workspace (the default) or an "
                "absolute path in one of its folders.", max_length=500,
            ),
            "timeout_sec": {
                "type": "integer", "minimum": 1, "maximum": RUN_COMMAND_MAX_SEC,
                "description": f"How long it may run (1-{RUN_COMMAND_MAX_SEC} seconds, default {RUN_COMMAND_MAX_SEC}); then it is killed.",
            },
        },
        ("command",),
        timeout_sec=RUN_COMMAND_TIMEOUT_SEC,
        engines=("agy",),
    ),
)

SPECS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}
ORCHESTRATOR_TOOLS: tuple[str, ...] = tuple(s.name for s in TOOL_SPECS if s.allows(ORCHESTRATOR))
WORKER_TOOLS: tuple[str, ...] = tuple(s.name for s in TOOL_SPECS if s.allows(WORKER))


def get_spec(name: str) -> ToolSpec | None:
    return SPECS_BY_NAME.get(name) if isinstance(name, str) else None


def tools_for_role(role: str) -> list[ToolSpec]:
    """The specs a role may call on some engine, in catalogue order; [] for an unknown role."""
    return [spec for spec in TOOL_SPECS if spec.allows(role)]


def tools_for(role: str, engine: str | None) -> list[ToolSpec]:
    """The specs a session of `role` on `engine` gets, in catalogue order (#038 O5b decision 8).
    With no engine, only the tools every engine has."""
    return [spec for spec in TOOL_SPECS if spec.offered_to(role, engine)]


def worker_tools(engine: str | None) -> tuple[str, ...]:
    """The tool names a worker on `engine` gets: its brief, its Claude allow rules or AGY grants,
    its MCP listing and the bridge's check all come from this."""
    return tuple(spec.name for spec in tools_for(WORKER, engine))


def roles_with(name: str) -> tuple[str, ...]:
    spec = get_spec(name)
    return spec.roles if spec is not None else ()


def mcp_tool_list(role: str, engine: str | None = None) -> list[dict[str, Any]]:
    """MCP `tools/list` entries for `role` on `engine` (the MCP server lists these; the bridge
    enforces). Without an engine, only the tools every engine has."""
    return [spec.mcp_entry() for spec in tools_for(role, engine)]
