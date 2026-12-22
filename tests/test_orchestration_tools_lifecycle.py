"""
#038 O5a step T3: the task store, worker, decision and chore tools -- `plan_add`, `plan_amend`,
`plan_cancel`, `plan_retry`, `spawn_worker`, `stop_worker`, `rebrief`, `approve_result`,
`redirect`, `retry_close`, `notify_user`, `open_chore`, `close_chore`, `end_run`, `finish_task`
(brief decisions 11-13) -- schema v4's `result_approved_at`, and one end-to-end run driven by tool
calls alone through the bridge.

Fakes only (the scheduler with FakePortFactory/FakeWorktreeOps, FastAPI's TestClient, a fake
orchestrator port). No git, no CLI.

Run: python -m pytest tests/test_orchestration_tools_lifecycle.py
"""

import dataclasses
import os
import re
import sqlite3
import sys
import threading

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, worktree
from src.orchestration.models import (
    RUN_TRANSITIONS,
    TASK_TRANSITIONS,
    WORKER_TRANSITIONS,
    RunStatus,
    TaskStatus,
    TransitionSource,
    WorkerState,
)
from src.orchestration.scheduler import APPROVAL_REQUIRED
from scheduler_test_helpers import step4_enter, wait_until
from test_orchestration_tools_mail import FakeOrchestrator
from test_orchestration_tools_transport import _call, _make, _run, _spawn_started, _task

pytestmark = pytest.mark.medium

TOOL = TransitionSource.TOOL


@pytest.fixture
def make_env(tmp_path, request):
    def _factory(**config):
        e = _make(tmp_path, **config)

        def _done():
            e.tools.shutdown()
            e.sched.shutdown()
            e.sched.drain(5)

        request.addfinalizer(_done)
        return e

    return _factory


@pytest.fixture
def env(make_env):
    return make_env(ask_timeout_min_sec=0.05, ask_timeout_sec=0.1)


def _setup(env, *, attach=True):
    """A run, its orchestrator token and (with `attach`) a started fake orchestrator port."""
    run = _run(env)
    orch = env.sched.issue_orchestrator_token(run.run_id)
    port = None
    if attach:
        port = FakeOrchestrator()
        env.sched.attach_orchestrator(run.run_id, port, started=True)
    return run, orch, port


def _result(response):
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _worker(env, run, wid):
    return ledger.get_worker(run.run_id, wid, runs_root=env.root)


def _box(env, run, recipient):
    return ledger.list_mail(run.run_id, recipient, runs_root=env.root)


def _notices(env, run, contains):
    return [m for m in _box(env, run, "orchestrator") if m.kind == "notice" and contains in m.body]


# ---------------------------------------------------------------------------
# The task store (decision 12)
# ---------------------------------------------------------------------------


def test_plan_add_amend_cancel_and_retry(env):
    run, orch, _ = _setup(env, attach=False)
    added = _result(_call(env, orch, "plan_add", {"tasks": [
        {"label": "a", "title": "first", "touches": ["src/a.py"]},
        {"label": "b", "title": "second", "description": "after a", "depends_on": ["a"]},
    ]}))
    a, b = added["added"]["a"], added["added"]["b"]
    assert [t["id"] for t in added["tasks"]] == [a, b]
    assert added["tasks"][1]["depends_on"] == [a] and added["tasks"][1]["status"] == "pending"
    assert "unread" in added
    for bad in (
        [{"label": "x", "title": "outside", "touches": ["../elsewhere/**"]}],  # outside the repo
        [{"label": "x", "title": "loop", "depends_on": ["y"]}, {"label": "y", "title": "loop", "depends_on": ["x"]}],
        [{"label": "x", "title": "dangling", "depends_on": ["TASK-099"]}],
    ):
        assert "refused" in _result(_call(env, orch, "plan_add", {"tasks": bad}))
    assert _call(env, orch, "plan_add", {"tasks": [{"title": "no label"}]}).status_code == 422

    amended = _result(_call(env, orch, "plan_amend", {
        "task_id": b, "note": "use the new API", "depends_on": [], "touches": ["src/b.py"],
    }))
    assert amended["widened"] is False and amended["task"]["depends_on"] == []
    task = ledger.get_task(run.run_id, b, runs_root=env.root)
    assert task.touches == ["src/b.py"] and "use the new API" in task.amendments[-1]
    assert _result(_call(env, orch, "plan_amend", {"task_id": b}))["refused"] == "plan_amend needs a note, depends_on or touches"
    assert "refused" in _result(_call(env, orch, "plan_amend", {"task_id": "TASK-099", "note": "x"}))
    assert "refused" in _result(_call(env, orch, "plan_amend", {"task_id": b, "touches": ["../out"]}))

    assert _result(_call(env, orch, "plan_cancel", {"task_id": b, "reason": "not needed"})).items() >= {"cancelled": b}.items()
    assert ledger.get_task(run.run_id, b, runs_root=env.root).status == TaskStatus.CANCELLED
    assert "refused" in _result(_call(env, orch, "plan_cancel", {"task_id": b, "reason": "again"}))
    retried = _result(_call(env, orch, "plan_retry", {"failed_id": b, "note": "smaller this time"}))
    assert retried["retry_of"] == b and retried["task"]["status"] == "pending"
    assert ledger.get_task(run.run_id, retried["retry"], runs_root=env.root).retry_of == b
    assert "refused" in _result(_call(env, orch, "plan_retry", {"failed_id": a}))  # pending, not failed

    # plan_cancel is refused on an in-progress task (Q11), with the pointer to stop_worker.
    wid, _ = _spawn_started(env, run, "live")
    live_task = _worker(env, run, wid).task_ids[0]
    refused = _result(_call(env, orch, "plan_cancel", {"task_id": live_task, "reason": "x"}))["refused"]
    assert "stop_worker" in refused


