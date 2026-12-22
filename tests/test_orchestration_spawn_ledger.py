"""
#038 O4a step D1: the ledger side of the scheduler -- the schema-2 migration, the run's repo and
wall-clock extension, the spawn compare-and-set (spawn_worker_checked), end_run_checked,
extend_run, request-id idempotency, `system` mail and notify() after a run ends.
No Qt, no git, no CLI. Run: python -m pytest tests/test_orchestration_spawn_ledger.py
"""

import json
import os
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger
from src.orchestration.models import MailRecord, RunStatus, TaskStatus, TransitionSource, WorkerState

pytestmark = pytest.mark.medium

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER


@pytest.fixture
def run(tmp_path):
    return ledger.open_run("goal", repo=str(tmp_path / "repo"), base_branch="main", runs_root=tmp_path)


def _spawn(tmp_path, run_id, task_ids, **overrides):
    kwargs = dict(
        engine="claude", max_workers=3, max_spawns=5, wall_clock_sec=3600.0,
        worktree_path=lambda wid: f"C:/wt/{run_id}/{wid}", runs_root=tmp_path,
    )
    kwargs.update(overrides)
    return ledger.spawn_worker_checked(run_id, task_ids, **kwargs)


def _state(tmp_path, run_id):
    """Everything a refused spawn must leave untouched."""
    return (
        ledger.get_run(run_id, runs_root=tmp_path),
        ledger.list_tasks(run_id, runs_root=tmp_path),
        ledger.list_workers(run_id, runs_root=tmp_path),
        len(ledger.list_events(run_id, runs_root=tmp_path)),
        len(ledger.list_messages(run_id, runs_root=tmp_path)),
    )


def _mark_legacy(tmp_path, run_id):
    import dataclasses
    with ledger._write_txn(tmp_path) as conn:  # noqa: SLF001 -- test-only
        record = dataclasses.replace(ledger.get_run(run_id, runs_root=tmp_path), legacy=True)
        ledger._update_run_row(conn, run_id, record)


