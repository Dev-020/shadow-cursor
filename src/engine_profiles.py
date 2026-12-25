"""
Per-engine CLI profiles owned by Shadow Cursor (#017, internal notes).

Each prompt-bar engine runs against its own home/config folder under
%LOCALAPPDATA%\\ShadowCursor\\engines, so nothing from the user's own agy or Claude Code
setup (permission grants, MCP servers, hooks, CLAUDE.md, plugins) reaches it. Modelled on
an earlier bot project, where every engine container has its own home volume and
bridge/install-agy-config.js rewrites agy's config on every boot.

Probed behaviour this relies on (internal notes):
  - agy takes its home from USERPROFILE. Its login lives in Windows Credential Manager,
    so an isolated home needs no new sign-in.
  - agy allows file access under whatever TEMP/TMP point to, whatever the file access
    policy, so those move into the profile too.
  - Everything else, including agy's own working folder, needs a grant, so the profile
    grants exactly one: reading the screenshot folder.
  - Claude Code drops the user's CLAUDE.md and plugins only under its own
    CLAUDE_CONFIG_DIR, which needs a one-time login:
        python -m src.engine_profiles login claude
  - #038 O6 (decision 1): every Claude orchestration session (the orchestrator and every Claude
    worker) runs on one shared login, `engines/agents/claude`, signed in once with:
        python -m src.engine_profiles login agents
"""

import json
import re
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any, Dict, Iterable, Mapping, Optional

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG, EngineConfig, ollama_api_key
from src.launcher import helper_python  # also passed to hook_command: the hook script itself imports no `src` (a test pins that)

CLAUDE_LOGIN_COMMAND = "python -m src.engine_profiles login claude"
# #038 O6 (decision 1): the shared login of the Claude orchestration sessions.
AGENTS_LOGIN_COMMAND = "python -m src.engine_profiles login agents"
PI_LOGIN_COMMAND = "python -m src.engine_profiles login pi"

# The default already denied files outside the workspace in the probes; this pins it in case the
# default changes. agy accepted the value, but it does not confine a session in Auto mode (#171, note 33).
AGY_FILE_ACCESS_POLICY = "AGENT_SETTING_POLICY_DENY"


def log(msg: str):
    print(f"[Shadow Cursor] {msg}", flush=True)


# ---- JSON helpers --------------------------------------------------------

