"""
The Phase 3 gate (#038): one task provisions a worktree, runs against a fake worker, gets
verified, merges, and tears down. Combines ledger.py + worktree.py + worker.py end-to-end.
#038 O3 C2: verify and merge go through the close operation (`worktree.close`), which syncs,
verifies, merges the recorded tip and records the outcome itself. O3 C3: teardown is its own
step after the worker's process has stopped, gated on `is_merged` confirming the recorded tip:
provision -> commit -> close -> teardown.

Every git operation runs against a throwaway repo created fresh in tmp_path -- never against
this repository's own primary tree (the project's parallel-session rules; the reviewer's explicit note
that Phase 3 is the first phase running real git operations).
Run: python -m pytest tests/test_orchestration_phase3_gate.py
"""

import os
import subprocess
import sys
from dataclasses import replace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.cli_session import EngineSignals
from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG
from src.orchestration import ledger, worktree
from src.orchestration.models import TaskStatus, WorkerState
from src.orchestration.ports import PortSpec, WorkerEvents
from test_orchestration_worker import FakeClaudeWorkerSession, spawn_worker_record
from test_agy_session import Recorder

pytestmark = pytest.mark.medium


def _run(args, cwd):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def hooks_off(tmp_path, monkeypatch):
    """#038 O3 C1: sync and merge run with hooks off; keep the app-owned empty hooks dir under
    tmp_path rather than %LOCALAPPDATA%."""
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(tmp_path / "hooks-off"))


@pytest.fixture
def fake_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _run(["init"], root)
    _run(["symbolic-ref", "HEAD", "refs/heads/main"], root)
    _run(["config", "user.email", "test@example.com"], root)
    _run(["config", "user.name", "Test"], root)
    (root / "src").mkdir()
    (root / "src" / "frame.ts").write_text("export function decodeFrame() {}\n", encoding="utf-8")
    _run(["add", "."], root)
    _run(["commit", "-m", "initial"], root)
    return root


def test_one_task_provisions_runs_verifies_merges_and_tears_down(tmp_path, fake_repo):
    wt_root = tmp_path / "worktrees"
    runs_root = tmp_path / "runs"

    # 1. Plan: a run with one task, its base branch recorded at start (#038 O3 C1, plan Q8).
    run = ledger.open_run(
        "fix the broken import", base_branch=worktree.current_branch(fake_repo), runs_root=runs_root
    )
    assert run.base_branch == "main"
    task = ledger.open_task(
        run.run_id, "Reproduce the failure", touches=["src/frame.ts"], runs_root=runs_root
    )

    # 2. Provision: the worktree is created and the task is claimed.
    # #038 O1 S3 (S5): worker ids are validated (fullmatch(r"w-<run_id>-\d+")) at creation --
    # spawn_worker_record() below goes through the real creation edge, so this id has to match,
    # not the old plain "worker-{task.id}". #038 O3 C1: the claim is keyed by this worker id.
    worker_id = f"w-{run.run_id}-1"
    worktree_path = worktree.provision(
        run.run_id, worker_id, repo=fake_repo, base_branch=run.base_branch, worktree_root=wt_root
    )
    assert ledger.claim_task(run.run_id, task.id, worker_id, runs_root=runs_root) is True
    assert worktree_path.is_dir()
    assert (worktree_path / "src" / "frame.ts").is_file()

    # 3. Run: a fake worker does the task inside the worktree, reporting to the ledger as it goes.
    # #038 O1 step 3: the WorkerRecord itself now comes from the spawn compare-and-set (O4a, not
    # yet built) -- spawn_worker_record() stands in for it, the way it does in
    # test_orchestration_worker.py.
    worker_record = spawn_worker_record(runs_root, run, task, worker_id)
    config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
    signals = EngineSignals()
    # #038 O4a D1: a WorkerSession is a port built from a PortSpec (the worker's whole task set)
    # and the scheduler's WorkerEvents; the gate starts it and sends the brief itself.
    spec = PortSpec(
        run=run, worker=worker_record, tasks=[task], worktree_path=str(worktree_path), engine="claude",
    )
    worker = FakeClaudeWorkerSession(
        spec, WorkerEvents(), engine_config=config, signals=signals, runs_root=runs_root,
    )
    rec = Recorder(signals)
    try:
        worker.start()
        worker.start_task()
        rec.wait_for("done", 1)
    finally:
        worker.stop()

    # worker.py writes telemetry only (plan §2 "Telemetry is not lifecycle"); the CLOSED state
    # this used to assert is the O4a scheduler's close operation, not built yet -- the nearest
    # assertion this phase can make is that the lifecycle state is untouched and telemetry moved.
    worker_record = ledger.get_worker(run.run_id, worker_id, runs_root=runs_root)
    assert worker_record.state == WorkerState.WORKING
    assert "passes now" in worker_record.current_query
    tool_events = [e for e in ledger.list_events(run.run_id, runs_root=runs_root) if e.category == "tool"]
    assert len(tool_events) == 2  # the fake worker's Bash then Edit

    # The fake worker only speaks the NDJSON protocol; committing the change is what a real
    # worker's own tool calls would have done inside the worktree.
    (worktree_path / "src" / "frame.ts").write_text(
        "export function decodeFrame() {} // fixed the import\n", encoding="utf-8"
    )
    _run(["add", "src/frame.ts"], worktree_path)
    _run(["commit", "-m", f"{task.id}: fixed the import"], worktree_path)

    # 4-5. Close (#038 O3 C2): pre-checks, sync (a no-op here, nothing new on main), the verify
    # gate inside the worktree, then the merge of the recorded tip and the recorded outcome.
    result = worktree.close(
        run.run_id, worker_id, repo=fake_repo, runs_root=runs_root,
        verify_command=f'"{sys.executable}" -c "pass"',
    )
    assert result.outcome == "merged", result.message
    assert worktree.is_merged(fake_repo, run.base_branch, result.tip_sha) == result.merge_sha
    assert ledger.get_worker(run.run_id, worker_id, runs_root=runs_root).state == WorkerState.FINISHING

    # 6. Teardown (the worker process has already stopped, above; O3 C3): gated on is_merged
    # confirming the recorded tip. No worktree, no claim branch, contribution landed on main.
    torn = worktree.teardown(run.run_id, worker_id, repo=fake_repo, runs_root=runs_root)
    assert torn.outcome == "removed", torn.message
    assert torn.close_outcome == "merged" and torn.merge_sha == result.merge_sha
    assert not worktree_path.exists()
    assert not worktree.branch_exists(f"claim/{run.run_id}/{worker_id}", cwd=fake_repo)
    assert "fixed the import" in (fake_repo / "src" / "frame.ts").read_text(encoding="utf-8")
    assert [e for e in worktree.worktree_list(fake_repo) if e["branch"] != "main"] == []

    final_task = ledger.get_task(run.run_id, task.id, runs_root=runs_root)
    assert final_task.status == TaskStatus.COMPLETE
    assert final_task.outcome == "merged"
    assert final_task.close_intent.tip_sha == result.tip_sha


