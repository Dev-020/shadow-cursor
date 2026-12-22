"""
#038 O7 step R1 (internal notes decisions 14 and 16-18): `RunHost`'s user controls --
stop a worker, stop and extend a run, whether an orchestrator is attached, kept work (list and
discard), and the protected-close approval (the scheduler files it; the user approves or declines
it through the host) -- and that none of them is an agent tool.

Fake ports throughout (tests/scheduler_test_helpers.py). Fake worktree operations except where
kept work or a real merge must exist: those use real git in a throwaway repo under tmp_path, with
the worker's commits made in its worktree by the test (as tests/test_orchestration_scheduler_git.py
does). Never this repository's primary tree.
Run: python -m pytest tests/test_orchestration_run_controls.py
"""

import dataclasses
from datetime import timedelta
import inspect
import os
import shutil
import subprocess
import threading
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, mcp_tools, tool_specs
from src.orchestration.models import ApprovalStatus, RunStatus, TaskStatus, TransitionSource, WorkerState
from src.orchestration.orchestrator import STILL_STARTING, RunHost
from src.orchestration.scheduler import WorktreeOps
from src.orchestration.worktree import CloseResult
from test_orchestration_orchestrator import TEST_CONFIG, Env

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git isn't installed")
PASS = "exit 0"
USER = TransitionSource.USER

# Decision 16: RunHost's user-only controls. None may become an agent tool.
USER_CONTROLS = (
    "stop_worker", "stop_run", "extend_run", "orchestrator_attached", "kept_work", "discard_kept_work",
    "approve_protected_close", "decline_protected_close", "kept_work_all",
)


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


@pytest.fixture
def env(make_env):
    return make_env()


def _spawn(e, *, touches=("src/**",), started=True):
    """A run (started on the scheduler, no orchestrator session), one task and its worker."""
    run = e.sched.start_run("goal", repo=e.repo)
    task = ledger.open_task(run.run_id, "work", touches=list(touches), runs_root=e.runs)
    wid = e.sched.spawn(run.run_id, [task.id])["worker_id"]
    assert e.sched.drain(10)
    port = e.workers.port(wid)
    if started:
        port.started()
    return run.run_id, task.id, wid, port


def _events(e, run_id):
    return [ev.text for ev in ledger.list_events(run_id, runs_root=e.runs)]


# ---------------------------------------------------------------------------
# Not agent tools
# ---------------------------------------------------------------------------


def test_none_of_the_user_controls_is_an_agent_tool():
    for name in USER_CONTROLS:
        assert callable(getattr(RunHost, name)), name
    tools = {s.name for s in tool_specs.tools_for_role(tool_specs.ORCHESTRATOR) + tool_specs.tools_for_role(tool_specs.WORKER)}
    handlers = set(mcp_tools._DEFAULT_HANDLERS)
    # `stop_worker` is also the orchestrator's own tool (O5a), which calls the scheduler with source
    # tool; it never reaches RunHost. Every other control has no tool of that name at all.
    assert (set(USER_CONTROLS) & tools) == (set(USER_CONTROLS) & handlers) == {"stop_worker"}
    for spec in (tool_specs.get_spec("retry_close"), tool_specs.get_spec("close_chore")):
        assert "allow_protected" not in spec.input_schema.get("properties", {})
    source = inspect.getsource(mcp_tools)
    assert "RunHost" not in source and "run_host" not in source
    for name in ("approve_protected_close", "decline_protected_close", "discard_kept_work", "kept_work",
                 "extend_run", "resolve_approval"):
        assert name not in source, name


# ---------------------------------------------------------------------------
# The pass-throughs: the startup gate, refusals as dicts, source USER
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_every_control_waits_for_startup_then_refuses(make_env):
    e = make_env(config=dataclasses.replace(TEST_CONFIG, startup_wait_sec=0.05), ready=False)
    refused = {"refused": STILL_STARTING}
    assert e.host.stop_worker("run-0001", "w-run-0001-1") == refused
    assert e.host.stop_run("run-0001") == refused
    assert e.host.extend_run("run-0001", 1800) == refused
    assert e.host.discard_kept_work("run-0001", "w-run-0001-1") == refused
    assert e.host.approve_protected_close("run-0001", "APPROVAL-001") == refused
    assert e.host.decline_protected_close("run-0001", "APPROVAL-001") == refused
    assert e.host.kept_work("run-0001") == []
    assert e.host.kept_work_all(e.repo) == []
    assert e.host.orchestrator_attached("run-0001") is False
    e.host.mark_ready()
    assert e.host.stop_run("run-0001")["refused"] != STILL_STARTING  # now it asks the scheduler


