"""
#038 O6 step R2 (internal notes decision 8): `OrchestratorSession`, the
orchestrator's `WorkerPort`, against tests/fake_worker.py and tests/fake_agy.py -- the command line
for both engines, the start check refusing a start, no auto-restart, the transcript file -- and
what it shares with a worker through `worker.AgentSession` (the not-signed-in report, denials,
GIT_OPTIONAL_LOCKS in every session's environment).

No real CLI, no real hook spawn (the start check is injected), and no real profiles: every
profiles_dir and runs root is a temp dir.
Run: python -m pytest tests/test_orchestration_orchestrator_session.py
"""

import dataclasses
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import cli_session, engine_profiles
from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG, BridgeConfig
from src.engine_profiles import AGENTS_LOGIN_COMMAND, CLAUDE_AGENT_TOOLS
from src.orchestration import ledger, mcp_tools, orchestrator
from src.orchestration.orchestrator import OrchestratorSpec
from src.orchestration import orchestrator_session as orchestrator_session_module
from src.orchestration.orchestrator_session import OrchestratorSession, OrchestratorStartError
from src.orchestration.ports import WorkerPort
from src.orchestration.worker import AGENT_GIT_ENV, AgentSession, WorkerSession
from test_orchestration_worker import FAKE_WORKER, RecordingEvents, make_spec
from test_agy_session import FAKE_AGY

pytestmark = pytest.mark.medium

TOKEN = "tok-orchestrator-session-secret-91"
BRIDGE = BridgeConfig(host="127.0.0.1", port=40404)


def no_chores(run_id, *, repo):
    return []


class FakeClaudeOrchestrator(OrchestratorSession):
    """The real command line with the fake worker as the program, so its flags are checked."""

    def _command(self):
        real = super()._command()
        return [sys.executable, FAKE_WORKER, *real[1:]]


class FakeAgyOrchestrator(OrchestratorSession):
    def _command(self):
        super()._command()
        return [sys.executable, FAKE_AGY]


class HookCheck:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error is not None:
            raise self.error


def make_session(tmp_path, *, engine="claude", cls=FakeClaudeOrchestrator, goal="g", config=None, hook=None,
                 events=None):
    runs = tmp_path / "runs"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    run = ledger.open_run(goal, engine, base_branch="main", repo=str(repo), runs_root=runs)
    spec = OrchestratorSpec(run=run, engine=engine, runs_root=runs, worktree_root=str(tmp_path / "wt"),
                            agent_token=TOKEN, list_chores=no_chores)
    events = events or RecordingEvents()
    hook = hook if hook is not None else HookCheck()
    session = cls(
        spec, events, config=config or ORCHESTRATION_CONFIG,
        engine_config=dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines")),
        bridge_config=BRIDGE, hook_check=hook,
    )
    return session, events, hook, run


def transcript_lines(session):
    path = Path(session.transcript_path())
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# ---------------------------------------------------------------------------
# The port and its command line
# ---------------------------------------------------------------------------


def test_the_session_is_a_port_that_never_restarts_and_shares_the_worker_base(tmp_path):
    session, *_ = make_session(tmp_path, cls=OrchestratorSession)
    assert isinstance(session, WorkerPort) and isinstance(session, AgentSession)
    assert issubclass(WorkerSession, AgentSession)
    assert session.auto_restart is False
    assert session.config.turn_timeout_sec == ORCHESTRATION_CONFIG.orchestrator_turn_timeout_sec == 900.0
    assert TOKEN not in repr(session.spec)
    with pytest.raises(ValueError):
        OrchestratorSession(dataclasses.replace(session.spec, engine="gpt"), RecordingEvents())


