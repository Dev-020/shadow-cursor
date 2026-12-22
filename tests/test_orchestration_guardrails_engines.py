"""
#038 O5b step G2: the engines' guardrails (internal notes decisions 5-7).

- Claude: the app-owned settings file (engine_profiles.agent_claude_settings) in the worker
  profile, and the worker's command line (--restricted, --tools, --settings,
  --permission-prompts none; no --setting-sources, no --allowedTools).
- AGY: read/write grants on the worktree, never a command grant, the schema-folder grant only
  with a token.
- Denials as work-log events: a Claude `result`'s permission_denials, an AGY tool step in state
  ERROR; and AgySession logging an ERROR step as a denial instead of "never ran".

- Fix step F (S1): the command hook's start check (engine_profiles.check_claude_command_hook), and a
  Claude worker that doesn't start when it fails.

In-process except one run of tests/fake_worker.py with the real Claude worker flags, and the start
check's one real hook spawn per test process (shared with every fake Claude worker start). No real CLI.
Run: python -m pytest tests/test_orchestration_guardrails_engines.py
"""

import dataclasses
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import cli_session, engine_profiles
from src.cli_session import AgySession, CliTurn, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG, BridgeConfig
from src.engine_profiles import (
    agent_claude_settings,
    claude_rule_path,
    agy_mcp_schema_grant,
    agy_worker_workspace_grants,
    claude_worker_mcp_config_path,
    claude_worker_settings_path,
    prepare_agy_worker_profile,
    prepare_claude_worker_profile,
    worker_profile_dir,
)
from src.orchestration import command_hook, ledger, policy, tool_specs
from src.orchestration.models import RunRecord, TaskRecord, WorkerRecord
from src.orchestration.ports import PortSpec, WorkerEvents
from src.orchestration.worker import CLAUDE_WORKER_TOOLS, WorkerSession, WorkerStartError
from test_agy_session import Recorder
from test_orchestration_worker import FAKE_WORKER, RecordingEvents, spawn_worker_record

TOKEN = "tok-guardrails-secret-42"
HOOK_SCRIPT = os.path.abspath(command_hook.__file__)


def fwd(path) -> str:
    return os.path.abspath(str(path)).replace(os.sep, "/")


def engine_config(tmp_path):
    return dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))


def session_for(tmp_path, engine, token=None, *, run=None, worker=None, events=None, cls=WorkerSession, **kw):
    run = run or RunRecord(run_id="run-0001", goal="g")
    worker = worker or WorkerRecord(worker_id="w-run-0001-1", name="w", role="author", task_ids=["TASK-001"])
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    spec = PortSpec(run=run, worker=worker, tasks=[TaskRecord(id="TASK-001", title="t")],
                    worktree_path=str(worktree), engine=engine, agent_token=token)
    return cls(spec, events or WorkerEvents(), engine_config=engine_config(tmp_path), runs_root=tmp_path,
               bridge_config=BridgeConfig(host="127.0.0.1", port=40404), **kw)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def expected_settings(roots, mcp_rules):
    allow = []
    for r in roots:
        cr = claude_rule_path(r)
        allow.extend([f"Edit({cr}/**)", f"Write({cr}/**)"])
    allow.extend(mcp_rules)
    from src.settings_store import settings_path
    p = claude_rule_path(settings_path(os.environ))
    deny = [f"Read({p})", f"Edit({p})", f"Write({p})"]
    return {
        "permissions": {"defaultMode": "dontAsk", "allow": allow, "deny": deny},
        "hooks": {"PreToolUse": [{
            "matcher": "Bash|PowerShell",
            "hooks": [{"type": "command", "command": command_hook.hook_command(roots), "timeout": 30}],
        }]},
    }


# ---------------------------------------------------------------------------
# The settings builder (decision 5)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_agent_claude_settings_is_the_exact_role_neutral_shape(tmp_path):
    roots = [str(tmp_path / "a"), str(tmp_path / "b")]
    settings = agent_claude_settings(roots=roots, mcp_tools=["read_mail", "tell_orchestrator"])
    assert settings == expected_settings(
        roots, ["mcp__shadow-cursor__read_mail", "mcp__shadow-cursor__tell_orchestrator"])
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command.count("--root") == 2  # one per root
    expected_allow = []
    for r in roots:
        cr = claude_rule_path(r)
        expected_allow.extend([f"Edit({cr}/**)", f"Write({cr}/**)"])
    assert agent_claude_settings(roots=roots)["permissions"]["allow"] == expected_allow


