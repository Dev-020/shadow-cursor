"""
planner.py -- the Orchestrator Agent's task store (#038 Phase O2, plan §4 Component B). No Qt, no
CLI, no model calls needed. Run: python -m pytest tests/test_orchestration_planner.py
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from ledger_test_helpers import close_task_for_tests
from src.orchestration import ledger, planner
from src.orchestration.models import TaskStatus, TransitionSource

pytestmark = pytest.mark.medium

TOOL = TransitionSource.TOOL


@pytest.fixture
def run(tmp_path):
    return ledger.open_run("goal", runs_root=tmp_path)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    return root


def _wid(run_id: str, n: int = 1) -> str:
    return f"w-{run_id}-{n}"


def _spawn_worker(run_id, worker_id, task_ids, runs_root):
    """Stands in for O4a's spawn compare-and-set (not built yet): creates a worker and moves its
    tasks PENDING -> IN_PROGRESS with an assignee, the same shape spawn() will produce."""
    ledger.transition(
        run_id, "worker", [worker_id], expect=None, to=ledger.WorkerState.STARTING,
        source=TOOL, name=worker_id, role="author", task_ids=list(task_ids), runs_root=runs_root,
    )
    for task_id in task_ids:
        ledger.transition(
            run_id, "task", [task_id], expect=TaskStatus.PENDING, to=TaskStatus.IN_PROGRESS,
            source=TOOL, worker_id=worker_id, assignee=worker_id, runs_root=runs_root,
        )


# ---------------------------------------------------------------------------
# add_tasks: batch remapping, dependencies on existing tasks, one plan event per batch
# ---------------------------------------------------------------------------


def test_add_tasks_remaps_local_labels_to_allocated_ids(run, repo, tmp_path):
    records = planner.add_tasks(
        run.run_id,
        [
            {"label": "T1", "title": "first", "touches": ["src/a.py"]},
            {"label": "T2", "title": "second", "depends_on": ["T1"], "touches": ["src/b.py"]},
            {"label": "T3", "title": "third", "depends_on": ["T1", "T2"]},
        ],
        repo_root=repo, runs_root=tmp_path,
    )
    by_title = {r.title: r for r in records}
    assert [r.id for r in records] == ["TASK-001", "TASK-002", "TASK-003"]
    assert by_title["second"].depends_on == [by_title["first"].id]
    assert set(by_title["third"].depends_on) == {by_title["first"].id, by_title["second"].id}
    assert all(r.status == TaskStatus.PENDING for r in records)


def test_add_tasks_accepts_a_dependency_on_an_existing_task(run, repo, tmp_path):
    base = ledger.open_task(run.run_id, "base", runs_root=tmp_path)
    [dependent] = planner.add_tasks(
        run.run_id, [{"label": "T1", "title": "dependent", "depends_on": [base.id]}],
        repo_root=repo, runs_root=tmp_path,
    )
    assert dependent.depends_on == [base.id]


def test_add_tasks_writes_order_independent_of_batch_list_order(run, repo, tmp_path):
    """The batch is given with T2 (which depends on T1) listed first; add_tasks() must still
    allocate T1 before T2 so the dependency can be remapped to a real, already-existing id."""
    records = planner.add_tasks(
        run.run_id,
        [
            {"label": "T2", "title": "second", "depends_on": ["T1"]},
            {"label": "T1", "title": "first"},
        ],
        repo_root=repo, runs_root=tmp_path,
    )
    by_title = {r.title: r for r in records}
    assert by_title["second"].depends_on == [by_title["first"].id]


def test_add_tasks_logs_exactly_one_plan_event_per_batch(run, repo, tmp_path):
    before = len(ledger.list_events(run.run_id, runs_root=tmp_path))
    records = planner.add_tasks(
        run.run_id,
        [{"label": "T1", "title": "first"}, {"label": "T2", "title": "second", "depends_on": ["T1"]}],
        repo_root=repo, runs_root=tmp_path,
    )
    events = ledger.list_events(run.run_id, runs_root=tmp_path)
    plan_events = [e for e in events if e.category == "plan"]
    assert len(events) == before + 1
    assert len(plan_events) == 1
    assert f"T1->{records[0].id}" in plan_events[0].text
    assert f"T2->{records[1].id}" in plan_events[0].text


# ---------------------------------------------------------------------------
# add_tasks: validation refusals, each writing nothing
# ---------------------------------------------------------------------------


def _assert_nothing_written(run_id, tmp_path, before_ids):
    after_ids = {t.id for t in ledger.list_tasks(run_id, runs_root=tmp_path)}
    assert after_ids == before_ids


def test_add_tasks_refuses_a_duplicate_label(run, repo, tmp_path):
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id,
            [{"label": "T1", "title": "a"}, {"label": "T1", "title": "b"}],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_a_dangling_dependency(run, repo, tmp_path):
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "a", "depends_on": ["TASK-999"]}],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_a_cycle_within_the_batch(run, repo, tmp_path):
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id,
            [
                {"label": "A", "title": "a", "depends_on": ["B"]},
                {"label": "B", "title": "b", "depends_on": ["A"]},
            ],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_a_cycle_through_existing_tasks(run, repo, tmp_path):
    """Only reachable by rigging the ledger directly (real add_tasks() usage can never produce an
    existing task whose depends_on points at a not-yet-allocated id) -- see
    planner._topological_order_for_batch()'s docstring. Rigs `existing` (TASK-001) to depend on
    TASK-002, the id add_tasks()'s own predicted-id pass computes for the batch's only task."""
    existing = ledger.open_task(run.run_id, "existing", runs_root=tmp_path)
    ledger.transaction(
        run.run_id, [{"kind": "task", "ids": [existing.id], "fields": {"depends_on": ["TASK-002"]}}],
        source=TOOL, runs_root=tmp_path,
    )
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "t1", "depends_on": [existing.id]}],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_a_touches_glob_that_escapes_via_dotdot(run, repo, tmp_path):
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "a", "touches": ["../outside.py"]}],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_an_absolute_path_touches_glob(run, repo, tmp_path):
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    outside = tmp_path / "elsewhere" / "file.py"
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "a", "touches": [str(outside)]}],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_a_drive_relative_touches_glob(run, repo, tmp_path):
    """"C:foo" -- drive-relative, not repo-relative -- is the gap the old planner
    (git show ea88900:src/orchestration/planner.py) left open."""
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "a", "touches": ["C:foo"]}],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_a_batch_over_the_configured_bound(run, repo, tmp_path, monkeypatch):
    from src.config import ORCHESTRATION_CONFIG
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "max_plan_tasks", 2)
    before = {t.id for t in ledger.list_tasks(run.run_id, runs_root=tmp_path)}
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id,
            [{"label": f"T{i}", "title": f"t{i}"} for i in range(3)],
            repo_root=repo, runs_root=tmp_path,
        )
    _assert_nothing_written(run.run_id, tmp_path, before)


def test_add_tasks_refuses_an_empty_batch(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(run.run_id, [], repo_root=repo, runs_root=tmp_path)


# ---------------------------------------------------------------------------
# amend_task: append-only notes, PENDING-only depends_on/touches, terminal refusal,
# IN_PROGRESS files exactly one mail to the assignee
# ---------------------------------------------------------------------------


def test_amend_task_note_is_appended_never_overwritten(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    once = planner.amend_task(run.run_id, task.id, note="first note", runs_root=tmp_path)
    twice = planner.amend_task(run.run_id, task.id, note="second note", runs_root=tmp_path)
    assert len(twice.amendments) == 2
    assert twice.amendments[0] == once.amendments[0]
    assert twice.amendments[0].endswith("first note")
    assert twice.amendments[1].endswith("second note")


def test_amend_task_depends_on_and_touches_change_only_on_pending(run, repo, tmp_path):
    other = ledger.open_task(run.run_id, "other", runs_root=tmp_path)
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    updated = planner.amend_task(
        run.run_id, task.id, depends_on=[other.id], touches=["src/x.py"],
        repo_root=repo, runs_root=tmp_path,
    )
    assert updated.depends_on == [other.id]
    assert updated.touches == ["src/x.py"]

    _spawn_worker(run.run_id, _wid(run.run_id), [other.id], tmp_path)
    with pytest.raises(planner.PlannerError):
        planner.amend_task(run.run_id, other.id, depends_on=[task.id], runs_root=tmp_path)


def test_amend_task_refuses_a_dependency_cycle(run, repo, tmp_path):
    [a] = planner.add_tasks(run.run_id, [{"label": "A", "title": "a"}], repo_root=repo, runs_root=tmp_path)
    [b] = planner.add_tasks(
        run.run_id, [{"label": "B", "title": "b", "depends_on": [a.id]}], repo_root=repo, runs_root=tmp_path
    )
    with pytest.raises(planner.PlannerError):
        planner.amend_task(run.run_id, a.id, depends_on=[b.id], runs_root=tmp_path)
    assert ledger.get_task(run.run_id, a.id, runs_root=tmp_path).depends_on == []


def test_amend_task_refuses_touches_without_a_repo_root(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    with pytest.raises(planner.PlannerError):
        planner.amend_task(run.run_id, task.id, touches=["src/x.py"], runs_root=tmp_path)


def test_amend_task_refused_on_a_terminal_task(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "done", runs_root=tmp_path)
    with pytest.raises(planner.PlannerError):
        planner.amend_task(run.run_id, task.id, note="too late", runs_root=tmp_path)


def test_amend_task_on_in_progress_files_exactly_one_mail_to_the_assignee(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    worker_id = _wid(run.run_id)
    _spawn_worker(run.run_id, worker_id, [task.id], tmp_path)

    updated = planner.amend_task(run.run_id, task.id, note="widen the scope", runs_root=tmp_path)
    assert updated.amendments[-1].endswith("widen the scope")

    unread = ledger.list_unread(run.run_id, worker_id, runs_root=tmp_path)
    assert len(unread) == 1
    assert unread[0].from_ == "orchestrator"
    assert unread[0].to == worker_id


def test_amend_task_on_pending_files_no_mail(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    updated = planner.amend_task(run.run_id, task.id, note="note only", runs_root=tmp_path)
    assert updated.amendments[-1].endswith("note only")
    # A PENDING task has no assignee yet -- amend_task() only files mail for IN_PROGRESS, so
    # there is no mailbox to check against here; confirm no mail table row exists at all.
    with ledger._read_txn(tmp_path) as conn:  # noqa: SLF001 -- test-only introspection
        count = conn.execute("SELECT COUNT(*) FROM mail WHERE run_id = ?", (run.run_id,)).fetchone()[0]
    assert count == 0


def test_amend_task_requires_at_least_one_change(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    with pytest.raises(planner.PlannerError):
        planner.amend_task(run.run_id, task.id, runs_root=tmp_path)


# ---------------------------------------------------------------------------
# retry_task: from FAILED and CANCELLED, refused otherwise, deterministic "latest retry"
# ---------------------------------------------------------------------------


def test_retry_task_from_failed_copies_fields_and_links_retry_of(run, repo, tmp_path):
    [task] = planner.add_tasks(
        run.run_id, [{"label": "T1", "title": "t1", "touches": ["src/a.py"]}],
        repo_root=repo, runs_root=tmp_path,
    )
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)

    retry = planner.retry_task(run.run_id, task.id, note="fix the flaky assertion", runs_root=tmp_path)
    assert retry.retry_of == task.id
    assert retry.title == task.title
    assert retry.touches == task.touches
    assert retry.status == TaskStatus.PENDING
    assert retry.amendments[-1].endswith("fix the flaky assertion")


def test_retry_task_from_cancelled(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.cancel_task(run.run_id, task.id, runs_root=tmp_path)
    retry = planner.retry_task(run.run_id, task.id, runs_root=tmp_path)
    assert retry.retry_of == task.id


@pytest.mark.parametrize("make_status", ["pending", "complete"])
def test_retry_task_refused_from_pending_or_complete(run, repo, tmp_path, make_status):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    if make_status == "complete":
        ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)
        close_task_for_tests(run.run_id, task.id, "done", runs_root=tmp_path)
    with pytest.raises(planner.PlannerError):
        planner.retry_task(run.run_id, task.id, runs_root=tmp_path)


def test_latest_retry_is_deterministic_across_several_retries(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id, 1), runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)

    retry1 = planner.retry_task(run.run_id, task.id, runs_root=tmp_path)
    ledger.claim_task(run.run_id, retry1.id, _wid(run.run_id, 2), runs_root=tmp_path)
    close_task_for_tests(run.run_id, retry1.id, "broke again", status=TaskStatus.FAILED, runs_root=tmp_path)

    retry2 = planner.retry_task(run.run_id, retry1.id, runs_root=tmp_path)
    assert retry2.id > retry1.id > task.id

    tasks = ledger.list_tasks(run.run_id, runs_root=tmp_path)
    from src.orchestration.models import latest_attempt
    assert latest_attempt(task.id, tasks).id == retry2.id


def test_dependents_become_ready_when_the_latest_retry_completes(run, repo, tmp_path):
    records = planner.add_tasks(
        run.run_id,
        [{"label": "base", "title": "base"}, {"label": "dep", "title": "dep", "depends_on": ["base"]}],
        repo_root=repo, runs_root=tmp_path,
    )
    base, dependent = records
    ledger.claim_task(run.run_id, base.id, _wid(run.run_id, 1), runs_root=tmp_path)
    close_task_for_tests(run.run_id, base.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)
    assert dependent.id not in {t.id for t in planner.ready_tasks(run.run_id, runs_root=tmp_path)}

    retry = planner.retry_task(run.run_id, base.id, runs_root=tmp_path)
    assert {t.id for t in planner.ready_tasks(run.run_id, runs_root=tmp_path)} == {retry.id}

    ledger.claim_task(run.run_id, retry.id, _wid(run.run_id, 2), runs_root=tmp_path)
    close_task_for_tests(run.run_id, retry.id, "fixed", runs_root=tmp_path)
    assert dependent.id in {t.id for t in planner.ready_tasks(run.run_id, runs_root=tmp_path)}


# ---------------------------------------------------------------------------
# cancel_task: PENDING works, IN_PROGRESS refused (points at stop_worker)
# ---------------------------------------------------------------------------


def test_cancel_task_cancels_a_pending_task(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    cancelled = planner.cancel_task(run.run_id, task.id, reason="no longer needed", runs_root=tmp_path)
    assert cancelled.status == TaskStatus.CANCELLED
    assert cancelled.outcome == "no longer needed"


def test_cancel_task_refuses_an_in_progress_task(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    _spawn_worker(run.run_id, _wid(run.run_id), [task.id], tmp_path)
    with pytest.raises(planner.PlannerError, match="stop_worker"):
        planner.cancel_task(run.run_id, task.id, reason="try to cancel", runs_root=tmp_path)
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# list_tasks / get_task / ready_tasks: advisory reads
# ---------------------------------------------------------------------------


def test_list_tasks_filters_by_status(run, repo, tmp_path):
    records = planner.add_tasks(
        run.run_id, [{"label": "T1", "title": "t1"}, {"label": "T2", "title": "t2"}],
        repo_root=repo, runs_root=tmp_path,
    )
    ledger.claim_task(run.run_id, records[0].id, _wid(run.run_id), runs_root=tmp_path)
    pending = planner.list_tasks(run.run_id, status=TaskStatus.PENDING, runs_root=tmp_path)
    in_progress = planner.list_tasks(run.run_id, status=TaskStatus.IN_PROGRESS, runs_root=tmp_path)
    assert [t.id for t in pending] == [records[1].id]
    assert [t.id for t in in_progress] == [records[0].id]


def test_get_task_delegates_to_the_ledger(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    assert planner.get_task(run.run_id, task.id, runs_root=tmp_path) == task


def test_ready_tasks_excludes_a_task_with_an_unmet_dependency(run, repo, tmp_path):
    records = planner.add_tasks(
        run.run_id,
        [{"label": "base", "title": "base"}, {"label": "dep", "title": "dep", "depends_on": ["base"]}],
        repo_root=repo, runs_root=tmp_path,
    )
    ready = planner.ready_tasks(run.run_id, runs_root=tmp_path)
    assert [t.id for t in ready] == [records[0].id]


# ---------------------------------------------------------------------------
# Ledger carry-overs (#038 O2, plan §4 Component B): non-ACTIVE/legacy run refusals, and
# update_task()'s new type checks.
# ---------------------------------------------------------------------------


@pytest.fixture
def done_run(tmp_path):
    r = ledger.open_run("goal", runs_root=tmp_path)
    ledger.transition(
        r.run_id, "run", [r.run_id], expect=ledger.RunStatus.ACTIVE, to=ledger.RunStatus.DONE,
        source=TOOL, runs_root=tmp_path,
    )
    return r


def test_open_task_refuses_a_non_active_run(done_run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.open_task(done_run.run_id, "t", runs_root=tmp_path)


def test_open_tasks_refuses_a_non_active_run(done_run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.open_tasks(done_run.run_id, [{"title": "t"}], runs_root=tmp_path)


def test_file_mail_refuses_a_non_active_run(done_run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.file_mail(
            done_run.run_id, "orchestrator", _wid(done_run.run_id), "note", "hi", runs_root=tmp_path
        )


def test_notify_works_on_an_ended_run_but_not_on_a_legacy_one(done_run, tmp_path):
    """#038 O4a decision 6 (replaces test_notify_refuses_a_non_active_run): teardown after
    stop_run/end_run must still be able to tell the user about kept claims or pending cleanup, so
    notify() accepts a run that has ended. A legacy (imported) run is still refused."""
    import dataclasses
    note = ledger.notify(done_run.run_id, "cleanup pending", urgency="info", runs_root=tmp_path)
    assert [n.id for n in ledger.list_notifications(done_run.run_id, runs_root=tmp_path)] == [note.id]

    with ledger._write_txn(tmp_path) as conn:  # noqa: SLF001 -- test-only, marks the run legacy directly
        record = dataclasses.replace(ledger.get_run(done_run.run_id, runs_root=tmp_path), legacy=True)
        ledger._update_run_row(conn, done_run.run_id, record)
    with pytest.raises(ledger.LedgerError):
        ledger.notify(done_run.run_id, "done", runs_root=tmp_path)


def test_request_approval_refuses_a_non_active_run(done_run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.request_approval(done_run.run_id, "cmd", "desc", "worker-1", runs_root=tmp_path)


def test_open_task_refuses_a_legacy_run(run, tmp_path):
    import dataclasses
    with ledger._write_txn(tmp_path) as conn:  # noqa: SLF001 -- test-only, marks the run legacy directly
        record = dataclasses.replace(ledger.get_run(run.run_id, runs_root=tmp_path), legacy=True)
        ledger._update_run_row(conn, run.run_id, record)
    with pytest.raises(ledger.LedgerError):
        ledger.open_task(run.run_id, "t", runs_root=tmp_path)


def test_update_task_rejects_a_tuple_for_amendments(run, tmp_path):
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_task(run.run_id, task.id, amendments=("not", "a", "list"), runs_root=tmp_path)


def test_update_task_rejects_non_string_items_in_depends_on(run, tmp_path):
    other = ledger.open_task(run.run_id, "other", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_task(run.run_id, task.id, depends_on=[123], runs_root=tmp_path)
    assert other.id  # keeps the fixture used; the assertion above is the real one


def test_update_task_rejects_non_string_items_in_touches(run, tmp_path):
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        ledger.update_task(run.run_id, task.id, touches=[b"not a str"], runs_root=tmp_path)


def test_update_task_and_notify_writes_the_amendment_and_mail_together(run, tmp_path):
    task = ledger.open_task(run.run_id, "t", runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)
    updated, mail = ledger.update_task_and_notify(
        run.run_id, task.id, mail_to=_wid(run.run_id), mail_body="amended",
        amendments=["note"], runs_root=tmp_path,
    )
    assert updated.amendments == ["note"]
    assert mail is not None and mail.to == _wid(run.run_id)
    unread = ledger.list_unread(run.run_id, _wid(run.run_id), runs_root=tmp_path)
    assert [m.id for m in unread] == [mail.id]


# ---------------------------------------------------------------------------
# Fix step F (Opus review of f5a6940..c98a6c3): S1-S11 and the nits. Each fix gets its own
# regression test here.
# ---------------------------------------------------------------------------


def test_amend_task_mail_refusal_rolls_back_the_whole_amendment(run, repo, tmp_path, monkeypatch):
    """S1: a MailRefusal (a mail cap reached) must raise and roll back the amendment too -- not
    leave the note committed with the worker never told."""
    from src.config import ORCHESTRATION_CONFIG

    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    worker_id = _wid(run.run_id)
    _spawn_worker(run.run_id, worker_id, [task.id], tmp_path)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", 0)

    with pytest.raises(ledger.LedgerError):
        planner.amend_task(run.run_id, task.id, note="widen the scope", runs_root=tmp_path)

    task_after = ledger.get_task(run.run_id, task.id, runs_root=tmp_path)
    assert task_after.amendments == []
    assert ledger.list_unread(run.run_id, worker_id, runs_root=tmp_path) == []


def test_amend_task_refuses_an_in_progress_task_with_no_assignee(run, repo, tmp_path):
    """S1: an IN_PROGRESS task somehow missing an assignee can't be notified -- refuse rather
    than silently commit the amendment with no mail at all."""
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.PENDING, to=TaskStatus.IN_PROGRESS,
        source=TOOL, runs_root=tmp_path,
    )
    with pytest.raises(planner.PlannerError):
        planner.amend_task(run.run_id, task.id, note="x", runs_root=tmp_path)
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).amendments == []


def test_amend_task_refuses_a_closing_task(run, repo, tmp_path):
    """S1: amending mid-close would land on whichever side of the merge compare-and-set wins the
    race -- refused outright, "closing; wait for the outcome"."""
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)
    ledger.transition(
        run.run_id, "task", [task.id], expect=TaskStatus.IN_PROGRESS, to=TaskStatus.CLOSING,
        source=TOOL, runs_root=tmp_path,
    )
    with pytest.raises(planner.PlannerError, match="closing"):
        planner.amend_task(run.run_id, task.id, note="late change", runs_root=tmp_path)
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).amendments == []


def test_amend_task_touches_race_refused_when_claimed_mid_amend(run, repo, tmp_path, monkeypatch):
    """S2: the PENDING-only touches gate is re-checked *inside* amend_task_checked()'s own write
    transaction, against a record fetched fresh there -- not just against planner's earlier,
    possibly-stale read. Interleaves a claim() right before that transaction opens."""
    [task] = planner.add_tasks(
        run.run_id, [{"label": "T1", "title": "t1", "touches": ["src/a.py"]}],
        repo_root=repo, runs_root=tmp_path,
    )
    orig = ledger.amend_task_checked

    def interleaved(*args, **kwargs):
        _spawn_worker(run.run_id, _wid(run.run_id), [task.id], tmp_path)
        return orig(*args, **kwargs)

    monkeypatch.setattr(ledger, "amend_task_checked", interleaved)
    with pytest.raises(ledger.LedgerError):
        planner.amend_task(run.run_id, task.id, touches=["src/**"], repo_root=repo, runs_root=tmp_path)

    task_after = ledger.get_task(run.run_id, task.id, runs_root=tmp_path)
    assert task_after.status == TaskStatus.IN_PROGRESS
    assert task_after.touches == ["src/a.py"]


def test_amend_task_depends_on_validated_freshly_not_a_stale_snapshot(run, repo, tmp_path, monkeypatch):
    """S2: two concurrent amends, each validated against a separately-stale snapshot, could each
    look cycle-free alone and jointly create one. The cycle check now runs inside the write
    transaction against a fresh read, so the second of the two to actually commit must be refused."""
    [a] = planner.add_tasks(run.run_id, [{"label": "A", "title": "a"}], repo_root=repo, runs_root=tmp_path)
    [b] = planner.add_tasks(run.run_id, [{"label": "B", "title": "b"}], repo_root=repo, runs_root=tmp_path)
    orig = ledger.amend_task_checked
    ran = {"once": False}

    def interleaved(*args, **kwargs):
        if not ran["once"]:
            ran["once"] = True
            monkeypatch.setattr(ledger, "amend_task_checked", orig)
            planner.amend_task(run.run_id, b.id, depends_on=[a.id], runs_root=tmp_path)
        return orig(*args, **kwargs)

    monkeypatch.setattr(ledger, "amend_task_checked", interleaved)
    try:
        planner.amend_task(run.run_id, a.id, depends_on=[b.id], runs_root=tmp_path)
    except Exception:  # noqa: BLE001 -- either side of the race may be the one refused
        pass

    ta = ledger.get_task(run.run_id, a.id, runs_root=tmp_path)
    tb = ledger.get_task(run.run_id, b.id, runs_root=tmp_path)
    assert not (b.id in ta.depends_on and a.id in tb.depends_on)


def test_amend_task_refuses_a_cycle_through_a_retry_chain(run, repo, tmp_path):
    """S3: x depends on y; y fails and is retried as y1 (ready_tasks()/derive_blocked_task_ids()
    now wait on y1, y's latest attempt, to satisfy x's dependency). Amending y1 to depend on x
    would close the loop x -> y(latest=y1) -> x even though y1's own fixed depends_on (copied from
    y at creation) never literally names x."""
    [y] = planner.add_tasks(run.run_id, [{"label": "Y", "title": "y"}], repo_root=repo, runs_root=tmp_path)
    [x] = planner.add_tasks(
        run.run_id, [{"label": "X", "title": "x", "depends_on": [y.id]}], repo_root=repo, runs_root=tmp_path
    )
    ledger.claim_task(run.run_id, y.id, _wid(run.run_id, 1), runs_root=tmp_path)
    close_task_for_tests(run.run_id, y.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)
    y1 = planner.retry_task(run.run_id, y.id, runs_root=tmp_path)

    with pytest.raises(planner.PlannerError):
        planner.amend_task(run.run_id, y1.id, depends_on=[x.id], runs_root=tmp_path)
    assert ledger.get_task(run.run_id, y1.id, runs_root=tmp_path).depends_on == []


def test_retry_task_refused_while_an_earlier_retry_is_still_live(run, repo, tmp_path):
    """S4: retry_task() only retries a chain's *latest* attempt -- a second retry of the same
    FAILED task while its first retry is still PENDING would give it two live attempts racing to
    satisfy the same dependents."""
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id, 1), runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)

    retry1 = planner.retry_task(run.run_id, task.id, runs_root=tmp_path)
    with pytest.raises(planner.PlannerError):
        planner.retry_task(run.run_id, task.id, runs_root=tmp_path)  # task is still FAILED, but retry1 is live

    ledger.claim_task(run.run_id, retry1.id, _wid(run.run_id, 2), runs_root=tmp_path)
    close_task_for_tests(run.run_id, retry1.id, "broke again", status=TaskStatus.FAILED, runs_root=tmp_path)
    retry2 = planner.retry_task(run.run_id, retry1.id, runs_root=tmp_path)  # retrying the latest is fine
    assert retry2.retry_of == retry1.id


def test_retry_task_with_note_never_calls_update_task_separately(run, repo, tmp_path, monkeypatch):
    """S5: a retry with a note used to be two ledger writes (open_task(), then a follow-up
    update_task() for the note) -- now the note is written as the new task's initial `amendments`
    in the same open_tasks() insert, so update_task() must never be called at all."""
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)

    def boom(*a, **k):
        raise AssertionError("retry_task() must not call ledger.update_task() separately (S5)")

    monkeypatch.setattr(ledger, "update_task", boom)
    retry = planner.retry_task(run.run_id, task.id, note="fix the flaky assertion", runs_root=tmp_path)
    assert retry.amendments[-1].endswith("fix the flaky assertion")


def test_escapes_repo_never_touches_the_filesystem(repo):
    """S7: purely lexical -- no Path.resolve() call at all, confirmed by spying on it (a UNC
    glob's resolve() was measured making a real SMB lookup against an agent-chosen host)."""
    import unittest.mock as mock

    calls = []
    real_resolve = Path.resolve

    def spy(self, *a, **k):
        calls.append(str(self))
        return real_resolve(self, *a, **k)

    with mock.patch.object(Path, "resolve", spy):
        assert planner._escapes_repo("\\\\nonexistent-host\\share\\x", repo) is True
        assert planner._escapes_repo("src/a.py", repo) is False
    assert calls == []


@pytest.mark.parametrize(
    "glob_pattern",
    [
        "C:foo", "C:/Windows", "D:\\x", "\\Windows\\x", "/etc/passwd",
        "\\\\server\\share\\x", "\\\\?\\C:\\x", "\\\\.\\PhysicalDrive0",
        "~/x", "~", "%USERPROFILE%/x", "$HOME/x", "", "   ", "\x00",
    ],
)
def test_escapes_repo_refuses_absolute_unc_device_and_expansion_patterns(repo, glob_pattern):
    assert planner._escapes_repo(glob_pattern, repo) is True


def test_add_tasks_id_order_is_deterministic_for_independent_tasks(run, repo, tmp_path):
    """S8: allocation order for independent tasks (no dependency edge forcing an order) follows
    the caller's own batch list order, not a set's (PYTHONHASHSEED-dependent) iteration order."""
    records = planner.add_tasks(
        run.run_id, [{"label": f"T{i}", "title": f"t{i}"} for i in range(1, 7)],
        repo_root=repo, runs_root=tmp_path,
    )
    assert [r.title for r in records] == [f"t{i}" for i in range(1, 7)]


def test_add_tasks_refuses_an_invalid_label_charset(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "not a label!", "title": "t"}], repo_root=repo, runs_root=tmp_path
        )