def test_the_claude_command_line(tmp_path):
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    session.profile = orchestrator.prepare_orchestrator_profile(
        run, "claude", engine_config=session.config, runs_root=session.spec.runs_root,
        worktree_root=session.spec.worktree_root, agent_token=TOKEN, bridge_url=BRIDGE.url, list_chores=no_chores,
    )
    cmd = session._command()
    profile_dir = engine_profiles.orchestrator_profile_dir(session.config, "claude", run.run_id)
    assert cmd[:10] == [session.config.claude_bin, "-p", "--input-format", "stream-json", "--output-format",
                        "stream-json", "--verbose", "--model", ORCHESTRATION_CONFIG.orchestrator_claude_model, "--effort"]
    assert cmd[11:] == orchestrator.claude_orchestrator_flags(session.profile)
    assert cmd[cmd.index("--tools") + 1] == ",".join(CLAUDE_AGENT_TOOLS)
    assert Path(cmd[cmd.index("--settings") + 1]).parent == Path(profile_dir)
    assert Path(cmd[cmd.index("--mcp-config") + 1]).parent == Path(profile_dir)
    add_dirs = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--add-dir"]
    assert add_dirs == list(session.profile.roots.read) and len(add_dirs) == 3
    assert "--max-turns" not in cmd and "--restricted" in cmd
    assert TOKEN not in " ".join(cmd)
    assert session._workspace_dir() == session.profile.workspace == os.path.abspath(
        tmp_path / "runs" / "runs" / run.run_id / "orchestrator")


def test_the_agy_command_line_is_the_workers(tmp_path):
    session, _, _, run = make_session(tmp_path, engine="agy", cls=OrchestratorSession)
    session.profile = orchestrator.prepare_orchestrator_profile(
        run, "agy", engine_config=session.config, runs_root=session.spec.runs_root,
        worktree_root=session.spec.worktree_root, list_chores=no_chores,
    )
    worker = WorkerSession(make_spec(run, [], engine="agy"), RecordingEvents(), engine_config=session.config)
    # The same command line but for the model, each role's own (live check, issue 17)
    ours, theirs = session._command(), worker._command()
    i = ours.index("--model")
    assert ours[:i + 1] + ours[i + 2:] == theirs[:i + 1] + theirs[i + 2:]
    assert (ours[i + 1], theirs[i + 1]) == (ORCHESTRATION_CONFIG.orchestrator_agy_model, ORCHESTRATION_CONFIG.worker_agy_model)


def test_a_claude_turn_with_the_real_flags_writes_the_transcript(tmp_path):
    session, events, hook, run = make_session(tmp_path)
    try:
        session.start()
        events.wait_for("on_started")
        assert session.submit("THE BRIEF")
        events.wait_for("on_turn_ended")
    finally:
        session.stop()
    assert events.of("on_turn_ended") == [("Fixed the import and reran the build; it passes now.", None)]
    # The start check ran on the roots-file form, against the profile's roots file.
    assert hook.calls == [((), {"roots_file": session.profile.roots_file})]
    lines = transcript_lines(session)
    assert lines[0]["type"] == "shadow_cursor_session" and lines[0]["run_id"] == run.run_id
    assert lines[0]["engine"] == "claude" and lines[0]["agent"] == "orchestrator"
    assert [line.get("type") for line in lines[1:]][-1] == "result"
    assert Path(session.transcript_path()) == tmp_path / "runs" / "runs" / run.run_id / "transcripts" / "orchestrator.jsonl"
    text = Path(session.transcript_path()).read_text(encoding="utf-8")
    assert TOKEN not in text
    events_text = " ".join(e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path / "runs"))
    assert "orchestrator started" in events_text and "orchestrator used Bash" in events_text
    assert TOKEN not in events_text


def test_the_transcript_is_appended_across_sessions_with_a_header_each(tmp_path):
    first, events, _, run = make_session(tmp_path)
    try:
        first.start()
        events.wait_for("on_started")
        first.submit("one")
        events.wait_for("on_turn_ended")
    finally:
        first.stop()
    events2 = RecordingEvents()
    second = FakeClaudeOrchestrator(
        first.spec, events2, engine_config=dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines")),
        bridge_config=BRIDGE, hook_check=HookCheck(),
    )
    try:
        second.start()
        events2.wait_for("on_started")
        second.submit("two")
        events2.wait_for("on_turn_ended")
    finally:
        second.stop()
    headers = [line for line in transcript_lines(first) if line.get("type") == "shadow_cursor_session"]
    assert len(headers) == 2
    assert len([line for line in transcript_lines(first) if line.get("type") == "result"]) == 2