@pytest.mark.medium
def test_agent_claude_settings_never_allows_the_shell_by_rule(tmp_path):
    """A hook that fails to start must still leave every command denied under dontAsk."""
    roots = [str(tmp_path)]
    settings = agent_claude_settings(roots=roots, mcp_tools=tool_specs.WORKER_TOOLS)
    expected_file_rules = {
        rule_type for r in roots for rule_type in (f"Edit({claude_rule_path(r)}/**)", f"Write({claude_rule_path(r)}/**)")
    }
    for rule in settings["permissions"]["allow"]:
        assert not rule.startswith(("Bash", "PowerShell"))
        if rule.startswith(("Edit(", "Write(")):
            assert rule in expected_file_rules
        else:
            assert "*" not in rule


def test_agent_claude_settings_refuses_no_roots():
    with pytest.raises(ValueError):
        agent_claude_settings(roots=[])


@pytest.mark.medium
def test_f19_worker_claude_settings_writes_absolute_rules_not_relative(tmp_path):
    roots = [str(tmp_path / "wt1"), str(tmp_path / "wt2")]
    settings = agent_claude_settings(roots=roots)
    allow = settings["permissions"]["allow"]
    assert "Edit(./**)" not in allow
    assert "Write(./**)" not in allow
    for r in roots:
        cr = claude_rule_path(r)
        assert f"Edit({cr}/**)" in allow
        assert f"Write({cr}/**)" in allow


# ---------------------------------------------------------------------------
# The worker profile's settings.json (decision 5)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_claude_worker_settings_file_with_a_token(tmp_path):
    session = session_for(tmp_path, "claude", TOKEN)
    env = session._prepare_environment()
    path = claude_worker_settings_path(session.config, session.worker_id)
    # #038 O6 decision 1: CLAUDE_CONFIG_DIR is the shared agents login; the settings stay in the
    # worker's own folder (was: path == <CLAUDE_CONFIG_DIR>/settings.json).
    assert env["CLAUDE_CONFIG_DIR"] == session.config.agents_claude_profile_dir
    assert Path(path).parent == Path(worker_profile_dir(session.config, "claude", session.worker_id))
    worktree = os.path.abspath(tmp_path / "worktree")
    assert not os.path.abspath(path).lower().startswith(worktree.lower() + os.sep)  # outside the worktree
    # G3: the rules are the Claude worker's tools, run_command (AGY's shell) not among them.
    assert load(path) == expected_settings(
        [worktree], [f"mcp__shadow-cursor__{n}" for n in tool_specs.worker_tools("claude")])
    assert "run_command" not in Path(path).read_text(encoding="utf-8")
    assert TOKEN not in Path(path).read_text(encoding="utf-8")


@pytest.mark.medium
def test_the_claude_worker_settings_file_without_a_token_has_no_mcp_rules(tmp_path):
    session = session_for(tmp_path, "claude", TOKEN)
    session._prepare_environment()
    session = session_for(tmp_path, "claude", None)  # the next start, without a token
    session._prepare_environment()
    path = claude_worker_settings_path(session.config, session.worker_id)
    assert load(path) == expected_settings([os.path.abspath(tmp_path / "worktree")], [])
    assert not os.path.exists(claude_worker_mcp_config_path(session.config, session.worker_id))


@pytest.mark.medium
def test_the_settings_file_is_rewritten_at_every_start(tmp_path):
    session = session_for(tmp_path, "claude", None)
    path = claude_worker_settings_path(session.config, session.worker_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions", "allow": ["Bash(*)"]},
                                      "hooks": {}}), encoding="utf-8")
    session._prepare_environment()
    assert load(path) == expected_settings([os.path.abspath(tmp_path / "worktree")], [])


