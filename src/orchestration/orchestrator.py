"""
The Orchestrator Agent's folders and session profile (#038 O6, plan §4 Component F; brief
internal notes decisions 2 and 4-7). Qt-free.

Step R1 puts the orchestrator's guardrails here:

- `orchestrator_roots(run, ...)` -> `AgentRoots(write, read)`: the folders it may write and read
  (plan Q2). It **writes** only to its workspace `runs/<run>/orchestrator/` and to its run's open
  chore worktrees (from git: the linked worktrees on `chore/<run>/c<n>`, so a restart finds them);
  its writes reach the repo only through `close_chore`. It **reads** the run's target repo (the
  primary tree), `<worktree_root>/<run>/` (its workers' and chores' worktrees) and `runs/<run>/`
  (attachments, transcripts, the workspace). Never `profiles_dir` (tokens and logins live
  there), another run's folders or the ledger database. The same function feeds the command
  hook's roots file, the AGY grants and `run_command`.
- `write_roots_file(path, roots)`: the hook's `--roots-file`, written atomically (a temp file,
  then `os.replace`) in the orchestrator's Claude session folder, under profiles_dir.
- `prepare_orchestrator_profile(run, engine, ...)`: the session's profile for either engine, and
  `claude_orchestrator_flags(profile)`, the Claude command line's guardrail flags.
  `refresh_orchestrator_folders(...)` rewrites what depends on the open chores (the roots file;
  on AGY the grants) when they change.

Step R2 adds the session and its host:

- `OrchestratorSpec`, what the session factory gets, and `orchestrator_transcript_path`; the
  session itself is `orchestrator_session.OrchestratorSession` (Qt-signalling, imported lazily);
- `seed_workspace`: the template `templates/orchestrator/` (CONVENTIONS.md, notes.md) copied into
  the workspace at its first start, never overwriting a file (decision 10);
- `render_orchestrator_brief(run, *, engine, start=None, resume_summary=None, ...)`: the
  session's first turn (decision 9);
- `RunHost`: the app's owner of runs and orchestrator sessions (decision 11) -- `start_run`,
  `feed`, `hand_off`, `start_orchestrator`, `restart_orchestrator`, `startup`, `shutdown` -- and
  the scheduler's run and chore listeners that stop an ended run's orchestrator and keep its
  folders in step with its chores.

#038 O7 step R1 adds the user's controls to `RunHost` (never agent tools): `stop_worker`,
`stop_run`, `extend_run`, `orchestrator_attached`, `kept_work`, `discard_kept_work`,
`approve_protected_close` and `decline_protected_close`.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG, EngineConfig, OrchestrationConfig
from src.engine_profiles import (
    AGENT_MCP_SERVER_NAME,
    CLAUDE_AGENT_TOOLS,
    agent_claude_settings,
    agent_mcp_server_entry,
    agy_folder_grant,
    agy_mcp_grants,
    agy_mcp_schema_grant,
    claude_orchestrator_mcp_config_path,
    claude_orchestrator_roots_path,
    claude_orchestrator_settings_path,
    merge_json,
    orchestrator_profile_dir,
    prepare_agents_claude_env,
    read_json,
    write_agy_agent_home,
    write_json,
)
from src.orchestration import ledger, policy, summary, worktree
from src.orchestration.brief import REPO_INSTRUCTIONS_CAP_BYTES, read_repo_instructions
from src.orchestration.models import (
    TERMINAL_WORKER_STATES,
    ApprovalStatus,
    RunStatus,
    TransitionSource,
    WorkerState,
)
from src.orchestration.ports import WorkerEvents, WorkerPort
from src.orchestration.summary import notes_path
from src.orchestration.tool_specs import ORCHESTRATOR, tools_for

log = logging.getLogger(__name__)

ORCHESTRATOR_ENGINES = ("claude", "agy")

UNTRUSTED_TARGET = (
    "{repo} isn't trusted, so the orchestrator can't work there. "
    "Trust it in Full Shadow → Settings → Target & trust."
)


@dataclass(frozen=True)
class AgentRoots:
    """An agent's folders, as absolute paths: `write` (its shell's `roots`, its write rules and
    grants) and `read` (read-class commands, `Read` rules and read grants only)."""

    write: tuple[str, ...]
    read: tuple[str, ...]
    # Live check (issue 15): the run's chores folder, `<worktree_root>/<run>/chores/`, which the
    # file tools may write in (AGY's `write_file` grant, Claude's Edit/Write rule) from the start,
    # so a chore opened mid-session is covered. None for a run with no repo. Shell commands stay
    # confined to `write` (the workspace and the open chores, from git at each call).
    chores: str | None = None

    def as_json(self) -> dict:
        return {"roots": list(self.write), "read_roots": list(self.read)}


def _runs_root(runs_root) -> Path:
    return Path(runs_root) if runs_root is not None else ledger.default_runs_root()


def run_folder(run_id: str, *, runs_root=None) -> Path:
    """`<runs root>/runs/<run_id>/`: the run's attachments, transcripts and workspace."""
    return _runs_root(runs_root) / "runs" / run_id


def workspace_dir(run_id: str, *, runs_root=None) -> Path:
    """`runs/<run>/orchestrator/`, the folder `summary.notes_path` names: the orchestrator's cwd."""
    return notes_path(run_id, runs_root=runs_root).parent


def run_worktrees_dir(run, *, worktree_root=None) -> Path | None:
    """`<worktree_root>/<run>/`, where the run's workers' and chores' worktrees are (a read root).
    With no `worktree_root`, the repo's default (`worktree.default_worktree_root`); None for a run
    with no repo."""
    if worktree_root is None:
        if not run.repo:
            return None
        worktree_root = worktree.default_worktree_root(run.repo)
    return Path(worktree_root) / run.run_id


def chores_dir(run, *, worktree_root=None) -> Path | None:
    """`<worktree_root>/<run>/chores/`, where the run's chores are (`worktree.claim_dir`); None for
    a run with no repo (live check, issue 15)."""
    base = run_worktrees_dir(run, worktree_root=worktree_root)
    return None if base is None else base / worktree.CHORES_DIR


def _abs(path) -> str:
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def _fold(path: str) -> str:
    return os.path.normcase(_abs(path))


def _within(inner: str, outer: str) -> bool:
    a, b = _fold(inner), _fold(outer)
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:
        return False


def orchestrator_roots(
    run,
    *,
    runs_root=None,
    worktree_root=None,
    profiles_dir: str | None = None,
    list_chores: Callable[..., Sequence[tuple[str, Any]]] = worktree.list_chores,
) -> AgentRoots:
    """Decision 2. `run` is the run's record (its `run_id` and `repo`). `worktree_root` is the
    scheduler's (None: the repo's default). `profiles_dir` (default `ENGINE_CONFIG.profiles_dir`)
    is never in a root: a root inside it or containing it is dropped and logged. `list_chores`
    replaces `worktree.list_chores` (tests).

    Open chores come from git. A chore is a write root only when its worktree is
    `<worktree_root>/<run>/chores/<chore_id>`, so a chore branch checked out anywhere else (the primary
    tree included) never becomes one. When git can't list them, the orchestrator gets no chore
    write roots (it can write less, never more), and that is logged."""
    run_id = run.run_id
    workspace = _abs(workspace_dir(run_id, runs_root=runs_root))
    run_dir = _abs(run_folder(run_id, runs_root=runs_root))
    worktrees = run_worktrees_dir(run, worktree_root=worktree_root)
    chores = chores_dir(run, worktree_root=worktree_root)

    write = [workspace]
    if chores is not None and run.repo:
        try:
            listed = list(list_chores(run_id, repo=run.repo))
        except Exception as e:  # noqa: BLE001 -- no chores then: fewer writes, never more
            log.warning("orchestrator: %s's chores couldn't be listed (%s); no chore is writable", run_id, e)
            listed = []
        for chore_id, path in listed:
            expected = _abs(chores / chore_id)
            if _fold(path) == _fold(expected):
                write.append(expected)
            else:
                log.warning("orchestrator: %s's chore %s is checked out outside %s; not writable",
                            run_id, chore_id, chores)

    read = []
    if run.repo:
        read.append(_abs(run.repo))
    if worktrees is not None:
        read.append(_abs(worktrees))
    read.append(run_dir)

    profiles = _abs(profiles_dir if profiles_dir is not None else ENGINE_CONFIG.profiles_dir)

    def keep(root: str) -> bool:
        if _within(root, profiles) or _within(profiles, root):
            log.warning("orchestrator: %s's folder %s overlaps the engine profiles; left out", run_id, root)
            return False
        return True

    def unique(paths: Iterable[str]) -> tuple[str, ...]:
        seen, out = set(), []
        for p in paths:
            if _fold(p) not in seen and keep(p):
                seen.add(_fold(p))
                out.append(p)
        return tuple(out)

    chores_root = _abs(chores) if chores is not None and run.repo else None
    if chores_root is not None and not keep(chores_root):
        chores_root = None
    return AgentRoots(write=unique(write), read=unique(read), chores=chores_root)