def test_an_agy_turn_against_the_fake_agy(tmp_path):
    session, events, hook, run = make_session(tmp_path, engine="agy", cls=FakeAgyOrchestrator)
    try:
        session.start()
        events.wait_for("on_started")
        session.submit("hello")
        events.wait_for("on_turn_ended")
    finally:
        session.stop()
    assert hook.calls == []  # the command hook is Claude's
    assert events.of("on_turn_ended") == [("echo: hello [POINT:1,2:thing]", None)]
    home = engine_profiles.orchestrator_profile_dir(session.config, "agy", run.run_id)
    seen = json.loads((Path(session.profile.workspace) / "fake_agy_env.json").read_text(encoding="utf-8"))
    assert seen["USERPROFILE"] == home
    assert transcript_lines(session)[0]["engine"] == "agy"


# ---------------------------------------------------------------------------
# The start check, no auto-restart
# ---------------------------------------------------------------------------


def test_a_failing_start_check_refuses_the_start(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_session.subprocess, "Popen", lambda *a, **k: pytest.fail("a process was spawned"))
    hook = HookCheck(engine_profiles.CommandHookCheckError("the command hook gave no answer within 5 s"))
    session, events, _, _ = make_session(tmp_path, hook=hook)
    with pytest.raises(OrchestratorStartError) as err:
        session.start()
    text = str(err.value)
    assert "the command hook failed its start check" in text and "gave no answer within 5 s" in text
    assert TOKEN not in text and session.proc is None and events.calls == []
    # The profile was written first (the roots file the check names exists).
    assert hook.calls == [((), {"roots_file": session.profile.roots_file})]
    assert os.path.isfile(session.profile.roots_file)


def test_a_profile_that_cant_be_written_refuses_the_start(tmp_path, monkeypatch):
    session, _, hook, _ = make_session(tmp_path)

    def broken(*a, **k):
        raise OSError(f"disk full {TOKEN}")

    monkeypatch.setattr("src.orchestration.orchestrator_session.prepare_orchestrator_profile", broken)
    with pytest.raises(OrchestratorStartError) as err:
        session.start()
    assert "its profile couldn't be written" in str(err.value) and TOKEN not in str(err.value)
    assert hook.calls == []


def test_an_exit_is_reported_once_and_the_session_never_restarts(tmp_path):
    session, events, _, _ = make_session(tmp_path)
    session.start()
    events.wait_for("on_started")
    session.submit("EXIT_TASK")
    events.wait_for("on_process_exit")
    assert events.of("on_process_exit") == [("exit",)]
    assert session.submit("again") is False
    assert session.proc is None and session.pid() is None
    with pytest.raises(OrchestratorStartError):
        session.start()
    session.stop()


def test_an_explicit_stop_sends_no_events(tmp_path):
    session, events, _, _ = make_session(tmp_path)
    session.start()
    events.wait_for("on_started")
    session.submit("HANG_TASK")
    events.wait_for("on_stream_line")
    assert isinstance(session.pid(), int)
    before = list(events.calls)
    session.stop()
    assert session.pid() is None
    assert "on_process_exit" not in [c[0] for c in events.calls[len(before):]]


# ---------------------------------------------------------------------------
# What the base shares: not signed in, denials, GIT_OPTIONAL_LOCKS
# ---------------------------------------------------------------------------


def _attach(session):
    proc = object()
    session.proc = proc
    session.current = cli_session.CliTurn(context=cli_session.TurnContext(prompt="x"))
    return proc


def test_not_logged_in_reaches_the_orchestrators_run_too(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_profiles, "_AGENTS_LOGIN_NOTICE_SENT", False)
    session, events, _, run = make_session(tmp_path, cls=OrchestratorSession)
    proc = _attach(session)
    try:
        session._handle_event(proc, {"type": "result", "subtype": "success", "is_error": True,
                                     "result": "Not logged in · Please run /login"})
    finally:
        session.proc = None
    runs = tmp_path / "runs"
    errors = [e.text for e in ledger.list_events(run.run_id, runs_root=runs) if e.category == "error"]
    assert errors == [f"orchestrator: {engine_profiles.AGENTS_NOT_LOGGED_IN_NOTICE}"]
    [notice] = ledger.list_notifications(run.run_id, runs_root=runs)
    assert notice.urgency == "urgent" and AGENTS_LOGIN_COMMAND in notice.text
    assert events.of("on_turn_ended") == [(None, "Not logged in · Please run /login")]