@pytest.mark.medium
def test_the_hook_command_names_this_python_the_hook_and_the_worktree(tmp_path):
    session = session_for(tmp_path, "claude", TOKEN)
    session._prepare_environment()
    hook = load(claude_worker_settings_path(session.config, session.worker_id))["hooks"]["PreToolUse"][0]
    assert hook["matcher"] == "Bash|PowerShell"
    command = hook["hooks"][0]["command"]
    assert hook["hooks"][0]["type"] == "command"
    # Double quotes and forward slashes throughout, as in the O0 probe's settings.
    assert "\\" not in command
    assert shlex.split(command) == [fwd(sys.executable), fwd(HOOK_SCRIPT), "--root", fwd(tmp_path / "worktree")]
    assert command.startswith(f'"{fwd(sys.executable)}" "{fwd(HOOK_SCRIPT)}" --root "')


@pytest.mark.medium
def test_prepare_claude_worker_profile_takes_the_worktree_as_its_only_root(tmp_path):
    config = engine_config(tmp_path)
    prepare_claude_worker_profile(config, "w-1", str(tmp_path / "wt"), agent_token=TOKEN,
                                  bridge_url="http://127.0.0.1:1", tools=["read_mail"])
    settings = load(claude_worker_settings_path(config, "w-1"))
    assert settings == expected_settings([os.path.abspath(tmp_path / "wt")], ["mcp__shadow-cursor__read_mail"])


# ---------------------------------------------------------------------------
# The Claude worker's command line (decision 5)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_claude_worker_command_line(tmp_path):
    session = session_for(tmp_path, "claude", TOKEN)
    cmd = session._command()
    assert "--restricted" in cmd
    tools = cmd[cmd.index("--tools") + 1]
    assert tools == "Bash,Read,Edit,Write,Glob,Grep" == ",".join(CLAUDE_WORKER_TOOLS)
    assert "PowerShell" not in tools and "Task" not in tools
    settings = cmd[cmd.index("--settings") + 1]
    assert settings == claude_worker_settings_path(session.config, session.worker_id)
    assert Path(settings).parent == Path(worker_profile_dir(session.config, "claude", session.worker_id))
    assert cmd[cmd.index("--permission-prompts") + 1] == "none"
    # Removed: --setting-sources (replaced by --restricted), --allowedTools (moved into the settings).
    assert "--setting-sources" not in cmd and "--allowedTools" not in cmd
    # Kept.
    assert cmd[cmd.index("--mcp-config") + 1] == claude_worker_mcp_config_path(session.config, session.worker_id)
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence", "--max-turns"):
        assert flag in cmd
    assert TOKEN not in " ".join(cmd)


@pytest.mark.medium
def test_the_claude_worker_command_line_without_a_token(tmp_path):
    cmd = session_for(tmp_path, "claude", None)._command()
    assert "--restricted" in cmd and "--settings" in cmd and "--tools" in cmd
    assert cmd[cmd.index("--permission-prompts") + 1] == "none"
    assert "--mcp-config" not in cmd and "--allowedTools" not in cmd and "--setting-sources" not in cmd


@pytest.mark.medium
def test_project_settings_written_into_the_worktree_are_never_used(tmp_path):
    session = session_for(tmp_path, "claude", TOKEN)
    project = tmp_path / "worktree" / ".claude"
    project.mkdir()
    for name in ("settings.json", "settings.local.json"):
        (project / name).write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions",
                                                                 "allow": ["Bash(*)"]}}), encoding="utf-8")
    session._prepare_environment()
    cmd = session._command()
    settings_text = Path(claude_worker_settings_path(session.config, session.worker_id)).read_text(encoding="utf-8")
    for text in (" ".join(cmd), settings_text):
        assert ".claude/settings" not in text.replace("\\", "/")
        assert "bypassPermissions" not in text and "Bash(*)" not in text


