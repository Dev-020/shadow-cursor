"""
#038 O6 step R2 (internal notes decisions 9-12): the orchestrator's brief, the
workspace template, `RunHost`, and the scheduler's changes for it (the run and chore listeners,
`detach_orchestrator`, chore teardown, the orchestrator's PID, schema v5).

Fake ports and fake worktree operations throughout (tests/scheduler_test_helpers.py); real git
only where a real chore must open and close. No real CLI and no real profiles: every profiles_dir
and runs root is a temp dir.
Run: python -m pytest tests/test_orchestration_orchestrator.py
"""

import dataclasses
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG
from src.orchestration import ledger, mcp_tools, orchestrator, tool_specs, worktree
from src.orchestration.models import RunStatus
from src.orchestration.orchestrator import (
    HANDOFF_UNAVAILABLE,
    STILL_STARTING,
    RunHost,
    RunStart,
    describe_hand_off,
    orchestrator_roots,
    render_orchestrator_brief,
    seed_workspace,
)
from src.orchestration.scheduler import Scheduler, WorktreeOps
from src.orchestration.worktree import CloseResult, TeardownResult
from scheduler_test_helpers import FakePortFactory, FakeProcessOps, FakeWorktreeOps, wait_until

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git isn't installed")
PASS = "exit 0"


TEST_CONFIG = dataclasses.replace(ORCHESTRATION_CONFIG, startup_wait_sec=2.0, target_repo=None)


def no_chores(run_id, *, repo):
    return []


class FakeOrchestratorPort:
    """A `WorkerPort` for the orchestrator that the test drives: `submit` makes it busy (a turn
    runs) until `turn_ended()`; no event follows an explicit `stop()`."""

    def __init__(self, spec, events, *, start_error=None, pid=None):
        self.spec = spec
        self.events = events
        self.start_error = start_error
        self.fake_pid = pid
        self.submitted = []
        self.busy = False
        self.started_ok = False
        self.stopped = False
        self.stop_calls = 0
        self.lock = threading.Lock()

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.started_ok = True

    def submit(self, prompt):
        with self.lock:
            if self.stopped:
                return False
            self.submitted.append(prompt)
            self.busy = True
            return True

    def is_busy(self):
        return self.busy

    def stop(self):
        self.stop_calls += 1
        self.stopped = True

    def pid(self):
        return None if self.stopped else self.fake_pid

    # drivers
    def started(self):
        if not self.stopped:
            self.events.on_started()

    def turn_ended(self, text="ok", error=None):
        if self.stopped:
            return
        self.busy = False
        self.events.on_turn_ended(text, error)

    def exit(self, reason="exit"):
        if not self.stopped:
            self.events.on_process_exit(reason)


class OrchestratorFactory:
    def __init__(self):
        self.ports = []
        self.start_errors = []
        self.pid = None

    def __call__(self, spec, events):
        error = self.start_errors.pop(0) if self.start_errors else None
        port = FakeOrchestratorPort(spec, events, start_error=error, pid=self.pid)
        self.ports.append(port)
        return port


class FakeTools:
    def __init__(self, order):
        self.order = order

    def shutdown(self):
        self.order.append("tools")


class Env:
    def __init__(self, tmp_path, *, config=None, ops=None, list_chores=no_chores, tools=None, repo=None, ready=True, cwd_repo=None):
        self.root = tmp_path
        self.runs = tmp_path / "runs"
        self.repo = repo or (tmp_path / "repo")
        self.repo.mkdir(parents=True, exist_ok=True)
        self.wt = tmp_path / "wt"
        self.ops = ops if ops is not None else FakeWorktreeOps(self.wt)
        self.process_ops = FakeProcessOps()
        # The startup gate's wait is short here, so a test never hangs its 30 s (fix step F, S2).
        self.config = config or TEST_CONFIG
        self.workers = FakePortFactory()
        self.sched = Scheduler(
            runs_root=self.runs, config=self.config, port_factory=self.workers, ops=self.ops,
            worktree_root=self.wt, process_ops=self.process_ops,
        )
        self.engine_config = dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
        self.factory = OrchestratorFactory()
        self.tools = tools
        self.cwd_repo = cwd_repo if cwd_repo is not None else (lambda: self.repo)
        self.host = RunHost(
            self.sched, tools, session_factory=self.factory, config=self.config,
            engine_config=self.engine_config, runs_root=self.runs, cwd_repo=self.cwd_repo,
            list_chores=list_chores, ready=ready,
        )

    def port(self, i=-1):
        return self.factory.ports[i]

    def roots_file(self, run_id):
        return Path(self.engine_config.profiles_dir) / "orchestrator" / "claude" / run_id / "roots.json"

    def notes(self, run_id):
        return ledger.list_notifications(run_id, runs_root=self.runs)

    def close(self):
        self.host.shutdown()
        self.sched.drain(10)
        ledger.close_connections(self.runs)


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


@pytest.fixture
def make_env(tmp_path):
    made = []

    def make(**kw):
        e = Env(tmp_path, **kw)
        made.append(e)
        return e

    yield make
    for e in made:
        e.close()


def token_of(port):
    return port.spec.agent_token


# ---------------------------------------------------------------------------
# start_run
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_start_run_seeds_the_workspace_writes_the_roots_issues_a_token_and_briefs_first(env, tmp_path):
    shot = tmp_path / "capture.png"
    shot.write_bytes(b"png")
    result = env.host.start_run("fix the parser", attachments=[shot])
    run_id = result["run_id"]
    assert result["started"] is True and result["orchestrator"] == {"started": run_id, "engine": "claude"}
    run = ledger.get_run(run_id, runs_root=env.runs)
    assert run.status == RunStatus.ACTIVE and run.repo == os.path.abspath(env.repo) and run.engine == "claude"

    workspace = env.runs / "runs" / run_id / "orchestrator"
    assert sorted(os.listdir(workspace)) == ["CONVENTIONS.md", "notes.md"]
    roots = json.loads(env.roots_file(run_id).read_text(encoding="utf-8"))
    assert roots["roots"] == [os.path.abspath(workspace)]
    assert os.path.abspath(env.repo) in roots["read_roots"]

    # The attachment is copied (the source stays) and named by path in the brief.
    copy = env.runs / "runs" / run_id / "attachments" / "1-capture.png"
    assert result["attachments"] == [str(copy)] and copy.read_bytes() == b"png" and shot.exists()

    port = env.port()
    identity = env.sched.tokens.resolve(token_of(port))
    assert identity is not None and (identity.run_id, identity.role) == (run_id, "orchestrator")
    assert port.started_ok and port.spec.run.run_id == run_id and port.spec.engine == "claude"

    # Mail waiting before the session is ready is delivered after the brief, never before it.
    ledger.file_mail(run_id, ledger.SYSTEM_SENDER, "orchestrator", "notice", "early notice", runs_root=env.runs)
    port.started()
    assert len(port.submitted) == 1
    brief = port.submitted[0]
    assert brief.startswith(f"# You are the orchestrator of run {run_id}")
    assert "fix the parser" in brief and str(copy) in brief and "Start by writing your plan" in brief
    assert token_of(port) not in brief
    port.turn_ended()
    assert len(port.submitted) == 2 and "early notice" in port.submitted[1]


