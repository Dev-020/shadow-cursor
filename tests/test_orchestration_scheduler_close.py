"""
#038 O4a step D3: finish / retry_close and each close outcome as mail, notices and notifications;
the stop, the process exit and the turn cap deferred during a close; finalize (FINISHING ->
CLOSED); deliver, unread_summary and current_trigger; redirect and rebrief; the orchestrator's
port; and a full scripted lifecycle. Fake ports and fake worktree operations only: no Qt, no git,
no CLI (the real-git and real-session tests are in test_orchestration_scheduler_git.py).

Run: python -m pytest tests/test_orchestration_scheduler_close.py
"""

import dataclasses
import os
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, planner, worktree
from src.orchestration.models import RunStatus, TaskStatus, TransitionSource, WorkerState
from src.orchestration.scheduler import _CLOSE_NEXT_STEP, Scheduler, SchedulerError
from scheduler_test_helpers import FakePort, FakePortFactory, FakeWorktreeOps, ScriptedClose, wait_until

pytestmark = pytest.mark.medium

USER = TransitionSource.USER

CloseResult = worktree.CloseResult
SHA = "c0ffee" + "0" * 34


def _make(tmp_path, **config):
    ops = FakeWorktreeOps(tmp_path / "wt")
    ports = FakePortFactory()
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, **config)
    sched = Scheduler(runs_root=tmp_path, config=cfg, port_factory=ports, ops=ops, worktree_root=tmp_path / "wt")
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return SimpleNamespace(sched=sched, ops=ops, ports=ports, root=tmp_path, repo=repo, cfg=cfg)


@pytest.fixture
def env(tmp_path):
    e = _make(tmp_path)
    yield e
    e.sched.shutdown()
    e.sched.drain(5)


@pytest.fixture
def make_env(tmp_path, request):
    """An env with a non-default config, shut down at the end of the test."""

    def _build(**config):
        e = _make(tmp_path, **config)

        def _done():
            e.sched.shutdown()
            e.sched.drain(5)

        request.addfinalizer(_done)
        return e

    return _build


def _run(env):
    return env.sched.start_run("goal", repo=env.repo)


def _task(env, run, title, *, touches=None):
    return ledger.open_task(run.run_id, title, touches=touches or [f"{title}/**"], runs_root=env.root)


def _worker(env, run, wid):
    return ledger.get_worker(run.run_id, wid, runs_root=env.root)


def _task_rec(env, run, tid):
    return ledger.get_task(run.run_id, tid, runs_root=env.root)


def _spawn_started(env, run, task_ids, **kwargs):
    result = env.sched.spawn(run.run_id, task_ids, **kwargs)
    wid = result["worker_id"]
    assert env.sched.drain(5)
    port = env.ports.port(wid)
    port.started()
    assert _worker(env, run, wid).state == WorkerState.WORKING
    return wid, port


def _started_worker(env, *titles):
    run = _run(env)
    tasks = [_task(env, run, t) for t in (titles or ("t",))]
    wid, port = _spawn_started(env, run, [t.id for t in tasks])
    return run, tasks, wid, port


def _notices(env, run):
    return [m for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=env.root) if m.from_ == "system"]


def _notifications(env, run, urgency=None):
    return [n for n in ledger.list_notifications(run.run_id, runs_root=env.root) if urgency in (None, n.urgency)]


def _mail_to(env, run, wid):
    return ledger.list_unread(run.run_id, wid, runs_root=env.root)


def _transitions(env, run, ident):
    prefix = f"{'worker' if ident.startswith('w-') else 'task'} {ident}: "
    return [e.text for e in ledger.list_events(run.run_id, runs_root=env.root) if e.text.startswith(prefix) and "->" in e.text]


def _finish(env, run, wid, *, drain=True):
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}
    if drain:
        assert env.sched.drain(5)


# ---------------------------------------------------------------------------
# The full lifecycle, scripted
# ---------------------------------------------------------------------------


def test_a_full_lifecycle_from_start_run_to_end_run(env):
    run = env.sched.start_run("ship the feature", repo=env.repo)
    [task] = planner.add_tasks(
        run.run_id, [{"label": "T1", "title": "feature", "touches": ["src/**"]}], repo_root=env.repo, runs_root=env.root,
    )
    wid, port = _spawn_started(env, run, [task.id], brief="keep it small")
    port.stream('{"type": "system", "subtype": "init"}')
    port.model_turn()
    port.tool_call("Edit")
    port.stream('{"type": "assistant"}')
    assert _worker(env, run, wid).turns == 1

    env.ops.close_results = [CloseResult("merged", merge_sha=SHA, message=f"close: merged as {SHA}")]
    port.busy = True  # finish_task is called mid-turn
    _finish(env, run, wid)
    [(args, kwargs)] = env.ops.calls_to("close")
    assert args == (run.run_id, wid)
    assert kwargs == {
        "repo": str(env.repo), "runs_root": env.root, "verify_command": env.cfg.verify_command, "allow_protected": False,
    }
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    assert _task_rec(env, run, task.id).status == TaskStatus.COMPLETE
    assert len(port.submitted) == 1  # the outcome waits for the finish_task turn to end

    port.busy = False
    port.turn_ended("finish_task called")
    assert env.sched.drain(5)
    [outcome] = _mail_to(env, run, wid)
    assert outcome.kind == "outcome" and outcome.from_ == "system" and outcome.delivered_at
    assert SHA in outcome.body and "End your turn now" in outcome.body
    assert SHA in port.submitted[-1] and "End your turn now" in port.submitted[-1]  # previewed whole
    assert env.sched.current_trigger(run.run_id, wid) == outcome.id
    assert _worker(env, run, wid).state == WorkerState.FINISHING and not port.stopped

    port.turn_ended("ok, ending")  # the outcome's turn ends -> finalize
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert f"worker {wid}: finishing -> closed (tool)" in _transitions(env, run, wid)
    assert port.stopped
    transcript = env.sched.transcript_path(run.run_id, wid)
    assert transcript.read_text(encoding="utf-8").splitlines() == ['{"type": "system", "subtype": "init"}', '{"type": "assistant"}']
    [(targs, tkwargs)] = env.ops.calls_to("teardown")
    assert targs == (run.run_id, wid)
    assert tkwargs == {"repo": str(env.repo), "runs_root": env.root, "worktree_root": str(env.root / "wt")}
    [closed] = [m for m in _notices(env, run) if "is closed" in m.body]
    assert wid in closed.body and SHA in closed.body and task.id in closed.body

    assert env.sched.end_run(run.run_id) == {"ended": "done"}
    assert ledger.get_run(run.run_id, runs_root=env.root).status == RunStatus.DONE