@pytest.mark.medium
def test_the_fake_worker_accepts_the_real_flags_and_denials_become_events(tmp_path):
    """One real spawn: tests/fake_worker.py with WorkerSession's real Claude arguments (it refuses
    an unknown flag and needs the settings file written before the spawn), scripted to report two
    denials in its result."""
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "DENY_TASK", runs_root=tmp_path)
    record = spawn_worker_record(tmp_path, run, task, f"w-{run.run_id}-1")

    class RealFlagsFakeWorker(WorkerSession):
        def _command(self):
            return [sys.executable, FAKE_WORKER, *super()._command()[1:]]

    events = RecordingEvents()
    session = session_for(tmp_path, "claude", TOKEN, run=run, worker=record, events=events, cls=RealFlagsFakeWorker)
    rec = Recorder(session.signals)
    try:
        session.start()
        events.wait_for("on_started")
        session.submit("Task: DENY_TASK")
        events.wait_for("on_turn_ended")
        assert events.of("on_turn_ended") == [("I was not allowed to.", None)]
    finally:
        session.stop()
    denials = [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path)
               if e.category == "tool" and "was denied" in e.text]
    assert denials == [
        f"{session.worker_id} was denied Bash: curl http://example.invalid",
        f"{session.worker_id} was denied Write: C:/outside/x.txt",
    ]
    assert not rec.of("error")


# ---------------------------------------------------------------------------
# AGY grants (decision 6)
# ---------------------------------------------------------------------------


def agy_allow(env):
    return load(Path(env["USERPROFILE"]) / ".gemini" / "antigravity-cli" / "settings.json")["permissions"]["allow"]


@pytest.mark.medium
def test_agy_worker_grants_read_and_write_of_the_worktree(tmp_path):
    session = session_for(tmp_path, "agy", None)
    allow = agy_allow(session._prepare_environment())
    worktree = fwd(tmp_path / "worktree")
    assert allow == [f"read_file({worktree})", f"write_file({worktree})"] == agy_worker_workspace_grants(str(tmp_path / "worktree"))


@pytest.mark.medium
def test_agy_worker_schema_grant_only_with_a_token(tmp_path):
    session = session_for(tmp_path, "agy", TOKEN)
    env = session._prepare_environment()
    home = env["USERPROFILE"]
    schemas = f"read_file({fwd(Path(home) / '.gemini' / 'antigravity-cli' / 'mcp')})"
    assert agy_mcp_schema_grant(home) == schemas
    worktree = fwd(tmp_path / "worktree")
    # G3: the MCP grants are from worker_tools("agy"), run_command included.
    assert agy_allow(env) == [f"read_file({worktree})", f"write_file({worktree})", schemas] + [
        f"mcp(shadow-cursor/{n})" for n in tool_specs.worker_tools("agy")]
    assert "mcp(shadow-cursor/run_command)" in agy_allow(env)
    # The token's own file is never granted.
    assert not any("mcp_config" in g or g.endswith("/config)") for g in agy_allow(env))

    env = session_for(tmp_path, "agy", None)._prepare_environment()
    assert schemas not in agy_allow(env)


@pytest.mark.medium
@pytest.mark.parametrize("token", [None, TOKEN])
def test_agy_worker_never_gets_a_command_grant(tmp_path, token):
    """Not from the builder, and not left over from anything an earlier write put in the files."""
    config = engine_config(tmp_path)
    home = Path(worker_profile_dir(config, "agy", "w-1"))
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ".gemini" / "antigravity-cli" / "settings.json").write_text(json.dumps(
        {"permissions": {"allow": ["command(*)"], "ask": ["command(git push)"]}, "other": 1}), encoding="utf-8")
    (home / ".gemini" / "config" / "config.json").write_text(json.dumps(
        {"userSettings": {"globalPermissionGrants": ["command(*)"]}}), encoding="utf-8")
    prepare_agy_worker_profile(config, "w-1", str(tmp_path / "worktree"), agent_token=token,
                               bridge_url="http://127.0.0.1:1", tools=tool_specs.WORKER_TOOLS)
    for path in (home / ".gemini" / "antigravity-cli" / "settings.json", home / ".gemini" / "config" / "config.json"):
        assert "command(" not in path.read_text(encoding="utf-8")
    assert load(home / ".gemini" / "antigravity-cli" / "settings.json")["other"] == 1  # the CLI's own keys stay


# ---------------------------------------------------------------------------
# Denials as work-log events (decision 7), in-process
# ---------------------------------------------------------------------------