def test_a_denial_is_recorded_as_the_orchestrators(tmp_path):
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    proc = _attach(session)
    try:
        session._handle_event(proc, {"type": "result", "subtype": "success", "is_error": False, "result": "no",
                                     "permission_denials": [{"tool_name": "Bash", "tool_use_id": "a",
                                                             "tool_input": {"command": "git commit -m x"}}]})
    finally:
        session.proc = None
    texts = [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path / "runs") if e.category == "tool"]
    assert texts == ["orchestrator was denied Bash: git commit -m x"]


def test_every_orchestration_session_and_run_command_run_without_optional_git_locks(tmp_path):
    assert AGENT_GIT_ENV == {"GIT_OPTIONAL_LOCKS": "0"}
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    session.profile = orchestrator.prepare_orchestrator_profile(
        run, "claude", engine_config=session.config, runs_root=session.spec.runs_root,
        worktree_root=session.spec.worktree_root, list_chores=no_chores,
    )
    assert session._prepare_environment()["GIT_OPTIONAL_LOCKS"] == "0"
    session.stop()
    agy, _, _, agy_run = make_session(tmp_path / "agy", engine="agy", cls=OrchestratorSession)
    agy.profile = orchestrator.prepare_orchestrator_profile(
        agy_run, "agy", engine_config=agy.config, runs_root=agy.spec.runs_root,
        worktree_root=agy.spec.worktree_root, list_chores=no_chores,
    )
    assert agy._prepare_environment()["GIT_OPTIONAL_LOCKS"] == "0"
    agy.stop()
    engine_config = dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
    for engine in ("claude", "agy"):
        worker = WorkerSession(make_spec(run, [], engine=engine, worktree=tmp_path / "wt"), RecordingEvents(),
                               engine_config=engine_config)
        assert worker._prepare_environment()["GIT_OPTIONAL_LOCKS"] == "0"
    assert mcp_tools.command_env({"PATH": "x"})["GIT_OPTIONAL_LOCKS"] == "0"


# ---------------------------------------------------------------------------
# Replies in Chat (live check, issue 8)
# ---------------------------------------------------------------------------


def _turn_ends(session, text, *, is_error=False):
    proc = _attach(session)
    try:
        session._handle_event(proc, {"type": "result", "subtype": "success", "is_error": is_error, "result": text})
    finally:
        session.proc = None


def _chat(run, tmp_path):
    return [(m.sender, m.role, m.text) for m in ledger.list_messages(run.run_id, runs_root=tmp_path / "runs")
            if m.channel == "run"]


def _user_mail(run, tmp_path, body, *, read=False):
    runs = tmp_path / "runs"
    mail = ledger.file_mail(run.run_id, ledger.USER_SENDER, "orchestrator", "note", body, runs_root=runs)
    ledger.mark_delivered(run.run_id, "orchestrator", mail.id, runs_root=runs)
    if read:
        ledger.mark_read(run.run_id, "orchestrator", mail.id, runs_root=runs)
    return mail


def test_the_first_turn_and_turns_that_dealt_with_the_users_mail_reply_in_chat(tmp_path):
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    earlier = _user_mail(run, tmp_path, "answered by an earlier session", read=True)
    session._answered_mail = session._user_mail_seen()  # what start() records
    assert earlier.id in session._answered_mail

    _turn_ends(session, "the API timed out", is_error=True)  # an error posts nothing, the first stays pending
    _turn_ends(session, "Planned 3 tasks and started 3 workers.")  # the first turn: the hand-off's answer
    _turn_ends(session, "Approved w-1.")  # no new mail from the user: stays in the transcript
    _user_mail(run, tmp_path, "Status update please.")
    _turn_ends(session, "Two of three tasks are merged.")
    _turn_ends(session, "Waiting.")  # that mail is answered already
    _user_mail(run, tmp_path, "Also add a docstring.", read=True)
    _turn_ends(session, "  Relayed to the words worker.  ")
    _turn_ends(session, "x" * (orchestrator_session_module.REPLY_MAX_CHARS + 50))

    assert _chat(run, tmp_path) == [
        # #038 O7 (decision 8): mail from the user is mirrored on the run channel (it was `mail`
        # before O7), so the user's own lines sit between the replies in the Run room
        ("user", "agent", "answered by an earlier session"),
        # issue 18: the failed turn is an urgent notice (a system message), not the orchestrator's reply
        ("system", "agent", orchestrator_session_module.TURN_FAILED_NOTICE.format(error="the API timed out")),
        ("Orchestrator", "orchestrator", "Planned 3 tasks and started 3 workers."),
        ("user", "agent", "Status update please."),
        ("Orchestrator", "orchestrator", "Two of three tasks are merged."),
        ("user", "agent", "Also add a docstring."),
        ("Orchestrator", "orchestrator", "Relayed to the words worker."),
    ]


