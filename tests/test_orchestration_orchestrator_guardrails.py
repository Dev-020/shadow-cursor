"""
#038 O6 step R1 (internal notes decisions 1-2 and 4-7): the orchestrator's
guardrails and the agents' shared Claude login.

- the shared agents login: `login agents`, every Claude orchestration session's CLAUDE_CONFIG_DIR,
  the one "not signed in" notify per process;
- `claude_rule_path` (Claude's `//` form) and `agent_claude_settings`' orchestrator form;
- `prepare_orchestrator_profile` on both engines, exact content: the rules, the `//` paths, no
  shell rule, no `command(` grant, nothing under profiles_dir; the Claude flags;
- `orchestrator_roots`, with fake chores and with a real chore open and torn down;
- the start check's roots-file form (faked run: no new hook spawn here);
- `run_command` for the orchestrator on AGY: roots from the ledger and git, absolute cwds.

No real CLI and no real profiles: every profiles_dir and runs root is a temp dir. Real git only
where a real chore must open or close.
Run: python -m pytest tests/test_orchestration_orchestrator_guardrails.py
"""

import ast
import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import engine_profiles
from src.config import ENGINE_CONFIG
from src.engine_profiles import (
    AGENTS_LOGIN_COMMAND,
    CLAUDE_AGENT_TOOLS,
    agent_claude_settings,
    agent_mcp_server_entry,
    claude_rule_path,
    prepare_claude_worker_profile,
)
from src.orchestration import command_hook, ledger, orchestrator, tool_specs, worktree
from src.orchestration.mcp_tools import CommandOutcome
from src.orchestration.orchestrator import AgentRoots, orchestrator_roots, prepare_orchestrator_profile
from src.settings_store import settings_path

TOKEN = "tok-orchestrator-secret-77"
BRIDGE = "http://127.0.0.1:40404"
GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git isn't installed")
WINDOWS = os.name == "nt"


def fwd(path) -> str:
    return os.path.abspath(str(path)).replace(os.sep, "/")


def engine_config(tmp_path):
    return dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def inside(path, folder) -> bool:
    a, b = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(folder))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:
        return False


def a_run(tmp_path, run_id="run-0001", *, repo="REPO"):
    repo = str(tmp_path / "repo") if repo == "REPO" else repo
    return SimpleNamespace(run_id=run_id, repo=repo)


def chores_at(*items):
    """A fake `list_chores`: records its calls, answers `items` ((chore_id, path) pairs)."""
    calls = []

    def list_chores(run_id, *, repo):
        calls.append((run_id, repo))
        return list(items)

    list_chores.calls = calls
    return list_chores


def rule(path) -> str:
    return claude_rule_path(os.path.abspath(str(path)))


# ---------------------------------------------------------------------------
# The shared agents login (decision 1)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_agents_profile_is_derived_from_profiles_dir(tmp_path):
    config = engine_config(tmp_path)
    assert config.agents_claude_profile_dir == str(tmp_path / "engines" / "agents" / "claude")
    assert config.agents_claude_profile_dir != config.claude_profile_dir
    assert AGENTS_LOGIN_COMMAND == "python -m src.engine_profiles login agents"


@pytest.mark.medium
def test_login_agents_opens_claude_on_the_agents_profile(tmp_path, monkeypatch):
    config = engine_config(tmp_path)
    seen = []
    monkeypatch.setattr(engine_profiles.subprocess, "call", lambda argv, env, cwd: seen.append((argv, env)) or 0)
    assert engine_profiles.login_claude(config, profile="agents") == 0
    [(argv, env)] = seen
    assert argv == [config.claude_bin]
    assert env["CLAUDE_CONFIG_DIR"] == config.agents_claude_profile_dir
    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert os.path.isdir(config.agents_claude_profile_dir)
    engine_profiles.login_claude(config)  # `login claude` is still the frontline's
    assert seen[1][1]["CLAUDE_CONFIG_DIR"] == config.claude_profile_dir
    with pytest.raises(ValueError):
        engine_profiles.login_claude(config, profile="other")


