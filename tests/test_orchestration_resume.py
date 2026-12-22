"""
#038 O4b step R2: `Scheduler.resume()` and `retry_close`'s recovery of a worker left CLOSING
(brief internal notes, decisions 2-13).

A crash is simulated by abandoning scheduler A **without** `shutdown()` -- its fake ports go silent
and report nothing -- then building scheduler B on the same runs root with a fresh port factory and
calling `resume()`. Fakes only (no git, no CLI): `FakeWorktreeOps` scripts `is_merged`,
`is_ancestor` and the primary-tree step; `FakeProcessOps` the process identities and kills.
Run: python -m pytest tests/test_orchestration_resume.py
"""

import dataclasses
import os
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, worktree
from src.orchestration.models import (
    ApprovalStatus,
    CloseIntent,
    MailRecord,
    RunStatus,
    TaskStatus,
    TransitionSource,
    WorkerState,
)
from src.orchestration.scheduler import Scheduler
from scheduler_test_helpers import (
    FakePortFactory,
    FakeProcessOps,
    FakeWorktreeOps,
    ScriptedClose,
    step4_enter,
    step4_leave,
    wait_until,
)

pytestmark = pytest.mark.medium

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER
POLICY = TransitionSource.POLICY
PROCESS = TransitionSource.PROCESS

CloseResult = worktree.CloseResult

TIP = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40


class Crash(BaseException):
    """What the app dying in the middle of resume looks like to the test: it isn't an Exception,
    so nothing in the scheduler catches it."""


# ---------------------------------------------------------------------------
# Helpers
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
    """Builds schedulers on one runs root: A "before the crash", B (and C) "after". A crashed one
    is simply abandoned: never shut down during the test, its ports never driven again."""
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


def _run(env, titles=("t",)):
    run = env.sched.start_run("goal", repo=env.repo)
    tasks = [ledger.open_task(run.run_id, t, touches=[f"{t}/**"], runs_root=env.root) for t in titles]
    return run, tasks


def _spawn(env, run, tasks, *, brief="", pid=None, identity=None):
    wid = f"w-{run.run_id}-{ledger.get_run(run.run_id, runs_root=env.root).spawn_count + 1}"
    if pid is not None:
        env.ports.pids[wid] = pid
        if identity is not None:
            env.procs.identities[pid] = identity
    got = env.sched.spawn(run.run_id, [t.id for t in tasks], brief=brief)
    assert got["worker_id"] == wid
    assert env.sched.drain(5)
    port = env.ports.port(wid)
    port.started()
    assert _worker(env, run, wid).state == WorkerState.WORKING
    return wid, port


def _started(env, titles=("t",), **kwargs):
    run, tasks = _run(env, titles)
    wid, port = _spawn(env, run, tasks, **kwargs)
    return run, tasks, wid, port


def _worker(env, run, wid):
    return ledger.get_worker(run.run_id, wid, runs_root=env.root)


def _task(env, run, tid):
    return ledger.get_task(run.run_id, tid, runs_root=env.root)


def _events(env, run, wid=None):
    return [e.text for e in ledger.list_events(run.run_id, runs_root=env.root) if wid is None or e.worker_id == wid]


def _transitions(env, run, wid):
    """The worker's recorded status transitions, in order."""
    prefix = f"worker {wid}: "
    return [t[len(prefix):] for t in _events(env, run, wid) if t.startswith(prefix) and " -> " in t]


def _notices(env, run):
    return [m.body for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=env.root) if m.from_ == "system"]


def _notifications(env, run, urgency=None):
    return [n for n in ledger.list_notifications(run.run_id, runs_root=env.root) if urgency in (None, n.urgency)]


def _mail(env, run, to, body, *, kind="note", from_="orchestrator"):
    record = ledger.file_mail(run.run_id, from_, to, kind, body, runs_root=env.root)
    assert isinstance(record, MailRecord), record
    return record


def _record_intent(env, run, wid, *, tip=TIP, base_sha=BASE, base_ref="main"):
    """Close step 2's intent on every task of the worker (while IN_PROGRESS), as worktree.close records it."""
    worker = _worker(env, run, wid)
    ledger.transaction(
        run.run_id,
        [{"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.IN_PROGRESS,
          "fields": {"close_intent": CloseIntent(branch=worker.branch, tip_sha=tip, base_ref=base_ref, base_sha=base_sha)}}],
        source=TOOL, runs_root=env.root,
    )


def _closing(env, run, wid, **intent):
    """The crash point "after the intent, inside close step 4": tasks and worker CLOSING."""
    _record_intent(env, run, wid, **intent)
    assert step4_enter(run.run_id, wid, env.root) is None


def _resume(env, **kwargs):
    report = env.sched.resume(**kwargs)
    assert env.sched.drain(5)
    return report


def _entry(report, run):
    return report["runs"][run.run_id]


# ---------------------------------------------------------------------------
# WORKING at the crash: interrupted, then re-briefed (decisions 3, 4, 7, 11)
# ---------------------------------------------------------------------------


def test_a_working_worker_is_interrupted_and_rebriefed_with_its_mail(envs):
    a = envs()
    run, [t], wid, port = _started(a, brief="use the public API only")
    read = _mail(a, run, wid, "answer: keep the old flag")
    ledger.mark_read(run.run_id, wid, read.id, runs_root=a.root)
    delivered = _mail(a, run, wid, "redirect: also update the docs")
    ledger.mark_delivered(run.run_id, wid, delivered.id, runs_root=a.root)
    fresh = _mail(a, run, wid, "one more thing")

    b = envs()  # the crash: A is abandoned
    report = _resume(b)
    entry = _entry(report, run)
    assert entry["workers"] == {wid: "rebriefed"}
    assert _worker(b, run, wid).state == WorkerState.WORKING
    assert _transitions(b, run, wid)[-2:] == ["working -> interrupted (process)", "interrupted -> working (tool)"]
    [(args, kwargs)] = b.ops.calls_to("adopt")
    assert args == (run.run_id, wid)
    assert b.ops.calls_to("provision") == []  # the existing worktree, not a new one

    new = b.ports.port(wid)
    assert new is not port and new.spec.brief == "use the public API only"
    new.started()
    [brief] = new.submitted
    assert "The app restarted while you were working" in brief
    assert "finish_task again" not in brief  # no close was reverted
    # Decision 11: every mail with read_at null (delivered before the crash or not), plus the
    # orchestrator's already-read mail under its own heading.
    assert delivered.id in brief and fresh.id in brief
    assert "already read" in brief and "keep the old flag" in brief
    # No mail row changed except that the new brief delivered what it carried.
    assert [m.id for m in ledger.list_unread(run.run_id, wid, runs_root=b.root)] == [delivered.id, fresh.id]

    assert isinstance(entry["orchestrator_brief"], str) and wid in entry["orchestrator_brief"]
    assert "re-briefed" in entry["orchestrator_brief"]
    [note] = [n for n in _notifications(b, run) if "resumed after the app restarted" in n.text]
    assert note.urgency == "info" and "1 worker(s) re-briefed" in note.text


def test_a_worker_interrupted_before_the_crash_is_left_interrupted(envs):
    """Decision 4: its process death was already reported; re-brief or stop is the orchestrator's."""
    a = envs()
    run, [t], wid, port = _started(a)
    port.exit()
    assert a.sched.drain(5)
    assert _worker(a, run, wid).state == WorkerState.INTERRUPTED

    b = envs()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "left_interrupted"}
    assert _worker(b, run, wid).state == WorkerState.INTERRUPTED
    assert b.ports.ports == [] and b.ops.calls_to("adopt") == []
    assert "left interrupted" in _entry(report, run)["orchestrator_brief"]