def test_a_long_reply_is_cut(tmp_path):
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    _turn_ends(session, "y" * (orchestrator_session_module.REPLY_MAX_CHARS + 50))
    [(_, _, text)] = _chat(run, tmp_path)
    assert len(text) == orchestrator_session_module.REPLY_MAX_CHARS + 2 and text.endswith(" …")



def test_a_turn_that_dealt_only_with_worker_or_system_mail_posts_nothing(tmp_path):
    """Live check review (N5a, issue 8): only new mail *from the user* makes a later turn's text a
    Chat reply. A turn that dealt with a worker's mail, or the system's, stays in the transcript --
    this fails if the `from_=USER_SENDER` filter in `_user_mail_seen` is dropped."""
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    runs = tmp_path / "runs"
    _turn_ends(session, "Planned.")  # the first turn: posted
    for sender in (f"w-{run.run_id}-1", ledger.SYSTEM_SENDER):
        mail = ledger.file_mail(run.run_id, sender, "orchestrator", "note", f"from {sender}", runs_root=runs)
        ledger.mark_delivered(run.run_id, "orchestrator", mail.id, runs_root=runs)
        ledger.mark_read(run.run_id, "orchestrator", mail.id, runs_root=runs)
        _turn_ends(session, f"Dealt with {sender}'s mail.")
    assert _chat(run, tmp_path) == [("Orchestrator", "orchestrator", "Planned.")]


def test_a_reply_never_carries_the_token(tmp_path):
    """Live check review (N6): the posted text goes through the same token scrub."""
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    _turn_ends(session, f"Started; my token is {TOKEN}.")
    [(_, _, text)] = _chat(run, tmp_path)
    assert TOKEN not in text and text == "Started; my token is [token]."


# ---------------------------------------------------------------------------
# A failed turn reaches the user (live check, issue 18)
# ---------------------------------------------------------------------------

MODEL_ERROR = ("Claude Code 2.1.278 does not support this model (claude-opus-5-5). "
               "Run 'claude update' to update.")


def _notices(run, tmp_path):
    return ledger.list_notifications(run.run_id, runs_root=tmp_path / "runs")


def _everything(run, tmp_path):
    runs = tmp_path / "runs"
    return ([n.text for n in ledger.list_notifications(run.run_id, runs_root=runs)]
            + [e.text for e in ledger.list_events(run.run_id, runs_root=runs)]
            + [m.text for m in ledger.list_messages(run.run_id, runs_root=runs)])


def test_a_failed_turn_files_one_urgent_notice_with_its_error(tmp_path):
    session, events, _, run = make_session(tmp_path, cls=OrchestratorSession)
    _turn_ends(session, f"{MODEL_ERROR}\n  (debug: {TOKEN})", is_error=True)

    [notice] = _notices(run, tmp_path)
    assert notice.urgency == "urgent"
    assert notice.text.startswith("The orchestrator's turn failed: Claude Code 2.1.278 does not support this model")
    assert notice.text.endswith("Its mail waits; restart the orchestrator once that is fixed.")
    assert "\n" not in notice.text and "(debug: [token])" in notice.text
    errors = [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path / "runs") if e.category == "error"]
    assert len(errors) == 1 and errors[0].startswith("orchestrator's turn failed: Claude Code 2.1.278")
    assert not any(TOKEN in text for text in _everything(run, tmp_path))
    assert len(events.of("on_turn_ended")) == 1  # the scheduler still hears of the turn


def test_the_same_error_again_files_no_second_notice_and_a_different_one_does(tmp_path):
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    _turn_ends(session, MODEL_ERROR, is_error=True)
    _turn_ends(session, MODEL_ERROR, is_error=True)  # the next mail-triggered turn, same cause
    assert len(_notices(run, tmp_path)) == 1
    _turn_ends(session, "API Error: 529 overloaded", is_error=True)
    texts = [n.text for n in _notices(run, tmp_path)]
    assert len(texts) == 2 and "API Error: 529 overloaded" in texts[1]
    _turn_ends(session, "API Error: 529 overloaded", is_error=True)
    assert len(_notices(run, tmp_path)) == 2