@pytest.mark.medium
def test_main_dispatches_login_agents(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(engine_profiles, "login_claude", lambda *a, **k: calls.append(k) or 0)
    assert engine_profiles.main(["login", "agents"]) == 0
    assert engine_profiles.main(["login", "claude"]) == 0
    assert calls == [{"profile": "agents"}, {}]
    assert engine_profiles.main(["login"]) == 2
    assert AGENTS_LOGIN_COMMAND in capsys.readouterr().err


@pytest.mark.medium
@pytest.mark.parametrize("engine", ["claude", "agy"])
def test_the_worktrees_folder_exists_before_the_session_starts(tmp_path, engine):
    """Live check (issue 3): Claude leaves a missing --add-dir folder out of its working folders for
    the whole session, so <worktree_root>/<run>/ is created with the profile, before any spawn."""
    config = engine_config(tmp_path)
    run_folder = tmp_path / "wt" / "run-0001"
    assert not run_folder.exists()
    profile = prepare_orchestrator_profile(a_run(tmp_path), engine, engine_config=config, runs_root=tmp_path / "runs",
                                           worktree_root=tmp_path / "wt", agent_token=TOKEN, bridge_url=BRIDGE,
                                           list_chores=chores_at())
    assert run_folder.is_dir()
    assert os.path.abspath(run_folder) in [os.path.abspath(r) for r in profile.roots.read]


@pytest.mark.medium
@pytest.mark.parametrize("engine", ["claude", "agy"])
def test_a_chores_folder_dropped_from_the_roots_is_not_created(tmp_path, engine):
    """Live-check review (N8): when `keep()` drops the chores folder (here: it lies inside the
    profiles folder), the profile doesn't create it either."""
    run_folder = tmp_path / "wt" / "run-0001"
    config = dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(run_folder))
    profile = prepare_orchestrator_profile(a_run(tmp_path), engine, engine_config=config, runs_root=tmp_path / "runs",
                                           worktree_root=tmp_path / "wt", agent_token=TOKEN, bridge_url=BRIDGE,
                                           list_chores=chores_at())
    assert profile.roots.chores is None
    assert not (run_folder / worktree.CHORES_DIR).exists()

@pytest.mark.medium
def test_a_claude_worker_and_the_orchestrator_share_the_login_and_keep_their_own_files(tmp_path):
    config = engine_config(tmp_path)
    worker_env = prepare_claude_worker_profile(config, "w-run-0001-1", str(tmp_path / "wt"), agent_token=TOKEN,
                                               bridge_url=BRIDGE, tools=tool_specs.worker_tools("claude"))
    profile = prepare_orchestrator_profile(a_run(tmp_path), "claude", engine_config=config, runs_root=tmp_path / "runs",
                                           worktree_root=tmp_path / "wt", agent_token=TOKEN, bridge_url=BRIDGE,
                                           list_chores=chores_at())
    assert worker_env["CLAUDE_CONFIG_DIR"] == profile.env["CLAUDE_CONFIG_DIR"] == config.agents_claude_profile_dir
    assert profile.env == {"CLAUDE_CONFIG_DIR": config.agents_claude_profile_dir, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
    worker_dir = engine_profiles.worker_profile_dir(config, "claude", "w-run-0001-1")
    orch_dir = engine_profiles.orchestrator_profile_dir(config, "claude", "run-0001")
    assert orch_dir == str(tmp_path / "engines" / "orchestrator" / "claude" / "run-0001")
    assert sorted(os.listdir(worker_dir)) == ["mcp.json", "settings.json"]
    assert sorted(os.listdir(orch_dir)) == ["mcp.json", "roots.json", "settings.json"]
    flags = orchestrator.claude_orchestrator_flags(profile)
    for flag in ("--settings", "--mcp-config"):
        assert Path(flags[flags.index(flag) + 1]).parent == Path(orch_dir)
    assert os.listdir(config.agents_claude_profile_dir) == []  # nothing is written into the login


@pytest.mark.medium
def test_not_logged_in_is_an_event_each_time_and_one_urgent_notify_per_process(tmp_path, monkeypatch):
    from test_orchestration_guardrails_engines import attach, session_for

    monkeypatch.setattr(engine_profiles, "_AGENTS_LOGIN_NOTICE_SENT", False)
    run = ledger.open_run("g", runs_root=tmp_path)
    result = {"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login"}
    for _ in range(2):
        session = session_for(tmp_path, "claude", TOKEN, run=run)
        proc = attach(session)
        try:
            session._handle_event(proc, result)
        finally:
            session.proc = None
    events = [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path) if e.category == "error"]
    assert len([t for t in events if AGENTS_LOGIN_COMMAND in t]) == 2
    [notice] = ledger.list_notifications(run.run_id, runs_root=tmp_path)
    assert notice.urgency == "urgent" and AGENTS_LOGIN_COMMAND in notice.text
    assert all(TOKEN not in t for t in events + [notice.text])
    # Another error is not a login problem.
    session = session_for(tmp_path, "claude", TOKEN, run=run)
    proc = attach(session)
    try:
        session._handle_event(proc, dict(result, result="API Error: overloaded"))
    finally:
        session.proc = None
    assert len(ledger.list_notifications(run.run_id, runs_root=tmp_path)) == 1


# ---------------------------------------------------------------------------
# Claude's `//` rule paths and the orchestrator's settings (decision 5)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path, expected", [
    ("C:\\Users\\x\\wt", "//c/Users/x/wt"),
    ("C:/Users/x/wt/", "//c/Users/x/wt"),
    ("D:\\a b\\c", "//d/a b/c"),
    ("C:\\\\Users\\\\x", "//c/Users/x"),
    ("/home/x/repo", "//home/x/repo"),
    ("/home/x/repo/", "//home/x/repo"),
])
def test_claude_rule_path(path, expected):
    assert claude_rule_path(path) == expected