def test_add_tasks_refuses_a_label_shaped_like_a_task_id(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "TASK-001", "title": "t"}], repo_root=repo, runs_root=tmp_path
        )


def test_add_tasks_refuses_a_label_starting_with_at(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(run.run_id, [{"label": "@1", "title": "t"}], repo_root=repo, runs_root=tmp_path)


def test_add_tasks_refuses_depends_on_as_a_bare_string(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "t", "depends_on": "T2"}],
            repo_root=repo, runs_root=tmp_path,
        )


def test_add_tasks_refuses_touches_as_a_bare_string(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "t", "touches": "src"}],
            repo_root=repo, runs_root=tmp_path,
        )


def test_add_tasks_refuses_a_blank_title(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(run.run_id, [{"label": "T1", "title": "   "}], repo_root=repo, runs_root=tmp_path)


def test_add_tasks_refuses_an_oversized_title(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "x" * 201}], repo_root=repo, runs_root=tmp_path
        )


def test_add_tasks_refuses_an_oversized_description(run, repo, tmp_path):
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T1", "title": "t", "description": "x" * 20_001}],
            repo_root=repo, runs_root=tmp_path,
        )


def test_add_tasks_refuses_over_the_per_run_cap(run, repo, tmp_path, monkeypatch):
    """N6: max_run_tasks bounds the run's *total* task count, across batches -- distinct from
    max_plan_tasks, which only bounds a single batch."""
    from src.config import ORCHESTRATION_CONFIG

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "max_run_tasks", 3)
    planner.add_tasks(
        run.run_id, [{"label": "T1", "title": "t1"}, {"label": "T2", "title": "t2"}],
        repo_root=repo, runs_root=tmp_path,
    )
    with pytest.raises(planner.PlannerError):
        planner.add_tasks(
            run.run_id, [{"label": "T3", "title": "t3"}, {"label": "T4", "title": "t4"}],
            repo_root=repo, runs_root=tmp_path,
        )
    assert len(ledger.list_tasks(run.run_id, runs_root=tmp_path)) == 2