def test_no_changes_closes_the_same_way(env):
    run, [t], wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult("no_changes", message="nothing new")]
    _finish(env, run, wid)
    assert "nothing to merge" in port.submitted[-1]
    port.turn_ended()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    [closed] = [m for m in _notices(env, run) if "is closed" in m.body]
    assert "nothing to merge" in closed.body


def test_a_cleanup_pending_teardown_is_noticed_and_the_user_told(env):
    run, _, wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult("merged", merge_sha=SHA)]
    env.ops.teardown_result = worktree.TeardownResult("cleanup_pending", message="a file is held open", close_outcome="merged")
    _finish(env, run, wid)
    port.turn_ended()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED  # never an error
    [closed] = [m for m in _notices(env, run) if "is closed" in m.body]
    assert "Cleanup is pending" in closed.body and "held open" in closed.body
    assert any("cleanup is pending" in n.text for n in _notifications(env, run, "info"))


def test_a_kept_teardown_is_noticed(env):
    run, _, wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult("merged", merge_sha=SHA)]
    env.ops.teardown_result = worktree.TeardownResult("kept", message="uncommitted work")
    _finish(env, run, wid)
    port.turn_ended()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert any("claim was kept" in m.body for m in _notices(env, run))


# ---------------------------------------------------------------------------
# finish / retry_close refusals and re-drives
# ---------------------------------------------------------------------------


def test_finish_is_refused_with_stop_requested(env):
    run, _, wid, _ = _started_worker(env)
    ledger.request_stop(run.run_id, wid, source=USER, runs_root=env.root)
    assert "stop requested" in env.sched.finish(run.run_id, wid)["refused"]
    assert "stop requested" in env.sched.retry_close(run.run_id, wid)["refused"]
    assert env.ops.calls_to("close") == [] and env.ops.calls_to("retry_close") == []


def test_finish_is_refused_unless_the_worker_is_working(env):
    run = _run(env)
    t = _task(env, run, "t")
    wid = env.sched.spawn(run.run_id, [t.id])["worker_id"]
    assert env.sched.drain(5)
    assert "starting" in env.sched.finish(run.run_id, wid)["refused"]
    assert env.ops.calls_to("close") == []


def test_finish_while_a_close_is_in_flight_says_already_closing(env):
    run, _, wid, _ = _started_worker(env)
    close = ScriptedClose("merged")
    env.ops.close_results = [close]
    _finish(env, run, wid, drain=False)
    assert close.entered.wait(5)
    assert env.sched.finish(run.run_id, wid) == {"already": "closing"}
    assert env.sched.retry_close(run.run_id, wid) == {"already": "closing"}
    close.gate.set()
    assert env.sched.drain(5)
    assert len(env.ops.calls_to("close")) == 1 and env.ops.calls_to("retry_close") == []


def test_retry_close_after_awaiting_user_re_enters_and_completes(env):
    run, [t], wid, port = _started_worker(env)
    env.ops.close_results = [
        CloseResult("awaiting_user", files=["pytest.ini"], message="the diff touches protected paths"),
        CloseResult("merged", merge_sha=SHA),
    ]
    _finish(env, run, wid)
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert "waiting on the user" in port.submitted[-1] and "Stay idle" in port.submitted[-1]

    assert env.sched.retry_close(run.run_id, wid, allow_protected=True) == {"closing": wid}
    assert env.sched.drain(5)
    [(_, kwargs)] = env.ops.calls_to("retry_close")
    assert kwargs["allow_protected"] is True and kwargs["repo"] == str(env.repo)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    assert _task_rec(env, run, t.id).status == TaskStatus.COMPLETE
    port.turn_ended()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED


# ---------------------------------------------------------------------------
# Each outcome row: the worker's mail, the orchestrator's notice, the user's notify
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["conflicts", "verify_failed", "out_of_scope", "uncommitted", "moved", "merge_failed"])
def test_a_rework_outcome_tells_the_worker_what_to_do_and_the_orchestrator_a_short_line(env, outcome):
    run, [t], wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult(outcome, files=["src/a.py"], message=f"the {outcome} detail")]
    _finish(env, run, wid)
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert _task_rec(env, run, t.id).status == TaskStatus.IN_PROGRESS
    [mail] = _mail_to(env, run, wid)
    assert mail.kind == "outcome" and mail.from_ == "system" and mail.delivered_at
    for part in (outcome, f"the {outcome} detail", "src/a.py", _CLOSE_NEXT_STEP[outcome]):
        assert part in mail.body
    assert mail.body in port.submitted[-1]  # delivered as its next turn, whole
    [notice] = _notices(env, run)
    assert f"close: {outcome} (1 file)" in notice.body and wid in notice.body
    assert _notifications(env, run) == []