@pytest.mark.parametrize("path", [
    "", "  ", "relative/x", "C:relative", "C:", "C:\\", "C:/", "/", "\\\\server\\share\\x", "//server/x",
    "C:/a/(b)", "C:/a/*", "C:/a/b?", "C:/a/[b]", "C:/a/{b}", "C:/a/../b", "C:/a/./b", "C:/a/!b",
])
def test_claude_rule_path_refuses_what_a_rule_cant_carry(path):
    with pytest.raises(ValueError):
        claude_rule_path(path)


@pytest.mark.medium
def test_agent_claude_settings_orchestrator_form_is_exact(tmp_path):
    rf = str(tmp_path / "engines" / "orchestrator" / "claude" / "run-0001" / "roots.json")
    chores = str(tmp_path / "wt" / "run-0001" / "chores")  # live check, issue 15
    reads = [str(tmp_path / "repo"), str(tmp_path / "wt" / "run-0001"), str(tmp_path / "runs" / "run-0001")]
    ws = str(tmp_path / "runs" / "run-0001" / "orchestrator")
    settings = agent_claude_settings(roots_file=rf, chores_dir=chores, read_roots=reads, mcp_tools=["plan_add", "tell"],
                                     workspace=ws)
    p = rule(settings_path(os.environ))
    assert settings == {
        "permissions": {"defaultMode": "dontAsk", "allow": [
            # Fix step F (S4): absolute, never ./** -- its Bash tool may cd into a read root.
            f"Edit({rule(ws)}/**)", f"Write({rule(ws)}/**)",
            f"Edit({rule(chores)}/**)", f"Write({rule(chores)}/**)",
            *(f"Read({rule(r)}/**)" for r in reads),
            "mcp__shadow-cursor__plan_add", "mcp__shadow-cursor__tell",
        ], "deny": [f"Read({p})", f"Edit({p})", f"Write({p})"]},
        "hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [{
            "type": "command", "command": command_hook.hook_command(roots_file=rf), "timeout": 30,
        }]}]},
    }
    assert settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"].endswith(f'--roots-file "{fwd(rf)}"')
    assert not any("./" in entry for entry in settings["permissions"]["allow"])
    # Without a workspace (the start check only needs the hook's command line): no workspace rule.
    bare = agent_claude_settings(roots_file=rf)["permissions"]["allow"]
    assert bare == []


@pytest.mark.medium
def test_agent_claude_settings_forms_dont_mix(tmp_path):
    with pytest.raises(ValueError):
        agent_claude_settings(roots=[str(tmp_path)], roots_file=str(tmp_path / "r.json"))
    with pytest.raises(ValueError):
        agent_claude_settings(roots=[str(tmp_path)], chores_dir=str(tmp_path))
    with pytest.raises(ValueError):
        agent_claude_settings(roots=[str(tmp_path)], read_roots=[str(tmp_path)])
    with pytest.raises(ValueError):
        agent_claude_settings(roots=[str(tmp_path)], workspace=str(tmp_path))
    with pytest.raises(ValueError):  # a relative workspace can't be a rule's folder
        agent_claude_settings(roots_file=str(tmp_path / "r.json"), workspace="relative/ws")
    with pytest.raises(ValueError):
        agent_claude_settings()


# ---------------------------------------------------------------------------
# The orchestrator's Claude profile (decisions 4-5)
# ---------------------------------------------------------------------------


def claude_profile(tmp_path, token=TOKEN, chores=("c1",)):
    config = engine_config(tmp_path)
    wt_root = tmp_path / "wt"
    listed = chores_at(*((c, wt_root / "run-0001" / "chores" / c) for c in chores))
    profile = prepare_orchestrator_profile(
        a_run(tmp_path), "claude", engine_config=config, runs_root=tmp_path / "runs", worktree_root=wt_root,
        agent_token=token, bridge_url=BRIDGE, list_chores=listed,
    )
    return config, profile, listed


@pytest.mark.medium
def test_the_orchestrators_claude_profile_is_exact(tmp_path):
    config, profile, listed = claude_profile(tmp_path)
    ws = os.path.abspath(tmp_path / "runs" / "runs" / "run-0001" / "orchestrator")
    chore = os.path.abspath(tmp_path / "wt" / "run-0001" / "chores" / "c1")
    chores = os.path.abspath(tmp_path / "wt" / "run-0001" / "chores")
    reads = [os.path.abspath(tmp_path / "repo"), os.path.abspath(tmp_path / "wt" / "run-0001"),
             os.path.abspath(tmp_path / "runs" / "runs" / "run-0001")]
    assert profile.roots == AgentRoots(write=(ws, chore), read=tuple(reads), chores=chores)
    assert os.path.isdir(chores)  # created before the session starts (issue 15)
    assert profile.workspace == ws and os.path.isdir(ws) and os.listdir(ws) == []  # no files: seeding is R2's
    assert listed.calls == [("run-0001", str(tmp_path / "repo"))]

    folder = engine_profiles.orchestrator_profile_dir(config, "claude", "run-0001")
    assert profile.roots_file == os.path.join(folder, "roots.json")
    assert load(profile.roots_file) == {"roots": [ws, chore], "read_roots": reads}
    tools = [s.name for s in tool_specs.tools_for("orchestrator", "claude")]
    assert "run_command" not in tools
    assert load(profile.settings_path) == agent_claude_settings(
        roots_file=profile.roots_file, chores_dir=chores,
        read_roots=reads, mcp_tools=tools, workspace=ws,
    )
    allow = load(profile.settings_path)["permissions"]["allow"]
    assert allow[:4] == [f"Edit({rule(ws)}/**)", f"Write({rule(ws)}/**)", f"Edit({rule(chores)}/**)",
                         f"Write({rule(chores)}/**)"]
    assert allow[4:7] == [f"Read({rule(r)}/**)" for r in reads]
    assert allow[7:] == [f"mcp__shadow-cursor__{t}" for t in tools]
    assert load(profile.mcp_config_path) == {"mcpServers": {
        "shadow-cursor": agent_mcp_server_entry(TOKEN, "orchestrator", bridge_url=BRIDGE, engine="claude")}}


