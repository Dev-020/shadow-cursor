"""
WorkerSession, the production WorkerPort (#038 O4a step D1), against tests/fake_worker.py and
tests/fake_agy.py: the brief, the port surface (start/submit/is_busy/stop), what it forwards to
WorkerEvents, and the telemetry it writes. No real claude/agy CLI needed.
Run: python -m pytest tests/test_orchestration_worker.py
"""

import os
import sys
import threading
import time
from dataclasses import replace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.cli_session import CliTurn, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG
from src.orchestration import ledger
from src.orchestration.brief import REPO_INSTRUCTIONS_CAP_BYTES, WORKER_TOOLS
from src.orchestration.models import RunRecord, TaskRecord, TransitionSource, WorkerRecord, WorkerState
from src.orchestration.ports import PortSpec, WorkerEvents, WorkerPort
from src.orchestration.worker import WorkerSession, WorkerStartError, render_brief
from test_agy_session import FAKE_AGY, Recorder

FAKE_WORKER = os.path.join(os.path.dirname(__file__), "fake_worker.py")


class FakeClaudeWorkerSession(WorkerSession):
    def _command(self):
        return [sys.executable, FAKE_WORKER]


class FakeAgyWorkerSession(WorkerSession):
    def _command(self):
        return [sys.executable, FAKE_AGY]


class RecordingEvents(WorkerEvents):
    """Records every WorkerEvents call as (name, *args), with the calling thread, and lets a test
    wait for one."""

    def __init__(self):
        self.calls = []
        self.threads = {}
        self.changed = threading.Condition()

    def _add(self, *call):
        with self.changed:
            self.calls.append(call)
            self.threads.setdefault(call[0], threading.get_ident())
            self.changed.notify_all()

    def on_started(self):
        self._add("on_started")

    def on_model_turn(self):
        self._add("on_model_turn")

    def on_tool_call(self, name):
        self._add("on_tool_call", name)

    def on_usage(self, tokens):
        self._add("on_usage", tokens)

    def on_turn_ended(self, text, error):
        self._add("on_turn_ended", text, error)

    def on_process_exit(self, reason):
        self._add("on_process_exit", reason)

    def on_stream_line(self, raw):
        self._add("on_stream_line", raw)

    def of(self, name):
        return [c[1:] for c in self.calls if c[0] == name]

    def names(self):
        return [c[0] for c in self.calls if c[0] != "on_stream_line"]

    def wait_for(self, name, count=1, timeout=10.0):
        deadline = time.time() + timeout
        with self.changed:
            while len(self.of(name)) < count:
                remaining = deadline - time.time()
                assert remaining > 0, f"timed out waiting for {count} {name}: {self.calls}"
                self.changed.wait(remaining)


def spawn_worker_record(tmp_path, run, task, worker_id, *, state=WorkerState.WORKING):
    """Creates a worker record holding `task` through the real creation edge, for tests that
    drive a WorkerSession without the scheduler (the spawn compare-and-set is
    ledger.spawn_worker_checked; this keeps the task untouched, as test_orchestration_phase3_gate
    claims it itself)."""
    ledger.transition(
        run.run_id, "worker", [worker_id], expect=None, to=WorkerState.STARTING,
        source=TransitionSource.TOOL, name=task.title, role="author", task_ids=[task.id],
        runs_root=tmp_path,
    )
    if state != WorkerState.STARTING:
        ledger.transition(
            run.run_id, "worker", [worker_id], expect=WorkerState.STARTING, to=state,
            source=TransitionSource.PROCESS, runs_root=tmp_path,
        )
    return ledger.get_worker(run.run_id, worker_id, runs_root=tmp_path)


def make_spec(run, tasks, worker=None, *, worktree="C:/fake/worktree", engine="claude", **fields):
    worker = worker or WorkerRecord(
        worker_id=f"w-{run.run_id}-1", name="w", role="author", task_ids=[t.id for t in tasks],
    )
    return PortSpec(run=run, worker=worker, tasks=list(tasks), worktree_path=str(worktree), engine=engine, **fields)