def attach(session):
    proc = object()
    session.proc = proc
    session.current = CliTurn(context=TurnContext(prompt="x"))
    return proc


def denial_events(tmp_path, run):
    return [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path) if e.category == "tool"]


@pytest.mark.medium
def test_a_claude_result_records_one_event_per_denial_once(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    session = session_for(tmp_path, "claude", TOKEN, run=run)
    proc = attach(session)
    long_command = "grep -r " + "x" * 300
    result = {"type": "result", "subtype": "success", "is_error": False, "result": "ok", "permission_denials": [
        {"tool_name": "Bash", "tool_use_id": "a", "tool_input": {"command": long_command}},
        {"tool_name": "Edit", "tool_use_id": "b", "tool_input": {"file_path": "C:/elsewhere/f.py"}},
        {"tool_name": "mcp__shadow-cursor__spawn_worker", "tool_use_id": "c", "tool_input": {"task_ids": ["T"]}},
        "not a dict",
    ]}
    try:
        session._handle_event(proc, result)
        session.current = CliTurn(context=TurnContext(prompt="y"))
        # A later result repeating an earlier denial doesn't record it again.
        session._handle_event(proc, dict(result, permission_denials=result["permission_denials"][:1] + [
            {"tool_name": "Bash", "tool_use_id": "d", "tool_input": {"command": "curl x"}}]))
    finally:
        session.proc = None
    wid = session.worker_id
    assert denial_events(tmp_path, run) == [
        f"{wid} was denied Bash: {long_command[:120]}",
        f"{wid} was denied Edit: C:/elsewhere/f.py",
        f"{wid} was denied mcp__shadow-cursor__spawn_worker",
        f"{wid} was denied Bash: curl x",
    ]
    assert all(TOKEN not in t for t in denial_events(tmp_path, run))


@pytest.mark.medium
def test_a_claude_result_without_denials_records_none(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    session = session_for(tmp_path, "claude", None, run=run)
    proc = attach(session)
    try:
        session._handle_event(proc, {"type": "result", "subtype": "success", "result": "ok", "permission_denials": []})
        session.current = CliTurn(context=TurnContext(prompt="y"))
        session._handle_event(proc, {"type": "result", "subtype": "success", "result": "ok"})
    finally:
        session.proc = None
    assert denial_events(tmp_path, run) == []


DENIED_MESSAGE = ('permission check failed for write_file "C:/outside/x.txt": user denied permission for '
                  'write_file(C:/outside/x.txt)\nDo not attempt to circumvent this denial by rephrasing the command.')


@pytest.mark.medium
def test_an_agy_error_step_records_a_denial_event(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    events = RecordingEvents()
    session = session_for(tmp_path, "agy", TOKEN, run=run, events=events)
    proc = attach(session)

    def step(**fields):
        session._handle_event(proc, {"event": "step_update", "step_update": fields})

    try:
        step(step_index=4, step_type="tool", state="ACTIVE", tool_name="write_to_file")
        error = {"error": {"message": DENIED_MESSAGE}}
        step(step_index=4, step_type="tool", state="ERROR", tool_name="write_to_file", tool_info=error)
        step(step_index=4, step_type="tool", state="ERROR", tool_name="write_to_file", tool_info=error)  # repeated
        # An ERROR that isn't a permission problem (the 180 s MCP timeout, note 21 §6) is no denial.
        step(step_index=5, step_type="tool", state="ACTIVE", tool_name="call_mcp_tool")
        step(step_index=5, step_type="tool", state="ERROR", tool_name="call_mcp_tool",
             tool_info={"error": {"message": 'MCP tool call to server "x" timed out after 3m0s'}})
    finally:
        session.proc = None
    texts = denial_events(tmp_path, run)
    assert [t for t in texts if "was denied" in t] == [
        f"{session.worker_id} was denied write_to_file: " + DENIED_MESSAGE.splitlines()[0][:120]]
    assert "Do not attempt" not in " ".join(texts)  # the first line only
    assert events.of("on_tool_call") == [("write_to_file",), ("call_mcp_tool",)]


# ---------------------------------------------------------------------------
# AgySession logs an ERROR step as denied (decision 7; the one frontline change)
# ---------------------------------------------------------------------------


def agy_session(tmp_path):
    config = dataclasses.replace(ENGINE_CONFIG, workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"))
    session = AgySession(EngineSignals(), config)
    rec = Recorder(session.signals)
    proc = attach(session)
    return session, rec, proc


@pytest.mark.medium
def test_agy_session_logs_an_error_step_as_a_permission_denial(tmp_path, capfd):
    session, rec, proc = agy_session(tmp_path)
    try:
        session._handle_event(proc, {"event": "step_update", "step_update": {
            "step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "write_to_file",
            "tool_info": {"parameters": {}}}})
        session._handle_event(proc, {"event": "step_update", "step_update": {
            "step_index": 1, "step_type": "tool", "state": "ERROR", "tool_name": "write_to_file",
            "tool_info": {"error": {"message": DENIED_MESSAGE}}}})
        assert session.current.unfinished_tools == {}
        session._handle_event(proc, {"event": "result", "result": {"status": "SUCCESS", "response": ""}})
    finally:
        session.proc = None
    out = capfd.readouterr().out
    assert "agy: PERMISSION DENIED (tool error, write_to_file): permission check failed for write_file" in out
    assert "never ran" not in out
    # The empty answer still says which tool was blocked, as it did while the step stayed unfinished.
    assert [text for text, _ in rec.of("error")] == ["AGY tried to use write_to_file, which Shadow Cursor blocks."]


@pytest.mark.medium
def test_agy_session_logs_a_non_permission_error_step_as_a_tool_error(tmp_path, capfd):
    session, rec, proc = agy_session(tmp_path)
    try:
        session._handle_event(proc, {"event": "step_update", "step_update": {
            "step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "call_mcp_tool",
            "tool_info": {"parameters": {}}}})
        session._handle_event(proc, {"event": "step_update", "step_update": {
            "step_index": 1, "step_type": "tool", "state": "ERROR", "tool_name": "call_mcp_tool",
            "tool_info": {"error": {"message": "timed out after 3m0s"}}}})
        session._handle_event(proc, {"event": "result", "result": {"status": "SUCCESS", "response": "It timed out."}})
    finally:
        session.proc = None
    out = capfd.readouterr().out
    assert "agy:   tool error (call_mcp_tool): timed out after 3m0s" in out
    assert "PERMISSION DENIED" not in out and "never ran" not in out
    assert [text for text, _ in rec.of("done")] == ["It timed out."]


# ---------------------------------------------------------------------------
# The command hook's start check (fix step F, S1)
# ---------------------------------------------------------------------------


class FakeRun:
    """Stands in for subprocess.run in check_claude_command_hook: records each call, then answers
    `answer` (a CompletedProcess's stdout), raises `raises`, or exits with `code`."""

    def __init__(self, answer="deny", *, raises=None, code=0, stdout=None):
        self.calls = []
        self.raises, self.code = raises, code
        self.stdout = stdout if stdout is not None else json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": answer,
            "permissionDecisionReason": "r"}}).encode("utf-8")

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.code, self.stdout, b"")