def test_a_worktree_that_cannot_be_adopted_is_left_interrupted_and_the_user_told_once(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    b = envs()
    b.ops.adopt_error = worktree.WorktreeError("branch claim/x has no active worktree")
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "left_interrupted"}
    assert _worker(b, run, wid).state == WorkerState.INTERRUPTED
    assert any("couldn't be re-briefed" in n for n in _notices(b, run))
    attention = [n for n in _notifications(b, run, "attention") if n.text.startswith(f"Worker {wid} couldn't be resumed")]
    assert len(attention) == 1
    assert _worker(b, run, wid).resume_mark == "left"  # structured, not read from event text
    [summary_note] = [n for n in _notifications(b, run) if "resumed after the app restarted" in n.text]
    assert summary_note.urgency == "attention"

    # Resume again (the worktree is still missing): the worker is left to the orchestrator now,
    # with no second notice or notify.
    before_notices, before_notes = len(_notices(b, run)), len(_notifications(b, run))
    c = envs()
    again = _resume(c)
    assert _entry(again, run)["workers"] == {wid: "left_interrupted"}
    assert c.ops.calls_to("adopt") == []
    assert len(_notices(c, run)) == before_notices and len(_notifications(c, run)) == before_notes


def test_the_turn_cap_stops_instead_of_rebriefing(envs):
    a = envs(worker_max_turns=3)
    run, [t], wid, port = _started(a)
    port.model_turn(2)
    b = envs(worker_max_turns=2)
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "stopped"}
    assert _worker(b, run, wid).state == WorkerState.STOPPED
    assert _transitions(b, run, wid)[-1] == "interrupted -> stopped (policy)"
    assert _task(b, run, t.id).status == TaskStatus.CANCELLED
    assert any("turn cap" in n.text for n in _notifications(b, run, "attention"))
    assert b.ports.ports == []


