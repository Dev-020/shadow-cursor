"""
#038 O4b step R1: the groundwork resume builds on (brief internal notes, decisions
1, 2, 11 and 12) -- schema v3 (the worker's brief, a deferred stop's source and reason, the process
identity) and its migration from a v2 database; the scheduler writing and reading them, its
in-memory maps falling back to the record; `ProcessOps`; the relaunch mail (every unread mail, plus
the orchestrator's already-read mail); and the orchestrator's ledger summary.

Fakes only (no git, no CLI), except one test that kills a real child process with the default
`ProcessOps.kill_tree`. Run: python -m pytest tests/test_orchestration_resume_groundwork.py
"""

import dataclasses
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, summary, worktree
from src.orchestration.models import ApprovalStatus, MailRecord, TaskStatus, TransitionSource, WorkerState
from src.orchestration.scheduler import (
    _READ_MAIL_CAP_CHARS,
    ProcessOps,
    Scheduler,
    _format_read_mail,
    _kill_process_tree,
    _stop_of,
)
from scheduler_test_helpers import FakePortFactory, FakeProcessOps, FakeWorktreeOps, ScriptedClose, wait_until

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER
POLICY = TransitionSource.POLICY
PROCESS = TransitionSource.PROCESS

CloseResult = worktree.CloseResult


# ---------------------------------------------------------------------------
# Helpers: a scheduler over fakes, and a second one "after the crash"
# ---------------------------------------------------------------------------


def _scheduler(root, **config):
    ops = FakeWorktreeOps(root / "wt")
    ports = FakePortFactory()
    procs = FakeProcessOps()
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, **config)
    sched = Scheduler(
        runs_root=root, config=cfg, port_factory=ports, ops=ops, worktree_root=root / "wt", process_ops=procs,
    )
    return SimpleNamespace(sched=sched, ops=ops, ports=ports, procs=procs, root=root, cfg=cfg)


@pytest.fixture
def envs(tmp_path, request):
    """Builds schedulers on one runs root: the first is "before the crash", a later one "after".
    Every one is shut down at the end (a crashed one is simply never shut down during the test)."""
    (tmp_path / "repo").mkdir(exist_ok=True)
    built = []

    def _build(**config):
        e = _scheduler(tmp_path, **config)
        e.repo = tmp_path / "repo"
        built.append(e)
        return e

    def _done():
        for e in built:
            e.sched.shutdown()
            e.sched.drain(5)

    request.addfinalizer(_done)
    return _build


def _started(env, *, brief="", pid=None, identity=None, titles=("t",)):
    run = env.sched.start_run("goal", repo=env.repo)
    tasks = [ledger.open_task(run.run_id, t, touches=[f"{t}/**"], runs_root=env.root) for t in titles]
    if pid is not None:
        env.ports.pids[f"w-{run.run_id}-1"] = pid
        if identity is not None:
            env.procs.identities[pid] = identity
    wid = env.sched.spawn(run.run_id, [t.id for t in tasks], brief=brief)["worker_id"]
    assert env.sched.drain(5)
    port = env.ports.port(wid)
    port.started()
    assert _worker(env, run, wid).state == WorkerState.WORKING
    return run, tasks, wid, port


def _worker(env, run, wid):
    return ledger.get_worker(run.run_id, wid, runs_root=env.root)


def _mail(env, run, to, body, *, kind="note", from_="orchestrator"):
    record = ledger.file_mail(run.run_id, from_, to, kind, body, runs_root=env.root)
    assert isinstance(record, MailRecord), record
    return record


def _interrupt_directly(env, run, wid):
    """What resume (R2) will do to a WORKING worker the crash left: WORKING -> INTERRUPTED."""
    ledger.transition(
        run.run_id, "worker", [wid], expect=WorkerState.WORKING, to=WorkerState.INTERRUPTED,
        source=PROCESS, runs_root=env.root,
    )


# ---------------------------------------------------------------------------
# Schema v3 and its migration
# ---------------------------------------------------------------------------


