"""
The orchestrator's ledger summary (#038 O4b, plan §4 Component D, resume step 4; decision 12).

After a restart the orchestrator's session is new and blank. The app -- not the orchestrator --
writes it a summary of where the run stands, from the ledger only, and O6 submits that text as
the new session's first turn. `Scheduler.resume()` returns it per run; nothing here starts a
session, sends mail or changes a record.

The summary says, in this order (the parts most worth keeping first, since it is capped at
`SUMMARY_CAP_CHARS` characters with a truncation line):
- the run: goal (capped at `_GOAL_CHARS` characters), status, repo, base branch, the wall-clock
  deadline and the spawns used against the caps, and the path of the orchestrator's notes file if it exists (O6 creates it);
- what resume did: anomalies and primary-tree findings, when a resume report is passed;
- the workers: id, state, tasks, turns, branch, and what resume did to each;
- approvals expired at resume, and any still waiting;
- the orchestrator's unread mail: the count and previews (`unread_preview_count` of them, the
  first `unread_preview_chars` characters of each);
- the tasks, grouped by status: id, title, assignee, outcome.

Qt-free, like the scheduler.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from src.config import ORCHESTRATION_CONFIG, OrchestrationConfig
from src.orchestration import ledger
from src.orchestration.models import TERMINAL_WORKER_STATES, ApprovalStatus, TaskStatus

SUMMARY_CAP_CHARS = 12000

ORCHESTRATOR = "orchestrator"

# Tasks grouped in this order: what is moving first, then what waits, then what has ended.
_TASK_GROUPS = (
    (TaskStatus.CLOSING, "Closing"),
    (TaskStatus.IN_PROGRESS, "In progress"),
    (TaskStatus.PENDING, "Pending"),
    (TaskStatus.COMPLETE, "Complete"),
    (TaskStatus.FAILED, "Failed"),
    (TaskStatus.CANCELLED, "Cancelled"),
)

# What each of resume's per-worker actions (decision 13) means, for the orchestrator.
_RESUME_ACTIONS = {
    "rebriefed": "re-briefed: a fresh session in its worktree, told it was interrupted",
    "left_interrupted": "left interrupted: re-brief it or stop it",
    "stopped": "stopped; its tasks were cancelled",
    "failed_start": "it was still starting; marked failed and its tasks are pending again",
    "finalized": "its close had completed; finalized and closed",
    "reverted_to_interrupted": "its close had not merged; its tasks are in progress again",
    "skipped_live": "already running in this session; left alone",
    "skipped_terminal": "already ended; left alone",
    "error": "resume couldn't settle it; see what resume found",
}



def resume_action_text(action: str) -> str:
    """What one of resume's per-worker actions means, in words (the summary's, also used by
    retry_close's recovery notice)."""
    return _RESUME_ACTIONS.get(action, action)


_OUTCOME_CHARS = 200
# #038 O4b fix step F (S5): the goal comes first, so an uncapped one (a pasted spec) would push
# the workers, the mail and the tasks out of the capped summary.
_GOAL_CHARS = 1000


def notes_path(run_id: str, *, runs_root=None) -> Path:
    """`<runs root>/runs/<run_id>/orchestrator/notes.md`: the orchestrator's own notes (O6
    creates it)."""
    root = Path(runs_root) if runs_root is not None else ledger.default_runs_root()
    return root / "runs" / run_id / "orchestrator" / "notes.md"


def _one_line(text, limit: int | None = None) -> str:
    flat = " ".join(str(text or "").split())
    if limit is not None and len(flat) > limit:
        return flat[: max(0, limit - 3)].rstrip() + "..."
    return flat