def test_add_tasks_returns_the_label_to_id_mapping(run, repo, tmp_path):
    """S9: add_tasks() returns the label -> id mapping alongside the records, and the return
    value still behaves like the plain list[TaskRecord] every existing caller expects."""
    records = planner.add_tasks(
        run.run_id,
        [{"label": "T1", "title": "a"}, {"label": "T2", "title": "b", "depends_on": ["T1"]}],
        repo_root=repo, runs_root=tmp_path,
    )
    assert records.label_map == {"T1": records[0].id, "T2": records[1].id}
    assert [r.id for r in records] == list(records.label_map.values())
    [only] = planner.add_tasks(run.run_id, [{"label": "T3", "title": "c"}], repo_root=repo, runs_root=tmp_path)
    assert only.title == "c"


def test_amend_task_passes_trigger_delivery_id_to_file_mail(run, repo, tmp_path):
    """The nit: amend_task() accepts and passes through trigger_delivery_id to file_mail() (the
    hop cap from O5a)."""
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    worker_id = _wid(run.run_id)
    _spawn_worker(run.run_id, worker_id, [task.id], tmp_path)
    trigger = ledger.file_mail(
        run.run_id, worker_id, "orchestrator", "question", "why?", runs_root=tmp_path
    )

    planner.amend_task(
        run.run_id, task.id, note="see mail", trigger_delivery_id=trigger.id, runs_root=tmp_path
    )
    unread = ledger.list_unread(run.run_id, worker_id, runs_root=tmp_path)
    assert unread[-1].hops == trigger.hops + 1