@pytest.mark.medium
def test_the_controls_pass_source_user_to_the_scheduler(env, monkeypatch):
    calls = []

    def spy(name):
        def call(*args, **kwargs):
            calls.append((name, args, kwargs))
            return {"ok": name}
        return call

    for name in ("stop_worker", "stop_run", "extend_run"):
        monkeypatch.setattr(env.sched, name, spy(name))
    assert env.host.stop_worker("run-0001", "w-run-0001-1") == {"ok": "stop_worker"}
    assert env.host.stop_run("run-0001") == {"ok": "stop_run"}
    assert env.host.extend_run("run-0001", 1800) == {"ok": "extend_run"}
    assert calls == [
        ("stop_worker", ("run-0001", "w-run-0001-1"), {"source": USER}),
        ("stop_run", ("run-0001",), {"source": USER}),
        ("extend_run", ("run-0001", 1800), {"source": USER}),
    ]


@pytest.mark.medium
def test_the_controls_return_refusals_as_dicts_and_never_raise(env, monkeypatch):
    rid, _task, wid, _port = _spawn(env)
    assert "refused" in env.host.stop_worker(rid, f"w-{rid}-9")
    assert "refused" in env.host.extend_run(rid, -5)
    assert "refused" in env.host.stop_run("run-0099")
    assert "refused" in env.host.discard_kept_work(rid, f"w-{rid}-9")
    assert "refused" in env.host.approve_protected_close(rid, "APPROVAL-009")
    assert env.host.kept_work("run-0099") == []

    def boom(*a, **k):
        raise RuntimeError("the scheduler fell over")

    monkeypatch.setattr(env.sched, "stop_run", boom)
    assert env.host.stop_run(rid) == {"refused": "stop_run failed: the scheduler fell over"}

    env.host.shutdown()
    assert env.host.stop_worker(rid, wid) == {"refused": "orchestration is shut down"}


@pytest.mark.medium
def test_stop_worker_stops_its_set_with_source_user(env):
    rid, task, wid, port = _spawn(env)
    assert env.host.stop_worker(rid, wid) == {"stopped": wid, "cancelled": [task]}
    assert ledger.get_worker(rid, wid, runs_root=env.runs).state == WorkerState.STOPPED
    assert ledger.get_task(rid, task, runs_root=env.runs).status == TaskStatus.CANCELLED
    assert port.stopped
    assert f"worker {wid}: working -> stopped (user)" in _events(env, rid)
    assert env.host.stop_worker(rid, wid) == {"already": "stopped"}


@pytest.mark.medium
def test_stop_run_cancels_the_run_and_extend_run_moves_its_deadline(env):
    rid, _task, wid, _port = _spawn(env)
    before = ledger.run_deadline(ledger.get_run(rid, runs_root=env.runs), env.config.run_wall_clock_sec)
    extended = env.host.extend_run(rid, 1800)
    assert extended["run_id"] == rid and extended["deadline"] == (before + timedelta(seconds=1800)).isoformat()
    assert any("extended by 1800s (user)" in t for t in _events(env, rid))

    result = env.host.stop_run(rid)
    assert result["run"] == "cancelled" and wid in result["workers"]
    assert ledger.get_run(rid, runs_root=env.runs).status == RunStatus.CANCELLED
    assert "refused" in env.host.extend_run(rid, 1800)  # only an ACTIVE run is extended


@pytest.mark.medium
def test_orchestrator_attached_follows_the_session(env):
    started = env.host.start_run("a goal")
    rid = started["run_id"]
    assert env.host.orchestrator_attached(rid) is True
    env.port().exit()
    assert env.host.orchestrator_attached(rid) is False
    assert env.host.orchestrator_attached("run-0099") is False


# ---------------------------------------------------------------------------
# The protected close: the approval (fake worktree operations)
# ---------------------------------------------------------------------------


def _protected(files=("AGENTS.md",)):
    return CloseResult("awaiting_user", files=list(files), protected=True, tip_sha="a" * 40, base_sha="b" * 40,
                       message="the diff touches protected paths (plan Q10); the user must approve this close")


def _waiting(e, rid):
    return [a for a in ledger.list_approvals(rid, runs_root=e.runs) if a.status == ApprovalStatus.WAITING]


