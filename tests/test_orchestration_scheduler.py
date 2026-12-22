"""
#038 O4a step D2: the scheduler core -- start_run, spawn, stop_worker, stop_run, process events,
the Q12 budgets, end_run and shutdown -- driven as a scripted client standing in for the
orchestrator, with fake ports and fake worktree operations. No Qt, no git, no CLI.

Run: python -m pytest tests/test_orchestration_scheduler.py
"""

import dataclasses
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, planner, worktree
from src.orchestration.models import RunStatus, TaskStatus, TransitionSource, WorkerState
from src.orchestration.scheduler import Scheduler, SchedulerError
from ledger_test_helpers import close_task_for_tests
from scheduler_test_helpers import FakePortFactory, FakeWorktreeOps

pytestmark = pytest.mark.medium

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER
POLICY = TransitionSource.POLICY
PROCESS = TransitionSource.PROCESS

ROOT = Path(__file__).resolve().parent.parent


def _make(tmp_path, **config):
    ops = FakeWorktreeOps(tmp_path / "wt")
    ports = FakePortFactory()
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, **config)
    sched = Scheduler(runs_root=tmp_path, config=cfg, port_factory=ports, ops=ops, worktree_root=tmp_path / "wt")
    return SimpleNamespace(sched=sched, ops=ops, ports=ports, root=tmp_path, repo=tmp_path / "repo")


@pytest.fixture
def env(tmp_path):
    e = _make(tmp_path)
    yield e
    e.sched.shutdown()
    e.sched.drain(5)


def _scheduler_env(tmp_path, request, **config):
    """An env with a non-default config, shut down at the end of the test."""
    e = _make(tmp_path, **config)

    def _done():
        e.sched.shutdown()
        e.sched.drain(5)

    request.addfinalizer(_done)
    return e


def _run(env, **kwargs):
    return env.sched.start_run("goal", repo=env.repo, **kwargs)


def _task(env, run, title, *, touches=None, depends_on=None):
    return ledger.open_task(
        run.run_id, title, touches=touches if touches is not None else [f"{title}/**"],
        depends_on=depends_on, runs_root=env.root,
    )


def _worker(env, run, wid):
    return ledger.get_worker(run.run_id, wid, runs_root=env.root)


def _task_rec(env, run, tid):
    return ledger.get_task(run.run_id, tid, runs_root=env.root)


def _spawn(env, run, task_ids, **kwargs):
    result = env.sched.spawn(run.run_id, task_ids, **kwargs)
    assert "worker_id" in result, result
    assert env.sched.drain(5)
    return result["worker_id"]


def _spawn_started(env, run, task_ids, **kwargs):
    wid = _spawn(env, run, task_ids, **kwargs)
    port = env.ports.port(wid)
    port.started()
    assert _worker(env, run, wid).state == WorkerState.WORKING
    return wid, port


def _notices(env, run):
    """Mail the scheduler filed to the orchestrator (from `system`)."""
    return [m for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=env.root) if m.from_ == "system"]


def _notifications(env, run):
    return ledger.list_notifications(run.run_id, runs_root=env.root)


def _transitions(env, run, wid):
    """The status events the ledger wrote for `wid`'s transitions, e.g.
    'worker w-run-0001-1: starting -> working (process)'."""
    prefix = f"worker {wid}: "
    return [e.text for e in ledger.list_events(run.run_id, runs_root=env.root) if e.text.startswith(prefix) and "->" in e.text]


def _backdate(env, run, *, hours):
    """Moves the run's created_at back, so its wall-clock deadline has passed."""
    record = ledger.get_run(run.run_id, runs_root=env.root)
    created = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with ledger._write_txn(env.root) as conn:  # noqa: SLF001 -- test-only
        ledger._update_run_row(conn, run.run_id, dataclasses.replace(record, created_at=created))


def _snapshot(env, run):
    """What a refused spawn must leave untouched."""
    return (
        ledger.get_run(run.run_id, runs_root=env.root),
        ledger.list_tasks(run.run_id, runs_root=env.root),
        ledger.list_workers(run.run_id, runs_root=env.root),
    )