def _deadline_text(run, config: OrchestrationConfig) -> str:
    deadline = ledger.run_deadline(run, config.run_wall_clock_sec)
    if deadline is None:
        return "no deadline recorded"
    now = datetime.now(timezone.utc)
    if now >= deadline:
        return f"{deadline.isoformat()} (passed: no new workers can start unless the user extends the run)"
    minutes = int((deadline - now).total_seconds() // 60)
    return f"{deadline.isoformat()} (about {minutes} minute{'s' if minutes != 1 else ''} left)"


def _run_section(run, workers, config, notes: Path) -> list[str]:
    live = [w for w in workers if w.state not in TERMINAL_WORKER_STATES]
    lines = [
        f"# Ledger summary for run {run.run_id}, written by the app",
        f"Goal: {_one_line(run.goal, _GOAL_CHARS)}",
        f"Status: {run.status.value}. Repo: {run.repo or 'none recorded'}. "
        f"Base branch: {run.base_branch or 'none recorded'}.",
        f"Wall-clock deadline: {_deadline_text(run, config)}.",
        f"Spawns used: {run.spawn_count} of {config.max_spawns_per_run}. "
        f"Live workers: {len(live)} of {config.max_workers}.",
    ]
    if notes.exists():
        lines.append(f"Your notes file: {notes}")
    return lines


def _resume_section(actions: dict) -> list[str]:
    lines: list[str] = []
    repo = actions.get("repo") or {}
    anomalies = list(actions.get("anomalies") or [])
    if not repo and not anomalies:
        return lines
    lines.append("## What resume found")
    if isinstance(repo, dict):
        for key, value in repo.items():
            lines.append(f"- {key}: {_one_line(value, 500)}")
    else:
        lines.append(f"- repo: {_one_line(repo, 500)}")
    for anomaly in anomalies:
        lines.append(f"- anomaly: {_one_line(anomaly, 500)}")
    return lines


def _workers_section(workers, worker_actions: dict) -> list[str]:
    lines = [f"## Workers ({len(workers)})"]
    if not workers:
        lines.append("- none")
        return lines
    for w in workers:
        parts = [
            f"{w.state.value}",
            f"tasks {', '.join(w.task_ids) or 'none'}",
            f"{w.turns} turn{'s' if w.turns != 1 else ''}",
            f"branch {w.branch or 'none'}",
        ]
        if w.stop_requested:
            parts.append(f"stop requested ({w.stop_source or 'tool'})")
        text = f"- {w.worker_id}: " + "; ".join(parts)
        action = worker_actions.get(w.worker_id)
        if action is not None:
            key = action if isinstance(action, str) else str(action)
            text += f". Resume: {_RESUME_ACTIONS.get(key, key)}"
        lines.append(text)
    return lines


def _approvals_section(approvals, expired_ids) -> list[str]:
    by_id = {a.approval_id: a for a in approvals}
    expired = list(expired_ids or [])
    waiting = [a for a in approvals if a.status == ApprovalStatus.WAITING]
    if not expired and not waiting:
        return []
    lines = ["## Approvals"]
    for approval_id in expired:
        a = by_id.get(approval_id)
        if a is None:
            lines.append(f"- {approval_id}: expired at resume")
        else:
            lines.append(
                f"- {approval_id}: expired at resume (denied; the requester's session ended): "
                f"`{_one_line(a.command, 200)}`, asked by {a.requester}"
            )
    for a in waiting:
        lines.append(f"- {a.approval_id}: waiting: `{_one_line(a.command, 200)}`, asked by {a.requester}")
    return lines


def _mail_section(unread, config: OrchestrationConfig) -> list[str]:
    count = len(unread)
    lines = [f"## Your unread mail ({count})"]
    if not unread:
        lines.append("- none")
        return lines
    shown = max(0, int(config.unread_preview_count))
    chars = max(0, int(config.unread_preview_chars))
    ordered = sorted(unread, key=lambda m: (m.kind != "outcome", m.delivered_at is not None))
    for mail in ordered[:shown]:
        body = _one_line(mail.body)
        preview = body if len(body) <= chars else body[:chars].rstrip() + "..."
        lines.append(f"- {mail.id} from {mail.from_} ({mail.kind}): {preview}")
    rest = count - min(count, shown)
    if rest > 0:
        lines.append(f"- ... and {rest} more.")
    lines.append("Read them in full with read_mail, and mark each one read once you have dealt with it.")
    return lines


def _tasks_section(tasks) -> list[str]:
    lines = [f"## Tasks ({len(tasks)})"]
    if not tasks:
        lines.append("- none")
        return lines
    for status, label in _TASK_GROUPS:
        group = [t for t in tasks if t.status == status]
        if not group:
            continue
        lines.append(f"### {label} ({len(group)})")
        for t in group:
            text = f"- {t.id}: {_one_line(t.title, 200)}"
            if t.assignee:
                text += f"; assignee {t.assignee}"
            if t.outcome:
                text += f"; outcome: {_one_line(t.outcome, _OUTCOME_CHARS)}"
            lines.append(text)
    return lines


def _cap(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    marker = f"[summary truncated at {cap:,} characters; read the ledger through your tools for the rest]"
    room = max(0, cap - len(marker) - 1)
    head = text[:room]
    cut = head.rfind("\n")
    if cut > 0:
        head = head[:cut]
    return head.rstrip() + "\n" + marker


def ledger_summary(
    run_id: str,
    *,
    runs_root=None,
    config: OrchestrationConfig | None = None,
    resume_actions: dict | None = None,
) -> str:
    """The orchestrator's summary of run `run_id`, from the ledger only (decision 12), capped at
    `SUMMARY_CAP_CHARS` characters with a truncation line. See the module docstring for what it
    says.

    `resume_actions` is the run's entry in `Scheduler.resume()`'s report -- `{"workers":
    {worker_id: action}, "approvals_expired": [approval ids], "repo": {...}, "anomalies":
    [...]}`, any key optional -- and adds what resume did. Raises `ledger.LedgerError` for an
    unknown run."""
    config = config if config is not None else ORCHESTRATION_CONFIG
    actions = resume_actions or {}
    run = ledger.get_run(run_id, runs_root=runs_root)
    tasks = ledger.list_tasks(run_id, runs_root=runs_root)
    workers = ledger.list_workers(run_id, runs_root=runs_root)
    approvals = ledger.list_approvals(run_id, runs_root=runs_root)
    unread = ledger.list_unread(run_id, ORCHESTRATOR, runs_root=runs_root)

    sections = [
        _run_section(run, workers, config, notes_path(run_id, runs_root=runs_root)),
        _resume_section(actions),
        _workers_section(workers, dict(actions.get("workers") or {})),
        _approvals_section(approvals, actions.get("approvals_expired")),
        _mail_section(unread, config),
        _tasks_section(tasks),
    ]
    text = "\n\n".join("\n".join(section) for section in sections if section)
    return _cap(text, SUMMARY_CAP_CHARS)
