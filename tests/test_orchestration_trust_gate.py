"""
Unit tests for the orchestration trust gate (#056, #067 P2 S2).

Tests that RunHost gates work in untrusted repositories across all entry points:
start_run, hand_off, elevation_target, _start_orchestrator / restart_orchestrator,
and startup().
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Any


from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG
from src.orchestration import ledger
from src.orchestration.models import RunStatus, TransitionSource
from src.orchestration.orchestrator import (
    ORCHESTRATOR_ENGINES,
    UNTRUSTED_TARGET,
    RunHost,
)
from src.orchestration.scheduler import Scheduler
from scheduler_test_helpers import FakePortFactory, FakeProcessOps, FakeWorktreeOps
import pytest

pytestmark = pytest.mark.medium


class FakeOrchestratorPort:
    def __init__(self, spec, events):
        self.spec = spec
        self.events = events
        self.submitted = []
        self.busy = False
        self.stopped = False

    def start(self):
        pass

    def submit(self, prompt):
        self.submitted.append(prompt)
        return True

    def is_busy(self):
        return self.busy

    def stop(self):
        self.stopped = True

    def pid(self):
        return None


class OrchestratorFactory:
    def __init__(self):
        self.ports = []

    def __call__(self, spec, events):
        port = FakeOrchestratorPort(spec, events)
        self.ports.append(port)
        return port


class GateEnv:
    def __init__(self, tmp_path, *, is_trusted=None, ready=True):
        self.root = tmp_path
        self.runs = tmp_path / "runs"
        self.repo = tmp_path / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        self.wt = tmp_path / "wt"
        self.ops = FakeWorktreeOps(self.wt)
        self.process_ops = FakeProcessOps()
        self.config = dataclasses.replace(ORCHESTRATION_CONFIG, target_repo=None, startup_wait_sec=2.0)
        self.workers = FakePortFactory()
        self.sched = Scheduler(
            runs_root=self.runs,
            config=self.config,
            port_factory=self.workers,
            ops=self.ops,
            worktree_root=self.wt,
            process_ops=self.process_ops,
        )
        self.engine_config = dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
        self.factory = OrchestratorFactory()
        self.is_trusted = is_trusted
        self.host = RunHost(
            self.sched,
            tools=None,
            session_factory=self.factory,
            config=self.config,
            engine_config=self.engine_config,
            runs_root=self.runs,
            cwd_repo=lambda: self.repo,
            list_chores=lambda r, repo: [],
            ready=ready,
            is_trusted=self.is_trusted,
        )

    def notes(self, run_id):
        return ledger.list_notifications(run_id, runs_root=self.runs)

    def close(self):
        self.host.shutdown()
        self.sched.drain(10)
        ledger.close_connections(self.runs)


# ---------------------------------------------------------------------------
# Untrusted gate tests
# ---------------------------------------------------------------------------


def test_start_run_and_handoff_refused_when_untrusted_no_run_recorded(tmp_path):
    """start_run and hand_off refuse untrusted repo, recording no run in ledger."""
    env = GateEnv(tmp_path, is_trusted=lambda r: False)
    try:
        repo_str = str(env.repo)
        expected_refusal = UNTRUSTED_TARGET.format(repo=repo_str)

        # start_run
        res = env.host.start_run("Implement feature X", repo=repo_str)
        assert res == {"refused": expected_refusal}
        assert ledger.list_runs(runs_root=env.runs) == []

        # hand_off
        res_ho = env.host.hand_off("From prompt bar")
        assert res_ho == {"refused": expected_refusal}
        assert ledger.list_runs(runs_root=env.runs) == []
    finally:
        env.close()


def test_start_run_refusal_does_not_feed_live_run(tmp_path):
    """When repo is untrusted, start_run does not feed an existing live run."""
    env = GateEnv(tmp_path, is_trusted=lambda r: False)
    try:
        repo_str = str(env.repo)
        # Seed an existing ACTIVE run in the ledger directly
        run = ledger.open_run("Goal 1", "claude", repo=repo_str, runs_root=env.runs)

        res = env.host.start_run("Goal 2", repo=repo_str)
        assert res == {"refused": UNTRUSTED_TARGET.format(repo=repo_str)}
        # No feed mail was filed
        mails = ledger.list_mail(run.run_id, "orchestrator", runs_root=env.runs)
        assert mails == []
    finally:
        env.close()


def test_elevation_target_refused_when_untrusted(tmp_path):
    """elevation_target refuses untrusted repo so no elevation card is made."""
    env = GateEnv(tmp_path, is_trusted=lambda r: False)
    try:
        repo_str = str(env.repo)
        res = env.host.elevation_target()
        assert res == {"refused": UNTRUSTED_TARGET.format(repo=repo_str)}
        # Branch check was never performed
        assert env.ops.calls_to("current_branch") == []
    finally:
        env.close()


def test_restart_orchestrator_refused_when_untrusted(tmp_path):
    """_start_orchestrator / restart_orchestrator refuse untrusted repo without issuing tokens."""
    env = GateEnv(tmp_path, is_trusted=lambda r: False)
    try:
        repo_str = str(env.repo)
        run = ledger.open_run("Goal", "claude", repo=repo_str, runs_root=env.runs)

        res = env.host.restart_orchestrator(run.run_id)
        assert res == {"refused": UNTRUSTED_TARGET.format(repo=repo_str)}
        assert env.factory.ports == []
    finally:
        env.close()


def test_startup_skips_untrusted_active_run_with_attention_notify(tmp_path):
    """startup() starts no orchestrator for ACTIVE run in untrusted repo and reports it under skipped."""
    env = GateEnv(tmp_path, is_trusted=lambda r: False, ready=False)
    try:
        repo_str = str(env.repo)
        run = ledger.open_run("Goal", "claude", repo=repo_str, runs_root=env.runs)

        report = env.host.startup()
        assert report["started"] == []
        expected_why = (
            f"Run {run.run_id} is in {repo_str}, which isn't trusted any more, so it was left as it is. "
            "Trust the folder again, then restart its orchestrator; or stop the run."
        )
        assert report["skipped"][run.run_id] == expected_why
        assert env.factory.ports == []

        # Notification posted with urgency attention
        notes = env.notes(run.run_id)
        assert len(notes) == 1
        assert notes[0].urgency == "attention"
        assert notes[0].text == expected_why
    finally:
        env.close()


def test_live_run_id(tmp_path):
    """live_run_id returns active run ID if live, or None."""
    env = GateEnv(tmp_path, is_trusted=lambda r: True)
    try:
        repo_str = str(env.repo)
        assert env.host.live_run_id(repo_str) is None

        run = ledger.open_run("Goal", "claude", repo=repo_str, runs_root=env.runs)
        assert env.host.live_run_id(repo_str) == run.run_id
    finally:
        env.close()


def test_active_run_ids(tmp_path):
    """active_run_ids returns all ACTIVE non-legacy runs for repo, oldest first, including past deadline."""
    env = GateEnv(tmp_path, is_trusted=lambda r: True)
    try:
        repo_str = str(env.repo)
        assert env.host.active_run_ids(repo_str) == []

        # 1. Past-deadline run (created 2 hours ago)
        run_stale = ledger.open_run("Goal 1 (stale)", "claude", repo=repo_str, runs_root=env.runs)
        old_time = (datetime.now(timezone.utc) - timedelta(seconds=env.config.run_wall_clock_sec + 3600)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        conn = sqlite3.connect(str(ledger.db_path(env.runs)))
        try:
            conn.execute("UPDATE runs SET created_at = ? WHERE run_id = ?", (old_time, run_stale.run_id))
            conn.commit()
        finally:
            conn.close()

        # 2. Live run (created now, within deadline)
        run_live = ledger.open_run("Goal 2 (live)", "claude", repo=repo_str, runs_root=env.runs)

        # 3. Cancelled / stopped run
        run_cancelled = ledger.open_run("Goal 3 (cancelled)", "claude", repo=repo_str, runs_root=env.runs)
        env.host.stop_run(run_cancelled.run_id)

        # Assert active_run_ids returns the first two in oldest-first order
        assert env.host.active_run_ids(repo_str) == [run_stale.run_id, run_live.run_id]

        # Different repo returns empty list
        assert env.host.active_run_ids("C:/nonexistent/other") == []
    finally:
        env.close()


# ---------------------------------------------------------------------------
# Trusted / open gate tests
# ---------------------------------------------------------------------------


def test_gate_allows_work_when_trusted(tmp_path):
    """When is_trusted returns True, start_run and elevation_target proceed."""
    env = GateEnv(tmp_path, is_trusted=lambda r: True)
    try:
        repo_str = str(env.repo)
        res_el = env.host.elevation_target()
        assert res_el["repo"] == repo_str

        res_sr = env.host.start_run("Do the work", repo=repo_str)
        assert "run_id" in res_sr
        assert res_sr.get("started") is True
    finally:
        env.close()


def test_gate_none_defaults_to_open(tmp_path):
    """When is_trusted is None (the default), existing behaviour is completely preserved."""
    env = GateEnv(tmp_path, is_trusted=None)
    try:
        repo_str = str(env.repo)
        res_sr = env.host.start_run("Do the work", repo=repo_str)
        assert "run_id" in res_sr
        assert res_sr.get("started") is True
    finally:
        env.close()