@pytest.mark.medium
def test_a_protected_close_files_one_waiting_approval_and_the_notices_stay(env):
    env.ops.close_results = [_protected(("AGENTS.md", ".github/ci.yml")), _protected(("AGENTS.md", ".github/ci.yml"))]
    rid, _task, wid, _port = _spawn(env)
    assert env.sched.finish(rid, wid) == {"closing": wid}
    assert env.sched.drain(10)

    [approval] = _waiting(env, rid)
    assert approval.requester == wid
    assert approval.command == f"merge claim/{rid}/{wid} into main"
    assert approval.description.splitlines() == ["AGENTS.md", ".github/ci.yml"]
    # O7 review (B1): the host keeps the tip and files the card lists, which the approval binds
    assert env.host._protected_approvals == {
        (rid, approval.approval_id): {"worker_id": wid, "tip_sha": "a" * 40, "files": ["AGENTS.md", ".github/ci.yml"]},
    }
    notes = [n.text for n in ledger.list_notifications(rid, runs_root=env.runs)]
    assert any("waiting on the user" in t for t in notes)  # the user's notice is unchanged
    assert any("awaiting_user" in m.body for m in ledger.list_unread(rid, "orchestrator", runs_root=env.runs))

    # The orchestrator re-drives it without the user: still waiting, and no second approval.
    assert env.sched.retry_close(rid, wid) == {"closing": wid}
    assert env.sched.drain(10)
    assert [a.approval_id for a in _waiting(env, rid)] == [approval.approval_id]
    assert len(ledger.list_approvals(rid, runs_root=env.runs)) == 1


@pytest.mark.medium
def test_a_dirty_primary_tree_files_no_approval(env):
    env.ops.close_results = [CloseResult(
        "awaiting_user", files=["README.md"], message="the primary tree has uncommitted changes",
    )]
    rid, _task, wid, _port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    assert ledger.list_approvals(rid, runs_root=env.runs) == []
    assert any("waiting on the user" in n.text for n in ledger.list_notifications(rid, runs_root=env.runs))


@pytest.mark.medium
def test_decline_resolves_denied_and_mails_the_orchestrator(env):
    env.ops.close_results = [_protected(("AGENTS.md", "CLAUDE.md"))]
    rid, _task, wid, _port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [approval] = _waiting(env, rid)

    result = env.host.decline_protected_close(rid, approval.approval_id)

    assert result == {"declined": approval.approval_id, "worker_id": wid, "mailed": True}
    assert ledger.get_approval(rid, approval.approval_id, runs_root=env.runs).status == ApprovalStatus.DENIED
    mail = [m for m in ledger.list_unread(rid, "orchestrator", runs_root=env.runs) if "declined" in m.body]
    assert [(m.from_, m.body) for m in mail] == [
        (ledger.SYSTEM_SENDER, f"The user declined the change to AGENTS.md, CLAUDE.md. Redirect {wid} or stop it."),
    ]
    assert env.ops.calls_to("retry_close") == []  # nothing was merged
    assert ledger.get_worker(rid, wid, runs_root=env.runs).state == WorkerState.WORKING
    assert "refused" in env.host.decline_protected_close(rid, approval.approval_id)  # once
    assert "refused" in env.host.approve_protected_close(rid, approval.approval_id)


@pytest.mark.medium
def test_an_approval_this_process_didnt_file_cant_be_approved_or_declined(env):
    rid, _task, wid, _port = _spawn(env)
    forged = ledger.request_approval(rid, f"merge claim/{rid}/{wid} into main", "AGENTS.md", wid, runs_root=env.runs)

    assert "wasn't filed by this app session" in env.host.approve_protected_close(rid, forged)["refused"]
    assert "wasn't filed by this app session" in env.host.decline_protected_close(rid, forged)["refused"]
    assert ledger.get_approval(rid, forged, runs_root=env.runs).status == ApprovalStatus.WAITING
    assert env.ops.calls_to("retry_close") == []


@pytest.mark.medium
def test_approve_is_refused_once_the_worker_isnt_working(env):
    env.ops.close_results = [_protected()]
    rid, _task, wid, _port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [approval] = _waiting(env, rid)
    # #038 O7 R2: a stop or an interruption through the scheduler now expires the approval first
    # (the tests below); the host's own guard is for a worker moved some other way.
    ledger.transition(rid, "worker", [wid], expect=WorkerState.WORKING, to=WorkerState.INTERRUPTED,
                      source=TransitionSource.PROCESS, runs_root=env.runs)
    assert "not working" in env.host.approve_protected_close(rid, approval.approval_id)["refused"]
    assert ledger.get_approval(rid, approval.approval_id, runs_root=env.runs).status == ApprovalStatus.WAITING
    assert env.ops.calls_to("retry_close") == []


