"""
#038 O4b step R3: the crash-point matrix against real git (brief internal notes,
plan §6.1 "(O4b) resume after a crash at each point").

Each crash point is built by recording the ledger state and the git state directly, as the app
left them when it died: the spawn's compare-and-set and STARTING -> WORKING in the ledger, the
claim as `git worktree add` makes it, the close's intent and step-4 compare-and-set, a real
`git merge --no-ff` for "merged" and `git merge --no-ff --no-commit` for a leftover `MERGE_HEAD`.
No scheduler owned any of it in this process (the one that did is gone), so a fresh scheduler B,
with the real `WorktreeOps`, calls `resume()`. Resume must never report a false COMPLETE, never
merge twice and never lose mail.

Also: `settle_primary_tree` against real git (an owned, an unowned and a chore-owned
`MERGE_HEAD`; a stale and a busy `merge.lock`; a leftover `index.lock`), and a crash between a
FINISHING worker's teardown and its FINISHING -> CLOSED, followed by a second resume.

Never against this repository's own primary tree (the project's parallel-session rules): every repo is a
copy of a throwaway template under tmp_path. Fake ports and fake process operations: no CLI.
Run: python -m pytest tests/test_orchestration_resume_git.py
"""

import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, worktree
from src.orchestration.models import CloseIntent, TaskStatus, TransitionSource, WorkerState
from src.orchestration.scheduler import Scheduler, WorktreeOps
from scheduler_test_helpers import FakePortFactory, FakeProcessOps, step4_enter, step4_leave

pytestmark = pytest.mark.medium

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER
PROCESS = TransitionSource.PROCESS
PASS = "exit 0"  # the verify gate, run with shell=True: passes without starting a Python


class Crash(BaseException):
    """The app dying in the middle of resume: not an Exception, so nothing in the scheduler
    catches it."""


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
    _git(["commit", "-q", "-m", message], tree)


def _merges(repo):
    """The merge commits on main, newest first."""
    out = _git(["rev-list", "--merges", "main"], repo)
    return out.split() if out else []


def _merge_head(repo):
    proc = subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=str(repo), capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


@pytest.fixture(autouse=True)
def hooks_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(tmp_path / "hooks-off"))


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    root = tmp_path_factory.mktemp("resume-template") / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["symbolic-ref", "HEAD", "refs/heads/main"], root)
    _git(["config", "user.email", "test@example.com"], root)
    _git(["config", "user.name", "Test"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('app')\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "initial"], root)
    return root


@pytest.fixture
def env(tmp_path, repo_template):
    """`env.scheduler(ops=None)` builds a scheduler on the shared runs root (B after the crash, and
    C after a second one); every one is shut down at the end, never during the test."""
    repo = tmp_path / "repo"
    shutil.copytree(repo_template, repo)
    runs_root = tmp_path / "runs"
    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, verify_command=PASS, merge_lock_wait_sec=0.2)
    built = []

    def scheduler(ops=None):
        ports = FakePortFactory()
        sched = Scheduler(
            runs_root=runs_root, config=cfg, port_factory=ports, ops=ops, worktree_root=tmp_path / "wt",
            process_ops=FakeProcessOps(),
        )
        built.append(sched)
        return SimpleNamespace(sched=sched, ports=ports)

    yield SimpleNamespace(repo=repo, root=runs_root, wt=tmp_path / "wt", scheduler=scheduler)
    for sched in built:
        sched.shutdown()
        sched.drain(10)
    ledger.close_connections(runs_root)


def _run(env, goal="resume with real git"):
    return ledger.open_run(goal, repo=str(env.repo), base_branch="main", runs_root=env.root)