def test_a_worker_of_a_run_that_ended_is_stopped(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    ledger.transition(run.run_id, "run", [run.run_id], expect=RunStatus.ACTIVE, to=RunStatus.CANCELLED,
                      source=USER, runs_root=a.root)
    b = envs()
    report = _resume(b)  # resumed: not ACTIVE, but it has a live worker
    assert _entry(report, run)["workers"] == {wid: "stopped"}
    assert _worker(b, run, wid).state == WorkerState.STOPPED
    assert _transitions(b, run, wid)[-1] == "interrupted -> stopped (tool)"
    assert _task(b, run, t.id).status == TaskStatus.CANCELLED
    assert [a_ for a_, _k in b.ops.calls_to("abandon")] == [(run.run_id, wid)]


def test_a_worker_whose_tasks_all_ended_is_stopped_as_an_anomaly(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    ledger.transition(run.run_id, "task", [t.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.FAILED,
                      source=TOOL, runs_root=a.root)
    b = envs()
    report = _resume(b)
    entry = _entry(report, run)
    assert entry["workers"] == {wid: "stopped"}
    assert any("none of its tasks is open" in x for x in entry["anomalies"])
    assert _worker(b, run, wid).state == WorkerState.STOPPED
    assert any(f"{wid} was stopped at resume" in n for n in _notices(b, run))


# ---------------------------------------------------------------------------
# A persisted stop (decisions 1, 7)
# ---------------------------------------------------------------------------


def test_a_persisted_stop_on_a_closing_worker_without_a_merge_is_applied_with_its_source(envs):
    """§6.1 crash point 5, no merge: STOPPED with the stop's source, tasks CANCELLED, never COMPLETE."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    ledger.request_stop(run.run_id, wid, source=USER, reason="the user changed their mind", runs_root=a.root)
    b = envs()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "stopped"}
    assert _worker(b, run, wid).state == WorkerState.STOPPED
    assert _transitions(b, run, wid)[-3:] == [
        "closing -> working (tool)", "working -> interrupted (process)", "interrupted -> stopped (user)",
    ]
    task = _task(b, run, t.id)
    assert task.status == TaskStatus.CANCELLED and task.outcome == "stopped (user): the user changed their mind"
    assert b.ports.ports == []


def test_a_v2_era_stop_with_no_source_is_applied_as_tool(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    ledger.request_stop(run.run_id, wid, source=USER, runs_root=a.root)
    ledger.close_connections(a.root)
    conn = sqlite3.connect(str(ledger.db_path(a.root)))
    try:  # what a v2 database migrated to v3 holds: the flag, no source or reason
        conn.execute("UPDATE workers SET stop_source = NULL, stop_reason = NULL WHERE worker_id = ?", (wid,))
        conn.commit()
    finally:
        conn.close()
    b = envs()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "stopped"}
    assert _transitions(b, run, wid)[-1] == "interrupted -> stopped (tool)"
    assert _task(b, run, t.id).status == TaskStatus.CANCELLED
    assert any(f"{wid} was stopped at resume" in n for n in _notices(b, run))


# ---------------------------------------------------------------------------
# CLOSING at the crash: the close decision (decisions 3, 6)
# ---------------------------------------------------------------------------


def test_a_closing_worker_whose_merge_exists_is_completed_and_finalized(envs):
    """§6.1 crash point 3: after the merge, before COMPLETE."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    b = envs()
    b.ops.merged[TIP] = MERGE
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    task = _task(b, run, t.id)
    assert task.status == TaskStatus.COMPLETE and task.outcome == "merged"
    assert _worker(b, run, wid).state == WorkerState.CLOSED
    assert _transitions(b, run, wid)[-2:] == ["closing -> finishing (tool)", "finishing -> closed (process)"]
    assert any(f"resume found the merge {MERGE}" in e for e in _events(b, run, wid))
    [(args, kwargs)] = b.ops.calls_to("teardown")
    assert args == (run.run_id, wid) and kwargs["worktree_root"] == str(b.root / "wt")
    assert b.ops.calls_to("is_merged") == [((str(b.repo), "main", TIP), {})]
    assert any(MERGE in n and "closed" in n for n in _notices(b, run))
    assert b.ports.ports == []  # never restarted


def test_a_merged_close_makes_a_persisted_stop_moot(envs):
    """§6.1 crash point 5, with a merge: COMPLETE, the stop moot (the user is told once)."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    ledger.request_stop(run.run_id, wid, source=USER, runs_root=a.root)
    b = envs()
    b.ops.merged[TIP] = MERGE
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    assert _task(b, run, t.id).status == TaskStatus.COMPLETE
    assert "stopped" not in " ".join(_transitions(b, run, wid))
    assert len([n for n in _notifications(b, run) if "is moot" in n.text]) == 1


def test_a_closing_worker_with_nothing_new_completes_as_no_changes(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    b = envs()
    b.ops.ancestors.add((TIP, BASE))
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    task = _task(b, run, t.id)
    assert task.status == TaskStatus.COMPLETE and task.outcome == "no_changes"
    assert b.ops.calls_to("is_ancestor") == [((str(b.repo), TIP, BASE), {})]
    assert any("resume found nothing to merge" in e for e in _events(b, run, wid))


def test_a_closing_worker_without_a_merge_is_reverted_and_rebriefed(envs):
    """§6.1 crash point 2 (without the MERGE_HEAD): tasks IN_PROGRESS, the worker re-briefed with a
    note saying the close didn't complete; a later finish merges exactly once."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    wait_mail = _mail(a, run, wid, "Your close couldn't be recorded. Wait.", kind="outcome", from_="system")
    b = envs()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "rebriefed"}
    assert _task(b, run, t.id).status == TaskStatus.IN_PROGRESS
    assert _transitions(b, run, wid)[-4:] == [
        "working -> closing (tool)", "closing -> working (tool)", "working -> interrupted (process)",
        "interrupted -> working (tool)",
    ]
    # One transaction: the tasks' and the worker's moves are adjacent, with the mark after them.
    events = _events(b, run)
    i = events.index(f"task {t.id}: closing -> in_progress (process)")
    assert events[i + 1:i + 3] == [f"worker {wid}: closing -> working (tool)", f"worker {wid}: working -> interrupted (process)"]
    assert "close did not complete" in events[i + 3]
    assert any("close did not complete" in n for n in _notices(b, run))

    new = b.ports.port(wid)
    new.started()
    [brief] = new.submitted
    assert "The app restarted" in brief and "call finish_task again" in brief
    assert wait_mail.id in brief  # the stale "wait" mail stays unread; the note supersedes it

    b.ops.close_results = [CloseResult("merged", merge_sha=MERGE)]
    assert b.sched.finish(run.run_id, wid) == {"closing": wid}
    assert b.sched.drain(5)
    assert len(b.ops.calls_to("close")) == 1
    assert _task(b, run, t.id).status == TaskStatus.COMPLETE


def test_a_closing_worker_with_no_intent_is_an_anomaly_and_reverted(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    assert step4_enter(run.run_id, wid, a.root) is None  # CLOSING with no recorded intent
    b = envs()
    report = _resume(b)
    entry = _entry(report, run)
    assert entry["workers"] == {wid: "rebriefed"}
    assert any("don't carry one recorded close intent" in x for x in entry["anomalies"])
    assert b.ops.calls_to("is_merged") == []
    assert _task(b, run, t.id).status == TaskStatus.IN_PROGRESS


def test_a_reverted_worker_that_cannot_be_adopted_is_reported_as_reverted(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    b = envs()
    b.ops.adopt_error = worktree.WorktreeError("gone")
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "reverted_to_interrupted"}
    assert _worker(b, run, wid).state == WorkerState.INTERRUPTED
    assert _task(b, run, t.id).status == TaskStatus.IN_PROGRESS


def test_a_revert_cut_short_is_rebriefed_with_the_close_note_by_the_next_resume(envs):
    """The revert writes resume_mark "reverted" in its own transaction: a resume that dies right
    after it (before the re-brief) still owes the worker the note saying its close didn't
    complete, and the next resume gives it -- the close is not reverted twice."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    b = envs()
    b.ops.raise_once["adopt"] = Crash()
    with pytest.raises(Crash):
        b.sched.resume()
    worker = _worker(b, run, wid)
    assert worker.state == WorkerState.INTERRUPTED and worker.resume_mark == "reverted"

    c = envs()
    report = _resume(c)
    assert _entry(report, run)["workers"] == {wid: "rebriefed"}
    assert _transitions(c, run, wid).count("closing -> working (tool)") == 1
    assert c.ops.calls_to("is_merged") == []  # nothing left CLOSING to decide
    new = c.ports.port(wid)
    new.started()
    assert "call finish_task again" in new.submitted[0]
    assert _worker(c, run, wid).resume_mark is None


# ---------------------------------------------------------------------------
# Unknown merged-ness never moves state (triage B)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failing", ["is_merged", "is_ancestor"])
def test_a_close_git_cannot_decide_is_left_closing_untouched(envs, failing):
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    ledger.request_stop(run.run_id, wid, source=USER, reason="enough", runs_root=a.root)
    b = envs()
    b.ops.raise_once[failing] = worktree.WorktreeError("git is broken")
    before = _transitions(b, run, wid)
    report = _resume(b)
    entry = _entry(report, run)
    assert entry["workers"] == {wid: "error"}
    assert any("couldn't tell whether its close merged" in x and "git is broken" in x for x in entry["anomalies"])
    worker = _worker(b, run, wid)
    assert worker.state == WorkerState.CLOSING and worker.stop_requested  # nothing moved
    assert _task(b, run, t.id).status == TaskStatus.CLOSING
    assert _transitions(b, run, wid) == before
    [note] = [n for n in _notifications(b, run) if "resumed after the app restarted" in n.text]
    assert note.urgency == "attention" and "couldn't be checked" in note.text
    assert b.ports.ports == []

    # Once git answers, the next resume settles it: merged, and the stop is moot.
    b.ops.merged[TIP] = MERGE
    again = _resume(b)
    assert _entry(again, run)["workers"] == {wid: "finalized"}
    assert _task(b, run, t.id).outcome == "merged"


def test_retry_close_on_a_close_git_cannot_decide_leaves_it_closing_and_says_so(envs):
    env = envs()
    run, [t], wid, port = _started(env)
    _left_closing(env, run, wid)
    env.ops.raise_once["is_merged"] = worktree.WorktreeError("git is broken")
    assert env.sched.retry_close(run.run_id, wid) == {"recovering": wid}
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSING
    assert _task(env, run, t.id).status == TaskStatus.CLOSING
    assert not port.stopped  # nothing was decided: its session is left as it was
    [notice] = [n for n in _notices(env, run) if n.startswith(f"retry_close's recovery of worker {wid}")]
    assert "couldn't be settled and is left as it was" in notice and "git is broken" in notice
    attention = [n for n in _notifications(env, run, "attention") if "couldn't be checked" in n.text]
    assert len(attention) == 1
    assert (run.run_id, wid) not in env.sched._closing  # noqa: SLF001 -- the reservation is released
    # Once git answers, retry_close settles it.
    env.ops.merged[TIP] = MERGE
    assert env.sched.retry_close(run.run_id, wid) == {"recovering": wid}
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED


def test_retry_close_recovery_holds_the_close_reservation_while_it_runs(envs):
    """Triage C: the recovery serialises with the worker's close handling -- a finish or
    retry_close meanwhile is `already: closing`, and a stop meanwhile is deferred to it and
    applied with its own source once the close is put back."""
    env = envs()
    run, [t], wid, port = _started(env)
    _left_closing(env, run, wid)
    entered, gate = threading.Event(), threading.Event()
    real = env.ops.is_merged

    def gated(repo, base_ref, tip_sha):
        entered.set()
        gate.wait(5)
        return real(repo, base_ref, tip_sha)

    env.ops.is_merged = gated
    assert env.sched.retry_close(run.run_id, wid) == {"recovering": wid}
    assert entered.wait(5)
    assert env.sched.retry_close(run.run_id, wid) == {"already": "closing"}
    assert env.sched.finish(run.run_id, wid) == {"already": "closing"}
    assert env.sched.stop_worker(run.run_id, wid, source=USER, reason="enough") == {"deferred": "closing"}
    gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert _transitions(env, run, wid)[-1] == "interrupted -> stopped (user)"
    assert _task(env, run, t.id).status == TaskStatus.CANCELLED


# ---------------------------------------------------------------------------
# STARTING and FINISHING leftovers (decisions 5, 8)
# ---------------------------------------------------------------------------


def _starting(env, run, tasks, request_id="req-1"):
    """The crash point right after the spawn compare-and-set: the worker STARTING, nothing launched."""
    return ledger.spawn_worker_checked(
        run.run_id, [t.id for t in tasks], engine="claude", max_workers=3, max_spawns=5, wall_clock_sec=3600,
        worktree_path=lambda wid: str(env.root / "wt" / run.run_id / wid), request_id=request_id, brief="b",
        runs_root=env.root,
    )


def test_a_starting_worker_fails_its_tasks_go_back_to_pending_and_a_replayed_spawn_launches_nothing(envs):
    a = envs()
    run, [t] = _run(a)
    worker = _starting(a, run, [t])
    wid = worker.worker_id

    b = envs()
    # Replayed before resume: the recorded worker, as it is, and nothing launched.
    assert b.sched.spawn(run.run_id, [t.id], request_id="req-1") == {"worker_id": wid, "state": "starting"}
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "failed_start"}
    assert _worker(b, run, wid).state == WorkerState.FAILED
    assert _transitions(b, run, wid)[-1] == "starting -> failed (process)"
    task = _task(b, run, t.id)
    assert task.status == TaskStatus.PENDING and task.assignee is None and task.worker_id is None
    assert ledger.get_run(run.run_id, runs_root=b.root).spawn_count == 1  # still counted
    # Never provisioned (triage D): its claim branch was checked, nothing was disposed of, and the
    # notice says there was nothing to clean up rather than that a claim was kept.
    assert [args for args, _ in b.ops.calls_to("branch_exists")] == [(f"claim/{run.run_id}/{wid}",)]
    assert b.ops.calls_to("abandon") == []
    [notice] = [n for n in _notices(b, run) if f"Worker {wid} was still starting" in n]
    assert "nothing to clean up" in notice
    assert not any("claim was kept" in n for n in _notices(b, run))
    # Replayed after resume: the recorded worker's current state; still nothing launched.
    assert b.sched.spawn(run.run_id, [t.id], request_id="req-1") == {"worker_id": wid, "state": "failed"}
    assert b.sched.drain(5)
    assert b.ports.ports == [] and b.ops.calls_to("provision") == []


def test_a_starting_worker_whose_claim_exists_has_it_disposed_of(envs):
    """Triage D: a STARTING leftover that got as far as its claim (a crash during provisioning)
    has the claim disposed of by O4a decision 7; one with work to keep is kept and named."""
    a = envs()
    run, [t] = _run(a)
    wid = _starting(a, run, [t]).worker_id
    b = envs()
    b.ops.branches[f"claim/{run.run_id}/{wid}"] = True
    b.ops.abandon_error = worktree.WorktreeError("worktree has uncommitted changes")
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "failed_start"}
    assert [args for args, _ in b.ops.calls_to("abandon")] == [(run.run_id, wid)]
    assert any(f"Worker {wid}'s claim was kept" in n for n in _notices(b, run))
    assert not any("nothing to clean up" in n for n in _notices(b, run))


def test_a_finishing_worker_is_finalized_without_a_port(envs):
    """§6.1 crash point 4: after COMPLETE, before teardown."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    step4_leave(run.run_id, wid, a.root, "merged")
    b = envs()
    b.ops.teardown_result = worktree.TeardownResult("cleanup_pending", message="a file is held", merge_sha=MERGE)
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    assert _worker(b, run, wid).state == WorkerState.CLOSED
    assert _transitions(b, run, wid)[-1] == "finishing -> closed (process)"
    assert len(b.ops.calls_to("teardown")) == 1 and b.ops.calls_to("is_merged") == []
    assert any("Cleanup is pending" in n for n in _notices(b, run))
    assert b.ports.ports == []


# ---------------------------------------------------------------------------
# Orphaned processes (decision 2) and the primary tree (decision 9)
# ---------------------------------------------------------------------------


def test_orphaned_processes_are_killed_only_when_their_identity_matches(envs):
    a = envs()
    run, tasks = _run(a, titles=("t1", "t2", "t3", "t4"))
    alive, _ = _spawn(a, run, [tasks[0]], pid=101, identity=("alive", 11))
    reused, _ = _spawn(a, run, [tasks[1]], pid=102, identity=("alive", 12))
    unknown, _ = _spawn(a, run, [tasks[2]], pid=103, identity=("alive", 13))

    b = envs()
    b.procs.identities.update({101: ("alive", 11), 102: ("alive", 99), 103: ("unknown", None)})
    states_at_kill = []
    real_kill = b.procs.kill_tree

    def kill_tree(pid):
        states_at_kill.append([_worker(b, run, w).state for w in (alive, reused, unknown)])
        real_kill(pid)

    b.procs.kill_tree = kill_tree
    report = _resume(b)
    entry = _entry(report, run)
    assert b.procs.killed == [101]
    assert states_at_kill == [[WorkerState.WORKING] * 3]  # killed before any worker was touched
    assert _worker(b, run, alive).pid is None
    # Fix step F (S2): a reused PID proves the recorded process gone: cleared, never killed, and
    # an event rather than an anomaly (nothing waits on the user).
    assert (_worker(b, run, reused).pid, _worker(b, run, reused).pid_started) == (None, None)
    assert any("102" in e and "cleared" in e for e in _events(b, run, reused))
    assert not any("102" in x for x in entry["anomalies"])
    assert _worker(b, run, unknown).pid == 103
    assert any("103" in x and "can't be queried" in x for x in entry["anomalies"])
    # Fix step F (S7): the "unknown" one may still be running, so it isn't re-briefed beside it.
    assert entry["workers"] == {alive: "rebriefed", reused: "rebriefed", unknown: "left_interrupted"}
    assert (_worker(b, run, unknown).state, _worker(b, run, unknown).resume_mark) == (WorkerState.INTERRUPTED, "left")
    assert b.ports.ports_for(unknown) == []
    assert any("killed" in e and "101" in e for e in _events(b, run, alive))
    [note] = [n for n in _notifications(b, run) if "resumed after the app restarted" in n.text]
    assert note.urgency == "attention"


def test_a_dead_orphan_pid_is_cleared_and_a_second_resume_does_not_query_it_again(envs):
    a = envs()
    run, [t], wid, _ = _started(a, pid=201, identity=("alive", 21))
    b = envs()  # 201 is dead by now (FakeProcessOps' default)
    _resume(b)
    assert _worker(b, run, wid).pid is None
    assert ("identity", 201) in b.procs.calls and b.procs.killed == []


def test_the_primary_tree_step_runs_once_per_repo_with_the_owned_tips(envs):
    a = envs()
    run1, [t1], w1, _ = _started(a)
    run2, [t2], w2, _ = _started(a)
    _closing(a, run1, w1, tip="d" * 40)
    b = envs()
    b.ops.primary_tree = {
        "merge_lock": "reclaimed", "merge_head": "e" * 40, "merge_head_action": "left", "index_lock": "C:/r/.git/index.lock",
        "reclaimed_records": [{"pid": 4321}],
    }
    report = _resume(b)
    [(args, kwargs)] = b.ops.calls_to("settle_primary_tree")
    assert args == (str(b.repo),)
    assert kwargs == {"owned_tips": ["d" * 40], "chore_runs": [run1.run_id, run2.run_id]}
    for run in (run1, run2):
        entry = _entry(report, run)
        assert "left alone" in entry["repo"]["merge_head"] and "reclaimed" in entry["repo"]["merge_lock"]
        assert "never deleted" in entry["repo"]["index_lock"]
        assert any("reclaimed a stale merge.lock" in e and "4321" in e for e in _events(b, run))
        [note] = [n for n in _notifications(b, run) if "resumed after the app restarted" in n.text]
        assert note.urgency == "attention" and "isn't the app's" in note.text
        assert "What resume found" in entry["orchestrator_brief"]
    # Decision 9: the primary-tree step settles before any worker is reconciled.
    names = [name for name, _a, _k in b.ops.calls]
    assert names.index("settle_primary_tree") < names.index("is_merged")


def test_a_failing_primary_tree_check_is_reported_and_workers_still_resume(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    b = envs()
    b.ops.primary_tree_error = worktree.WorktreeError("not a git repository")
    report = _resume(b)
    entry = _entry(report, run)
    assert any("primary-tree check" in x for x in entry["anomalies"])
    assert entry["workers"] == {wid: "rebriefed"}


# ---------------------------------------------------------------------------
# Approvals (decision 10)
# ---------------------------------------------------------------------------


def test_waiting_approvals_expire_as_denied(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    waiting = ledger.request_approval(run.run_id, "rm -rf build", "clean", wid, runs_root=a.root)
    decided = ledger.request_approval(run.run_id, "ls", "look", wid, runs_root=a.root)
    ledger.resolve_approval(run.run_id, decided, ApprovalStatus.APPROVED, scope="once", runs_root=a.root)
    b = envs()
    report = _resume(b)
    assert _entry(report, run)["approvals_expired"] == [waiting]
    record = ledger.get_approval(run.run_id, waiting, runs_root=b.root)
    assert record.status == ApprovalStatus.DENIED and record.scope is None
    assert ledger.get_approval(run.run_id, decided, runs_root=b.root).status == ApprovalStatus.APPROVED
    assert any(f"approval {waiting} expired at resume" in e for e in _events(b, run))
    assert "expired at resume" in _entry(report, run)["orchestrator_brief"]


# ---------------------------------------------------------------------------
# Which runs, and idempotency (decision 13)
# ---------------------------------------------------------------------------


def test_resume_skips_ended_runs_with_nothing_live_and_honours_run_ids(envs):
    a = envs()
    run1, [t1], w1, _ = _started(a)
    run2, [t2], w2, _ = _started(a)
    run3, _ = _run(a)
    a.sched.stop_run(run3.run_id)  # ended, nothing live
    b = envs()
    report = _resume(b, run_ids=[run2.run_id, run3.run_id])
    assert set(report["runs"]) == {run2.run_id}
    assert _worker(b, run1, w1).state == WorkerState.WORKING  # not resumed: not asked for


def test_resume_twice_changes_nothing_the_second_time(envs):
    a = envs()
    run, tasks = _run(a, titles=("t1", "t2", "t3"))
    w1, _ = _spawn(a, run, [tasks[0]])  # WORKING
    w2, _ = _spawn(a, run, [tasks[1]])
    _closing(a, run, w2)  # CLOSING, merged
    w3, _ = _spawn(a, run, [tasks[2]])
    _closing(a, run, w3, tip="f" * 40)  # CLOSING, not merged
    b = envs()
    b.ops.merged[TIP] = MERGE
    first = _resume(b)
    assert _entry(first, run)["workers"] == {w1: "rebriefed", w2: "finalized", w3: "rebriefed"}
    events, notes = _events(b, run), len(_notifications(b, run))
    mail = len(ledger.list_unread(run.run_id, "orchestrator", runs_root=b.root))

    second = _resume(b)
    assert _entry(second, run)["workers"] == {w1: "skipped_live", w2: "skipped_terminal", w3: "skipped_live"}
    assert _events(b, run) == events  # no transition, no event
    assert len(_notifications(b, run)) == notes  # nothing new to tell the user
    assert len(ledger.list_unread(run.run_id, "orchestrator", runs_root=b.root)) == mail
    assert len(b.ops.calls_to("teardown")) == 1
    assert len(b.ports.ports_for(w1)) == 1 and len(b.ports.ports_for(w3)) == 1


def test_a_crash_in_the_middle_of_resume_converges_on_the_second(envs):
    """The fake ops raise once partway (the app dies during resume): w1 was interrupted by the
    first resume but not yet re-briefed, w2 not reached. A second resume after that crash
    re-briefs w1 (its mark says the crash interrupted it) and settles w2, with no transition
    repeated."""
    a = envs()
    run, tasks = _run(a, titles=("t1", "t2"))
    w1, _ = _spawn(a, run, [tasks[0]])
    w2, _ = _spawn(a, run, [tasks[1]])
    _closing(a, run, w2)
    step4_leave(run.run_id, w2, a.root, "merged")  # FINISHING

    b = envs()
    b.ops.raise_once["adopt"] = Crash()
    with pytest.raises(Crash):
        b.sched.resume()
    assert _worker(b, run, w1).state == WorkerState.INTERRUPTED
    assert _worker(b, run, w2).state == WorkerState.FINISHING
    assert _worker(b, run, w1).resume_mark == "interrupted"  # written with the interruption

    c = envs()  # B is abandoned too
    report = _resume(c)
    assert _entry(report, run)["workers"] == {w1: "rebriefed", w2: "finalized"}
    assert _transitions(c, run, w1).count("working -> interrupted (process)") == 1
    assert _transitions(c, run, w1)[-1] == "interrupted -> working (tool)"
    assert _transitions(c, run, w2).count("finishing -> closed (process)") == 1
    assert _worker(c, run, w1).resume_mark is None  # cleared by INTERRUPTED -> WORKING
    assert len(c.ops.calls_to("teardown")) == 1 and b.ops.calls_to("teardown") == []


# ---------------------------------------------------------------------------
# retry_close's recovery of a worker left CLOSING (decision 13)
# ---------------------------------------------------------------------------


def _left_closing(env, run, wid):
    """A close whose outcome couldn't be recorded: CloseRecordFailed leaves the records CLOSING
    (with the intent the test recorded) and the worker's session running."""
    _record_intent(env, run, wid)
    failure = worktree.CloseRecordFailed("boom", merge_sha=None, tip_sha=TIP, base_sha=BASE)
    env.ops.close_results = [ScriptedClose("merged", gated=False, raises=failure)]
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSING


def test_retry_close_recovers_a_merged_close_left_closing(envs):
    env = envs()
    run, [t], wid, port = _started(env)
    _left_closing(env, run, wid)
    env.ops.merged[TIP] = MERGE
    result = env.sched.retry_close(run.run_id, wid)
    assert result == {"recovering": wid}  # at once: the recovery reads git on the executor (triage C)
    assert env.sched.drain(5)
    [notice] = [n for n in _notices(env, run) if n.startswith(f"retry_close's recovery of worker {wid}")]
    assert "finalized and closed" in notice and "What it found" not in notice
    assert _worker(env, run, wid).state == WorkerState.CLOSED and port.stopped
    assert _task(env, run, t.id).status == TaskStatus.COMPLETE
    assert any(f"retry_close found the merge {MERGE}" in e for e in _events(env, run, wid))
    assert env.ops.calls_to("retry_close") == []  # no close ran: nothing merges again


def test_retry_close_reverts_an_unmerged_close_left_closing_and_rebriefs(envs):
    env = envs()
    run, [t], wid, port = _started(env)
    _left_closing(env, run, wid)
    env.sched._deferred_exits[(run.run_id, wid)] = "exit"  # noqa: SLF001 -- stale, from before
    result = env.sched.retry_close(run.run_id, wid)
    assert result == {"recovering": wid}
    assert env.sched.drain(5)
    assert any(n.startswith(f"retry_close's recovery of worker {wid} from the ledger: re-briefed") for n in _notices(env, run))
    assert port.stopped
    assert _task(env, run, t.id).status == TaskStatus.IN_PROGRESS
    assert _worker(env, run, wid).state == WorkerState.WORKING
    new = env.ports.port(wid)
    assert new is not port
    new.started()
    assert "call finish_task again" in new.submitted[0]
    assert (run.run_id, wid) not in env.sched._deferred_exits  # noqa: SLF001
    assert (run.run_id, wid) not in env.sched._closing  # noqa: SLF001
    # It can close normally again.
    env.ops.close_results = [CloseResult("merged", merge_sha=MERGE)]
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}


def test_retry_close_applies_a_stop_left_for_resume(envs):
    """A stop that arrived while the worker was left CLOSING (`deferred: resume`) left a stale
    cache entry; the recovery pops it and applies the persisted stop with its own source."""
    env = envs()
    run, [t], wid, port = _started(env)
    _left_closing(env, run, wid)
    assert env.sched.stop_worker(run.run_id, wid, source=USER, reason="enough") == {"deferred": "resume"}
    assert (run.run_id, wid) in env.sched._stop_sources  # noqa: SLF001 -- the stale entry
    result = env.sched.retry_close(run.run_id, wid)
    assert result == {"recovering": wid}
    assert env.sched.drain(5)
    assert any(n.startswith(f"retry_close's recovery of worker {wid} from the ledger: stopped") for n in _notices(env, run))
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert _transitions(env, run, wid)[-1] == "interrupted -> stopped (user)"
    task = _task(env, run, t.id)
    assert task.status == TaskStatus.CANCELLED and task.outcome == "stopped (user): enough"
    assert (run.run_id, wid) not in env.sched._stop_sources  # noqa: SLF001


def test_retry_close_on_a_working_worker_is_still_a_close(envs):
    env = envs()
    run, [t], wid, _ = _started(env)
    env.ops.close_results = [CloseResult("merged", merge_sha=MERGE)]
    assert env.sched.retry_close(run.run_id, wid) == {"closing": wid}
    assert env.sched.drain(5)
    assert len(env.ops.calls_to("retry_close")) == 1


# ---------------------------------------------------------------------------
# The close continuation's persisted-stop fallback sends no duplicate notice (R1's race)
# ---------------------------------------------------------------------------


def _race_the_stop_into_the_fallback(env, run, wid, source=USER):
    """Plays R1's race deterministically: the stop's `request_stop` commits after the close left
    `_closing` (so the continuation finds it only on the record), and its caller's own locked
    section comes after that. The caller's part is played by the test's `stop_worker` call after
    the close's continuation has run."""
    sched = env.sched
    real = sched._persisted_stop  # noqa: SLF001

    def persisted(run_id, worker_id):
        ledger.request_stop(run_id, worker_id, source=source, runs_root=env.root)
        return real(run_id, worker_id)

    sched._persisted_stop = persisted  # noqa: SLF001


def test_the_fallback_race_on_a_merged_close_tells_the_user_once(envs):
    env = envs()
    run, [t], wid, _ = _started(env)
    env.ops.close_results = [CloseResult("merged", merge_sha=MERGE)]
    _race_the_stop_into_the_fallback(env, run, wid)
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.FINISHING  # its outcome turn is running
    assert [n for n in _notifications(env, run) if "is moot" in n.text] == []
    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"moot": "merged; finishing"}
    assert len([n for n in _notifications(env, run) if "is moot" in n.text]) == 1


def test_the_fallback_race_on_a_close_left_closing_tells_the_user_once(envs):
    env = envs()
    run, [t], wid, port = _started(env)
    failure = worktree.CloseRecordFailed("boom", merge_sha=None, tip_sha=TIP, base_sha=BASE)
    env.ops.close_results = [ScriptedClose("merged", gated=False, raises=failure)]
    _race_the_stop_into_the_fallback(env, run, wid)
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}
    assert env.sched.drain(5)
    assert [n for n in _notifications(env, run) if "left for resume" in n.text] == []
    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"deferred": "resume"}
    assert len([n for n in _notifications(env, run) if "left for resume" in n.text]) == 1
    assert port.stopped


def test_the_fallback_race_on_a_reverted_close_stops_once(envs):
    env = envs()
    run, [t], wid, _ = _started(env)
    env.ops.close_results = [CloseResult("merge_failed", message="conflict")]
    _race_the_stop_into_the_fallback(env, run, wid)
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"already": "stopped"}
    assert _transitions(env, run, wid).count("working -> stopped (user)") == 1
    assert len([n for n in _notices(env, run) if f"Worker {wid} was stopped" in n]) == 1