def read_json(path: str) -> Dict[str, Any]:
    """A missing, empty or unreadable file counts as {}: the profile is rewritten, never trusted."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        log(f"profile: replacing unreadable {path}: {e}")
        return {}
    if not isinstance(data, dict):
        log(f"profile: replacing {path}: expected a JSON object")
        return {}
    return data


def write_json(path: str, data: Dict[str, Any]):
    """Writes `data` to `path` atomically: a temp file in the same folder, then `os.replace`.
    Each call gets its own temp file (`tempfile.mkstemp`), so concurrent writers of one path never
    share one (#038 O6 fix step F, N1): the last replace wins, whole."""
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _deep_merge(base: Dict[str, Any], update: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def merge_json(path: str, update: Dict[str, Any], remove: Iterable[str] = ()) -> Dict[str, Any]:
    """
    Sets the keys Shadow Cursor controls and keeps everything the CLI added itself.
    `remove` takes dotted key paths and runs before the merge, so a dict can be replaced
    wholesale by removing it first.
    """
    data = read_json(path)
    for dotted in remove:
        parent = data
        *parents, leaf = dotted.split(".")
        for key in parents:
            parent = parent.get(key) if isinstance(parent, dict) else None
        if isinstance(parent, dict):
            parent.pop(leaf, None)
    _deep_merge(data, update)
    write_json(path, data)
    return data


# ---- profiles ------------------------------------------------------------

def agy_screenshot_grant(config: EngineConfig = ENGINE_CONFIG) -> str:
    return f"read_file({os.path.abspath(config.workspace_dir).replace(os.sep, '/')})"


def _write_agy_home(
    config: EngineConfig,
    home: str,
    *,
    settings_update: Dict[str, Any],
    settings_remove: Iterable[str] = (),
    mcp_servers: Dict[str, Any],
) -> Dict[str, str]:
    """Creates AGY's profile folders, merges config/settings/mcp files, removes stale hooks,
    and returns the environment overrides the AGY process runs with."""
    gemini = os.path.join(home, ".gemini")
    temp = os.path.join(home, "tmp")
    for folder in (os.path.join(gemini, "config"), os.path.join(gemini, "antigravity-cli"), temp):
        os.makedirs(folder, exist_ok=True)

    merge_json(
        os.path.join(gemini, "config", "config.json"),
        {"userSettings": {
            "useAiCredits": bool(config.agy_use_ai_credits),
            "nonWorkspaceFileAccessPolicy": AGY_FILE_ACCESS_POLICY,
        }},
        remove=["userSettings.globalPermissionGrants"],
    )
    # Since agy 1.5.7, omitting agentMode starts headless sessions in Auto mode, which reads and
    # writes outside granted folders and runs sandboxed commands without asking (#171, note 33).
    # "" keeps the old Default mode. Do not set toolPermission="strict" (refuses granted reads).
    merged_settings = dict(settings_update)
    merged_settings["agentMode"] = ""
    merge_json(
        os.path.join(gemini, "antigravity-cli", "settings.json"),
        merged_settings,
        remove=settings_remove,
    )
    merge_json(
        os.path.join(gemini, "config", "mcp_config.json"),
        {"mcpServers": mcp_servers},
        remove=["mcpServers"],
    )
    hooks = os.path.join(gemini, "config", "hooks.json")
    if os.path.exists(hooks):
        os.remove(hooks)

    return {"USERPROFILE": home, "HOME": home, "TEMP": temp, "TMP": temp}


def prepare_agy_profile(config: EngineConfig = ENGINE_CONFIG) -> Dict[str, str]:
    """Rewrites agy's profile and returns the environment overrides the agy process runs with."""
    # The only grant: reading the screenshot folder. agy's working folder is NOT readable by default
    # (the earlier probes only passed because their folder sat under TEMP; live gate, note 15).
    # Grants are bare directory paths with forward slashes, recursive; globs silently grant nothing.
    return _write_agy_home(
        config,
        config.agy_profile_dir,
        settings_update={"permissions": {"allow": [agy_screenshot_grant(config)]}},
        mcp_servers={},
    )


def prepare_claude_profile(config: EngineConfig = ENGINE_CONFIG) -> Dict[str, str]:
    """
    Claude needs no settings written: the session's flags remove tools, MCP servers, skills and
    the plugins the login syncs into the profile.

    A separate config dir does not stop CLAUDE.md loading: Claude also reads `.claude/CLAUDE.md`
    from every parent of its working folder, and %LOCALAPPDATA% sits under the user's home, so
    C:/Users/<user>/.claude/CLAUDE.md still loaded after login. CLAUDE_CODE_DISABLE_CLAUDE_MDS
    turns all of them off (live check, note 15).
    """
    os.makedirs(config.claude_profile_dir, exist_ok=True)
    return {"CLAUDE_CONFIG_DIR": config.claude_profile_dir, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}

def prepare_hermes_profile(config: EngineConfig = ENGINE_CONFIG) -> Dict[str, str]:
    """
    Ensures Hermes profile and workspace directories exist.
    Hermes loads its credentials, configured providers, and default persona
    from the user's default configuration, while executing inside its isolated
    workspace directory (%LOCALAPPDATA%\\ShadowCursor\\hermes).
    """
    home = os.path.join(config.profiles_dir, "hermes")
    os.makedirs(home, exist_ok=True)
    os.makedirs(config.hermes_workspace_dir, exist_ok=True)
    return {}


def _build_pi_models_config(config: EngineConfig, active_models: Iterable[str]) -> Dict[str, Any]:
    ollama_base = (config.pi_ollama_endpoint or "http://127.0.0.1:11434").rstrip("/")
    if not ollama_base.endswith("/v1"):
        ollama_base += "/v1"
    api_key = ollama_api_key(config)

    candidates = list(active_models)
    for default_cand in ("gemma4:31b", "nemotron-3-ultra"):
        if default_cand not in candidates:
            candidates.append(default_cand)

    seen_ids = set()
    ollama_models = []
    vision_models = getattr(config, "pi_vision_models", ("gemma4:31b",))
    for mid in candidates:
        if not mid or mid in seen_ids:
            continue
        seen_ids.add(mid)
        entry: Dict[str, Any] = {"id": mid}
        entry["input"] = ["text", "image"] if mid in vision_models else ["text"]
        entry["compat"] = {"supportsDeveloperRole": False}
        if "gemma4" in mid:
            entry["reasoning"] = True
        elif "nemotron" in mid:
            entry["reasoning"] = False
        ollama_models.append(entry)

    providers: Dict[str, Any] = {
        "ollama": {
            "baseUrl": ollama_base,
            "api": "openai-completions",
            "apiKey": api_key,
            "models": ollama_models,
        }
    }
    return {"providers": providers}


def prepare_pi_profile(config: EngineConfig = ENGINE_CONFIG) -> Dict[str, str]:
    """Rewrites Pi's profile and returns the environment overrides the Pi process runs with."""
    home = os.path.join(config.profiles_dir, "pi")
    os.makedirs(home, exist_ok=True)
    write_json(os.path.join(home, "models.json"), _build_pi_models_config(config, [config.pi_model]))
    write_json(os.path.join(home, "mcp.json"), {"mcpServers": {}})
    return {"PI_CODING_AGENT_DIR": home}


def is_claude_not_logged_in(text: str) -> bool:
    return (text or "").strip().lower().startswith("not logged in")


# ---- the agents' shared Claude login (#038 O6, decision 1) ------------------------------------
#
# A fresh per-session CLAUDE_CONFIG_DIR is never signed in, so a real Claude worker would fail on
# its first turn. Every Claude orchestration session therefore runs with CLAUDE_CONFIG_DIR set to
# one shared profile, `EngineConfig.agents_claude_profile_dir`, which the user signs in once
# (AGENTS_LOGIN_COMMAND). Several processes sharing one config folder is how Claude normally runs
# in several terminals. Each session's own files (settings.json, mcp.json) stay in its own folder
# and are passed by flag; `--restricted` ignores the shared profile's own settings.json.

AGENTS_NOT_LOGGED_IN_NOTICE = (
    "Claude isn't signed in for Shadow Cursor's agents, so the middle-man and Claude orchestration "
    f"sessions can't work. Run once: {AGENTS_LOGIN_COMMAND}"
)
_AGENTS_LOGIN_NOTICE_SENT = False
_AGENTS_LOGIN_NOTICE_LOCK = threading.Lock()


def claim_agents_login_notice() -> bool:
    """True exactly once per app process: the caller sends the one urgent "not signed in" notify
    (decision 1); every later caller only records its event."""
    global _AGENTS_LOGIN_NOTICE_SENT
    with _AGENTS_LOGIN_NOTICE_LOCK:
        if _AGENTS_LOGIN_NOTICE_SENT:
            return False
        _AGENTS_LOGIN_NOTICE_SENT = True
        return True


def prepare_agents_claude_env(config: EngineConfig = ENGINE_CONFIG) -> Dict[str, str]:
    """The environment of every Claude orchestration session: the shared agents profile as
    CLAUDE_CONFIG_DIR (created if missing, never written to), and CLAUDE.md loading off."""
    os.makedirs(config.agents_claude_profile_dir, exist_ok=True)
    return {"CLAUDE_CONFIG_DIR": config.agents_claude_profile_dir, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}


def sanitize_agent_env(env: Dict[str, str], config: EngineConfig = ENGINE_CONFIG) -> Dict[str, str]:
    """The final environment of an orchestration session (decision 10, F4):
    removes BASH_ENV, ENV, BASH_FUNC_*, and SC_* keys; sets HOME to an app-owned empty
    folder <profiles_dir>/agents/home (created if missing); and names the user's real
    global git config in GIT_CONFIG_GLOBAL if .gitconfig exists in the user's home before
    the override."""
    old_home = env.get("HOME") or env.get("USERPROFILE")
    if old_home:
        if "GIT_CONFIG_GLOBAL" not in env:
            gitconfig = os.path.join(old_home, ".gitconfig")
            if os.path.isfile(gitconfig):
                env["GIT_CONFIG_GLOBAL"] = gitconfig
        if "XDG_CONFIG_HOME" not in env:
            env["XDG_CONFIG_HOME"] = os.path.join(old_home, ".config")

    agents_home = os.path.join(config.profiles_dir, "agents", "home")
    os.makedirs(agents_home, exist_ok=True)
    env["HOME"] = agents_home

    env.pop("BASH_ENV", None)
    env.pop("ENV", None)
    for key in list(env.keys()):
        if key.startswith("BASH_FUNC_") or key.upper().startswith("SC_"):
            del env[key]
    return env


# ---- worker profiles (#038 Phase 3) --------------------------------------
#
# One profile directory per (engine, worker_id): a worker's own files (Claude's settings.json and
# mcp.json, AGY's whole home) never collide with another worker's. Keyed by worker id since #038
# O4a: a worker holds a set of tasks, and one process per worker. Since #038 O6 (decision 1) a
# Claude worker's CLAUDE_CONFIG_DIR is not this folder but the shared agents login
# (prepare_agents_claude_env): a fresh per-worker config folder is never signed in.
#
# Since #038 O5b a worker profile also carries the worker's guardrails, fixed in code the worker
# can't edit (plan §4 Component E, internal notes §2-§4):
#   - Claude: an app-owned settings file (`agent_claude_settings`) that WorkerSession._command()
#     passes with `--settings`, alongside `--restricted` (user, project and local settings
#     ignored), an explicit `--tools` list and `--permission-prompts none`. Its PreToolUse hook
#     (src/orchestration/command_hook.py) is the shell allowlist.
#   - AGY: read_file/write_file grants on the worktree (O0-confirmed) and no `command(...)` grant
#     at all, so agy's native run_command is denied (Q1 "native shell off").
# The profile lives under profiles_dir, outside every worktree.


def worker_profile_dir(config: EngineConfig, engine: str, worker_id: str) -> str:
    return os.path.join(config.profiles_dir, "workers", engine, worker_id)


# The built-in tools a Claude orchestration session has (#038 O5b decision 5, O6 decision 5):
# no PowerShell (the command hook is the shell allowlist, on Bash) and no Task or other
# agent-spawning tool. worker.CLAUDE_WORKER_TOOLS is this tuple.
CLAUDE_AGENT_TOOLS = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")


# ---- the orchestrator's session folders (#038 O6, decisions 5-6) ------------------------------
#
# One folder per (engine, run), under profiles_dir and so outside every root the orchestrator's
# commands, rules or grants reach (the folder naming salvaged from feature/038-phase4's
# `orchestrator_profile_dir`, keyed by run since one orchestrator runs per ACTIVE run). Claude's
# holds settings.json, mcp.json and roots.json (CLAUDE_CONFIG_DIR is the shared agents login);
# AGY's is the session's home, built like a worker's.

def orchestrator_profile_dir(config: EngineConfig, engine: str, run_id: str) -> str:
    if not run_id or any(ch in str(run_id) for ch in "/\\:") or str(run_id) in (".", ".."):
        raise ValueError(f"invalid run id for an orchestrator profile: {run_id!r}")
    return os.path.join(config.profiles_dir, "orchestrator", engine, str(run_id))


def claude_orchestrator_settings_path(config: EngineConfig, run_id: str) -> str:
    return os.path.join(orchestrator_profile_dir(config, "claude", run_id), "settings.json")


def claude_orchestrator_mcp_config_path(config: EngineConfig, run_id: str) -> str:
    return os.path.join(orchestrator_profile_dir(config, "claude", run_id), "mcp.json")


def claude_orchestrator_roots_path(config: EngineConfig, run_id: str) -> str:
    """`roots.json`, which the orchestrator's command hook reads at every call (decision 4)."""
    return os.path.join(orchestrator_profile_dir(config, "claude", run_id), "roots.json")


# ---- the agent's MCP server (#038 O5a, decision 6) ------------------------------------------
#
# Each orchestration session gets Shadow Cursor's MCP server (src/mcp_server.py) in orchestration
# mode: its env carries the session's identity token, its role and the bridge URL. The config is
# rewritten at every session start from the token the scheduler issued for it; a session with no
# token gets no server, as before O5a. The profile lives under profiles_dir, outside every worktree.

AGENT_MCP_SERVER_NAME = "shadow-cursor"
MCP_SERVER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_server.py")


def agent_mcp_server_entry(
    token: str,
    role: str,
    *,
    bridge_url: str,
    engine: str = None,
) -> Dict[str, Any]:
    """The stdio server entry for one agent session: this Python, the absolute path of
    src/mcp_server.py, and env SC_AGENT_TOKEN, SC_AGENT_ROLE and SC_BRIDGE_URL, plus
    SC_AGENT_ENGINE with an `engine` (#038 O5b: the server lists that engine's tools only)."""
    if not token or not role or not bridge_url:
        raise ValueError("an agent MCP server needs a token, a role and the bridge URL")
    env = {"SC_AGENT_TOKEN": token, "SC_AGENT_ROLE": role, "SC_BRIDGE_URL": bridge_url}
    if engine:
        env["SC_AGENT_ENGINE"] = engine
    return {
        "type": "stdio",
        "command": helper_python(),
        "args": [os.path.abspath(MCP_SERVER_SCRIPT)],
        "env": env,
    }


def claude_mcp_allowed_tools(tools: Iterable[str]) -> list:
    """Claude's allow rules for the agent server's tools, one per tool (no wildcard)."""
    return [f"mcp__{AGENT_MCP_SERVER_NAME}__{name}" for name in tools]


def agy_mcp_grants(tools: Iterable[str]) -> list:
    """AGY's grants for the agent server's tools: one `mcp(<server>/<tool>)` per tool (O0:
    `mcp(<server>)` alone grants nothing)."""
    return [f"mcp({AGENT_MCP_SERVER_NAME}/{name})" for name in tools]


def claude_worker_mcp_config_path(config: EngineConfig, worker_id: str) -> str:
    """`<worker profile>/mcp.json`, which `--mcp-config` points at."""
    return os.path.join(worker_profile_dir(config, "claude", worker_id), "mcp.json")


def claude_worker_settings_path(config: EngineConfig, worker_id: str) -> str:
    """`<worker profile>/settings.json`, the app-owned settings `--settings` points at (#038 O5b).
    It sits under profiles_dir, outside every worktree, and is rewritten at every session start."""
    return os.path.join(worker_profile_dir(config, "claude", worker_id), "settings.json")


# Claude's timeout (seconds) for the command hook, per shell call. The hook only parses and checks
# the command. A hook that fails or times out decides nothing, and then `dontAsk` does NOT simply
# deny: Claude still runs a command it classifies read-only with no rule at all (note 21 §2:
# `hostname` ran), so `cat <a file outside the worktree>` would run. The hook therefore answers
# `deny` on its own past command_hook.HOOK_DECISION_DEADLINE_SEC (10 s, well under this), and a
# Claude session doesn't start unless the hook passes check_claude_command_hook() below (#038 O5b
# fix step F, S1).
COMMAND_HOOK_TIMEOUT_SEC = 30

# The command hook's start check (S1): how long the hook may take to deny a known-bad command.
# Under command_hook.HOOK_DECISION_DEADLINE_SEC, so a policy check that hangs fails the check
# rather than passing it with the deadline's deny.
HOOK_SELF_CHECK_TIMEOUT_SEC = 5.0
HOOK_SELF_CHECK_COMMAND = "curl https://example.invalid"


class CommandHookCheckError(RuntimeError):
    """The command hook failed its start check: no Claude orchestration session may start."""


# (python executable, hook script), normalized, for each hook that passed its check in this app
# process: the check runs once per process, not once per session.
_HOOK_CHECKS_PASSED: set = set()
_HOOK_CHECK_LOCK = threading.Lock()


def claude_settings_hook_argv(settings: Dict[str, Any]) -> list:
    """The command hook's argv as `settings` (agent_claude_settings) gives it to Claude."""
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    return shlex.split(command)


def check_claude_command_hook(
    root: str = None, *, roots_file: str = None, timeout: float = None, run=subprocess.run,
) -> bool:
    """Runs the command hook exactly as the settings name it on a known-bad Bash call, and
    requires a `deny` within HOOK_SELF_CHECK_TIMEOUT_SEC; otherwise raises CommandHookCheckError
    with the reason. The hook's form is a worker's (`root`, agent_claude_settings with it as the
    only root) or, #038 O6 decision 5, the orchestrator's (`roots_file`, the `--roots-file` form;
    the input's cwd is the roots file's folder). A pass is cached per app process, keyed by
    (python executable, hook script), plus "roots-file" for that form: returns True when this
    call ran the hook, False when an earlier pass covered it. `run` replaces subprocess.run (tests)."""
    timeout = HOOK_SELF_CHECK_TIMEOUT_SEC if timeout is None else float(timeout)
    if (root is None) == (roots_file is None):
        raise CommandHookCheckError("the start check needs a root or a roots file, not both")
    try:
        if roots_file is not None:
            roots_file = os.path.abspath(str(roots_file))
            root = os.path.dirname(roots_file)
            argv = claude_settings_hook_argv(agent_claude_settings(roots_file=roots_file))
        else:
            root = os.path.abspath(str(root))
            argv = claude_settings_hook_argv(agent_claude_settings(roots=[root]))
    except (ValueError, KeyError, IndexError) as e:
        raise CommandHookCheckError(f"the command hook's command line can't be built: {e}") from None
    if len(argv) < 2:
        raise CommandHookCheckError("the command hook's command line names no program and script")
    key = (os.path.normcase(os.path.abspath(argv[0])), os.path.normcase(os.path.abspath(argv[1])))
    if roots_file is not None:
        key += ("roots-file",)
    with _HOOK_CHECK_LOCK:
        if key in _HOOK_CHECKS_PASSED:
            return False
        payload = json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": root,
            "tool_input": {"command": HOOK_SELF_CHECK_COMMAND},
        })
        try:
            proc = run(
                argv, input=payload.encode("utf-8"), capture_output=True, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise CommandHookCheckError(f"the command hook gave no answer within {timeout:g} s") from None
        except OSError as e:
            raise CommandHookCheckError(
                f"the command hook could not start: {e.strerror or type(e).__name__}"
            ) from None
        if proc.returncode != 0:
            raise CommandHookCheckError(f"the command hook exited with code {proc.returncode}")
        try:
            out = proc.stdout.decode("utf-8") if isinstance(proc.stdout, bytes) else str(proc.stdout or "")
            decision = json.loads(out.strip().splitlines()[0])["hookSpecificOutput"]["permissionDecision"]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise CommandHookCheckError("the command hook's answer isn't a hook decision") from None
        if decision != "deny":
            raise CommandHookCheckError(f"the command hook answered {decision!r} for a command it must deny")
        _HOOK_CHECKS_PASSED.add(key)
        return True


def agent_claude_settings(
    *,
    roots: Iterable[str] = (),
    mcp_tools: Iterable[str] = (),
    roots_file: str = None,
    chores_dir: str = None,
    read_roots: Iterable[str] = (),
    workspace: str = None,
) -> Dict[str, Any]:
    """The app-owned `--settings` content for an orchestration Claude session (#038 O5b
    decision 5). `mcp_tools` are the agent-server tools it may call (none without a token).

    - **A worker** (`roots`): the folders its shell commands are confined to (its worktree), in
      the hook's `--root` form. Unchanged since O5b.
    - **The orchestrator** (#038 O6 decision 5, keywords only; never with `roots`): the hook reads
      `roots_file` (`command_hook --roots-file`) at every call, so a chore opened mid-session is
      covered; `chores_dir` (`<worktree_root>/<run>/chores`, live check issue 15) adds `Edit`/`Write`
      rules for its chore worktrees `<chores_dir>/**` (workers' worktrees are outside it); each
      of `read_roots` gets a `Read(//<root>/**)` rule. Absolute rule paths are Claude's `//` form
      (`claude_rule_path`). Its own workspace's edit rules are absolute too (#038 O6 fix step F,
      S4): `Edit(//<workspace>/**)` and `Write(//<workspace>/**)`, never `./**`, since its Bash
      tool may `cd` into a read root (the primary tree) and a relative rule could follow it there.
      Without `workspace` (the start check only builds the hook's command line) it gets no
      workspace rule at all.

    `dontAsk` denies anything no rule allows. The allow rules are the workspace edits (a worker's
    absolute roots via claude_rule_path; the orchestrator's absolute workspace), the orchestrator's
    chore and read rules, and one
    rule per MCP tool: never a `Bash(...)` or `PowerShell(...)` rule. The PreToolUse hook on Bash
    and PowerShell is the shell allowlist (note 21 §2, §4): it allows what the policy allows and
    denies everything else."""
    from src.orchestration.command_hook import hook_command

    roots = [str(r) for r in roots]
    read_roots = [str(r) for r in read_roots]
    if roots_file is not None:
        if roots:
            raise ValueError("an orchestration session's hook takes --root or a roots file, never both")
        command = hook_command(roots_file=str(roots_file), python=helper_python())
        if workspace is not None:
            ws = claude_rule_path(workspace)
            allow = [f"Edit({ws}/**)", f"Write({ws}/**)"]
        else:
            allow = []
    else:
        if chores_dir is not None or read_roots or workspace is not None:
            raise ValueError("chore, read and workspace rules are the orchestrator's, which uses a roots file")
        command = hook_command(roots, python=helper_python())
        allow = []
        for r in roots:
            cr = claude_rule_path(r)
            allow.extend([f"Edit({cr}/**)", f"Write({cr}/**)"])
    if chores_dir is not None:
        chores = claude_rule_path(chores_dir)
        allow += [f"Edit({chores}/**)", f"Write({chores}/**)"]
    allow += [f"Read({claude_rule_path(r)}/**)" for r in read_roots]
    allow += claude_mcp_allowed_tools(mcp_tools)
    from src.settings_store import settings_path
    p = claude_rule_path(settings_path(os.environ))
    deny = [f"Read({p})", f"Edit({p})", f"Write({p})"]
    return {
        "permissions": {"defaultMode": "dontAsk", "allow": allow, "deny": deny},
        "hooks": {
            "PreToolUse": [{
                "matcher": "Bash|PowerShell",
                "hooks": [{
                    "type": "command",
                    "command": command,
                    "timeout": COMMAND_HOOK_TIMEOUT_SEC,
                }],
            }],
        },
    }


# Characters a path in a Claude permission rule can't carry safely: the rule's own parentheses,
# and gitignore-style pattern characters that would widen what the rule matches.
_RULE_PATH_UNSAFE = frozenset("()*?[]{}!\n\r\"")


def claude_rule_path(path: str) -> str:
    """An absolute folder as Claude's permission-rule form `//<path>` (#038 O6 decision 5):
    forward slashes, and a Windows drive written POSIX-style, lower-case (`C:\\Users\\x` ->
    `//c/Users/x`); a POSIX path `/x` -> `//x`. No trailing slash. Raises ValueError for a
    relative path, a UNC path, or one with a character the rule can't carry
    (`_RULE_PATH_UNSAFE`). Whether Claude matches this form on Windows is a live-gate item."""
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("a permission rule needs a folder")
    if any(ch in _RULE_PATH_UNSAFE for ch in raw):
        raise ValueError(f"can't write this path into a permission rule: {raw!r}")
    p = raw.replace("\\", "/")
    drive = len(p) >= 2 and p[1] == ":" and p[0].isalpha()
    if drive:
        rest = p[2:]
        if not rest.startswith("/"):
            raise ValueError(f"a permission rule needs an absolute path: {raw!r}")
        p = "/" + p[0].lower() + rest
    elif p.startswith("//"):
        raise ValueError(f"a UNC path can't be a permission rule's folder: {raw!r}")
    elif not p.startswith("/"):
        raise ValueError(f"a permission rule needs an absolute path: {raw!r}")
    p = re.sub(r"/+", "/", p).rstrip("/")
    segments = p.split("/")[1:]
    if not segments or (drive and len(segments) < 2) or any(s in (".", "..") for s in segments):
        raise ValueError(f"a permission rule needs a folder below a drive or the root: {raw!r}")
    return "/" + p


def prepare_claude_worker_profile(
    config: EngineConfig,
    worker_id: str,
    worktree_path: str,
    *,
    agent_token: str = None,
    bridge_url: str = None,
    tools: Iterable[str] = (),
    role: str = "worker",
    engine: str = "claude",
) -> Dict[str, str]:
    """The worker's Claude profile.

    `<profile>/settings.json` is always rewritten (#038 O5b): `agent_claude_settings` with the
    worktree as the only root, and allow rules for the MCP `tools` only with a token. With
    `agent_token` (#038 O5a), `<profile>/mcp.json` gets the agent MCP server (`WorkerSession._command`
    adds `--mcp-config`); without one, any mcp.json a previous session left is removed.

    #038 O6 (decision 1): the returned CLAUDE_CONFIG_DIR is the shared agents login
    (`prepare_agents_claude_env`), not this folder: a per-worker config folder is never signed in.
    The worker's settings.json and mcp.json stay here and are passed by flag."""
    home = worker_profile_dir(config, "claude", worker_id)
    os.makedirs(home, exist_ok=True)
    mcp_path = claude_worker_mcp_config_path(config, worker_id)
    if agent_token:
        write_json(mcp_path, {"mcpServers": {
            AGENT_MCP_SERVER_NAME: agent_mcp_server_entry(agent_token, role, bridge_url=bridge_url, engine=engine),
        }})
    elif os.path.exists(mcp_path):
        os.remove(mcp_path)
    write_json(
        claude_worker_settings_path(config, worker_id),
        agent_claude_settings(roots=[os.path.abspath(worktree_path)], mcp_tools=tools if agent_token else ()),
    )
    return prepare_agents_claude_env(config)


def agy_worker_workspace_grants(worktree_path: str) -> list:
    """Reading and writing in the worktree: bare directories, forward slashes, recursive (O0,
    note 21 §3). Never a `command(...)` grant: without one, agy's native run_command is denied (Q1)."""
    workspace = os.path.abspath(worktree_path).replace(os.sep, "/")
    return [f"read_file({workspace})", f"write_file({workspace})"]


def agy_mcp_schema_grant(home: str) -> str:
    """Reading the agent server's tool schemas under the profile home. O0 saw agy `view_file`
    `<home>/.gemini/antigravity-cli/mcp/<server>/<tool>.json` before each MCP call, allowed without
    a grant only because that home sat under %TEMP%. The folder holds schemas only; the token is in
    `.gemini/config/mcp_config.json`, which stays ungranted.
    LIVE GATE: unverified with a home under %LOCALAPPDATA% (#038 O5b decision 6)."""
    folder = os.path.abspath(os.path.join(home, ".gemini", "antigravity-cli", "mcp"))
    return f"read_file({folder.replace(os.sep, '/')})"


def prepare_agy_worker_profile(
    config: EngineConfig,
    worker_id: str,
    worktree_path: str,
    *,
    agent_token: str = None,
    bridge_url: str = None,
    tools: Iterable[str] = (),
    role: str = "worker",
    engine: str = "agy",
    deny: Iterable[str] = (),
) -> Dict[str, str]:
    """The worker's AGY profile. The allow list is the worktree's read and write grants and, with
    `agent_token` (#038 O5a), the schema-folder grant and one `mcp(shadow-cursor/<tool>)` grant per
    tool in `tools`, with the agent MCP server in `.gemini/config/mcp_config.json`. Without a token:
    no server and the workspace grants only. The `permissions` block is replaced wholesale at every
    start, so no `command(...)` grant survives from an earlier write (#038 O5b decision 6)."""
    home = worker_profile_dir(config, "agy", worker_id)
    file_deny = agy_settings_file_deny()
    combined_deny = list(deny) + [d for d in file_deny if d not in deny]
    return write_agy_agent_home(
        config, home, agy_worker_workspace_grants(worktree_path),
        agent_token=agent_token, bridge_url=bridge_url, tools=tools, role=role, engine=engine,
        deny=combined_deny,
    )


def write_agy_agent_home(
    config: EngineConfig,
    home: str,
    grants: Iterable[str],
    *,
    agent_token: str = None,
    bridge_url: str = None,
    tools: Iterable[str] = (),
    role: str = "worker",
    engine: str = "agy",
    deny: Iterable[str] = (),
) -> Dict[str, str]:
    """Writes an orchestration AGY session's home (a worker's, or #038 O6 the orchestrator's) and
    returns the environment overrides it runs with. The allow list is `grants` (its folders) and,
    with `agent_token`, the schema-folder grant and one `mcp(shadow-cursor/<tool>)` grant per tool
    in `tools`, with the agent MCP server in `.gemini/config/mcp_config.json`. Without a token: no
    server and the folder grants only. The `permissions` block is replaced wholesale, so no
    `command(...)` grant survives from an earlier write (#038 O5b decision 6); a `command(...)`
    in `grants` is refused (ValueError).

    `deny` (#063 MM1, the middle-man) adds those strings under `permissions.deny`, such as
    `read_file(<path>)`. With the default, empty, nothing is written for it: the settings file is
    exactly what it was before this parameter existed. A `command(` or `write_file(` entry in
    `deny` is harmless (it denies), so unlike `grants` it isn't refused."""
    allow = [str(g) for g in grants]
    deny_rules = [str(d) for d in deny]
    if any(g.startswith("command(") for g in allow):
        raise ValueError("an orchestration AGY session never gets a command(...) grant")
    servers: Dict[str, Any] = {}
    if agent_token:
        allow += [agy_mcp_schema_grant(home), *agy_mcp_grants(tools)]
        servers[AGENT_MCP_SERVER_NAME] = agent_mcp_server_entry(agent_token, role, bridge_url=bridge_url, engine=engine)
    permissions: Dict[str, Any] = {"allow": allow}
    if deny_rules:
        permissions["deny"] = deny_rules
    return _write_agy_home(
        config,
        home,
        settings_update={"permissions": permissions},
        settings_remove=["permissions"],
        mcp_servers=servers,
    )


def agy_folder_grant(kind: str, folder: str) -> str:
    """`read_file(<folder>)` or `write_file(<folder>)`: a bare absolute directory with forward
    slashes, recursive (note 21 §3)."""
    if kind not in ("read_file", "write_file"):
        raise ValueError(f"unknown AGY folder grant {kind!r}")
    return f"{kind}({os.path.abspath(str(folder)).replace(os.sep, '/')})"


def agy_settings_file_deny(environ: Mapping[str, str] = os.environ) -> list[str]:
    """The AGY folder grants denying read and write on Shadow Cursor's settings file."""
    from src.settings_store import settings_path
    sp = settings_path(environ)
    return [agy_folder_grant("read_file", sp), agy_folder_grant("write_file", sp)]


# ---- the middle-man's profiles (#063 MM1) -------------------------------------------------------
#
# The middle-man reads files with the engines' own file tools and has no shell (note 23 §1). Its
# rules come from a `ReadAccess` (src/middleman/access.py: duck-typed here, `.roots` and `.denied`
# with `.path` and `.is_dir`). Fail closed: a path a rule can't carry literally refuses the start
# (ValueError naming it) instead of being left out, since a rule that is skipped or that a glob
# character widens would leave files readable.


MIDDLEMAN_DEFAULT_INSTANCE = "app"
_MIDDLEMAN_INSTANCE = re.compile(r"[A-Za-z0-9_-]+")


def middleman_profile_dir(config: EngineConfig, engine: str, instance: str = MIDDLEMAN_DEFAULT_INSTANCE) -> str:
    """`<profiles_dir>/middleman/<engine>/<instance>/`: the middle-man's own files for that engine
    (Claude's settings.json, AGY's whole home). Claude's login is the shared agents one, not this
    folder. Every middle-man process has its own `instance` (the app's is `app`, the smoke tool's
    is `smoke-<its process id>`), so two of them never overwrite each other's rules. An instance
    name holds letters, digits, `-` and `_` only; anything else is a ValueError."""
    if not isinstance(instance, str) or not _MIDDLEMAN_INSTANCE.fullmatch(instance):
        raise ValueError(f"a middle-man instance name has letters, digits, - and _ only, not {instance!r}")
    return os.path.join(config.profiles_dir, "middleman", engine, instance)


def claude_middleman_settings_path(config: EngineConfig, instance: str = MIDDLEMAN_DEFAULT_INSTANCE) -> str:
    """`<middleman profile>/settings.json`, which `--settings` points at; rewritten at every start."""
    return os.path.join(middleman_profile_dir(config, "claude", instance), "settings.json")


def _middleman_literal_path(path: str) -> str:
    """The path itself, or ValueError naming it when a permission rule can't carry it literally
    (a parenthesis or a pattern character: `_RULE_PATH_UNSAFE`)."""
    raw = os.fspath(path)
    if any(ch in _RULE_PATH_UNSAFE for ch in raw):
        raise ValueError(f"can't write a read rule for {raw!r}: it has a character a rule can't carry "
                         f"literally (a parenthesis, wildcard, bracket, brace, quote, ! or line break)")
    return raw


def _middleman_claude_rule(path: str) -> str:
    raw = _middleman_literal_path(path)
    try:
        return claude_rule_path(raw)
    except ValueError as exc:
        raise ValueError(f"can't write a read rule for {raw!r}: {exc}") from exc


def claude_middleman_mcp_config_path(config: EngineConfig, instance: str = MIDDLEMAN_DEFAULT_INSTANCE) -> str:
    """`<middleman profile>/mcp.json`, which `--mcp-config` points at (#063 MM5a). It holds the session's
    token, so it is the one file that does, and only while the session has one."""
    return os.path.join(middleman_profile_dir(config, "claude", instance), "mcp.json")


def middleman_claude_settings(access, tools: Iterable[str] = ()) -> Dict[str, Any]:
    """The app-owned `--settings` content of the middle-man's Claude session.

    `dontAsk` denies whatever no rule allows. The allow rules are one `Read(<root>/**)` per root,
    `WebSearch` and `WebFetch`, and, for each name in `tools` (the session's MCP tools; none without a token),
    one `mcp__shadow-cursor__<tool>`, never a wildcard. The deny rules are `Read(<path>/**)` for each denied
    folder and `Read(<path>)` for each denied file. No Edit, Write, Bash or PowerShell rule, and no
    hook: the session has no shell for a hook to guard (its tools are Read, Glob, Grep, WebSearch and WebFetch). Auto
    memory is off. Raises ValueError naming the path when a root or a denied path has no rule form."""
    allow = [f"Read({_middleman_claude_rule(root)}/**)" for root in access.roots]
    allow += ["WebSearch", "WebFetch"]
    allow += claude_mcp_allowed_tools(tools)
    deny = []
    for item in access.denied:
        rule = _middleman_claude_rule(item.path)
        deny.append(f"Read({rule}/**)" if item.is_dir else f"Read({rule})")
    return {
        "permissions": {"defaultMode": "dontAsk", "allow": allow, "deny": deny},
        "autoMemoryEnabled": False,
    }


def prepare_middleman_claude_profile(config: EngineConfig, access,
                                     instance: str = MIDDLEMAN_DEFAULT_INSTANCE, *,
                                     agent_token: str = None, bridge_url: str = None,
                                     tools: Iterable[str] = ()) -> Dict[str, str]:
    """Writes the middle-man's `settings.json` (`middleman_claude_settings`) and returns the
    environment its Claude process runs with: the shared agents login (`prepare_agents_claude_env`,
    never written to) and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`. Nothing is written when a path has
    no rule form (ValueError).

    With `agent_token` (#063 MM5a) `<profile>/mcp.json` gets Shadow Cursor's MCP server in the
    `middleman` role (`MiddlemanSession._command` adds `--mcp-config`), and the settings allow one
    `mcp__shadow-cursor__<tool>` per name in `tools`. Without one the settings have no such rule, and
    an `mcp.json` an earlier session left is removed. The token goes into that file only."""
    settings = middleman_claude_settings(access, tools if agent_token else ())
    mcp_path = claude_middleman_mcp_config_path(config, instance)
    if agent_token:
        write_json(mcp_path, {"mcpServers": {
            AGENT_MCP_SERVER_NAME: agent_mcp_server_entry(
                agent_token, "middleman", bridge_url=bridge_url, engine="claude"),
        }})
    elif os.path.exists(mcp_path):
        os.remove(mcp_path)
    write_json(claude_middleman_settings_path(config, instance), settings)
    env = prepare_agents_claude_env(config)
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def prepare_middleman_agy_profile(config: EngineConfig, access,
                                  instance: str = MIDDLEMAN_DEFAULT_INSTANCE, *,
                                  agent_token: str = None, bridge_url: str = None,
                                  tools: Iterable[str] = ()) -> Dict[str, str]:
    """Writes the middle-man's AGY home and returns the environment overrides it runs with.
    Grants: `read_file(<root>)` for each root and the screenshot folder, nothing to write and no command.
    Deny: `read_file(<path>)` for each denied path. Without a token no MCP server.
    With `agent_token` (#063 MM5a) `write_agy_agent_home` adds the server in the `middleman` role, the
    schema-folder grant and one `mcp(shadow-cursor/<tool>)` grant per name in `tools`; the deny rules are
    unchanged. Raises ValueError naming a path a rule can't carry literally; nothing is written then."""
    grants = [agy_folder_grant("read_file", _middleman_literal_path(root)) for root in access.roots]
    grants.append(agy_screenshot_grant(config))
    deny = [agy_folder_grant("read_file", _middleman_literal_path(item.path)) for item in access.denied]
    return write_agy_agent_home(
        config, middleman_profile_dir(config, "agy", instance), grants, deny=deny,
        agent_token=agent_token, bridge_url=bridge_url, tools=tools, role="middleman", engine="agy",
    )


def pi_middleman_mcp_config_path(config: EngineConfig, instance: str = MIDDLEMAN_DEFAULT_INSTANCE) -> str:
    """`<middleman profile>/mcp.json`, which holds the session's token and MCP servers for Pi."""
    return os.path.join(middleman_profile_dir(config, "pi", instance), "mcp.json")


def pi_middleman_system_prompt_path(config: EngineConfig, instance: str = MIDDLEMAN_DEFAULT_INSTANCE) -> str:
    """`<middleman profile>/system-prompt.md`, which holds the session's system prompt as a file."""
    return os.path.join(middleman_profile_dir(config, "pi", instance), "system-prompt.md")


def prepare_middleman_pi_profile(
    config: EngineConfig,
    access,
    instance: str = MIDDLEMAN_DEFAULT_INSTANCE,
    *,
    agent_token: Optional[str] = None,
    bridge_url: Optional[str] = None,
    tools: Iterable[str] = (),
    model: Optional[str] = None,
    system_prompt: Optional[str] = None,
) -> Dict[str, str]:
    """Writes the middle-man's Pi profile and returns the environment overrides it runs with.

    Writes `models.json` configuring the local Ollama provider and model entry (default `gemma4:31b`),
    `mcp.json` containing Shadow Cursor's MCP server with `agent_token` (in role `middleman`), and
    `system-prompt.md` containing the session's system prompt text.
    Returns `{"PI_CODING_AGENT_DIR": home}`."""
    home = middleman_profile_dir(config, "pi", instance)
    os.makedirs(home, exist_ok=True)

    active_model = model or getattr(config, "pi_model", "gemma4:31b")
    write_json(os.path.join(home, "models.json"), _build_pi_models_config(config, [active_model]))

    mcp_servers: Dict[str, Any] = {}
    if agent_token:
        entry = agent_mcp_server_entry(
            agent_token, "middleman", bridge_url=bridge_url, engine="pi"
        )
        entry["exposure"] = "direct"
        mcp_servers[AGENT_MCP_SERVER_NAME] = entry
    write_json(os.path.join(home, "mcp.json"), {"mcpServers": mcp_servers})

    if system_prompt is None:
        from src.middleman.instructions import pi_system_prompt
        roots = getattr(access, "roots", ()) if access is not None else ()
        system_prompt = pi_system_prompt(roots)

    prompt_path = pi_middleman_system_prompt_path(config, instance)
    with open(prompt_path, "w", encoding="utf-8", newline="") as f:
        f.write(system_prompt)

    return {"PI_CODING_AGENT_DIR": home}


# ---- one-time login ------------------------------------------------------

def login_claude(config: EngineConfig = ENGINE_CONFIG, profile: str = "frontline") -> int:
    """Opens Claude Code on one of Shadow Cursor's own profiles so the user can sign it in:
    `frontline` (the prompt bar's, `login claude`) or, #038 O6 decision 1, `agents` (the one
    shared by every Claude orchestration session, `login agents`)."""
    if profile == "agents":
        env = dict(os.environ, **prepare_agents_claude_env(config))
        folder, what = config.agents_claude_profile_dir, "the middle-man, the orchestrator and its Claude workers"
    elif profile == "frontline":
        env = dict(os.environ, **prepare_claude_profile(config))
        folder, what = config.claude_profile_dir, "the prompt bar"
    else:
        raise ValueError(f"unknown Claude profile {profile!r}")
    print(f"Opening Claude Code with Shadow Cursor's own profile for {what}:\n  {folder}\n"
          "Sign in when it asks (or type /login), then type /exit.\n"
          "Your normal Claude Code login and settings are not touched.\n", flush=True)
    return subprocess.call([config.claude_bin], env=env, cwd=config.claude_workspace_dir
                           if os.path.isdir(config.claude_workspace_dir) else None)


def login_pi(config: EngineConfig = ENGINE_CONFIG, profile: str = "middleman") -> int:
    """Opens Pi CLI on Shadow Cursor's profile so the user can sign into a provider:
    `login pi` opens Pi with PI_CODING_AGENT_DIR set to Shadow Cursor's Pi profile folder."""
    home = middleman_profile_dir(config, "pi", "app") if profile == "middleman" else os.path.join(config.profiles_dir, "pi")
    os.makedirs(home, exist_ok=True)
    env = dict(os.environ, PI_CODING_AGENT_DIR=home)
    pi = shutil.which(getattr(config, "pi_bin", "pi")) or getattr(config, "pi_bin", "pi")
    print(f"Opening Pi with Shadow Cursor's profile:\n  {home}\n"
          "Use /login to sign into a provider, then type /exit.\n", flush=True)
    return subprocess.call([pi], env=env)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["login", "claude"]:
        return login_claude()
    if args == ["login", "agents"]:
        return login_claude(profile="agents")
    if args == ["login", "pi"]:
        return login_pi()
    print(f"usage: {CLAUDE_LOGIN_COMMAND}\n       {AGENTS_LOGIN_COMMAND}\n       {PI_LOGIN_COMMAND}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