@pytest.mark.medium
def test_a_stop_expires_the_workers_waiting_approval(env):
    """#038 O7 R2 (settled by the Orchestrator): a worker that leaves WORKING for a terminal state
    has its WAITING approval resolved DENIED, with an event saying why."""
    env.ops.close_results = [_protected()]
    rid, _task, wid, _port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [approval] = _waiting(env, rid)

    assert "stopped" in env.host.stop_worker(rid, wid)

    assert ledger.get_approval(rid, approval.approval_id, runs_root=env.runs).status == ApprovalStatus.DENIED
    assert any(f"approval {approval.approval_id} expired: {wid} left WORKING" in t and "stopped (user)" in t
               for t in _events(env, rid))
    assert "already denied" in env.host.approve_protected_close(rid, approval.approval_id)["refused"]
    assert env.host._protected_approvals == {}
    assert env.ops.calls_to("retry_close") == []


@pytest.mark.medium
def test_an_interruption_expires_the_workers_waiting_approval(env):
    env.ops.close_results = [_protected()]
    rid, _task, wid, port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [approval] = _waiting(env, rid)

    port.exit("exit")

    assert ledger.get_worker(rid, wid, runs_root=env.runs).state == WorkerState.INTERRUPTED
    assert ledger.get_approval(rid, approval.approval_id, runs_root=env.runs).status == ApprovalStatus.DENIED
    assert any(f"approval {approval.approval_id} expired" in t and "interrupted" in t for t in _events(env, rid))


@pytest.mark.medium
def test_approve_passes_the_listed_tip_to_the_re_drive(env):
    """O7 review (B1): the approval re-drives the close bound to the tip its card listed."""
    env.ops.close_results = [_protected(), CloseResult("no_changes")]
    rid, _task, wid, _port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [approval] = _waiting(env, rid)

    assert env.host.approve_protected_close(rid, approval.approval_id)["close"] == {"closing": wid}
    assert env.sched.drain(10)
    [(_args, kwargs)] = env.ops.calls_to("retry_close")
    assert kwargs["allow_protected"] is True and kwargs["approved_tip"] == "a" * 40


def _protected_at(tip, files=("AGENTS.md",)):
    return CloseResult("awaiting_user", files=list(files), protected=True, tip_sha=tip, base_sha="b" * 40,
                       message="the diff touches protected paths (plan Q10); the user must approve this close")


@pytest.mark.medium
def test_a_close_waiting_on_another_tip_or_other_files_expires_the_old_approval_and_files_a_fresh_one(env):
    """O7 review (B1): the card always lists what would merge. The same tip and files keep the
    WAITING approval; a moved tip, or another protected set, expires it (DENIED, with an event)
    and files a fresh one, which the host knows with its own tip."""
    env.ops.close_results = [
        _protected_at("a" * 40), _protected_at("a" * 40), _protected_at("c" * 40),
        _protected_at("c" * 40, ("AGENTS.md", "CLAUDE.md")),
    ]
    rid, _task, wid, _port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [first] = _waiting(env, rid)
    env.sched.retry_close(rid, wid)  # the same close again: kept
    assert env.sched.drain(10)
    assert [a.approval_id for a in _waiting(env, rid)] == [first.approval_id]

    env.sched.retry_close(rid, wid)  # the worker committed again: another tip
    assert env.sched.drain(10)
    [second] = _waiting(env, rid)
    assert second.approval_id != first.approval_id
    assert ledger.get_approval(rid, first.approval_id, runs_root=env.runs).status == ApprovalStatus.DENIED
    assert any(f"approval {first.approval_id} expired: {wid}'s close now waits on another tip" in t
               for t in _events(env, rid))
    assert "already denied" in env.host.approve_protected_close(rid, first.approval_id)["refused"]
    assert env.host._protected_approvals[(rid, second.approval_id)]["tip_sha"] == "c" * 40

    env.sched.retry_close(rid, wid)  # the same tip, another protected set
    assert env.sched.drain(10)
    [third] = _waiting(env, rid)
    assert third.description.splitlines() == ["AGENTS.md", "CLAUDE.md"]
    assert ledger.get_approval(rid, second.approval_id, runs_root=env.runs).status == ApprovalStatus.DENIED
    assert env.ops.calls_to("retry_close") and not [k for _a, k in env.ops.calls_to("retry_close")
                                                    if k.get("allow_protected")]