@pytest.mark.medium
def test_the_workspace_is_never_overwritten(env, tmp_path):
    workspace = env.runs / "runs" / "run-0001" / "orchestrator"
    workspace.mkdir(parents=True)
    (workspace / "notes.md").write_text("my own notes", encoding="utf-8")
    assert seed_workspace("run-0001", runs_root=env.runs) == ["CONVENTIONS.md"]
    assert seed_workspace("run-0001", runs_root=env.runs) == []
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "my own notes"
    template = (orchestrator.TEMPLATE_DIR / "notes.md").read_text(encoding="utf-8")
    assert "## Facts" in template and "## Guesses" in template and "## Plan" in template
    assert (workspace / "CONVENTIONS.md").read_text(encoding="utf-8") == (
        orchestrator.TEMPLATE_DIR / "CONVENTIONS.md").read_text(encoding="utf-8")


@pytest.mark.medium
def test_a_second_start_run_in_the_same_repo_feeds_the_live_run(env):
    first = env.host.start_run("goal one")
    env.port().started()
    env.port().turn_ended()
    second = env.host.start_run("also do this")
    assert second["fed"] is True and second["run_id"] == first["run_id"]
    assert "already active" in second["note"]
    assert len(env.factory.ports) == 1  # no second orchestrator
    assert [r.run_id for r in ledger.list_runs(runs_root=env.runs)] == [first["run_id"]]
    assert "also do this" in env.port().submitted[-1]


@pytest.mark.medium
def test_start_run_refusals_are_returned(env):
    env.ops.detached = True
    assert "detached HEAD" in env.host.start_run("g")["refused"]
    assert env.host.start_run("  ")["refused"] == "a run needs a goal"
    assert "unknown engine" in env.host.start_run("g", engine="gpt")["refused"]
    assert env.factory.ports == []


@pytest.mark.medium
def test_a_run_uses_the_configured_repo_and_engine(make_env, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, target_repo=str(target), orchestrator_engine="agy")
    e = make_env(config=cfg)
    result = e.host.start_run("g")
    run = ledger.get_run(result["run_id"], runs_root=e.runs)
    assert run.repo == os.path.abspath(target) and run.engine == "agy"
    assert e.port().spec.engine == "agy"
    home = Path(e.engine_config.profiles_dir) / "orchestrator" / "agy" / run.run_id
    assert (home / ".gemini" / "antigravity-cli" / "settings.json").is_file()


# ---------------------------------------------------------------------------
# feed
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_feed_is_mail_from_the_user_one_mirror_line_and_delivered(env, tmp_path):
    run_id = env.host.start_run("g")["run_id"]
    port = env.port()
    port.started()
    port.turn_ended()
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"x")
    result = env.host.feed(run_id, "look at this", attachments=[shot])
    assert result["fed"] is True and result["delivered"] is True
    [mail] = [m for m in ledger.list_mail(run_id, "orchestrator", runs_root=env.runs) if m.id == result["mail_id"]]
    assert (mail.from_, mail.to, mail.kind) == ("user", "orchestrator", "note")
    assert "look at this" in mail.body and result["attachments"][0] in mail.body
    assert result["attachments"] == [str(env.runs / "runs" / run_id / "attachments" / "1-shot.png")]
    mirror = [m for m in ledger.list_messages(run_id, runs_root=env.runs) if "look at this" in m.text]
    assert [(m.sender, m.role, m.channel) for m in mirror] == [("You", "user", "run")]
    assert result["mail_id"] in port.submitted[-1]
    assert ledger.USER_SENDER == "user"


@pytest.mark.medium
def test_feed_is_refused_on_an_ended_run(env):
    run_id = env.host.start_run("g")["run_id"]
    env.sched.stop_run(run_id)
    assert "cancelled" in env.host.feed(run_id, "more")["refused"]


# ---------------------------------------------------------------------------
# The run leaving ACTIVE (decision 11)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_end_run_from_the_orchestrators_own_turn_stops_it_after_that_turn(env):
    run_id = env.host.start_run("g")["run_id"]
    port = env.port()
    port.started()  # the brief's turn runs: busy
    token = token_of(port)
    assert env.sched.end_run(run_id) == {"ended": "done"}  # its own tool call, mid-turn
    assert not port.stopped and env.sched.tokens.resolve(token) is not None
    port.turn_ended()
    wait_until(lambda: port.stopped)
    wait_until(lambda: env.sched.tokens.resolve(token) is None)
    assert env.sched.orchestrator_queue(run_id)["attached"] is False
    assert env.host.session(run_id) is None
    assert len(env.factory.ports) == 1  # no restart
    assert [n for n in env.notes(run_id) if n.urgency == "urgent"] == []
    assert len(port.submitted) == 1  # the end of that turn delivered nothing more


@pytest.mark.medium
def test_stop_run_stops_an_idle_orchestrator_at_once(env):
    run_id = env.host.start_run("g")["run_id"]
    port = env.port()
    port.started()
    port.turn_ended()
    token = token_of(port)
    env.sched.stop_run(run_id)
    assert port.stopped and env.sched.tokens.resolve(token) is None
    assert env.host.session(run_id) is None and len(env.factory.ports) == 1
    assert [n for n in env.notes(run_id) if n.urgency == "urgent"] == []
    assert "the orchestrator's session was detached" in [e.text for e in ledger.list_events(run_id, runs_root=env.runs)]


@pytest.mark.medium
@needs_git
def test_run_command_is_refused_once_the_run_ended_and_the_session_was_detached(make_env):
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, orchestrator_engine="agy")
    e = make_env(config=cfg)
    e.tools = mcp_tools.ToolService(e.sched, runs_root=e.runs)
    e.host.tools = e.tools
    recorded = []
    e.tools.command_runner = lambda argv, **kw: recorded.append(argv) or mcp_tools.CommandOutcome(0, "", "", False)
    run_id = e.host.start_run("g")["run_id"]
    port = e.port()
    port.started()
    port.turn_ended()
    token = token_of(port)
    assert "exit_code" in e.tools.call(token, "run_command", {"command": "git status"})
    e.sched.stop_run(run_id)
    with pytest.raises(mcp_tools.Unauthorized):
        e.tools.call(token, "run_command", {"command": "git status"})
    assert len(recorded) == 1


# ---------------------------------------------------------------------------
# A crash, restart_orchestrator
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_a_crash_is_the_schedulers_urgent_notify_with_no_restart_then_restart_works(env):
    run_id = env.host.start_run("g")["run_id"]
    port = env.port()
    port.started()
    port.turn_ended()
    token = token_of(port)
    assert env.host.restart_orchestrator(run_id)["refused"].endswith("is still attached")
    port.exit("exit")
    [urgent] = [n for n in env.notes(run_id) if n.urgency == "urgent"]
    assert "was not restarted" in urgent.text
    assert env.sched.tokens.resolve(token) is None and len(env.factory.ports) == 1
    assert env.host.session(run_id) is None

    assert env.host.restart_orchestrator(run_id) == {"started": run_id, "engine": "claude"}
    new = env.port()
    assert new is not port and token_of(new) != token
    new.started()
    assert "## You were restarted" in new.submitted[0] and f"Ledger summary for run {run_id}" in new.submitted[0]