# ---------------------------------------------------------------------------
# #038 O4b fix step F: the review's resume findings (S1, S3, S6, S7, N3, N4)
# ---------------------------------------------------------------------------


class _GatedAdopt(FakeWorktreeOps):
    """`adopt` blocks until the test opens `gate` (`entered` is set on entry): a re-brief held
    between adopting the worktree and moving the worker."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.entered = threading.Event()
        self.gate = threading.Event()

    def adopt(self, run_id, worker_id, *, repo=None):
        self.entered.set()
        assert self.gate.wait(10)
        return super().adopt(run_id, worker_id, repo=repo)


def _gated(env):
    env.ops = env.sched.ops = _GatedAdopt(env.root / "wt")
    return env


def test_a_crash_while_disposing_of_a_starting_claim_leaves_it_starting_for_the_next_resume(envs):
    """S1: the claim is disposed of before STARTING -> FAILED, so a crash in between leaves the
    worker STARTING, and the next resume disposes of it (again: idempotent) and fails it, with
    the orchestrator's notice. The other order left a FAILED worker whose claim nobody disposed of."""
    a = envs()
    run, [t] = _run(a)
    got = a.sched.spawn(run.run_id, [t.id])
    assert a.sched.drain(5)
    wid = got["worker_id"]  # provisioned; its process never reported on_started
    assert _worker(a, run, wid).state == WorkerState.STARTING

    b = envs()
    b.ops.raise_once["abandon"] = Crash()
    with pytest.raises(Crash):
        b.sched.resume()
    assert _worker(b, run, wid).state == WorkerState.STARTING
    assert _task(b, run, t.id).status == TaskStatus.IN_PROGRESS

    c = envs()
    report = _resume(c)
    assert _entry(report, run)["workers"] == {wid: "failed_start"}
    assert [args for args, _ in c.ops.calls_to("abandon")] == [(run.run_id, wid)]
    assert _worker(c, run, wid).state == WorkerState.FAILED
    assert _task(c, run, t.id).status == TaskStatus.PENDING
    assert len([n for n in _notices(c, run) if f"Worker {wid} was still starting" in n]) == 1