@pytest.fixture
def fresh_hook_checks(monkeypatch):
    """An empty pass cache for tests that fake the hook's run (the process-wide one is left alone)."""
    monkeypatch.setattr(engine_profiles, "_HOOK_CHECKS_PASSED", set())


@pytest.mark.medium
def test_the_start_check_runs_the_settings_hook_on_a_known_bad_command(tmp_path, fresh_hook_checks):
    run = FakeRun()
    assert engine_profiles.check_claude_command_hook(str(tmp_path / "wt"), run=run) is True
    [(argv, kwargs)] = run.calls
    settings = agent_claude_settings(roots=[os.path.abspath(tmp_path / "wt")])
    assert argv == engine_profiles.claude_settings_hook_argv(settings)
    assert argv == [fwd(sys.executable), fwd(HOOK_SCRIPT), "--root", fwd(tmp_path / "wt")]
    payload = json.loads(kwargs["input"].decode("utf-8"))
    assert payload == {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": os.path.abspath(tmp_path / "wt"),
                       "tool_input": {"command": engine_profiles.HOOK_SELF_CHECK_COMMAND}}
    assert kwargs["timeout"] == engine_profiles.HOOK_SELF_CHECK_TIMEOUT_SEC <= 5
    # The command is one the policy denies wherever the check runs.
    verdict = policy.check_command(engine_profiles.HOOK_SELF_CHECK_COMMAND, roots=[str(tmp_path)], cwd=str(tmp_path))
    assert not verdict.allowed and "not on the allowlist" in verdict.reason
    # A pass is cached for the process: other workers, other worktrees, no second run.
    assert engine_profiles.check_claude_command_hook(str(tmp_path / "other"), run=run) is False
    assert len(run.calls) == 1