@pytest.mark.medium
def test_the_orchestrators_claude_profile_has_no_shell_rule_and_nothing_in_profiles(tmp_path):
    config, profile, _ = claude_profile(tmp_path)
    settings = load(profile.settings_path)
    for entry in settings["permissions"]["allow"]:
        assert not entry.startswith(("Bash", "PowerShell")), entry
    for root in (*profile.roots.write, *profile.roots.read, *load(profile.roots_file)["roots"],
                 *load(profile.roots_file)["read_roots"]):
        assert not inside(root, config.profiles_dir), root
        assert not inside(config.profiles_dir, root), root
    for entry in settings["permissions"]["allow"]:
        if entry.startswith(("Read(//", "Edit(//", "Write(//")):
            assert rule(config.profiles_dir) not in entry, entry
    # The token only in mcp.json; the roots file is under profiles_dir, outside every root.
    assert TOKEN not in Path(profile.settings_path).read_text(encoding="utf-8")
    assert TOKEN not in Path(profile.roots_file).read_text(encoding="utf-8")
    assert TOKEN not in repr(profile)
    assert not any(inside(profile.roots_file, r) for r in (*profile.roots.write, *profile.roots.read))


@pytest.mark.medium
def test_the_orchestrators_claude_flags(tmp_path):
    _, profile, _ = claude_profile(tmp_path)
    flags = orchestrator.claude_orchestrator_flags(profile)
    add_dirs = [part for r in profile.roots.read for part in ("--add-dir", r)]
    assert flags == [
        "--restricted", "--tools", ",".join(CLAUDE_AGENT_TOOLS), "--settings", profile.settings_path,
        "--permission-prompts", "none", "--strict-mcp-config", "--mcp-config", profile.mcp_config_path,
        "--disable-slash-commands", "--no-session-persistence", *add_dirs,
    ]
    assert CLAUDE_AGENT_TOOLS == ("Bash", "Read", "Edit", "Write", "Glob", "Grep")
    assert "--max-turns" not in flags and "PowerShell" not in flags[2]
    assert TOKEN not in " ".join(flags)


@pytest.mark.medium
def test_the_orchestrators_claude_profile_without_a_token(tmp_path):
    config, profile, _ = claude_profile(tmp_path, token=TOKEN)
    assert os.path.exists(profile.mcp_config_path)
    _, profile, _ = claude_profile(tmp_path, token=None)
    assert profile.mcp_config_path is None
    assert not os.path.exists(engine_profiles.claude_orchestrator_mcp_config_path(config, "run-0001"))
    assert not [r for r in load(profile.settings_path)["permissions"]["allow"] if r.startswith("mcp__")]
    assert "--mcp-config" not in orchestrator.claude_orchestrator_flags(profile)


@pytest.mark.medium
def test_the_roots_file_is_written_atomically_and_refuses_no_write_root(tmp_path, monkeypatch):
    path = tmp_path / "o" / "roots.json"
    orchestrator.write_roots_file(path, AgentRoots(write=("C:/a",), read=("C:/b",)))
    assert load(path) == {"roots": ["C:/a"], "read_roots": ["C:/b"]}
    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(orchestrator.os, "replace", lambda a, b: replaced.append((a, b)) or real_replace(a, b))
    orchestrator.write_roots_file(path, AgentRoots(write=("C:/c",), read=()))
    [(tmp, dest)] = replaced
    assert dest == str(path) and os.path.dirname(tmp) == str(path.parent) and tmp != str(path)
    assert os.listdir(path.parent) == ["roots.json"]
    with pytest.raises(ValueError):
        orchestrator.write_roots_file(path, AgentRoots(write=(), read=("C:/b",)))
    assert load(path) == {"roots": ["C:/c"], "read_roots": []}


