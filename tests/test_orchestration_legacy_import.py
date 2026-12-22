"""
Legacy JSON import (#038 O1 S2) and the post-mortem `dump` CLI. No Qt needed.
Run: python -m pytest tests/test_orchestration_legacy_import.py

Legacy fixture layout mirrors the pre-SQLite app exactly (see `git show
7271b84:src/orchestration/ledger.py`'s module docstring and its "O1 legacy read mapping"):

    runs_root/runs/<run_id>/
        run.json
        tasks/TASK-*.json
        workers/*.json
        events.jsonl
        transcript.jsonl
        approvals/*.json
        mailbox/<recipient>/*.json           (unread)
        mailbox/<recipient>/read/*.json      (already read)
        notifications/*.json

`runs_root/runs/` is exactly `<runs_root>` from the pre-SQLite app's point of view (its own
default_runs_root() was `.../ShadowCursor/runs`) -- the new default_runs_root() is one level up
(`.../ShadowCursor`), so a real upgrade finds its old run folders at `runs_root/runs/*` without
moving anything.
"""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from src.orchestration import ledger
from src.orchestration.models import ApprovalStatus, RunStatus, TaskStatus, WorkerState

pytestmark = pytest.mark.medium


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_lines(path, dicts):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(d) for d in dicts) + "\n", encoding="utf-8")


def _build_legacy_run(runs_root, run_id="run-0001", *, corrupt=True):
    """A faithful pre-SQLite run folder: one COMPLETE task (legacy status "done"), one PENDING
    task (legacy status "ready"), one worker whose legacy status is "failed" (-> INTERRUPTED, the
    case the brief calls out by name), plus events/messages/approvals/mail/notifications. When
    `corrupt` is True, also plants one bad record of each importable kind so the "skipped with an
    event, never a crash" contract has something to prove."""
    run_dir = runs_root / "runs" / run_id
    worker_id = f"w-{run_id}-1"

    _write_json(run_dir / "run.json", {
        "run_id": run_id, "goal": "ship the thing", "engine": "claude", "status": "planning",
        "created_at": "2025-01-01T00:00:00+00:00", "closed_at": None, "base_branch": "main",
        "spawn_count": 1,
    })

    _write_json(run_dir / "tasks" / "TASK-001.json", {
        "id": "TASK-001", "title": "first task", "description": "", "status": "done",
        "depends_on": [], "touches": [], "worker_id": worker_id, "engine": "claude",
        "branch": "claim/run-0001/1", "worktree_path": None, "created_at": "2025-01-01T00:00:00+00:00",
        "claimed_at": "2025-01-01T00:01:00+00:00", "closed_at": "2025-01-01T00:05:00+00:00",
        "outcome": "shipped", "attempts": 1, "assignee": worker_id, "amendments": [],
        "retry_of": None, "close_intent": None,
    })
    _write_json(run_dir / "tasks" / "TASK-002.json", {
        "id": "TASK-002", "title": "second task", "description": "", "status": "ready",
        "depends_on": [], "touches": [], "worker_id": None, "engine": None, "branch": None,
        "worktree_path": None, "created_at": "2025-01-01T00:00:00+00:00", "claimed_at": None,
        "closed_at": None, "outcome": None, "attempts": 0, "assignee": None, "amendments": [],
        "retry_of": None, "close_intent": None,
    })

    # The old worker record shape: field `status` (not `state`), singular `task_id` (not
    # `task_ids`) -- and the specific case the brief names: legacy "failed" (a worker crash) must
    # map to WorkerState.INTERRUPTED, not the new WorkerState.FAILED (which now means "failed to
    # start").
    _write_json(run_dir / "workers" / f"{worker_id}.json", {
        "worker_id": worker_id, "name": "author-1", "role": "author", "task_id": "TASK-001",
        "status": "failed",
    })

    _write_lines(run_dir / "events.jsonl", [
        {"seq": 1, "ts": "2025-01-01T00:01:00+00:00", "category": "status", "text": "claimed",
         "task_id": "TASK-001", "worker_id": worker_id},
        {"seq": 2, "ts": "2025-01-01T00:05:00+00:00", "category": "status", "text": "done",
         "task_id": "TASK-001", "worker_id": worker_id},
    ])
    _write_lines(run_dir / "transcript.jsonl", [
        {"message_id": "MSG-0001", "seq": 1, "sender": "orchestrator", "text": "go",
         "ts": "2025-01-01T00:01:00+00:00", "role": "agent", "task_id": None, "channel": "run"},
    ])

    _write_json(run_dir / "approvals" / "APPROVAL-001.json", {
        "approval_id": "APPROVAL-001", "command": "rm -rf build/", "description": "clean",
        "requester": worker_id, "task_id": "TASK-001", "status": "approved", "scope": "once",
        "created_at": "2025-01-01T00:02:00+00:00", "resolved_at": "2025-01-01T00:02:30+00:00",
    })

    _write_json(run_dir / "mailbox" / "orchestrator" / "MAIL-0001.json", {
        "id": "MAIL-0001", "from_": worker_id, "to": "orchestrator", "kind": "report",
        "filed_at": "2025-01-01T00:03:00+00:00", "body": "halfway done", "in_reply_to": None,
        "hops": 0, "delivered_at": None, "read_at": None, "channel": "mail",
    })
    _write_json(run_dir / "mailbox" / worker_id / "read" / "MAIL-0002.json", {
        "id": "MAIL-0002", "from_": "orchestrator", "to": worker_id, "kind": "note",
        "filed_at": "2025-01-01T00:00:30+00:00", "body": "welcome", "in_reply_to": None,
        "hops": 0, "delivered_at": "2025-01-01T00:00:31+00:00",
        "read_at": "2025-01-01T00:01:00+00:00", "channel": "mail",
    })

    _write_json(run_dir / "notifications" / "NOTIFY-001.json", {
        "id": "NOTIFY-001", "text": "task done", "urgency": "info",
        "created_at": "2025-01-01T00:05:00+00:00", "read_at": None, "channel": "run",
    })

    if corrupt:
        # One bad record per importable kind: unrecognized status/category, and outright
        # unparseable JSON. None of these should crash the import or the whole run's import --
        # only that one record is skipped.
        _write_json(run_dir / "tasks" / "TASK-999.json", {
            "id": "TASK-999", "title": "bad", "status": "какой-то-странный-статус",
        })
        (run_dir / "workers" / "bad-worker.json").parent.mkdir(parents=True, exist_ok=True)
        (run_dir / "workers" / "bad-worker.json").write_text("{not json", encoding="utf-8")
        (run_dir / "approvals" / "APPROVAL-999.json").parent.mkdir(parents=True, exist_ok=True)
        (run_dir / "approvals" / "APPROVAL-999.json").write_text("", encoding="utf-8")  # empty
        _write_json(run_dir / "notifications" / "NOTIFY-999.json", {"id": "NOTIFY-999"})  # missing required field? text has a default -- use an extra unknown field instead
        with open(run_dir / "events.jsonl", "a", encoding="utf-8") as f:
            f.write("{this is not valid json\n")

    return run_id, worker_id