def _started(env, *, commit=True):
    """What a spawn left before the crash: the spawn's compare-and-set, the claim (`git worktree
    add -b claim/<run>/<worker>` from main, where `provision` puts it), STARTING -> WORKING; then
    the worker's one commit."""
    run = _run(env)
    task = ledger.open_task(run.run_id, "feature", touches=["src/**"], runs_root=env.root)
    tree_of = lambda wid: (env.wt / run.run_id / wid).resolve()  # noqa: E731
    worker = ledger.spawn_worker_checked(
        run.run_id, [task.id], engine="claude", max_workers=3, max_spawns=5, wall_clock_sec=3600,
        worktree_path=lambda wid: str(tree_of(wid)), brief="build the feature", runs_root=env.root,
    )
    wid = worker.worker_id
    tree = tree_of(wid)
    _git(["worktree", "add", "-q", "-b", worktree.branch_name(run.run_id, wid), str(tree), "main"], env.repo)
    ledger.transition(
        run.run_id, "worker", [wid], expect=WorkerState.STARTING, to=WorkerState.WORKING, source=PROCESS,
        runs_root=env.root,
    )
    if commit:
        _commit(tree, "src/feature.py", "def feature():\n    return 1\n", "add the feature")
    return run, task, wid, tree


def _worker(env, run, wid):
    return ledger.get_worker(run.run_id, wid, runs_root=env.root)


def _task(env, run, tid):
    return ledger.get_task(run.run_id, tid, runs_root=env.root)


def _transitions(env, run, wid):
    prefix = f"worker {wid}: "
    return [
        e.text[len(prefix):] for e in ledger.list_events(run.run_id, runs_root=env.root)
        if e.worker_id == wid and e.text.startswith(prefix) and " -> " in e.text
    ]


def _notices(env, run):
    return [m.body for m in ledger.list_unread(run.run_id, "orchestrator", runs_root=env.root) if m.from_ == "system"]


def _notifications(env, run):
    return ledger.list_notifications(run.run_id, runs_root=env.root)