def _write_v2_database(root):
    """A database exactly as the O4a build left it: the version-1 statements, migration 2, a run
    with a repo and a CLOSING worker with a persisted stop (and no source: v2 had no column)."""
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ledger.db_path(root)))
    try:
        for statement in ledger._SCHEMA_STATEMENTS:  # noqa: SLF001 -- building an old database
            conn.execute(statement)
        for statement in ledger._MIGRATIONS[2]:  # noqa: SLF001
            conn.execute(statement)
        conn.execute(
            "INSERT INTO runs (run_id, goal, engine, status, created_at, closed_at, base_branch, "
            "spawn_count, legacy, repo, wall_clock_extra_sec) VALUES ('run-0001', 'from O4a', 'claude', "
            "'active', '2026-09-26T00:00:00+00:00', NULL, 'main', 1, 0, 'C:/repo', 0.0)"
        )
        conn.execute(
            "INSERT INTO workers (run_id, worker_id, name, role, task_ids, branch, worktree_path, engine, "
            "state, stop_requested, current_query, started_at, tokens, token_percent, last_tool, turns) "
            "VALUES ('run-0001', 'w-run-0001-1', 'w', 'author', '[\"TASK-001\"]', "
            "'claim/run-0001/w-run-0001-1', 'C:/wt/run-0001/w-run-0001-1', 'claude', 'closing', 1, '', "
            "NULL, 42, 0.0, NULL, 7)"
        )
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.medium
def test_a_v2_database_migrates_to_v3_and_its_workers_read_back(tmp_path):
    _write_v2_database(tmp_path)

    worker = ledger.get_worker("run-0001", "w-run-0001-1", runs_root=tmp_path)
    assert worker.state == WorkerState.CLOSING and worker.stop_requested and worker.turns == 7 and worker.tokens == 42
    assert (worker.brief, worker.stop_source, worker.stop_reason, worker.pid, worker.pid_started, worker.resume_mark) == (None,) * 6
    # A v2-era persisted stop has no source: it is applied with `tool` (decision 1).
    assert _stop_of(worker) == (TOOL, "")

    ledger.close_connections(tmp_path)
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == ledger._SCHEMA_VERSION == 7  # #038 O5a T3: v4; #038 O6 R2: v5; #062 H0: v6; #063 MM11: v7
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
        assert {"brief", "stop_source", "stop_reason", "pid", "pid_started", "resume_mark"} <= cols
    finally:
        conn.close()

    # The migrated database takes the new fields.
    stopped = ledger.request_stop("run-0001", "w-run-0001-1", source=USER, reason="the user said so", runs_root=tmp_path)
    assert (stopped.stop_source, stopped.stop_reason) == ("user", "the user said so")
    ledger.update_worker_telemetry("run-0001", "w-run-0001-1", pid=1234, pid_started=99, runs_root=tmp_path)
    again = ledger.get_worker("run-0001", "w-run-0001-1", runs_root=tmp_path)
    assert (again.pid, again.pid_started, again.stop_source) == (1234, 99, "user")


@pytest.mark.medium
def test_resume_mark_is_lifecycle_bookkeeping_only_an_interrupted_worker_carries(tmp_path):
    """Step R3 (triage A): `resume_mark` is written by transition()/transaction() only, with one
    of its three values, only on an INTERRUPTED worker, and every move to another state clears it."""
    run, _, worker = _one_worker(tmp_path)
    wid = worker.worker_id

    def move(expect, to, source, **fields):
        op = {"kind": "worker", "ids": [wid], "expect": expect, "to": to}
        if fields:
            op["fields"] = fields
        return ledger.transaction(run.run_id, [op], source=source, runs_root=tmp_path)[0]

    move(WorkerState.STARTING, WorkerState.WORKING, PROCESS)
    with pytest.raises(ledger.LedgerError):  # only an interrupted worker carries one
        ledger.transaction(
            run.run_id, [{"kind": "worker", "ids": [wid], "fields": {"resume_mark": "interrupted"}}],
            source=TOOL, runs_root=tmp_path,
        )
    with pytest.raises(ledger.LedgerError):  # not one of its values
        move(WorkerState.WORKING, WorkerState.INTERRUPTED, PROCESS, resume_mark="maybe")
    assert move(WorkerState.WORKING, WorkerState.INTERRUPTED, PROCESS, resume_mark="interrupted").resume_mark == "interrupted"
    current = ledger.get_worker(run.run_id, wid, runs_root=tmp_path)
    # Generic writers can't set or clear it.
    with pytest.raises(ledger.LedgerError):
        ledger.upsert_worker(run.run_id, dataclasses.replace(current, resume_mark=None), runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_worker_telemetry(run.run_id, wid, resume_mark="left", runs_root=tmp_path)
    # A field-only op on the INTERRUPTED worker may change it ("left").
    ledger.transaction(
        run.run_id, [{"kind": "worker", "ids": [wid], "expect": WorkerState.INTERRUPTED, "fields": {"resume_mark": "left"}}],
        source=PROCESS, runs_root=tmp_path,
    )
    assert ledger.get_worker(run.run_id, wid, runs_root=tmp_path).resume_mark == "left"
    # A move out of INTERRUPTED with a mark is refused; without one, it clears the mark.
    with pytest.raises(ledger.LedgerError):
        move(WorkerState.INTERRUPTED, WorkerState.WORKING, TOOL, resume_mark="left")
    assert move(WorkerState.INTERRUPTED, WorkerState.WORKING, TOOL).resume_mark is None
    assert ledger.get_worker(run.run_id, wid, runs_root=tmp_path).resume_mark is None
    # A terminal state clears it too.
    move(WorkerState.WORKING, WorkerState.INTERRUPTED, PROCESS, resume_mark="reverted")
    assert move(WorkerState.INTERRUPTED, WorkerState.STOPPED, USER).resume_mark is None
    assert ledger.get_worker(run.run_id, wid, runs_root=tmp_path).resume_mark is None


@pytest.mark.medium
def test_spawn_records_the_brief_and_a_replayed_request_writes_nothing_new(tmp_path):
    run = ledger.open_run("g", repo="C:/repo", base_branch="main", runs_root=tmp_path)
    t = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    kwargs = dict(engine="claude", max_workers=3, max_spawns=5, wall_clock_sec=3600.0, runs_root=tmp_path)
    worker = ledger.spawn_worker_checked(run.run_id, [t.id], brief="keep it small", request_id="r1", **kwargs)
    assert worker.brief == "keep it small"
    assert ledger.get_worker(run.run_id, worker.worker_id, runs_root=tmp_path).brief == "keep it small"
    replay = ledger.spawn_worker_checked(run.run_id, [t.id], brief="something else", request_id="r1", **kwargs)
    assert replay.worker_id == worker.worker_id and replay.brief == "keep it small"
    with pytest.raises(ledger.LedgerError):
        ledger.spawn_worker_checked(run.run_id, [t.id], brief=5, **kwargs)


def _one_worker(tmp_path):
    run = ledger.open_run("g", repo="C:/repo", base_branch="main", runs_root=tmp_path)
    t = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    worker = ledger.spawn_worker_checked(
        run.run_id, [t.id], engine="claude", max_workers=3, max_spawns=5, wall_clock_sec=3600.0,
        brief="b", runs_root=tmp_path,
    )
    return run, t, worker


@pytest.mark.medium
def test_request_stop_persists_its_source_and_reason_and_the_latest_request_wins(tmp_path):
    run, _, worker = _one_worker(tmp_path)
    wid = worker.worker_id
    first = ledger.request_stop(run.run_id, wid, source=USER, reason="not needed", runs_root=tmp_path)
    assert first.stop_requested and (first.stop_source, first.stop_reason) == ("user", "not needed")
    assert _stop_of(first) == (USER, "not needed")
    second = ledger.request_stop(run.run_id, wid, source=POLICY, runs_root=tmp_path)
    assert (second.stop_source, second.stop_reason) == ("policy", "")
    assert _stop_of(ledger.get_worker(run.run_id, wid, runs_root=tmp_path)) == (POLICY, "")
    assert any(f"worker {wid}: stop requested (policy)" == e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path))
    with pytest.raises(ledger.LedgerError):
        ledger.request_stop(run.run_id, wid, source="user", runs_root=tmp_path)