@pytest.mark.medium
def test_a_failed_start_is_an_event_an_urgent_notify_and_a_revoked_token(env):
    env.factory.start_errors.append(RuntimeError("claude couldn't start"))
    result = env.host.start_run("g")
    run_id = result["run_id"]
    assert result["started"] is False and "couldn't start" in result["orchestrator"]["refused"]
    port = env.port()
    assert env.sched.tokens.resolve(token_of(port)) is None
    assert env.sched.orchestrator_queue(run_id)["attached"] is False
    [urgent] = [n for n in env.notes(run_id) if n.urgency == "urgent"]
    assert "couldn't be started" in urgent.text and token_of(port) not in urgent.text
    assert any("couldn't be started" in e.text for e in ledger.list_events(run_id, runs_root=env.runs) if e.category == "error")
    assert env.host.restart_orchestrator(run_id)["started"] == run_id  # it can be restarted


# ---------------------------------------------------------------------------
# startup and shutdown
# ---------------------------------------------------------------------------


def _age_run(runs, run_id, hours):
    ledger.close_connections(runs)
    conn = sqlite3.connect(str(ledger.db_path(runs)))
    try:
        old = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        conn.execute("UPDATE runs SET created_at = ? WHERE run_id = ?", (old, run_id))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.medium
def test_startup_restarts_live_runs_and_only_notifies_stale_ones(env):
    live = ledger.open_run("live goal", "claude", base_branch="main", repo=str(env.repo), runs_root=env.runs)
    stale = ledger.open_run("old goal", "claude", base_branch="main", repo=str(env.repo), runs_root=env.runs)
    bare = ledger.open_run("launcher goal", runs_root=env.runs)  # no repo: an old dashboard-launcher run
    _age_run(env.runs, stale.run_id, 2)

    seen = {}
    real_resume = env.sched.resume

    def resume(**kw):
        # Nothing can call a tool while resume runs: no agent token exists yet.
        seen["tokens"] = [env.sched.tokens.current(r, "orchestrator") for r in (live.run_id, stale.run_id, bare.run_id)]
        tools = mcp_tools.ToolService(env.sched, runs_root=env.runs)
        try:
            with pytest.raises(mcp_tools.Unauthorized):
                tools.call("any-token", "plan_list", {})
        finally:
            tools.shutdown()
        seen["ports"] = len(env.factory.ports)
        return real_resume(**kw)

    env.sched.resume = resume
    report = env.host.startup()
    assert seen == {"tokens": [None, None, None], "ports": 0}
    assert report["started"] == [live.run_id]
    assert set(report["skipped"]) == {stale.run_id, bare.run_id}
    [port] = env.factory.ports
    assert port.spec.run.run_id == live.run_id and env.sched.tokens.resolve(token_of(port)) is not None
    port.started()
    assert "## You were restarted" in port.submitted[0] and "live goal" in port.submitted[0]
    for run_id, words in ((stale.run_id, "wall-clock limit"), (bare.run_id, "no repository")):
        attention = [n for n in env.notes(run_id) if n.urgency == "attention"]
        assert len(attention) == 1 and words in attention[0].text
    assert env.host.startup() == {"refused": "startup already ran"}


@pytest.mark.medium
def test_shutdown_order_and_idempotence(make_env, monkeypatch):
    order = []
    e = make_env(tools=FakeTools(order))
    e.host.start_run("g")
    port = e.port()
    port.started()
    real_stop, real_shutdown = port.stop, e.sched.shutdown
    port.stop = lambda: (order.append("session"), real_stop())
    monkeypatch.setattr(e.sched, "shutdown", lambda: (order.append("scheduler"), real_shutdown()))
    e.host.shutdown()
    assert order[:3] == ["tools", "session", "scheduler"]
    e.host.shutdown()
    assert order.count("tools") == 1 and order.count("scheduler") == 1
    assert e.host.start_run("g2")["refused"] == "orchestration is shut down"
    assert e.host.hand_off("g3")["refused"] == "orchestration is shut down"


@pytest.mark.medium
def test_hand_off_is_start_run(env):
    result = env.host.hand_off("from the prompt bar")
    assert result["started"] is True
    assert env.host.hand_off("more")["fed"] is True


# ---------------------------------------------------------------------------
# Chores: teardown and the roots file (decision 12)
# ---------------------------------------------------------------------------