@pytest.mark.medium
def test_a_waiting_row_this_scheduler_didnt_file_doesnt_block_the_real_approval(env):
    """O7 review (N1): "one WAITING approval per worker" counts only the ones this scheduler
    filed; a ledger row alone (another process's, or a forged one) never stops the card."""
    rid, _task, wid, _port = _spawn(env)
    foreign = ledger.request_approval(rid, f"merge claim/{rid}/{wid} into main", "AGENTS.md", wid, runs_root=env.runs)
    env.ops.close_results = [_protected()]
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [real] = [a for a in _waiting(env, rid) if a.approval_id != foreign]
    assert set(k[1] for k in env.host._protected_approvals) == {real.approval_id}


@pytest.mark.medium
def test_approve_is_refused_while_a_close_is_in_flight_and_nothing_is_resolved(env):
    """O7 review (S4): approving while the orchestrator's own retry_close runs would spend the
    approval on a close that isn't the protected re-drive; it is refused before anything is
    resolved, and the approval can be used once that close is over."""
    gate, entered = threading.Event(), threading.Event()

    def gated(run_id, worker_id, runs_root):
        entered.set()
        gate.wait(10)
        return _protected()

    env.ops.close_results = [_protected(), gated, CloseResult("no_changes")]
    rid, _task, wid, _port = _spawn(env)
    env.sched.finish(rid, wid)
    assert env.sched.drain(10)
    [approval] = _waiting(env, rid)
    env.sched.retry_close(rid, wid)
    assert entered.wait(10)
    try:
        result = env.host.approve_protected_close(rid, approval.approval_id)
    finally:
        gate.set()
    assert result == {"refused": f"A close is running for {wid}; approve again when it has finished."}
    assert env.sched.drain(10)
    assert ledger.get_approval(rid, approval.approval_id, runs_root=env.runs).status == ApprovalStatus.WAITING
    assert [a.approval_id for a in _waiting(env, rid)] == [approval.approval_id]  # same tip and files: kept

    assert env.host.approve_protected_close(rid, approval.approval_id)["close"] == {"closing": wid}
    assert env.sched.drain(10)
    assert [k for _a, k in env.ops.calls_to("retry_close") if k.get("allow_protected")]


@pytest.mark.medium
def test_discard_is_refused_while_a_claim_disposal_is_running(env):
    """O7 review (N5): a stop's claim disposal running on the executor counts as in flight, so
    the user's Discard is refused with the message, never racing it."""
    rid, _task, wid, _port = _spawn(env)
    env.ops.abandon_gate = threading.Event()
    try:
        assert env.host.stop_worker(rid, wid)["stopped"] == wid
        assert env.ops.abandon_entered.wait(10)  # the disposal is inside abandon now
        assert env.sched.close_in_flight(rid, wid)
        result = env.host.discard_kept_work(rid, wid)
    finally:
        env.ops.abandon_gate.set()
    assert result == {"refused": f"{wid}'s close or cleanup is still running; try again when it is done"}
    assert env.sched.drain(10)
    assert not env.sched.close_in_flight(rid, wid)
    assert [k.get("force") for _a, k in env.ops.calls_to("abandon")] == [False]  # the disposal's only


@pytest.mark.medium
def test_no_approval_is_filed_for_a_worker_that_isnt_working(env):
    """The filing path checks the worker is still WORKING: one that left it (here moved directly,
    as an exit during the close would) gets no approval, so nothing is left WAITING."""
    rid, _task, wid, _port = _spawn(env)
    ledger.transition(rid, "worker", [wid], expect=WorkerState.WORKING, to=WorkerState.INTERRUPTED,
                      source=TransitionSource.PROCESS, runs_root=env.runs)
    assert env.sched._file_protected_approval(rid, wid, _protected()) is None
    assert _waiting(env, rid) == []


# ---------------------------------------------------------------------------
# Real git: approve merges; kept work is listed and discarded
# ---------------------------------------------------------------------------