@pytest.mark.medium
def test_stop_fields_and_the_brief_are_not_writable_as_plain_fields(tmp_path):
    run, _, worker = _one_worker(tmp_path)
    wid = worker.worker_id
    for field, value in (("stop_source", "user"), ("stop_reason", "x")):
        with pytest.raises(ledger.LedgerError, match="request_stop"):
            ledger.transaction(
                run.run_id, [{"kind": "worker", "ids": [wid], "fields": {field: value}}], source=TOOL, runs_root=tmp_path,
            )
    current = ledger.get_worker(run.run_id, wid, runs_root=tmp_path)
    for field, value in (("brief", "changed"), ("stop_source", "user"), ("stop_reason", "x")):
        with pytest.raises(ledger.LedgerError, match="lifecycle"):
            ledger.upsert_worker(run.run_id, dataclasses.replace(current, **{field: value}), runs_root=tmp_path)
        with pytest.raises(ledger.LedgerError, match="not a telemetry field"):
            ledger.update_worker_telemetry(run.run_id, wid, runs_root=tmp_path, **{field: value})
    after = ledger.get_worker(run.run_id, wid, runs_root=tmp_path)
    assert (after.brief, after.stop_source, after.stop_reason) == ("b", None, None)


@pytest.mark.medium
def test_clear_worker_pid_is_a_compare_and_clear_and_works_on_a_terminal_worker(tmp_path):
    run, t, worker = _one_worker(tmp_path)
    wid = worker.worker_id
    ledger.update_worker_telemetry(run.run_id, wid, pid=4242, pid_started=777, runs_root=tmp_path)
    kept = ledger.clear_worker_pid(run.run_id, wid, 1111, runs_root=tmp_path)  # another port's PID
    assert (kept.pid, kept.pid_started) == (4242, 777)
    # A terminal worker's PID still clears (telemetry, not lifecycle).
    ledger.transaction(
        run.run_id,
        [{"kind": "worker", "ids": [wid], "expect": WorkerState.STARTING, "to": WorkerState.FAILED},
         {"kind": "task", "ids": [t.id], "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.PENDING}],
        source=PROCESS, runs_root=tmp_path,
    )
    cleared = ledger.clear_worker_pid(run.run_id, wid, 4242, runs_root=tmp_path)
    assert (cleared.pid, cleared.pid_started) == (None, None)
    assert ledger.get_worker(run.run_id, wid, runs_root=tmp_path).pid is None


@pytest.mark.medium
def test_list_mail_reads_read_and_unread_mail_by_sender(tmp_path):
    run, _, worker = _one_worker(tmp_path)
    wid = worker.worker_id
    m1 = ledger.file_mail(run.run_id, "orchestrator", wid, "note", "one", runs_root=tmp_path)
    m2 = ledger.file_mail(run.run_id, "system", wid, "notice", "two", runs_root=tmp_path)
    m3 = ledger.file_mail(run.run_id, "orchestrator", wid, "reply", "three", runs_root=tmp_path)
    ledger.mark_read(run.run_id, wid, m1.id, runs_root=tmp_path)
    ledger.mark_read(run.run_id, wid, m2.id, runs_root=tmp_path)

    def ids(**kw):
        return [m.id for m in ledger.list_mail(run.run_id, wid, runs_root=tmp_path, **kw)]

    assert ids() == [m1.id, m2.id, m3.id]
    assert ids(read=True) == [m1.id, m2.id]
    assert ids(read=False) == [m3.id] == [m.id for m in ledger.list_unread(run.run_id, wid, runs_root=tmp_path)]
    assert ids(from_="orchestrator") == [m1.id, m3.id]
    assert ids(from_="orchestrator", read=True) == [m1.id]
    assert ids(from_="user") == []


# ---------------------------------------------------------------------------
# The scheduler: the brief, the stop source and the PID, persisted and read back
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_a_rebrief_after_a_restart_gets_the_brief_from_the_record(envs):
    a = envs()
    run, [t], wid, port = _started(a, brief="keep the public API stable")
    assert "keep the public API stable" in port.submitted[0]
    assert _worker(a, run, wid).brief == "keep the public API stable"

    b = envs()  # the app restarted: scheduler A is abandoned, never shut down
    _interrupt_directly(b, run, wid)
    assert b.sched.rebrief(run.run_id, wid)["rebriefed"] == wid
    assert b.sched.drain(5)
    new = b.ports.port(wid)
    assert new.spec.brief == "keep the public API stable"
    new.started()
    [brief] = new.submitted
    assert "keep the public API stable" in brief and "You were interrupted" in brief
    assert b.sched._briefs[(run.run_id, wid)] == "keep the public API stable"  # noqa: SLF001 -- cached now


@pytest.mark.medium
def test_a_stop_deferred_during_a_close_persists_its_source_and_reason(envs):
    env = envs()
    run, [t], wid, port = _started(env)
    close = ScriptedClose("merge_failed")
    env.ops.close_results = [close]
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}
    assert close.entered.wait(5)
    assert env.sched.stop_worker(run.run_id, wid, source=USER, reason="the user changed their mind") == {"deferred": "closing"}
    record = _worker(env, run, wid)
    assert record.stop_requested and (record.stop_source, record.stop_reason) == ("user", "the user changed their mind")
    close.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    task = ledger.get_task(run.run_id, t.id, runs_root=env.root)
    assert task.status == TaskStatus.CANCELLED and task.outcome == "stopped (user): the user changed their mind"


@pytest.mark.medium
def test_the_close_continuation_falls_back_to_the_persisted_stop(envs):
    """`_stop_sources` is a cache: a stop persisted during the close that the cache doesn't hold
    is still applied after the outcome, with its persisted source and reason."""
    env = envs()
    run, [t], wid, port = _started(env)
    close = ScriptedClose("merge_failed")
    env.ops.close_results = [close]
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}
    assert close.entered.wait(5)
    # Persisted without going through the scheduler (so its in-memory cache has nothing).
    ledger.request_stop(run.run_id, wid, source=POLICY, reason="reached its turn cap", runs_root=env.root)
    assert (run.run_id, wid) not in env.sched._stop_sources  # noqa: SLF001
    close.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert any(e.text == f"worker {wid}: working -> stopped (policy)" for e in ledger.list_events(run.run_id, runs_root=env.root))
    task = ledger.get_task(run.run_id, t.id, runs_root=env.root)
    assert task.status == TaskStatus.CANCELLED and task.outcome == "stopped (policy): reached its turn cap"


