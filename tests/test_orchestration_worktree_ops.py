"""
Git worktree isolation: verify, abandon, hooks, locks, and recovery (#038 Phase 3).
Run: python -m pytest tests/test_orchestration_worktree_ops.py
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG, OrchestrationConfig
from src.orchestration import worktree
from worktree_test_helpers import (  # noqa: F401
    CLAIM1,
    RUN,
    W1,
    W_CONTESTED,
    W_UNCLAIMED,
    _commit_file,
    _run,
    fake_repo,
    fake_repo_template,
    hooks_off,
    wt_root,
)

pytestmark = pytest.mark.medium

# ---------------------------------------------------------------------------
# verify (§4.4)
# ---------------------------------------------------------------------------


def test_verify_returns_true_for_a_passing_command(fake_repo, wt_root):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    assert worktree.verify(path, command=f'"{sys.executable}" -c "pass"') is True


def test_verify_returns_false_for_a_failing_command_without_raising(fake_repo, wt_root):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    assert worktree.verify(path, command=f'"{sys.executable}" -c "import sys; sys.exit(1)"') is False


def test_git_and_the_verify_run_outside_the_apps_console_signals(fake_repo, wt_root, monkeypatch):
    """Live check (issue 13): a Ctrl + C in the app's console killed a close's verify (recorded as
    the worker's verify_failed). Every git command and the verify now start in their own process
    group with their own hidden console on Windows (a new session elsewhere), and still work."""
    seen = []
    real_popen = subprocess.Popen

    def recording_popen(*args, **kwargs):
        seen.append(kwargs)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(worktree.subprocess, "Popen", recording_popen)
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    assert worktree.verify(path, command=f'"{sys.executable}" -c "pass"') is True
    assert len(seen) >= 2  # git (provision) and the verify
    for kwargs in seen:
        if os.name == "nt":
            assert kwargs.get("creationflags", 0) & 0x00000200, kwargs  # CREATE_NEW_PROCESS_GROUP
            assert kwargs.get("creationflags", 0) & 0x08000000, kwargs  # CREATE_NO_WINDOW
        else:
            assert kwargs.get("start_new_session") is True, kwargs


def test_verify_defaults_to_orchestration_config_verify_command(fake_repo, wt_root, monkeypatch):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "verify_command", f'"{sys.executable}" -c "pass"')
    assert worktree.verify(path) is True

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "verify_command", f'"{sys.executable}" -c "import sys; sys.exit(1)"')
    assert worktree.verify(path) is False


# ---------------------------------------------------------------------------
# abandon (§4.7)
# ---------------------------------------------------------------------------


def test_abandon_refuses_uncommitted_changes_without_force(fake_repo, wt_root):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    (path / "unsaved.txt").write_text("uncommitted\n", encoding="utf-8")

    with pytest.raises(worktree.WorktreeError):
        worktree.abandon(RUN, W1, repo=fake_repo)

    assert path.is_dir()  # refused: nothing was torn down


def test_abandon_with_force_discards_uncommitted_changes(fake_repo, wt_root):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    (path / "unsaved.txt").write_text("uncommitted\n", encoding="utf-8")

    worktree.abandon(RUN, W1, repo=fake_repo, force=True)

    assert not path.exists()
    assert not worktree.branch_exists(CLAIM1, cwd=fake_repo)


def test_abandon_keeps_the_branch_if_the_directory_cannot_be_removed(fake_repo, wt_root, monkeypatch):
    """A swallowed rmtree failure used to orphan the directory AND delete the claim branch,
    burning the id (provision() refuses to reuse a directory that exists without a claim branch).
    shutil.rmtree's onerror swallows what it cannot fix, so _force_rmtree itself must notice the
    directory is still there (O3 C3)."""
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    monkeypatch.setattr(worktree.shutil, "rmtree", lambda *a, **kw: None)  # "removes" nothing

    with pytest.raises(worktree.WorktreeError):
        worktree.abandon(RUN, W1, repo=fake_repo, force=True)

    assert path.is_dir()
    assert worktree.branch_exists(CLAIM1, cwd=fake_repo)


def test_abandon_raises_for_an_unclaimed_task(fake_repo):
    with pytest.raises(worktree.WorktreeError):
        worktree.abandon(RUN, W_UNCLAIMED, repo=fake_repo)


def test_abandon_without_force_refuses_to_discard_committed_but_unmerged_work(fake_repo, wt_root):
    """Review fix: content_dirt() only sees *uncommitted* changes, so hardcoding
    force_branch_delete=True in abandon() let a finished-but-never-merged commit sail past the
    dirt check and get destroyed with no error and no prompt. `force` now has to gate both."""
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    (path / "valuable.txt").write_text("important work\n", encoding="utf-8")
    _run(["add", "valuable.txt"], path)
    _run(["commit", "-m", "finished valuable work, never merged"], path)
    assert worktree.content_dirt(path) == ""  # committed, so the dirt check alone sees nothing

    with pytest.raises(worktree.WorktreeError):
        worktree.abandon(RUN, W1, repo=fake_repo)

    assert path.is_dir()
    assert worktree.branch_exists(CLAIM1, cwd=fake_repo)


def test_abandon_with_force_discards_committed_and_unmerged_work(fake_repo, wt_root):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    (path / "valuable.txt").write_text("important work\n", encoding="utf-8")
    _run(["add", "valuable.txt"], path)
    _run(["commit", "-m", "finished valuable work, never merged"], path)

    worktree.abandon(RUN, W1, repo=fake_repo, force=True)

    assert not path.exists()
    assert not worktree.branch_exists(CLAIM1, cwd=fake_repo)


def test_abandon_without_force_succeeds_cleanly_on_a_claim_with_no_commits(fake_repo, wt_root):
    """The common case -- a task released before a worker did anything -- must not need force."""
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)

    worktree.abandon(RUN, W1, repo=fake_repo)

    assert not path.exists()
    assert not worktree.branch_exists(CLAIM1, cwd=fake_repo)


def test_abandon_never_removes_the_primary_tree_holding_the_claim_branch(fake_repo, wt_root):
    """B1 (#038 O3 fix step F): the claim branch checked out in the primary tree (its own
    worktree removed and pruned) must never make abandon delete the primary tree, even forced."""
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    _run(["worktree", "remove", "--force", str(path)], fake_repo)
    _run(["checkout", "-q", CLAIM1], fake_repo)

    for force in (False, True):
        with pytest.raises(worktree.WorktreeError, match="primary tree"):
            worktree.abandon(RUN, W1, repo=fake_repo, force=force)

    assert (fake_repo / ".git").is_dir() and (fake_repo / "README.md").is_file()
    assert worktree.branch_exists(CLAIM1, cwd=fake_repo)


def test_abandon_refuses_a_claim_checked_out_outside_its_own_directory(fake_repo, wt_root, tmp_path):
    """B1: only `<worktree_root>/<run_id>/<worker_id>` is ever removed."""
    elsewhere = tmp_path / "someone-elses-checkout"
    _run(["branch", CLAIM1, "main"], fake_repo)
    _run(["worktree", "add", str(elsewhere), CLAIM1], fake_repo)

    with pytest.raises(worktree.WorktreeError, match="not in a <worktree_root>"):
        worktree.abandon(RUN, W1, repo=fake_repo, force=True)
    assert elsewhere.is_dir() and worktree.branch_exists(CLAIM1, cwd=fake_repo)

    # With the worktree root given, the path must match it exactly.
    other = "w-run-0001-2"
    path_ok = worktree.provision(RUN, other, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    with pytest.raises(worktree.WorktreeError, match="not in the claim's own directory"):
        worktree.abandon(RUN, other, repo=fake_repo, worktree_root=tmp_path / "other-root")
    assert path_ok.is_dir()
    worktree.abandon(RUN, other, repo=fake_repo, worktree_root=wt_root)
    assert not path_ok.exists()


def test_remove_worktree_dir_refuses_the_primary_tree_or_anything_containing_it(fake_repo):
    """B1's last-chance guard under every claim removal."""
    root = worktree.repo_root(fake_repo)
    for target in (fake_repo, fake_repo.parent, fake_repo / ".git"):
        with pytest.raises(worktree.WorktreeError, match="refusing to remove"):
            worktree._remove_worktree_dir(root, target)
    assert (fake_repo / ".git").is_dir()


# ---------------------------------------------------------------------------
# #038 O3 C1: the git runner -- hooks off, the per-repo lock, read-only retries
# ---------------------------------------------------------------------------


def _install_marker_hooks(repo, tmp_path):
    """A repo-local hooks dir (overriding any global core.hooksPath, so the control below is
    deterministic) with a post-merge and a pre-merge-commit hook that each append to a marker."""
    hooks = tmp_path / "repo-hooks"
    hooks.mkdir()
    markers = {name: tmp_path / f"marker-{name}" for name in ("post-merge", "pre-merge-commit")}
    for name, marker in markers.items():
        script = hooks / name
        script.write_text(f'#!/bin/sh\necho ran >> "{marker.as_posix()}"\n', encoding="utf-8", newline="\n")
        script.chmod(0o755)
    _run(["config", "core.hooksPath", hooks.as_posix()], repo)
    return markers


def test_hooks_off_merge_runs_no_hooks_where_a_normal_merge_does(fake_repo, wt_root, tmp_path, hooks_off):
    markers = _install_marker_hooks(fake_repo, tmp_path)

    # Control: the hooks really do run on this platform for a --no-ff merge with hooks on.
    first = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    _commit_file(first, "FIRST.txt")
    _run(["merge", "--no-ff", "-m", "control merge", CLAIM1], fake_repo)
    assert all(m.exists() for m in markers.values()), "control: hooks did not run, test is vacuous"
    for m in markers.values():
        m.unlink()

    # A close-style merge (--no-ff, hooks off) runs neither hook.
    second = worktree.provision(RUN, "w-run-0001-2", repo=fake_repo, base_branch="main", worktree_root=wt_root)
    _commit_file(second, "SECOND.txt")
    worktree.merge_or_abort(fake_repo, f"claim/{RUN}/w-run-0001-2", message="close-style merge", no_ff=True)

    assert (fake_repo / "SECOND.txt").is_file()  # the merge happened
    assert not any(m.exists() for m in markers.values())
    assert list(hooks_off.iterdir()) == []


def test_hooks_off_dir_refuses_to_run_when_not_empty(hooks_off):
    hooks_off.mkdir(parents=True, exist_ok=True)
    (hooks_off / "post-merge").write_text("#!/bin/sh\n", encoding="utf-8")
    with pytest.raises(worktree.WorktreeError):
        worktree.hooks_off_dir()


@pytest.mark.parametrize(
    "args, write",
    [
        (["merge", "--no-ff", "x"], True),
        (["merge", "--abort"], True),
        (["commit", "-m", "m"], True),
        (["update-ref", "refs/heads/x", "HEAD"], True),
        (["checkout", "main"], True),
        (["switch", "main"], True),
        (["worktree", "add", "p", "-b", "b"], True),
        (["worktree", "remove", "p"], True),
        (["worktree", "prune"], True),
        (["worktree", "list", "--porcelain"], False),
        (["branch", "-D", "x"], True),
        (["branch", "x"], True),
        (["branch", "--list"], False),
        (["branch", "--show-current"], False),
        (["symbolic-ref", "--quiet", "--short", "HEAD"], False),
        (["symbolic-ref", "HEAD", "refs/heads/main"], True),
        (["reflog", "show", "x"], False),
        (["rev-parse", "HEAD"], False),
        (["show-ref", "--verify", "refs/heads/x"], False),
        (["diff", "--name-only", "HEAD"], False),
        (["ls-files", "--others"], False),
        (["merge-base", "--is-ancestor", "a", "b"], False),
        (["rev-list", "--merges", "a..b"], False),
        # N3 (#038 O3 fix step F): an allowlist of reads; anything unknown is a write, and
        # leading global options are skipped before the subcommand is classified.
        (["hash-object", "-w", "f.txt"], True),
        (["commit-tree", "HEAD^{tree}", "-m", "x"], True),
        (["write-tree"], True),
        (["sparse-checkout", "set", "src"], True),
        (["maintenance", "run"], True),
        (["some-future-subcommand"], True),
        (["branch", "--set-upstream-to=origin/main"], True),
        (["branch", "-u", "origin/main"], True),
        (["branch"], False),
        (["-C", "sub", "commit", "-m", "x"], True),
        (["-C", "sub", "rev-parse", "HEAD"], False),
        (["-c", "core.hooksPath=x", "merge", "y"], True),
        (["--no-pager", "log", "-1"], False),
        (["--git-dir=x", "status"], False),
        (["-C", "sub"], True),
        (["for-each-ref", "refs/heads"], False),
        (["cat-file", "blob", "x:y"], False),
        (["ls-tree", "-z", "x"], False),
        (["reflog", "expire", "--all"], True),
        (["tag", "v1"], True),
        (["tag", "-l"], False),
        (["config", "--get", "user.name"], False),
        (["config", "user.name", "x"], True),
    ],
)
def test_metadata_write_classification(args, write):
    assert worktree._is_metadata_write(args) is write


def test_reads_run_without_optional_locks_and_writes_hold_the_repo_lock(fake_repo, monkeypatch):
    seen = []
    real_exec = worktree._exec
    lock = worktree.repo_lock(fake_repo)

    def spy(cmd, cwd):
        seen.append((cmd, lock._is_owned()))
        return real_exec(cmd, cwd)

    monkeypatch.setattr(worktree, "_exec", spy)
    worktree._git("rev-parse", "HEAD", cwd=fake_repo)
    worktree._git("branch", "scratch", cwd=fake_repo)

    reads = [(c, owned) for c, owned in seen if c[-2:] == ["rev-parse", "HEAD"]]
    writes = [(c, owned) for c, owned in seen if "branch" in c]
    assert reads and all("--no-optional-locks" in c and not owned for c, owned in reads)
    assert len(writes) == 1
    assert "--no-optional-locks" not in writes[0][0] and writes[0][1] is True


def test_a_metadata_write_waits_for_the_repo_lock_and_a_read_does_not(fake_repo):
    lock = worktree.repo_lock(fake_repo)
    held, release, done = threading.Event(), threading.Event(), threading.Event()

    def holder():
        with lock:
            held.set()
            release.wait(10)

    def writer_body():
        worktree._git("branch", "waited", cwd=fake_repo)
        done.set()

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    writer = threading.Thread(target=writer_body)
    try:
        # A read goes straight through while another thread holds the lock.
        assert worktree._git("rev-parse", "HEAD", cwd=fake_repo)
        writer.start()
        assert not done.wait(0.5)  # blocked on the repo lock
        assert not worktree.branch_exists("waited", cwd=fake_repo)
    finally:
        release.set()
        t.join(5)
    writer.join(10)
    assert done.is_set() and worktree.branch_exists("waited", cwd=fake_repo)


def test_repo_key_is_shared_by_the_primary_tree_and_its_worktrees(fake_repo, wt_root):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    assert worktree.repo_key(path) == worktree.repo_key(fake_repo)
    assert worktree.repo_key(fake_repo) == os.path.normcase(str((fake_repo / ".git").resolve()))
    assert worktree.repo_lock(path) is worktree.repo_lock(fake_repo)


def test_repo_key_is_cached_by_the_normalized_cwd(fake_repo, tmp_path, monkeypatch):
    """N7 (#038 O3 fix step F): a repeated lookup doesn't spawn `git rev-parse` again; a
    directory outside any repository is not cached (it may become one)."""
    worktree._REPO_KEY_CACHE.clear()
    calls = []
    real = worktree.git_dir
    monkeypatch.setattr(worktree, "git_dir", lambda repo=None: calls.append(repo) or real(repo))

    first = worktree.repo_key(fake_repo)
    assert worktree.repo_key(str(fake_repo)) == first
    assert worktree.repo_key(fake_repo / ".") == first
    assert len(calls) == 1

    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    for _ in range(2):
        assert worktree.repo_key(outside) == os.path.normcase(os.path.abspath(str(outside)))
    assert os.path.normcase(os.path.abspath(str(outside))) not in worktree._REPO_KEY_CACHE


def test_git_timeout_defaults_to_orchestration_config():
    assert OrchestrationConfig().git_timeout_sec == 120


def test_a_git_command_that_times_out_is_killed_and_raises(tmp_path):
    """N6: `_exec` is bounded; on timeout the process is killed and `WorktreeError` raised."""
    began = time.monotonic()
    with pytest.raises(worktree.WorktreeError, match="timed out"):
        worktree._exec([sys.executable, "-c", "import time; time.sleep(60)"], tmp_path, timeout_sec=0.5)
    assert time.monotonic() - began < 20


def test_exec_reads_its_timeout_from_orchestration_config(tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_timeout_sec", 0.5)
    with pytest.raises(worktree.WorktreeError, match="timed out after 0.5s"):
        worktree._exec([sys.executable, "-c", "import time; time.sleep(60)"], tmp_path)


def test_a_merge_that_times_out_is_aborted(fake_repo, wt_root, monkeypatch):
    """N6: a merge that times out goes through merge_or_abort's abort path: `MergeFailed`, and
    no MERGE_HEAD left behind."""
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    (path / "b.txt").write_text("b\n", encoding="utf-8")
    _run(["add", "b.txt"], path)
    _run(["commit", "-m", "b"], path)
    tip = _run(["rev-parse", "HEAD"], path)
    real_exec = worktree._exec
    aborted = []

    def slow_merge(cmd, cwd, timeout_sec=None):
        if "merge" in cmd and "--abort" not in cmd:
            # Start the merge for real so there is something to abort, then time out.
            real_exec(["git", "merge", "--no-ff", "--no-commit", tip], cwd)
            assert worktree.merge_in_progress(cwd)
            raise worktree.WorktreeError("git merge timed out after 0.1s and was killed")
        if "--abort" in cmd:
            aborted.append(cmd)
        return real_exec(cmd, cwd, timeout_sec)

    monkeypatch.setattr(worktree, "_exec", slow_merge)
    with pytest.raises(worktree.MergeFailed, match="timed out"):
        worktree.merge_or_abort(fake_repo, tip, message="close", no_ff=True)
    assert aborted
    assert not worktree.merge_in_progress(fake_repo)


def _fake_proc(returncode, stderr=""):
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout="", stderr=stderr)


def test_a_read_retries_exactly_once_on_a_transient_error(monkeypatch):
    calls = []

    def always_locked(cmd, cwd):
        calls.append(cmd)
        return _fake_proc(128, "fatal: Unable to create '.git/index.lock': File exists.")

    monkeypatch.setattr(worktree, "_READ_RETRY_DELAY_SEC", 0)
    monkeypatch.setattr(worktree, "_exec", always_locked)
    assert worktree._run_git(["diff", "--name-only", "HEAD"]).returncode == 128
    assert len(calls) == 2

    calls.clear()
    results = iter([_fake_proc(128, "fatal: index.lock exists"), _fake_proc(0)])

    def locked_once(cmd, cwd):
        calls.append(cmd)
        return next(results)

    monkeypatch.setattr(worktree, "_exec", locked_once)
    assert worktree._run_git(["diff", "--name-only", "HEAD"]).returncode == 0
    assert len(calls) == 2


def test_a_read_does_not_retry_a_non_transient_error_and_a_write_never_retries(fake_repo, monkeypatch):
    calls = []

    def failing(stderr):
        def run(cmd, cwd):
            calls.append(cmd)
            return _fake_proc(128, stderr)
        return run

    monkeypatch.setattr(worktree, "_READ_RETRY_DELAY_SEC", 0)
    monkeypatch.setattr(worktree, "_exec", failing("fatal: bad revision 'nope'"))
    worktree._run_git(["rev-parse", "nope"], cwd=fake_repo)
    assert len(calls) == 1

    # repo_lock()'s own key lookup is a read; stub it so only the write itself is counted.
    monkeypatch.setattr(worktree, "repo_key", lambda repo=None: "stub-key")
    calls.clear()
    monkeypatch.setattr(worktree, "_exec", failing("fatal: Unable to create 'index.lock': File exists."))
    worktree._run_git(["commit", "-m", "m"], cwd=fake_repo)
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# #038 O3 C1: merge --abort -- never leave MERGE_HEAD behind
# ---------------------------------------------------------------------------


def _conflict(fake_repo, path):
    (fake_repo / "README.md").write_text("changed on main\n", encoding="utf-8")
    _run(["add", "README.md"], fake_repo)
    _run(["commit", "-m", "conflicting change on main"], fake_repo)
    (path / "README.md").write_text("changed in worktree\n", encoding="utf-8")
    _run(["add", "README.md"], path)
    _run(["commit", "-m", "conflicting change in worktree"], path)


def test_a_failed_sync_is_aborted_in_the_worktree(fake_repo, wt_root, hooks_off):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    _conflict(fake_repo, path)

    # The close's sync step (O3 C2) is this call: the base tip merged into the worktree.
    with pytest.raises(worktree.MergeFailed) as info:
        worktree.merge_or_abort(path, "refs/heads/main", message="sync with main")

    assert info.value.conflicts == ["README.md"]
    assert not worktree.merge_in_progress(path)
    assert worktree.content_dirt(path) == ""
    assert (path / "README.md").read_text(encoding="utf-8") == "changed in worktree\n"


def test_a_failed_merge_is_aborted_in_the_primary_tree(fake_repo, wt_root, hooks_off):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    _conflict(fake_repo, path)
    main_tip = _run(["rev-parse", "HEAD"], fake_repo)

    with pytest.raises(worktree.MergeFailed) as info:
        worktree.merge_or_abort(fake_repo, CLAIM1, message="close", no_ff=True)

    assert info.value.conflicts == ["README.md"]
    assert not worktree.merge_in_progress(fake_repo)
    assert worktree.content_dirt(fake_repo) == ""
    assert _run(["rev-parse", "HEAD"], fake_repo) == main_tip


# ---------------------------------------------------------------------------
# #038 O3 C1: MergeLock's stale check (#054 item 5)
# ---------------------------------------------------------------------------


def _write_lock(path, record):
    path.write_text(record if isinstance(record, str) else json.dumps(record), encoding="utf-8")


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_merge_lock_records_the_owner_pid_and_start_time(tmp_path):
    lock_path = tmp_path / "merge.lock"
    with worktree.MergeLock(lock_path, wait_sec=0):
        record = json.loads(lock_path.read_text(encoding="utf-8"))
    assert record["pid"] == os.getpid()
    state, start = worktree._process_identity(os.getpid())
    assert state == "alive"
    assert record["start_time"] == start
    if os.name == "nt":
        assert isinstance(start, int) and start > 0
    assert not lock_path.exists()


def test_merge_lock_reclaims_a_dead_owners_lock_and_reports_it(tmp_path):
    lock_path = tmp_path / "merge.lock"
    dead = _dead_pid()
    _write_lock(lock_path, {"pid": dead, "start_time": 1, "nonce": "old"})
    reported = []

    with worktree.MergeLock(lock_path, wait_sec=0, on_reclaim=reported.append) as lock:
        assert json.loads(lock_path.read_text(encoding="utf-8"))["pid"] == os.getpid()

    assert [r["pid"] for r in lock.reclaimed] == [dead]
    assert [r["pid"] for r in reported] == [dead]


def test_merge_lock_reclaims_a_legacy_bare_pid_lock_whose_owner_is_dead(tmp_path):
    lock_path = tmp_path / "merge.lock"
    dead = _dead_pid()
    _write_lock(lock_path, str(dead))
    with worktree.MergeLock(lock_path, wait_sec=0) as lock:
        pass
    assert [r["pid"] for r in lock.reclaimed] == [dead]


def test_merge_lock_reclaims_a_reused_pid_with_a_different_start_time(tmp_path):
    lock_path = tmp_path / "merge.lock"
    _, start = worktree._process_identity(os.getpid())
    if start is None:
        pytest.skip("process start time is only read on Windows")
    # Same PID as a live process (this one), but a different start time: the recorded owner is
    # gone and the OS has handed its PID to someone else.
    _write_lock(lock_path, {"pid": os.getpid(), "start_time": start - 10_000_000, "nonce": "old"})

    with worktree.MergeLock(lock_path, wait_sec=0) as lock:
        pass
    assert len(lock.reclaimed) == 1


@pytest.fixture
def live_other_process():
    """(pid, start time) of a live process other than this one: a lock owner that is really
    alive. (This process's own identity no longer works as a stand-in: a record naming this
    process with no in-process holder is reclaimable, #038 O3 fix step F N2.)"""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield proc.pid, worktree._process_identity(proc.pid)[1]
    finally:
        proc.kill()
        proc.wait(10)


def test_merge_lock_waits_on_a_live_owner_then_raises_busy(tmp_path, live_other_process):
    lock_path = tmp_path / "merge.lock"
    pid, start = live_other_process
    live = json.dumps({"pid": pid, "start_time": start, "nonce": "someone-else"})
    _write_lock(lock_path, live)

    began = time.monotonic()
    with pytest.raises(worktree.MergeLockBusy) as info:
        worktree.MergeLock(lock_path, wait_sec=0.3, poll_sec=0.02).acquire()
    assert time.monotonic() - began >= 0.3
    assert info.value.owner["pid"] == pid
    assert lock_path.read_text(encoding="utf-8") == live  # never reclaimed


def test_merge_lock_wait_defaults_to_orchestration_config(tmp_path, monkeypatch):
    assert OrchestrationConfig().merge_lock_wait_sec == 30
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "merge_lock_wait_sec", 0)
    lock_path = tmp_path / "merge.lock"
    with worktree.MergeLock(lock_path):
        with pytest.raises(worktree.MergeLockBusy):
            worktree.MergeLock(lock_path).acquire()