@pytest.mark.parametrize("outcome, who", [("awaiting_user", "the user"), ("awaiting_lock", "the merge lock")])
def test_a_waiting_outcome_tells_the_worker_to_stay_idle_and_the_user(env, outcome, who):
    run, _, wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult(outcome, message="blocked here")]
    _finish(env, run, wid)
    [mail] = _mail_to(env, run, wid)
    assert f"waiting on {who}" in mail.body and "Stay idle" in mail.body and "blocked here" in mail.body
    assert mail.body in port.submitted[-1]
    [notice] = _notices(env, run)
    assert outcome in notice.body and "blocked here" in notice.body and "retry_close" in notice.body
    [attention] = _notifications(env, run, "attention")
    assert who in attention.text and wid in attention.text


def test_a_refused_close_notices_the_orchestrator_only(env):
    run, _, wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult("refused", message="close refused: the claim branch does not exist")]
    _finish(env, run, wid)
    assert _mail_to(env, run, wid) == [] and len(port.submitted) == 1
    [notice] = _notices(env, run)
    assert "was refused" in notice.body and "claim branch does not exist" in notice.body
    assert _notifications(env, run) == []


def test_a_close_record_failure_tells_the_worker_to_wait_and_the_user_urgently(env):
    run, [t], wid, port = _started_worker(env)
    failure = worktree.CloseRecordFailed("recording the outcome failed", merge_sha=SHA, tip_sha="a" * 40, base_sha="b" * 40)
    env.ops.close_results = [ScriptedClose("merged", gated=False, raises=failure)]
    _finish(env, run, wid)
    assert _worker(env, run, wid).state == WorkerState.CLOSING  # left for O4b's resume
    assert _task_rec(env, run, t.id).status == TaskStatus.CLOSING
    [mail] = _mail_to(env, run, wid)
    assert mail.kind == "outcome" and "couldn't be recorded" in mail.body and "Wait" in mail.body
    assert mail.body in port.submitted[-1]  # CLOSING with no close in flight: still delivered
    [notice] = _notices(env, run)
    assert "couldn't be recorded" in notice.body and SHA in notice.body
    [urgent] = _notifications(env, run, "urgent")
    assert "recording the outcome failed" in urgent.text


def test_an_unexpected_close_exception_is_reported_urgently(env):
    run, _, wid, port = _started_worker(env)
    env.ops.close_results = [RuntimeError("disk on fire")]
    _finish(env, run, wid)
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert "couldn't be recorded" in _mail_to(env, run, wid)[0].body
    assert "failed unexpectedly" in _notices(env, run)[0].body
    [urgent] = _notifications(env, run, "urgent")
    assert "disk on fire" in urgent.text
    assert env.sched.finish(run.run_id, wid) == {"closing": wid}  # it can be closed again


# ---------------------------------------------------------------------------
# A stop, an exit or the turn cap during CLOSING: deferred to the outcome
# ---------------------------------------------------------------------------


def _closing(env, outcome, **kwargs):
    run, tasks, wid, port = _started_worker(env)
    close = ScriptedClose(outcome, **kwargs)
    env.ops.close_results = [close]
    _finish(env, run, wid, drain=False)
    assert close.entered.wait(5)
    return run, tasks, wid, port, close


def test_a_stop_during_closing_then_merged_is_moot_and_never_cancels(env):
    run, [t], wid, port, close = _closing(env, "merged")
    assert _worker(env, run, wid).state == WorkerState.CLOSING
    assert env.sched.stop_worker(run.run_id, wid, source=USER) == {"deferred": "closing"}
    close.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    assert _task_rec(env, run, t.id).status == TaskStatus.COMPLETE
    assert any("moot" in n.text and "merged" in n.text for n in _notifications(env, run))
    assert not port.stopped and "End your turn now" in port.submitted[-1]

    port.turn_ended()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert _task_rec(env, run, t.id).status == TaskStatus.COMPLETE
    assert not any("cancelled" in text for text in _transitions(env, run, t.id))
    assert env.ops.calls_to("abandon") == []


def test_a_stop_during_closing_then_merge_failed_is_applied_with_its_source(env):
    run, [t], wid, port, close = _closing(env, "merge_failed", message="the merge failed and was aborted")
    assert env.sched.stop_worker(run.run_id, wid, source=USER, reason="wrong idea") == {"deferred": "closing"}
    close.gate.set()
    assert env.sched.drain(5)
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.STOPPED
    assert f"worker {wid}: closing -> working (tool)" in _transitions(env, run, wid)
    assert f"worker {wid}: working -> stopped (user)" in _transitions(env, run, wid)
    task = _task_rec(env, run, t.id)
    assert task.status == TaskStatus.CANCELLED and "wrong idea" in task.outcome
    assert port.stopped and len(env.ops.calls_to("abandon")) == 1
    assert _mail_to(env, run, wid) == []  # a stopped worker gets no outcome mail
    bodies = [m.body for m in _notices(env, run)]
    assert any("merge_failed" in b for b in bodies) and any("stopped (user)" in b for b in bodies)


def test_a_process_exit_during_closing_then_merged_finalizes_with_source_process(env):
    run, [t], wid, port, close = _closing(env, "merged")
    port.exit()
    assert _worker(env, run, wid).state == WorkerState.CLOSING
    close.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert f"worker {wid}: finishing -> closed (process)" in _transitions(env, run, wid)
    assert len(env.ops.calls_to("teardown")) == 1
    assert _mail_to(env, run, wid) == []  # nobody left to tell
    assert any("is closed" in m.body for m in _notices(env, run))
    assert env.ports.ports_for(wid) == [port]  # no restart


def test_a_process_exit_during_closing_then_merge_failed_interrupts(env):
    run, [t], wid, port, close = _closing(env, "merge_failed")
    port.exit("timeout")
    close.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    assert f"worker {wid}: working -> interrupted (process)" in _transitions(env, run, wid)
    assert _task_rec(env, run, t.id).status == TaskStatus.IN_PROGRESS
    [mail] = _mail_to(env, run, wid)  # kept for the re-brief
    assert mail.kind == "outcome" and mail.delivered_at is None
    assert len(port.submitted) == 1
    assert any("interrupted" in m.body and "timed out" in m.body for m in _notices(env, run))
    assert env.ports.ports_for(wid) == [port]