def test_a_crash_after_a_starting_claim_was_removed_says_nothing_was_left_to_clean_up(envs):
    """S1: the second disposal of a claim the first one removed finds nothing on disk."""
    a = envs()
    run, [t] = _run(a)
    wid = _starting(a, run, [t]).worker_id
    b = envs()
    b.ops.branches[f"claim/{run.run_id}/{wid}"] = False
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "failed_start"}
    assert b.ops.calls_to("abandon") == []
    [notice] = [n for n in _notices(b, run) if f"Worker {wid} was still starting" in n]
    assert "nothing to clean up" in notice


def test_shutdown_during_resumes_rebrief_changes_nothing_and_keeps_the_close_note(envs):
    """S3: `shutdown()` while resume is re-briefing a reverted close. The re-brief registers its
    port before INTERRUPTED -> WORKING, under the lock that sees shutdown begin: after shutdown
    it changes nothing -- the worker stays INTERRUPTED with its "reverted" mark -- resume goes no
    further and notifies nobody, and the next resume's re-brief still says finish_task again."""
    a = envs()
    run, [t], wid, _ = _started(a, brief="build it")
    _closing(a, run, wid)

    b = _gated(envs())
    out = {}
    thread = threading.Thread(target=lambda: out.update(report=b.sched.resume()))
    thread.start()
    assert b.ops.entered.wait(5)
    b.sched.shutdown()
    b.ops.gate.set()
    thread.join(10)
    assert not thread.is_alive()
    worker = _worker(b, run, wid)
    assert (worker.state, worker.resume_mark) == (WorkerState.INTERRUPTED, "reverted")
    assert _transitions(b, run, wid)[-1] == "working -> interrupted (process)"
    assert b.ports.ports == []
    entry = _entry(out["report"], run)
    assert entry["workers"] == {wid: "reverted_to_interrupted"}
    assert any("shut down during resume" in x for x in entry["anomalies"])
    assert not any("resumed after the app restarted" in n.text for n in _notifications(b, run))

    c = envs()
    report = _resume(c)
    assert _entry(report, run)["workers"] == {wid: "rebriefed"}
    new = c.ports.port(wid)
    new.started()
    assert "call finish_task again" in new.submitted[0] and "build it" in new.submitted[0]