@pytest.mark.medium
def test_a_refused_close_leaves_a_persisted_stop_alone(envs):
    """No fallback when the close never ran: `finish` refuses a worker with a stop requested,
    and that refusal changes nothing (O4a's rule stands)."""
    env = envs()
    run, _, wid, _ = _started(env)
    ledger.request_stop(run.run_id, wid, source=USER, runs_root=env.root)
    assert "stop requested" in env.sched.finish(run.run_id, wid)["refused"]
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.WORKING


@pytest.mark.medium
def test_the_pid_is_recorded_at_on_started_and_cleared_when_the_port_is_stopped(envs):
    env = envs()
    run, _, wid, port = _started(env, pid=4242, identity=("alive", 777))
    record = _worker(env, run, wid)
    assert (record.pid, record.pid_started) == (4242, 777)
    assert ("identity", 4242) in env.procs.calls
    assert env.sched.stop_worker(run.run_id, wid, source=USER)["stopped"] == wid
    assert env.sched.drain(5)
    assert port.stopped
    record = _worker(env, run, wid)
    assert (record.pid, record.pid_started) == (None, None)
    assert env.procs.killed == []  # stopping a port is the port's job; nothing is killed by PID


@pytest.mark.medium
def test_the_pid_is_cleared_on_an_interruption_and_on_shutdown_but_kept_by_a_crash(envs):
    env = envs()
    run, _, wid, port = _started(env, pid=4242, identity=("alive", 777))
    port.exit()
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    assert _worker(env, run, wid).pid is None  # the port was released: its process is gone

    env2 = envs()
    run2, _, wid2, _ = _started(env2, pid=5151, identity=("alive", 888))
    env2.sched.shutdown()
    assert _worker(env2, run2, wid2).pid is None and _worker(env2, run2, wid2).state == WorkerState.WORKING

    env3 = envs()
    run3, _, wid3, _ = _started(env3, pid=6161, identity=("alive", 999))
    # A crash: the scheduler is abandoned. The PID stays on the record for resume's orphan kill.
    assert (_worker(env3, run3, wid3).pid, _worker(env3, run3, wid3).pid_started) == (6161, 999)