@pytest.fixture
def legacy_run(tmp_path):
    run_id, worker_id = _build_legacy_run(tmp_path)
    return tmp_path, run_id, worker_id


# ---------------------------------------------------------------------------
# Import correctness
# ---------------------------------------------------------------------------


def test_legacy_run_is_imported_on_first_open_and_marked_legacy(legacy_run):
    runs_root, run_id, worker_id = legacy_run

    run = ledger.get_run(run_id, runs_root=runs_root)

    assert run.legacy is True
    assert run.goal == "ship the thing"
    assert run.status == RunStatus.ACTIVE  # legacy "planning" maps onto ACTIVE
    assert run.base_branch == "main"
    assert run.spawn_count == 1


def test_legacy_task_statuses_are_mapped(legacy_run):
    runs_root, run_id, worker_id = legacy_run
    tasks = {t.id: t for t in ledger.list_tasks(run_id, runs_root=runs_root)}

    assert tasks["TASK-001"].status == TaskStatus.COMPLETE  # legacy "done"
    assert tasks["TASK-001"].outcome == "shipped"
    assert tasks["TASK-002"].status == TaskStatus.PENDING  # legacy "ready"


def test_legacy_worker_failed_maps_to_interrupted_not_the_new_failed(legacy_run):
    """The exact case the brief calls out: the old WorkerStatus.FAILED meant "the worker process
    crashed mid-task", which is WorkerState.INTERRUPTED under the new table -- the new
    WorkerState.FAILED means something different (a failed *start*). Also checks the singular
    `task_id` -> `task_ids` field rename."""
    runs_root, run_id, worker_id = legacy_run
    worker = ledger.get_worker(run_id, worker_id, runs_root=runs_root)

    assert worker.state == WorkerState.INTERRUPTED
    assert worker.state != WorkerState.FAILED
    assert worker.task_ids == ["TASK-001"]
    assert worker.name == "author-1"