def test_a_failing_verify_gate_leaves_the_worktree_open_for_debugging(tmp_path, fake_repo):
    """§4.4: a failing gate means "don't merge yet", not "throw the work away"."""
    wt_root = tmp_path / "worktrees"
    runs_root = tmp_path / "runs"
    run = ledger.open_run("fix the broken import", base_branch="main", runs_root=runs_root)
    task = ledger.open_task(
        run.run_id, "Reproduce the failure", touches=["src/frame.ts"], runs_root=runs_root
    )
    worker_id = f"w-{run.run_id}-1"
    worktree_path = worktree.provision(
        run.run_id, worker_id, repo=fake_repo, base_branch=run.base_branch, worktree_root=wt_root
    )
    assert ledger.claim_task(run.run_id, task.id, worker_id, runs_root=runs_root) is True
    spawn_worker_record(runs_root, run, task, worker_id)

    (worktree_path / "src" / "frame.ts").write_text("still broken\n", encoding="utf-8")
    _run(["add", "src/frame.ts"], worktree_path)
    _run(["commit", "-m", "an attempt that does not actually fix it"], worktree_path)

    result = worktree.close(
        run.run_id, worker_id, repo=fake_repo, runs_root=runs_root,
        verify_command=f'"{sys.executable}" -c "import sys; sys.exit(1)"',
    )

    assert result.outcome == "verify_failed"
    assert ledger.get_task(run.run_id, task.id, runs_root=runs_root).status == TaskStatus.IN_PROGRESS
    assert ledger.get_worker(run.run_id, worker_id, runs_root=runs_root).state == WorkerState.WORKING
    assert worktree_path.is_dir()  # never merged, never torn down
    assert worktree.branch_exists(f"claim/{run.run_id}/{worker_id}", cwd=fake_repo)
    # O3 C3: nothing merged, so teardown keeps the work for debugging instead of removing it.
    torn = worktree.teardown(run.run_id, worker_id, repo=fake_repo, runs_root=runs_root)
    assert torn.outcome == "kept", torn.message
    assert worktree_path.is_dir()
    assert worktree.branch_exists(f"claim/{run.run_id}/{worker_id}", cwd=fake_repo)
    assert "still broken" not in (fake_repo / "src" / "frame.ts").read_text(encoding="utf-8")