@pytest.mark.medium
def test_the_hook_reads_the_generated_roots_file(tmp_path):
    """The generated settings' hook line and roots file, run in-process: reads in the repo are
    allowed, a commit there is denied, a commit in the chore is allowed."""
    import io

    _, profile, _ = claude_profile(tmp_path)
    for folder in (tmp_path / "repo", tmp_path / "wt" / "run-0001" / "chores" / "c1"):
        folder.mkdir(parents=True, exist_ok=True)
    argv = engine_profiles.claude_settings_hook_argv(load(profile.settings_path))[2:]
    assert argv == ["--roots-file", fwd(profile.roots_file)]

    def ask(command, cwd):
        out = io.StringIO()
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
        command_hook.main(io.StringIO(json.dumps(payload)), argv, out)
        return json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"]

    assert ask("git log --oneline", tmp_path / "repo") == "allow"
    assert ask("git commit -m x", tmp_path / "repo") == "deny"
    assert ask("git commit -m x", tmp_path / "wt" / "run-0001" / "chores" / "c1") == "allow"
    # The chores folder itself, or a chore that isn't open, is no place for a commit
    assert ask("git commit -m x", tmp_path / "wt" / "run-0001" / "chores") == "deny"
    assert ask("touch notes.md", profile.workspace) == "allow"
    assert ask(f"cat {fwd(profile.roots_file)}", profile.workspace) == "deny"


# ---------------------------------------------------------------------------
# The orchestrator's AGY profile (decision 6)
# ---------------------------------------------------------------------------


def agy_settings(profile):
    return load(os.path.join(profile.home, ".gemini", "antigravity-cli", "settings.json"))


@pytest.mark.medium
def test_the_orchestrators_agy_profile_is_exact(tmp_path):
    config = engine_config(tmp_path)
    home = engine_profiles.orchestrator_profile_dir(config, "agy", "run-0001")
    # A stale command grant from an earlier write never survives.
    engine_profiles.write_json(os.path.join(home, ".gemini", "antigravity-cli", "settings.json"),
                               {"permissions": {"allow": ["command(*)"], "deny": ["x"]}, "other": 1})
    wt_root = tmp_path / "wt"
    profile = prepare_orchestrator_profile(
        a_run(tmp_path), "agy", engine_config=config, runs_root=tmp_path / "runs", worktree_root=wt_root,
        agent_token=TOKEN, bridge_url=BRIDGE, list_chores=chores_at(("c1", wt_root / "run-0001" / "chores" / "c1")),
    )
    ws = fwd(tmp_path / "runs" / "runs" / "run-0001" / "orchestrator")
    tools = [s.name for s in tool_specs.tools_for("orchestrator", "agy")]
    assert "run_command" in tools
    schema = fwd(os.path.join(home, ".gemini", "antigravity-cli", "mcp"))
    settings = agy_settings(profile)
    sp = settings_path(os.environ)
    assert settings == {"other": 1, "permissions": {"allow": [
        f"read_file({fwd(tmp_path / 'repo')})",
        f"read_file({fwd(wt_root / 'run-0001')})",
        f"read_file({fwd(tmp_path / 'runs' / 'runs' / 'run-0001')})",
        f"write_file({ws})",
        f"write_file({fwd(wt_root / 'run-0001' / 'chores' / 'c1')})",
        # Live check (issue 15): AGY reads its grants only at start; this covers later chores
        f"write_file({fwd(wt_root / 'run-0001' / 'chores')})",
        f"read_file({schema})",
        *(f"mcp(shadow-cursor/{t})" for t in tools),
        ],
        "deny": [f"read_file({fwd(sp)})", f"write_file({fwd(sp)})"],
    }, "agentMode": ""}
    assert not any(g.startswith("command(") for g in settings["permissions"]["allow"])
    # Nothing under profiles_dir but the schema folder (tool schemas only; the token is in
    # .gemini/config/mcp_config.json, which stays ungranted).
    for grant in settings["permissions"]["allow"]:
        if grant.startswith(("read_file(", "write_file(")):
            folder = grant[grant.index("(") + 1:-1]
            assert not inside(folder, config.profiles_dir) or folder == schema, grant
    mcp = load(os.path.join(home, ".gemini", "config", "mcp_config.json"))
    assert mcp == {"mcpServers": {"shadow-cursor": agent_mcp_server_entry(TOKEN, "orchestrator", bridge_url=BRIDGE, engine="agy")}}
    assert TOKEN not in json.dumps(settings)
    assert profile.env == {"USERPROFILE": home, "HOME": home, "TEMP": os.path.join(home, "tmp"),
                           "TMP": os.path.join(home, "tmp")}
    assert profile.settings_path is None and profile.roots_file is None
    with pytest.raises(ValueError):
        orchestrator.claude_orchestrator_flags(profile)


@pytest.mark.medium
def test_the_orchestrators_agy_profile_without_a_token(tmp_path):
    config = engine_config(tmp_path)
    profile = prepare_orchestrator_profile(a_run(tmp_path), "agy", engine_config=config, runs_root=tmp_path / "runs",
                                           worktree_root=tmp_path / "wt", list_chores=chores_at())
    allow = agy_settings(profile)["permissions"]["allow"]
    assert allow == orchestrator.agy_orchestrator_grants(profile.roots)
    assert load(os.path.join(profile.home, ".gemini", "config", "mcp_config.json")) == {"mcpServers": {}}