def test_plan_amend_widens_an_in_progress_tasks_scope_and_mails_its_worker(env):
    run, orch, _ = _setup(env, attach=False)
    wid, wport = _spawn_started(env, run, "a")
    other, _ = _spawn_started(env, run, "b")
    tid = _worker(env, run, wid).task_ids[0]
    submitted = len(wport.submitted)
    amendments = len(ledger.get_task(run.run_id, tid, runs_root=env.root).amendments)

    widened = _result(_call(env, orch, "plan_amend", {"task_id": tid, "touches": ["docs/**"], "note": "docs too"}))
    assert widened["widened"] is True and "docs/**" in widened["task"]["touches"]
    task = ledger.get_task(run.run_id, tid, runs_root=env.root)
    assert "docs/**" in task.touches and "docs too" in task.amendments[-1]
    # Fix step F (S2): the widen and its note are one write -- one dated amendment, one mail.
    assert len(task.amendments) == amendments + 1 and "scope widened" in task.amendments[-1]
    [mail] = _box(env, run, wid)
    assert mail.from_ == "orchestrator" and mail.delivered_at is None
    assert "docs/**" in mail.body and "docs too" in mail.body
    assert len(wport.submitted) == submitted  # mailed, not delivered: no turn now

    # depends_on stays pending-only, and a widening that overlaps another live worker is refused.
    assert "refused" in _result(_call(env, orch, "plan_amend", {"task_id": tid, "touches": ["x/**"], "depends_on": []}))
    assert "refused" in _result(_call(env, orch, "plan_amend", {"task_id": tid, "touches": ["b/**"]}))
    assert "b/**" not in ledger.get_task(run.run_id, tid, runs_root=env.root).touches


# ---------------------------------------------------------------------------
# Workers: spawn_worker, stop_worker, rebrief (decision 11)
# ---------------------------------------------------------------------------


def test_spawn_worker_and_a_replay_that_starts_nothing(env):
    run, orch, _ = _setup(env, attach=False)
    tid = _task(env, run, "a").id
    first = _result(_call(env, orch, "spawn_worker", {"task_ids": [tid], "brief": "go", "engine": "agy"}, request_id="s1"))
    assert first["state"] == "starting" and "unread" in first
    wid = first["worker_id"]
    assert env.sched.drain(5)
    port = env.ports.port(wid)
    assert port.spec.engine == "agy"
    port.started()
    again = _result(_call(env, orch, "spawn_worker", {"task_ids": [tid]}, request_id="s1"))
    assert again.items() >= {"worker_id": wid, "state": "working", "replayed": True}.items()
    assert env.sched.drain(5) and len(env.ports.ports) == 1
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == 1
    # Refusals: a task already taken, an unknown one.
    assert "refused" in _result(_call(env, orch, "spawn_worker", {"task_ids": [tid]}))
    assert "refused" in _result(_call(env, orch, "spawn_worker", {"task_ids": ["TASK-099"]}))


