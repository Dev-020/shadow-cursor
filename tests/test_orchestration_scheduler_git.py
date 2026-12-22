"""
#038 O4a step D3: the scheduler's integration tests -- the only ones that leave the fakes.

- The full lifecycle with the real `WorktreeOps` (real git, a throwaway repo under tmp_path) and a
  fake port that commits like a worker: the merge commit lands on the base branch with the
  recorded tip as its second parent, and teardown removes the claim.
- A `conflicts` close going back to the worker as mail (real git).
- The real `WorkerSession` wired to tests/fake_worker.py (fake worktree ops, no git): the port's
  callbacks reach the scheduler, and an exit gives INTERRUPTED with no restart.

Never against this repository's own primary tree (the project's parallel-session rules).
Run: python -m pytest tests/test_orchestration_scheduler_git.py
"""

import dataclasses
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG
from src.orchestration import ledger
from src.orchestration.models import RunStatus, TaskStatus, WorkerState
from src.orchestration.scheduler import Scheduler
from scheduler_test_helpers import FakePortFactory, FakeWorktreeOps, wait_until

pytestmark = pytest.mark.medium

PASS = "exit 0"
FAKE_WORKER = os.path.join(os.path.dirname(__file__), "fake_worker.py")


def _git(args, cwd):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _commit(tree, rel, text, message):
    path = Path(tree) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(["add", rel], tree)
    _git(["commit", "-m", message], tree)
    return _git(["rev-parse", "HEAD"], tree)


@pytest.fixture(autouse=True)
def hooks_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(tmp_path / "hooks-off"))


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    root = tmp_path_factory.mktemp("scheduler-template") / "repo"
    root.mkdir()
    _git(["init"], root)
    _git(["symbolic-ref", "HEAD", "refs/heads/main"], root)
    _git(["config", "user.email", "test@example.com"], root)
    _git(["config", "user.name", "Test"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('app')\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-m", "initial"], root)
    return root


@pytest.fixture
def git_env(tmp_path, repo_template):
    repo = tmp_path / "repo"
    shutil.copytree(repo_template, repo)
    ports = FakePortFactory()
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, verify_command=PASS)
    sched = Scheduler(runs_root=tmp_path / "runs", config=cfg, port_factory=ports, worktree_root=tmp_path / "wt")
    yield sched, ports, repo, tmp_path
    sched.shutdown()
    sched.drain(10)
    ledger.close_connections(tmp_path / "runs")


def _start(sched, ports, repo, runs_root):
    run = sched.start_run("real git", repo=repo)
    task = ledger.open_task(run.run_id, "feature", touches=["src/**"], runs_root=runs_root)
    wid = sched.spawn(run.run_id, [task.id])["worker_id"]
    assert sched.drain(10)
    port = ports.port(wid)
    port.started()
    return run, task, wid, port


def test_the_full_lifecycle_with_real_git_merges_the_recorded_tip(git_env):
    sched, ports, repo, tmp = git_env
    runs_root = tmp / "runs"
    run, task, wid, port = _start(sched, ports, repo, runs_root)
    assert run.base_branch == "main"
    tree = Path(port.spec.worktree_path)
    assert tree == (tmp / "wt" / run.run_id / wid).resolve() and _git(["branch", "--show-current"], tree) == f"claim/{run.run_id}/{wid}"

    port.model_turn()
    _commit(tree, "src/feature.py", "def feature():\n    return 1\n", "add the feature")  # the worker's work
    assert sched.finish(run.run_id, wid) == {"closing": wid}
    assert sched.drain(30)

    assert ledger.get_worker(run.run_id, wid, runs_root=runs_root).state == WorkerState.FINISHING
    recorded = ledger.get_task(run.run_id, task.id, runs_root=runs_root)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "merged"
    tip = recorded.close_intent.tip_sha
    merge = _git(["rev-parse", "main"], repo)
    assert _git(["rev-parse", "main^2"], repo) == tip
    assert (repo / "src" / "feature.py").exists()  # the primary tree has the work
    assert merge in port.submitted[-1]  # the worker's outcome turn names the merge

    port.turn_ended()
    assert sched.drain(30)
    assert ledger.get_worker(run.run_id, wid, runs_root=runs_root).state == WorkerState.CLOSED
    assert not tree.exists()
    assert _git(["branch", "--list", f"claim/{run.run_id}/{wid}"], repo) == ""
    notices = [m.body for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=runs_root)]
    assert any("is closed" in b and merge in b for b in notices)
    assert sched.end_run(run.run_id) == {"ended": "done"}
    assert ledger.get_run(run.run_id, runs_root=runs_root).status == RunStatus.DONE