def _close_intent(env, run, wid):
    """Close step 2 as `worktree.close` records it: the intent (the branch's tip and the base
    branch's SHA now) on every task, then close step 4's compare-and-set: tasks and worker
    CLOSING. Returns the intent."""
    worker = _worker(env, run, wid)
    branch = worktree.branch_name(run.run_id, wid)
    tip, base = _git(["rev-parse", branch, "main"], env.repo).split()
    intent = CloseIntent(branch=branch, tip_sha=tip, base_ref="main", base_sha=base)
    ledger.transaction(
        run.run_id,
        [{"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.IN_PROGRESS, "fields": {"close_intent": intent}}],
        source=TOOL, runs_root=env.root,
    )
    assert step4_enter(run.run_id, wid, env.root) is None
    return intent


def _real_merge(env, intent):
    """Close step 5, the merge itself, as the close runs it: `--no-ff`, the recorded tip."""
    _git(["merge", "-q", "--no-ff", "-m", f"Merge {intent.branch}", intent.tip_sha], env.repo)
    return _git(["rev-parse", "main"], env.repo)


def _resume(b, **kwargs):
    report = b.sched.resume(**kwargs)
    assert b.sched.drain(10)
    return report


def _entry(report, run):
    return report["runs"][run.run_id]


def _claim_gone(env, run, wid, tree):
    return not tree.exists() and _git(["branch", "--list", worktree.branch_name(run.run_id, wid)], env.repo) == ""


# ---------------------------------------------------------------------------
# The five §6.1 crash points
# ---------------------------------------------------------------------------


def test_crash_point_1_mid_work_is_rebriefed_in_the_adopted_worktree_with_its_mail(env):
    run, task, wid, tree = _started(env)
    mail = ledger.file_mail(run.run_id, "orchestrator", wid, "note", "also update the README", runs_root=env.root)

    b = env.scheduler()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "rebriefed"}
    assert _worker(env, run, wid).state == WorkerState.WORKING
    new = b.ports.port(wid)
    assert Path(new.spec.worktree_path).resolve() == tree.resolve()  # adopted, not provisioned again
    assert _git(["log", "-1", "--format=%s"], tree) == "add the feature"  # its work is untouched
    new.started()
    [brief] = new.submitted
    assert "The app restarted" in brief and mail.id in brief and "also update the README" in brief
    assert _task(env, run, task.id).status == TaskStatus.IN_PROGRESS
    assert _merges(env.repo) == []


def test_crash_point_2_intent_without_a_merge_aborts_the_owned_merge_head_and_merges_once_later(env):
    run, task, wid, tree = _started(env)
    intent = _close_intent(env, run, wid)
    _git(["merge", "-q", "--no-ff", "--no-commit", intent.tip_sha], env.repo)  # killed mid-merge
    assert _merge_head(env.repo) == intent.tip_sha

    b = env.scheduler()
    report = _resume(b)
    entry = _entry(report, run)
    assert "aborted" in entry["repo"]["merge_head"]
    assert _merge_head(env.repo) is None and _git(["status", "--porcelain"], env.repo) == ""
    assert entry["workers"] == {wid: "rebriefed"}
    assert _task(env, run, task.id).status == TaskStatus.IN_PROGRESS
    assert _transitions(env, run, wid)[-3:] == [
        "closing -> working (tool)", "working -> interrupted (process)", "interrupted -> working (tool)",
    ]
    new = b.ports.port(wid)
    new.started()
    assert "call finish_task again" in new.submitted[0]
    assert _merges(env.repo) == []

    # The worker calls finish_task again: a new close, from step 1, merges exactly once.
    assert b.sched.finish(run.run_id, wid) == {"closing": wid}
    assert b.sched.drain(30)
    assert _worker(env, run, wid).state == WorkerState.FINISHING
    recorded = _task(env, run, task.id)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "merged"
    [merge] = _merges(env.repo)
    assert _git(["rev-parse", f"{merge}^2"], env.repo) == intent.tip_sha


def test_crash_point_3_after_the_merge_before_complete_is_completed_and_finalized(env):
    run, task, wid, tree = _started(env)
    intent = _close_intent(env, run, wid)
    merge = _real_merge(env, intent)

    b = env.scheduler()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    recorded = _task(env, run, task.id)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "merged"
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert _transitions(env, run, wid)[-2:] == ["closing -> finishing (tool)", "finishing -> closed (process)"]
    assert _merges(env.repo) == [merge]  # no second merge commit
    assert _claim_gone(env, run, wid, tree)
    assert any("is closed" in n and merge in n for n in _notices(env, run))
    assert b.ports.ports == []


def test_crash_point_4_after_complete_before_teardown_is_finalized(env):
    run, task, wid, tree = _started(env)
    intent = _close_intent(env, run, wid)
    merge = _real_merge(env, intent)
    step4_leave(run.run_id, wid, env.root, "merged")  # COMPLETE, FINISHING

    b = env.scheduler()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert _transitions(env, run, wid)[-1] == "finishing -> closed (process)"
    assert _merges(env.repo) == [merge]
    assert _claim_gone(env, run, wid, tree)


def test_crash_point_5_a_persisted_stop_stops_without_a_merge_and_is_moot_with_one(env):
    """Two workers of one run, each CLOSING with a persisted stop: the one whose merge never
    happened is STOPPED with the stop's own source and its tasks CANCELLED, never COMPLETE (its
    claim, which has a commit, is kept); the one whose merge exists is COMPLETE and the stop moot."""
    run, task, w_stop, t_stop = _started(env)
    _close_intent(env, run, w_stop)
    ledger.request_stop(run.run_id, w_stop, source=USER, reason="not needed", runs_root=env.root)
    # A second worker in the same run, merged before the crash.
    task2 = ledger.open_task(run.run_id, "docs", touches=["docs/**"], runs_root=env.root)
    w_moot = ledger.spawn_worker_checked(
        run.run_id, [task2.id], engine="claude", max_workers=3, max_spawns=5, wall_clock_sec=3600,
        worktree_path=lambda wid: str((env.wt / run.run_id / wid).resolve()), runs_root=env.root,
    ).worker_id
    t_moot = (env.wt / run.run_id / w_moot).resolve()
    _git(["worktree", "add", "-q", "-b", worktree.branch_name(run.run_id, w_moot), str(t_moot), "main"], env.repo)
    ledger.transition(run.run_id, "worker", [w_moot], expect=WorkerState.STARTING, to=WorkerState.WORKING, source=PROCESS, runs_root=env.root)
    _commit(t_moot, "docs/feature.md", "# feature\n", "document the feature")
    merge = _real_merge(env, _close_intent(env, run, w_moot))
    ledger.request_stop(run.run_id, w_moot, source=USER, reason="not needed", runs_root=env.root)

    b = env.scheduler()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {w_stop: "stopped", w_moot: "finalized"}

    assert _worker(env, run, w_stop).state == WorkerState.STOPPED
    assert _transitions(env, run, w_stop)[-1] == "interrupted -> stopped (user)"
    assert _task(env, run, task.id).status == TaskStatus.CANCELLED
    task_moves = [e.text for e in ledger.list_events(run.run_id, runs_root=env.root) if e.text.startswith(f"task {task.id}: ")]
    assert not any("-> complete" in t for t in task_moves)
    assert t_stop.exists() and _git(["branch", "--list", worktree.branch_name(run.run_id, w_stop)], env.repo) != ""

    recorded = _task(env, run, task2.id)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "merged"
    assert _worker(env, run, w_moot).state == WorkerState.CLOSED
    assert any("is moot" in n.text and w_moot in n.text for n in _notifications(env, run))
    assert _claim_gone(env, run, w_moot, t_moot)

    assert _merges(env.repo) == [merge]  # only the one merge from before the crash
    assert b.ports.ports == []


def test_a_no_changes_intent_completes_as_no_changes(env):
    run, task, wid, tree = _started(env, commit=False)
    intent = _close_intent(env, run, wid)
    assert intent.tip_sha == intent.base_sha

    b = env.scheduler()
    report = _resume(b)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    recorded = _task(env, run, task.id)
    assert recorded.status == TaskStatus.COMPLETE and recorded.outcome == "no_changes"
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert _merges(env.repo) == []
    assert _claim_gone(env, run, wid, tree)


def test_a_crash_between_teardown_and_closed_is_finalized_by_the_next_resume(env):
    run, task, wid, tree = _started(env)
    intent = _close_intent(env, run, wid)
    merge = _real_merge(env, intent)
    step4_leave(run.run_id, wid, env.root, "merged")

    def teardown_then_crash(*args, **kwargs):
        worktree.teardown(*args, **kwargs)
        raise Crash()

    b = env.scheduler(ops=WorktreeOps(teardown=teardown_then_crash))
    with pytest.raises(Crash):
        b.sched.resume()
    assert _claim_gone(env, run, wid, tree)  # the teardown ran...
    assert _worker(env, run, wid).state == WorkerState.FINISHING  # ...but FINISHING -> CLOSED didn't

    c = env.scheduler()
    report = _resume(c)
    assert _entry(report, run)["workers"] == {wid: "finalized"}
    assert _worker(env, run, wid).state == WorkerState.CLOSED
    assert _transitions(env, run, wid).count("finishing -> closed (process)") == 1
    events = [e.text for e in ledger.list_events(run.run_id, runs_root=env.root)]
    assert any("already gone" in e for e in events if e.startswith(f"teardown of worker {wid}: removed"))
    assert _merges(env.repo) == [merge]


# ---------------------------------------------------------------------------
# The primary tree (decision 9), against real git
# ---------------------------------------------------------------------------


def _side_commit(env, branch):
    """A commit on a new branch `branch` of the primary tree, which stays on main."""
    _git(["checkout", "-q", "-b", branch], env.repo)
    _commit(env.repo, f"side/{branch.replace('/', '_')}.txt", branch, f"work on {branch}")
    sha = _git(["rev-parse", "HEAD"], env.repo)
    _git(["checkout", "-q", "main"], env.repo)
    return sha


def test_an_unowned_merge_head_is_left_alone_and_reported(env):
    run = _run(env, "user's own merge")
    theirs = _side_commit(env, "feature-x")
    _git(["merge", "-q", "--no-ff", "--no-commit", theirs], env.repo)

    b = env.scheduler()
    report = _resume(b)
    entry = _entry(report, run)
    assert "left alone" in entry["repo"]["merge_head"]
    assert _merge_head(env.repo) == theirs  # the user's merge is untouched
    [note] = [n for n in _notifications(env, run) if "resumed after the app restarted" in n.text]
    assert note.urgency == "attention" and "isn't the app's" in note.text


def test_a_busy_merge_lock_skips_the_merge_head_step_and_a_chore_owned_merge_head_is_aborted_later(env):
    """A live owner's merge.lock: reported, and the MERGE_HEAD step skipped (nothing aborted under
    someone else's lock). Once it is free, the next resume aborts the MERGE_HEAD, which a chore
    branch of the run owns (chores record no intent; their branch is the app's own)."""
    run = _run(env, "a live merge elsewhere")
    chore_tip = _side_commit(env, f"chore/{run.run_id}/c1")
    _git(["merge", "-q", "--no-ff", "--no-commit", chore_tip], env.repo)
    held = worktree.MergeLock(worktree.git_dir(env.repo) / "merge.lock", wait_sec=0).acquire()  # a live owner
    try:
        b = env.scheduler()  # merge_lock_wait_sec=0.2, not the default 30 s
        report = _resume(b)
        repo_entry = _entry(report, run)["repo"]
        assert repo_entry["merge_lock"].startswith("held by a live owner")
        assert repo_entry["merge_head"].endswith("skipped")
        assert _merge_head(env.repo) == chore_tip  # not aborted under someone else's lock
        [note] = [n for n in _notifications(env, run) if "resumed after the app restarted" in n.text]
        assert note.urgency == "attention" and "merge.lock" in note.text
    finally:
        held.release()

    # Once the lock is free, the next resume settles it: the chore's MERGE_HEAD is aborted.
    report = _resume(b)
    assert "aborted" in _entry(report, run)["repo"]["merge_head"]
    assert _merge_head(env.repo) is None and _git(["status", "--porcelain"], env.repo) == ""


def test_a_stale_merge_lock_is_reclaimed_and_an_index_lock_is_reported_and_kept(env):
    run = _run(env, "leftover locks")
    gdir = worktree.git_dir(env.repo)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (gdir / "merge.lock").write_text(json.dumps({"pid": dead.pid, "start_time": 1, "nonce": "old"}), encoding="utf-8")
    (gdir / "index.lock").write_text("", encoding="utf-8")

    b = env.scheduler()
    report = _resume(b)
    repo_entry = _entry(report, run)["repo"]
    assert repo_entry["merge_lock"] == "a stale merge.lock was reclaimed"
    assert not (gdir / "merge.lock").exists()  # reclaimed, then released
    events = [e.text for e in ledger.list_events(run.run_id, runs_root=env.root)]
    assert any("reclaimed a stale merge.lock" in e and str(dead.pid) in e for e in events)
    assert "left in place" in repo_entry["index_lock"]
    assert (gdir / "index.lock").exists()  # reported, never deleted
    [note] = [n for n in _notifications(env, run) if "resumed after the app restarted" in n.text]
    assert note.urgency == "attention" and "index.lock" in note.text
    (gdir / "index.lock").unlink()


# ---------------------------------------------------------------------------
# #038 O4b fix step F: git that can't tell (S4); one repository under two paths (N2)
# ---------------------------------------------------------------------------


def _failing_rev_list(monkeypatch, times):
    """The next `times` `git rev-list` calls fail, as a transient read error would. Returns the
    list of the calls that failed (clear it to fail `times` more)."""
    real = worktree._run_git
    failed = []

    def flaky(args, *, cwd=None, hooks_off=False):
        if args and args[0] == "rev-list" and len(failed) < times:
            failed.append(args)
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: unable to read tree (transient)")
        return real(args, cwd=cwd, hooks_off=hooks_off)

    monkeypatch.setattr(worktree, "_run_git", flaky)
    return failed


def test_is_merged_raises_when_git_fails_and_the_teardown_gate_then_refuses(env, monkeypatch):
    """S4: `git rev-list` failing is "can't tell", not "not merged": `is_merged` raises
    `WorktreeError` (an unresolvable tip is still None), and a teardown gate asked then keeps the
    claim rather than raising or removing it."""
    run, task, wid, tree = _started(env)
    intent = _close_intent(env, run, wid)
    merge = _real_merge(env, intent)
    step4_leave(run.run_id, wid, env.root, "merged")
    assert worktree.is_merged(env.repo, "main", intent.tip_sha) == merge
    assert worktree.is_merged(env.repo, "main", "0" * 40) is None
    real_run_git = worktree._run_git
    failed = _failing_rev_list(monkeypatch, times=1000)
    with pytest.raises(worktree.WorktreeError, match="rev-list failed"):
        worktree.is_merged(env.repo, "main", intent.tip_sha)
    kept = worktree.teardown(run.run_id, wid, repo=env.repo, runs_root=env.root, worktree_root=env.wt)
    assert kept.outcome == "kept" and "couldn't be checked" in kept.message
    assert tree.exists() and len(failed) >= 2
    monkeypatch.setattr(worktree, "_run_git", real_run_git)  # git answers again
    assert worktree.teardown(run.run_id, wid, repo=env.repo, runs_root=env.root, worktree_root=env.wt).outcome == "removed"


def test_a_git_failure_at_resume_leaves_a_merged_close_closing(env, monkeypatch):
    """S4 (triage B with real git): a close that did merge, and `git rev-list` failing once while
    resume decides it. Before the fix `is_merged` said "not merged" and resume reverted it (the
    next close would then record the merged work as no_changes); now it is left CLOSING, and the
    next resume, with git answering, completes it without a second merge."""
    run, task, wid, tree = _started(env)
    intent = _close_intent(env, run, wid)
    merge = _real_merge(env, intent)
    failed = _failing_rev_list(monkeypatch, times=1)

    b = env.scheduler()
    report = _resume(b)
    assert failed
    entry = _entry(report, run)
    assert entry["workers"] == {wid: "error"}
    assert any("couldn't tell whether its close merged" in x and "rev-list failed" in x for x in entry["anomalies"])
    assert _worker(env, run, wid).state == WorkerState.CLOSING
    assert _task(env, run, task.id).status == TaskStatus.CLOSING
    assert b.ports.ports == []

    again = _resume(b)
    assert _entry(again, run)["workers"] == {wid: "finalized"}
    assert _task(env, run, task.id).outcome == "merged"
    assert _merges(env.repo) == [merge]


def test_runs_on_one_repository_under_two_paths_settle_its_primary_tree_once(env):
    """N2: runs that recorded one repository under different paths (its root and a
    subdirectory) are grouped by its git common dir: the primary tree is settled once with every
    run's owned tips, so a run's own leftover MERGE_HEAD is aborted and no run is told it "isn't
    the app's"."""
    sub = ledger.open_run("on a subdirectory", repo=str(env.repo / "src"), base_branch="main", runs_root=env.root)
    run, task, wid, tree = _started(env)
    intent = _close_intent(env, run, wid)
    _git(["merge", "-q", "--no-ff", "--no-commit", intent.tip_sha], env.repo)  # killed mid-merge

    ops = WorktreeOps()
    settled = []
    real = ops.settle_primary_tree

    def counting(repo, **kwargs):
        settled.append((repo, list(kwargs["owned_tips"])))
        return real(repo, **kwargs)

    ops.settle_primary_tree = counting
    b = env.scheduler(ops=ops)
    report = _resume(b)
    assert len(settled) == 1 and settled[0][1] == [intent.tip_sha]
    assert _merge_head(env.repo) is None
    for r in (sub, run):
        assert "aborted" in _entry(report, r)["repo"]["merge_head"]
        assert not any("isn't the app's" in n.text for n in _notifications(env, r))
    assert _entry(report, run)["workers"] == {wid: "rebriefed"}