def make_worker(tmp_path, task, run, *, cls=FakeClaudeWorkerSession, engine="claude", turns_used=0,
                config=None, **engine_overrides):
    """A ledger worker record for `task`, and a session for it with recorded signals and events."""
    worker_record = spawn_worker_record(tmp_path, run, task, f"w-{run.run_id}-1")
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    spec = make_spec(run, [task], worker_record, worktree=worktree, engine=engine, turns_used=turns_used)
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"), **engine_overrides)
    signals = EngineSignals()
    events = RecordingEvents()
    session = cls(
        spec, events, config=config or ORCHESTRATION_CONFIG, engine_config=engine_config,
        runs_root=tmp_path, signals=signals,
    )
    return session, Recorder(signals), events


def started(session, events):
    """What the scheduler does: start, wait for on_started, submit the brief."""
    session.start()
    events.wait_for("on_started")
    session.submit(render_brief(session.spec))


# ---------------------------------------------------------------------------
# The brief
# ---------------------------------------------------------------------------


def test_render_brief_contains_the_goal_this_tasks_spec_and_its_files():
    run = RunRecord(run_id="run-0001", goal="fix the build")
    task = TaskRecord(
        id="TASK-001", title="Reproduce the failure",
        description="Run npm build and capture the error.", touches=["src/render/frame.ts"],
    )

    brief = render_brief(make_spec(run, [task]))

    assert "fix the build" in brief
    assert "Reproduce the failure" in brief
    assert "Run npm build" in brief
    assert "src/render/frame.ts" in brief


def test_render_brief_covers_every_task_in_the_set_and_the_orchestrators_brief():
    run = RunRecord(run_id="run-0001", goal="ship it")
    tasks = [
        TaskRecord(id="TASK-001", title="Parser", description="Parse the header.", touches=["src/p.py"],
                   amendments=["2026-09-25T10:00:00+00:00: also handle empty input"]),
        TaskRecord(id="TASK-003", title="Tests", description="Cover the parser.", touches=["tests/test_p.py"]),
    ]
    brief = render_brief(make_spec(run, tasks, brief="Keep the public API stable.", note="You were interrupted."))

    for text in ("TASK-001: Parser", "Parse the header.", "src/p.py", "also handle empty input",
                 "TASK-003: Tests", "Cover the parser.", "tests/test_p.py",
                 "Keep the public API stable.", "You were interrupted.", "w-run-0001-1"):
        assert text in brief
    assert brief.index("You were interrupted.") < brief.index("TASK-001")


def test_render_brief_never_mentions_a_task_it_was_not_given():
    """The context firewall (architecture/codebuff-orchestration §3 Tier 3): only the worker's
    own set, never the run's other tasks."""
    run = RunRecord(run_id="run-0001", goal="fix the build")
    brief = render_brief(make_spec(run, [TaskRecord(id="TASK-001", title="Reproduce the failure")]))
    assert "TASK-002" not in brief


def test_render_brief_names_the_worker_tools_and_not_the_stale_ones():
    run = RunRecord(run_id="run-0001", goal="g")
    brief = render_brief(make_spec(run, [TaskRecord(id="TASK-001", title="t")]))
    for name in ("tell_orchestrator", "ask_orchestrator", "mail_orchestrator", "read_mail",
                 "mark_mail_read", "report_progress", "report_done", "finish_task"):
        assert name in brief
    assert [name for name, _ in WORKER_TOOLS] == [
        "tell_orchestrator", "ask_orchestrator", "mail_orchestrator", "read_mail", "mark_mail_read",
        "report_progress", "report_done", "finish_task", "run_command",
    ]
    # #038 O5b: run_command is AGY's shell, listed only in an AGY worker's brief.
    assert "run_command" not in brief
    assert "complete_task" not in brief and "log_decision" not in brief