def test_legacy_events_messages_approvals_mail_notifications_are_imported(legacy_run):
    runs_root, run_id, worker_id = legacy_run

    events = ledger.list_events(run_id, runs_root=runs_root)
    assert any(e.seq == 1 and e.text == "claimed" for e in events)
    assert any(e.seq == 2 and e.text == "done" for e in events)

    messages = ledger.list_messages(run_id, runs_root=runs_root)
    assert any(m.message_id == "MSG-0001" and m.text == "go" for m in messages)

    approvals = ledger.list_approvals(run_id, runs_root=runs_root)
    assert len(approvals) == 1
    assert approvals[0].status == ApprovalStatus.APPROVED

    unread = ledger.list_unread(run_id, "orchestrator", runs_root=runs_root)
    assert [m.id for m in unread] == ["MAIL-0001"]
    read_mail = ledger.list_unread(run_id, worker_id, runs_root=runs_root)
    assert read_mail == []  # MAIL-0002 was already read in the legacy mailbox

    notifications = ledger.list_notifications(run_id, runs_root=runs_root)
    assert any(n.id == "NOTIFY-001" and n.text == "task done" for n in notifications)


def test_never_modifies_or_deletes_the_original_json_files(legacy_run):
    runs_root, run_id, worker_id = legacy_run
    run_json = runs_root / "runs" / run_id / "run.json"
    original = run_json.read_bytes()

    ledger.get_run(run_id, runs_root=runs_root)  # a second open of the same database

    assert run_json.read_bytes() == original
    assert (runs_root / "runs" / run_id / "tasks" / "TASK-001.json").is_file()


# ---------------------------------------------------------------------------
# Corrupt / unknown records: skipped with an event, never a crash
# ---------------------------------------------------------------------------


def test_corrupt_or_unknown_records_are_skipped_with_an_event_not_a_crash(legacy_run):
    runs_root, run_id, worker_id = legacy_run

    # The whole import (and the app's very first ledger call) must not have raised.
    tasks = {t.id: t for t in ledger.list_tasks(run_id, runs_root=runs_root)}
    assert "TASK-999" not in tasks  # unknown status -- skipped
    assert "TASK-001" in tasks and "TASK-002" in tasks  # the good records still made it in

    worker_ids = {w.worker_id for w in ledger.list_workers(run_id, runs_root=runs_root)}
    assert "bad-worker" not in worker_ids  # unparseable JSON -- skipped

    approval_ids = {a.approval_id for a in ledger.list_approvals(run_id, runs_root=runs_root)}
    assert "APPROVAL-999" not in approval_ids  # empty file -- skipped

    events = ledger.list_events(run_id, runs_root=runs_root)
    skip_texts = " ".join(e.text for e in events if e.category == "status")
    assert "legacy import" in skip_texts
    assert "TASK-999" in skip_texts or "bad-worker" in skip_texts or "APPROVAL-999" in skip_texts


def test_a_run_with_an_unreadable_run_json_is_skipped_entirely(tmp_path):
    """No run row to log an event against, so the whole folder is just skipped -- proven by a
    second, good run folder still importing normally alongside it."""
    good_id, _ = _build_legacy_run(tmp_path, run_id="run-0001", corrupt=False)
    bad_dir = tmp_path / "runs" / "run-0002"
    bad_dir.mkdir(parents=True)
    (bad_dir / "run.json").write_text("{not json at all", encoding="utf-8")

    # Triggers the import (first open of this runs_root's database).
    run = ledger.get_run(good_id, runs_root=tmp_path)
    assert run.legacy is True

    with pytest.raises(ledger.LedgerError):
        ledger.get_run("run-0002", runs_root=tmp_path)


