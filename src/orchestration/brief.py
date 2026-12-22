"""
A worker's brief: the first prompt a worker port gets (#038 O4a, plan §4 "[MODIFY] worker.py").

Qt-free, so the scheduler can render a brief without importing worker.py (which is a Qt-signalling
BaseCliSession). `worker.render_brief` is this function.

The brief covers the worker's whole task set and nothing else of the run: the context firewall
(architecture/codebuff-orchestration §3 Tier 3) -- a worker learns about other work only through
mail from the orchestrator.
"""

from __future__ import annotations

from pathlib import Path

from src.orchestration.ports import PortSpec
from src.orchestration.tool_specs import worker_tools

# The repo's own agent instructions go into the brief as content, not as files the CLI loads
# itself (orchestration sessions run with the user's and the project's settings ignored, plan §2
# "App-owned settings"). Root files only, in this order, capped together.
REPO_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")
REPO_INSTRUCTIONS_CAP_BYTES = 20 * 1024

# The worker tools (plan §4 Component E). Named here so the brief and the tools can be checked
# against each other: they must be exactly tool_specs.WORKER_TOOLS, and a brief lists exactly
# tool_specs.worker_tools(<its engine>) (#038 O5a; per engine since O5b, tested both ways in
# tests/test_orchestration_tools_transport.py).
WORKER_TOOLS = (
    ("tell_orchestrator", "a short line to the orchestrator; no answer expected"),
    ("ask_orchestrator", "a question; waits (bounded) for the orchestrator's answer"),
    ("mail_orchestrator", "a longer message, read at the orchestrator's next turn"),
    ("read_mail", "your unread mail"),
    ("mark_mail_read", "mark a mail you have dealt with as read"),
    ("report_progress", "a progress line for the user's Work Log"),
    ("report_done", "what you did, once the work is committed"),
    ("finish_task", "ask for your committed work to be merged; the outcome arrives as your next turn"),
    ("run_command", "run one allowed command in your worktree; see the allowlist in its description"),
)

# Live check (issue 10): every worker spent 2-3 denied calls (chained `cat ...; echo`, a heredoc
# `git commit -m "$(cat <<EOF ...)"`, `git pull`) before finding the allowed form. Said up front.
# #038 live-check review (S2): a longer message is one -m per paragraph, never a message file: a
# file left in the worktree is untracked work, which gets the close refused. Every `git ...` form
# quoted here must pass policy.check_command (tests/test_orchestration_tools_transport.py takes
# them from the rendered brief).
_COMMIT_FORM = (
    'Commit in two calls: `git add <files>`, then `git commit -m "Title" -m "Body"` (one -m per '
    "paragraph; no $ or backticks inside the quotes). Don't write the message to a file: a file "
    "left in your worktree gets your close refused. Your branch is your own: don't pull, fetch or "
    "push; your close merges it."
)
_COMMIT_HOWTO_CLAUDE = (
    "So: no &&, ;, | or redirection, and no $(...) or heredoc; one file per cat. " + _COMMIT_FORM
)
_COMMIT_HOWTO_AGY = _COMMIT_FORM

# How each engine's shell is limited (#038 O5b decisions 4 and 8), for the brief's working rules.
_SHELL_RULES = {
    "claude": "Your Bash commands are checked against a small allowlist (read-only commands, git on "
              "your own branch, python -m pytest, simple file commands; one command at a time, paths "
              "inside your worktree). Anything else is denied with the reason. " + _COMMIT_HOWTO_CLAUDE,
    "agy": "Your shell is the shadow-cursor MCP server's run_command tool (not your built-in "
           "run_command, which has no permission here and is always refused): one allowlisted "
           "command at a time, without a shell, "
           "paths inside your worktree. Anything else is refused with the reason. " + _COMMIT_HOWTO_AGY,
}


def brief_tools(engine: str | None) -> list[tuple[str, str]]:
    """The `(name, what)` lines a brief for `engine` lists: WORKER_TOOLS narrowed to
    tool_specs.worker_tools(engine), in WORKER_TOOLS' order."""
    offered = set(worker_tools(engine))
    return [(name, what) for name, what in WORKER_TOOLS if name in offered]