def write_roots_file(path, roots: AgentRoots) -> None:
    """Decision 4: `{"roots": [...], "read_roots": [...]}` at `path`, atomically: a temp file in
    the same folder, then `os.replace`, so the hook reads either the old file or the new one,
    never a half-written one. Refuses a roots set with no write root (the hook would deny all)."""
    if not roots.write:
        raise ValueError("the orchestrator's roots file needs at least one write root")
    path = os.fspath(path)
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    # A temp file of its own per call (#038 O6 fix step F, N1): concurrent writers never share one.
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(roots.as_json(), f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def orchestrator_tool_names(engine: str) -> tuple[str, ...]:
    """The orchestrator's tools on `engine` (its Claude allow rules, its AGY grants)."""
    return tuple(spec.name for spec in tools_for(ORCHESTRATOR, engine))


def agy_orchestrator_grants(roots: AgentRoots) -> list[str]:
    """Decision 6: `read_file` of each read root, `write_file` of the workspace and each open
    chore, and (live check, issue 15) `write_file` of the chores folder itself: AGY reads its
    grants only when a session starts, so a chore opened later is covered only this way. Never a
    `command(...)` grant."""
    writes = [*roots.write]
    if roots.chores is not None and not any(_fold(w) == _fold(roots.chores) for w in writes):
        writes.append(roots.chores)
    return [*(agy_folder_grant("read_file", r) for r in roots.read),
            *(agy_folder_grant("write_file", w) for w in writes)]


@dataclass(frozen=True)
class OrchestratorProfile:
    """What `prepare_orchestrator_profile` wrote: the session's environment overrides, its cwd
    (the workspace), its folders, and for Claude the files its command line names. Never holds
    the token."""

    run_id: str
    engine: str
    env: dict
    workspace: str
    roots: AgentRoots
    home: str
    settings_path: str | None = None
    mcp_config_path: str | None = None
    roots_file: str | None = None


def prepare_orchestrator_profile(
    run,
    engine: str,
    *,
    engine_config: EngineConfig = ENGINE_CONFIG,
    runs_root=None,
    worktree_root=None,
    agent_token: str | None = None,
    bridge_url: str | None = None,
    list_chores: Callable[..., Sequence[tuple[str, Any]]] = worktree.list_chores,
) -> OrchestratorProfile:
    """Writes the orchestrator's session profile for `engine` and returns it (decisions 4-6).

    - **Claude**: `engines/orchestrator/claude/<run>/` gets `roots.json` (the hook's roots file),
      `settings.json` (`agent_claude_settings` in its orchestrator form: the hook on the roots
      file, `Edit`/`Write` of `//<workspace>/**` (absolute: fix step F, S4) and of
      `<worktree_root>/<run>/chores/**` (live check, issue 15), `Read` of each read
      root, one rule per orchestrator tool on Claude with a token, never a shell rule) and, with a
      token, `mcp.json`; without one any old `mcp.json` is removed. CLAUDE_CONFIG_DIR is the
      shared agents login (decision 1).
    - **AGY**: the home `engines/orchestrator/agy/<run>/`, built like a worker's: read grants of
      the read roots, write grants of the workspace and each open chore, the schema-folder grant
      and one `mcp(shadow-cursor/<tool>)` grant per orchestrator tool on AGY with a token; no
      `command(...)` grant; `permissions` replaced wholesale.

    The workspace folder is created (never its files: the template seeding is R2's)."""
    if engine not in ORCHESTRATOR_ENGINES:
        raise ValueError(f"unknown orchestrator engine {engine!r}")
    roots = orchestrator_roots(
        run, runs_root=runs_root, worktree_root=worktree_root,
        profiles_dir=engine_config.profiles_dir, list_chores=list_chores,
    )
    workspace = _abs(workspace_dir(run.run_id, runs_root=runs_root))
    if not roots.write or _fold(roots.write[0]) != _fold(workspace):
        raise ValueError(f"the orchestrator's workspace for {run.run_id} can't be one of its folders")
    os.makedirs(workspace, exist_ok=True)
    # Live check (issue 3): the workers' and chores' folder exists before the session starts.
    # Claude leaves a missing --add-dir folder out of its working folders for the whole session,
    # so without this the orchestrator could never read its workers' worktrees or edit its chores.
    # Issue 15: its chores folder inside it too, so its grant (AGY) and rule (Claude) cover every
    # chore opened later. Live-check review (N8): only the folders the roots kept -- one `keep()`
    # dropped (it overlaps the profiles folder) isn't created either.
    worktrees = run_worktrees_dir(run, worktree_root=worktree_root)
    if worktrees is not None and any(_fold(r) == _fold(worktrees) for r in roots.read):
        os.makedirs(worktrees, exist_ok=True)
    if roots.chores is not None:
        os.makedirs(roots.chores, exist_ok=True)
    home = orchestrator_profile_dir(engine_config, engine, run.run_id)
    os.makedirs(home, exist_ok=True)
    tools = orchestrator_tool_names(engine) if agent_token else ()

    if engine == "agy":
        from src.engine_profiles import agy_settings_file_deny
        deny = agy_settings_file_deny()
        env = write_agy_agent_home(
            engine_config, home, agy_orchestrator_grants(roots),
            agent_token=agent_token, bridge_url=bridge_url, tools=tools, role=ORCHESTRATOR, engine="agy",
            deny=deny,
        )
        return OrchestratorProfile(run.run_id, engine, env, workspace, roots, home)

    roots_file = claude_orchestrator_roots_path(engine_config, run.run_id)
    write_roots_file(roots_file, roots)
    mcp_path = claude_orchestrator_mcp_config_path(engine_config, run.run_id)
    if agent_token:
        write_json(mcp_path, {"mcpServers": {
            AGENT_MCP_SERVER_NAME: agent_mcp_server_entry(agent_token, ORCHESTRATOR, bridge_url=bridge_url, engine="claude"),
        }})
    elif os.path.exists(mcp_path):
        os.remove(mcp_path)
    chores = chores_dir(run, worktree_root=worktree_root)
    settings_path = claude_orchestrator_settings_path(engine_config, run.run_id)
    write_json(settings_path, agent_claude_settings(
        roots_file=roots_file,
        chores_dir=roots.chores,
        read_roots=roots.read,
        mcp_tools=tools,
        workspace=workspace,
    ))
    return OrchestratorProfile(
        run.run_id, engine, prepare_agents_claude_env(engine_config), workspace, roots, home,
        settings_path=settings_path, mcp_config_path=mcp_path if agent_token else None, roots_file=roots_file,
    )


def claude_orchestrator_flags(profile: OrchestratorProfile) -> list[str]:
    """The guardrail flags of the orchestrator's Claude command line (decision 5): a worker's
    (`--restricted`, `--tools` = CLAUDE_AGENT_TOOLS, `--settings`, `--permission-prompts none`,
    `--strict-mcp-config`, `--mcp-config` with a token, `--disable-slash-commands`,
    `--no-session-persistence`), plus `--add-dir` for each read root (`--restricted` confines the
    file tools to the working directories, `--add-dir` included), and no `--max-turns` (Q12 caps
    workers only). The session's cwd is `profile.workspace`."""
    if profile.engine != "claude" or not profile.settings_path:
        raise ValueError("these are the flags of a Claude orchestrator profile")
    mcp = ["--mcp-config", profile.mcp_config_path] if profile.mcp_config_path else []
    add_dirs = [part for root in profile.roots.read for part in ("--add-dir", root)]
    return [
        "--restricted",
        "--tools", ",".join(CLAUDE_AGENT_TOOLS),
        "--settings", profile.settings_path,
        "--permission-prompts", "none",
        "--strict-mcp-config",
        *mcp,
        "--disable-slash-commands",
        "--no-session-persistence",
        *add_dirs,
    ]


def refresh_orchestrator_folders(
    run,
    engine: str,
    *,
    engine_config: EngineConfig = ENGINE_CONFIG,
    runs_root=None,
    worktree_root=None,
    list_chores: Callable[..., Sequence[tuple[str, Any]]] = worktree.list_chores,
) -> AgentRoots:
    """Rewrites what depends on the run's open chores, after they change (decision 10): Claude's
    roots file (its settings don't change: the chore rules are a glob), or AGY's folder grants
    (the MCP grants kept exactly when the home has the agent server; `permissions` replaced
    wholesale). AGY doesn't re-read its grants mid-session (live check, issue 15): the chores
    folder's standing grant is what covers a new chore there. Returns the roots."""
    if engine not in ORCHESTRATOR_ENGINES:
        raise ValueError(f"unknown orchestrator engine {engine!r}")
    roots = orchestrator_roots(
        run, runs_root=runs_root, worktree_root=worktree_root,
        profiles_dir=engine_config.profiles_dir, list_chores=list_chores,
    )
    write_orchestrator_folders(run.run_id, engine, roots, engine_config=engine_config)
    return roots


def fail_closed_roots(run_id: str, run=None, *, runs_root=None, worktree_root=None,
                      engine_config: EngineConfig = ENGINE_CONFIG) -> AgentRoots:
    """#038 O6 fix step F (N2): the folders an orchestrator keeps when a refresh of its folders
    failed (its chores couldn't be listed, or its run couldn't be read): its workspace as the
    only write root, and the read roots that need no git (none of its chores). With no `run`,
    only its run folder is read."""
    stub = run if run is not None else _RunStub(run_id)

    def none(*_a, **_k):
        return []

    roots = orchestrator_roots(
        stub, runs_root=runs_root, worktree_root=worktree_root if run is not None else None,
        profiles_dir=engine_config.profiles_dir, list_chores=none,
    )
    # Live check (issue 15): failing closed drops the chores folder's standing grant too.
    return dataclasses.replace(roots, chores=None)


@dataclass(frozen=True)
class _RunStub:
    """A run known only by its id (its record couldn't be read): no repo, so no repo folders."""

    run_id: str
    repo: str | None = None


def write_orchestrator_folders(run_id: str, engine: str, roots: AgentRoots, *,
                               engine_config: EngineConfig = ENGINE_CONFIG) -> None:
    """Writes what depends on the orchestrator's folders: Claude's roots file, or AGY's folder
    grants (the MCP grants kept exactly when the home has the agent server; `permissions`
    replaced wholesale)."""
    if engine not in ORCHESTRATOR_ENGINES:
        raise ValueError(f"unknown orchestrator engine {engine!r}")
    if engine == "claude":
        write_roots_file(claude_orchestrator_roots_path(engine_config, run_id), roots)
        return
    home = orchestrator_profile_dir(engine_config, "agy", run_id)
    gemini = os.path.join(home, ".gemini")
    allow = agy_orchestrator_grants(roots)
    servers = read_json(os.path.join(gemini, "config", "mcp_config.json")).get("mcpServers") or {}
    if isinstance(servers, dict) and AGENT_MCP_SERVER_NAME in servers:
        allow += [agy_mcp_schema_grant(home), *agy_mcp_grants(orchestrator_tool_names("agy"))]
    from src.engine_profiles import agy_settings_file_deny
    deny = agy_settings_file_deny()
    merge_json(
        os.path.join(gemini, "antigravity-cli", "settings.json"),
        # #171: keep agentMode="" (Default mode) when refreshing permissions directly.
        {"agentMode": "", "permissions": {"allow": allow, "deny": deny}},
        remove=["permissions"],
    )


# =================================================================================================
# Step R2: the session's spec and transcript, the workspace template, the brief, RunHost
# =================================================================================================


@dataclass(frozen=True)
class OrchestratorSpec:
    """What `RunHost` hands its session factory for one orchestrator session (decision 8): the
    run's record, its engine, where its runs and worktrees live, and the session's identity
    token (a secret: kept out of the repr). `list_chores` replaces `worktree.list_chores` for
    the session's folders (tests)."""

    run: Any
    engine: str
    runs_root: Any = None
    worktree_root: str | None = None
    agent_token: str | None = field(default=None, repr=False)
    list_chores: Callable[..., Sequence[tuple[str, Any]]] = field(
        default=worktree.list_chores, repr=False, compare=False,
    )

    @property
    def run_id(self) -> str:
        return self.run.run_id


# session_factory(spec, events) -> a port, not yet started. RunHost(session_factory=None) means
# orchestrator_session.OrchestratorSession (PyQt6: imported only when a real session is built).
SessionFactory = Callable[[OrchestratorSpec, WorkerEvents], WorkerPort]


def orchestrator_transcript_path(run_id: str, *, runs_root=None) -> Path:
    """`runs/<run>/transcripts/orchestrator.jsonl`: every orchestrator session's stream lines,
    appended across sessions, each session after its own header line (decision 8)."""
    return run_folder(run_id, runs_root=runs_root) / "transcripts" / f"{ORCHESTRATOR}.jsonl"


def attachments_dir(run_id: str, *, runs_root=None) -> Path:
    """`runs/<run>/attachments/`: the user's attachments, copied (decision 13)."""
    return run_folder(run_id, runs_root=runs_root) / "attachments"


# ---- the workspace template (decision 10) -------------------------------------------------------

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates" / "orchestrator"
CONVENTIONS_FILE = "CONVENTIONS.md"


def conventions_path(run_id: str, *, runs_root=None) -> Path:
    """`runs/<run>/orchestrator/CONVENTIONS.md`: how the orchestrator works with its workers,
    which it may edit."""
    return workspace_dir(run_id, runs_root=runs_root) / CONVENTIONS_FILE


def seed_workspace(run_id: str, *, runs_root=None, template_dir=None) -> list[str]:
    """Copies the template's files (`CONVENTIONS.md`, `notes.md`) into the run's workspace,
    **never overwriting** a file already there (each is created exclusively, so not even a
    race overwrites one). Returns the names it created; [] when every file was there already."""
    source = Path(template_dir) if template_dir is not None else TEMPLATE_DIR
    workspace = workspace_dir(run_id, runs_root=runs_root)
    workspace.mkdir(parents=True, exist_ok=True)
    created = []
    for template in sorted(source.iterdir()):
        if not template.is_file():
            continue
        data = template.read_bytes()
        try:
            with open(workspace / template.name, "xb") as f:
                f.write(data)
        except FileExistsError:
            continue
        created.append(template.name)
    return created


# ---- the brief (decision 9) ---------------------------------------------------------------------


@dataclass(frozen=True)
class RunStart:
    """The start of a run, for its orchestrator's first brief: the attachments the user handed
    over with the goal, as paths in the run's folder (the goal is the run's own)."""

    attachments: tuple[str, ...] = ()


_HOW_A_RUN_WORKS = (
    "1. `plan_add`: break the goal into tasks, with the files each may touch and what each "
    "depends on.",
    "2. `spawn_worker`: start a worker on a set of ready tasks, with a brief. It works in its own "
    "git worktree on its own branch.",
    "3. Answer its questions (`answer`), and redirect it (`tell`, `mail`, `redirect`) when "
    "something is learned; amend the plan (`plan_amend`) as the facts change.",
    "4. `approve_result`: when a worker reports its work done and you have checked it, approve it.",
    "5. The worker's `finish_task`: its close verifies and merges its commits into the base branch; "
    "you get the outcome as a notice.",
    "6. `end_run`: once every task is complete or cancelled, end the run and tell the user.",
)

# Live check (issue 4): with no way to wait, an orchestrator polled list_workers for two minutes
# inside one turn. Waiting is ending the turn: mail starts the next one.
_WAITING = (
    "Never wait inside a turn: don't poll `list_workers` or `plan_list` in a loop, and don't "
    "sleep (it is blocked). Once your workers are started or your question is sent, end your "
    "turn. Everything you would wait for arrives as mail and starts your next turn: a worker's "
    "report, question or progress, a close's outcome, a notice, and the user's messages. Then "
    "`read_mail` and act on it."
)

_SHELL = {
    "claude": (
        "Your shell is the Bash tool, checked by a command hook against an allowlist. Read-only "
        "commands (ls, cat, head, tail, grep, ...) and git's reading subcommands (status, log, "
        "diff, show, ...) may run in any of your folders, read or write. Everything else (git "
        "writes, python -m pytest, mkdir, touch, rm) runs only in your write folders. `cd <folder>` "
        "moves you into one of your folders, and the shell stays there between calls. One command "
        "at a time; anything else is denied with the reason."
    ),
    "agy": (
        # Live check (issue 16): AGY's built-in tool has the same name and is always refused.
        "Your shell is the shadow-cursor MCP server's run_command tool: one allowlisted command at a "
        "time, without a shell. It is not your built-in run_command, which has no permission here and "
        "is always refused (sometimes only after a wait). "
        "Its `cwd` is relative to your workspace, or an absolute folder of yours. Read-only commands "
        "and git's reading subcommands may run in any of your folders; everything else (git writes, "
        "python -m pytest, mkdir, touch, rm) only in your write folders. Anything else is refused "
        "with the reason."
    ),
}


def _brief_folders(run, roots: AgentRoots | None, *, runs_root, worktree_root) -> list[str]:
    workspace = _abs(workspace_dir(run.run_id, runs_root=runs_root))
    chores = chores_dir(run, worktree_root=worktree_root) if (worktree_root is not None or run.repo) else None
    lines = [
        "You write only to these:",
        f"- your workspace (your working directory): {workspace}",
    ]
    if chores is not None:
        lines.append(
            f"- each chore you open, while it is open: {_abs(chores)}{os.sep}c<n> "
            "(open_chore gives you its path)"
        )
    if roots is not None:
        for path in roots.write:
            if _fold(path) != _fold(workspace):
                lines.append(f"  - open now: {path}")
    lines.append("You may read these (and your write folders):")
    if run.repo:
        lines.append(f"- the repository (its primary tree): {_abs(run.repo)}")
    worktrees = run_worktrees_dir(run, worktree_root=worktree_root) if chores is not None else None
    if worktrees is not None:
        lines.append(f"- your workers' and chores' worktrees: {_abs(worktrees)}")
    lines.append(f"- your run's folder (attachments, transcripts, your workspace): {_abs(run_folder(run.run_id, runs_root=runs_root))}")
    lines += [
        "",
        "You never write to the repository directly. Every change to it goes through a chore: "
        "`open_chore`, commit your change in its worktree, then `close_chore`, which verifies and "
        "merges it into the base branch like a worker's close.",
        "Where a denial message says \"inside your worktree\", for you that means your workspace, "
        "your open chores and the folders you may read.",
    ]
    return lines


def render_orchestrator_brief(
    run,
    *,
    engine: str,
    start: RunStart | None = None,
    resume_summary: str | None = None,
    roots: AgentRoots | None = None,
    runs_root=None,
    worktree_root=None,
    config: OrchestrationConfig = ORCHESTRATION_CONFIG,
) -> str:
    """The orchestrator's first turn (decision 9). A common part -- its role; how a run works;
    its tools on `engine` (exactly `tool_specs.tools_for("orchestrator", engine)`, each with its
    description, which says what it costs the recipient); its folders (from `roots` when given,
    else the run's) and that its writes reach the repo through chores; its shell; the Q10
    protected paths; the Q12 budgets; that there is no approval path yet; its notes and
    conventions files; the repo's AGENTS.md/CLAUDE.md as content -- then either the start (the
    goal, the attachments by path, "start by writing your plan") or the resume summary. Exactly
    one of `start` and `resume_summary`. Never carries a token (it is given none)."""
    if (start is None) == (resume_summary is None):
        raise ValueError("the orchestrator's brief needs either a start or a resume summary")
    if engine not in ORCHESTRATOR_ENGINES:
        raise ValueError(f"unknown orchestrator engine {engine!r}")
    notes = notes_path(run.run_id, runs_root=runs_root)
    conventions = conventions_path(run.run_id, runs_root=runs_root)
    lines = [
        f"# You are the orchestrator of run {run.run_id}",
        "",
        "You own every decision in this run. You break the user's goal into tasks, start workers "
        "on them, answer and redirect the workers, decide when their work is good enough to "
        "merge, amend the plan when something is learned, end the run, and tell the user what "
        "they must know. You don't write the code yourself: workers do, each in its own worktree. "
        "Workers talk only to you.",
        "",
        f"Repository: {run.repo or 'none recorded'}. Base branch: {run.base_branch or 'none recorded'}. "
        f"Engine: {engine}.",
        "",
        "## How a run works",
        *_HOW_A_RUN_WORKS,
        "",
        "Your mail arrives as turns: a new turn tells you how many messages are unread; read them "
        "with read_mail and mark each read with mark_mail_read once dealt with. Every tool result "
        "also carries your unread count.",
        "",
        "## Waiting",
        _WAITING,
        "",
        "## Your tools",
        "Each says what it does and what it costs the agent it reaches.",
    ]
    lines += [f"- {spec.name}: {spec.description}" for spec in tools_for(ORCHESTRATOR, engine)]
    lines += ["", "## Your folders"]
    lines += _brief_folders(run, roots, runs_root=runs_root, worktree_root=worktree_root)
    lines += ["", "## Your shell", _SHELL[engine]]
    lines += [
        "",
        "## What always waits for the user",
        "A close (a worker's or a chore's) whose changes touch any of these waits for the user's "
        "approval, whatever you decide: " + ", ".join(policy.PROTECTED_CLOSE_PATHS)
        + ", and the pytest section of " + ", ".join(policy.PYTEST_SECTION_FILES) + ". "
        "Tell the user with notify_user and carry on with other work meanwhile.",
        "There is no approval path yet: a command that would need the user's approval is denied, "
        "for you and for your workers. Don't work around a refusal; plan around it or ask the user.",
        "",
        "## Budgets (set by the user; only the user raises them)",
        f"- at most {config.max_spawns_per_run} workers spawned in this run, in total (a replacement "
        "counts; re-briefing an interrupted worker doesn't);",
        f"- at most {config.max_workers} workers running at once, and no two with overlapping touches;",
        f"- {config.run_wall_clock_sec / 60:g} minutes of wall-clock time: after that no new worker "
        "can start, while running ones carry on until the user extends or stops the run;",
        f"- {config.worker_max_turns} model turns per worker; a worker at its cap is stopped.",
        "",
        "## Your notes and conventions",
        f"- Your notes: {notes}. Keep your task ledger there (Facts, Guesses, Plan) and keep it "
        "current: after a restart it is how you pick up where you left off.",
        f"- Your conventions: {conventions}. How you work with workers; edit it as you learn what "
        "works for this repository.",
    ]
    instructions = read_repo_instructions(run.repo) if run.repo else []
    if instructions:
        lines += [
            "",
            "## The repository's agent instructions",
            "The following is the repository's own AGENTS.md / CLAUDE.md, copied here as content "
            "from its primary tree. Follow its conventions for this codebase, and pass on to your "
            "workers what they need of it; where it disagrees with this brief about how you work "
            "in this run (tools, folders, merging), this brief wins.",
        ]
        for name, text, truncated in instructions:
            lines += ["", f"--- begin {name} (repository file) ---", text.rstrip()]
            if truncated:
                lines.append(f"[... {name} cut at the brief's {REPO_INSTRUCTIONS_CAP_BYTES // 1024} KB limit ...]")
            lines.append(f"--- end {name} ---")
    if start is not None:
        lines += ["", "## Your goal (from the user)", run.goal.strip() if run.goal else "(no goal given)"]
        if start.attachments:
            lines += ["", "The user attached these files (read them from your run's folder):"]
            lines += [f"- {path}" for path in start.attachments]
        lines += [
            "",
            "Start by writing your plan in your notes file, then add the tasks and start the first "
            "workers.",
        ]
    else:
        lines += [
            "",
            "## You were restarted",
            "The app restarted your session; you start without your previous session's context. "
            "Here is where the run stands, written by the app from its ledger. Read your notes file "
            "and your unread mail, then carry on.",
            "",
            resume_summary.strip(),
        ]
    return "\n".join(lines)


# ---- RunHost (decision 11) ----------------------------------------------------------------------


@dataclass(eq=False)
class _Hosted:
    """One orchestrator session RunHost built: its port, the adapter its events go through, and
    whether its run has left ACTIVE (the session is stopped at its current turn's end)."""

    run_id: str
    engine: str
    port: Any = None
    adapter: Any = None
    ending: bool = False
    retired: bool = False


class _HostEvents(WorkerEvents):
    """The `WorkerEvents` an orchestrator session reports to (decisions 9 and 11). It submits the
    brief as the session's first turn when the session is ready, before it forwards `on_started`
    to the scheduler (which then delivers waiting mail: after the brief, since turns run in
    order). When the run has left ACTIVE, the end of the current turn retires the session instead
    of reaching the scheduler (no delivery, no crash notify). Everything else is forwarded to the
    scheduler's events (`target`, set once `attach_orchestrator` returns them)."""

    def __init__(self, host: "RunHost", hosted: _Hosted, brief: str):
        self._host = host
        self._hosted = hosted
        self._brief = brief
        self._brief_sent = False
        self._lock = threading.Lock()
        self.target: WorkerEvents | None = None

    def _forward(self, name: str, *args) -> None:
        target = self.target
        if target is None or self._hosted.retired:
            return
        getattr(target, name)(*args)

    def on_started(self) -> None:
        with self._lock:
            if self._hosted.retired or self._brief_sent:
                return
            self._brief_sent = True
        port = self._hosted.port
        try:
            port.submit(self._brief)
        except Exception:  # noqa: BLE001 -- the loss is reported by the port itself
            log.exception("orchestrator: submitting %s's brief raised", self._hosted.run_id)
        self._forward("on_started")

    def on_model_turn(self) -> None:
        self._forward("on_model_turn")

    def on_tool_call(self, name: str) -> None:
        self._forward("on_tool_call", name)

    def on_usage(self, tokens: int) -> None:
        self._forward("on_usage", tokens)

    def on_stream_line(self, raw: str) -> None:
        self._forward("on_stream_line", raw)

    def on_turn_ended(self, text: str | None, error: str | None) -> None:
        if self._hosted.ending:
            self._host._retire_later(self._hosted)
            return
        self._forward("on_turn_ended", text, error)

    def on_process_exit(self, reason: str) -> None:
        if self._hosted.ending:
            # The run has ended: its session going is expected, not a crash.
            self._host._retire(self._hosted)
            return
        self._host._forget(self._hosted)
        self._forward("on_process_exit", reason)


STILL_STARTING = "orchestration is still starting; try again in a moment"


def orchestrator_status_text(result: dict) -> str:
    """Fix step F (S3): the plain words the prompt-bar card, the dashboard and the Chat panel add
    to a `start_run`/`feed`/`hand_off` result about the orchestrator of the run the text went to:
    that it was restarted, that none is running (so the text waits unread), and a stale run the
    repo also has. "" when there is nothing to say."""
    if not isinstance(result, dict) or "refused" in result:
        return ""
    parts = []
    run_id = result.get("run_id", "?")
    if result.get("orchestrator_restarted"):
        parts.append(f"Run {run_id}'s orchestrator wasn't running, so it was restarted.")
    if result.get("orchestrator_attached") is False and (result.get("fed") or result.get("started")):
        text = f"No orchestrator is running for run {run_id}"
        failed = result.get("orchestrator_restart_failed")
        if failed:
            text += f" (restarting it failed: {str(failed).rstrip('.')})"
        parts.append(text + ", so this waits unread until one is started.")
    stale = result.get("stale_run")
    if stale:
        parts.append(f"Run {stale} is past its time limit" + ("." if result.get("stale_run_attached") else " and has no orchestrator."))
    return " ".join(parts)


HANDOFF_OFF = (
    "The orchestrator is turned off, so nothing was sent. "
    "Ctrl + Space still asks the frontline model. "
    "You can turn it on in Full Shadow → Settings → Agents."
)

HANDOFF_UNAVAILABLE = (
    "The orchestrator isn't available (demo mode, or it failed to start; see the terminal). "
    "Nothing was sent. Ctrl + Space still asks the frontline model."
)


def describe_hand_off(result: dict) -> str:
    """The response card's text for a hand-off result (RunHost.start_run's shapes).

    Used by the capsule's response card (#038 O6) and the middle-man's elevation card (#063 MM10).
    """
    if not isinstance(result, dict):
        return ""
    if result.get("off"):
        return HANDOFF_OFF
    if result.get("unavailable"):
        return HANDOFF_UNAVAILABLE
    if "refused" in result:
        return f"Not handed off: {result['refused']}"
    run_id = result.get("run_id", "?")
    if result.get("fed"):
        text = f"Added to run {run_id}."
    elif result.get("started"):
        text = f"Handed to the orchestrator: run {run_id}."
    else:
        why = (result.get("orchestrator") or {}).get("refused") or "Its session didn't start."
        text = f"Handed to the orchestrator: run {run_id}, but its orchestrator didn't start. {why}"
    # #038 O6 fix step F (S3): say plainly when no orchestrator is running for the run the
    # text went to (and name a stale run the repo also has)
    status = orchestrator_status_text(result)
    if status:
        text += " " + status
    if result.get("missing_attachments"):
        text += " The screenshot couldn't be attached."
    return text


def _copy_name(name: str) -> str:
    """A file name safe to create in the attachments folder: its last component, with anything
    outside letters, digits, `.`, `-` and `_` replaced."""
    base = os.path.basename(str(name).replace("\\", "/")) or "attachment"
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in base).strip(".") or "attachment"
    return safe[:120]