@pytest.mark.medium
def test_an_agy_home_never_takes_a_command_grant(tmp_path):
    with pytest.raises(ValueError):
        engine_profiles.write_agy_agent_home(engine_config(tmp_path), str(tmp_path / "h"), ["command(git status)"])


@pytest.mark.medium
def test_refresh_rewrites_the_roots_file_and_the_agy_grants_when_chores_change(tmp_path):
    config = engine_config(tmp_path)
    wt_root = tmp_path / "wt"
    run = a_run(tmp_path)
    common = dict(engine_config=config, runs_root=tmp_path / "runs", worktree_root=wt_root)
    claude = prepare_orchestrator_profile(run, "claude", agent_token=TOKEN, bridge_url=BRIDGE,
                                          list_chores=chores_at(), **common)
    settings_before = Path(claude.settings_path).read_text(encoding="utf-8")
    c2 = os.path.abspath(wt_root / "run-0001" / "chores" / "c2")
    roots = orchestrator.refresh_orchestrator_folders(run, "claude", list_chores=chores_at(("c2", c2)), **common)
    assert load(claude.roots_file)["roots"] == [claude.workspace, c2] == list(roots.write)
    assert Path(claude.settings_path).read_text(encoding="utf-8") == settings_before  # the glob covers c2

    agy = prepare_orchestrator_profile(run, "agy", agent_token=TOKEN, bridge_url=BRIDGE, list_chores=chores_at(), **common)
    before = agy_settings(agy)["permissions"]["allow"]
    orchestrator.refresh_orchestrator_folders(run, "agy", list_chores=chores_at(("c2", c2)), **common)
    after = agy_settings(agy)["permissions"]["allow"]
    assert set(after) - set(before) == {f"write_file({fwd(c2)})"}
    assert [g for g in before if g.startswith("mcp(")] == [g for g in after if g.startswith("mcp(")]
    orchestrator.refresh_orchestrator_folders(run, "agy", list_chores=chores_at(), **common)
    assert agy_settings(agy)["permissions"]["allow"] == before


# ---------------------------------------------------------------------------
# orchestrator_roots (decision 2)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_roots_drop_a_chore_checked_out_anywhere_else(tmp_path):
    wt_root = tmp_path / "wt"
    listed = chores_at(("c1", wt_root / "run-0001" / "chores" / "c1"), ("c2", tmp_path / "repo"),
                       ("c3", wt_root / "run-0002" / "chores" / "c3"), ("c4", wt_root / "run-0001" / "chores" / "c9"),
                       ("c5", wt_root / "run-0001" / "c5"))  # c5: the pre-issue-15 location
    roots = orchestrator_roots(a_run(tmp_path), runs_root=tmp_path / "runs", worktree_root=wt_root,
                               profiles_dir=str(tmp_path / "engines"), list_chores=listed)
    assert roots.write == (os.path.abspath(tmp_path / "runs" / "runs" / "run-0001" / "orchestrator"),
                           os.path.abspath(wt_root / "run-0001" / "chores" / "c1"))
    assert os.path.abspath(tmp_path / "repo") in roots.read  # the primary tree only ever read


@pytest.mark.medium
def test_roots_when_git_cant_list_the_chores_are_the_workspace_alone(tmp_path):
    def broken(run_id, *, repo):
        raise worktree.WorktreeError("git failed")

    roots = orchestrator_roots(a_run(tmp_path), runs_root=tmp_path / "runs", worktree_root=tmp_path / "wt",
                               profiles_dir=str(tmp_path / "engines"), list_chores=broken)
    assert roots.write == (os.path.abspath(tmp_path / "runs" / "runs" / "run-0001" / "orchestrator"),)


@pytest.mark.medium
def test_roots_of_a_run_with_no_repo(tmp_path):
    listed = chores_at(("c1", tmp_path / "wt" / "run-0001" / "c1"))
    roots = orchestrator_roots(a_run(tmp_path, repo=None), runs_root=tmp_path / "runs",
                               profiles_dir=str(tmp_path / "engines"), list_chores=listed)
    assert roots == AgentRoots(write=(os.path.abspath(tmp_path / "runs" / "runs" / "run-0001" / "orchestrator"),),
                               read=(os.path.abspath(tmp_path / "runs" / "runs" / "run-0001"),))
    assert listed.calls == []


@pytest.mark.medium
def test_roots_never_reach_the_profiles_or_another_run(tmp_path):
    # A repo that contains profiles_dir, and a runs root inside it: both are left out.
    profiles = tmp_path / "repo" / "engines"
    roots = orchestrator_roots(a_run(tmp_path), runs_root=profiles / "runs", worktree_root=tmp_path / "wt",
                               profiles_dir=str(profiles), list_chores=chores_at())
    assert roots.write == () and roots.read == (os.path.abspath(tmp_path / "wt" / "run-0001"),)
    with pytest.raises(ValueError):
        prepare_orchestrator_profile(a_run(tmp_path), "claude",
                                     engine_config=dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(profiles)),
                                     runs_root=profiles / "runs", worktree_root=tmp_path / "wt", list_chores=chores_at())
    ok = orchestrator_roots(a_run(tmp_path), runs_root=tmp_path / "runs", worktree_root=tmp_path / "wt",
                            profiles_dir=str(tmp_path / "engines"), list_chores=chores_at())
    for root in (*ok.write, *ok.read):
        assert "run-0002" not in root  # never another run's folders
        assert not inside(ledger.db_path(tmp_path / "runs"), root)  # never the ledger database
        assert not inside(root, tmp_path / "engines") and not inside(tmp_path / "engines", root)