def test_amend_task_on_pending_writes_a_plan_event(run, repo, tmp_path):
    """N7: a PENDING-task amendment used to leave no trace at all (only an IN_PROGRESS one did,
    via its mail's own status event)."""
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    before = len(ledger.list_events(run.run_id, runs_root=tmp_path))
    planner.amend_task(run.run_id, task.id, note="a note", runs_root=tmp_path)
    events = ledger.list_events(run.run_id, runs_root=tmp_path)
    assert len(events) == before + 1
    assert events[-1].category == "plan"


def test_retry_task_writes_a_plan_event(run, repo, tmp_path):
    """N7: retry_task() writes an event too."""
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)
    close_task_for_tests(run.run_id, task.id, "broke", status=TaskStatus.FAILED, runs_root=tmp_path)
    before = len(ledger.list_events(run.run_id, runs_root=tmp_path))
    planner.retry_task(run.run_id, task.id, runs_root=tmp_path)
    events = ledger.list_events(run.run_id, runs_root=tmp_path)
    assert len(events) == before + 1
    assert events[-1].category == "plan"


# ---------------------------------------------------------------------------
# widen_scope: S11
# ---------------------------------------------------------------------------


def test_widen_scope_widens_touches_and_mails_the_assignee(run, repo, tmp_path):
    [task] = planner.add_tasks(
        run.run_id, [{"label": "T1", "title": "t1", "touches": ["src/a.py"]}],
        repo_root=repo, runs_root=tmp_path,
    )
    worker_id = _wid(run.run_id)
    _spawn_worker(run.run_id, worker_id, [task.id], tmp_path)

    updated = planner.widen_scope(
        run.run_id, task.id, ["src/a.py", "src/b.py"], repo_root=repo, runs_root=tmp_path
    )
    assert updated.touches == ["src/a.py", "src/b.py"]
    assert len(updated.amendments) == 1
    unread = ledger.list_unread(run.run_id, worker_id, runs_root=tmp_path)
    assert len(unread) == 1