def test_shutdown_waits_for_a_rebrief_that_has_registered_its_port(envs):
    """S3: a re-brief past its shutdown check finishes INTERRUPTED -> WORKING and its launch before
    shutdown() closes the executor, so no worker is left WORKING with no launch."""
    env = envs()
    run, [t], wid, port = _started(env)
    port.exit()
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    real = ledger.transition
    entered, gate = threading.Event(), threading.Event()

    def held(run_id, kind, ids, *, expect, to, **kw):
        if kind == "worker" and expect == WorkerState.INTERRUPTED and to == WorkerState.WORKING:
            entered.set()
            assert gate.wait(10)
        return real(run_id, kind, ids, expect=expect, to=to, **kw)

    ledger.transition = held
    try:
        out = {}
        thread = threading.Thread(target=lambda: out.update(got=env.sched.rebrief(run.run_id, wid)))
        thread.start()
        assert entered.wait(5)
        stopper = threading.Thread(target=env.sched.shutdown)
        stopper.start()
        assert wait_until(lambda: not env.sched._accepting)  # noqa: SLF001 -- shutdown has begun
        assert stopper.is_alive()  # ... and waits for the registered re-brief
        gate.set()
        thread.join(10)
        stopper.join(10)
    finally:
        ledger.transition = real
    assert out["got"] == {"rebriefed": wid, "state": "working"}
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.WORKING  # its launch changed no status after shutdown