def test_a_stop_during_steps_1_to_3_stops_the_worker_and_disposes_only_after_the_close(env):
    run, [t], wid, port, close = _closing(env, "merged", before_step4=True)
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert env.sched.stop_worker(run.run_id, wid) == {"stopped": wid, "cancelled": [t.id]}
    assert port.stopped
    wait_until(lambda: (run.run_id, wid) in env.sched._pending_disposals)  # noqa: SLF001 -- parked
    assert env.ops.calls_to("abandon") == []
    close.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert _task_rec(env, run, t.id).status == TaskStatus.CANCELLED
    assert len(env.ops.calls_to("abandon")) == 1
    assert any("was refused" in m.body and "compare-and-set" in m.body for m in _notices(env, run))


def test_the_turn_cap_during_closing_is_deferred_and_then_applied_as_policy(make_env):
    env = make_env(worker_max_turns=1)
    run, [t], wid, port, close = _closing(env, "merge_failed")
    port.model_turn()
    wait_until(lambda: _worker(env, run, wid).stop_requested)
    assert _worker(env, run, wid).state == WorkerState.CLOSING
    close.gate.set()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    assert f"worker {wid}: working -> stopped (policy)" in _transitions(env, run, wid)
    assert _task_rec(env, run, t.id).status == TaskStatus.CANCELLED


# ---------------------------------------------------------------------------
# deliver, unread_summary, current_trigger
# ---------------------------------------------------------------------------


def _mail(env, run, to, body, *, kind="note", from_="orchestrator"):
    record = ledger.file_mail(run.run_id, from_, to, kind, body, runs_root=env.root)
    assert not isinstance(record, ledger.MailRefusal), record
    return record


def test_deliver_gives_an_idle_worker_one_turn_with_previews_and_marks_it_delivered(make_env):
    env = make_env(unread_preview_count=2, unread_preview_chars=10)
    run, _, wid, port = _started_worker(env)
    mails = [_mail(env, run, wid, f"message number {i} with a long body") for i in range(3)]
    result = env.sched.deliver(run.run_id, wid)
    assert result == {"delivered": 3, "trigger": mails[-1].id}
    turn = port.submitted[-1]
    assert "3 unread messages (3 new)" in turn
    assert f"{mails[0].id} from orchestrator (note): message nu..." in turn
    assert f"{mails[1].id} from orchestrator (note): message nu..." in turn
    assert mails[2].id not in turn and "1 more new" in turn and "read_mail" in turn
    assert all(m.delivered_at for m in _mail_to(env, run, wid))
    assert env.sched.current_trigger(run.run_id, wid) == mails[-1].id
    assert env.sched.deliver(run.run_id, wid) == {"delivered": 0}
    assert len(port.submitted) == 2


def test_a_busy_workers_mail_waits_for_its_turn_to_end(env):
    run, _, wid, port = _started_worker(env)
    port.busy = True
    _mail(env, run, wid, "look at the parser")
    assert "busy" in env.sched.deliver(run.run_id, wid)["waiting"]
    assert len(port.submitted) == 1 and _mail_to(env, run, wid)[0].delivered_at is None
    port.busy = False
    port.turn_ended()
    assert "look at the parser" in port.submitted[-1]
    assert _mail_to(env, run, wid)[0].delivered_at


def test_a_short_outcome_mail_is_previewed_whole_and_first(env):
    run, _, wid, port = _started_worker(env)
    _mail(env, run, wid, "n" * 400)
    outcome = _mail(env, run, wid, "o" * 1500, kind="outcome", from_="system")
    env.sched.deliver(run.run_id, wid)
    turn = port.submitted[-1]
    assert f"{outcome.id} from system (outcome): {'o' * 1500}" in turn
    assert turn.index(outcome.id) < turn.index("n" * 10)
    assert "n" * 161 not in turn


def test_unread_summary_counts_and_previews_without_delivering(env):
    run, _, wid, port = _started_worker(env)
    port.busy = True
    first = _mail(env, run, wid, "first")
    _mail(env, run, wid, "x" * 500)
    summary = env.sched.unread_summary(run.run_id, wid)
    assert summary["unread"] == 2
    assert summary["previews"][0] == {"id": first.id, "from": "orchestrator", "kind": "note", "preview": "first", "truncated": False}
    assert summary["previews"][1]["truncated"] and len(summary["previews"][1]["preview"]) == 163
    assert all(m.delivered_at is None for m in _mail_to(env, run, wid))


def test_orchestrator_mail_waits_until_an_orchestrator_is_attached_and_ready(env):
    run, _, wid, port = _started_worker(env)
    env.sched.stop_worker(run.run_id, wid, source=USER)  # files a notice to the orchestrator
    [notice] = _notices(env, run)
    assert notice.delivered_at is None

    orch = FakePort(None, None)
    orch.events = env.sched.attach_orchestrator(run.run_id, orch)
    assert orch.submitted == []  # not ready yet
    orch.started()
    assert len(orch.submitted) == 1 and notice.id in orch.submitted[0] and wid in orch.submitted[0]
    assert env.sched.current_trigger(run.run_id, "orchestrator") == notice.id

    orch.busy = True
    t2 = _task(env, run, "t2")
    env.ops.provision_error = worktree.WorktreeError("no base")
    env.sched.spawn(run.run_id, [t2.id])
    assert env.sched.drain(5)
    assert len(orch.submitted) == 1  # busy: the failed-start notice waits
    orch.busy = False
    orch.turn_ended()
    assert len(orch.submitted) == 2 and "failed to start" in orch.submitted[1]