def test_stop_worker_cancels_the_whole_set(env):
    run, orch, _ = _setup(env, attach=False)
    tids = [_task(env, run, "a").id, _task(env, run, "b").id]
    wid = _result(_call(env, orch, "spawn_worker", {"task_ids": tids}))["worker_id"]
    assert env.sched.drain(5)
    port = env.ports.port(wid)
    port.started()
    stopped = _result(_call(env, orch, "stop_worker", {"worker_id": wid, "reason": "wrong approach"}))
    assert stopped["stopped"] == wid and stopped["cancelled"] == tids
    assert all(ledger.get_task(run.run_id, t, runs_root=env.root).status == TaskStatus.CANCELLED for t in tids)
    assert _worker(env, run, wid).state == WorkerState.STOPPED and port.stopped
    assert _result(_call(env, orch, "stop_worker", {"worker_id": wid, "reason": "again"})).items() >= {"already": "stopped"}.items()
    assert "refused" in _result(_call(env, orch, "stop_worker", {"worker_id": "w-run-0001-9", "reason": "x"}))


def test_rebrief_restarts_an_interrupted_worker_and_the_approval_survives(env):
    run, orch, _ = _setup(env, attach=False)
    wid, port = _spawn_started(env, run)
    assert "refused" in _result(_call(env, orch, "rebrief", {"worker_id": wid}))  # working, not interrupted
    assert "approved" in _result(_call(env, orch, "approve_result", {"worker_id": wid}))
    port.exit()
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    result = _result(_call(env, orch, "rebrief", {"worker_id": wid, "note": "pick up where you left off"}))
    assert result["rebriefed"] == wid
    assert env.sched.drain(5)
    new_port = env.ports.ports_for(wid)[-1]
    assert new_port is not port and "pick up where you left off" in new_port.spec.note
    assert _worker(env, run, wid).result_approved_at is not None  # a re-brief keeps the approval
    new_port.started()
    assert _result(_call(env, new_port.spec.agent_token, "finish_task")).items() >= {"closing": wid}.items()


# ---------------------------------------------------------------------------
# Decisions: approve_result, finish_task, redirect, retry_close (decision 11)
# ---------------------------------------------------------------------------


def test_finish_task_refused_before_approval_allowed_after_and_still_after_conflicts(env):
    run, orch, _ = _setup(env)
    wid, wport = _spawn_started(env, run)
    token = wport.spec.agent_token
    assert _result(_call(env, token, "finish_task"))["refused"] == APPROVAL_REQUIRED
    assert env.ops.calls_to("close") == []

    submitted = len(wport.submitted)
    approved = _result(_call(env, orch, "approve_result", {"worker_id": wid, "note": "nice work"}))
    assert approved["approved"] == wid and approved["delivered"] is True
    mail = next(m for m in _box(env, run, wid) if m.id == approved["mailed"])
    assert mail.from_ == "orchestrator" and "finish_task" in mail.body and "nice work" in mail.body
    assert len(wport.submitted) == submitted + 1  # a turn for it
    assert _worker(env, run, wid).result_approved_at is not None
    assert _result(_call(env, orch, "list_workers"))["workers"][0]["approved"] is True
    again = _result(_call(env, orch, "approve_result", {"worker_id": wid}))
    assert again["already"] == "approved" and len(_box(env, run, wid)) == 1

    env.ops.close_results = [worktree.CloseResult("conflicts", files=["src/a.py"], message="conflict in src/a.py")]
    assert _result(_call(env, token, "finish_task")).items() >= {"closing": wid}.items()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert _worker(env, run, wid).result_approved_at is not None  # a sent-back close keeps it
    env.ops.close_results = [worktree.CloseResult("merged", merge_sha="f" * 40)]
    assert _result(_call(env, token, "finish_task")).items() >= {"closing": wid}.items()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    assert [kwargs["allow_protected"] for _, kwargs in env.ops.calls_to("close")] == [False, False]


def test_approve_result_needs_a_working_worker(env):
    run, orch, _ = _setup(env, attach=False)
    tid = _task(env, run, "starting").id
    starting = env.sched.spawn(run.run_id, [tid])["worker_id"]
    assert env.sched.drain(5)
    assert "not working" in _result(_call(env, orch, "approve_result", {"worker_id": starting}))["refused"]
    wid, port = _spawn_started(env, run, "b")
    port.exit()
    assert "interrupted, not working" in _result(_call(env, orch, "approve_result", {"worker_id": wid}))["refused"]
    assert "refused" in _result(_call(env, orch, "approve_result", {"worker_id": "w-run-0001-9"}))
    assert _worker(env, run, wid).result_approved_at is None
    # A worker token can't approve (itself or anyone).
    other, other_port = _spawn_started(env, run, "c")
    assert _call(env, other_port.spec.agent_token, "approve_result", {"worker_id": other}).status_code == 403