@pytest.mark.medium
def test_no_pid_is_recorded_for_a_dead_process_or_a_port_without_one(envs):
    env = envs()
    run, _, wid, _ = _started(env, pid=4242, identity=("dead", None))
    assert _worker(env, run, wid).pid is None
    env2 = envs()
    run2, _, wid2, _ = _started(env2)  # FakePort's default: no PID
    assert _worker(env2, run2, wid2).pid is None and env2.procs.calls == []


@pytest.mark.medium
def test_an_unknown_identity_records_the_pid_without_a_creation_time(envs):
    env = envs()
    run, _, wid, _ = _started(env, pid=4242, identity=("unknown", None))
    assert (_worker(env, run, wid).pid, _worker(env, run, wid).pid_started) == (4242, None)


@pytest.mark.medium
def test_a_relaunch_records_the_new_pid_and_the_old_ports_release_does_not_wipe_it(envs):
    env = envs()
    run = env.sched.start_run("goal", repo=env.repo)
    t = ledger.open_task(run.run_id, "t", runs_root=env.root)
    wid = f"w-{run.run_id}-1"
    env.ports.pids[wid] = [100, 200]
    env.procs.identities.update({100: ("alive", 1), 200: ("alive", 2)})
    env.sched.spawn(run.run_id, [t.id])
    assert env.sched.drain(5)
    old = env.ports.port(wid)
    old.started()
    assert _worker(env, run, wid).pid == 100

    assert env.sched.redirect(run.run_id, wid, "switch to plan B", urgent=True)["redirected"] == "restarted"
    assert env.sched.drain(5)
    assert old.stopped and _worker(env, run, wid).pid is None
    new = env.ports.port(wid)
    new.started()
    assert (_worker(env, run, wid).pid, _worker(env, run, wid).pid_started) == (200, 2)
    # A late release of the old port can't clear the new one's PID (compare-and-clear).
    ledger.clear_worker_pid(run.run_id, wid, 100, runs_root=env.root)
    assert _worker(env, run, wid).pid == 200


def test_process_ops_defaults_are_the_real_ones():
    ops = ProcessOps()
    assert ops.identity is worktree._process_identity and ops.kill_tree is _kill_process_tree
    assert Scheduler().process_ops.identity is worktree._process_identity