def _into_closing(env, run, wid):
    """Close step 4's compare-and-set, as worktree.close records it (tasks and worker -> CLOSING)."""
    worker = _worker(env, run, wid)
    ledger.transaction(
        run.run_id,
        [
            {"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CLOSING},
            {"kind": "worker", "ids": [wid], "expect": WorkerState.WORKING, "to": WorkerState.CLOSING},
        ],
        source=TOOL, runs_root=env.root,
    )


# ---------------------------------------------------------------------------
# start_run (decision 3)
# ---------------------------------------------------------------------------


def test_start_run_records_the_repo_and_its_current_branch(env):
    run = _run(env)
    assert run.status == RunStatus.ACTIVE
    assert run.repo == str(env.repo) and run.base_branch == "main"
    assert env.ops.calls_to("current_branch") == [((env.repo,), {})]
    assert ledger.get_run(run.run_id, runs_root=env.root).base_branch == "main"


def test_start_run_refuses_a_detached_head(env):
    env.ops.detached = True
    with pytest.raises(SchedulerError, match="detached"):
        _run(env)
    assert ledger.list_runs(runs_root=env.root) == []


# ---------------------------------------------------------------------------
# spawn: the compare-and-set, then provisioning and the start
# ---------------------------------------------------------------------------


def test_spawn_returns_starting_then_provisions_starts_and_works_on_started(env):
    run = _run(env)
    t = _task(env, run, "alpha")
    result = env.sched.spawn(run.run_id, [t.id], brief="mind the tests")
    wid = f"w-{run.run_id}-1"
    assert result == {"worker_id": wid, "state": "starting"}
    assert env.sched.drain(5)

    [(args, kwargs)] = env.ops.calls_to("provision")
    assert args == (run.run_id, wid)
    assert kwargs == {"repo": str(env.repo), "base_branch": "main", "worktree_root": str(env.root / "wt")}
    port = env.ports.port(wid)
    assert port.start_calls == 1 and port.submitted == []
    assert port.spec.engine == "claude" and port.spec.brief == "mind the tests"
    assert [task.id for task in port.spec.tasks] == [t.id]
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.STARTING
    assert worker.worktree_path == str(env.root / "wt" / run.run_id / wid)
    assert _task_rec(env, run, t.id).status == TaskStatus.IN_PROGRESS

    port.started()
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert f"worker {wid}: starting -> working (process)" in _transitions(env, run, wid)
    [brief] = port.submitted
    assert "alpha" in brief and "mind the tests" in brief


def test_spawn_records_a_resolved_worktree_path_for_a_relative_worktree_root(tmp_path, monkeypatch):
    """Fix N4: the worker record's worktree_path is resolved the way worktree.provision resolves
    its target (`(<worktree_root>/<run>/<worker>).resolve()`), so a relative worktree_root records
    the same absolute path the claim is provisioned at."""
    monkeypatch.chdir(tmp_path)
    ops = FakeWorktreeOps(tmp_path / "wt")
    sched = Scheduler(runs_root=tmp_path, port_factory=FakePortFactory(), ops=ops, worktree_root=Path("rel") / "wt")
    (tmp_path / "repo").mkdir()
    env = SimpleNamespace(sched=sched, ops=ops, root=tmp_path, repo=tmp_path / "repo")
    try:
        run = _run(env)
        wid = sched.spawn(run.run_id, [_task(env, run, "t").id])["worker_id"]
        assert sched.drain(5)
        expected = (tmp_path / "rel" / "wt" / run.run_id / wid).resolve()
        recorded = _worker(env, run, wid).worktree_path
        assert Path(recorded).is_absolute() and recorded == str(expected)
        assert recorded == str((Path("rel") / "wt" / run.run_id / wid).resolve())  # provision's own arithmetic
    finally:
        sched.shutdown()
        sched.drain(5)


def test_spawn_engine_defaults_to_the_runs_engine_and_can_be_overridden(env):
    run = _run(env, engine="agy")
    a, b = _task(env, run, "a"), _task(env, run, "b")
    wa = _spawn(env, run, [a.id])
    wb = _spawn(env, run, [b.id], engine="claude")
    assert env.ports.port(wa).spec.engine == "agy"
    assert env.ports.port(wb).spec.engine == "claude"
    assert env.sched.spawn(run.run_id, [_task(env, run, "c").id], engine="gpt")["refused"]


def test_a_refused_spawn_burns_nothing(env):
    run = _run(env)
    t = _task(env, run, "alpha")
    before = _snapshot(env, run)
    for bad in ([], ["TASK-999"], [t.id, t.id]):
        result = env.sched.spawn(run.run_id, bad)
        assert set(result) == {"refused"}, result
    assert env.sched.drain(5)
    assert _snapshot(env, run) == before
    assert env.ops.calls_to("provision") == [] and env.ports.ports == []


def test_a_legacy_or_repo_less_run_cannot_spawn(env):
    bare = ledger.open_run("no repo", runs_root=env.root)
    t = ledger.open_task(bare.run_id, "t", runs_root=env.root)
    result = env.sched.spawn(bare.run_id, [t.id])
    assert "no repo and base branch" in result["refused"] and "#056" in result["refused"]

    run = _run(env)
    t2 = _task(env, run, "t2")
    with ledger._write_txn(env.root) as conn:  # noqa: SLF001 -- test-only: mark it legacy
        ledger._update_run_row(conn, run.run_id, dataclasses.replace(ledger.get_run(run.run_id, runs_root=env.root), legacy=True))
    assert "legacy" in env.sched.spawn(run.run_id, [t2.id])["refused"]
    assert env.sched.drain(5)
    assert env.ops.calls_to("provision") == []


def test_concurrent_spawns_hold_the_concurrency_cap(env):
    run = _run(env)
    tasks = [_task(env, run, f"t{i}") for i in range(8)]
    barrier = threading.Barrier(len(tasks))

    def go(task):
        barrier.wait()
        try:
            return env.sched.spawn(run.run_id, [task.id]).get("worker_id")
        finally:
            ledger.close_connections(env.root)

    with ThreadPoolExecutor(len(tasks)) as pool:
        spawned = [r for r in pool.map(go, tasks) if r]
    assert env.sched.drain(5)
    assert len(spawned) == 3 == ORCHESTRATION_CONFIG.max_workers
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == 3
    assert len(ledger.list_workers(run.run_id, runs_root=env.root)) == 3
    assert sum(t.status == TaskStatus.IN_PROGRESS for t in ledger.list_tasks(run.run_id, runs_root=env.root)) == 3
    assert len(env.ops.calls_to("provision")) == 3 and len(env.ports.ports) == 3


def test_concurrent_spawns_hold_the_spawn_cap(tmp_path, request):
    env = _scheduler_env(tmp_path, request, max_spawns_per_run=2, max_workers=3)
    run = _run(env)
    tasks = [_task(env, run, f"t{i}") for i in range(6)]
    barrier = threading.Barrier(len(tasks))

    def go(task):
        barrier.wait()
        try:
            return env.sched.spawn(run.run_id, [task.id])
        finally:
            ledger.close_connections(env.root)

    with ThreadPoolExecutor(len(tasks)) as pool:
        results = list(pool.map(go, tasks))
    assert env.sched.drain(5)
    assert sum("worker_id" in r for r in results) == 2
    assert all("spawn budget" in r["refused"] for r in results if "refused" in r)
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == 2
    assert len(ledger.list_workers(run.run_id, runs_root=env.root)) == 2


def test_overlapping_touches_are_refused_against_a_live_worker_and_allowed_once_it_is_terminal(env):
    run = _run(env)
    a = _task(env, run, "a", touches=["src/**"])
    b = _task(env, run, "b", touches=["src/app.py"])
    wid, _ = _spawn_started(env, run, [a.id])
    refused = env.sched.spawn(run.run_id, [b.id])
    assert "overlap" in refused["refused"] and wid in refused["refused"]
    assert _task_rec(env, run, b.id).status == TaskStatus.PENDING

    assert env.sched.stop_worker(run.run_id, wid)["stopped"] == wid
    assert "worker_id" in env.sched.spawn(run.run_id, [b.id])


def test_a_task_whose_dependency_failed_is_refused_until_its_retry_is_complete(env):
    run = _run(env)
    a = _task(env, run, "a")
    b = _task(env, run, "b", depends_on=[a.id])
    first, _ = _spawn_started(env, run, [a.id])
    close_task_for_tests(run.run_id, a.id, "gave up", status=TaskStatus.FAILED, runs_root=env.root)
    assert "failed" in env.sched.spawn(run.run_id, [b.id])["refused"]
    # The orchestrator gives up on the worker (its only task already FAILED: nothing to cancel).
    assert env.sched.stop_worker(run.run_id, first) == {"stopped": first, "cancelled": []}

    retry = planner.retry_task(run.run_id, a.id, runs_root=env.root)
    refused = env.sched.spawn(run.run_id, [b.id])["refused"]
    assert retry.id in refused and "pending" in refused

    _spawn_started(env, run, [retry.id])
    close_task_for_tests(run.run_id, retry.id, "merged", runs_root=env.root)
    assert "worker_id" in env.sched.spawn(run.run_id, [b.id])


def test_spawn_is_idempotent_by_request_id(env):
    run = _run(env)
    t = _task(env, run, "t")
    first = env.sched.spawn(run.run_id, [t.id], request_id="req-1")
    assert env.sched.drain(5)
    env.ports.port(first["worker_id"]).started()
    again = env.sched.spawn(run.run_id, [t.id], request_id="req-1")
    assert env.sched.drain(5)
    assert again == {"worker_id": first["worker_id"], "state": "working"}
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == 1
    assert len(env.ops.calls_to("provision")) == 1 and len(env.ports.ports) == 1


def test_concurrent_spawns_with_one_request_id_spawn_and_launch_once(env):
    run = _run(env)
    t = _task(env, run, "t")
    barrier = threading.Barrier(6)

    def go(_):
        barrier.wait()
        try:
            return env.sched.spawn(run.run_id, [t.id], request_id="dup")["worker_id"]
        finally:
            ledger.close_connections(env.root)

    with ThreadPoolExecutor(6) as pool:
        ids = set(pool.map(go, range(6)))
    assert env.sched.drain(5)
    assert ids == {f"w-{run.run_id}-1"}
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == 1
    assert len(env.ops.calls_to("provision")) == 1 and len(env.ports.ports) == 1


# ---------------------------------------------------------------------------
# A failed start: provisioning, start(), or an exit while STARTING
# ---------------------------------------------------------------------------


def _assert_failed_start(env, run, wid, task_ids, reason_part):
    assert _worker(env, run, wid).state == WorkerState.FAILED
    assert f"worker {wid}: starting -> failed (process)" in _transitions(env, run, wid)
    for tid in task_ids:
        task = _task_rec(env, run, tid)
        assert task.status == TaskStatus.PENDING
        assert task.assignee is None and task.worker_id is None and task.claimed_at is None
    [notice] = _notices(env, run)
    assert wid in notice.body and reason_part in notice.body and notice.kind == "notice"


def test_a_provisioning_failure_returns_the_tasks_to_pending_and_fails_the_worker(env):
    run = _run(env)
    a, b = _task(env, run, "a"), _task(env, run, "b")
    env.ops.provision_error = worktree.WorktreeError("base branch 'main' does not exist")
    wid = _spawn(env, run, [a.id, b.id])
    _assert_failed_start(env, run, wid, [a.id, b.id], "base branch 'main' does not exist")
    assert env.ports.ports == []
    assert env.ops.calls_to("abandon") == []  # nothing was provisioned, so nothing to dispose of
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == 1  # the attempt still counts (Q12)


def test_a_start_failure_fails_the_worker_and_disposes_of_its_claim(env):
    run = _run(env)
    t = _task(env, run, "t")
    env.ports.start_errors[f"w-{run.run_id}-1"] = RuntimeError("claude not found")
    wid = _spawn(env, run, [t.id])
    assert env.sched.drain(5)
    _assert_failed_start(env, run, wid, [t.id], "claude not found")
    port = env.ports.port(wid)
    assert port.stopped
    [(args, kwargs)] = env.ops.calls_to("abandon")
    assert args == (run.run_id, wid) and kwargs["force"] is False
    assert kwargs["worktree_root"] == str(env.root / "wt")


def test_an_exit_while_starting_takes_the_failed_start_path(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid = _spawn(env, run, [t.id])
    env.ports.port(wid).exit("exit")
    assert env.sched.drain(5)
    _assert_failed_start(env, run, wid, [t.id], "exited")
    assert len(env.ops.calls_to("abandon")) == 1
    env.ports.port(wid).started(force=True)  # a late on_started changes nothing
    assert _worker(env, run, wid).state == WorkerState.FAILED


# ---------------------------------------------------------------------------
# A stop racing a spawn never starts a worker
# ---------------------------------------------------------------------------


def test_a_stop_between_the_spawn_and_on_started_never_reaches_working(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid = _spawn(env, run, [t.id])
    port = env.ports.port(wid)
    assert port.start_calls == 1

    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"stopped": wid, "cancelled": [t.id]}
    assert port.stopped
    port.started(force=True)  # an on_started already in flight when the stop landed
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert port.submitted == []
    assert _task_rec(env, run, t.id).status == TaskStatus.CANCELLED
    assert not any("-> working" in text for text in _transitions(env, run, wid))
    assert len(env.ops.calls_to("abandon")) == 1


def test_a_stop_during_provisioning_disposes_after_it_and_never_builds_a_port(env):
    run = _run(env)
    t = _task(env, run, "t")
    env.ops.provision_gate = threading.Event()
    result = env.sched.spawn(run.run_id, [t.id])
    wid = result["worker_id"]
    assert env.ops.provision_entered.wait(5)

    assert env.sched.stop_worker(run.run_id, wid)["stopped"] == wid
    assert env.ops.calls_to("abandon") == []  # not while provisioning is still running
    env.ops.provision_gate.set()
    assert env.sched.drain(5)
    assert env.ports.ports == []
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert len(env.ops.calls_to("abandon")) == 1


def test_on_started_losing_to_a_stop_stops_the_port_and_disposes(env):
    """The compare-and-set STARTING -> WORKING loses to a stop recorded behind the scheduler's
    back (as a stop from another process-side path would be): the port is stopped and the claim
    disposed of."""
    run = _run(env)
    t = _task(env, run, "t")
    wid = _spawn(env, run, [t.id])
    ledger.transaction(
        run.run_id,
        [
            {"kind": "worker", "ids": [wid], "expect": WorkerState.STARTING, "to": WorkerState.STOPPED},
            {"kind": "task", "ids": [t.id], "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CANCELLED},
        ],
        source=USER, runs_root=env.root,
    )
    port = env.ports.port(wid)
    port.started()
    assert env.sched.drain(5)
    assert port.stopped and port.submitted == []
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert len(env.ops.calls_to("abandon")) == 1


# ---------------------------------------------------------------------------
# stop_worker
# ---------------------------------------------------------------------------


def test_stop_worker_cancels_the_whole_set_and_stops_the_port(env):
    run = _run(env)
    a, b = _task(env, run, "a"), _task(env, run, "b")
    wid, port = _spawn_started(env, run, [a.id, b.id])
    result = env.sched.stop_worker(run.run_id, wid, reason="wrong approach")
    assert result == {"stopped": wid, "cancelled": [a.id, b.id]}
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert f"worker {wid}: working -> stopped (tool)" in _transitions(env, run, wid)
    for tid in (a.id, b.id):
        task = _task_rec(env, run, tid)
        assert task.status == TaskStatus.CANCELLED and "wrong approach" in task.outcome
    assert port.stopped
    assert len(env.ops.calls_to("abandon")) == 1
    assert env.sched.stop_worker(run.run_id, wid) == {"already": "stopped"}
    assert _notices(env, run) == []  # the orchestrator stopped it itself: no notice


def test_a_user_stop_notices_the_orchestrator(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, _ = _spawn_started(env, run, [t.id])
    env.sched.stop_worker(run.run_id, wid, source=USER)
    [notice] = _notices(env, run)
    assert wid in notice.body and "user" in notice.body


def test_a_claim_with_work_is_kept_and_named(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, _ = _spawn_started(env, run, [t.id])
    env.ops.abandon_error = worktree.WorktreeError("has commits not reachable from the current branch")
    env.sched.stop_worker(run.run_id, wid)
    assert env.sched.drain(5)
    [notice] = _notices(env, run)
    assert f"claim/{run.run_id}/{wid}" in notice.body and "kept" in notice.body


def test_stop_worker_while_closing_is_deferred(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    _into_closing(env, run, wid)
    key = (run.run_id, wid)
    env.sched._closing.add(key)  # noqa: SLF001 -- a close of this scheduler's is in flight
    try:
        assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"deferred": "closing"}
        worker = _worker(env, run, wid)
        assert worker.state == WorkerState.CLOSING and worker.stop_requested
        assert _task_rec(env, run, t.id).status == TaskStatus.CLOSING
        assert env.sched._stop_sources[key] == (USER, "")  # noqa: SLF001 -- D3's input
        assert not port.stopped and env.ops.calls_to("abandon") == []
        assert any("waits for its close" in n.text for n in _notifications(env, run))
    finally:
        env.sched._closing.discard(key)  # noqa: SLF001


def test_stop_worker_while_closing_with_no_close_in_flight_stops_the_port_for_resume(env):
    """Fix S2: a CLOSING record with no close of this scheduler's in flight (the close couldn't be
    recorded, or it predates this process) can't change status, but the stop isn't dropped: the
    port is stopped (no status change, no disposal), stop_requested stays for O4b's resume, and
    the user isn't told it "waits for its close"."""
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    _into_closing(env, run, wid)
    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"deferred": "resume"}
    assert env.sched.drain(5)
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.CLOSING and worker.stop_requested
    assert _task_rec(env, run, t.id).status == TaskStatus.CLOSING
    assert env.sched._stop_sources[(run.run_id, wid)] == (USER, "")  # noqa: SLF001 -- kept for resume
    assert port.stopped and env.ops.calls_to("abandon") == []
    texts = [n.text for n in _notifications(env, run)]
    assert any("left for resume" in x for x in texts) and not any("waits for its close" in x for x in texts)
    # A repeated stop says the same and changes nothing.
    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"deferred": "resume"}
    assert _worker(env, run, wid).state == WorkerState.CLOSING


def test_stop_worker_while_finishing_is_moot_and_the_user_is_told(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    _into_closing(env, run, wid)
    ledger.transaction(
        run.run_id,
        [
            {"kind": "task", "ids": [t.id], "expect": TaskStatus.CLOSING, "to": TaskStatus.COMPLETE},
            {"kind": "worker", "ids": [wid], "expect": WorkerState.CLOSING, "to": WorkerState.FINISHING},
        ],
        source=TOOL, runs_root=env.root,
    )
    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"moot": "merged; finishing"}
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    assert not port.stopped
    assert any("moot" in n.text for n in _notifications(env, run))


def test_stop_worker_of_an_interrupted_worker_disposes_of_its_claim(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    port.exit()
    assert env.sched.stop_worker(run.run_id, wid)["stopped"] == wid
    assert env.sched.drain(5)
    assert f"worker {wid}: interrupted -> stopped (tool)" in _transitions(env, run, wid)
    assert len(env.ops.calls_to("abandon")) == 1


# ---------------------------------------------------------------------------
# stop_run
# ---------------------------------------------------------------------------


def test_stop_run_cancels_pending_tasks_and_stops_every_live_worker(env):
    run = _run(env)
    a, b, c = _task(env, run, "a"), _task(env, run, "b"), _task(env, run, "c")
    pending = _task(env, run, "pending")
    wa, pa = _spawn_started(env, run, [a.id])
    wb = _spawn(env, run, [b.id])  # still STARTING
    wc, pc = _spawn_started(env, run, [c.id])
    _into_closing(env, run, wc)

    result = env.sched.stop_run(run.run_id, reason="changed my mind")
    assert env.sched.drain(5)
    assert result["run"] == "cancelled"
    assert result["cancelled_tasks"] == [pending.id]
    assert result["workers"] == {
        wa: {"stopped": wa, "cancelled": [a.id]},
        wb: {"stopped": wb, "cancelled": [b.id]},
        wc: {"deferred": "resume"},  # CLOSING with no close in flight (fix S2)
    }
    assert ledger.get_run(run.run_id, runs_root=env.root).status == RunStatus.CANCELLED
    assert _task_rec(env, run, pending.id).status == TaskStatus.CANCELLED
    assert _worker(env, run, wa).state == WorkerState.STOPPED
    assert f"worker {wb}: starting -> stopped (user)" in _transitions(env, run, wb)
    assert _worker(env, run, wc).stop_requested
    assert pa.stopped and env.ports.port(wb).stopped
    assert pc.stopped and _worker(env, run, wc).state == WorkerState.CLOSING  # stopped for resume (S2)
    # No spawn can start after it.
    assert "cancelled" in env.sched.spawn(run.run_id, [_task_rec(env, run, pending.id).id])["refused"]


def test_stop_run_as_failed(env):
    run = _run(env)
    result = env.sched.stop_run(run.run_id, failed=True)
    assert result["run"] == "failed"
    assert ledger.get_run(run.run_id, runs_root=env.root).status == RunStatus.FAILED


# ---------------------------------------------------------------------------
# Process events
# ---------------------------------------------------------------------------


def test_process_death_interrupts_with_a_notice_and_no_restart(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    port.exit("timeout")
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    assert f"worker {wid}: working -> interrupted (process)" in _transitions(env, run, wid)
    assert _task_rec(env, run, t.id).status == TaskStatus.IN_PROGRESS  # the set stays claimed
    [notice] = _notices(env, run)
    assert wid in notice.body and "interrupted" in notice.body and "not restarted" in notice.body
    assert env.ports.ports_for(wid) == [port] and port.start_calls == 1  # no new port, no restart
    assert env.ops.calls_to("abandon") == []  # the worktree is kept for a re-brief
    port.model_turn(force=True)  # the dead port's late events are ignored
    assert _worker(env, run, wid).turns == 0


def test_a_process_exit_while_closing_is_recorded_for_the_close_outcome(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    _into_closing(env, run, wid)
    port.exit()
    assert _worker(env, run, wid).state == WorkerState.CLOSING
    assert env.sched._deferred_exits[(run.run_id, wid)] == "exit"  # noqa: SLF001 -- D3's input
    assert _notices(env, run) == []


# ---------------------------------------------------------------------------
# Budgets (plan Q12)
# ---------------------------------------------------------------------------


def test_the_turn_cap_stops_the_worker_and_notifies_once(tmp_path, request):
    env = _scheduler_env(tmp_path, request, worker_max_turns=3)
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    port.model_turn(2)
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.WORKING and _worker(env, run, wid).turns == 2

    port.model_turn()
    port.tool_call(force=True)  # a tool call in the same turn, before the stop lands
    assert env.sched.drain(5)
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.STOPPED and worker.turns == 3
    assert f"worker {wid}: working -> stopped (policy)" in _transitions(env, run, wid)
    assert _task_rec(env, run, t.id).status == TaskStatus.CANCELLED
    assert port.stopped
    [notice] = _notices(env, run)
    assert "turn cap" in notice.body
    attention = [n for n in _notifications(env, run) if n.urgency == "attention"]
    assert len(attention) == 1 and "turn cap" in attention[0].text


def test_a_tool_call_checks_the_turn_cap(tmp_path, request):
    env = _scheduler_env(tmp_path, request, worker_max_turns=5)
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    ledger.update_worker_telemetry(run.run_id, wid, turns=5, runs_root=env.root)  # e.g. carried over
    port.tool_call("Bash")
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED


def test_the_turn_cap_during_closing_is_deferred_like_a_stop(tmp_path, request):
    env = _scheduler_env(tmp_path, request, worker_max_turns=1)
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    _into_closing(env, run, wid)
    port.model_turn()
    assert env.sched.drain(5)
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.CLOSING and worker.stop_requested
    assert env.sched._stop_sources[(run.run_id, wid)][0] == POLICY  # noqa: SLF001


def test_the_token_cap_takes_the_turn_cap_path(tmp_path, request):
    env = _scheduler_env(tmp_path, request, worker_max_tokens=100)
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    port.usage(60)
    assert env.sched.drain(5)
    assert _worker(env, run, wid).tokens == 60 and _worker(env, run, wid).state == WorkerState.WORKING
    port.usage(50)
    assert env.sched.drain(5)
    worker = _worker(env, run, wid)
    assert worker.tokens == 110 and worker.state == WorkerState.STOPPED
    assert "token cap" in _notices(env, run)[0].body


def test_usage_is_recorded_with_no_token_cap(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    port.usage(10_000)
    port.usage(5)
    port.model_turn()
    worker = _worker(env, run, wid)
    assert worker.tokens == 10_005 and worker.turns == 1 and worker.state == WorkerState.WORKING


def test_the_wall_clock_limit_refuses_new_spawns_only_notifies_once_and_extend_lifts_it(env):
    run = _run(env)
    a, b = _task(env, run, "a"), _task(env, run, "b")
    wid, port = _spawn_started(env, run, [a.id])
    _backdate(env, run, hours=2)

    for _ in range(2):
        assert "wall-clock limit" in env.sched.spawn(run.run_id, [b.id])["refused"]
    port.model_turn()
    port.turn_ended("still going")
    assert _worker(env, run, wid).state == WorkerState.WORKING  # running workers continue
    notices = [m for m in _notices(env, run) if "wall-clock" in m.body]
    assert len(notices) == 1
    assert len([n for n in _notifications(env, run) if "wall-clock" in n.text and n.urgency == "attention"]) == 1

    extended = env.sched.extend_run(run.run_id, 3 * 3600)
    assert extended["deadline"] and "refused" not in extended
    assert "worker_id" in env.sched.spawn(run.run_id, [b.id])


def test_a_turn_end_past_the_deadline_sends_the_notice(env):
    run = _run(env)
    t = _task(env, run, "t")
    _, port = _spawn_started(env, run, [t.id])
    _backdate(env, run, hours=2)
    port.turn_ended("done")
    assert len([m for m in _notices(env, run) if "wall-clock" in m.body]) == 1


# ---------------------------------------------------------------------------
# end_run
# ---------------------------------------------------------------------------


def test_end_run_is_refused_while_anything_is_live_and_accepted_after(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, _ = _spawn_started(env, run, [t.id])
    refused = env.sched.end_run(run.run_id)
    assert wid in refused["refused"] and t.id in refused["refused"]
    assert ledger.get_run(run.run_id, runs_root=env.root).status == RunStatus.ACTIVE

    env.sched.stop_worker(run.run_id, wid)
    assert env.sched.end_run(run.run_id, reason="all done") == {"ended": "done"}
    run_now = ledger.get_run(run.run_id, runs_root=env.root)
    assert run_now.status == RunStatus.DONE and run_now.closed_at
    assert "already ended" in env.sched.end_run(run.run_id)["refused"]


def test_end_run_failed(env):
    run = _run(env)
    assert env.sched.end_run(run.run_id, failed=True) == {"ended": "failed"}


def test_a_runs_end_is_a_notification_carrying_its_summary(env):
    """Live check (issue 5): the user learns a run ended, and why, not only the ledger."""
    done, failed, stopped, stop_failed = _run(env), _run(env), _run(env), _run(env)
    env.sched.end_run(done.run_id, reason="All three modules merged.")
    env.sched.end_run(failed.run_id, failed=True)
    env.sched.stop_run(stopped.run_id, reason="changed my mind")
    env.sched.stop_run(stop_failed.run_id, failed=True, reason="the build is broken")
    assert [(n.urgency, n.text) for n in _notifications(env, done)] == [
        ("attention", f"Run {done.run_id} is done: All three modules merged.")]
    assert [(n.urgency, n.text) for n in _notifications(env, failed)] == [("urgent", f"Run {failed.run_id} failed.")]
    assert [(n.urgency, n.text) for n in _notifications(env, stopped)] == [
        ("info", f"Run {stopped.run_id} was stopped: changed my mind")]
    assert [(n.urgency, n.text) for n in _notifications(env, stop_failed)] == [
        ("urgent", f"Run {stop_failed.run_id} failed: the build is broken")]
    # A refused end, and a repeated stop_run (a sweep of an ended run), file nothing more
    assert "refused" in env.sched.end_run(done.run_id)
    env.sched.stop_run(stopped.run_id)
    assert len(_notifications(env, done)) == len(_notifications(env, stopped)) == 1


# ---------------------------------------------------------------------------
# Notices when the orchestrator's mail can't take them (decisions 5 and 6)
# ---------------------------------------------------------------------------


def test_a_refused_notice_becomes_an_event_and_a_user_notify(tmp_path, request, monkeypatch):
    env = _scheduler_env(tmp_path, request)
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", 0)  # the orchestrator's mailbox is full
    port.exit()
    assert _notices(env, run) == []
    assert any("refused" in n.text and wid in n.text for n in _notifications(env, run))
    assert any("notice to the orchestrator refused" in e.text for e in ledger.list_events(run.run_id, runs_root=env.root))


# ---------------------------------------------------------------------------
# Transcripts (decision 11)
# ---------------------------------------------------------------------------


def test_stream_lines_are_appended_to_the_workers_transcript(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid, port = _spawn_started(env, run, [t.id])
    port.stream('{"type": "assistant"}')
    port.stream('{"type": "result"}\n')
    path = env.sched.transcript_path(run.run_id, wid)
    assert path == env.root / "runs" / run.run_id / "transcripts" / f"{wid}.jsonl"
    assert path.read_text(encoding="utf-8").splitlines() == ['{"type": "assistant"}', '{"type": "result"}']
    env.sched.stop_worker(run.run_id, wid)  # closes the file


def test_the_legacy_import_skips_a_run_folder_with_only_transcripts(tmp_path):
    transcripts = tmp_path / "runs" / "run-0007" / "transcripts"
    transcripts.mkdir(parents=True)
    (transcripts / "w-run-0007-1.jsonl").write_text('{"type": "result"}\n', encoding="utf-8")
    assert ledger.list_runs(include_legacy=True, runs_root=tmp_path) == []


# ---------------------------------------------------------------------------
# shutdown
# ---------------------------------------------------------------------------


def test_shutdown_stops_every_port_without_any_status_change(env):
    run = _run(env)
    a, b = _task(env, run, "a"), _task(env, run, "b")
    wa, pa = _spawn_started(env, run, [a.id])
    wb = _spawn(env, run, [b.id])
    pb = env.ports.port(wb)
    before = _snapshot(env, run)

    env.sched.shutdown()
    assert pa.stopped and pb.stopped
    pa.exit(force=True)  # a process exit during shutdown is ignored
    pb.started(force=True)
    assert env.sched.drain(5)
    assert _snapshot(env, run) == before
    assert _worker(env, run, wa).state == WorkerState.WORKING
    assert _worker(env, run, wb).state == WorkerState.STARTING
    assert "shut down" in env.sched.spawn(run.run_id, [_task(env, run, "c").id])["refused"]
    assert "shut down" in env.sched.stop_worker(run.run_id, wa)["refused"]
    env.sched.shutdown()  # idempotent


def test_scheduler_imports_without_qt():
    code = (
        "import sys; import src.orchestration.scheduler; "
        "bad = [m for m in sys.modules if m.startswith('PyQt')]; "
        "assert not bad, bad"
    )
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True, timeout=60)