def _git(cwd, *args):
    return subprocess.run([GIT, *args], cwd=str(cwd), check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout


def _real_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        _git(path, "config", key, value)
    (path / "README").write_text("r\n", encoding="utf-8")
    _git(path, "add", "README")
    _git(path, "commit", "-q", "-m", "init")
    return path


@pytest.mark.medium
@needs_git
def test_roots_with_a_real_chore_open_and_after_it_is_torn_down(tmp_path):
    repo = _real_repo(tmp_path / "repo")
    runs, wt_root = tmp_path / "runs", tmp_path / "wt"
    run = ledger.open_run("g", "claude", base_branch="main", repo=str(repo), runs_root=runs)
    handle = worktree.open_chore(run.run_id, repo=repo, base_branch="main", purpose="p",
                                 worktree_root=wt_root, runs_root=runs)
    assert worktree.list_chores(run.run_id, repo=repo) == [(handle.chore_id, Path(fwd(handle.path)))]
    roots = orchestrator_roots(run, runs_root=runs, worktree_root=wt_root, profiles_dir=str(tmp_path / "engines"))
    ws = os.path.abspath(runs / "runs" / run.run_id / "orchestrator")
    assert roots.write == (ws, os.path.abspath(handle.path))
    assert roots.read == (os.path.abspath(repo), os.path.abspath(wt_root / run.run_id),
                          os.path.abspath(runs / "runs" / run.run_id))
    other = ledger.open_run("g2", "claude", base_branch="main", repo=str(repo), runs_root=runs)
    assert worktree.list_chores(other.run_id, repo=repo) == []  # another run's chores aren't its

    result = worktree.teardown(run.run_id, handle.chore_id, repo=repo, runs_root=runs, worktree_root=wt_root)
    assert result.outcome == "removed", result.message
    assert worktree.list_chores(run.run_id, repo=repo) == []
    assert orchestrator_roots(run, runs_root=runs, worktree_root=wt_root,
                              profiles_dir=str(tmp_path / "engines")).write == (ws,)


# ---------------------------------------------------------------------------
# The start check's roots-file form (decision 5; faked run, no spawn)
# ---------------------------------------------------------------------------


class FakeRun:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        out = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": "r"}}).encode("utf-8")
        return subprocess.CompletedProcess(argv, 0, out, b"")


@pytest.mark.medium
def test_the_start_check_runs_the_roots_file_form(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_profiles, "_HOOK_CHECKS_PASSED", set())
    rf = str(tmp_path / "orch" / "roots.json")
    run = FakeRun()
    assert engine_profiles.check_claude_command_hook(roots_file=rf, run=run) is True
    [(argv, kwargs)] = run.calls
    assert argv == engine_profiles.claude_settings_hook_argv(agent_claude_settings(roots_file=rf))
    assert argv[2:] == ["--roots-file", fwd(rf)]
    payload = json.loads(kwargs["input"].decode("utf-8"))
    assert payload["cwd"] == os.path.dirname(os.path.abspath(rf))
    assert payload["tool_input"] == {"command": engine_profiles.HOOK_SELF_CHECK_COMMAND}
    # Cached per form: the roots-file pass covers roots-file checks, not the worker's --root form.
    assert engine_profiles.check_claude_command_hook(roots_file=str(tmp_path / "other.json"), run=run) is False
    assert engine_profiles.check_claude_command_hook(str(tmp_path), run=run) is True
    assert len(run.calls) == 2
    for bad in ({}, {"root": str(tmp_path), "roots_file": rf}):
        with pytest.raises(engine_profiles.CommandHookCheckError):
            engine_profiles.check_claude_command_hook(run=run, **bad)


# ---------------------------------------------------------------------------
# run_command for the orchestrator on AGY (decision 7)
# ---------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, *, cwd, env, timeout, keep_chars=None):
        self.calls.append({"argv": list(argv), "cwd": cwd})
        return CommandOutcome(0, "ran", "", False)


@pytest.fixture
def orch_env(tmp_path, request):
    from test_orchestration_tools_transport import _make

    env = _make(tmp_path)

    def done():
        env.tools.shutdown()
        env.sched.shutdown()
        env.sched.drain(5)

    request.addfinalizer(done)
    return env


def _orch_result(env, token, command, **args):
    from test_orchestration_tools_transport import _call

    response = _call(env, token, "run_command", {"command": command, **args})
    assert response.status_code == 200, response.text
    return response.json()["result"]


@pytest.mark.medium
@needs_git
def test_run_command_for_the_orchestrator_on_agy(orch_env, tmp_path, monkeypatch):
    from test_orchestration_tools_transport import _call

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("ls", "cat"):
        exe = bin_dir / (f"{name}.exe" if os.name == "nt" else name)
        exe.write_bytes(b"")
        if os.name != "nt":
            exe.chmod(0o755)
    git_dir = os.path.dirname(GIT)
    path_parts = [str(bin_dir), *(p for p in (git_dir, os.environ.get("PATH", "")) if p)]
    monkeypatch.setenv("PATH", os.pathsep.join(path_parts))
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setattr(ENGINE_CONFIG, "profiles_dir", str(tmp_path / "engines"))

    env = orch_env
    _real_repo(env.repo)
    run = env.sched.start_run("goal", repo=env.repo, engine="agy")
    claude_run = env.sched.start_run("goal", repo=env.repo, engine="claude")
    token = env.sched.issue_orchestrator_token(run.run_id)
    assert "run_command" in [s.name for s in env.tools.tools_for(token)]
    listed = env.client.get("/orch/tools", headers={"Authorization": f"Bearer {token}"}).json()["tools"]
    assert [t["name"] for t in listed] == list(tool_specs.ORCHESTRATOR_TOOLS)
    assert "run_command" not in [s.name for s in env.tools.tools_for(env.sched.issue_orchestrator_token(claude_run.run_id))]

    handle = worktree.open_chore(run.run_id, repo=env.repo, base_branch="main", purpose="p",
                                 worktree_root=env.sched.worktree_root, runs_root=env.root)
    ws = orchestrator.workspace_dir(run.run_id, runs_root=env.root)
    ws.mkdir(parents=True)
    runner = env.tools.command_runner = Recorder()

    # Relative cwds are the workspace's; the default is the workspace.
    result = _orch_result(env, token, "ls")
    assert "exit_code" in result, result
    assert result["exit_code"] == 0
    assert os.path.normcase(runner.calls[-1]["cwd"]) == os.path.normcase(os.path.abspath(ws))
    # An absolute cwd in a chore: a write command is allowed there.
    result = _orch_result(env, token, 'git commit -m "chore work"', cwd=str(handle.path))
    assert "exit_code" in result, result
    assert result["exit_code"] == 0
    assert runner.calls[-1]["argv"][1:] == ["commit", "-m", "chore work"]
    # In the primary tree: git log allowed, git commit denied.
    result = _orch_result(env, token, "git log --oneline", cwd=fwd(env.repo))
    assert "exit_code" in result, result
    assert result["exit_code"] == 0
    denied = _orch_result(env, token, "git commit -m x", cwd=str(env.repo))
    assert "folder you may only read" in denied["refused"]
    assert "outside the folders" in _orch_result(env, token, f"touch {fwd(env.repo)}/x")["refused"]
    result = _orch_result(env, token, f"cat {fwd(env.repo)}/README")
    assert "exit_code" in result, result
    assert result["exit_code"] == 0
    # Outside every folder: refused before the policy, as a denial event.
    for cwd in (str(tmp_path), "../..", str(env.sched.worktree_root), str(env.root / "runs" / claude_run.run_id)):
        assert "outside your folders" in _orch_result(env, token, "ls", cwd=cwd)["refused"], cwd
    result = _orch_result(env, token, "ls", cwd="..")  # its run folder: readable
    assert "exit_code" in result, result
    assert result["exit_code"] == 0
    assert "isn't a folder" in _orch_result(env, token, "ls", cwd="missing")["refused"]
    # The roots come from the ledger and git, never from the arguments.
    response = _call(env, token, "run_command", {"command": "ls", "roots": [str(tmp_path)]})
    assert response.status_code == 422 and response.json()["field"] == "roots"
    ran = len(runner.calls)
    events = [e.text for e in ledger.list_events(run.run_id, runs_root=env.root)
              if e.category == "tool" and e.text.startswith("orchestrator was denied run_command")]
    assert len(events) == 6 and all(token not in e for e in events)  # 2 by the policy, 4 cwds

    # A torn-down chore is no longer writable, at the very next call.
    assert worktree.teardown(run.run_id, handle.chore_id, repo=env.repo, runs_root=env.root,
                             worktree_root=env.sched.worktree_root).outcome == "removed"
    handle.path.mkdir(parents=True)  # even if the folder reappears
    assert "folder you may only read" in _orch_result(env, token, "git commit -m x", cwd=str(handle.path))["refused"]
    assert len(runner.calls) == ran

    # Only while the run is active.
    env.sched.stop_run(run.run_id)
    assert "the run is cancelled; no command runs now" in _orch_result(env, token, "ls")["refused"]
    assert len(runner.calls) == ran


# ---------------------------------------------------------------------------
# Imports
# ---------------------------------------------------------------------------


def test_the_orchestrator_module_is_qt_free():
    tree = ast.parse(Path(orchestrator.__file__).read_text(encoding="utf-8"))
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    assert not any(m.startswith(("PyQt", "src.cli_session", "src.orchestration.worker", "src.orchestration.mcp_tools",
                                 "src.orchestration.scheduler")) for m in mods), mods