def read_repo_instructions(worktree_path: str | Path, cap_bytes: int = REPO_INSTRUCTIONS_CAP_BYTES) -> list[tuple[str, str, bool]]:
    """`[(file name, text, truncated)]` for each of REPO_INSTRUCTION_FILES found at the worktree's
    root, in order, within `cap_bytes` in total (UTF-8). A file that can't be read is skipped."""
    found: list[tuple[str, str, bool]] = []
    budget = cap_bytes
    root = Path(worktree_path)
    for name in REPO_INSTRUCTION_FILES:
        if budget <= 0:
            break
        path = root / name
        try:
            if not path.is_file():
                continue
            data = path.read_bytes()
        except OSError:
            continue
        truncated = len(data) > budget
        chunk = data[:budget]
        budget -= len(chunk)
        found.append((name, chunk.decode("utf-8", errors="ignore" if truncated else "replace"), truncated))
    return found


def render_brief(spec: PortSpec) -> str:
    """The brief for `spec`'s worker: the run's goal; every task in its set (id, title,
    description, `touches`, amendments); the orchestrator's brief text; the repo's agent
    instructions as content, marked as the repo's; and how to report, naming the worker tools of
    the spec's engine (`brief_tools`). Nothing about the run's other tasks."""
    worker_id = spec.worker.worker_id
    lines = [f"# You are worker {worker_id}", ""]
    if spec.note:
        lines += ["## Note", spec.note.strip(), ""]
    lines += [f"Goal for this run: {spec.run.goal}", ""]

    count = len(spec.tasks)
    lines.append("## Your task" if count == 1 else f"## Your tasks ({count})")
    for task in spec.tasks:
        lines += ["", f"### {task.id}: {task.title}", task.description or task.title]
        if task.touches:
            lines.append(f"Files in scope (touches): {', '.join(task.touches)}")
        else:
            lines.append("Files in scope (touches): none declared -- ask the orchestrator to widen "
                         "the scope before you change anything")
        if task.amendments:
            lines.append("Amendments (newest last):")
            lines += [f"- {a}" for a in task.amendments]
    lines += [
        "",
        "Your scope is the union of these tasks' touches. A change outside it is refused when "
        "your work is closed; ask the orchestrator to widen the scope if you need more.",
    ]

    if spec.brief and spec.brief.strip():
        lines += ["", "## From the orchestrator", spec.brief.strip()]

    lines += [
        "",
        "## Isolation",
        "You are already inside your own git worktree, checked out on your own claim branch "
        "(claim/<run>/<worker>). Commit your work there. You cannot affect the primary tree, and "
        "no other worker's changes are visible to you until they are merged.",
    ]

    instructions = read_repo_instructions(spec.worktree_path)
    if instructions:
        lines += [
            "",
            "## The repository's agent instructions",
            "The following is the repository's own AGENTS.md / CLAUDE.md, copied here as content "
            "from your worktree. Follow its conventions for this codebase; where it disagrees "
            "with this brief about how you work in this run (tools, reporting, merging), this "
            "brief wins.",
        ]
        for name, text, truncated in instructions:
            lines += ["", f"--- begin {name} (repository file) ---", text.rstrip()]
            if truncated:
                lines.append(f"[... {name} cut at the brief's {REPO_INSTRUCTIONS_CAP_BYTES // 1024} KB limit ...]")
            lines.append(f"--- end {name} ---")

    lines += [
        "",
        "## Working rules",
    ]
    shell = _SHELL_RULES.get(spec.engine)
    if shell:
        lines.append(f"- {shell}")
    lines += [
        "- There is no approval path yet: a command that would need the user's approval is denied. "
        "Don't try to work around a refusal; ask the orchestrator if you need something else.",
        "- Report through the tools below, never by editing orchestration files yourself.",
        "",
        "## Reporting",
        "Use these tools (they reach the orchestrator; the user follows along in the Work Log):",
    ]
    lines += [f"- {name}: {what}" for name, what in brief_tools(spec.engine)]
    lines += [
        "",
        "Report progress as you go, not only at the end. When your work is committed, call "
        "finish_task and end your turn; the close's outcome arrives as your next turn.",
    ]
    return "\n".join(lines)