def test_a_conflicting_close_goes_back_to_the_worker_as_mail(git_env):
    sched, ports, repo, tmp = git_env
    runs_root = tmp / "runs"
    run, task, wid, port = _start(sched, ports, repo, runs_root)
    tree = Path(port.spec.worktree_path)
    _commit(repo, "src/app.py", "print('base changed it')\n", "base edit")  # someone else landed first
    _commit(tree, "src/app.py", "print('worker changed it')\n", "worker edit")
    assert sched.finish(run.run_id, wid) == {"closing": wid}
    assert sched.drain(30)

    assert ledger.get_worker(run.run_id, wid, runs_root=runs_root).state == WorkerState.WORKING
    assert ledger.get_task(run.run_id, task.id, runs_root=runs_root).status == TaskStatus.IN_PROGRESS
    [mail] = ledger.list_unread(run.run_id, wid, runs_root=runs_root)
    assert mail.kind == "outcome" and "conflicts" in mail.body and "src/app.py" in mail.body
    assert "resolve the conflicts" in mail.body and mail.delivered_at
    assert mail.body in port.submitted[-1]
    assert any("close: conflicts" in m.body for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=runs_root))
    assert _git(["rev-parse", "main"], repo) != _git(["rev-parse", f"claim/{run.run_id}/{wid}"], repo)
    assert _git(["log", "-1", "--format=%s", "main"], repo) == "base edit"  # nothing merged


def test_the_real_worker_session_reports_to_the_scheduler_and_an_exit_interrupts_without_restart(tmp_path):
    from src.cli_session import EngineSignals
    from src.orchestration.worker import WorkerSession

    class FakeClaudeWorkerSession(WorkerSession):
        def _command(self):
            return [sys.executable, FAKE_WORKER]

    sessions = []
    engine_config = dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))

    def factory(spec, events):
        session = FakeClaudeWorkerSession(
            spec, events, config=ORCHESTRATION_CONFIG, engine_config=engine_config,
            runs_root=tmp_path, signals=EngineSignals(),
        )
        sessions.append(session)
        return session

    ops = FakeWorktreeOps(tmp_path / "wt")
    sched = Scheduler(runs_root=tmp_path, port_factory=factory, ops=ops, worktree_root=tmp_path / "wt")
    try:
        repo = tmp_path / "repo"
        run = sched.start_run("real session", repo=repo)
        task = ledger.open_task(run.run_id, "fix the build", touches=["src/**"], runs_root=tmp_path)
        wid = sched.spawn(run.run_id, [task.id], brief="fix it")["worker_id"]

        def worker():
            return ledger.get_worker(run.run_id, wid, runs_root=tmp_path)

        # on_started -> WORKING and the brief; the fake answers with two tool uses and a result.
        wait_until(lambda: worker().state == WorkerState.WORKING, timeout=15)
        wait_until(lambda: worker().turns == 3 and not sessions[0].is_busy(), timeout=15)
        assert worker().tokens == 520
        transcript = sched.transcript_path(run.run_id, wid)
        lines = transcript.read_text(encoding="utf-8").splitlines()
        assert any('"type": "result"' in line for line in lines) and any('"tool_use"' in line for line in lines)

        # Mail delivered as a turn; this one makes the fake exit mid-turn.
        assert sched.redirect(run.run_id, wid, "EXIT_TASK now")["delivered"] is True
        wait_until(lambda: worker().state == WorkerState.INTERRUPTED, timeout=15)
        events = [e.text for e in ledger.list_events(run.run_id, runs_root=tmp_path)]
        assert f"worker {wid}: working -> interrupted (process)" in events
        # The notice is filed just after the transition (on the port's thread): wait for it rather
        # than read it at once (a full-suite run under load saw it one step late).
        def notices():
            return [m.body for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=tmp_path)]

        wait_until(lambda: any("interrupted" in b and "not restarted" in b for b in notices()), timeout=15)
        assert any("interrupted" in b and "not restarted" in b for b in notices())
        assert len(sessions) == 1  # no new port
        session = sessions[0]
        assert session.proc is None or session.proc.poll() is not None  # and no restart
        assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path).status == TaskStatus.IN_PROGRESS
    finally:
        sched.shutdown()
        sched.drain(10)
        for session in sessions:
            session.stop()
        ledger.close_connections(tmp_path)