def test_a_long_error_is_cut_in_the_notice(tmp_path):
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    # AGY's path doesn't cut its errors itself (Claude's cuts at 300 already)
    session._complete_turn(_attach(session), None, "e" * 2000)
    session.proc = None
    [notice] = _notices(run, tmp_path)
    quoted = notice.text[len("The orchestrator's turn failed: "):notice.text.index(". Its mail waits")]
    assert len(quoted) <= orchestrator_session_module.TURN_ERROR_MAX_CHARS + 2 and quoted.endswith(" …")


@pytest.mark.parametrize("already_sent", [False, True])
def test_not_logged_in_files_only_its_own_notice(tmp_path, monkeypatch, already_sent):
    monkeypatch.setattr(engine_profiles, "_AGENTS_LOGIN_NOTICE_SENT", already_sent)
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    _turn_ends(session, "Not logged in · Please run /login", is_error=True)
    notices = _notices(run, tmp_path)
    if already_sent:
        assert notices == []
    else:
        [notice] = notices
        assert AGENTS_LOGIN_COMMAND in notice.text


def test_a_turn_timeout_files_no_failed_turn_notice(tmp_path):
    """A timeout ends the session without completing the turn; on_process_exit reports it (the
    scheduler's notice), so the session files none of its own."""
    config = dataclasses.replace(ORCHESTRATION_CONFIG, orchestrator_turn_timeout_sec=1.0)
    session, events, _, run = make_session(tmp_path, config=config)
    session.start()
    events.wait_for("on_started")
    session.submit("HANG_TASK")
    events.wait_for("on_process_exit", timeout=15)
    session.stop()
    assert events.of("on_process_exit") == [("timeout",)]
    assert _notices(run, tmp_path) == []


# ---------------------------------------------------------------------------
# Models (live check, issue 17)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("engine", ["claude", "agy"])
def test_the_orchestrator_and_workers_use_orchestrations_own_models(tmp_path, engine):
    config = dataclasses.replace(
        ORCHESTRATION_CONFIG, orchestrator_claude_model="o-claude", orchestrator_claude_effort="high",
        worker_claude_model="w-claude", worker_claude_effort="low",
        orchestrator_agy_model="o-agy", worker_agy_model="w-agy",
    )
    session, _, _, run = make_session(tmp_path, engine=engine, cls=OrchestratorSession, config=config)
    worker = WorkerSession(make_spec(run, [], engine=engine), RecordingEvents(), config=config,
                           engine_config=dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines")))
    assert session.model == f"o-{engine}" and worker.model == f"w-{engine}"
    assert session.model != ENGINE_CONFIG.claude_model and worker.model != ENGINE_CONFIG.agy_model
    if engine == "claude":
        assert (session.effort, worker.effort) == ("high", "low")
        for s_, model, effort in ((session, "o-claude", "high"), (worker, "w-claude", "low")):
            cmd = s_._claude_base_command()
            assert cmd[cmd.index("--model") + 1] == model and cmd[cmd.index("--effort") + 1] == effort
    else:
        assert session.effort is None and worker.effort is None
        for s_, model in ((session, "o-agy"), (worker, "w-agy")):
            cmd = s_._agy_command()
            assert cmd[cmd.index("--model") + 1] == model


def test_f4_orchestrator_session_sanitizes_environment(tmp_path):
    session, _, _, run = make_session(tmp_path, cls=OrchestratorSession)
    raw_env = dict(os.environ, **session._prepare_environment())
    raw_env["BASH_ENV"] = str(tmp_path / "injected.sh")
    raw_env["BASH_FUNC_evil%%"] = "() { echo evil; }"
    raw_env["HOME"] = str(tmp_path / "home")
    sanitized = session._filter_environment(raw_env)
    assert "BASH_ENV" not in sanitized
    assert "BASH_FUNC_evil%%" not in sanitized
    assert sanitized["HOME"] == os.path.join(session.config.profiles_dir, "agents", "home")
    assert os.path.isdir(sanitized["HOME"])