def test_a_non_legacy_run_folder_without_run_json_is_ignored(tmp_path):
    stray = tmp_path / "runs" / "run-0005"
    stray.mkdir(parents=True)
    (stray / "notes.txt").write_text("not a run", encoding="utf-8")

    # Must not crash the first open, and must not fabricate a run row for it.
    run = ledger.open_run("goal", runs_root=tmp_path)
    assert run.run_id != "run-0005"
    with pytest.raises(ledger.LedgerError):
        ledger.get_run("run-0005", runs_root=tmp_path)


def test_open_run_after_import_does_not_collide_with_an_imported_id(tmp_path):
    """Legacy run ids are preserved as-is (not renumbered), so a fresh run created after the
    import must still get a genuinely free id even if that leaves gaps in the numbering."""
    _build_legacy_run(tmp_path, run_id="run-0001", corrupt=False)

    new_run = ledger.open_run("a brand new goal", runs_root=tmp_path)

    assert new_run.run_id != "run-0001"
    assert new_run.legacy is False


# ---------------------------------------------------------------------------
# The dump CLI
# ---------------------------------------------------------------------------


def test_dump_run_includes_every_section(tmp_path):
    run_id, worker_id = _build_legacy_run(tmp_path, run_id="run-0001", corrupt=False)
    ledger.get_run(run_id, runs_root=tmp_path)  # trigger import

    data = ledger.dump_run(run_id, runs_root=tmp_path)

    assert data["run"]["run_id"] == run_id
    assert data["run"]["legacy"] is True
    assert {t["id"] for t in data["tasks"]} == {"TASK-001", "TASK-002"}
    assert {w["worker_id"] for w in data["workers"]} == {worker_id}
    assert len(data["events"]) == 2
    assert len(data["messages"]) == 1
    assert len(data["approvals"]) == 1
    assert {m["id"] for m in data["mail"]} == {"MAIL-0001", "MAIL-0002"}  # both, read and unread
    assert {n["id"] for n in data["notifications"]} == {"NOTIFY-001"}
    # No raw Enum objects leaked through -- everything must be JSON-serializable as-is.
    json.dumps(data)


def test_dump_run_refuses_an_unknown_run(tmp_path):
    ledger.open_run("goal", runs_root=tmp_path)  # just to create the database
    with pytest.raises(ledger.LedgerError):
        ledger.dump_run("run-9999", runs_root=tmp_path)


def test_dump_cli_main_prints_readable_json(tmp_path, capsys):
    run = ledger.open_run("goal", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "a task", runs_root=tmp_path)

    exit_code = ledger.main(["dump", run.run_id, "--runs-root", str(tmp_path)])

    assert exit_code == 0
    out = capsys.readouterr().out
    data = json.loads(out)  # must be valid, parseable JSON
    assert data["run"]["run_id"] == run.run_id
    assert data["tasks"][0]["id"] == task.id


def test_dump_cli_main_writes_to_a_file_with_out(tmp_path, capsys):
    run = ledger.open_run("goal", runs_root=tmp_path)
    out_file = tmp_path / "dump.json"

    exit_code = ledger.main(
        ["dump", run.run_id, "--runs-root", str(tmp_path), "--out", str(out_file)]
    )

    assert exit_code == 0
    assert capsys.readouterr().out == ""  # written to the file, not stdout
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["run"]["run_id"] == run.run_id


def test_dump_cli_main_reports_an_unknown_run_without_crashing(tmp_path, capsys):
    ledger.open_run("goal", runs_root=tmp_path)

    exit_code = ledger.main(["dump", "run-9999", "--runs-root", str(tmp_path)])

    assert exit_code == 1
    assert "run-9999" in capsys.readouterr().err


def test_dump_cli_is_invocable_as_python_dash_m(tmp_path):
    """The exact contract from the brief: `python -m src.orchestration.ledger dump <run_id>
    [--runs-root ...]`."""
    import subprocess

    run = ledger.open_run("goal", runs_root=tmp_path)
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    proc = subprocess.run(
        [sys.executable, "-m", "src.orchestration.ledger", "dump", run.run_id,
         "--runs-root", str(tmp_path)],
        cwd=repo_root, capture_output=True, text=True, timeout=30,
    )

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["run"]["run_id"] == run.run_id