def _stop_worker(tmp_path, run_id, worker):
    """Stands in for D2's stop_worker: WORKING -> STOPPED and the set's tasks -> CANCELLED."""
    ledger.transition(run_id, "worker", [worker.worker_id], expect=WorkerState.STARTING,
                      to=WorkerState.WORKING, source=TransitionSource.PROCESS, runs_root=tmp_path)
    ledger.transaction(
        run_id,
        [
            {"kind": "worker", "ids": [worker.worker_id], "expect": WorkerState.WORKING, "to": WorkerState.STOPPED},
            {"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CANCELLED},
        ],
        source=TOOL, runs_root=tmp_path,
    )


# ---------------------------------------------------------------------------
# Schema 2: migration from the O3 schema, and the run's new fields
# ---------------------------------------------------------------------------


def test_a_schema_1_database_from_o3_migrates_to_schema_2_keeping_its_runs(tmp_path):
    """A database written by the O3 build (user_version 1, no repo/wall_clock_extra_sec columns,
    no requests table) gains them on the next open, and its runs read back unchanged."""
    # The O3 schema, written the way the O3 build wrote it: the version-1 statements, one run row
    # in the O3 column set, user_version 1.
    tmp_path.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        for statement in ledger._SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO runs (run_id, goal, engine, status, created_at, closed_at, base_branch, "
            "spawn_count, legacy) VALUES ('run-0001', 'from O3', 'claude', 'active', "
            "'2026-09-25T00:00:00+00:00', NULL, 'main', 2, 0)"
        )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        assert "repo" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    finally:
        conn.close()

    run = ledger.get_run("run-0001", runs_root=tmp_path)
    assert run.spawn_count == 2
    assert run.goal == "from O3" and run.base_branch == "main"
    assert run.repo is None and run.wall_clock_extra_sec == 0.0
    assert ledger.lookup_request(run.run_id, "anything", runs_root=tmp_path) is None
    ledger.close_connections(tmp_path)
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        # #038 O4b R1: the walk continues through schema 3 (the worker columns), and #038 O5a
        # T3 through schema 4 (result_approved_at), #038 O6 R2 through schema 5 (the
        # orchestrator's PID), #062 H0 through schema 6 (the conversation store), and #063 MM11
        # through schema 7 (the artifacts table).
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        assert {"repo", "wall_clock_extra_sec"} <= cols
        req_cols = {r[1] for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        assert req_cols == {"run_id", "request_id", "kind", "result", "created_at"}
    finally:
        conn.close()
    # And the migrated database takes a new run with a repo.
    new = ledger.open_run("after", repo="C:/repo", base_branch="main", runs_root=tmp_path)
    assert ledger.get_run(new.run_id, runs_root=tmp_path).repo == "C:/repo"


def test_open_run_records_the_repo(tmp_path):
    run = ledger.open_run("g", repo=tmp_path / "repo", base_branch="main", runs_root=tmp_path)
    assert run.repo == str(tmp_path / "repo")
    assert ledger.get_run(run.run_id, runs_root=tmp_path) == run
    with pytest.raises(ledger.LedgerError):
        ledger.open_run("g", repo="  ", runs_root=tmp_path)


def test_a_run_folder_without_run_json_is_not_imported_as_a_legacy_run(tmp_path):
    """Decision 11: a live run's transcripts live under <runs root>/runs/<run_id>/transcripts/,
    with no run.json. The first-open legacy import must skip such a folder, not import or log it."""
    folder = tmp_path / "runs" / "run-0004" / "transcripts"
    folder.mkdir(parents=True)
    (folder / "w-run-0004-1.jsonl").write_text('{"type": "system"}\n', encoding="utf-8")

    run = ledger.open_run("g", runs_root=tmp_path)

    assert [r.run_id for r in ledger.list_runs(include_legacy=True, runs_root=tmp_path)] == [run.run_id]
    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        assert conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# spawn_worker_checked
# ---------------------------------------------------------------------------


def test_spawn_moves_the_tasks_creates_the_worker_and_counts_the_spawn_together(tmp_path, run):
    a = ledger.open_task(run.run_id, "A", touches=["src/a.py"], runs_root=tmp_path)
    b = ledger.open_task(run.run_id, "B", touches=["src/b.py"], runs_root=tmp_path)

    worker = _spawn(tmp_path, run.run_id, [a.id, b.id], engine="agy", request_id="req-1")

    wid = f"w-{run.run_id}-1"
    assert worker.worker_id == wid
    assert worker.state == WorkerState.STARTING
    assert worker.task_ids == [a.id, b.id]
    assert worker.branch == f"claim/{run.run_id}/{wid}"
    assert worker.worktree_path == f"C:/wt/{run.run_id}/{wid}"
    assert worker.engine == "agy"
    assert ledger.get_worker(run.run_id, wid, runs_root=tmp_path) == worker
    assert ledger.get_run(run.run_id, runs_root=tmp_path).spawn_count == 1
    for task in ledger.list_tasks(run.run_id, runs_root=tmp_path):
        assert task.status == TaskStatus.IN_PROGRESS
        assert (task.assignee, task.worker_id, task.branch, task.worktree_path, task.engine) == (
            wid, wid, worker.branch, worker.worktree_path, "agy"
        )
        assert task.claimed_at is not None
    events = [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path)]
    assert any("(tool)" in t and "pending -> in_progress" in t for t in events)
    assert any(t.startswith(f"spawn {wid}") for t in events)
    assert ledger.lookup_request(run.run_id, "req-1", runs_root=tmp_path)["result"] == {"worker_id": wid}

    c = ledger.open_task(run.run_id, "C", touches=["src/c.py"], runs_root=tmp_path)
    assert _spawn(tmp_path, run.run_id, [c.id]).worker_id == f"w-{run.run_id}-2"


@pytest.mark.parametrize("problem", [
    "cancelled", "legacy", "no_repo", "no_base_branch", "deadline", "spawn_cap", "concurrency",
    "empty", "duplicate", "unknown_task", "not_pending", "unready", "overlap", "validate",
])
def test_a_refused_spawn_writes_nothing(tmp_path, problem):
    run = ledger.open_run(
        "g", repo=None if problem == "no_repo" else "C:/repo",
        base_branch=None if problem == "no_base_branch" else "main", runs_root=tmp_path,
    )
    rid = run.run_id
    base = ledger.open_task(rid, "base", touches=["src/shared/**"], runs_root=tmp_path)
    task = ledger.open_task(rid, "t", touches=["src/t.py"], runs_root=tmp_path)
    task_ids = [task.id]
    kwargs = {}
    if problem == "cancelled":
        ledger.transition(rid, "run", [rid], expect=RunStatus.ACTIVE, to=RunStatus.CANCELLED,
                          source=USER, runs_root=tmp_path)
    elif problem == "legacy":
        _mark_legacy(tmp_path, rid)
    elif problem == "deadline":
        kwargs["now"] = datetime.now(timezone.utc) + timedelta(seconds=3601)
    elif problem == "spawn_cap":
        _spawn(tmp_path, rid, [base.id])
        kwargs["max_spawns"] = 1
    elif problem == "concurrency":
        _spawn(tmp_path, rid, [base.id])
        kwargs["max_workers"] = 1
    elif problem == "empty":
        task_ids = []
    elif problem == "duplicate":
        task_ids = [task.id, task.id]
    elif problem == "unknown_task":
        task_ids = [task.id, "TASK-999"]
    elif problem == "not_pending":
        ledger.cancel_task(rid, task.id, runs_root=tmp_path)
    elif problem == "unready":
        task_ids = [ledger.open_task(rid, "dep", depends_on=[base.id], runs_root=tmp_path).id]
    elif problem == "overlap":
        _spawn(tmp_path, rid, [base.id])
        task_ids = [ledger.open_task(rid, "o", touches=["src/shared/x.py"], runs_root=tmp_path).id]
    elif problem == "validate":
        def refuse(run_record, tasks, all_tasks):
            assert [t.id for t in tasks] == [task.id] and len(all_tasks) == 2
            raise ledger.SpawnRefused("validator said no")
        kwargs["validate"] = refuse

    before = _state(tmp_path, rid)
    with pytest.raises(ledger.SpawnRefused) as refused:
        _spawn(tmp_path, rid, task_ids, request_id="req-x", **kwargs)
    assert refused.value.reason
    assert _state(tmp_path, rid) == before
    assert ledger.lookup_request(rid, "req-x", runs_root=tmp_path) is None


def test_the_reasons_name_what_the_orchestrator_can_act_on(tmp_path):
    run = ledger.open_run("g", base_branch="main", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    with pytest.raises(ledger.SpawnRefused, match="no repo") as refused:
        _spawn(tmp_path, run.run_id, [task.id])
    assert "#056" in refused.value.reason


def test_overlapping_touches_are_refused_against_a_live_worker_and_allowed_once_it_is_terminal(tmp_path, run):
    a = ledger.open_task(run.run_id, "A", touches=["src/**"], runs_root=tmp_path)
    b = ledger.open_task(run.run_id, "B", touches=["src/b.py"], runs_root=tmp_path)
    first = _spawn(tmp_path, run.run_id, [a.id])
    with pytest.raises(ledger.SpawnRefused, match=first.worker_id):
        _spawn(tmp_path, run.run_id, [b.id])
    _stop_worker(tmp_path, run.run_id, first)
    assert _spawn(tmp_path, run.run_id, [b.id]).task_ids == [b.id]


def test_a_task_whose_dependency_failed_is_refused_until_its_retry_is_complete(tmp_path, run):
    dep = ledger.open_task(run.run_id, "dep", touches=["src/dep.py"], runs_root=tmp_path)
    child = ledger.open_task(run.run_id, "child", depends_on=[dep.id], touches=["src/c.py"], runs_root=tmp_path)
    w1 = _spawn(tmp_path, run.run_id, [dep.id])
    ledger.transition(run.run_id, "task", [dep.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.FAILED,
                      source=TOOL, runs_root=tmp_path)
    ledger.transition(run.run_id, "worker", [w1.worker_id], expect=WorkerState.STARTING,
                      to=WorkerState.FAILED, source=TransitionSource.PROCESS, runs_root=tmp_path)
    with pytest.raises(ledger.SpawnRefused, match=f"{dep.id} is failed"):
        _spawn(tmp_path, run.run_id, [child.id])

    retry = ledger.open_task(run.run_id, "dep again", touches=["src/dep.py"], retry_of=dep.id, runs_root=tmp_path)
    with pytest.raises(ledger.SpawnRefused, match=f"latest attempt {retry.id}"):
        _spawn(tmp_path, run.run_id, [child.id])

    _spawn(tmp_path, run.run_id, [retry.id])
    ledger.transition(run.run_id, "task", [retry.id], expect=TaskStatus.IN_PROGRESS,
                      to=TaskStatus.CLOSING, source=TOOL, runs_root=tmp_path)
    ledger.transition(run.run_id, "task", [retry.id], expect=TaskStatus.CLOSING,
                      to=TaskStatus.COMPLETE, source=TOOL, runs_root=tmp_path)
    assert _spawn(tmp_path, run.run_id, [child.id]).task_ids == [child.id]


def test_the_deadline_counts_the_users_extensions(tmp_path, run):
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    created = datetime.fromisoformat(run.created_at)
    late = created + timedelta(seconds=3700)
    with pytest.raises(ledger.SpawnRefused, match="wall-clock limit"):
        _spawn(tmp_path, run.run_id, [task.id], now=late)

    extended = ledger.extend_run(run.run_id, 600, source=USER, runs_root=tmp_path)
    assert extended.wall_clock_extra_sec == 600.0
    assert ledger.run_deadline(extended, 3600.0) == created + timedelta(seconds=4200)
    assert _spawn(tmp_path, run.run_id, [task.id], now=late).state == WorkerState.STARTING
    assert any("extended by 600s (user)" in e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path))


def test_extend_run_refuses_bad_seconds_and_an_ended_run(tmp_path, run):
    for bad in (0, -5, float("inf"), "60", True):
        with pytest.raises(ledger.LedgerError):
            ledger.extend_run(run.run_id, bad, source=USER, runs_root=tmp_path)
    ledger.extend_run(run.run_id, 1.5, source=USER, runs_root=tmp_path)
    ledger.extend_run(run.run_id, 2, source=USER, runs_root=tmp_path)
    assert ledger.get_run(run.run_id, runs_root=tmp_path).wall_clock_extra_sec == 3.5
    ledger.end_run_checked(run.run_id, source=TOOL, runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.extend_run(run.run_id, 60, source=USER, runs_root=tmp_path)


def test_spawn_is_idempotent_by_request_id(tmp_path, run):
    a = ledger.open_task(run.run_id, "A", touches=["a"], runs_root=tmp_path)
    b = ledger.open_task(run.run_id, "B", touches=["b"], runs_root=tmp_path)
    first = _spawn(tmp_path, run.run_id, [a.id], request_id="same")
    # Same id again, even with other task ids and a spent budget: the recorded spawn, no second one.
    again = _spawn(tmp_path, run.run_id, [b.id], request_id="same", max_spawns=1)
    assert again.worker_id == first.worker_id
    assert ledger.get_run(run.run_id, runs_root=tmp_path).spawn_count == 1
    assert ledger.get_task(run.run_id, b.id, runs_root=tmp_path).status == TaskStatus.PENDING
    record = ledger.lookup_request(run.run_id, "same", runs_root=tmp_path)
    assert record["kind"] == "spawn" and record["created_at"]


def test_concurrent_spawns_with_one_request_id_spawn_once(tmp_path, run):
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    barrier = threading.Barrier(6)

    def go(_):
        barrier.wait()
        try:
            return _spawn(tmp_path, run.run_id, [task.id], request_id="dup").worker_id
        finally:
            ledger.close_connections(tmp_path)

    with ThreadPoolExecutor(6) as pool:
        ids = list(pool.map(go, range(6)))
    assert set(ids) == {f"w-{run.run_id}-1"}
    assert ledger.get_run(run.run_id, runs_root=tmp_path).spawn_count == 1
    assert len(ledger.list_workers(run.run_id, runs_root=tmp_path)) == 1


def test_concurrent_spawns_respect_the_spawn_and_concurrency_caps(tmp_path, run):
    tasks = [ledger.open_task(run.run_id, f"t{i}", touches=[f"f{i}"], runs_root=tmp_path) for i in range(8)]
    barrier = threading.Barrier(len(tasks))

    def go(task):
        barrier.wait()
        try:
            return _spawn(tmp_path, run.run_id, [task.id], max_workers=3, max_spawns=5).worker_id
        except ledger.SpawnRefused:
            return None
        finally:
            ledger.close_connections(tmp_path)

    with ThreadPoolExecutor(len(tasks)) as pool:
        results = list(pool.map(go, tasks))
    spawned = [r for r in results if r]
    assert len(spawned) == 3  # the concurrency cap binds first: every worker is still STARTING
    assert ledger.get_run(run.run_id, runs_root=tmp_path).spawn_count == 3
    assert sorted(spawned) == sorted(f"w-{run.run_id}-{n}" for n in (1, 2, 3))
    in_progress = [t for t in ledger.list_tasks(run.run_id, runs_root=tmp_path) if t.status == TaskStatus.IN_PROGRESS]
    assert len(in_progress) == 3


# ---------------------------------------------------------------------------
# end_run_checked
# ---------------------------------------------------------------------------


def test_end_run_is_refused_while_anything_is_live_and_accepted_after(tmp_path, run):
    a = ledger.open_task(run.run_id, "A", runs_root=tmp_path)
    ledger.open_task(run.run_id, "still pending", runs_root=tmp_path)
    worker = _spawn(tmp_path, run.run_id, [a.id])
    with pytest.raises(ledger.EndRunRefused) as refused:
        ledger.end_run_checked(run.run_id, source=TOOL, runs_root=tmp_path)
    assert worker.worker_id in refused.value.reason and a.id in refused.value.reason
    assert ledger.get_run(run.run_id, runs_root=tmp_path).status == RunStatus.ACTIVE

    _stop_worker(tmp_path, run.run_id, worker)
    ended = ledger.end_run_checked(run.run_id, reason="all merged", source=TOOL, runs_root=tmp_path)
    assert ended.status == RunStatus.DONE and ended.closed_at is not None
    assert ledger.get_run(run.run_id, runs_root=tmp_path) == ended
    assert any("all merged" in e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path))
    with pytest.raises(ledger.EndRunRefused, match="already ended"):
        ledger.end_run_checked(run.run_id, source=TOOL, runs_root=tmp_path)


def test_end_run_failed_goes_to_failed_and_checks_the_source(tmp_path, run):
    with pytest.raises(ledger.IllegalTransition):
        ledger.end_run_checked(run.run_id, source=USER, runs_root=tmp_path)  # DONE is tool-only
    assert ledger.end_run_checked(run.run_id, failed=True, source=USER, runs_root=tmp_path).status == RunStatus.FAILED


def test_a_closing_task_blocks_end_run(tmp_path, run):
    a = ledger.open_task(run.run_id, "A", runs_root=tmp_path)
    worker = _spawn(tmp_path, run.run_id, [a.id])
    ledger.transition(run.run_id, "worker", [worker.worker_id], expect=WorkerState.STARTING,
                      to=WorkerState.WORKING, source=TransitionSource.PROCESS, runs_root=tmp_path)
    ledger.transaction(run.run_id, [
        {"kind": "task", "ids": [a.id], "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CLOSING},
        {"kind": "worker", "ids": [worker.worker_id], "expect": WorkerState.WORKING, "to": WorkerState.CLOSING},
    ], source=TOOL, runs_root=tmp_path)
    with pytest.raises(ledger.EndRunRefused, match="closing"):
        ledger.end_run_checked(run.run_id, source=TOOL, runs_root=tmp_path)


# ---------------------------------------------------------------------------
# Decision 5: mail from `system`
# ---------------------------------------------------------------------------


def test_system_may_send_mail_but_never_receive_it(tmp_path, run):
    mail = ledger.file_mail(run.run_id, "system", "orchestrator", "notice", "w-1 closed", runs_root=tmp_path)
    assert mail.from_ == "system" and mail.hops == 0
    with pytest.raises(ledger.LedgerError):
        ledger.file_mail(run.run_id, "orchestrator", "system", "note", "hi", runs_root=tmp_path)


def test_system_mail_is_exempt_from_the_rate_cap_but_not_the_unread_cap(tmp_path, run, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_cap", 2)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", 4)
    for i in range(4):
        filed = ledger.file_mail(run.run_id, "system", "orchestrator", "notice", f"n{i}", runs_root=tmp_path)
        assert isinstance(filed, MailRecord)
    refused = ledger.file_mail(run.run_id, "system", "orchestrator", "notice", "one too many", runs_root=tmp_path)
    assert isinstance(refused, ledger.MailRefusal) and "unread cap" in refused.reason

    # A worker still meets the rate cap (to its own recipient, well under the unread cap).
    wid = f"w-{run.run_id}-1"
    ledger.file_mail(run.run_id, "orchestrator", wid, "note", "1", runs_root=tmp_path)
    ledger.file_mail(run.run_id, "orchestrator", wid, "note", "2", runs_root=tmp_path)
    limited = ledger.file_mail(run.run_id, "orchestrator", wid, "note", "3", runs_root=tmp_path)
    assert isinstance(limited, ledger.MailRefusal) and "rate cap" in limited.reason


def test_request_ids_are_per_run_and_checked(tmp_path, run):
    other = ledger.open_run("other", repo="C:/repo", base_branch="main", runs_root=tmp_path)
    a = ledger.open_task(run.run_id, "A", runs_root=tmp_path)
    b = ledger.open_task(other.run_id, "B", runs_root=tmp_path)
    _spawn(tmp_path, run.run_id, [a.id], request_id="r")
    assert _spawn(tmp_path, other.run_id, [b.id], request_id="r").worker_id == f"w-{other.run_id}-1"
    with pytest.raises(ledger.LedgerError):
        _spawn(tmp_path, run.run_id, [a.id], request_id="  ")
    raw = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        rows = raw.execute("SELECT run_id, kind, result FROM requests ORDER BY run_id").fetchall()
    finally:
        raw.close()
    assert [(r[0], r[1], json.loads(r[2])) for r in rows] == [
        (run.run_id, "spawn", {"worker_id": f"w-{run.run_id}-1"}),
        (other.run_id, "spawn", {"worker_id": f"w-{other.run_id}-1"}),
    ]