@pytest.mark.medium
@pytest.mark.parametrize("run, why", [
    (FakeRun(raises=subprocess.TimeoutExpired(["hook"], 5)), "gave no answer within 5 s"),
    (FakeRun(raises=FileNotFoundError(2, "No such file")), "could not start: No such file"),
    (FakeRun("allow"), "answered 'allow' for a command it must deny"),
    (FakeRun(code=1), "exited with code 1"),
    (FakeRun(stdout=b""), "isn't a hook decision"),
    (FakeRun(stdout=b"Traceback (most recent call last):"), "isn't a hook decision"),
])
def test_a_failing_start_check_raises_and_caches_nothing(tmp_path, fresh_hook_checks, run, why):
    with pytest.raises(engine_profiles.CommandHookCheckError) as err:
        engine_profiles.check_claude_command_hook(str(tmp_path), run=run)
    assert why in str(err.value)
    assert engine_profiles._HOOK_CHECKS_PASSED == set()
    with pytest.raises(engine_profiles.CommandHookCheckError):  # tried again at the next start
        engine_profiles.check_claude_command_hook(str(tmp_path), run=run)
    assert len(run.calls) == 2


@pytest.mark.medium
def test_a_failing_start_check_refuses_the_claude_worker(tmp_path, monkeypatch):
    """No spawn: the injected check fails, and start() raises before any process exists."""
    seen = []

    def failing(root):
        seen.append(root)
        raise engine_profiles.CommandHookCheckError("the command hook gave no answer within 5 s")

    monkeypatch.setattr(cli_session.subprocess, "Popen", lambda *a, **k: pytest.fail("a process was spawned"))
    session = session_for(tmp_path, "claude", TOKEN, hook_check=failing)
    with pytest.raises(WorkerStartError) as err:
        session.start()
    text = str(err.value)
    assert "the command hook failed its start check" in text and "gave no answer within 5 s" in text
    assert session.worker_id in text and TOKEN not in text
    assert seen == [str(tmp_path / "worktree")]
    assert session.proc is None

    def broken(root):
        raise RuntimeError(f"boom {TOKEN}")

    with pytest.raises(WorkerStartError) as err:
        session_for(tmp_path, "claude", TOKEN, hook_check=broken).start()
    assert "the check failed (RuntimeError)" in str(err.value) and TOKEN not in str(err.value)


@pytest.mark.medium
def test_the_start_check_is_the_default_and_claude_only(tmp_path, monkeypatch):
    assert session_for(tmp_path, "claude", None)._hook_check is engine_profiles.check_claude_command_hook
    starts = []
    monkeypatch.setattr(cli_session.BaseCliSession, "start", lambda self: starts.append(self.engine))
    seen = []
    agy = session_for(tmp_path, "agy", TOKEN, hook_check=seen.append)
    agy.ready_on_spawn = False
    agy.start()
    assert seen == [] and starts == ["agy"]


@pytest.mark.medium
def test_the_real_start_check_passes_once_per_process(tmp_path):
    """The suite's one spawn for the start check (shared with every fake Claude worker start: the
    pass is cached per process, so whichever runs first pays it)."""
    engine_profiles.check_claude_command_hook(str(tmp_path))
    key = (os.path.normcase(os.path.abspath(sys.executable)), os.path.normcase(HOOK_SCRIPT))
    assert key in engine_profiles._HOOK_CHECKS_PASSED
    assert engine_profiles.check_claude_command_hook(str(tmp_path / "again")) is False