def test_widen_scope_refuses_a_non_in_progress_task(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError):
        planner.widen_scope(run.run_id, task.id, ["src/x.py"], repo_root=repo, runs_root=tmp_path)


def test_widen_scope_refuses_a_glob_outside_the_repo(run, repo, tmp_path):
    [task] = planner.add_tasks(run.run_id, [{"label": "T1", "title": "t1"}], repo_root=repo, runs_root=tmp_path)
    _spawn_worker(run.run_id, _wid(run.run_id), [task.id], tmp_path)
    with pytest.raises(planner.PlannerError):
        planner.widen_scope(run.run_id, task.id, ["../outside.py"], repo_root=repo, runs_root=tmp_path)


def test_widen_scope_refuses_overlap_with_another_workers_touches(run, repo, tmp_path):
    records = planner.add_tasks(
        run.run_id,
        [
            {"label": "T1", "title": "t1", "touches": ["src/a.py"]},
            {"label": "T2", "title": "t2", "touches": ["src/b.py"]},
        ],
        repo_root=repo, runs_root=tmp_path,
    )
    w1, w2 = _wid(run.run_id, 1), _wid(run.run_id, 2)
    _spawn_worker(run.run_id, w1, [records[0].id], tmp_path)
    _spawn_worker(run.run_id, w2, [records[1].id], tmp_path)

    with pytest.raises(planner.PlannerError):
        planner.widen_scope(run.run_id, records[0].id, ["src/b.py"], repo_root=repo, runs_root=tmp_path)
    assert ledger.get_task(run.run_id, records[0].id, runs_root=tmp_path).touches == ["src/a.py"]


def test_widen_scope_allows_overlap_with_its_own_assignees_other_task(run, repo, tmp_path):
    records = planner.add_tasks(
        run.run_id,
        [
            {"label": "T1", "title": "t1", "touches": ["src/a.py"]},
            {"label": "T2", "title": "t2", "touches": ["src/b.py"]},
        ],
        repo_root=repo, runs_root=tmp_path,
    )
    w1 = _wid(run.run_id, 1)
    _spawn_worker(run.run_id, w1, [records[0].id, records[1].id], tmp_path)

    updated = planner.widen_scope(
        run.run_id, records[0].id, ["src/a.py", "src/b.py"], repo_root=repo, runs_root=tmp_path
    )
    assert "src/b.py" in updated.touches