class RunHost:
    """The app's owner of runs and orchestrator sessions (decision 11). Qt-free.

    `RunHost(scheduler, tools=None, *, session_factory=None, config=None, engine_config=...,
    runs_root=None, cwd_repo=None, list_chores=worktree.list_chores, ready=False)`:

    - the entries below wait for `startup()` to have run `resume()` (`ready=True` or `mark_ready()`
      for a host that never runs startup), at most `config.startup_wait_sec`, then refuse;
    - `start_run(goal, *, repo=None, engine=None, attachments=())` -> dict: one live run per repo,
      an ACTIVE run within its wall-clock deadline (it is fed instead: `{"run_id", "fed": True,
      ...}`, its orchestrator restarted first when none is attached); otherwise the scheduler's
      `start_run` (source user; a refusal is returned, never raised), the attachments copied, the
      workspace seeded and the orchestrator started with its start brief;
    - `feed(run_id, text, attachments=())`: mail from the user to the orchestrator, mirrored once
      in the Chat panel as "You", then delivered;
    - `hand_off(text, attachments=())`: the frontline's entry, `start_run`;
    - `start_orchestrator(run_id, brief)` / `restart_orchestrator(run_id)`;
    - `startup()` (once, on a background thread: resume, then the orchestrators of the live runs)
      and `shutdown()` (idempotent);
    - the user's controls (#038 O7; the dashboard calls them off the Qt thread, no agent can):
      `stop_worker`, `stop_run`, `extend_run`, `orchestrator_attached`, `kept_work`,
      `discard_kept_work`, `approve_protected_close`, `decline_protected_close`.

    It listens to the scheduler: a run leaving ACTIVE stops its orchestrator at the end of its
    current turn (at once if idle), detaches it and revokes its token; a run's chores changing
    rewrites the orchestrator's roots file (and on AGY its grants)."""

    def __init__(
        self,
        scheduler,
        tools=None,
        *,
        session_factory: SessionFactory | None = None,
        config: OrchestrationConfig | None = None,
        engine_config: EngineConfig = ENGINE_CONFIG,
        runs_root=None,
        cwd_repo: Callable[[], Any] | None = None,
        list_chores: Callable[..., Sequence[tuple[str, Any]]] = worktree.list_chores,
        ready: bool = False,
        is_trusted: Callable[[str], bool] | None = None,
    ):
        self.scheduler = scheduler
        self._is_trusted = is_trusted
        self.tools = tools
        self.config = config if config is not None else getattr(scheduler, "config", ORCHESTRATION_CONFIG)
        self.engine_config = engine_config
        self.runs_root = runs_root if runs_root is not None else getattr(scheduler, "runs_root", None)
        self._session_factory = session_factory
        self._cwd_repo = cwd_repo if cwd_repo is not None else (lambda: worktree.repo_root(os.getcwd()))
        self._list_chores = list_chores
        self._lock = threading.Lock()
        # One start_run at a time: the one-ACTIVE-run-per-repo check and the run's creation.
        self._start_lock = threading.Lock()
        self._attach_lock = threading.Lock()
        self._sessions: dict[str, _Hosted] = {}
        # Fix step F (S1): the runs the scheduler has said left ACTIVE. A start in flight checks
        # it once its session is registered, so a run listener that fired before that isn't lost.
        self._ended_runs: set[str] = set()
        # Fix step F (N1): one lock per run around listing its chores and writing its folders.
        self._folder_locks: dict[str, threading.Lock] = {}
        # Fix step F (S2): set once startup() has run resume() (also when resume failed). The
        # entries wait for it (config.startup_wait_sec), so no token is issued, and no tool call
        # can succeed, before resume() has returned. `ready=True` (or mark_ready()) is for a host
        # that never runs startup (tests); main.py's host starts gated.
        self._resumed = threading.Event()
        if ready:
            self._resumed.set()
        self._accepting = True
        self._shut_down = False
        self._started_up = False
        # #038 O7 (decisions 17-18): the protected-close approvals this process's scheduler filed,
        # {(run_id, approval_id): {"worker_id", "tip_sha", "files"}} -- the close's claim tip and
        # protected files the card showed (O7 review B1). Only these can be approved: a ledger row
        # alone never approves anything (plan §2, "Approvals in app memory").
        self._protected_approvals: dict[tuple[str, str], dict] = {}
        scheduler.add_run_listener(self._on_run_left_active)
        scheduler.add_chore_listener(self._on_chores_changed)
        add_approval_listener = getattr(scheduler, "add_approval_listener", None)
        if add_approval_listener is not None:
            add_approval_listener(self._on_approval_filed)

    # ---- the startup gate (fix step F, S2) ----------------------------------------------------

    @property
    def ready(self) -> bool:
        """Whether resume() has run (or the host was marked ready): the entries don't wait."""
        return self._resumed.is_set()

    def mark_ready(self) -> None:
        """Opens the gate without startup(): for a host that never resumes (tests)."""
        self._resumed.set()

    def _wait_ready(self) -> dict | None:
        """None once resume() has run; else waits up to `config.startup_wait_sec` for it, then a
        refusal."""
        if self._resumed.is_set():
            return None
        wait = float(getattr(self.config, "startup_wait_sec", 30.0))
        if self._resumed.wait(max(0.0, wait)):
            return None
        return {"refused": STILL_STARTING}

    # ---- the user's entries -----------------------------------------------------------------

    def start_run(self, goal: str, *, repo=None, engine: str | None = None, attachments=()) -> dict:
        """See the class docstring. Returns `{"run_id", "started": bool, "orchestrator": {...},
        "orchestrator_attached", "attachments": [...]}` for a new run (with `"stale_run": id` when
        the repo's ACTIVE run is past its wall-clock deadline: that one isn't live), `{"run_id",
        "fed": True, ...}` (`feed`'s result) when the repo already has a live run, or
        `{"refused": reason}`.

        The live run of a repo is an ACTIVE run within its wall-clock deadline (fix step F, S3).
        Feeding it first restarts its orchestrator when none is attached (see `feed`)."""
        if not self._is_accepting():
            return {"refused": "orchestration is shut down"}
        if not isinstance(goal, str) or not goal.strip():
            return {"refused": "a run needs a goal"}
        waited = self._wait_ready()
        if waited is not None:
            return waited
        if not self._is_accepting():
            return {"refused": "orchestration is shut down"}
        engine = engine or self.config.orchestrator_engine
        if engine not in ORCHESTRATOR_ENGINES:
            return {"refused": f"unknown engine {engine!r}; expected one of {ORCHESTRATOR_ENGINES}"}
        try:
            repo = self._resolve_repo(repo)
        except Exception as e:  # noqa: BLE001 -- not a repository, or git failed
            return {"refused": f"no target repository: {e}"}
        if self._is_trusted is not None and not self._is_trusted(repo):
            return {"refused": UNTRUSTED_TARGET.format(repo=repo)}
        with self._start_lock:
            live, stale = self._live_run_in(repo)
            if live is None:
                try:
                    run = self.scheduler.start_run(goal.strip(), repo=repo, engine=engine, source=TransitionSource.USER)
                except Exception as e:  # noqa: BLE001 -- SchedulerError (detached HEAD, shut down) and kin
                    return {"refused": str(e)}
        if live is not None:
            fed = self.feed(live.run_id, goal, attachments)
            if "refused" in fed:
                return fed
            return {**fed, "note": f"run {live.run_id} is already active in {repo}; the goal was sent to its orchestrator"}
        copied, missing = self._copy_attachments(run.run_id, attachments)
        started = self._start_orchestrator(
            run.run_id,
            lambda roots: render_orchestrator_brief(
                run, engine=engine, start=RunStart(tuple(copied)), roots=roots, runs_root=self.runs_root,
                worktree_root=self._worktree_root(run), config=self.config,
            ),
        )
        result = {
            "run_id": run.run_id, "started": "started" in started, "orchestrator": started,
            "orchestrator_attached": self._orchestrator_attached(run.run_id), "attachments": copied,
        }
        if stale is not None:
            result["stale_run"] = stale.run_id
            result["stale_run_attached"] = self._orchestrator_attached(stale.run_id)
        if missing:
            result["missing_attachments"] = missing
        return result

    def feed(self, run_id: str, text: str, attachments=()) -> dict:
        """Mail from the user to the orchestrator (kind `note`, from `user`), with the attachments
        copied and named by path; its Chat mirror row is "You" on the run channel (so the Chat
        panel shows it once); then `deliver`. Returns `{"run_id", "fed": True, "mail_id",
        "delivered", "orchestrator_attached", "attachments"}` or `{"refused": reason}`.

        Fix step F (S3): when the run is within its wall-clock deadline and no orchestrator is
        attached (it crashed, or failed to start), `restart_orchestrator` runs first; the result
        then carries `"orchestrator_restarted": True`, or `"orchestrator_restart_failed": reason`.
        A run past its deadline is fed without a restart (no usage on stale runs, Q12).
        `orchestrator_attached` is the scheduler's `orchestrator_queue` after the delivery: False
        means the mail waits unread until an orchestrator is started for the run."""
        if not self._is_accepting():
            return {"refused": "orchestration is shut down"}
        if not isinstance(text, str) or not text.strip():
            return {"refused": "nothing to send"}
        waited = self._wait_ready()
        if waited is not None:
            return waited
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if run.legacy or run.status != RunStatus.ACTIVE:
            return {"refused": f"run {run_id} is {run.status.value}; it takes no more mail"}
        restart: dict = {}
        if run.repo and not self._past_deadline(run) and not self._attached(run_id):
            restarted = self.restart_orchestrator(run_id)
            if "started" in restarted:
                restart["orchestrator_restarted"] = True
            elif not self._attached(run_id):  # a start already in flight elsewhere isn't a failure
                restart["orchestrator_restart_failed"] = restarted.get("refused") or "it didn't start"
        copied, missing = self._copy_attachments(run_id, attachments)
        body = text.strip()
        if copied:
            body += "\n\nAttachments (in your run's folder):\n" + "\n".join(f"- {p}" for p in copied)
        try:
            mail = ledger.file_mail(
                run_id, ledger.USER_SENDER, ORCHESTRATOR, "note", body, channel="run",
                mirror_sender="You", mirror_role="user", runs_root=self.runs_root,
            )
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if isinstance(mail, ledger.MailRefusal):
            return {"refused": mail.reason}
        delivered = self.scheduler.deliver(run_id, ORCHESTRATOR)
        result = {
            "run_id": run_id, "fed": True, "mail_id": mail.id,
            "delivered": bool(delivered.get("delivered")),
            "orchestrator_attached": self._orchestrator_attached(run_id), **restart, "attachments": copied,
        }
        if missing:
            result["missing_attachments"] = missing
        return result

    def hand_off(self, text: str, attachments=()) -> dict:
        """The frontline's entry (decisions 14-15): `start_run`, which feeds the live run of the
        repo if there is one."""
        return self.start_run(text, attachments=attachments)

    def elevation_target(self) -> dict:
        """The read-only target of a middle-man elevation proposal (#063 MM10).

        Returns `{"repo": <abs path>, "live_run_id": <id or None>}` so the card and tool know
        which repo and whether it starts a new run or feeds the live one; or `{"refused": reason}`.
        Qt-free, never raises, changes nothing in the ledger. Called off the Qt thread only.
        """
        try:
            if not self._is_accepting():
                return {"refused": "orchestration is shut down"}
            waited = self._wait_ready()
            if waited is not None:
                return waited
            if not self._is_accepting():
                return {"refused": "orchestration is shut down"}
            try:
                repo = self._resolve_repo(None)
            except Exception as e:  # noqa: BLE001 -- not a repository, or git failed
                return {"refused": f"no target repository: {e}"}
            if self._is_trusted is not None and not self._is_trusted(repo):
                return {"refused": UNTRUSTED_TARGET.format(repo=repo)}
            try:
                # the same check `start_run` relies on: a detached HEAD or a folder that isn't a
                # repository is refused here, so no card is made for a hand-off that can't start
                self.scheduler.ops.current_branch(repo)
            except Exception as e:  # noqa: BLE001 -- WorktreeError and kin
                first = (str(e).strip().splitlines() or [""])[0]
                return {"refused": f"can't hand work to the orchestrator in {repo}: {first}"}
            live, stale = self._live_run_in(repo)
            return {
                "repo": repo,
                "live_run_id": live.run_id if live is not None else None,
            }
        except Exception as e:  # noqa: BLE001
            return {"refused": str(e)}

    # ---- orchestrator sessions --------------------------------------------------------------

    def start_orchestrator(self, run_id: str, brief: str) -> dict:
        """Starts `run_id`'s orchestrator with `brief` as its first turn: the workspace seeded and
        the roots file and profile written, a token issued, the session built, attached and
        started. A failed start is an event plus an `urgent` notify, and its token is revoked.
        Returns `{"started": run_id, "engine"}` or `{"refused": reason}`."""
        waited = self._wait_ready()
        if waited is not None:
            return waited
        return self._start_orchestrator(run_id, lambda roots: brief)

    def restart_orchestrator(self, run_id: str) -> dict:
        """`start_orchestrator` with a fresh resume summary (for O7's UI). Refused while a session
        is attached."""
        waited = self._wait_ready()
        if waited is not None:
            return waited
        if self._attached(run_id):
            return {"refused": f"run {run_id}'s orchestrator is still attached"}
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            text = summary.ledger_summary(run_id, runs_root=self.runs_root, config=self.config)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        return self._start_orchestrator(
            run_id,
            lambda roots: render_orchestrator_brief(
                run, engine=run.engine or self.config.orchestrator_engine, resume_summary=text, roots=roots,
                runs_root=self.runs_root, worktree_root=self._worktree_root(run), config=self.config,
            ),
        )

    def session(self, run_id: str):
        """The run's orchestrator port this host is running, or None."""
        with self._lock:
            hosted = self._sessions.get(run_id)
            return hosted.port if hosted is not None else None

    # ---- the user's controls (#038 O7, decisions 13-18) -------------------------------------
    #
    # Reached only from the app's UI, off the Qt thread, and never through an agent tool: none of
    # these is in tool_specs or mcp_tools. Each waits for startup() like the entries above,
    # returns a dict (a refusal as {"refused": reason}) and never raises; a status change they
    # cause has source USER.

    def orchestrator_attached(self, run_id: str) -> bool:
        """Whether an orchestrator session is attached to the run (the dashboard shows "Restart
        orchestrator" only when it isn't). False while startup hasn't finished."""
        if self._wait_ready() is not None:
            return False
        return self._attached(run_id)

    def stop_worker(self, run_id: str, worker_id: str) -> dict:
        """The user's stop of one worker (plan Q11: its whole task set), source USER: the
        scheduler's result -- `{"stopped", "cancelled"}`, `{"deferred": "closing"}` (applied after
        its close), `{"moot": ...}`, `{"already": state}` -- or `{"refused": reason}`."""
        return self._user_call(
            "stop_worker", lambda: self.scheduler.stop_worker(run_id, worker_id, source=TransitionSource.USER),
        )

    def stop_run(self, run_id: str) -> dict:
        """The user's Stop run, source USER: the run -> CANCELLED, its pending tasks cancelled and
        its live workers stopped; its orchestrator stops through the run listener. The scheduler's
        result, or `{"refused": reason}`."""
        return self._user_call("stop_run", lambda: self.scheduler.stop_run(run_id, source=TransitionSource.USER))

    def extend_run(self, run_id: str, seconds: float) -> dict:
        """Plan Q12: only the user extends a run. Moves its wall-clock deadline `seconds` later
        (source USER): `{"run_id", "deadline"}` or `{"refused": reason}`."""
        return self._user_call(
            "extend_run", lambda: self.scheduler.extend_run(run_id, seconds, source=TransitionSource.USER),
        )

    def kept_work(self, run_id: str) -> list[dict]:
        """Issue 11 (decision 14): the run's workers in a terminal state whose claim branch
        `claim/<run>/<wid>` still exists -- work a stop kept -- as `{"worker_id", "name", "state",
        "branch", "path", "path_exists", "commits"}`, `commits` being how many commits the branch
        has over the run's base branch (None when git can't say). Reads git: call it off the Qt
        thread. [] when startup hasn't finished, the run is unknown or has no repo."""
        if self._wait_ready() is not None:
            return []
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            workers = ledger.list_workers(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return []
        if not run.repo:
            return []
        ops = self.scheduler.ops
        root = self._worktree_root(run)
        kept = []
        for w in workers:
            if w.state not in TERMINAL_WORKER_STATES:
                continue
            branch = worktree.branch_name(run_id, w.worker_id)
            try:
                if not ops.branch_exists(branch, cwd=run.repo):
                    continue
            except Exception:  # noqa: BLE001 -- git can't say: nothing is shown for it
                log.warning("orchestrator: can't tell whether %s exists", branch, exc_info=True)
                continue
            commits = None
            if run.base_branch:
                try:
                    commits = int(ops.commits_ahead(run.repo, run.base_branch, branch))
                except Exception:  # noqa: BLE001
                    log.warning("orchestrator: can't count %s's commits", branch, exc_info=True)
            try:
                path = ops.worktree_path_for(run_id, w.worker_id, repo=run.repo)
            except Exception:  # noqa: BLE001 -- its worktree is gone or git can't say
                path = None
            if path is None and root is not None:
                path = worktree.claim_dir(root, run_id, w.worker_id)
            kept.append({
                "worker_id": w.worker_id, "name": w.name, "state": w.state.value, "branch": branch,
                "path": str(path) if path is not None else None,
                "path_exists": bool(path is not None and Path(path).is_dir()), "commits": commits,
            })
        return kept

    def kept_work_all(self, repo=None) -> list[dict]:
        """Issue 20 (#038 O7 live check): kept work across runs, so the dashboard reaches claims
        of runs it no longer shows. Every `claim/*` branch in the target repo (`repo`, else the
        configured one, else the working directory's), listed when:

        - its `claim/<run>/<wid>` names a run of this repo and a worker the ledger knows, and the
          worker is in a terminal state or its run has ended: `{"run_id", "worker_id", "name",
          "state", "run_status", "branch", "path", "path_exists", "commits", "known": True,
          "discardable"}`, `commits` being how many commits the branch has over that run's base
          branch (None when git can't say), `discardable` whether `discard_kept_work` would
          accept it (the worker is terminal; its own checks still run on the click);
        - no ledger record matches it (an unknown run or worker, a run of another repo, or a name
          this engine didn't make): `"state": "unknown"`, `"known": False`, `"discardable": False`.

        A live worker's claim in an active run is never listed, and is skipped before any git
        call of its own. Git costs one `for-each-ref`, one `worktree list` and one
        `rev-list --count` per known claim (review nit N6). Reads git and the ledger: call it
        off the Qt thread. Waits for startup like the others; [] before it, or when the repo or
        git can't be read. Never a tool."""
        if self._wait_ready() is not None:
            return []
        try:
            repo = self._resolve_repo(repo)
        except Exception:  # noqa: BLE001 -- no repository to look in
            return []
        ops = self.scheduler.ops
        try:
            branches = list(ops.claim_branches(repo))
        except Exception:  # noqa: BLE001 -- git can't list them
            log.warning("orchestrator: can't list the claim branches in %s", repo, exc_info=True)
            return []
        key = self._repo_key(repo)
        runs: dict[str, Any] = {}  # run id -> its ledger record when it is this repo's, else None
        roots: dict[str, Any] = {}  # run id -> its worktree root
        paths: dict | None = None

        def path_of(run_id: str, worker_id: str, branch: str):
            # Review nit N6: one `git worktree list` per call, read when the first path is needed
            nonlocal paths
            paths_of = getattr(ops, "worktree_paths", None)
            if paths_of is None:  # an ops without it (a test double): one lookup per branch
                try:
                    return ops.worktree_path_for(run_id, worker_id, repo=repo)
                except Exception:  # noqa: BLE001 -- its worktree is gone or git can't say
                    return None
            if paths is None:
                try:
                    paths = dict(paths_of(repo))
                except Exception:  # noqa: BLE001 -- git can't say: no path for any of them
                    paths = {}
            return paths.get(branch)

        entries = []
        for branch in branches:
            parsed = worktree.parse_claim_branch(branch)
            run = worker = None
            if parsed is not None:
                run_id, worker_id = parsed
                if run_id not in runs:
                    try:
                        found = ledger.get_run(run_id, runs_root=self.runs_root)
                    except ledger.LedgerError:
                        found = None
                    if found is not None and (not found.repo or self._repo_key(found.repo) != key):
                        found = None  # another repo's run: discarding would act on the wrong repo
                    runs[run_id] = found
                run = runs[run_id]
                if run is not None:
                    try:
                        worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
                    except ledger.LedgerError:
                        worker = None
            else:
                run_id = worker_id = None
            terminal = worker is not None and worker.state in TERMINAL_WORKER_STATES
            if worker is not None and not terminal and run.status == RunStatus.ACTIVE:
                continue  # a live worker's claim: its card shows it, and it is nobody's to discard
            path = path_of(run_id, worker_id, branch) if parsed is not None else None
            if worker is None:
                entries.append({
                    "run_id": run_id, "worker_id": worker_id, "name": None, "state": "unknown",
                    "run_status": None, "branch": branch, "path": str(path) if path is not None else None,
                    "path_exists": bool(path is not None and Path(path).is_dir()), "commits": None,
                    "known": False, "discardable": False,
                })
                continue
            if path is None:
                if run_id not in roots:
                    roots[run_id] = self._worktree_root(run)
                root = roots[run_id]
                if root is not None:
                    path = worktree.claim_dir(root, run_id, worker_id)
            commits = None
            if run.base_branch:
                try:
                    commits = int(ops.commits_ahead(repo, run.base_branch, branch))
                except Exception:  # noqa: BLE001
                    log.warning("orchestrator: can't count %s's commits", branch, exc_info=True)
            entries.append({
                "run_id": run_id, "worker_id": worker_id, "name": worker.name, "state": worker.state.value,
                "run_status": run.status.value, "branch": branch,
                "path": str(path) if path is not None else None,
                "path_exists": bool(path is not None and Path(path).is_dir()), "commits": commits,
                "known": True, "discardable": terminal,
            })
        return entries

    def discard_kept_work(self, run_id: str, worker_id: str) -> dict:
        """Issue 11 (decision 16): discards a terminal worker's kept claim -- `abandon(...,
        force=True)` under the repo's git lock: its worktree folder and its branch
        `claim/<run>/<wid>`, nothing else -- and records an event. Refused for a worker that isn't
        stopped, failed or closed, or while a close (or a disposal) is in flight for it. Returns
        `{"discarded": worker_id, "branch"}` or `{"refused": reason}`."""
        refused = self._user_gate()
        if refused is not None:
            return refused
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if worker.state not in TERMINAL_WORKER_STATES:
            return {"refused": f"{worker_id} is {worker.state.value}; only a stopped, failed or closed worker's work can be discarded"}
        if self.scheduler.close_in_flight(run_id, worker_id):
            return {"refused": f"{worker_id}'s close or cleanup is still running; try again when it is done"}
        if not run.repo:
            return {"refused": f"run {run_id} has no repository recorded"}
        branch = worktree.branch_name(run_id, worker_id)
        try:
            with worktree.repo_lock(run.repo):
                self.scheduler.ops.abandon(
                    run_id, worker_id, repo=run.repo, force=True, worktree_root=self._worktree_root(run),
                )
        except Exception as e:  # noqa: BLE001 -- WorktreeError (not claimed, a folder in use) and kin
            self._event(run_id, "error", f"{worker_id}: discarding kept work {branch} failed: {e}", worker_id=worker_id)
            return {"refused": f"{branch} couldn't be discarded: {e}"}
        self._event(run_id, "status", f"{worker_id}: kept work {branch} discarded (user)", worker_id=worker_id)
        return {"discarded": worker_id, "branch": branch}

    def approve_protected_close(self, run_id: str, approval_id: str) -> dict:
        """Q10 (decision 18): the user approves a close whose diff touches protected paths. The
        approval must have been filed by this process's scheduler (a ledger row alone approves
        nothing: one from before a restart was expired by resume), be WAITING, and its worker must
        still be WORKING, with no close in flight for it (O7 review S4: checked before anything is
        resolved). It is resolved APPROVED, then `retry_close(..., allow_protected=True,
        approved_tip=<the tip the card listed>)` re-drives the close: protected paths merge only
        while the claim is still at that tip (O7 review B1); a branch that moved waits for the user
        again, with a fresh approval. Returns `{"approved": approval_id, "worker_id", "close":
        <retry_close's result>}` or `{"refused": reason}`."""
        found = self._protected_approval(run_id, approval_id)
        if "refused" in found:
            return found
        worker_id = found["worker_id"]
        if self.scheduler.close_in_flight(run_id, worker_id):
            return {"refused": f"A close is running for {worker_id}; approve again when it has finished."}
        try:
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if worker.state != WorkerState.WORKING:
            return {"refused": f"{worker_id} is {worker.state.value}, not working; its close can't be approved now"}
        try:
            ledger.resolve_approval(run_id, approval_id, ApprovalStatus.APPROVED, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        self._forget_approval(run_id, approval_id)
        self._event(run_id, "approval", f"approval {approval_id} approved by the user: {worker_id}'s close is re-driven",
                    worker_id=worker_id)
        tip = found["tip_sha"]
        close = self._user_call(
            "retry_close",
            lambda: self.scheduler.retry_close(run_id, worker_id, allow_protected=True, approved_tip=tip),
        )
        return {"approved": approval_id, "worker_id": worker_id, "close": close}

    def decline_protected_close(self, run_id: str, approval_id: str) -> dict:
        """Q10 (decision 18): the user declines a protected close. The approval (filed by this
        process, WAITING) is resolved DENIED, and the orchestrator gets mail from `system`: "The
        user declined the change to <files>. Redirect <worker> or stop it." Returns `{"declined":
        approval_id, "worker_id", "mailed": bool}` or `{"refused": reason}`."""
        found = self._protected_approval(run_id, approval_id)
        if "refused" in found:
            return found
        worker_id = found["worker_id"]
        try:
            approval = ledger.resolve_approval(run_id, approval_id, ApprovalStatus.DENIED, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        self._forget_approval(run_id, approval_id)
        files = ", ".join(f.strip() for f in approval.description.splitlines() if f.strip()) or "protected paths"
        text = f"The user declined the change to {files}. Redirect {worker_id} or stop it."
        self._event(run_id, "approval", f"approval {approval_id} declined by the user ({worker_id})", worker_id=worker_id)
        mailed = False
        try:
            mail = ledger.file_mail(run_id, ledger.SYSTEM_SENDER, ORCHESTRATOR, "notice", text, runs_root=self.runs_root)
            mailed = not isinstance(mail, ledger.MailRefusal)
            if not mailed:
                self._event(run_id, "status", f"the decline's notice to the orchestrator was refused ({mail.reason}): {text}")
        except ledger.LedgerError as e:
            self._event(run_id, "status", f"the decline's notice to the orchestrator wasn't filed ({e}): {text}")
        if mailed:
            try:
                self.scheduler.deliver(run_id, ORCHESTRATOR)
            except Exception:  # noqa: BLE001 -- it waits unread; the next delivery carries it
                log.exception("orchestrator: delivering the decline to %s's orchestrator raised", run_id)
        return {"declined": approval_id, "worker_id": worker_id, "mailed": mailed}

    def _on_approval_filed(
        self, run_id: str, approval_id: str, worker_id: str, tip_sha: str | None = None, files=(),
    ) -> None:
        """The scheduler's approval listener: remembers a protected close's approval, with the tip
        and files it listed (in memory)."""
        with self._lock:
            self._protected_approvals[(run_id, approval_id)] = {
                "worker_id": worker_id, "tip_sha": tip_sha, "files": list(files or ()),
            }

    def _protected_approval(self, run_id: str, approval_id: str) -> dict:
        """`{"worker_id", "tip_sha", "files"}` for an approval this process filed that is still
        WAITING, else `{"refused": reason}` (the startup gate first)."""
        refused = self._user_gate()
        if refused is not None:
            return refused
        with self._lock:
            filed = self._protected_approvals.get((run_id, approval_id))
        if filed is None:
            return {"refused": f"approval {approval_id} of run {run_id} wasn't filed by this app session, so it can't be decided here"}
        try:
            approval = ledger.get_approval(run_id, approval_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if approval.status != ApprovalStatus.WAITING:
            self._forget_approval(run_id, approval_id)
            return {"refused": f"approval {approval_id} is already {approval.status.value}"}
        return dict(filed)

    def _forget_approval(self, run_id: str, approval_id: str) -> None:
        with self._lock:
            self._protected_approvals.pop((run_id, approval_id), None)

    def _user_gate(self) -> dict | None:
        """None when a user control may run now; else its refusal (shut down, or startup hasn't
        finished within `startup_wait_sec`)."""
        if not self._is_accepting():
            return {"refused": "orchestration is shut down"}
        return self._wait_ready()

    def _user_call(self, what: str, fn: Callable[[], Any]) -> dict:
        """Runs a scheduler call for a user control behind `_user_gate`: its dict, or a refusal
        for anything it raised (never into the UI)."""
        refused = self._user_gate()
        if refused is not None:
            return refused
        try:
            result = fn()
        except Exception as e:  # noqa: BLE001 -- SchedulerError and anything unexpected
            log.exception("orchestrator: %s raised", what)
            return {"refused": f"{what} failed: {e}"}
        return result if isinstance(result, dict) else {"refused": f"{what} returned {result!r}"}

    def _start_orchestrator(self, run_id: str, make_brief: Callable[[AgentRoots], str]) -> dict:
        if not self._is_accepting():
            return {"refused": "orchestration is shut down"}
        with self._attach_lock:
            if self._attached(run_id):
                return {"refused": f"run {run_id}'s orchestrator is already attached"}
            try:
                run = ledger.get_run(run_id, runs_root=self.runs_root)
            except ledger.LedgerError as e:
                return {"refused": str(e)}
            if run.legacy or run.status != RunStatus.ACTIVE:
                return {"refused": f"run {run_id} is {run.status.value}; it has no orchestrator"}
            if not run.repo:
                return {"refused": f"run {run_id} has no repository recorded; it has no orchestrator"}
            if self._is_trusted is not None and not self._is_trusted(run.repo):
                return {"refused": UNTRUSTED_TARGET.format(repo=run.repo)}
            engine = run.engine if run.engine in ORCHESTRATOR_ENGINES else self.config.orchestrator_engine
            worktree_root = self._worktree_root(run)
            try:
                seed_workspace(run_id, runs_root=self.runs_root)
                with self._folder_lock(run_id):
                    profile = prepare_orchestrator_profile(
                        run, engine, engine_config=self.engine_config, runs_root=self.runs_root,
                        worktree_root=worktree_root, list_chores=self._list_chores,
                    )
                brief = make_brief(profile.roots)
            except Exception as e:  # noqa: BLE001 -- the workspace or the profile can't be written
                return self._start_failed(run_id, f"its workspace or profile couldn't be written ({type(e).__name__}: {e})")
            try:
                token = self.scheduler.issue_orchestrator_token(run_id)
            except Exception as e:  # noqa: BLE001 -- SchedulerError: shut down, legacy run, run ended
                return self._start_failed(run_id, f"no token could be issued ({e})")
            hosted = _Hosted(run_id=run_id, engine=engine)
            adapter = _HostEvents(self, hosted, brief)
            hosted.adapter = adapter
            spec = OrchestratorSpec(
                run=run, engine=engine, runs_root=self.runs_root, worktree_root=worktree_root,
                agent_token=token, list_chores=self._list_chores,
            )
            try:
                port = self._make_session(spec, adapter)
            except Exception as e:  # noqa: BLE001
                self.scheduler.tokens.revoke(run_id, ORCHESTRATOR, token=token)
                return self._start_failed(run_id, f"its session couldn't be built ({type(e).__name__}: {_scrub(e, token)})")
            hosted.port = port
            try:
                adapter.target = self.scheduler.attach_orchestrator(run_id, port)
            except Exception as e:  # noqa: BLE001 -- SchedulerError: shut down, unknown run, run ended
                self.scheduler.tokens.revoke(run_id, ORCHESTRATOR, token=token)
                return self._start_failed(run_id, f"it couldn't be attached ({_scrub(e, token)})")
            # Fix step F (S1): registered, then the run re-read under the host lock. A run that
            # left ACTIVE while this start was in flight (its listener fired before the session
            # was registered, so it found nothing to stop) retires the session here.
            with self._lock:
                self._sessions[run_id] = hosted
                ended = self._run_ended_locked(run_id)
            if ended:
                self._retire(hosted)
                return {"refused": f"run {run_id} ended while its orchestrator was starting"}
            try:
                port.start()
            except Exception as e:  # noqa: BLE001 -- a start error, a failed hook check, a missing CLI
                with self._lock:
                    retired = hosted.retired
                    hosted.retired = True
                    if self._sessions.get(run_id) is hosted:
                        del self._sessions[run_id]
                if not self.scheduler.detach_orchestrator(run_id, port):
                    self.scheduler.tokens.revoke(run_id, ORCHESTRATOR, token=token)
                if retired or self._run_ended(run_id):
                    return {"refused": f"run {run_id} ended while its orchestrator was starting"}
                return self._start_failed(run_id, f"its session didn't start: {_scrub(e, token)}")
            with self._lock:
                retired = hosted.retired
            if retired:
                # The run ended between the registration and the start: the listener's stop may
                # have come before the start, so the session is stopped again (idempotent).
                try:
                    port.stop()
                except Exception:  # noqa: BLE001
                    log.exception("orchestrator: stopping %s's session raised", run_id)
                return {"refused": f"run {run_id} ended while its orchestrator was starting"}
        self._event(run_id, "status", f"the orchestrator's session was started ({engine})")
        return {"started": run_id, "engine": engine}

    def _run_ended_locked(self, run_id: str) -> bool:
        """Under `self._lock`: the run has left ACTIVE (its listener fired, or the ledger says so)."""
        if run_id in self._ended_runs:
            return True
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return False
        return run.status != RunStatus.ACTIVE

    def _run_ended(self, run_id: str) -> bool:
        with self._lock:
            return self._run_ended_locked(run_id)

    def _make_session(self, spec: OrchestratorSpec, events: WorkerEvents) -> WorkerPort:
        if self._session_factory is not None:
            return self._session_factory(spec, events)
        from src.orchestration.orchestrator_session import OrchestratorSession  # PyQt6: only here

        return OrchestratorSession(spec, events, config=self.config, engine_config=self.engine_config)

    def _start_failed(self, run_id: str, why: str) -> dict:
        if self._run_ended(run_id):
            # Fix step F (S1): the start failed because the run ended meanwhile: not the user's
            # problem, so no urgent notify.
            self._event(run_id, "status", f"the orchestrator wasn't started: run {run_id} ended meanwhile ({why})")
            return {"refused": f"run {run_id} ended while its orchestrator was starting"}
        text = f"The orchestrator of run {run_id} couldn't be started: {why}"
        self._event(run_id, "error", text)
        self._notify(run_id, text + " It can be restarted once that is fixed.", urgency="urgent")
        return {"refused": text}

    def _attached(self, run_id: str) -> bool:
        with self._lock:
            if run_id in self._sessions:
                return True
        try:
            return bool(self.scheduler.orchestrator_queue(run_id).get("attached"))
        except Exception:  # noqa: BLE001
            return False

    # ---- the run leaving ACTIVE, crashes, chores ----------------------------------------------

    def _on_run_left_active(self, run_id: str, status: str) -> None:
        """The scheduler's run listener: the run's orchestrator stops once its current turn ends
        (at once if idle), is detached and its token revoked. No session: any token revoked, and
        the run is remembered as ended, so a start in flight retires its session once registered
        (fix step F, S1)."""
        with self._lock:
            self._ended_runs.add(run_id)
            hosted = self._sessions.get(run_id)
            if hosted is not None:
                hosted.ending = True
        if hosted is None:
            self.scheduler.tokens.revoke(run_id, ORCHESTRATOR)
            return
        try:
            busy = bool(hosted.port.is_busy())
        except Exception:  # noqa: BLE001 -- can't tell: wait for the turn's end, or its exit
            busy = True
        if not busy:
            self._retire(hosted)

    def _retire_later(self, hosted: _Hosted) -> None:
        # Called from the session's reader thread (its turn just ended): the stop runs elsewhere.
        threading.Thread(target=self._retire, args=(hosted,), daemon=True,
                         name=f"retire-{hosted.run_id}").start()

    def _retire(self, hosted: _Hosted) -> None:
        """Stops the session (an explicit stop: no event follows), detaches it (its token revoked,
        its PID cleared) and forgets it. Once."""
        with self._lock:
            if hosted.retired:
                return
            hosted.retired = True
            if self._sessions.get(hosted.run_id) is hosted:
                del self._sessions[hosted.run_id]
        try:
            hosted.port.stop()
        except Exception:  # noqa: BLE001
            log.exception("orchestrator: stopping %s's session raised", hosted.run_id)
        if not self.scheduler.detach_orchestrator(hosted.run_id, hosted.port):
            self.scheduler.tokens.revoke(hosted.run_id, ORCHESTRATOR)
        self._event(hosted.run_id, "status", "the orchestrator's session was stopped: the run has ended")

    def _forget(self, hosted: _Hosted) -> None:
        """The session's process is gone (a crash): the scheduler is told by the forwarded exit
        (urgent notify, token revoked); the host forgets it, so it can be restarted."""
        with self._lock:
            if self._sessions.get(hosted.run_id) is hosted:
                del self._sessions[hosted.run_id]

    def _on_chores_changed(self, run_id: str, chore_id: str, change: str) -> None:
        """The scheduler's chore listener: the running orchestrator's roots file (and on AGY its
        grants) follow the run's open chores."""
        with self._lock:
            hosted = self._sessions.get(run_id)
        if hosted is None or hosted.retired:
            return
        failures: list[Exception] = []

        def list_chores(rid, *, repo):
            # orchestrator_roots treats a failed listing as "no chores"; the host also records it
            # and writes the fail-closed folders (fix step F, N2).
            try:
                return self._list_chores(rid, repo=repo)
            except Exception as e:  # noqa: BLE001
                failures.append(e)
                raise

        # Fix step F (N1): listing the chores and writing the folders is one step per run, so an
        # older listing is never written over a newer one by a concurrent listener.
        with self._folder_lock(run_id):
            run = None
            try:
                run = ledger.get_run(run_id, runs_root=self.runs_root)
                refresh_orchestrator_folders(
                    run, hosted.engine, engine_config=self.engine_config, runs_root=self.runs_root,
                    worktree_root=self._worktree_root(run), list_chores=list_chores,
                )
                if not failures:
                    return
                error: Exception = failures[0]
            except Exception as e:  # noqa: BLE001 -- the folders fail closed below
                error = e
            self._fail_closed(run_id, run, hosted.engine, f"after chore {chore_id} {change}", error)

    def _fail_closed(self, run_id: str, run, engine: str, when: str, error: Exception) -> None:
        """Fix step F (N2): a refresh that failed leaves the orchestrator only its workspace to
        write (the roots file, or on AGY the grants), never the old chores; logged and recorded.
        Called under the run's folder lock."""
        log.warning("orchestrator: %s's folders couldn't be refreshed %s (%s); only its workspace stays writable",
                    run_id, when, error)
        try:
            roots = fail_closed_roots(
                run_id, run, runs_root=self.runs_root,
                worktree_root=self._worktree_root(run) if run is not None else None, engine_config=self.engine_config,
            )
            write_orchestrator_folders(run_id, engine, roots, engine_config=self.engine_config)
            written = "only its workspace stays writable until its chores change again"
        except Exception as e:  # noqa: BLE001 -- nothing more can be written
            log.exception("orchestrator: %s's fail-closed folders couldn't be written", run_id)
            written = f"and its fail-closed folders couldn't be written either ({type(e).__name__}: {e})"
        self._event(run_id, "error", f"the orchestrator's folders couldn't be refreshed {when}: {error}; {written}")

    def _folder_lock(self, run_id: str) -> threading.Lock:
        with self._lock:
            lock = self._folder_locks.get(run_id)
            if lock is None:
                lock = self._folder_locks[run_id] = threading.Lock()
            return lock

    # ---- startup and shutdown -------------------------------------------------------------------

    def startup(self) -> dict:
        """Once, on a background thread (decision 11): `scheduler.resume()`; then each resumed run
        that is ACTIVE, has a repo and is within its wall-clock deadline gets its orchestrator
        with the resume brief. An ACTIVE run past its deadline or with no repo gets no session,
        only one `attention` notify saying why. Returns `{"started": [...], "skipped": {run_id:
        why}, "failed": {run_id: reason}}` (with `"error"` when resume itself failed: then no
        orchestrator is started)."""
        with self._lock:
            if self._started_up:
                return {"refused": "startup already ran"}
            self._started_up = True
            # Fix step F (S2): from here until resume() has returned, the entries wait (a host
            # built `ready` is gated too once it runs startup).
            self._resumed.clear()
        report: dict = {"started": [], "skipped": {}, "failed": {}}
        try:
            if not self._is_accepting():
                report["refused"] = "orchestration is shut down"
                return report
            try:
                resumed = self.scheduler.resume(may_work_in=self._is_trusted)
            except Exception as e:  # noqa: BLE001 -- SchedulerError (shut down, ledger unreadable) and kin
                log.exception("orchestrator: resume failed at startup")
                report["error"] = f"resume failed: {e}"
                return report
        finally:
            # Also when resume failed: the app is never stuck refusing every hand-off.
            self._resumed.set()
        for run_id, entry in (resumed.get("runs") or {}).items():
            if not self._is_accepting():
                break
            try:
                run = ledger.get_run(run_id, runs_root=self.runs_root)
            except ledger.LedgerError:
                continue
            if run.legacy or run.status != RunStatus.ACTIVE:
                continue
            why = self._stale(run)
            if why is not None:
                report["skipped"][run_id] = why
                self._notify(run_id, why, urgency="attention")
                continue
            if self._is_trusted is not None and not self._is_trusted(run.repo):
                why = (
                    f"Run {run.run_id} is in {run.repo}, which isn't trusted any more, so it was left as it is. "
                    "Trust the folder again, then restart its orchestrator; or stop the run."
                )
                report["skipped"][run_id] = why
                self._notify(run_id, why, urgency="attention")
                continue
            text = entry.get("orchestrator_brief") or ""
            result = self._start_orchestrator(
                run_id,
                lambda roots, run=run, text=text: render_orchestrator_brief(
                    run, engine=run.engine or self.config.orchestrator_engine, resume_summary=text or "(no summary)",
                    roots=roots, runs_root=self.runs_root, worktree_root=self._worktree_root(run), config=self.config,
                ),
            )
            if "started" in result or self._attached(run_id):  # a hand-off may have restarted it first
                report["started"].append(run_id)
            else:
                report["failed"][run_id] = result.get("refused")
        return report

    def _stale(self, run) -> str | None:
        """Why an ACTIVE run gets no orchestrator at startup (Q12: no usage on stale runs), or
        None."""
        if not run.repo:
            return (
                f"Run {run.run_id} has no repository recorded (it was started before runs had one), so "
                "no orchestrator session was started for it. Stop it, or start a new run for its goal."
            )
        deadline = ledger.run_deadline(run, self.config.run_wall_clock_sec)
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            return (
                f"Run {run.run_id} is past its wall-clock limit ({deadline.isoformat()}), so no "
                "orchestrator session was started for it, to spend no usage on it. Extend the run and "
                "restart its orchestrator, or stop the run."
            )
        return None

    def shutdown(self) -> None:
        """Stop taking handoffs -> `ToolService.shutdown()` -> stop every orchestrator session (an
        explicit stop: no events) -> `Scheduler.shutdown()`. Idempotent."""
        with self._lock:
            if self._shut_down:
                return
            self._shut_down = True
            self._accepting = False
            hosted = list(self._sessions.values())
            self._sessions.clear()
            for h in hosted:
                h.retired = True
        if self.tools is not None:
            try:
                self.tools.shutdown()
            except Exception:  # noqa: BLE001
                log.exception("orchestrator: the tool service's shutdown raised")
        for h in hosted:
            try:
                h.port.stop()
            except Exception:  # noqa: BLE001
                log.exception("orchestrator: stopping %s's session raised", h.run_id)
        self.scheduler.shutdown()

    # ---- helpers ----------------------------------------------------------------------------

    def _is_accepting(self) -> bool:
        with self._lock:
            return self._accepting

    def _resolve_repo(self, repo) -> str:
        if repo is None:
            repo = self.config.target_repo
        if repo is None:
            repo = self._cwd_repo()
        if repo is None or not str(repo).strip():
            raise ValueError("no repository given, none configured, and none found at the working directory")
        return _abs(repo)

    def _repo_key(self, repo) -> str:
        key_of = getattr(getattr(self.scheduler, "ops", None), "repo_key", None)
        if key_of is not None:
            try:
                return str(key_of(str(repo)))
            except Exception:  # noqa: BLE001 -- not a repository: its own path
                pass
        return _fold(str(repo))

    def live_run_id(self, repo: str) -> str | None:
        """The live run ID in repo, or None."""
        live, _ = self._live_run_in(repo)
        return live.run_id if live is not None else None

    def active_run_ids(self, repo: str) -> list[str]:
        """Every ACTIVE, non-legacy run whose repo matches, within deadline or not, oldest first."""
        key = self._repo_key(repo)
        try:
            runs = ledger.list_runs(runs_root=self.runs_root)
        except Exception:
            return []
        matching = []
        for run in runs:
            if run.status == RunStatus.ACTIVE and not run.legacy and run.repo and self._repo_key(run.repo) == key:
                matching.append(run.run_id)
        return matching

    def _live_run_in(self, repo):
        """`(live, stale)` for the repo (fix step F, S3): `live` is its ACTIVE run within its
        wall-clock deadline, or None; `stale`, when there is no live one, an ACTIVE run of the
        repo past its deadline (not live: a new run starts, and names it), or None."""
        key = self._repo_key(repo)
        try:
            runs = ledger.list_runs(runs_root=self.runs_root)
        except ledger.LedgerError:
            return None, None
        stale = None
        for run in runs:
            if run.status == RunStatus.ACTIVE and not run.legacy and run.repo and self._repo_key(run.repo) == key:
                if not self._past_deadline(run):
                    return run, None
                if stale is None:
                    stale = run
        return None, stale

    def _past_deadline(self, run) -> bool:
        deadline = ledger.run_deadline(run, self.config.run_wall_clock_sec)
        return deadline is not None and datetime.now(timezone.utc) >= deadline

    def _orchestrator_attached(self, run_id: str) -> bool:
        """The scheduler's word on whether an orchestrator is attached to the run."""
        try:
            return bool(self.scheduler.orchestrator_queue(run_id).get("attached"))
        except Exception:  # noqa: BLE001
            return False

    def _worktree_root(self, run):
        try:
            return self.scheduler.worktree_root_for(run)
        except Exception:  # noqa: BLE001 -- git can't say: the orchestrator gets no chore folder
            return None

    def _copy_attachments(self, run_id: str, attachments) -> tuple[list[str], list[str]]:
        """Decision 13: copies each attachment into `runs/<run>/attachments/<n>-<name>` (never
        moving or deleting the source). Returns `(copies, missing)`: the copies' paths, and the
        sources that couldn't be read."""
        copies, missing = [], []
        if not attachments:
            return copies, missing
        folder = attachments_dir(run_id, runs_root=self.runs_root)
        with self._lock:
            try:
                folder.mkdir(parents=True, exist_ok=True)
                n = len([p for p in folder.iterdir()])
            except OSError as e:
                log.warning("orchestrator: %s's attachments folder can't be used: %s", run_id, e)
                return copies, [str(a) for a in attachments]
            for source in attachments:
                source = os.fspath(source)
                if not os.path.isfile(source):
                    missing.append(source)
                    continue
                n += 1
                target = folder / f"{n}-{_copy_name(source)}"
                try:
                    shutil.copy2(source, target)
                except OSError as e:
                    log.warning("orchestrator: attachment %s wasn't copied: %s", source, e)
                    missing.append(source)
                    continue
                copies.append(str(target))
        if missing:
            self._event(run_id, "status", f"{len(missing)} attachment(s) couldn't be copied: {', '.join(missing)}")
        return copies, missing

    def _event(self, run_id: str, category: str, text: str, *, worker_id: str | None = None) -> None:
        try:
            ledger.append_event(run_id, category, text, worker_id=worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            log.warning("orchestrator: event for %s not recorded: %s", run_id, e)

    def _notify(self, run_id: str, text: str, *, urgency: str = "info") -> None:
        try:
            ledger.notify(run_id, text, urgency=urgency, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            log.warning("orchestrator: notify for %s failed: %s", run_id, e)


def _scrub(error: Exception, token: str | None) -> str:
    """An exception's text with the token (should it ever appear in it) blanked out."""
    text = str(error)
    if token:
        text = text.replace(token, "[token]")
    return text