def test_the_orchestrator_port_exiting_notifies_the_user_and_the_run_stays_active(env):
    run, _, wid, _ = _started_worker(env)
    orch = FakePort(None, None)
    orch.events = env.sched.attach_orchestrator(run.run_id, orch, started=True)
    orch.exit()
    [urgent] = _notifications(env, run, "urgent")
    assert "orchestrator" in urgent.text and "not restarted" in urgent.text
    assert ledger.get_run(run.run_id, runs_root=env.root).status == RunStatus.ACTIVE
    env.sched.stop_worker(run.run_id, wid, source=USER)  # a new notice: no session to take it
    assert orch.submitted == []
    assert "no orchestrator session" in env.sched.deliver(run.run_id, "orchestrator")["waiting"]


def test_attach_orchestrator_refuses_an_unknown_run(env):
    with pytest.raises(SchedulerError):
        env.sched.attach_orchestrator("run-0099", FakePort(None, None))


# ---------------------------------------------------------------------------
# redirect and rebrief
# ---------------------------------------------------------------------------


def test_redirect_mails_the_worker_and_delivers_it(env):
    run, _, wid, port = _started_worker(env)
    result = env.sched.redirect(run.run_id, wid, "use the new API instead")
    assert result["delivered"] is True
    [mail] = _mail_to(env, run, wid)
    assert result["mailed"] == mail.id and mail.from_ == "orchestrator" and mail.kind == "note"
    assert "use the new API instead" in port.submitted[-1]
    assert env.ports.ports_for(wid) == [port] and not port.stopped


def test_an_urgent_redirect_kills_and_rebriefs_without_interrupting_or_spawning(env):
    run, [t], wid, old = _started_worker(env)
    old.model_turn(2)
    before = ledger.get_run(run.run_id, runs_root=env.root).spawn_count
    result = env.sched.redirect(run.run_id, wid, "stop that; fix the parser first", urgent=True)
    assert result["redirected"] == "restarted"
    assert env.sched.drain(5)
    assert old.stopped
    new = env.ports.port(wid)
    assert new is not old and new.spec.turns_used == 2 and new.spec.worktree_path == old.spec.worktree_path
    old.exit(force=True)  # the killed port's late exit is ignored
    new.started()
    [brief] = new.submitted
    assert "stopped mid-turn and redirected" in brief and "fix the parser first" in brief and t.id in brief
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.WORKING and worker.turns == 2
    assert not any("interrupted" in text for text in _transitions(env, run, wid))
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == before
    assert len(env.ops.calls_to("provision")) == 1
    [mail] = _mail_to(env, run, wid)
    assert mail.id == result["mailed"] and mail.delivered_at  # carried by the new brief
    new.model_turn()
    assert _worker(env, run, wid).turns == 3


def test_an_urgent_redirect_to_an_interrupted_worker_is_just_mail(env):
    run, _, wid, port = _started_worker(env)
    port.exit()
    result = env.sched.redirect(run.run_id, wid, "when you are back: rebase", urgent=True)
    assert "not applied" in result["urgent"] and result["delivered"] is False
    assert env.ports.ports_for(wid) == [port]


def test_rebrief_restarts_an_interrupted_worker_in_its_worktree(env):
    run, [t], wid, port = _started_worker(env)
    port.model_turn(3)
    port.exit()
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    _mail(env, run, wid, "note while you were down")

    result = env.sched.rebrief(run.run_id, wid, note="try the simpler fix")
    assert result == {"rebriefed": wid, "state": "working"}
    assert env.sched.drain(5)
    [(args, _)] = env.ops.calls_to("adopt")
    assert args == (run.run_id, wid)
    assert len(env.ops.calls_to("provision")) == 1  # not provisioned again
    assert f"worker {wid}: interrupted -> working (tool)" in _transitions(env, run, wid)
    new = env.ports.port(wid)
    assert new is not port and new.spec.turns_used == 3
    new.started()
    [brief] = new.submitted
    assert "You were interrupted" in brief and "try the simpler fix" in brief and "note while you were down" in brief
    assert _worker(env, run, wid).state == WorkerState.WORKING
    assert ledger.get_run(run.run_id, runs_root=env.root).spawn_count == 1


def test_rebrief_is_refused_unless_interrupted(env):
    run, _, wid, _ = _started_worker(env)
    assert "not interrupted" in env.sched.rebrief(run.run_id, wid)["refused"]
    assert env.ops.calls_to("adopt") == []


def test_a_rebrief_whose_session_fails_to_start_is_interrupted_again(env):
    run, _, wid, port = _started_worker(env)
    port.exit()
    env.ports.start_errors[wid] = RuntimeError("claude not found")
    assert env.sched.rebrief(run.run_id, wid)["rebriefed"] == wid
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    assert any("new session failed to start" in m.body and "claude not found" in m.body for m in _notices(env, run))
    assert env.ops.calls_to("abandon") == []  # the worktree stays for another re-brief


# ---------------------------------------------------------------------------
# shutdown
# ---------------------------------------------------------------------------


def test_shutdown_waits_for_a_close_then_changes_no_status(make_env):
    env = make_env(shutdown_close_wait_sec=5.0)
    run, [t], wid, port, close = _closing(env, "merged")
    opener = threading.Timer(0.2, close.gate.set)
    opener.start()
    env.sched.shutdown()  # waits for the close in flight
    opener.join()
    assert env.sched.drain(5)
    assert port.stopped
    # The close's own step 4 moved it to FINISHING; the scheduler finalized nothing after that.
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    port.turn_ended(force=True)
    port.exit(force=True)
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    assert env.ops.calls_to("teardown") == []
    assert env.sched.finish(run.run_id, wid)["refused"] == "the scheduler is shut down"