def test_redirect_clears_the_approval_urgent_or_not(env):
    run, orch, _ = _setup(env)
    wid, wport = _spawn_started(env, run)
    _call(env, orch, "approve_result", {"worker_id": wid})
    result = _result(_call(env, orch, "redirect", {"worker_id": wid, "text": "also handle the edge case"}))
    assert result["delivered"] is True and "redirected" not in result
    assert _worker(env, run, wid).result_approved_at is None
    assert _result(_call(env, wport.spec.agent_token, "finish_task"))["refused"] == APPROVAL_REQUIRED

    _call(env, orch, "approve_result", {"worker_id": wid})
    result = _result(_call(env, orch, "redirect", {"worker_id": wid, "text": "stop, do X instead", "urgent": True}))
    assert result["redirected"] == "restarted"
    assert _worker(env, run, wid).result_approved_at is None
    assert _result(_call(env, orch, "list_workers"))["workers"][0]["approved"] is False
    assert "refused" in _result(_call(env, orch, "redirect", {"worker_id": "w-run-0001-9", "text": "x"}))


def test_retry_close_redrives_an_awaiting_close_and_recovers_one_left_closing(env):
    run, orch, _ = _setup(env)
    # Meaning 1: a close that returned awaiting_user, re-driven once the user has dealt with it.
    wid, wport = _spawn_started(env, run)
    _call(env, orch, "approve_result", {"worker_id": wid})
    env.ops.close_results = [worktree.CloseResult("awaiting_user", files=[".github/ci.yml"], message="protected path")]
    _call(env, wport.spec.agent_token, "finish_task")
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert _notices(env, run, "Re-drive it with retry_close")
    env.ops.close_results = [worktree.CloseResult("merged", merge_sha="f" * 40)]
    assert _result(_call(env, orch, "retry_close", {"worker_id": wid})).items() >= {"closing": wid}.items()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    [(_, kwargs)] = env.ops.calls_to("retry_close")
    assert kwargs["allow_protected"] is False  # never from a tool (Q10)
    assert _call(env, orch, "retry_close", {"worker_id": wid, "allow_protected": True}).status_code == 422

    # Meaning 2: a worker left CLOSING with no close in flight is recovered from the ledger.
    stuck, _ = _spawn_started(env, run, "b")
    _call(env, orch, "approve_result", {"worker_id": stuck})
    assert step4_enter(run.run_id, stuck, env.root) is None  # CLOSING, and no close of ours runs
    assert _result(_call(env, orch, "retry_close", {"worker_id": stuck})).items() >= {"recovering": stuck}.items()
    assert env.sched.drain(5)
    assert _notices(env, run, f"retry_close's recovery of worker {stuck}")
    assert _worker(env, run, stuck).state != WorkerState.CLOSING
    assert _worker(env, run, stuck).result_approved_at is not None  # the recovery keeps the approval


# ---------------------------------------------------------------------------
# notify_user and end_run
# ---------------------------------------------------------------------------


def test_notify_user_and_end_run(env):
    run, orch, _ = _setup(env, attach=False)
    notified = _result(_call(env, orch, "notify_user", {"text": "please look at the tree", "urgency": "attention"}))
    [record] = [n for n in ledger.list_notifications(run.run_id, runs_root=env.root) if n.id == notified["notified"]]
    assert (record.text, record.urgency) == ("please look at the tree", "attention")
    assert _result(_call(env, orch, "notify_user", {"text": "fyi"}))["urgency"] == "info"
    assert _call(env, orch, "notify_user", {"text": "x", "urgency": "loud"}).status_code == 422

    wid, _ = _spawn_started(env, run)
    assert "refused" in _result(_call(env, orch, "end_run", {}))
    env.sched.stop_worker(run.run_id, wid, reason="done")
    assert _result(_call(env, orch, "end_run", {"reason": "all done"})).items() >= {"ended": "done"}.items()
    other, other_orch, _ = _setup(env, attach=False)
    assert _result(_call(env, other_orch, "end_run", {"failed": True, "reason": "gave up"}))["ended"] == "failed"
    assert ledger.get_run(other.run_id, runs_root=env.root).status == RunStatus.FAILED


# ---------------------------------------------------------------------------
# Chores (decision 13)
# ---------------------------------------------------------------------------