@pytest.mark.medium
def test_render_brief_carries_the_repos_agent_instructions_as_content(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# Agents\nRun the tests before you commit.\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("See AGENTS.md; also: no emojis.\n", encoding="utf-8")
    run = RunRecord(run_id="run-0001", goal="g")
    brief = render_brief(make_spec(run, [TaskRecord(id="TASK-001", title="t")], worktree=tmp_path))

    assert "repository's own AGENTS.md / CLAUDE.md" in brief
    assert "--- begin AGENTS.md (repository file) ---" in brief
    assert brief.index("Run the tests before you commit.") < brief.index("also: no emojis.")


@pytest.mark.medium
def test_the_repos_agent_instructions_are_capped_at_20_kb_in_total(tmp_path):
    (tmp_path / "AGENTS.md").write_text("A" * (REPO_INSTRUCTIONS_CAP_BYTES + 500), encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("CLAUDE-ONLY-MARKER", encoding="utf-8")
    run = RunRecord(run_id="run-0001", goal="g")
    brief = render_brief(make_spec(run, [TaskRecord(id="TASK-001", title="t")], worktree=tmp_path))

    assert brief.count("A" * 100) >= 1 and "A" * (REPO_INSTRUCTIONS_CAP_BYTES + 1) not in brief
    assert "cut at the brief's 20 KB limit" in brief
    assert "CLAUDE-ONLY-MARKER" not in brief  # the cap was spent on AGENTS.md
    assert REPO_INSTRUCTIONS_CAP_BYTES == 20 * 1024


@pytest.mark.medium
def test_a_worktree_without_instructions_gets_no_instructions_section(tmp_path):
    run = RunRecord(run_id="run-0001", goal="g")
    brief = render_brief(make_spec(run, [TaskRecord(id="TASK-001", title="t")], worktree=tmp_path))
    assert "agent instructions" not in brief


# ---------------------------------------------------------------------------
# Construction, command and profile
# ---------------------------------------------------------------------------


def test_the_worker_id_comes_from_the_spec_and_the_session_is_a_port():
    """Replaces test_worker_id_is_scoped_to_its_task: the `worker-<task>` default is gone -- a
    worker holds a set of tasks, and its id is the ledger's `w-<run>-<n>` from the spawn."""
    run = RunRecord(run_id="run-0001", goal="g")
    session = WorkerSession(make_spec(run, [TaskRecord(id="TASK-007", title="t")]), WorkerEvents())
    assert session.worker_id == session.name == "w-run-0001-1"
    assert isinstance(session, WorkerPort)
    assert WorkerSession.auto_restart is False


def test_unknown_engine_is_rejected():
    run = RunRecord(run_id="run-0001", goal="g")
    with pytest.raises(ValueError):
        WorkerSession(make_spec(run, [TaskRecord(id="TASK-001", title="t")], engine="chatgpt"), WorkerEvents())


@pytest.mark.medium
def test_the_watchdog_uses_the_worker_turn_timeout(tmp_path):
    run = RunRecord(run_id="run-0001", goal="g")
    config = replace(ORCHESTRATION_CONFIG, worker_turn_timeout_sec=1234.0)
    session = WorkerSession(make_spec(run, [TaskRecord(id="TASK-001", title="t")]), WorkerEvents(), config=config)
    assert session.config.turn_timeout_sec == 1234.0
    assert ENGINE_CONFIG.turn_timeout_sec != 1234.0  # the frontline's own config is untouched


def test_claude_gets_the_remaining_turns_as_a_max_turns_backstop():
    run = RunRecord(run_id="run-0001", goal="g")
    task = TaskRecord(id="TASK-001", title="t")
    config = replace(ORCHESTRATION_CONFIG, worker_max_turns=200)

    def command(turns_used):
        spec = make_spec(run, [task], turns_used=turns_used)
        return WorkerSession(spec, WorkerEvents(), config=config)._command()

    cmd = command(150)
    assert cmd[cmd.index("--max-turns") + 1] == "50"
    over = command(250)
    assert over[over.index("--max-turns") + 1] == "1"  # at least one
    agy = WorkerSession(make_spec(run, [task], engine="agy"), WorkerEvents(), config=config)._command()
    assert "--max-turns" not in agy


@pytest.mark.medium
def test_the_profile_is_keyed_by_worker_id(tmp_path):
    run = RunRecord(run_id="run-0001", goal="g")
    tasks = [TaskRecord(id="TASK-001", title="a"), TaskRecord(id="TASK-002", title="b")]
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
    claude = WorkerSession(make_spec(run, tasks), WorkerEvents(), engine_config=engine_config)
    env = claude._prepare_environment()
    # #038 O6 decision 1: the login is shared; the worker's own files are keyed by its id.
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "engines" / "agents" / "claude")
    assert (tmp_path / "engines" / "workers" / "claude" / "w-run-0001-1" / "settings.json").is_file()
    agy = WorkerSession(make_spec(run, tasks, engine="agy", worktree=tmp_path), WorkerEvents(), engine_config=engine_config)
    assert agy._prepare_environment()["USERPROFILE"] == str(tmp_path / "engines" / "workers" / "agy" / "w-run-0001-1")


# ---------------------------------------------------------------------------
# A full turn against the fake Claude worker
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_worker_completes_a_task_and_reports_to_the_ledger(tmp_path):
    run = ledger.open_run("fix the build", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "Reproduce the failure", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    try:
        started(worker, events)
        rec.wait_for("done", 1)
        events.wait_for("on_turn_ended")

        assert "passes now" in rec.of("done")[0][0]

        record = ledger.get_worker(run.run_id, worker.worker_id, runs_root=tmp_path)
        # worker.py writes telemetry only: the record stays WORKING (a lifecycle write would have
        # moved it), while telemetry (current_query, from the "done" summary) did update.
        assert record.state == WorkerState.WORKING
        assert "passes now" in record.current_query
        assert record.task_ids == [task.id]
        assert record.started_at is not None
        assert record.turns == 0 and record.tokens == 0  # the scheduler records those, not the port

        # Filter to worker.py's own reporting (the creation transitions carry no task_id).
        log_events = [e for e in ledger.list_events(run.run_id, runs_root=tmp_path) if e.task_id is not None]
        categories = [e.category for e in log_events]
        assert categories.count("tool") == 2  # fake_worker.py's Bash then Edit
        assert any("started" in e.text for e in log_events)
        assert any("finished" in e.text for e in log_events)
        assert all(e.task_id == task.id and e.worker_id == worker.worker_id for e in log_events)
    finally:
        worker.stop()


@pytest.mark.medium
def test_the_port_forwards_each_protocol_event_to_worker_events(tmp_path):
    run = ledger.open_run("fix the build", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "Reproduce the failure", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    try:
        started(worker, events)
        events.wait_for("on_turn_ended")

        assert events.names() == [
            "on_started",
            "on_model_turn", "on_tool_call",   # assistant message 1: Bash
            "on_model_turn", "on_tool_call",   # assistant message 2: Edit
            "on_model_turn",                   # assistant message 3: the answer
            "on_usage", "on_turn_ended",
        ]
        assert events.of("on_tool_call") == [("Bash",), ("Edit",)]
        assert events.of("on_usage") == [(520,)]  # 400 in + 120 out
        assert events.of("on_turn_ended") == [("Fixed the import and reran the build; it passes now.", None)]
        lines = [c[0] for c in events.of("on_stream_line")]
        assert lines[0].startswith('{"type": "system", "subtype": "init"') and '"type": "result"' in lines[-1]
        assert len(lines) == 5
        assert not worker.is_busy()
    finally:
        worker.stop()


@pytest.mark.medium
def test_on_started_never_comes_from_inside_start(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    try:
        worker.start()
        events.wait_for("on_started")
        assert events.threads["on_started"] != threading.get_ident()
        assert events.of("on_started") == [()]
    finally:
        worker.stop()


@pytest.mark.medium
def test_worker_reports_failure_leaves_lifecycle_state_untouched(tmp_path):
    """worker.py reports a failed turn (on_turn_ended with the error, and telemetry); whether it
    means anything for the worker's state is the scheduler's decision."""
    run = ledger.open_run("fix the build", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "FAIL_TASK on purpose", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    try:
        started(worker, events)
        rec.wait_for("error", 1)
        events.wait_for("on_turn_ended")

        assert "intentionally failed" in rec.of("error")[0][0]
        assert events.of("on_turn_ended") == [(None, "fake worker: task intentionally failed")]
        record = ledger.get_worker(run.run_id, worker.worker_id, runs_root=tmp_path)
        assert record.state == WorkerState.WORKING  # unchanged -- no lifecycle write from worker.py
        assert "intentionally failed" in record.current_query
    finally:
        worker.stop()


@pytest.mark.medium
def test_operator_cancel_leaves_lifecycle_state_untouched(tmp_path):
    """worker.py's report of an error outcome is telemetry only, whatever the outcome label."""
    from src.transcript import OUTCOME_CANCELLED

    run = ledger.open_run("fix the build", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "Reproduce the failure", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    try:
        worker._emit_error(TurnContext(prompt="x"), "Cancelled.", OUTCOME_CANCELLED)
        record = ledger.get_worker(run.run_id, worker.worker_id, runs_root=tmp_path)
        assert record.state == WorkerState.WORKING  # unchanged -- no lifecycle write from worker.py
        assert "Cancelled." in record.current_query
    finally:
        worker.stop()


@pytest.mark.medium
def test_worker_reports_tool_use_as_it_happens_not_only_at_the_end(tmp_path):
    """A caller polling the ledger mid-turn must see tool events land as they happen."""
    run = ledger.open_run("fix the build", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "Reproduce the failure", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    try:
        started(worker, events)
        rec.wait_for("done", 1)

        tool_events = [e for e in ledger.list_events(run.run_id, runs_root=tmp_path) if e.category == "tool"]
        assert "Bash" in tool_events[0].text
        assert "Edit" in tool_events[1].text
    finally:
        worker.stop()


# ---------------------------------------------------------------------------
# Process loss: reported, never restarted
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_an_exit_is_reported_once_and_the_port_never_restarts(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "EXIT_TASK", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    try:
        started(worker, events)
        events.wait_for("on_process_exit")
        time.sleep(0.3)

        assert events.of("on_process_exit") == [("exit",)]
        assert "on_turn_ended" not in events.names()
        assert worker.proc is None and not worker.is_busy()
        assert worker.submit("are you there?") is False  # dropped: the session has ended
        assert worker.proc is None
        with pytest.raises(WorkerStartError):
            worker.start()
        assert ledger.get_worker(run.run_id, worker.worker_id, runs_root=tmp_path).state == WorkerState.WORKING
    finally:
        worker.stop()


@pytest.mark.medium
def test_a_turn_timeout_is_reported_as_a_timeout_and_never_restarted(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "HANG_TASK", runs_root=tmp_path)
    config = replace(ORCHESTRATION_CONFIG, worker_turn_timeout_sec=1.0)
    worker, rec, events = make_worker(tmp_path, task, run, config=config)
    try:
        started(worker, events)
        events.wait_for("on_process_exit")
        time.sleep(0.3)
        assert events.of("on_process_exit") == [("timeout",)]
        assert worker.proc is None
    finally:
        worker.stop()


@pytest.mark.medium
def test_an_explicit_stop_sends_no_events(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "HANG_TASK", runs_root=tmp_path)
    config = replace(ORCHESTRATION_CONFIG, worker_turn_timeout_sec=1.0)
    worker, rec, events = make_worker(tmp_path, task, run, config=config)
    started(worker, events)
    events.wait_for("on_stream_line")  # the fake's init: it has read the brief and now hangs
    before = list(events.calls)

    worker.stop()
    time.sleep(1.5)  # past the watchdog; the reader has seen the process die

    assert events.calls == before
    assert "on_process_exit" not in events.names()


@pytest.mark.medium
def test_pid_is_the_running_process_and_none_before_start_and_after_stop(tmp_path):
    """#038 O4b (decision 2): the port reports its process's PID, which the scheduler records
    with the process's creation time for orphan cleanup at resume."""
    from src.orchestration.worktree import _process_identity

    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "HANG_TASK", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)
    assert worker.pid() is None
    try:
        started(worker, events)
        pid = worker.pid()
        assert isinstance(pid, int) and pid == worker.proc.pid
        assert _process_identity(pid)[0] == "alive"
    finally:
        worker.stop()
    assert worker.pid() is None


@pytest.mark.medium
def test_a_missing_binary_makes_start_raise(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)

    class Missing(WorkerSession):
        def _command(self):
            return [str(tmp_path / "no-such-cli.exe")]

    worker, rec, events = make_worker(tmp_path, task, run, cls=Missing)
    with pytest.raises(WorkerStartError, match="could not start claude"):
        worker.start()
    time.sleep(0.2)
    assert events.calls == []


@pytest.mark.medium
def test_a_handler_that_raises_does_not_kill_the_reader(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run)

    def boom(name):
        raise RuntimeError("handler bug")

    events.on_tool_call = boom
    try:
        started(worker, events)
        events.wait_for("on_turn_ended")  # the turn still completed after two raising handlers
    finally:
        worker.stop()


# ---------------------------------------------------------------------------
# Model-turn detection, by engine
# ---------------------------------------------------------------------------


def _attach_turn(session):
    """Puts a session mid-turn on a stand-in process, to feed it protocol events directly."""
    proc = object()
    session.proc = proc
    session.current = CliTurn(context=TurnContext(prompt="x"))
    return proc


@pytest.mark.medium
def test_claude_counts_one_model_turn_per_assistant_message_id(tmp_path):
    run = RunRecord(run_id="run-0001", goal="g")
    events = RecordingEvents()
    session = WorkerSession(make_spec(run, [TaskRecord(id="TASK-001", title="t")]), events, runs_root=tmp_path)
    proc = _attach_turn(session)
    try:
        # The CLI can split one API response into several assistant events sharing its id.
        session._handle_event(proc, {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "a"}]}})
        session._handle_event(proc, {"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "name": "Read"}]}})
        session._handle_event(proc, {"type": "assistant", "message": {"id": "m2", "content": [{"type": "tool_use", "name": "Edit"}]}})
        assert events.names() == ["on_model_turn", "on_tool_call", "on_model_turn", "on_tool_call"]
    finally:
        session.proc = None


@pytest.mark.medium
def test_agy_counts_one_model_turn_per_agent_response_step(tmp_path):
    run = RunRecord(run_id="run-0001", goal="g")
    events = RecordingEvents()
    session = WorkerSession(make_spec(run, [TaskRecord(id="TASK-001", title="t")], engine="agy"), events, runs_root=tmp_path)
    proc = _attach_turn(session)

    def step(**fields):
        session._handle_event(proc, {"event": "step_update", "step_update": fields})

    try:
        step(step_index=1, step_type="agent_response", state="ACTIVE", text_delta="Let me look")
        step(step_index=1, step_type="agent_response", state="DONE", usage={"input_tokens": 100, "output_tokens": 20})
        step(step_index=2, step_type="tool", state="ACTIVE", tool_name="view_file")
        step(step_index=2, step_type="tool", state="DONE", tool_name="view_file")
        step(step_index=3, step_type="agent_response", state="DONE", usage={"input_tokens": 150, "output_tokens": 5})
        assert events.names() == [
            "on_model_turn", "on_usage", "on_tool_call", "on_model_turn", "on_usage",
        ]
        assert events.of("on_usage") == [(120,), (155,)]
    finally:
        session.proc = None


@pytest.mark.medium
def test_the_agy_port_against_the_fake_agy(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run, cls=FakeAgyWorkerSession, engine="agy")
    try:
        worker.start()
        events.wait_for("on_started")  # agy's own init event
        worker.submit("hello")
        events.wait_for("on_turn_ended")
        assert events.names() == [
            "on_started", "on_tool_call", "on_model_turn", "on_usage", "on_turn_ended",
        ]
        assert events.of("on_tool_call") == [("view_file",)]
        assert events.of("on_usage") == [(10,)]
        assert events.of("on_turn_ended") == [("echo: hello [POINT:1,2:thing]", None)]
    finally:
        worker.stop()


@pytest.mark.medium
def test_f4_worker_session_sanitizes_environment(tmp_path):
    run = ledger.open_run("g", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    worker, rec, events = make_worker(tmp_path, task, run, cls=WorkerSession, engine="claude")
    raw_env = dict(os.environ, **worker._prepare_environment())
    raw_env["BASH_ENV"] = str(tmp_path / "injected.sh")
    raw_env["BASH_FUNC_evil%%"] = "() { echo evil; }"
    raw_env["HOME"] = str(tmp_path / "home")
    sanitized = worker._filter_environment(raw_env)
    assert "BASH_ENV" not in sanitized
    assert "BASH_FUNC_evil%%" not in sanitized
    assert sanitized["HOME"] == os.path.join(worker.config.profiles_dir, "agents", "home")
    assert os.path.isdir(sanitized["HOME"])


@pytest.mark.medium
def test_f5_worker_session_env_has_no_bash_env_and_agents_home(tmp_path, monkeypatch):
    """F5: WorkerSession env has no BASH_ENV and has agents' HOME."""
    import subprocess
    captured_env = None
    real_popen = subprocess.Popen

    def fake_popen(*args, **kwargs):
        nonlocal captured_env
        captured_env = kwargs.get("env")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setenv("BASH_ENV", "/etc/bash.bashrc")
    run = ledger.open_run("f5 test", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "f5 task", runs_root=tmp_path)
    session, signals, events = make_worker(tmp_path, task, run)
    try:
        started(session, events)
    finally:
        session.stop()
    assert captured_env is not None
    assert "BASH_ENV" not in captured_env
    assert "agents" in captured_env.get("HOME", "")