def test_the_finish_task_again_note_is_read_from_the_ledger_after_a_crash_clears_the_mark(envs):
    """S3: a crash right after a re-brief's INTERRUPTED -> WORKING clears the "reverted" mark. The
    next resume still says finish_task must be called again: the worker's in-progress tasks keep
    the close intent the revert left (checked here), and `is_merged` doesn't find its tip."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    b = envs()
    _resume(b)  # reverted and re-briefed ...
    assert _worker(b, run, wid).state == WorkerState.WORKING and _worker(b, run, wid).resume_mark is None
    task = _task(b, run, t.id)
    assert task.status == TaskStatus.IN_PROGRESS and task.close_intent is not None and task.close_intent.tip_sha == TIP
    # ... and the app died before the new session's first brief.

    c = envs()
    report = _resume(c)
    assert _entry(report, run)["workers"] == {wid: "rebriefed"}
    assert c.ops.calls_to("is_merged") == [((str(c.repo), "main", TIP), {})]
    new = c.ports.port(wid)
    new.started()
    assert "call finish_task again" in new.submitted[0]
    # Only the revert's notice: this resume found no mark, so it sends none of its own.
    assert len([n for n in _notices(c, run) if "close did not complete" in n]) == 1


def test_a_worker_with_no_close_intent_gets_the_plain_resume_note(envs):
    a = envs()
    run, [t], wid, _ = _started(a)
    b = envs()
    _resume(b)
    new = b.ports.port(wid)
    new.started()
    assert "call finish_task again" not in new.submitted[0]
    assert b.ops.calls_to("is_merged") == []


def test_a_stop_during_retry_close_recoverys_rebrief_defers_to_it(envs):
    """S6: the recovery holds the close reservation through decision 7, so a stop while it is
    re-briefing is deferred to it (as to a close) and applied after it; the recovery reports
    what the worker is then -- stopped -- and nobody is told it "couldn't be resumed"."""
    env = _gated(envs())
    run, [t], wid, port = _started(env)
    _closing(env, run, wid)
    assert env.sched.retry_close(run.run_id, wid) == {"recovering": wid}
    assert env.ops.entered.wait(5)  # the close is put back; the re-brief is adopting the worktree
    assert env.sched.stop_worker(run.run_id, wid, source=USER, reason="enough") == {"deferred": "closing"}
    assert env.sched.finish(run.run_id, wid) == {"already": "closing"}
    env.ops.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert _transitions(env, run, wid).count("interrupted -> stopped (user)") == 1
    task = _task(env, run, t.id)
    assert task.status == TaskStatus.CANCELLED and task.outcome == "stopped (user): enough"
    assert env.ports.ports_for(wid) == [port]  # no second session was started
    texts = [n.text for n in _notifications(env, run)]
    assert not any("couldn't be resumed" in x or "couldn't be re-briefed" in x for x in texts)
    [notice] = [n for n in _notices(env, run) if n.startswith(f"retry_close's recovery of worker {wid}")]
    assert "stopped; its tasks were cancelled" in notice and "left interrupted" not in notice
    assert (run.run_id, wid) not in env.sched._closing  # noqa: SLF001
    assert (run.run_id, wid) not in env.sched._recovering  # noqa: SLF001
    assert len(env.ops.calls_to("abandon")) == 1  # the claim disposed of once, after the reservation


def test_a_stop_after_retry_close_recoverys_rebrief_stops_the_new_session(envs):
    """S6: a stop that lands once the recovery has re-briefed the worker, while it still holds the
    reservation, is applied after it to the WORKING worker: its new session is stopped."""
    env = envs()
    run, [t], wid, port = _started(env)
    _closing(env, run, wid)
    real = env.sched._start_relaunch  # noqa: SLF001
    got = {}

    def then_stop(live):
        ok = real(live)
        got["stop"] = env.sched.stop_worker(run.run_id, wid, source=USER)
        return ok

    env.sched._start_relaunch = then_stop  # noqa: SLF001
    assert env.sched.retry_close(run.run_id, wid) == {"recovering": wid}
    assert env.sched.drain(5)
    assert got["stop"] == {"deferred": "closing"}
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert all(p.stopped for p in env.ports.ports_for(wid))
    [notice] = [n for n in _notices(env, run) if n.startswith(f"retry_close's recovery of worker {wid}")]
    assert "stopped; its tasks were cancelled" in notice


def test_a_worker_whose_orphan_may_still_run_is_left_interrupted_not_rebriefed(envs):
    """S7: an orphan positively identified but not killed, or one with no recorded creation time,
    may still be running in the worktree: resume doesn't start a second session beside it. The
    worker is left INTERRUPTED (mark "left"), with an anomaly and a wait on the user; a later
    resume leaves it to the orchestrator."""
    a = envs()
    run, tasks = _run(a, titles=("t1", "t2"))
    failed_kill, _ = _spawn(a, run, [tasks[0]], pid=999, identity=("alive", 5))
    no_time, _ = _spawn(a, run, [tasks[1]], pid=998, identity=("unknown", None))
    assert _worker(a, run, no_time).pid_started is None

    b = envs()
    b.procs.identities.update({999: ("alive", 5), 998: ("alive", 7)})
    b.procs.kill_errors[999] = OSError("Access is denied.")
    report = _resume(b)
    entry = _entry(report, run)
    assert entry["workers"] == {failed_kill: "left_interrupted", no_time: "left_interrupted"}
    for wid in (failed_kill, no_time):
        assert (_worker(b, run, wid).state, _worker(b, run, wid).resume_mark) == (WorkerState.INTERRUPTED, "left")
        assert b.ports.ports_for(wid) == []
        assert any(f"{wid}: not re-briefed" in x for x in entry["anomalies"])
        assert any(f"Worker {wid} was interrupted when the app stopped, but" in n for n in _notices(b, run))
    [note] = [n for n in _notifications(b, run) if "resumed after the app restarted" in n.text]
    assert note.urgency == "attention" and "may still be running" in note.text

    # Once the process is gone, a later resume leaves it to the orchestrator (decision 4).
    c = envs()
    report = _resume(c)
    assert _entry(report, run)["workers"] == {failed_kill: "left_interrupted", no_time: "left_interrupted"}
    assert c.ports.ports == []


def test_a_lost_revert_notice_is_sent_by_the_next_resume(envs):
    """N3: a crash between the revert (mark "reverted") and the orchestrator's "close did not
    complete" notice doesn't lose the notice: the next resume sends it before re-briefing."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)
    real = ledger.file_mail
    fired = []

    def dying(run_id, from_, to, kind, body, **kw):
        if "close did not complete" in body and not fired:
            fired.append(body)
            raise Crash()
        return real(run_id, from_, to, kind, body, **kw)

    b = envs()
    ledger.file_mail = dying
    try:
        with pytest.raises(Crash):
            b.sched.resume()
    finally:
        ledger.file_mail = real
    assert fired and _worker(b, run, wid).resume_mark == "reverted"
    assert not any("close did not complete" in n for n in _notices(b, run))

    c = envs()
    report = _resume(c)
    assert _entry(report, run)["workers"] == {wid: "rebriefed"}
    [notice] = [n for n in _notices(c, run) if "close did not complete" in n]
    assert f"no merge of {TIP}" in notice and t.id in notice