def test_open_chore_returns_the_chore_or_pending_with_a_notice_later(make_env):
    env = make_env(open_chore_wait_sec=0.2)
    run, orch, _ = _setup(env)
    opened = _result(_call(env, orch, "open_chore", {"purpose": "bump the version"}))
    assert opened["chore_id"] == "c1" and opened["branch"] == f"chore/{run.run_id}/c1"
    [(_, kwargs)] = env.ops.calls_to("open_chore")
    assert kwargs["purpose"] == "bump the version" and kwargs["base_branch"] == "main"
    assert kwargs["worktree_root"] == str(env.root / "wt")

    env.ops.open_chore_gate = threading.Event()
    pending = _result(_call(env, orch, "open_chore", {"purpose": "slow"}))
    assert pending["pending"] is True
    env.ops.open_chore_gate.set()
    assert env.sched.drain(5)
    [notice] = _notices(env, run, "Chore c2 is open (slow)")
    assert f"chore/{run.run_id}/c2" in notice.body

    env.ops.open_chore_gate = None
    env.ops.open_chore_error = worktree.WorktreeError("the base branch moved")
    assert "the base branch moved" in _result(_call(env, orch, "open_chore", {"purpose": "x"}))["refused"]


def test_close_chore_is_asynchronous_refuses_a_double_close_and_notices_its_outcome(env):
    run, orch, _ = _setup(env)
    env.ops.close_chore_gate = threading.Event()
    env.ops.chore_results = [worktree.CloseResult("merged", merge_sha="c" * 40)]
    assert _result(_call(env, orch, "close_chore", {"chore_id": "c1"})).items() >= {"closing": "c1"}.items()
    assert env.ops.close_chore_entered.wait(5)
    assert _result(_call(env, orch, "close_chore", {"chore_id": "c1"}))["refused"] == "already closing"
    env.ops.close_chore_gate.set()
    assert env.sched.drain(5)
    assert _notices(env, run, f"Chore c1's close: merged into the base branch as {'c' * 40}")
    assert [kwargs["allow_protected"] for _, kwargs in env.ops.calls_to("close_chore")] == [False]

    # awaiting_user: a notice for the orchestrator and an attention notify for the user; calling
    # it again is its retry.
    env.ops.close_chore_gate = None
    env.ops.chore_results = [
        worktree.CloseResult("awaiting_user", files=["CLAUDE.md"], message="protected path: CLAUDE.md"),
        worktree.CloseResult("verify_failed", message="1 failed"),
    ]
    _call(env, orch, "close_chore", {"chore_id": "c1"})
    assert env.sched.drain(5)
    assert _notices(env, run, "Chore c1's close is awaiting_user (CLAUDE.md)")
    notes = ledger.list_notifications(run.run_id, runs_root=env.root)
    assert any(n.urgency == "attention" and "Chore c1" in n.text for n in notes)
    _call(env, orch, "close_chore", {"chore_id": "c1"})
    assert env.sched.drain(5)
    assert _notices(env, run, "Chore c1's close ended as verify_failed: 1 failed")
    assert "refused" in _result(_call(env, orch, "close_chore", {"chore_id": "w-1"}))  # not a chore id


def test_shutdown_waits_for_a_chore_close_in_flight(env):
    run, orch, _ = _setup(env)
    env.ops.close_chore_gate = threading.Event()
    _call(env, orch, "close_chore", {"chore_id": "c1"})
    assert env.ops.close_chore_entered.wait(5)
    threading.Timer(0.1, env.ops.close_chore_gate.set).start()
    env.sched.shutdown()
    assert env.ops.close_chore_gate.is_set() and env.sched._chore_jobs == set()


# ---------------------------------------------------------------------------
# Schema v4: result_approved_at
# ---------------------------------------------------------------------------


def test_result_approved_at_is_lifecycle_only_its_two_writers_touch_it(env):
    run, orch, _ = _setup(env, attach=False)
    wid, port = _spawn_started(env, run)
    with pytest.raises(ledger.LedgerError, match="result_approved_at"):
        ledger.transaction(run.run_id, [{"kind": "worker", "ids": [wid], "fields": {"result_approved_at": "now"}}],
                           source=TOOL, runs_root=env.root)
    with pytest.raises(ledger.LedgerError):
        ledger.update_worker_telemetry(run.run_id, wid, result_approved_at="now", runs_root=env.root)
    record = _worker(env, run, wid)
    with pytest.raises(ledger.LedgerError, match="result_approved_at"):
        ledger.upsert_worker(run.run_id, dataclasses.replace(record, result_approved_at="now"), runs_root=env.root)
    approved, mail = ledger.approve_result_checked(run.run_id, wid, mail_body="ok", runs_root=env.root)
    assert approved.result_approved_at and mail.to == wid
    # Every state move leaves it: WORKING -> INTERRUPTED keeps it.
    port.exit()
    assert _worker(env, run, wid).result_approved_at == approved.result_approved_at
    ledger.file_redirect(run.run_id, wid, "new direction", runs_root=env.root)
    assert _worker(env, run, wid).result_approved_at is None