@pytest.mark.medium
def test_the_real_kill_tree_kills_a_live_process_and_raises_for_a_dead_one():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        state, started = worktree._process_identity(proc.pid)
        assert state == "alive"
        _kill_process_tree(proc.pid)
        assert proc.wait(timeout=10) is not None
        assert worktree._process_identity(proc.pid)[0] == "dead"
        with pytest.raises(OSError):
            _kill_process_tree(proc.pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# Relaunch mail (decision 11)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_a_rebriefed_session_gets_all_unread_mail_and_the_orchestrators_already_read_mail(envs):
    a = envs()
    run, [t], wid, port = _started(a)
    answered = _mail(a, run, wid, "ANSWER: use the v2 endpoint")
    assert a.sched.deliver(run.run_id, wid)["delivered"] == 1
    ledger.mark_read(run.run_id, wid, answered.id, runs_root=a.root)  # the worker read it
    notice = _mail(a, run, wid, "SYSTEM-NOTICE-READ", kind="notice", from_="system")
    ledger.mark_read(run.run_id, wid, notice.id, runs_root=a.root)
    seen = _mail(a, run, wid, "DELIVERED-NOT-READ")
    assert a.sched.deliver(run.run_id, wid)["delivered"] == 1
    port.busy = True
    unseen = _mail(a, run, wid, "NEVER-DELIVERED")
    assert a.sched.deliver(run.run_id, wid)["delivered"] == 0  # busy: it waits
    before = {m.id: m for m in ledger.list_mail(run.run_id, wid, runs_root=a.root)}
    assert before[seen.id].delivered_at and before[unseen.id].delivered_at is None

    b = envs()  # the crash: A is abandoned with its port mid-turn
    _interrupt_directly(b, run, wid)
    assert b.sched.rebrief(run.run_id, wid, note="carry on")["rebriefed"] == wid
    assert b.sched.drain(5)
    new = b.ports.port(wid)
    new.started()
    [brief] = new.submitted
    # Every mail with read_at null, delivered before the crash or not.
    assert "DELIVERED-NOT-READ" in brief and "NEVER-DELIVERED" in brief
    assert "2 unread messages (none of it was marked read before this session)" in brief
    # The orchestrator's already-read mail, under its own heading; not the system's.
    assert "your previous session had already read" in brief and "ANSWER: use the v2 endpoint" in brief
    assert "SYSTEM-NOTICE-READ" not in brief
    assert brief.index("carry on") < brief.index("ANSWER: use the v2 endpoint") < brief.index("DELIVERED-NOT-READ")

    after = {m.id: m for m in ledger.list_mail(run.run_id, wid, runs_root=b.root)}
    assert after[unseen.id].delivered_at is not None  # carried by the new brief
    assert after[seen.id].delivered_at == before[seen.id].delivered_at  # the first delivery stands
    assert [m.read_at is not None for m in after.values()] == [m.read_at is not None for m in before.values()]


@pytest.mark.medium
def test_an_urgent_redirect_also_repeats_the_already_read_mail(envs):
    env = envs()
    run, _, wid, port = _started(env)
    earlier = _mail(env, run, wid, "EARLIER-REDIRECT: skip the migration")
    env.sched.deliver(run.run_id, wid)
    ledger.mark_read(run.run_id, wid, earlier.id, runs_root=env.root)
    result = env.sched.redirect(run.run_id, wid, "NOW: fix the parser first", urgent=True)
    assert result["redirected"] == "restarted"
    assert env.sched.drain(5)
    new = env.ports.port(wid)
    new.started()
    [brief] = new.submitted
    assert "NOW: fix the parser first" in brief and "EARLIER-REDIRECT: skip the migration" in brief
    assert "already read" in brief
    assert "unread message" not in brief  # the redirect itself is in the note, not previewed again


@pytest.mark.medium
def test_a_first_start_gets_no_already_read_block(envs):
    env = envs()
    run, _, wid, port = _started(env)
    assert "already read" not in port.submitted[0]


@pytest.mark.medium
def test_the_already_read_block_is_newest_first_and_capped_with_a_truncation_line(envs):
    env = envs()
    run, _, wid, port = _started(env)
    bodies = [f"MAIL-{i}-" + "x" * 2500 for i in range(3)]
    for body in bodies:
        m = _mail(env, run, wid, body)
        ledger.mark_read(run.run_id, wid, m.id, runs_root=env.root)
    block = env.sched._read_mail_block(run.run_id, wid)  # noqa: SLF001
    assert block.index("MAIL-2-") < block.index("MAIL-1-")  # newest first
    assert "MAIL-0-" not in block
    assert block.endswith(f"[truncated at {_READ_MAIL_CAP_CHARS:,} characters: 1 older message not shown]")
    entries = block.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert len(entries) <= _READ_MAIL_CAP_CHARS == 6000


def test_format_read_mail_cuts_a_single_message_longer_than_the_cap():
    mails = [MailRecord(id=f"MAIL-000{i}", from_="orchestrator", to="w-run-0001-1", kind="note",
                        filed_at="2026-09-26T00:00:00+00:00", body=("y" * 9000 if i == 2 else "OLDER-MAIL"))
             for i in (2, 1)]
    block = _format_read_mail(mails, 6000)
    lines = block.split("\n")
    assert lines[-1] == "[truncated at 6,000 characters: the newest message was cut short; 1 older message not shown]"
    assert "OLDER-MAIL" not in block
    assert len("\n".join(lines[1:-1])) <= 6000
    whole = _format_read_mail([mails[1]], 6000)
    assert "[truncated" not in whole and "OLDER-MAIL" in whole


# ---------------------------------------------------------------------------
# The orchestrator's ledger summary (decision 12)
# ---------------------------------------------------------------------------


def _summary_run(tmp_path):
    run = ledger.open_run("ship the parser", repo="C:/repo", base_branch="main", runs_root=tmp_path)
    t1 = ledger.open_task(run.run_id, "Parser", runs_root=tmp_path)
    t2 = ledger.open_task(run.run_id, "Tests", runs_root=tmp_path)
    t3 = ledger.open_task(run.run_id, "Docs", runs_root=tmp_path)
    worker = ledger.spawn_worker_checked(
        run.run_id, [t1.id], engine="claude", max_workers=3, max_spawns=5, wall_clock_sec=3600.0,
        runs_root=tmp_path,
    )
    ledger.transition(run.run_id, "task", [t3.id], expect=TaskStatus.PENDING, to=TaskStatus.CANCELLED,
                      source=TOOL, runs_root=tmp_path, outcome="not needed after all")
    expired = ledger.request_approval(run.run_id, "rm -rf build", "clean", worker.worker_id, runs_root=tmp_path)
    ledger.resolve_approval(run.run_id, expired, ApprovalStatus.DENIED, runs_root=tmp_path)
    waiting = ledger.request_approval(run.run_id, "npm publish", "ship", worker.worker_id, runs_root=tmp_path)
    for i in range(4):
        ledger.file_mail(run.run_id, "system", "orchestrator", "notice", f"notice number {i} " + "z" * 300, runs_root=tmp_path)
    return SimpleNamespace(run=run, t1=t1, t2=t2, t3=t3, worker=worker, expired=expired, waiting=waiting)


@pytest.mark.medium
def test_the_summary_covers_the_run_workers_approvals_mail_and_tasks(tmp_path):
    s = _summary_run(tmp_path)
    wid = s.worker.worker_id
    text = summary.ledger_summary(
        s.run.run_id, runs_root=tmp_path,
        resume_actions={
            "workers": {wid: "rebriefed"}, "approvals_expired": [s.expired],
            "repo": {"merge_head": "none"}, "anomalies": ["TASK-009 had no close intent"],
        },
    )
    # The run.
    assert f"run {s.run.run_id}" in text and "Goal: ship the parser" in text
    assert "Status: active. Repo: C:/repo. Base branch: main." in text
    assert "Spawns used: 1 of 5. Live workers: 1 of 3." in text and "minutes left" in text
    # What resume found.
    assert "- merge_head: none" in text and "- anomaly: TASK-009 had no close intent" in text
    # The workers, with what resume did.
    assert f"- {wid}: starting; tasks {s.t1.id}; 0 turns; branch claim/{s.run.run_id}/{wid}" in text
    assert "Resume: re-briefed" in text
    # Approvals: the expired one and the one still waiting.
    assert f"- {s.expired}: expired at resume" in text and "`rm -rf build`" in text
    assert f"- {s.waiting}: waiting: `npm publish`" in text
    # The orchestrator's unread mail: the count and unread_preview_count previews, cut to
    # unread_preview_chars.
    assert "## Your unread mail (4)" in text
    assert "notice number 0" in text and "notice number 2" in text and "notice number 3" not in text
    assert "- ... and 1 more." in text and "z" * 200 not in text
    # The tasks, grouped by status.
    assert "### In progress (1)" in text and f"- {s.t1.id}: Parser; assignee {wid}" in text
    assert "### Pending (1)" in text and f"- {s.t2.id}: Tests" in text
    assert "### Cancelled (1)" in text and "outcome: not needed after all" in text
    assert text.index("## Workers") < text.index("## Approvals") < text.index("## Your unread mail") < text.index("## Tasks")
    # No notes file yet: no line for it.
    assert "notes file" not in text


@pytest.mark.medium
def test_the_summary_names_the_notes_file_once_it_exists(tmp_path):
    s = _summary_run(tmp_path)
    path = summary.notes_path(s.run.run_id, runs_root=tmp_path)
    assert path == tmp_path / "runs" / s.run.run_id / "orchestrator" / "notes.md"
    path.parent.mkdir(parents=True)
    path.write_text("my conventions", encoding="utf-8")
    text = summary.ledger_summary(s.run.run_id, runs_root=tmp_path)
    assert f"Your notes file: {path}" in text
    assert "What resume found" not in text and "Resume:" not in text  # no resume report passed


@pytest.mark.medium
def test_the_summary_uses_the_config_for_caps_and_previews(tmp_path):
    s = _summary_run(tmp_path)
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, max_spawns_per_run=9, unread_preview_count=1, unread_preview_chars=12)
    text = summary.ledger_summary(s.run.run_id, runs_root=tmp_path, config=cfg)
    assert "Spawns used: 1 of 9." in text
    assert "notice numbe..." in text and "notice number 1" not in text and "- ... and 3 more." in text