def test_a_close_that_fails_after_shutdown_is_one_line_and_left_for_resume(make_env, caplog):
    """Live check (2.3): shutdown stops waiting for a close in flight; when that close then fails
    (the interpreter is exiting), the terminal gets one warning line, not a traceback, and the
    close is left for resume with no status change."""
    env = make_env(shutdown_close_wait_sec=0.1)
    run, tasks, wid, port = _started_worker(env)
    gate = threading.Event()

    def failing_close(run_id, worker_id, runs_root):
        gate.wait(5)
        raise RuntimeError("can't create new thread at interpreter shutdown")

    env.ops.close_results = [failing_close]
    _finish(env, run, wid, drain=False)
    env.sched.shutdown()  # gives up waiting after 0.1 s
    with caplog.at_level("DEBUG"):
        gate.set()
        assert env.sched.drain(5)
    records = [r for r in caplog.records if "ended after shutdown" in r.getMessage()]
    assert len(records) == 1 and records[0].levelname == "WARNING" and records[0].exc_info is None
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    # Live-check review (N10): the traceback goes to DEBUG only
    [debug] = [r for r in caplog.records if "after shutdown raised" in r.getMessage()]
    assert debug.levelname == "DEBUG" and debug.exc_info and debug.exc_info[0] is RuntimeError
    assert any("after shutdown; left for resume" in e.text for e in ledger.list_events(run.run_id, runs_root=env.root))
    assert _worker(env, run, wid).state == WorkerState.WORKING


# ---------------------------------------------------------------------------
# Review fixes (O4a fix step F)
# ---------------------------------------------------------------------------


def test_a_late_turn_end_of_the_finish_task_turn_does_not_finalize_during_the_outcome_turn(env):
    """Fix S1: the port's is_busy() goes False before its on_turn_ended reaches the scheduler, so
    the outcome can be delivered while the finish_task turn's end is still in flight. That late
    end must not finalize the worker while the outcome turn runs; the outcome turn's end does."""
    run, [t], wid, port = _started_worker(env)
    port.busy = False  # the finish_task turn already completed inside the port
    env.ops.close_results = [CloseResult("merged", merge_sha=SHA)]
    _finish(env, run, wid)
    assert SHA in port.submitted[-1] and len(port.submitted) == 2  # the outcome turn went out
    port.busy = True  # the outcome turn runs
    port.turn_ended("finish_task called")  # the late end of the finish_task turn
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.FINISHING and not port.stopped
    assert env.ops.calls_to("teardown") == []
    assert len(port.submitted) == 2  # nothing else delivered into the outcome turn

    port.busy = False
    port.turn_ended("ok, ending")  # the outcome turn's own end
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED and port.stopped
    assert f"worker {wid}: finishing -> closed (tool)" in _transitions(env, run, wid)


def test_the_outcome_turn_is_finalized_by_its_sequence_number_even_if_the_port_looks_busy(env):
    """Fix S1: the turn accounting alone recognizes the outcome turn's end (here the port still
    reports busy at that end)."""
    run, [t], wid, port = _started_worker(env)
    port.turn_ended("brief done")  # turn 1 (the brief) ends
    env.ops.close_results = [CloseResult("merged", merge_sha=SHA)]
    _finish(env, run, wid)
    assert SHA in port.submitted[-1]  # turn 2, the outcome
    port.busy = True
    port.turn_ended("ok, ending")
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.CLOSED


def test_a_stop_deferred_during_a_close_that_cannot_be_recorded_stops_the_port_for_resume(env):
    """Fix S2: the close raises CloseRecordFailed (the worker is left CLOSING for O4b's resume)
    while a user stop was deferred. No status changes, but the stop isn't dropped: the port is
    stopped (no disposal) and stop_requested stays; the user is told it is left for resume. A
    repeated stop doesn't claim to wait for a close."""
    run, [t], wid, port = _started_worker(env)
    failure = worktree.CloseRecordFailed("boom", merge_sha=SHA, tip_sha="a" * 40, base_sha="b" * 40)
    close = ScriptedClose("merged", raises=failure)
    env.ops.close_results = [close]
    _finish(env, run, wid, drain=False)
    assert close.entered.wait(5)
    assert env.sched.stop_worker(run.run_id, wid, source=USER, reason="user stop") == {"deferred": "closing"}
    close.gate.set()
    assert env.sched.drain(5)
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.CLOSING and worker.stop_requested
    assert _task_rec(env, run, t.id).status == TaskStatus.CLOSING
    assert port.stopped and env.ops.calls_to("abandon") == []
    assert any("left for resume" in n.text for n in _notifications(env, run))
    assert any("stop (user) while CLOSING" in e.text for e in ledger.list_events(run.run_id, runs_root=env.root))

    before = len(_notifications(env, run))
    assert env.sched.stop_worker(run.run_id, wid, source=USER, reason="again") == {"deferred": "resume"}
    after = [n.text for n in _notifications(env, run)][before:]
    assert after and not any("waits for its close" in x for x in after)
    assert _worker(env, run, wid).state == WorkerState.CLOSING


def test_the_turn_cap_on_a_worker_left_closing_stops_its_port_for_resume(make_env):
    """Fix S2, the turn cap: a worker left CLOSING by a close that couldn't be recorded can still
    run turns; reaching the cap stops its port (no status change) and tells the user once."""
    env = make_env(worker_max_turns=1)
    run, [t], wid, port = _started_worker(env)
    failure = worktree.CloseRecordFailed("boom", merge_sha=None, tip_sha="a" * 40, base_sha="b" * 40)
    env.ops.close_results = [ScriptedClose("merged", gated=False, raises=failure)]
    _finish(env, run, wid)
    assert _worker(env, run, wid).state == WorkerState.CLOSING and not port.stopped
    port.model_turn()
    assert env.sched.drain(5)
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.CLOSING and worker.stop_requested and port.stopped
    cap = [n for n in _notifications(env, run) if "turn cap" in n.text]
    assert len(cap) == 1 and "left for resume" in cap[0].text