def test_a_v3_database_migrates_to_v4(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        for statement in ledger._SCHEMA_STATEMENTS:  # noqa: SLF001 -- building an old database
            conn.execute(statement)
        for version in (2, 3):
            for statement in ledger._MIGRATIONS[version]:  # noqa: SLF001
                conn.execute(statement)
        conn.execute(
            "INSERT INTO runs (run_id, goal, engine, status, created_at, base_branch, spawn_count, legacy, repo, "
            "wall_clock_extra_sec) VALUES ('run-0001', 'from O4b', 'claude', 'active', "
            "'2026-09-26T00:00:00+00:00', 'main', 1, 0, 'C:/repo', 0.0)"
        )
        conn.execute(
            "INSERT INTO workers (run_id, worker_id, name, role, task_ids, state, stop_requested, current_query, "
            "tokens, token_percent, turns, brief) VALUES ('run-0001', 'w-run-0001-1', 'w', 'author', "
            "'[\"TASK-001\"]', 'working', 0, '', 0, 0.0, 3, 'the brief')"
        )
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
    finally:
        conn.close()

    worker = ledger.get_worker("run-0001", "w-run-0001-1", runs_root=tmp_path)
    assert worker.result_approved_at is None and worker.brief == "the brief" and worker.turns == 3
    ledger.close_connections(tmp_path)
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == ledger._SCHEMA_VERSION == 7  # #038 O6 R2: v5; #062 H0: v6; #063 MM11: v7
        assert "result_approved_at" in {r[1] for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
    finally:
        conn.close()
    approved, _ = ledger.approve_result_checked("run-0001", "w-run-0001-1", mail_body="ok", runs_root=tmp_path)
    assert ledger.get_worker("run-0001", "w-run-0001-1", runs_root=tmp_path).result_approved_at == approved.result_approved_at
    ledger.close_connections(tmp_path)


# ---------------------------------------------------------------------------
# End to end: a run driven by tool calls alone, through the bridge
# ---------------------------------------------------------------------------

_TRANSITION_EVENT = re.compile(r"^(task|worker|run) (\S+): (\w+) -> (\w+) \((\w+)\)$")


def test_end_to_end_a_run_driven_by_tool_calls_alone(env):
    """plan_add -> spawn_worker -> the worker's ask_orchestrator answered by answer -> report_done
    -> approve_result -> finish_task -> merged -> finalize -> end_run. The test plays only the
    processes (the ports' events) and the fakes' scripted merge; every change of state comes
    from a tool call through TestClient (the ask on the service's executor, as the bridge runs
    it). Every status change's source is `tool` or `process`, and every edge is in the §2
    tables."""
    run, orch, oport = _setup(env)

    added = _result(_call(env, orch, "plan_add", {"tasks": [{"label": "fix", "title": "fix the bug", "touches": ["src/**"]}]}))
    tid = added["added"]["fix"]
    spawned = _result(_call(env, orch, "spawn_worker", {"task_ids": [tid], "brief": "fix it"}))
    wid = spawned["worker_id"]
    assert env.sched.drain(5)
    wport = env.ports.port(wid)
    wport.started()  # process: the session started
    token = wport.spec.agent_token

    wport.busy = True  # the worker's turn, inside its ask
    future, _ = env.tools.start_call(token, "ask_orchestrator", {"question": "which module?", "timeout_sec": 10}, None)
    question = wait_until(lambda: [m for m in _box(env, run, "orchestrator") if m.kind == "question"])[0]
    answered = _result(_call(env, orch, "answer", {"question_id": question.id, "text": "src/core.py"}))
    asked = future.result(5)
    assert asked["status"] == "answered" and asked["answer"] == "src/core.py"

    reported = _result(_call(env, token, "report_done", {"summary": "fixed in src/core.py; tests pass"}))
    wport.busy = False
    wport.turn_ended()
    assert _result(_call(env, orch, "approve_result", {"worker_id": wid}))["approved"] == wid

    env.ops.close_results = [worktree.CloseResult("merged", merge_sha="e" * 40)]
    assert _result(_call(env, token, "finish_task")).items() >= {"closing": wid}.items()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    assert "merged into the base branch as " + "e" * 40 in wport.submitted[-1]
    wport.turn_ended()  # the outcome turn ends: finalized
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert _result(_call(env, orch, "end_run", {"reason": "the bug is fixed"}))["ended"] == "done"

    # The ledger at the end.
    assert ledger.get_run(run.run_id, runs_root=env.root).status == RunStatus.DONE
    task = ledger.get_task(run.run_id, tid, runs_root=env.root)
    assert (task.status, task.outcome, task.assignee) == (TaskStatus.COMPLETE, "merged", wid)
    worker = _worker(env, run, wid)
    assert worker.result_approved_at is not None and worker.brief == "fix it"
    to_orchestrator = {m.id: m for m in _box(env, run, "orchestrator")}
    assert to_orchestrator[question.id].read_at is not None
    assert to_orchestrator[reported["mailed"]].kind == "report"
    assert any(m.kind == "notice" and f"Worker {wid} is closed" in m.body for m in to_orchestrator.values())
    reply = next(m for m in _box(env, run, wid) if m.id == answered["reply_id"])
    assert reply.in_reply_to == question.id and reply.read_at is not None
    assert env.sched.tokens.resolve(token) is None  # the finished session's token is gone
    assert len(oport.submitted) >= 2  # the question and the report were turns for it

    tables = {
        "task": (TASK_TRANSITIONS, TaskStatus), "worker": (WORKER_TRANSITIONS, WorkerState),
        "run": (RUN_TRANSITIONS, RunStatus),
    }
    edges = set()
    for event in ledger.list_events(run.run_id, runs_root=env.root):
        found = _TRANSITION_EVENT.match(event.text)
        if not found:
            continue
        kind, _ident, frm, to, source = found.groups()
        assert source in ("tool", "process"), event.text
        table, enum = tables[kind]
        edge = (None if frm == "None" else enum(frm), enum(to))
        assert edge in table and TransitionSource(source) in table[edge], event.text
        edges.add((kind, frm, to, source))
    assert edges == {
        ("worker", "None", "starting", "tool"),
        ("task", "pending", "in_progress", "tool"),
        ("worker", "starting", "working", "process"),
        ("task", "in_progress", "closing", "tool"),
        ("worker", "working", "closing", "tool"),
        ("task", "closing", "complete", "tool"),
        ("worker", "closing", "finishing", "tool"),
        ("worker", "finishing", "closed", "tool"),
        ("run", "active", "done", "tool"),
    }


# ---------------------------------------------------------------------------
# Fix step F (the O5a review): end_run and chores in flight (B1), a notice to an ended run (B1),
# close_chore on a run that isn't active (S1), plan_amend's widen and note as one write (S2)
# ---------------------------------------------------------------------------


def _notifications(env, run, contains):
    return [n for n in ledger.list_notifications(run.run_id, runs_root=env.root) if contains in n.text]


def test_end_run_is_refused_while_a_chore_close_is_in_flight(env):
    run, orch, _ = _setup(env)
    env.ops.close_chore_gate = threading.Event()
    env.ops.chore_results = [worktree.CloseResult("verify_failed", message="3 tests failed")]
    _call(env, orch, "close_chore", {"chore_id": "c1"})
    assert env.ops.close_chore_entered.wait(5)
    refused = _result(_call(env, orch, "end_run", {}))["refused"]
    assert "c1 (closing)" in refused
    assert ledger.get_run(run.run_id, runs_root=env.root).status == RunStatus.ACTIVE
    env.ops.close_chore_gate.set()
    assert env.sched.drain(5)
    assert _notices(env, run, "Chore c1's close ended as verify_failed: 3 tests failed")
    assert _result(_call(env, orch, "end_run", {}))["ended"] == "done"


def test_end_run_is_refused_while_an_open_chore_is_pending(make_env):
    env = make_env(open_chore_wait_sec=0.1)
    run, orch, _ = _setup(env)
    env.ops.open_chore_gate = threading.Event()
    assert _result(_call(env, orch, "open_chore", {"purpose": "slow"}))["pending"] is True
    assert "open_chore ('slow') pending" in _result(_call(env, orch, "end_run", {}))["refused"]
    env.ops.open_chore_gate.set()
    assert env.sched.drain(5)
    assert _notices(env, run, "Chore c1 is open (slow)")
    assert _result(_call(env, orch, "end_run", {}))["ended"] == "done"


def test_no_chore_starts_while_an_end_run_is_committing(env):
    run, orch, _ = _setup(env)
    env.sched._ending.add(run.run_id)  # noqa: SLF001 -- end_run between its check and its commit
    try:
        assert "is ending" in _result(_call(env, orch, "close_chore", {"chore_id": "c1"}))["refused"]
        assert "is ending" in _result(_call(env, orch, "open_chore", {"purpose": "x"}))["refused"]
    finally:
        env.sched._ending.discard(run.run_id)  # noqa: SLF001
    assert env.ops.calls_to("close_chore") == [] and env.ops.calls_to("open_chore") == []
    assert env.sched._closing_chores == set() and env.sched._chore_jobs == set()  # noqa: SLF001


@pytest.mark.parametrize("outcome", ["verify_failed", "awaiting_user"])
def test_a_chore_outcome_after_the_user_stopped_the_run_reaches_the_user_once(env, outcome):
    run, orch, _ = _setup(env)
    env.ops.close_chore_gate = threading.Event()
    env.ops.chore_results = [worktree.CloseResult(outcome, files=["CLAUDE.md"], message="3 tests failed")]
    _call(env, orch, "close_chore", {"chore_id": "c1"})
    assert env.ops.close_chore_entered.wait(5)
    env.sched.stop_run(run.run_id, reason="user cancelled")
    env.ops.close_chore_gate.set()
    assert env.sched.drain(5)
    assert not _notices(env, run, "Chore c1")  # an ended run's mailbox takes nothing
    [note] = _notifications(env, run, "Chore c1")
    assert note.urgency == "attention" and "3 tests failed" in note.text and "run has ended" in note.text


def test_a_late_open_chore_after_the_user_stopped_the_run_reaches_the_user(make_env):
    env = make_env(open_chore_wait_sec=0.1)
    run, orch, _ = _setup(env)
    env.ops.open_chore_gate = threading.Event()
    assert _result(_call(env, orch, "open_chore", {"purpose": "slow"}))["pending"] is True
    env.sched.stop_run(run.run_id, reason="user cancelled")
    env.ops.open_chore_gate.set()
    assert env.sched.drain(5)
    [note] = _notifications(env, run, "Chore c1 is open (slow)")
    assert note.urgency == "attention"


def test_a_notice_to_an_ended_run_goes_to_the_user_unless_it_restates_the_users_own_stop(env):
    run, orch, _ = _setup(env, attach=False)
    wid, _ = _spawn_started(env, run)
    env.sched.stop_run(run.run_id, reason="user cancelled")
    assert env.sched.drain(5)
    assert not _notifications(env, run, f"Worker {wid} was stopped")  # the user's own stop
    env.sched._notice(run.run_id, "a close outcome")  # noqa: SLF001
    env.sched._notice(run.run_id, "for the orchestrator only", if_ended=None)  # noqa: SLF001
    [note] = _notifications(env, run, "a close outcome")
    assert note.urgency == "attention"
    assert not _notifications(env, run, "for the orchestrator only")


def test_close_chore_is_refused_on_a_run_that_is_not_active_and_the_token_survives(env):
    run, orch, _ = _setup(env)
    env.sched.stop_run(run.run_id, reason="user cancelled")
    refused = _result(_call(env, orch, "close_chore", {"chore_id": "c1"}))["refused"]
    assert "cancelled" in refused
    assert env.ops.calls_to("close_chore") == [] and env.sched._closing_chores == set()  # noqa: SLF001
    assert env.sched.tokens.resolve(orch) is not None  # O6 owns the orchestrator session's end


def test_plan_amend_widen_and_note_is_all_or_nothing(env, monkeypatch):
    run, orch, _ = _setup(env, attach=False)
    wid, _ = _spawn_started(env, run, "a")
    tid = _worker(env, run, wid).task_ids[0]
    before = ledger.get_task(run.run_id, tid, runs_root=env.root)
    unread = len(ledger.list_unread(run.run_id, wid, runs_root=env.root))
    args = {"task_id": tid, "touches": ["a/**", "b/**"], "note": "also b"}

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", unread)  # no room for its mail
    assert "refused" in _result(_call(env, orch, "plan_amend", args, request_id="w1"))
    after = ledger.get_task(run.run_id, tid, runs_root=env.root)
    assert (after.touches, after.amendments) == (before.touches, before.amendments)
    assert len(ledger.list_unread(run.run_id, wid, runs_root=env.root)) == unread
    assert ledger.lookup_request(run.run_id, "orchestrator:w1", runs_root=env.root) is None

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", unread + 1)  # room for exactly one
    done = _result(_call(env, orch, "plan_amend", args, request_id="w1"))
    assert "refused" not in done and done["widened"] is True
    replay = _result(_call(env, orch, "plan_amend", args, request_id="w1"))
    assert replay["replayed"] is True and replay["task"]["touches"] == ["a/**", "b/**"]
    after = ledger.get_task(run.run_id, tid, runs_root=env.root)
    assert after.touches == ["a/**", "b/**"] and len(after.amendments) == len(before.amendments) + 1
    assert len(ledger.list_unread(run.run_id, wid, runs_root=env.root)) == unread + 1