def test_retry_close_recovery_doesnt_say_the_app_restarted(envs):
    """N4: retry_close's recovery (no restart: the orchestrator re-drives a close left CLOSING in
    the same app session) words its re-brief, and a failed re-brief's notify, as its own."""
    env = envs()
    run, [t], wid, old = _started(env)
    _closing(env, run, wid)
    assert env.sched.retry_close(run.run_id, wid) == {"recovering": wid}
    assert env.sched.drain(5)
    new = env.ports.port(wid)
    assert new is not old and old.stopped
    new.started()
    brief = new.submitted[0]
    assert "call finish_task again" in brief and "retry_close" in brief
    assert "The app restarted" not in brief

    env2 = envs()
    run2, [t2], wid2, _ = _started(env2)
    _closing(env2, run2, wid2)
    env2.ops.adopt_error = worktree.WorktreeError("gone")
    assert env2.sched.retry_close(run2.run_id, wid2) == {"recovering": wid2}
    assert env2.sched.drain(5)
    [note] = [n for n in _notifications(env2, run2, "attention") if wid2 in n.text]
    assert "retry_close" in note.text and "restart" not in note.text
    [notice] = [n for n in _notices(env2, run2) if n.startswith(f"retry_close's recovery of worker {wid2}")]
    assert "its close had not merged" in notice



# ---------------------------------------------------------------------------
# may_work_in gate on resume (#056, #067 P2 S2)
# ---------------------------------------------------------------------------


def test_resume_leaves_crashed_worker_interrupted_when_repo_untrusted(envs):
    """When may_work_in returns False for run.repo, a crashed worker is not re-briefed and left interrupted."""
    a = envs()
    run, [t], wid, port = _started(a, brief="fix the bug")

    b = envs()
    report = _resume(b, may_work_in=lambda repo: False)
    entry = _entry(report, run)

    assert entry["workers"] == {wid: "left_interrupted"}
    assert _worker(b, run, wid).state == WorkerState.INTERRUPTED
    assert b.ports.ports == []  # no new port started

    expected_anomaly = f"{wid}: not re-briefed: its repository {run.repo} isn't trusted any more; left interrupted"
    assert any(expected_anomaly in a for a in entry["anomalies"])

    expected_notice = (
        f"Worker {wid} was interrupted when the app stopped, but its repository {run.repo} isn't "
        "trusted any more, so it was not re-briefed. It is left interrupted: trust the repository "
        "again, or stop the worker."
    )
    assert any(expected_notice in n for n in _notices(b, run))


def test_resume_rebriefs_trusted_while_leaving_untrusted_interrupted(envs):
    """may_work_in re-briefs workers in trusted repos and leaves untrusted ones interrupted."""
    a = envs()
    run1, tasks1, wid1, _ = _started(a, brief="task in repo 1")

    # Second run with different repo
    run2 = a.sched.start_run("goal 2", repo="C:/untrusted/repo2")
    tasks2 = [ledger.open_task(run2.run_id, "t2", touches=["t2/**"], runs_root=a.root)]
    wid2, _ = _spawn(a, run2, tasks2, brief="task 2")

    b = envs()
    # Trust only run1's repo
    report = _resume(b, may_work_in=lambda repo: str(repo) == str(run1.repo))

    assert _entry(report, run1)["workers"][wid1] == "rebriefed"
    assert _entry(report, run2)["workers"][wid2] == "left_interrupted"

    assert _worker(b, run1, wid1).state == WorkerState.WORKING
    assert _worker(b, run2, wid2).state == WorkerState.INTERRUPTED


def test_resume_reverted_close_leaves_worker_interrupted_when_repo_untrusted(envs):
    """A close that didn't complete in an untrusted repo is reverted_to_interrupted and not re-briefed."""
    a = envs()
    run, [t], wid, _ = _started(a)
    _closing(a, run, wid)

    b = envs()
    report = _resume(b, may_work_in=lambda repo: False)
    entry = _entry(report, run)

    assert entry["workers"] == {wid: "reverted_to_interrupted"}
    assert _worker(b, run, wid).state == WorkerState.INTERRUPTED
    assert b.ports.ports == []