def test_the_turn_cap_on_a_finishing_worker_sends_the_user_one_consistent_message(make_env):
    """Fix N3: the cap reached while FINISHING is moot. The user gets one message saying so,
    never "moot" and "is being stopped" together."""
    env = make_env(worker_max_turns=2)
    run, [t], wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult("merged", merge_sha=SHA)]
    port.busy = True  # the outcome waits for the finish_task turn
    _finish(env, run, wid)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    before = len(_notifications(env, run))
    port.model_turn(2)
    assert env.sched.drain(5)
    texts = [n.text for n in _notifications(env, run)][before:]
    assert len(texts) == 1, texts
    assert "turn cap" in texts[0] and "already merged" in texts[0]
    assert not any("being stopped" in x or "was stopped" in x for x in texts)
    assert _worker(env, run, wid).state == WorkerState.FINISHING and not port.stopped


def test_the_turn_cap_on_a_working_worker_says_it_was_stopped(make_env):
    """Fix N3: a cap that stops the worker says so (one notify)."""
    env = make_env(worker_max_turns=1)
    run, [t], wid, port = _started_worker(env)
    port.model_turn()
    assert env.sched.drain(5)
    assert _worker(env, run, wid).state == WorkerState.STOPPED
    [cap] = [n for n in _notifications(env, run) if "turn cap" in n.text]
    assert "was stopped" in cap.text and cap.urgency == "attention"


def test_a_cap_job_queued_before_shutdown_changes_no_status(tmp_path):
    """Fix N1: a background job queued before shutdown() but run after it (a turn-cap stop queued
    behind a slow claim disposal) changes no status."""
    ops = FakeWorktreeOps(tmp_path / "wt")
    ports = FakePortFactory()
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, worker_max_turns=2)
    sched = Scheduler(runs_root=tmp_path, config=cfg, port_factory=ports, ops=ops, worktree_root=tmp_path / "wt",
                      background_threads=1)
    env = SimpleNamespace(sched=sched, ops=ops, ports=ports, root=tmp_path, repo=tmp_path / "repo", cfg=cfg)
    env.repo.mkdir()
    gate, entered = threading.Event(), threading.Event()
    try:
        run = _run(env)
        wa, pa = _spawn_started(env, run, [_task(env, run, "a").id])
        wb, pb = _spawn_started(env, run, [_task(env, run, "b").id])
        real_abandon = ops.abandon

        def slow_abandon(*a, **k):
            entered.set()
            gate.wait(10)
            return real_abandon(*a, **k)

        ops.abandon = slow_abandon
        sched.stop_worker(run.run_id, wa, source=USER)
        assert entered.wait(5)
        pb.model_turn(2)  # the cap job queues behind the disposal
        sched.shutdown()
        gate.set()
        assert sched.drain(5)
        worker = _worker(env, run, wb)
        assert worker.state == WorkerState.WORKING
        assert _task_rec(env, run, worker.task_ids[0]).status == TaskStatus.IN_PROGRESS
    finally:
        gate.set()
        sched.shutdown()
        sched.drain(5)


def test_shutdown_waits_for_a_close_continuation_too(make_env):
    """Fix N1: shutdown() waits for a close's continuation (the outcome's mail, the deferred
    stop), not only for the close itself."""
    env = make_env(shutdown_close_wait_sec=5.0)
    run, [t], wid, port = _started_worker(env)
    env.ops.close_results = [CloseResult("conflicts", files=["a.py"], message="conflict")]
    in_continuation, release = threading.Event(), threading.Event()
    real_after_close = env.sched._after_close

    def slow_after_close(*args):
        in_continuation.set()
        release.wait(10)
        return real_after_close(*args)

    env.sched._after_close = slow_after_close
    _finish(env, run, wid, drain=False)
    assert in_continuation.wait(5)
    opener = threading.Timer(0.2, release.set)
    opener.start()
    env.sched.shutdown()
    opener.join()
    assert release.is_set()
    with env.sched._lock:
        assert not env.sched._outcome_pending  # shutdown() returned only after the continuation


def test_a_stream_line_racing_a_release_does_not_reopen_the_transcript(env):
    """Fix N2: a line already past _on_stream_line's released-check when the release lands must
    not reopen (and leak) the transcript handle; the release stops the port before closing it."""
    run, _, wid, port = _started_worker(env)
    port.stream('{"type": "assistant"}')
    key = (run.run_id, wid)
    live = env.sched._live[key]
    order = []
    real_stop, real_close, real_write = port.stop, env.sched._close_transcript, env.sched._write_transcript

    def stop():
        order.append("stop")
        real_stop()

    def close_transcript(k):
        order.append("close")
        real_close(k)

    def racing_write(k, raw):
        env.sched._release(live, dispose=False)  # lands between the check and the write
        real_write(k, raw)

    port.stop = stop
    env.sched._close_transcript = close_transcript
    env.sched._write_transcript = racing_write
    port.stream('{"type": "result"}', force=True)
    assert key not in env.sched._transcripts
    assert order == ["stop", "close"]
    lines = env.sched.transcript_path(*key).read_text(encoding="utf-8").splitlines()
    assert lines == ['{"type": "assistant"}']


def test_a_rebrief_appends_to_the_transcript_after_a_release(env):
    """Fix N2 keeps decision 11: a re-brief's new session appends to the same transcript."""
    run, _, wid, port = _started_worker(env)
    port.stream('{"n": 1}')
    port.exit()
    assert _worker(env, run, wid).state == WorkerState.INTERRUPTED
    assert env.sched.rebrief(run.run_id, wid)["rebriefed"] == wid
    assert env.sched.drain(5)
    new = env.ports.port(wid)
    assert new is not port
    new.started()
    new.stream('{"n": 2}')
    lines = env.sched.transcript_path(run.run_id, wid).read_text(encoding="utf-8").splitlines()
    assert lines == ['{"n": 1}', '{"n": 2}']