@pytest.mark.medium
def test_the_summary_is_capped_with_a_truncation_line(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    assert summary.SUMMARY_CAP_CHARS == 12000
    s = _summary_run(tmp_path)
    fixed_now = datetime.now(timezone.utc)

    # Freeze summary.datetime.now so both ledger_summary calls compute the same minutes-left text (#173).
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(summary, "datetime", _FixedDateTime)
    full = summary.ledger_summary(s.run.run_id, runs_root=tmp_path)
    assert "[summary truncated" not in full
    monkeypatch.setattr(summary, "SUMMARY_CAP_CHARS", 600)
    capped = summary.ledger_summary(s.run.run_id, runs_root=tmp_path)
    assert len(capped) <= 600 and len(full) > 600
    assert capped.endswith("[summary truncated at 600 characters; read the ledger through your tools for the rest]")
    assert full.startswith(capped.rsplit("\n", 1)[0])  # cut at a line boundary, the head kept


@pytest.mark.medium
def test_the_summary_of_an_unknown_run_raises(tmp_path):
    ledger.open_run("g", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        summary.ledger_summary("run-0099", runs_root=tmp_path)


@pytest.mark.medium
def test_the_summary_changes_nothing(tmp_path):
    s = _summary_run(tmp_path)
    before = ledger.dump_run(s.run.run_id, runs_root=tmp_path)
    summary.ledger_summary(s.run.run_id, runs_root=tmp_path, resume_actions={"workers": {s.worker.worker_id: "stopped"}})
    assert ledger.dump_run(s.run.run_id, runs_root=tmp_path) == before


# ---------------------------------------------------------------------------
# #038 O4b fix step F: the PID and summary review items (S2, S5, N1)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_a_reused_pid_is_cleared_by_resume_and_a_second_resume_sends_nothing(envs):
    """S2: a recorded PID now held by a process with another creation time proves the recorded
    process gone: resume clears it (compare-and-clear), kills nothing, records an event, and waits
    on nobody -- so running resume again sends no second `attention` notify."""
    a = envs()
    run, _, wid, _ = _started(a)
    ledger.update_worker_telemetry(run.run_id, wid, pid=4242, pid_started=100, runs_root=a.root)
    a.sched.stop_worker(run.run_id, wid)
    assert a.sched.drain(5)
    # A crash before the stop's PID clear left it recorded on a terminal worker.
    ledger.update_worker_telemetry(run.run_id, wid, pid=4242, pid_started=100, runs_root=a.root)

    b = envs()
    b.procs.identities[4242] = ("alive", 999)  # the PID now belongs to another process
    report = b.sched.resume()
    assert b.procs.killed == []
    assert (_worker(b, run, wid).pid, _worker(b, run, wid).pid_started) == (None, None)
    assert report["runs"][run.run_id]["anomalies"] == []
    events = [e.text for e in ledger.list_events(run.run_id, runs_root=b.root) if e.worker_id == wid]
    assert any("4242" in e and "cleared" in e and "nothing was killed" in e for e in events)
    attention = lambda: [n for n in ledger.list_notifications(run.run_id, runs_root=b.root) if n.urgency == "attention"]  # noqa: E731
    first = attention()
    assert first == []
    b.sched.resume()
    assert attention() == first
    assert b.procs.calls.count(("identity", 4242)) == 1  # nothing recorded is left to query again


@pytest.mark.medium
def test_a_pid_recorded_as_its_port_is_released_is_cleared_by_the_local_pid(envs):
    """N1: a release between `_record_pid`'s check and its write has cleared nothing (the record
    had no PID yet) and taken `live.pid` with it; the re-check clears the record by the local PID."""
    env = envs()
    run = env.sched.start_run("goal", repo=env.repo)
    t = ledger.open_task(run.run_id, "t", runs_root=env.root)
    wid = f"w-{run.run_id}-1"
    env.ports.pids[wid] = 777
    env.procs.identities[777] = ("alive", 55)
    real = ledger.update_worker_telemetry
    released = []

    def racing(run_id, worker_id, *, runs_root=None, **fields):
        if "pid" in fields and not released:
            live = env.sched._live.get((run_id, worker_id))  # noqa: SLF001
            released.append(live)
            env.sched._release(live, dispose=False)  # noqa: SLF001 -- a stop lands before the write
        return real(run_id, worker_id, runs_root=runs_root, **fields)

    env.sched.spawn(run.run_id, [t.id])
    assert env.sched.drain(5)
    port = env.ports.port(wid)
    ledger.update_worker_telemetry = racing
    try:
        port.started()
    finally:
        ledger.update_worker_telemetry = real
    assert released and released[0] is not None and port.stopped
    assert (_worker(env, run, wid).pid, _worker(env, run, wid).pid_started) == (None, None)
    assert released[0].pid is None


@pytest.mark.medium
def test_a_long_goal_is_capped_so_the_rest_of_the_summary_fits(tmp_path):
    """S5: the goal comes first and was the one uncapped field: a pasted spec pushed the workers,
    the mail and the tasks out of the capped summary. It is capped at 1,000 characters."""
    goal = "Build the thing. " * 800
    run = ledger.open_run(goal, repo=str(tmp_path), base_branch="main", runs_root=tmp_path)
    ledger.open_task(run.run_id, "a task", runs_root=tmp_path)
    text = summary.ledger_summary(run.run_id, runs_root=tmp_path)
    assert len(text) <= summary.SUMMARY_CAP_CHARS and "[summary truncated" not in text
    for heading in ("## Workers", "## Your unread mail", "## Tasks"):
        assert heading in text
    [line] = [l for l in text.splitlines() if l.startswith("Goal: ")]
    assert len(line) == len("Goal: ") + 1000 and line.endswith("...")
    short = ledger.open_run("a short goal", runs_root=tmp_path)
    assert "Goal: a short goal\n" in summary.ledger_summary(short.run_id, runs_root=tmp_path)