def test_scheduler_git_second_repo_with_own_verify_command(git_env, repo_template):
    """A second repository, its own command: hook answer runs in worker worktree under wt, exits 0, merges tip into main."""
    sched, ports, _repo, tmp = git_env
    runs_root = tmp / "runs"
    repo_a = tmp / "repo_a"
    shutil.copytree(repo_template, repo_a)

    log_file = tmp / "verify_log.txt"
    script = tmp / "verify_script.py"
    script.write_text(
        f"import os\nwith open(r'{log_file}', 'a', encoding='utf-8') as f:\n    f.write(os.getcwd() + '\\n')\n",
        encoding="utf-8",
    )
    cmd = f'"{sys.executable}" "{script}"'
    sched.set_verify_for(lambda r: cmd if Path(r).resolve() == repo_a.resolve() else None)

    run, task, wid, port = _start(sched, ports, repo_a, runs_root)
    tree = Path(port.spec.worktree_path)

    port.model_turn()
    _commit(tree, "src/feature_a.py", "print('feature_a')\n", "work in A")
    assert sched.finish(run.run_id, wid) == {"closing": wid}
    assert sched.drain(30)

    assert ledger.get_worker(run.run_id, wid, runs_root=runs_root).state == WorkerState.FINISHING
    recorded = ledger.get_task(run.run_id, task.id, runs_root=runs_root)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "merged"
    tip = recorded.close_intent.tip_sha
    assert _git(["rev-parse", "main^2"], repo_a) == tip
    assert (repo_a / "src" / "feature_a.py").exists()

    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    recorded_folder = Path(lines[0]).resolve()
    assert recorded_folder == tree.resolve()
    assert recorded_folder.is_relative_to((tmp / "wt").resolve())
    assert not recorded_folder.is_relative_to(repo_a.resolve())
    assert not recorded_folder.is_relative_to(Path(os.getcwd()).resolve())


def test_scheduler_git_vault_no_tests(git_env):
    """A vault, no tests: hook answer is '', primary tree gets .obsidian/workspace.json, close merges without running verify."""
    sched, ports, _repo, tmp = git_env
    runs_root = tmp / "runs"
    repo_v = tmp / "vault_v"
    repo_v.mkdir()
    _git(["init"], repo_v)
    _git(["symbolic-ref", "HEAD", "refs/heads/main"], repo_v)
    _git(["config", "user.email", "test@example.com"], repo_v)
    _git(["config", "user.name", "Test"], repo_v)
    _git(["config", "core.autocrlf", "false"], repo_v)
    (repo_v / ".gitignore").write_text(".obsidian/\n", encoding="utf-8")
    (repo_v / "Home.md").write_text("# Home\n", encoding="utf-8")
    _git(["add", "."], repo_v)
    _git(["commit", "-m", "init vault"], repo_v)

    log_file = tmp / "verify_log.txt"
    script = tmp / "verify_script.py"
    script.write_text(
        f"import os\nwith open(r'{log_file}', 'a', encoding='utf-8') as f:\n    f.write(os.getcwd() + '\\n')\n",
        encoding="utf-8",
    )
    cmd = f'"{sys.executable}" "{script}"'

    # Vault hook answer is ""
    sched.set_verify_for(lambda r: "" if Path(r).resolve() == repo_v.resolve() else cmd)

    run = sched.start_run("vault run", repo=repo_v)
    task = ledger.open_task(run.run_id, "vault task", touches=["*.md"], runs_root=runs_root)
    wid = sched.spawn(run.run_id, [task.id])["worker_id"]
    assert sched.drain(10)
    port = ports.port(wid)
    port.started()

    tree = Path(port.spec.worktree_path)
    port.model_turn()
    _commit(tree, "Research.md", "# Research\n", "worker research note")

    # Between worker start and close: write V/.obsidian/workspace.json in V's primary tree
    obs_dir = repo_v / ".obsidian"
    obs_dir.mkdir(parents=True, exist_ok=True)
    (obs_dir / "workspace.json").write_text('{"active": "Home.md"}\n', encoding="utf-8")

    assert sched.finish(run.run_id, wid) == {"closing": wid}
    assert sched.drain(30)

    # Merged, never awaiting_user, and script's file gets no new line
    assert ledger.get_worker(run.run_id, wid, runs_root=runs_root).state == WorkerState.FINISHING
    recorded = ledger.get_task(run.run_id, task.id, runs_root=runs_root)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "merged"
    assert _git(["rev-parse", "main^2"], repo_v) == recorded.close_intent.tip_sha
    assert (repo_v / "Research.md").exists()

    assert not log_file.exists() or log_file.read_text(encoding="utf-8") == ""