def _git(cwd, *args):
    return subprocess.run([GIT, *args], cwd=str(cwd), check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout.strip()


@pytest.mark.medium
@needs_git
def test_a_chore_opened_then_closed_merged_is_torn_down_and_the_roots_follow(tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(tmp_path / "hooks-off"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false"),
                       ("core.autocrlf", "false")):
        _git(repo, "config", key, value)
    (repo / "README").write_text("r\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "init")
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, verify_command=PASS, target_repo=None)
    e = Env(tmp_path, config=cfg, ops=WorktreeOps(), list_chores=worktree.list_chores, repo=repo)
    try:
        run_id = e.host.start_run("g", repo=repo)["run_id"]
        e.port().started()
        e.port().turn_ended()
        workspace = os.path.abspath(e.runs / "runs" / run_id / "orchestrator")
        roots = lambda: json.loads(e.roots_file(run_id).read_text(encoding="utf-8"))["roots"]  # noqa: E731
        assert roots() == [workspace]

        opened = e.sched.open_chore(run_id, "fix the readme")
        chore = opened["path"]
        assert [os.path.normcase(p) for p in roots()] == [os.path.normcase(workspace), os.path.normcase(os.path.abspath(chore))]

        (Path(chore) / "README").write_text("r2\n", encoding="utf-8")
        _git(chore, "commit", "-q", "-am", "chore change")
        assert e.sched.close_chore(run_id, opened["chore_id"]) == {"closing": opened["chore_id"]}
        assert e.sched.drain(30)
        assert (repo / "README").read_text(encoding="utf-8") == "r2\n"  # merged into the base branch
        assert not os.path.exists(chore)  # torn down
        assert worktree.list_chores(run_id, repo=repo) == []
        assert roots() == [workspace]
    finally:
        e.close()


@pytest.mark.medium
def test_a_kept_chore_teardown_is_a_notice_and_listeners_fire(env):
    changes = []
    env.sched.add_chore_listener(lambda *a: changes.append(a))
    env.sched.add_chore_listener(lambda *a: 1 / 0)  # a raising listener breaks nothing
    run = env.sched.start_run("g", repo=env.repo)
    opened = env.sched.open_chore(run.run_id, "p")
    env.ops.chore_results.append(CloseResult("merged", merge_sha="m" * 40))
    env.ops.teardown_result = TeardownResult("kept", message="uncommitted work in README")
    env.sched.close_chore(run.run_id, opened["chore_id"])
    assert env.sched.drain(5)
    assert changes == [(run.run_id, "c1", "opened"), (run.run_id, "c1", "torn_down")]
    [(args, kw)] = env.ops.calls_to("teardown")
    assert args == (run.run_id, "c1") and kw["worktree_root"] == str(env.wt)
    bodies = [m.body for m in ledger.list_mail(run.run_id, "orchestrator", runs_root=env.runs)]
    assert any("were kept: uncommitted work in README" in b for b in bodies)

    # A close that doesn't merge leaves the chore open: no teardown, the listener says "closed".
    opened2 = env.sched.open_chore(run.run_id, "p2")
    env.ops.chore_results.append(CloseResult("verify_failed", message="tests failed"))
    env.sched.close_chore(run.run_id, opened2["chore_id"])
    assert env.sched.drain(5)
    assert changes[-1] == (run.run_id, "c2", "closed") and len(env.ops.calls_to("teardown")) == 1


@pytest.mark.medium
def test_a_run_listener_that_raises_breaks_no_end_run(env):
    seen = []
    env.sched.add_run_listener(lambda *a: 1 / 0)
    env.sched.add_run_listener(lambda *a: seen.append(a))
    run = env.sched.start_run("g", repo=env.repo)
    assert env.sched.end_run(run.run_id, failed=True) == {"ended": "failed"}
    assert seen == [(run.run_id, "failed")]
    run2 = env.sched.start_run("g2", repo=env.repo)
    env.sched.stop_run(run2.run_id)
    assert seen[-1] == (run2.run_id, "cancelled")


# ---------------------------------------------------------------------------
# detach_orchestrator and the orchestrator's PID (decision 12)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_detach_orchestrator_revokes_the_token_live_at_attach_and_tells_no_one(env):
    run = env.sched.start_run("g", repo=env.repo)
    token = env.sched.issue_orchestrator_token(run.run_id)
    port, other = FakeOrchestratorPort(None, None), FakeOrchestratorPort(None, None)
    env.sched.attach_orchestrator(run.run_id, port)
    assert env.sched.detach_orchestrator(run.run_id, other) is False
    assert env.sched.tokens.resolve(token) is not None
    assert env.sched.detach_orchestrator(run.run_id, port) is True
    assert env.sched.tokens.resolve(token) is None
    assert env.sched.orchestrator_queue(run.run_id)["attached"] is False
    assert env.notes(run.run_id) == []
    assert env.sched.detach_orchestrator(run.run_id, port) is False


@pytest.mark.medium
def test_the_orchestrators_pid_is_recorded_cleared_and_an_orphan_killed_at_resume(env):
    env.factory.pid = 4242
    env.process_ops.identities[4242] = ("alive", 111)
    run_id = env.host.start_run("g")["run_id"]
    env.port().started()
    run = ledger.get_run(run_id, runs_root=env.runs)
    assert (run.orchestrator_pid, run.orchestrator_pid_started) == (4242, 111)

    # A detach clears it.
    env.port().turn_ended()
    env.sched.detach_orchestrator(run_id, env.port())
    assert ledger.get_run(run_id, runs_root=env.runs).orchestrator_pid is None

    # A hard crash leaves it recorded: the next process's resume kills the orphan and clears it.
    ledger.record_orchestrator_pid(run_id, 4343, 222, runs_root=env.runs)
    env.process_ops.identities[4343] = ("alive", 222)
    fresh = Scheduler(runs_root=env.runs, ops=env.ops, port_factory=FakePortFactory(), worktree_root=env.wt,
                      process_ops=env.process_ops)
    try:
        fresh.resume()
    finally:
        fresh.shutdown()
    assert env.process_ops.killed == [4343]
    assert ledger.get_run(run_id, runs_root=env.runs).orchestrator_pid is None
    events = [e.text for e in ledger.list_events(run_id, runs_root=env.runs)]
    assert any("resume killed the orchestrator's orphaned process 4343" in t for t in events)

    # A PID the OS reused (another creation time) is cleared, and nothing is killed.
    ledger.record_orchestrator_pid(run_id, 4444, 333, runs_root=env.runs)
    env.process_ops.identities[4444] = ("alive", 999)
    fresh = Scheduler(runs_root=env.runs, ops=env.ops, port_factory=FakePortFactory(), worktree_root=env.wt,
                      process_ops=env.process_ops)
    try:
        fresh.resume()
    finally:
        fresh.shutdown()
    assert env.process_ops.killed == [4343]
    assert ledger.get_run(run_id, runs_root=env.runs).orchestrator_pid is None


@pytest.mark.medium
def test_an_exit_clears_the_orchestrators_pid(env):
    env.factory.pid = 5151
    env.process_ops.identities[5151] = ("alive", 1)
    run_id = env.host.start_run("g")["run_id"]
    env.port().started()
    assert ledger.get_run(run_id, runs_root=env.runs).orchestrator_pid == 5151
    env.port().exit()
    assert ledger.get_run(run_id, runs_root=env.runs).orchestrator_pid is None


@pytest.mark.medium
def test_clear_orchestrator_pid_is_a_compare_and_clear(env):
    run = ledger.open_run("g", runs_root=env.runs)
    ledger.record_orchestrator_pid(run.run_id, 10, 1, runs_root=env.runs)
    assert ledger.clear_orchestrator_pid(run.run_id, 11, runs_root=env.runs).orchestrator_pid == 10
    assert ledger.clear_orchestrator_pid(run.run_id, 10, runs_root=env.runs).orchestrator_pid is None
    with pytest.raises(ledger.LedgerError):
        ledger.record_orchestrator_pid(run.run_id, 0, None, runs_root=env.runs)


# ---------------------------------------------------------------------------
# Schema v5
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_a_v4_database_migrates_to_v5(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        for statement in ledger._SCHEMA_STATEMENTS:
            conn.execute(statement)
        for version in (2, 3, 4):
            for statement in ledger._MIGRATIONS[version]:  # noqa: SLF001
                conn.execute(statement)
        conn.execute(
            "INSERT INTO runs (run_id, goal, engine, status, created_at, base_branch, spawn_count, legacy, repo, "
            "wall_clock_extra_sec) VALUES ('run-0001', 'from O5', 'claude', 'active', "
            "'2026-09-26T00:00:00+00:00', 'main', 0, 0, 'C:/repo', 0.0)"
        )
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
    finally:
        conn.close()
    run = ledger.get_run("run-0001", runs_root=tmp_path)
    assert run.goal == "from O5" and (run.orchestrator_pid, run.orchestrator_pid_started) == (None, None)
    ledger.record_orchestrator_pid("run-0001", 77, 5, runs_root=tmp_path)
    assert ledger.get_run("run-0001", runs_root=tmp_path).orchestrator_pid == 77
    ledger.close_connections(tmp_path)
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == ledger._SCHEMA_VERSION == 7  # #062 H0: v6; #063 MM11: v7
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        assert {"orchestrator_pid", "orchestrator_pid_started"} <= cols
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The brief (decision 9)
# ---------------------------------------------------------------------------


def _tools_listed(brief):
    lines = brief.splitlines()
    start = lines.index("## Your tools") + 2
    names = []
    for line in lines[start:]:
        if not line.startswith("- "):
            break
        names.append(line[2:].split(":", 1)[0])
    return names


@pytest.mark.medium
@pytest.mark.parametrize("engine", ["claude", "agy"])
def test_the_brief_lists_exactly_the_engines_orchestrator_tools_and_no_token(tmp_path, engine):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("Use tabs in this repo.", encoding="utf-8")
    run = ledger.open_run("ship it", engine, base_branch="main", repo=str(repo), runs_root=tmp_path / "runs")
    roots = orchestrator_roots(run, runs_root=tmp_path / "runs", worktree_root=tmp_path / "wt",
                               profiles_dir=str(tmp_path / "engines"), list_chores=no_chores)
    brief = render_orchestrator_brief(run, engine=engine, start=RunStart(("C:/x/1-shot.png",)), roots=roots,
                                      runs_root=tmp_path / "runs", worktree_root=tmp_path / "wt")
    assert _tools_listed(brief) == [s.name for s in tool_specs.tools_for("orchestrator", engine)]
    assert ("run_command" in _tools_listed(brief)) == (engine == "agy")
    for spec in tool_specs.tools_for("orchestrator", engine):
        assert f"- {spec.name}: {spec.description}" in brief
    workspace = os.path.abspath(tmp_path / "runs" / "runs" / run.run_id / "orchestrator")
    for text in (
        "plan_add", "spawn_worker", "approve_result", "finish_task", "end_run",  # how a run works
        workspace, os.path.abspath(repo), os.path.abspath(tmp_path / "wt" / run.run_id),  # its folders
        "open_chore", "close_chore", ".github/**", "**/conftest.py",  # chores; Q10
        f"at most {ORCHESTRATION_CONFIG.max_spawns_per_run} workers spawned", "no approval path yet",
        os.path.join(workspace, "notes.md"), os.path.join(workspace, "CONVENTIONS.md"),
        "Use tabs in this repo.", "ship it", "C:/x/1-shot.png", "Start by writing your plan in your notes file",
        "your workspace, your open chores and the folders you may read",
        "## Waiting", "end your turn",  # live check (issue 4): never poll inside a turn
    ):
        assert text in brief, text
    assert ("run_command tool" in brief) == (engine == "agy") and ("Bash tool" in brief) == (engine == "claude")

    resumed = render_orchestrator_brief(run, engine=engine, resume_summary="# Ledger summary\nall fine",
                                        runs_root=tmp_path / "runs", worktree_root=tmp_path / "wt")
    assert "## You were restarted" in resumed and "all fine" in resumed and "ship it" not in resumed.split("## You were restarted")[1]
    assert _tools_listed(resumed) == _tools_listed(brief)
    with pytest.raises(ValueError):
        render_orchestrator_brief(run, engine=engine, runs_root=tmp_path / "runs")
    with pytest.raises(ValueError):
        render_orchestrator_brief(run, engine=engine, start=RunStart(), resume_summary="x", runs_root=tmp_path / "runs")


@pytest.mark.medium
def test_the_brief_submitted_carries_no_token(env):
    env.host.start_run("g")
    port = env.port()
    port.started()
    assert token_of(port) and token_of(port) not in port.submitted[0]
    assert token_of(port) not in repr(port.spec)


@pytest.mark.medium
def test_startup_reports_a_failed_resume_and_starts_nothing(env):
    def broken(**kw):
        raise RuntimeError("the ledger can't be read")

    env.sched.resume = broken
    report = env.host.startup()
    assert report["error"] == "resume failed: the ledger can't be read" and env.factory.ports == []


@pytest.mark.medium
def test_the_host_and_the_scheduler_stay_qt_free():
    """RunHost's module imports the Qt-signalling session only when it builds one (decision 11)."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    code = (
        "import sys; import src.orchestration.orchestrator, src.orchestration.scheduler, "
        "src.orchestration.mcp_tools, src.orchestration.summary; print('PyQt6' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


# ---------------------------------------------------------------------------
# Fix step F (review of O6): S1 the run ending while its orchestrator starts, S2 the startup gate,
# S3 hand-offs to a run with no orchestrator, N1/N2 the chore refresh
# ---------------------------------------------------------------------------


class Window:
    """A blocking fake for one step of RunHost._start_orchestrator: the start's thread waits
    there until `release()`, so the test ends the run from its own thread inside the window."""

    def __init__(self):
        self.armed = False
        self.inside = threading.Event()
        self.go = threading.Event()

    def pause(self):
        if self.armed:
            self.armed = False
            self.inside.set()
            assert self.go.wait(10), "the window was never released"

    def release(self):
        self.go.set()


def _end(env, run_id, how):
    if how == "stop_run":
        env.sched.stop_run(run_id)
    else:
        assert env.sched.end_run(run_id) == {"ended": "done"}


def _start_in_thread(env, run_id):
    out = {}
    thread = threading.Thread(target=lambda: out.update(env.host.start_orchestrator(run_id, "brief")), daemon=True)
    thread.start()
    return thread, out


def _assert_no_live_orchestrator(env, run_id):
    assert env.host.session(run_id) is None
    assert env.sched.orchestrator_queue(run_id)["attached"] is False
    assert env.sched.tokens.current(run_id, "orchestrator") is None
    for port in env.factory.ports:
        assert env.sched.tokens.resolve(token_of(port)) is None
        assert port.stopped or not port.started_ok
    assert [n for n in env.notes(run_id) if n.urgency == "urgent"] == []  # not a failure: the run ended


@pytest.mark.medium
@pytest.mark.parametrize("how", ["stop_run", "end_run"])
def test_s1_a_run_ending_while_its_profile_is_written_gets_no_session_and_no_token(make_env, how):
    window = Window()

    def list_chores(run_id, *, repo):
        window.pause()
        return []

    e = make_env(list_chores=list_chores)
    run = e.sched.start_run("g", repo=e.repo)
    window.armed = True
    thread, out = _start_in_thread(e, run.run_id)
    assert window.inside.wait(5)
    _end(e, run.run_id, how)  # its run listener fires now: no session is registered yet
    window.release()
    thread.join(10)
    assert out == {"refused": f"run {run.run_id} ended while its orchestrator was starting"}
    assert e.factory.ports == []  # refused at the token: an ended run gets none
    _assert_no_live_orchestrator(e, run.run_id)


@pytest.mark.medium
@pytest.mark.parametrize("how", ["stop_run", "end_run"])
def test_s1_a_run_ending_while_its_session_is_built_is_never_attached(make_env, how):
    e = make_env()
    window = Window()
    real_factory = e.factory

    def factory(spec, events):
        window.pause()
        return real_factory(spec, events)

    e.host._session_factory = factory
    run = e.sched.start_run("g", repo=e.repo)
    window.armed = True
    thread, out = _start_in_thread(e, run.run_id)
    assert window.inside.wait(5)
    _end(e, run.run_id, how)
    window.release()
    thread.join(10)
    assert out == {"refused": f"run {run.run_id} ended while its orchestrator was starting"}
    [port] = e.factory.ports
    assert not port.started_ok  # attach_orchestrator refused the ended run: never started
    _assert_no_live_orchestrator(e, run.run_id)


@pytest.mark.medium
@pytest.mark.parametrize("how", ["stop_run", "end_run"])
def test_s1_a_run_ending_while_its_session_starts_is_stopped_after_the_start(make_env, how):
    e = make_env()
    window = Window()
    real_factory = e.factory

    def factory(spec, events):
        port = real_factory(spec, events)
        real_start = port.start
        port.start = lambda: (window.pause(), real_start())
        return port

    e.host._session_factory = factory
    run = e.sched.start_run("g", repo=e.repo)
    window.armed = True
    thread, out = _start_in_thread(e, run.run_id)
    assert window.inside.wait(5)
    _end(e, run.run_id, how)  # registered by now: the listener stops it before its start returns
    window.release()
    thread.join(10)
    [port] = e.factory.ports
    assert out == {"refused": f"run {run.run_id} ended while its orchestrator was starting"}
    assert port.started_ok and port.stopped and port.stop_calls >= 2  # stopped again after the start
    _assert_no_live_orchestrator(e, run.run_id)


@pytest.mark.medium
def test_s1_an_ended_run_is_refused_a_token_and_an_attach(env):
    run = env.sched.start_run("g", repo=env.repo)
    env.sched.stop_run(run.run_id)
    with pytest.raises(Exception, match="cancelled; it takes no orchestrator"):
        env.sched.issue_orchestrator_token(run.run_id)
    with pytest.raises(Exception, match="cancelled; it takes no orchestrator"):
        env.sched.attach_orchestrator(run.run_id, FakeOrchestratorPort(None, None))
    assert env.sched.orchestrator_queue(run.run_id)["attached"] is False
    assert env.sched.tokens.current(run.run_id, "orchestrator") is None


# ---- S2: the startup gate ----------------------------------------------------------------------


def _blocking_resume(env, order):
    in_resume, release = threading.Event(), threading.Event()
    real_resume = env.sched.resume

    def resume(**kw):
        in_resume.set()
        assert release.wait(10)
        result = real_resume(**kw)
        order.append("resume returned")
        return result

    env.sched.resume = resume
    real_issue = env.sched.issue_orchestrator_token
    env.sched.issue_orchestrator_token = lambda run_id: (order.append("token"), real_issue(run_id))[1]
    return in_resume, release


@pytest.mark.medium
def test_s2_a_hand_off_during_resume_waits_for_it_then_proceeds(make_env):
    e = make_env(config=dataclasses.replace(ORCHESTRATION_CONFIG, startup_wait_sec=10.0))
    order = []
    in_resume, release = _blocking_resume(e, order)
    startup = threading.Thread(target=e.host.startup, daemon=True)
    startup.start()
    assert in_resume.wait(5) and not e.host.ready
    out = {}
    handing = threading.Thread(target=lambda: out.update(e.host.hand_off("do the thing")), daemon=True)
    handing.start()
    handing.join(0.3)
    assert handing.is_alive() and out == {}  # it waits for resume()
    assert e.factory.ports == [] and ledger.list_runs(runs_root=e.runs) == []
    tools = mcp_tools.ToolService(e.sched, runs_root=e.runs)
    try:
        with pytest.raises(mcp_tools.Unauthorized):
            tools.call("any-token", "plan_list", {})
        release.set()
        handing.join(10)
        startup.join(10)
        assert out["started"] is True and e.host.ready
        assert order == ["resume returned", "token"]  # no token before resume() returned
        assert isinstance(tools.call(token_of(e.port()), "plan_list", {}), dict)  # and it works after
    finally:
        tools.shutdown()


@pytest.mark.medium
def test_s2_the_entries_refuse_once_the_wait_runs_out(make_env):
    e = make_env(config=dataclasses.replace(ORCHESTRATION_CONFIG, startup_wait_sec=0.05), ready=False)
    run = e.sched.start_run("g", repo=e.repo)
    assert not e.host.ready
    for result in (e.host.hand_off("x"), e.host.start_run("x"), e.host.feed(run.run_id, "x"),
                   e.host.restart_orchestrator(run.run_id), e.host.start_orchestrator(run.run_id, "b")):
        assert result == {"refused": "orchestration is still starting; try again in a moment"}
    assert e.factory.ports == [] and e.sched.tokens.current(run.run_id, "orchestrator") is None
    e.host.mark_ready()
    assert e.host.hand_off("x")["fed"] is True


@pytest.mark.medium
def test_s2_a_failed_resume_still_opens_the_gate(make_env):
    e = make_env(ready=False)

    def broken(**kw):
        raise RuntimeError("the ledger can't be read")

    e.sched.resume = broken
    assert "error" in e.host.startup()
    assert e.host.ready and e.host.hand_off("x")["started"] is True


@pytest.mark.medium
def test_s2_a_host_is_gated_until_startup_by_default(tmp_path):
    sched = Scheduler(runs_root=tmp_path / "runs", ops=FakeWorktreeOps(tmp_path / "wt"), port_factory=FakePortFactory(),
                      worktree_root=tmp_path / "wt", process_ops=FakeProcessOps())
    try:
        host = RunHost(sched, engine_config=dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "e")),
                       runs_root=tmp_path / "runs", session_factory=OrchestratorFactory())
        assert host.ready is False
        host.startup()
        assert host.ready is True
    finally:
        sched.shutdown()
        ledger.close_connections(tmp_path / "runs")


# ---- S3: hand-offs to a run with no orchestrator -----------------------------------------------


@pytest.mark.medium
def test_s3_a_run_past_its_deadline_isnt_live_a_new_run_starts_and_names_it(env):
    stale = ledger.open_run("old goal", "claude", base_branch="main", repo=str(env.repo), runs_root=env.runs)
    _age_run(env.runs, stale.run_id, 2)
    result = env.host.hand_off("a brand-new request")
    assert result["started"] is True and result["run_id"] != stale.run_id
    assert result["stale_run"] == stale.run_id and result["stale_run_attached"] is False
    assert result["orchestrator_attached"] is True
    assert orchestrator.orchestrator_status_text(result) == (
        f"Run {stale.run_id} is past its time limit and has no orchestrator.")
    # The new run is now the repo's live run.
    assert env.host.hand_off("more")["run_id"] == result["run_id"]


@pytest.mark.medium
def test_s3_a_live_run_whose_orchestrator_crashed_is_restarted_then_fed(env):
    run_id = env.host.start_run("g")["run_id"]
    first = env.port()
    first.started()
    first.turn_ended()
    first.exit("exit")  # a crash: no orchestrator attached now
    assert env.sched.orchestrator_queue(run_id)["attached"] is False
    result = env.host.hand_off("please also do this")
    assert result["fed"] is True and result["run_id"] == run_id
    assert result["orchestrator_restarted"] is True and result["orchestrator_attached"] is True
    new = env.port()
    assert new is not first
    new.started()
    assert "## You were restarted" in new.submitted[0]  # the resume brief first ...
    new.turn_ended()
    assert result["mail_id"] in new.submitted[1]  # ... then the mail
    assert "was restarted" in orchestrator.orchestrator_status_text(result)


@pytest.mark.medium
def test_s3_a_failed_restart_is_in_the_result_and_the_words(env):
    run_id = env.host.start_run("g")["run_id"]
    env.port().started()
    env.port().turn_ended()
    env.port().exit("exit")
    env.factory.start_errors.append(RuntimeError("claude couldn't start"))
    result = env.host.feed(run_id, "hello?")
    assert result["fed"] is True and result["orchestrator_attached"] is False
    assert "couldn't start" in result["orchestrator_restart_failed"]
    text = orchestrator.orchestrator_status_text(result)
    assert text.startswith(f"No orchestrator is running for run {run_id} (restarting it failed:")
    assert "waits unread" in text


@pytest.mark.medium
def test_s3_a_run_past_its_deadline_is_fed_without_a_restart(env):
    stale = ledger.open_run("old goal", "claude", base_branch="main", repo=str(env.repo), runs_root=env.runs)
    _age_run(env.runs, stale.run_id, 2)
    result = env.host.feed(stale.run_id, "hello")
    assert result["fed"] is True and result["orchestrator_attached"] is False
    assert "orchestrator_restarted" not in result and "orchestrator_restart_failed" not in result
    assert env.factory.ports == []  # no usage spent on a stale run
    assert orchestrator.orchestrator_status_text(result) == (
        f"No orchestrator is running for run {stale.run_id}, so this waits unread until one is started.")


@pytest.mark.medium
def test_s3_results_carry_orchestrator_attached(env):
    first = env.host.start_run("g")
    assert first["orchestrator_attached"] is True and "stale_run" not in first
    env.port().started()
    env.port().turn_ended()
    fed = env.host.feed(first["run_id"], "more")
    assert fed["orchestrator_attached"] is True and "orchestrator_restarted" not in fed
    assert orchestrator.orchestrator_status_text(fed) == "" == orchestrator.orchestrator_status_text({"refused": "x"})


# ---- N1 / N2: the chore refresh ------------------------------------------------------------------


@pytest.mark.medium
def test_n1_concurrent_chore_refreshes_never_restore_a_torn_down_chore(make_env):
    state = {"mode": "none"}
    listed_old, go_on = threading.Event(), threading.Event()

    def list_chores(run_id, *, repo):
        wt = state.get("wt")
        if state["mode"] == "old":
            state["mode"] = "new"
            answer = [("c1", wt / "chores" / "c1"), ("c2", wt / "chores" / "c2")]
            listed_old.set()
            go_on.wait(5)  # descheduled between the listing and the write
            return answer
        if state["mode"] == "new":
            return [("c2", wt / "chores" / "c2")]
        return []

    e = make_env(list_chores=list_chores)
    run_id = e.host.start_run("g")["run_id"]
    state["wt"] = e.wt / run_id
    state["mode"] = "old"
    older = threading.Thread(target=e.host._on_chores_changed, args=(run_id, "c2", "opened"))
    older.start()
    assert listed_old.wait(5)
    newer = threading.Thread(target=e.host._on_chores_changed, args=(run_id, "c1", "torn_down"))
    newer.start()
    newer.join(0.2)
    assert newer.is_alive()  # it waits for the older refresh: list-then-write is one step per run
    go_on.set()
    older.join(5)
    newer.join(5)
    roots = json.loads(e.roots_file(run_id).read_text(encoding="utf-8"))["roots"]
    assert [os.path.normcase(r) for r in roots] == [
        os.path.normcase(os.path.abspath(e.runs / "runs" / run_id / "orchestrator")),
        os.path.normcase(os.path.abspath(state["wt"] / "chores" / "c2")),
    ]


class _SlowDict(dict):
    """A dict whose serialization pauses (json.dump with an indent walks `items()`), so a writer
    can be held with its temp file open while another writer of the same path runs."""

    def __init__(self, *a, inside, go, **kw):
        super().__init__(*a, **kw)
        self._inside, self._go = inside, go

    def items(self):
        self._inside.set()
        assert self._go.wait(10)
        return super().items()


class _SlowRoots(orchestrator.AgentRoots):
    def as_json(self):
        return _SlowDict(super().as_json(), inside=self.inside, go=self.go)


@pytest.mark.medium
@pytest.mark.parametrize("which", ["write_json", "write_roots_file"])
def test_n1_concurrent_writers_never_share_a_temp_file(tmp_path, which):
    from src.engine_profiles import write_json

    inside, go = threading.Event(), threading.Event()
    target = tmp_path / "f" / ("settings.json" if which == "write_json" else "roots.json")
    if which == "write_json":
        first = lambda: write_json(str(target), _SlowDict({"roots": ["first"]}, inside=inside, go=go))  # noqa: E731
        second = lambda: write_json(str(target), {"roots": ["second"]})  # noqa: E731
    else:
        slow = _SlowRoots(("C:/first",), ())
        object.__setattr__(slow, "inside", inside)
        object.__setattr__(slow, "go", go)
        first = lambda: orchestrator.write_roots_file(target, slow)  # noqa: E731
        second = lambda: orchestrator.write_roots_file(target, orchestrator.AgentRoots(("C:/second",), ()))  # noqa: E731
    errors = []

    def run_first():
        try:
            first()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    held = threading.Thread(target=run_first)
    held.start()
    assert inside.wait(5)  # the first writer holds its temp file open
    second()  # a shared temp name: this truncates the first's file, and its replace is refused
    assert json.loads(target.read_text(encoding="utf-8"))["roots"][0].endswith("second")
    go.set()
    held.join(10)
    assert errors == []
    assert json.loads(target.read_text(encoding="utf-8"))["roots"][0].endswith("first")  # the last replace, whole
    assert [p.name for p in target.parent.iterdir()] == [target.name]  # no temp file left


def _chores_listed(wt_root):
    listed = {"chores": ["c1"], "fail": False}

    def list_chores(run_id, *, repo):
        if listed["fail"]:
            raise RuntimeError("git worktree list failed")
        return [(c, wt_root / run_id / "chores" / c) for c in listed["chores"]]

    return listed, list_chores


@pytest.mark.medium
def test_n2_a_failed_chore_listing_leaves_only_the_workspace_writable(tmp_path):
    listed, list_chores = _chores_listed(tmp_path / "wt")
    e = Env(tmp_path, list_chores=list_chores)
    try:
        run_id = e.host.start_run("g")["run_id"]
        workspace = os.path.abspath(e.runs / "runs" / run_id / "orchestrator")
        assert len(json.loads(e.roots_file(run_id).read_text(encoding="utf-8"))["roots"]) == 2  # c1 open
        listed["fail"] = True
        e.host._on_chores_changed(run_id, "c2", "opened")
        written = json.loads(e.roots_file(run_id).read_text(encoding="utf-8"))
        assert written["roots"] == [workspace]
        assert os.path.abspath(e.repo) in written["read_roots"]
        events = [ev.text for ev in ledger.list_events(run_id, runs_root=e.runs) if ev.category == "error"]
        assert any("couldn't be refreshed after chore c2 opened" in t and "git worktree list failed" in t for t in events)
    finally:
        e.close()


@pytest.mark.medium
def test_n2_an_unreadable_run_fails_closed_on_agy_too(tmp_path, monkeypatch):
    from src.engine_profiles import agy_folder_grant

    listed, list_chores = _chores_listed(tmp_path / "wt")
    e = Env(tmp_path, config=dataclasses.replace(TEST_CONFIG, orchestrator_engine="agy"), list_chores=list_chores)
    try:
        run_id = e.host.start_run("g")["run_id"]
        settings = (Path(e.engine_config.profiles_dir) / "orchestrator" / "agy" / run_id / ".gemini"
                    / "antigravity-cli" / "settings.json")
        workspace = os.path.abspath(e.runs / "runs" / run_id / "orchestrator")

        def grants():
            return json.loads(settings.read_text(encoding="utf-8"))["permissions"]["allow"]

        assert len([g for g in grants() if g.startswith("write_file(")]) == 3  # the workspace, c1 and the chores folder (issue 15)

        def unreadable(*a, **kw):
            raise ledger.LedgerError("the ledger can't be read")

        monkeypatch.setattr(orchestrator.ledger, "get_run", unreadable)
        e.host._on_chores_changed(run_id, "c1", "torn_down")
        monkeypatch.undo()
        assert [g for g in grants() if g.startswith("write_file(")] == [agy_folder_grant("write_file", workspace)]
        assert not any(g.startswith("command(") for g in grants())
        events = [ev.text for ev in ledger.list_events(run_id, runs_root=e.runs) if ev.category == "error"]
        assert any("the ledger can't be read" in t for t in events)
    finally:
        e.close()


# ---------------------------------------------------------------------------
# elevation_target and describe_hand_off (#063 MM10)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_elevation_target_no_live_run(env):
    target = env.host.elevation_target()
    assert target == {
        "repo": os.path.abspath(env.repo),
        "live_run_id": None,
    }


@pytest.mark.medium
def test_elevation_target_with_live_run(env):
    started = env.host.start_run("active task")
    run_id = started["run_id"]
    target = env.host.elevation_target()
    assert target == {
        "repo": os.path.abspath(env.repo),
        "live_run_id": run_id,
    }


@pytest.mark.medium
def test_elevation_target_with_stale_run(env):
    run = ledger.open_run("stale task", "claude", base_branch="main", repo=str(env.repo), runs_root=env.runs)
    _age_run(env.runs, run.run_id, 2)
    target = env.host.elevation_target()
    assert target == {
        "repo": os.path.abspath(env.repo),
        "live_run_id": None,
    }


@pytest.mark.medium
def test_elevation_target_before_startup_times_out(tmp_path):
    fast_config = dataclasses.replace(TEST_CONFIG, startup_wait_sec=0.01)
    e = Env(tmp_path, config=fast_config, ready=False)
    try:
        target = e.host.elevation_target()
        assert target == {"refused": STILL_STARTING}
    finally:
        e.close()


@pytest.mark.medium
def test_elevation_target_after_shutdown(env):
    env.host.shutdown()
    target = env.host.elevation_target()
    assert target == {"refused": "orchestration is shut down"}


@pytest.mark.medium
def test_elevation_target_no_target_repo(tmp_path):
    no_repo_config = dataclasses.replace(TEST_CONFIG, target_repo=None)
    e = Env(tmp_path, config=no_repo_config, cwd_repo=lambda: None)
    try:
        target = e.host.elevation_target()
        assert "refused" in target and "no target repository" in target["refused"]
    finally:
        e.close()


@pytest.mark.medium
def test_elevation_target_refused_when_the_branch_check_fails(env):
    # a detached HEAD or a folder that isn't a repository: the scheduler's check raises, so no card
    env.ops.detached = True
    target = env.host.elevation_target()
    assert target == {
        "refused": f"can't hand work to the orchestrator in {os.path.abspath(env.repo)}: "
        f"{os.path.abspath(env.repo)} is on a detached HEAD"
    }
    assert env.ops.calls_to("current_branch") == [((os.path.abspath(env.repo),), {})]
    assert ledger.list_runs(runs_root=env.runs) == []


@pytest.mark.medium
def test_elevation_target_refusal_keeps_only_the_errors_first_line(env):
    env.ops.raise_once["current_branch"] = worktree.WorktreeError(
        "C:/tools/test is on a detached HEAD (or not a repository); check out a branch first.\n"
        "fatal: not a git repository"
    )
    target = env.host.elevation_target()
    assert target == {
        "refused": f"can't hand work to the orchestrator in {os.path.abspath(env.repo)}: "
        "C:/tools/test is on a detached HEAD (or not a repository); check out a branch first."
    }
    assert "fatal" not in target["refused"]
    assert ledger.list_runs(runs_root=env.runs) == []
    # the check passes again once the repo is fine
    assert env.host.elevation_target()["repo"] == os.path.abspath(env.repo)


@pytest.mark.medium
def test_elevation_target_refusal_of_any_exception_never_raises(env):
    env.ops.raise_once["current_branch"] = OSError("git not found")
    target = env.host.elevation_target()
    assert target["refused"].endswith(": git not found")


@pytest.mark.medium
def test_elevation_target_never_mutates_ledger(env):
    run_id = env.host.start_run("initial task")["run_id"]
    runs_before = [(r.run_id, r.status, r.created_at) for r in ledger.list_runs(runs_root=env.runs)]
    events_before = [e.seq for e in ledger.list_events(run_id, runs_root=env.runs)]
    mail_before = [m.id for m in ledger.list_mail(run_id, "orchestrator", runs_root=env.runs)]
    target = env.host.elevation_target()
    assert target["live_run_id"] == run_id
    runs_after = [(r.run_id, r.status, r.created_at) for r in ledger.list_runs(runs_root=env.runs)]
    events_after = [e.seq for e in ledger.list_events(run_id, runs_root=env.runs)]
    mail_after = [m.id for m in ledger.list_mail(run_id, "orchestrator", runs_root=env.runs)]
    assert runs_before == runs_after
    assert events_before == events_after
    assert mail_before == mail_after


def test_describe_hand_off_shapes():
    assert describe_hand_off(None) == ""
    assert describe_hand_off("not-a-dict") == ""
    assert describe_hand_off({"unavailable": True}) == HANDOFF_UNAVAILABLE
    assert describe_hand_off({"refused": "git index locked"}) == "Not handed off: git index locked"
    assert describe_hand_off({"run_id": "run-001", "fed": True}) == "Added to run run-001."
    assert describe_hand_off({"run_id": "run-002", "started": True}) == "Handed to the orchestrator: run run-002."
    assert (
        describe_hand_off({"run_id": "run-003", "started": False, "orchestrator": {"refused": "process crashed"}})
        == "Handed to the orchestrator: run run-003, but its orchestrator didn't start. process crashed"
    )