def test_merge_lock_never_reclaims_an_unparseable_lock(tmp_path):
    lock_path = tmp_path / "merge.lock"
    _write_lock(lock_path, "not a lock record")
    with pytest.raises(worktree.MergeLockBusy):
        worktree.MergeLock(lock_path, wait_sec=0).acquire()
    assert lock_path.read_text(encoding="utf-8") == "not a lock record"


def test_merge_lock_reclaims_an_empty_lock_file(tmp_path):
    """N1 (#038 O3 fix step F): an empty merge.lock can only be an acquirer that died between
    the O_EXCL create and the write (both happen under the guard), so it is reclaimed, and the
    reclaim is reported; other unparseable content stays busy (the test above)."""
    lock_path = tmp_path / "merge.lock"
    lock_path.write_bytes(b"")
    reported = []
    with worktree.MergeLock(lock_path, wait_sec=0, on_reclaim=reported.append) as lock:
        assert json.loads(lock_path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert len(lock.reclaimed) == 1 and len(reported) == 1
    assert not lock_path.exists()


def test_merge_lock_release_retries_a_briefly_failing_remove(tmp_path, monkeypatch):
    """N2: a scanner holding the file for a moment doesn't leave the lock behind."""
    lock_path = tmp_path / "merge.lock"
    lock = worktree.MergeLock(lock_path, wait_sec=0).acquire()
    real_remove, calls = os.remove, []

    def flaky(path, *a, **kw):
        if str(path) == str(lock_path):
            calls.append(path)
            if len(calls) == 1:
                raise PermissionError(32, "simulated sharing violation")
        return real_remove(path, *a, **kw)

    monkeypatch.setattr(worktree.os, "remove", flaky)
    lock.release()
    assert len(calls) == 2
    assert not lock_path.exists()


def test_a_lock_left_by_a_failed_release_is_reclaimed_by_its_own_process(tmp_path, monkeypatch):
    """N2: if the remove keeps failing, the record names this live process with no holder; the
    next acquire in this process reclaims it instead of waiting on itself and raising busy."""
    lock_path = tmp_path / "merge.lock"
    lock = worktree.MergeLock(lock_path, wait_sec=0).acquire()
    real_remove = os.remove

    def always_fails(path, *a, **kw):
        if str(path) == str(lock_path):
            raise PermissionError(32, "simulated scanner")
        return real_remove(path, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(worktree.os, "remove", always_fails)
        lock.release()
    assert lock_path.exists()  # left behind, naming this process

    with worktree.MergeLock(lock_path, wait_sec=0) as again:
        pass
    assert len(again.reclaimed) == 1 and again.reclaimed[0]["pid"] == os.getpid()
    assert not lock_path.exists()


def test_a_lock_held_by_this_process_is_not_reclaimed_by_it(tmp_path):
    """N2's boundary: a record naming this process *with* a live in-process holder (another
    MergeLock, e.g. another thread) is busy, never reclaimed."""
    lock_path = tmp_path / "merge.lock"
    with worktree.MergeLock(lock_path, wait_sec=0):
        with pytest.raises(worktree.MergeLockBusy):
            worktree.MergeLock(lock_path, wait_sec=0.1, poll_sec=0.02).acquire()
        assert json.loads(lock_path.read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_merge_lock_release_leaves_a_lock_that_is_no_longer_its_own(tmp_path):
    lock_path = tmp_path / "merge.lock"
    other = json.dumps({"pid": os.getpid(), "start_time": None, "nonce": "not-mine"})
    with worktree.MergeLock(lock_path, wait_sec=0):
        _write_lock(lock_path, other)
    assert lock_path.read_text(encoding="utf-8") == other


def test_concurrent_reclaimers_of_one_stale_lock_produce_exactly_one_owner(tmp_path):
    lock_path = tmp_path / "merge.lock"
    _write_lock(lock_path, {"pid": _dead_pid(), "start_time": 1, "nonce": "stale"})
    state = {"active": 0, "max_active": 0, "acquired": 0}
    counter = threading.Lock()
    reclaims = []
    start = threading.Barrier(8)

    def contender(_):
        start.wait(5)
        with worktree.MergeLock(lock_path, wait_sec=20, poll_sec=0.005, on_reclaim=reclaims.append):
            with counter:
                state["active"] += 1
                state["acquired"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.02)
            with counter:
                state["active"] -= 1

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(contender, range(8)))

    assert state["acquired"] == 8
    assert state["max_active"] == 1
    assert len(reclaims) == 1
    assert not lock_path.exists()


def test_concurrent_reclaimers_in_separate_processes_produce_exactly_one_owner(tmp_path):
    """The same race across processes (the guard is an OS lock, not a thread lock): two child
    processes reclaim one stale lock at once; each records the interval it held the lock, and the
    intervals must not overlap, with exactly one reclaim between them."""
    lock_path = tmp_path / "merge.lock"
    _write_lock(lock_path, {"pid": _dead_pid(), "start_time": 1, "nonce": "stale"})
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    # N8 (#038 O3 fix step F): a file barrier, not a wall-clock instant. Each child imports the
    # module, then drops a ready file and spins until both ready files exist, so the two really
    # race however long a slow machine takes to start one of them.
    script = (
        "import json, os, sys, time\n"
        f"sys.path.insert(0, {repo_root!r})\n"
        "from src.orchestration import worktree\n"
        f"barrier = {str(barrier)!r}\n"
        "open(os.path.join(barrier, 'ready-%d' % os.getpid()), 'w').close()\n"
        "deadline = time.time() + 30\n"
        "while len(os.listdir(barrier)) < 2 and time.time() < deadline: pass\n"
        "raced = len(os.listdir(barrier)) >= 2\n"
        f"with worktree.MergeLock({str(lock_path)!r}, wait_sec=20, poll_sec=0.005) as lock:\n"
        "    t0 = time.time(); time.sleep(0.2); t1 = time.time()\n"
        "print(json.dumps({'t0': t0, 't1': t1, 'reclaimed': len(lock.reclaimed), 'raced': raced}))\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True) for _ in range(2)]
    results = [json.loads(p.communicate(timeout=60)[0]) for p in procs]
    assert all(r["raced"] for r in results)  # both passed the barrier together

    assert all(p.returncode == 0 for p in procs)
    a, b = sorted(results, key=lambda r: r["t0"])
    assert a["t1"] <= b["t0"]
    assert a["reclaimed"] + b["reclaimed"] == 1
    assert not lock_path.exists()