def test_scheduler_git_vault_unignored_obsidian_waits_for_user_d3(git_env):
    """D3, pinned: .gitignore doesn't cover .obsidian/, file tracked and changed in primary tree -> awaiting_user."""
    sched, ports, _repo, tmp = git_env
    runs_root = tmp / "runs"
    repo_v = tmp / "vault_v_d3"
    repo_v.mkdir()
    _git(["init"], repo_v)
    _git(["symbolic-ref", "HEAD", "refs/heads/main"], repo_v)
    _git(["config", "user.email", "test@example.com"], repo_v)
    _git(["config", "user.name", "Test"], repo_v)
    _git(["config", "core.autocrlf", "false"], repo_v)
    (repo_v / "Home.md").write_text("# Home\n", encoding="utf-8")
    obs_dir = repo_v / ".obsidian"
    obs_dir.mkdir()
    (obs_dir / "workspace.json").write_text('{"version": 1}\n', encoding="utf-8")
    _git(["add", "."], repo_v)
    _git(["commit", "-m", "init with tracked obsidian"], repo_v)

    sched.set_verify_for(lambda r: "")

    run = sched.start_run("vault run d3", repo=repo_v)
    task = ledger.open_task(run.run_id, "vault task d3", touches=["*.md"], runs_root=runs_root)
    wid = sched.spawn(run.run_id, [task.id])["worker_id"]
    assert sched.drain(10)
    port = ports.port(wid)
    port.started()

    tree = Path(port.spec.worktree_path)
    port.model_turn()
    _commit(tree, "Research.md", "# Research\n", "worker research note")

    # In primary tree, tracked workspace.json is modified
    (obs_dir / "workspace.json").write_text('{"version": 2}\n', encoding="utf-8")

    before_head = _git(["rev-parse", "main"], repo_v)
    assert sched.finish(run.run_id, wid) == {"closing": wid}
    assert sched.drain(30)

    # Waits for user (awaiting_user)
    assert ledger.get_worker(run.run_id, wid, runs_root=runs_root).state == WorkerState.WORKING
    recorded = ledger.get_task(run.run_id, task.id, runs_root=runs_root)
    assert recorded.status == TaskStatus.IN_PROGRESS

    [mail] = ledger.list_unread(run.run_id, wid, runs_root=runs_root)
    assert "awaiting_user" in mail.body

    notifications = ledger.list_notifications(run.run_id, runs_root=runs_root)
    assert any("waiting on the user" in n.text for n in notifications)

    # Base branch untouched
    assert _git(["rev-parse", "main"], repo_v) == before_head


def test_scheduler_git_not_trusted_any_more_waits_for_user(git_env, repo_template):
    """Not trusted any more: hook answers None -> awaiting_user, base branch unchanged, no line in script file."""
    sched, ports, _repo, tmp = git_env
    runs_root = tmp / "runs"
    repo_a = tmp / "repo_a_untrusted"
    shutil.copytree(repo_template, repo_a)

    log_file = tmp / "verify_log.txt"
    script = tmp / "verify_script.py"
    script.write_text(
        f"import os\nwith open(r'{log_file}', 'a', encoding='utf-8') as f:\n    f.write(os.getcwd() + '\\n')\n",
        encoding="utf-8",
    )

    # Hook answers None: repo is not trusted
    sched.set_verify_for(lambda r: None)

    run, task, wid, port = _start(sched, ports, repo_a, runs_root)
    tree = Path(port.spec.worktree_path)

    port.model_turn()
    _commit(tree, "src/feature_a.py", "print('feature_a')\n", "work in A")

    before_head = _git(["rev-parse", "main"], repo_a)
    assert sched.finish(run.run_id, wid) == {"closing": wid}
    assert sched.drain(30)

    # Outcome is awaiting_user, base branch unchanged, no line in script file
    assert ledger.get_worker(run.run_id, wid, runs_root=runs_root).state == WorkerState.WORKING
    recorded = ledger.get_task(run.run_id, task.id, runs_root=runs_root)
    assert recorded.status == TaskStatus.IN_PROGRESS

    [mail] = ledger.list_unread(run.run_id, wid, runs_root=runs_root)
    assert "awaiting_user" in mail.body
    assert str(repo_a) in mail.body

    assert _git(["rev-parse", "main"], repo_a) == before_head
    assert not log_file.exists() or log_file.read_text(encoding="utf-8") == ""

    notifications = ledger.list_notifications(run.run_id, runs_root=runs_root)
    assert any(str(repo_a) in n.text and "waiting on the user" in n.text for n in notifications)