def test_scheduler_close_with_verify_hook_returning_command(env):
    """With a hook returning 'cmd-a', close, retry_close, and close_chore each receive 'cmd-a'."""
    env.sched.set_verify_for(lambda repo: "cmd-a")

    # 1. close
    run, tasks, wid, port = _started_worker(env, "task-1")
    _finish(env, run, wid)
    close_calls = env.ops.calls_to("close")
    assert len(close_calls) == 1
    assert close_calls[0][1]["verify_command"] == "cmd-a"

    # 2. retry_close
    run2, tasks2, wid2, port2 = _started_worker(env, "task-2")
    env.ops.close_results = [CloseResult("awaiting_user", message="need retry")]
    _finish(env, run2, wid2)
    assert env.sched.retry_close(run2.run_id, wid2) == {"closing": wid2}
    assert env.sched.drain(5)
    retry_calls = env.ops.calls_to("retry_close")
    assert len(retry_calls) == 1
    assert retry_calls[0][1]["verify_command"] == "cmd-a"

    # 3. close_chore
    chore = env.sched.open_chore(run.run_id, "test chore")
    assert "chore_id" in chore
    cid = chore["chore_id"]
    assert env.sched.close_chore(run.run_id, cid) == {"closing": cid}
    assert env.sched.drain(5)
    chore_calls = env.ops.calls_to("close_chore")
    assert len(chore_calls) == 1
    assert chore_calls[0][1]["verify_command"] == "cmd-a"


def test_scheduler_close_with_verify_hook_returning_empty_string(env):
    """With a hook returning '', close, retry_close, and close_chore each receive ''."""
    env.sched.set_verify_for(lambda repo: "")

    # 1. close
    run, tasks, wid, port = _started_worker(env, "task-1")
    _finish(env, run, wid)
    close_calls = env.ops.calls_to("close")
    assert len(close_calls) == 1
    assert close_calls[0][1]["verify_command"] == ""

    # 2. retry_close
    run2, tasks2, wid2, port2 = _started_worker(env, "task-2")
    env.ops.close_results = [CloseResult("awaiting_user", message="need retry")]
    _finish(env, run2, wid2)
    assert env.sched.retry_close(run2.run_id, wid2) == {"closing": wid2}
    assert env.sched.drain(5)
    retry_calls = env.ops.calls_to("retry_close")
    assert len(retry_calls) == 1
    assert retry_calls[0][1]["verify_command"] == ""

    # 3. close_chore
    chore = env.sched.open_chore(run.run_id, "test chore")
    cid = chore["chore_id"]
    assert env.sched.close_chore(run.run_id, cid) == {"closing": cid}
    assert env.sched.drain(5)
    chore_calls = env.ops.calls_to("close_chore")
    assert len(chore_calls) == 1
    assert chore_calls[0][1]["verify_command"] == ""


def test_scheduler_close_with_verify_hook_returning_none_refuses_close(env):
    """With a hook returning None, ops aren't called, outcome is awaiting_user with UNTRUSTED_CLOSE text, user notify goes out, and retry_close merges when hook returns cmd-a."""
    from src.orchestration.scheduler import UNTRUSTED_CLOSE
    state = {"cmd": None}
    env.sched.set_verify_for(lambda repo: state["cmd"])

    run, tasks, wid, port = _started_worker(env, "task-untrusted")
    _finish(env, run, wid)

    # Ops close was NOT called
    assert env.ops.calls_to("close") == []

    # Worker stays WORKING, outcome is awaiting_user
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.WORKING

    # Notification went to user naming the repo
    expected_msg = UNTRUSTED_CLOSE.format(repo=str(env.repo))
    notifications = _notifications(env, run, urgency="attention")
    assert len(notifications) >= 1
    assert any(str(env.repo) in n.text and "waiting on the user" in n.text for n in notifications)

    # Notice to orchestrator has UNTRUSTED_CLOSE
    notices = _notices(env, run)
    assert any(expected_msg in n.body for n in notices)

    # Mail to worker has awaiting_user
    mails = _mail_to(env, run, wid)
    assert any("awaiting_user" in m.body and expected_msg in m.body for m in mails)

    # When hook now returns "cmd-a", retry_close reaches ops and merges
    state["cmd"] = "cmd-a"
    env.ops.close_results = [CloseResult("merged", merge_sha=SHA)]
    assert env.sched.retry_close(run.run_id, wid) == {"closing": wid}
    assert env.sched.drain(5)

    retry_calls = env.ops.calls_to("retry_close")
    assert len(retry_calls) == 1
    assert retry_calls[0][1]["verify_command"] == "cmd-a"
    assert _worker(env, run, wid).state == WorkerState.FINISHING


def test_scheduler_close_with_verify_hook_raising(env):
    """With a hook that raises: refusal as awaiting_user with UNTRUSTED_CLOSE plus exception info."""
    from src.orchestration.scheduler import UNTRUSTED_CLOSE
    def failing_hook(repo):
        raise RuntimeError("database is locked")

    env.sched.set_verify_for(failing_hook)

    run, tasks, wid, port = _started_worker(env, "task-raising")
    _finish(env, run, wid)

    assert env.ops.calls_to("close") == []
    worker = _worker(env, run, wid)
    assert worker.state == WorkerState.WORKING

    expected_part = UNTRUSTED_CLOSE.format(repo=str(env.repo)) + " (its trust couldn't be read: RuntimeError: database is locked)"
    summary = expected_part[:300]
    notices = _notices(env, run)
    assert any(
        summary in n.body
        and str(env.repo) in n.body
        and ("database is locked" not in summary or "database is locked" in n.body)
        for n in notices
    )


def test_scheduler_close_with_no_hook_uses_config_verify_command(env):
    """With no hook set, close uses self.config.verify_command."""
    assert env.sched._verify_for is None

    run, tasks, wid, port = _started_worker(env, "task-default")
    _finish(env, run, wid)

    close_calls = env.ops.calls_to("close")
    assert len(close_calls) == 1
    assert close_calls[0][1]["verify_command"] == env.cfg.verify_command