def _git(args, cwd):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _commit(tree, rel, text, message):
    path = Path(tree) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(["add", rel], tree)
    _git(["commit", "-m", message], tree)
    return _git(["rev-parse", "HEAD"], tree)


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    if GIT is None:
        pytest.skip("git isn't installed")
    root = tmp_path_factory.mktemp("controls-template") / "repo"
    root.mkdir()
    _git(["init"], root)
    _git(["symbolic-ref", "HEAD", "refs/heads/main"], root)
    _git(["config", "user.email", "test@example.com"], root)
    _git(["config", "user.name", "Test"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('app')\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-m", "initial"], root)
    return root


@pytest.fixture
def git_env(tmp_path, repo_template, make_env, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(tmp_path / "hooks-off"))
    repo = tmp_path / "gitrepo"
    shutil.copytree(repo_template, repo)
    return make_env(config=dataclasses.replace(TEST_CONFIG, verify_command=PASS), ops=WorktreeOps(), repo=repo)


@pytest.mark.medium
@needs_git
def test_approving_a_protected_close_re_drives_it_and_merges(git_env):
    e = git_env
    rid, task, wid, port = _spawn(e, touches=("AGENTS.md",))
    tree = Path(port.spec.worktree_path)
    _commit(tree, "AGENTS.md", "# rules\n", "edit the agent rules")
    assert e.sched.finish(rid, wid) == {"closing": wid}
    assert e.sched.drain(30)
    assert ledger.get_worker(rid, wid, runs_root=e.runs).state == WorkerState.WORKING
    [approval] = _waiting(e, rid)
    assert approval.description == "AGENTS.md"

    result = e.host.approve_protected_close(rid, approval.approval_id)

    assert result == {"approved": approval.approval_id, "worker_id": wid, "close": {"closing": wid}}
    assert e.sched.drain(30)
    assert ledger.get_approval(rid, approval.approval_id, runs_root=e.runs).status == ApprovalStatus.APPROVED
    assert ledger.get_worker(rid, wid, runs_root=e.runs).state == WorkerState.FINISHING
    recorded = ledger.get_task(rid, task, runs_root=e.runs)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "merged"
    assert _git(["rev-parse", "main^2"], e.repo) == recorded.close_intent.tip_sha
    assert (e.repo / "AGENTS.md").read_text(encoding="utf-8") == "# rules\n"
    assert "refused" in e.host.approve_protected_close(rid, approval.approval_id)  # used once


@pytest.mark.medium
@needs_git
def test_an_approval_never_merges_protected_commits_made_after_it_was_shown(git_env):
    """O7 review (B1), real git: the worker (still WORKING) commits another protected file while
    the card waits. Approving re-drives the close bound to the listed tip: nothing merges, and a
    fresh approval lists both files. Approving that one merges."""
    e = git_env
    rid, task, wid, port = _spawn(e, touches=("AGENTS.md", ".github/**"))
    tree = Path(port.spec.worktree_path)
    shown_tip = _commit(tree, "AGENTS.md", "# rules\n", "edit the agent rules")
    e.sched.finish(rid, wid)
    assert e.sched.drain(30)
    [first] = _waiting(e, rid)
    assert first.description == "AGENTS.md"
    assert e.host._protected_approvals[(rid, first.approval_id)]["tip_sha"] == shown_tip
    main_before = _git(["rev-parse", "main"], e.repo)

    _commit(tree, ".github/workflows/ci.yml", "on: push\n", "ci")
    assert e.host.approve_protected_close(rid, first.approval_id)["close"] == {"closing": wid}
    assert e.sched.drain(30)

    assert _git(["rev-parse", "main"], e.repo) == main_before  # nothing the user didn't see merged
    assert ledger.get_worker(rid, wid, runs_root=e.runs).state == WorkerState.WORKING
    [second] = _waiting(e, rid)
    assert second.approval_id != first.approval_id
    assert sorted(second.description.splitlines()) == [".github/workflows/ci.yml", "AGENTS.md"]

    assert e.host.approve_protected_close(rid, second.approval_id)["close"] == {"closing": wid}
    assert e.sched.drain(30)
    assert ledger.get_task(rid, task, runs_root=e.runs).outcome == "merged"
    assert (e.repo / ".github" / "workflows" / "ci.yml").exists()


@pytest.mark.medium
@needs_git
def test_an_approved_close_still_merges_when_the_base_moved_meanwhile(git_env):
    """O7 review (B1): the sync's own merge of the base into exactly the approved tip is covered
    by the approval; only the worker's commits are bound."""
    e = git_env
    rid, task, wid, port = _spawn(e, touches=("AGENTS.md",))
    _commit(Path(port.spec.worktree_path), "AGENTS.md", "# rules\n", "edit the agent rules")
    e.sched.finish(rid, wid)
    assert e.sched.drain(30)
    [approval] = _waiting(e, rid)
    _commit(e.repo, "README.md", "hello again\n", "the base moves on")

    assert e.host.approve_protected_close(rid, approval.approval_id)["close"] == {"closing": wid}
    assert e.sched.drain(30)
    assert ledger.get_task(rid, task, runs_root=e.runs).outcome == "merged"
    assert (e.repo / "AGENTS.md").read_text(encoding="utf-8") == "# rules\n"
    assert (e.repo / "README.md").read_text(encoding="utf-8") == "hello again\n"


@pytest.mark.medium
@needs_git
def test_a_dirty_primary_tree_with_real_git_files_no_approval(git_env):
    e = git_env
    rid, _task, wid, port = _spawn(e)
    _commit(Path(port.spec.worktree_path), "src/feature.py", "x = 1\n", "feature")
    (e.repo / "README.md").write_text("edited by hand\n", encoding="utf-8")  # the user's own edit
    e.sched.finish(rid, wid)
    assert e.sched.drain(30)
    assert ledger.get_worker(rid, wid, runs_root=e.runs).state == WorkerState.WORKING
    assert ledger.list_approvals(rid, runs_root=e.runs) == []
    assert any("waiting on the user" in n.text for n in ledger.list_notifications(rid, runs_root=e.runs))


@pytest.mark.medium
@needs_git
def test_kept_work_is_listed_after_a_stop_and_discarded_with_nothing_else_touched(git_env):
    e = git_env
    run = e.sched.start_run("goal", repo=e.repo)
    rid = run.run_id
    t1 = ledger.open_task(rid, "one", touches=["src/one.py"], runs_root=e.runs)
    t2 = ledger.open_task(rid, "two", touches=["src/two.py"], runs_root=e.runs)
    w1 = e.sched.spawn(rid, [t1.id])["worker_id"]
    w2 = e.sched.spawn(rid, [t2.id])["worker_id"]
    assert e.sched.drain(30)
    p1, p2 = e.workers.port(w1), e.workers.port(w2)
    p1.started()
    p2.started()
    tree1, tree2 = Path(p1.spec.worktree_path), Path(p2.spec.worktree_path)
    _commit(tree1, "src/one.py", "one = 1\n", "one")
    _commit(tree1, "src/one_more.py", "more = 1\n", "one more")
    _commit(tree2, "src/two.py", "two = 2\n", "two")
    main_before = _git(["rev-parse", "main"], e.repo)

    assert e.host.kept_work(rid) == []  # nothing is kept while they work
    assert "refused" in e.host.discard_kept_work(rid, w1)  # a live worker's claim is never touched

    assert e.host.stop_worker(rid, w1)["stopped"] == w1
    assert e.sched.drain(30)
    [kept] = e.host.kept_work(rid)
    assert kept == {
        "worker_id": w1, "name": kept["name"], "state": "stopped", "branch": f"claim/{rid}/{w1}",
        "path": str(tree1), "path_exists": True, "commits": 2,
    }

    assert e.host.discard_kept_work(rid, w1) == {"discarded": w1, "branch": f"claim/{rid}/{w1}"}
    assert not tree1.exists()
    assert _git(["branch", "--list", f"claim/{rid}/{w1}"], e.repo) == ""
    assert any(f"kept work claim/{rid}/{w1} discarded (user)" in t for t in _events(e, rid))
    assert e.host.kept_work(rid) == []
    # Nothing else: the live worker's claim and the base branch are as they were.
    assert tree2.is_dir() and _git(["branch", "--list", f"claim/{rid}/{w2}"], e.repo) != ""
    assert (tree2 / "src" / "two.py").exists()
    assert _git(["rev-parse", "main"], e.repo) == main_before
    assert ledger.get_worker(rid, w2, runs_root=e.runs).state == WorkerState.WORKING
    assert "refused" in e.host.discard_kept_work(rid, w1)  # already gone


@pytest.mark.medium
@needs_git
def test_kept_work_all_lists_claims_across_runs_and_unknown_branches(git_env, monkeypatch):
    """Issue 20: kept work of runs the dashboard no longer shows. Run A ended with a stopped
    worker's commits kept; run B is live with one stopped worker (listed) and one working worker
    (never listed). A `claim/*` branch with no ledger record is listed as unknown and can't be
    discarded; discarding a known one goes through discard_kept_work and its checks."""
    e = git_env
    run_a = e.sched.start_run("goal A", repo=e.repo).run_id
    ta = ledger.open_task(run_a, "a", touches=["src/a.py"], runs_root=e.runs)
    wa = e.sched.spawn(run_a, [ta.id])["worker_id"]
    assert e.sched.drain(30)
    pa = e.workers.port(wa)
    pa.started()
    tree_a = Path(pa.spec.worktree_path)
    _commit(tree_a, "src/a.py", "a = 1\n", "a")
    assert e.host.stop_worker(run_a, wa)["stopped"] == wa
    assert e.sched.drain(30)
    assert "refused" not in e.host.stop_run(run_a)
    assert e.sched.drain(30)
    assert ledger.get_run(run_a, runs_root=e.runs).status != RunStatus.ACTIVE

    run_b = e.sched.start_run("goal B", repo=e.repo).run_id
    t1 = ledger.open_task(run_b, "one", touches=["src/one.py"], runs_root=e.runs)
    t2 = ledger.open_task(run_b, "two", touches=["src/two.py"], runs_root=e.runs)
    live = e.sched.spawn(run_b, [t1.id])["worker_id"]
    kept = e.sched.spawn(run_b, [t2.id])["worker_id"]
    assert e.sched.drain(30)
    for wid in (live, kept):
        e.workers.port(wid).started()
    _commit(Path(e.workers.port(live).spec.worktree_path), "src/one.py", "one = 1\n", "one")
    tree_kept = Path(e.workers.port(kept).spec.worktree_path)
    _commit(tree_kept, "src/two.py", "two = 2\n", "two")
    _commit(tree_kept, "src/two_more.py", "more = 2\n", "two more")
    assert e.host.stop_worker(run_b, kept)["stopped"] == kept
    assert e.sched.drain(30)

    _git(["branch", "claim/run-0099/w-run-0099-1", "main"], e.repo)  # no ledger record
    _git(["branch", "claim/hand-made", "main"], e.repo)  # not a name this engine makes
    main_before = _git(["rev-parse", "main"], e.repo)

    # Review nit N6: one `git worktree list` per call, and a live worker's claim costs no git
    calls = []
    ops = e.sched.ops
    for name in ("worktree_paths", "worktree_path_for", "commits_ahead"):
        real = getattr(ops, name)
        monkeypatch.setattr(ops, name, lambda *a, _n=name, _real=real, **k: calls.append((_n, a)) or _real(*a, **k))
    listed = e.host.kept_work_all(e.repo)
    monkeypatch.undo()
    assert [c[0] for c in calls if c[0] != "commits_ahead"] == ["worktree_paths"]
    assert sorted(c[1][2] for c in calls if c[0] == "commits_ahead") == sorted(
        [f"claim/{run_a}/{wa}", f"claim/{run_b}/{kept}"])
    by_branch = {entry["branch"]: entry for entry in listed}
    assert sorted(by_branch) == sorted([
        f"claim/{run_a}/{wa}", f"claim/{run_b}/{kept}", "claim/run-0099/w-run-0099-1", "claim/hand-made",
    ])
    assert f"claim/{run_b}/{live}" not in by_branch  # a live worker's claim is never listed

    a = by_branch[f"claim/{run_a}/{wa}"]
    assert a == {
        "run_id": run_a, "worker_id": wa, "name": a["name"], "state": "stopped",
        "run_status": ledger.get_run(run_a, runs_root=e.runs).status.value, "branch": f"claim/{run_a}/{wa}",
        "path": str(tree_a), "path_exists": True, "commits": 1, "known": True, "discardable": True,
    }
    b = by_branch[f"claim/{run_b}/{kept}"]
    assert (b["run_id"], b["worker_id"], b["run_status"], b["commits"], b["discardable"]) == (
        run_b, kept, "active", 2, True)
    unknown = by_branch["claim/run-0099/w-run-0099-1"]
    assert (unknown["state"], unknown["known"], unknown["discardable"], unknown["run_id"]) == (
        "unknown", False, False, "run-0099")
    hand = by_branch["claim/hand-made"]
    assert (hand["state"], hand["known"], hand["discardable"], hand["run_id"]) == ("unknown", False, False, None)

    # Discard reuses discard_kept_work: the ended run's claim goes, nothing else does.
    assert e.host.discard_kept_work(run_a, wa) == {"discarded": wa, "branch": f"claim/{run_a}/{wa}"}
    assert not tree_a.exists()
    after = {entry["branch"] for entry in e.host.kept_work_all(e.repo)}
    assert f"claim/{run_a}/{wa}" not in after and f"claim/{run_b}/{kept}" in after
    assert "claim/run-0099/w-run-0099-1" in after
    assert "refused" in e.host.discard_kept_work(run_b, live)  # still working: refused as before
    assert _git(["branch", "--list", f"claim/{run_b}/{live}"], e.repo) != ""
    assert _git(["rev-parse", "main"], e.repo) == main_before


@pytest.mark.medium
def test_kept_work_all_is_empty_when_git_cannot_list_the_branches(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("git fell over")

    monkeypatch.setattr(env.sched.ops, "claim_branches", boom, raising=False)
    assert env.host.kept_work_all(env.repo) == []
