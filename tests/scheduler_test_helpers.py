"""
Test doubles for the scheduler (#038 O4a): a scripted `FakePort` the test drives as if it were the
agent process, a `FakePortFactory` that records every port the scheduler builds, and a
`FakeWorktreeOps` that records every worktree call and returns scripted results -- no git, no CLI.
Its close records close step 4's real ledger transitions for the outcomes that change statuses,
and a `ScriptedClose` can block mid-close so a test lands a stop or an exit during it (D3).
`FakeProcessOps` (#038 O4b) stands in for the process identity and kill operations resume uses.

The test plays the process: `port.started()`, `port.model_turn()`, `port.exit()` and friends call
the scheduler's `WorkerEvents` from the test's own thread, which is "another thread" from the
scheduler's point of view (the protocol's only requirement: never from inside `start()`).
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from src.orchestration import ledger, worktree
from src.orchestration.models import TaskStatus, TransitionSource, WorkerState
from src.orchestration.ports import PortSpec, WorkerEvents

TOOL = TransitionSource.TOOL
STEP4_OUTCOMES = ("merged", "no_changes", "merge_failed")


def wait_until(predicate, timeout: float = 5.0, interval: float = 0.01):
    """Polls `predicate` until it is truthy (returns its value) or fails after `timeout`."""
    end = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > end:
            raise AssertionError(f"condition not met within {timeout}s")
        time.sleep(interval)


def step4_enter(run_id, worker_id, runs_root):
    """Close step 4's compare-and-set, as `worktree._step4` records it: the worker's tasks
    IN_PROGRESS -> CLOSING and the worker WORKING -> CLOSING, together (source tool). Returns a
    `refused` CloseResult if it loses (a stop or an exit won), else None."""
    worker = ledger.get_worker(run_id, worker_id, runs_root=runs_root)
    try:
        ledger.transaction(
            run_id,
            [
                {"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CLOSING},
                {"kind": "worker", "ids": [worker_id], "expect": WorkerState.WORKING, "to": WorkerState.CLOSING},
            ],
            source=TOOL, runs_root=runs_root,
        )
    except ledger.IllegalTransition as exc:
        return worktree.CloseResult(
            "refused", message=f"the close lost its compare-and-set (a stop or cancel won); nothing merged: {exc}",
        )
    return None


def step4_leave(run_id, worker_id, runs_root, outcome):
    """The rest of close step 4: merged/no_changes -> tasks COMPLETE and the worker FINISHING;
    merge_failed -> back to IN_PROGRESS and WORKING (source tool)."""
    worker = ledger.get_worker(run_id, worker_id, runs_root=runs_root)
    if outcome in ("merged", "no_changes"):
        ops = [
            {"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.CLOSING, "to": TaskStatus.COMPLETE,
             "fields": {"outcome": outcome}},
            {"kind": "worker", "ids": [worker_id], "expect": WorkerState.CLOSING, "to": WorkerState.FINISHING},
        ]
    else:
        ops = [
            {"kind": "task", "ids": worker.task_ids, "expect": TaskStatus.CLOSING, "to": TaskStatus.IN_PROGRESS},
            {"kind": "worker", "ids": [worker_id], "expect": WorkerState.CLOSING, "to": WorkerState.WORKING},
        ]
    ledger.transaction(run_id, ops, source=TOOL, runs_root=runs_root)


class ScriptedClose:
    """A close for `FakeWorktreeOps.close_results` that performs close step 4's real ledger
    compare-and-sets and can block on `gate` -- `before_step4=True` while the worker is still
    WORKING (steps 1-3), otherwise once it is CLOSING -- so a test can land a stop or an exit in
    the middle. `entered` is set when it blocks. `raises` makes it raise after entering CLOSING
    (e.g. `CloseRecordFailed`: the records stay CLOSING)."""

    def __init__(self, outcome="merged", *, gated=True, before_step4=False, raises=None,
                 merge_sha="feedface" * 5, files=(), message=""):
        self.outcome = outcome
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.gated = gated
        self.before_step4 = before_step4
        self.raises = raises
        self.merge_sha = merge_sha if outcome == "merged" else None
        self.files = list(files)
        self.message = message

    def _block(self):
        if self.gated:
            self.entered.set()
            assert self.gate.wait(10), "ScriptedClose: the test never opened the gate"

    def __call__(self, run_id, worker_id, runs_root):
        if self.before_step4:
            self._block()
        refused = step4_enter(run_id, worker_id, runs_root)
        if refused is not None:
            return refused
        if not self.before_step4:
            self._block()
        if self.raises is not None:
            raise self.raises
        step4_leave(run_id, worker_id, runs_root, self.outcome)
        return worktree.CloseResult(
            self.outcome, merge_sha=self.merge_sha, files=self.files,
            message=self.message or f"close: {self.outcome}", tip_sha="a" * 40, base_sha="b" * 40,
        )


class FakePort:
    """Implements `WorkerPort`. Like the real port, it sends no event after an explicit `stop()`
    -- unless a driver is called with `force=True`, which stands in for an event that was already
    in flight on the reader thread when the stop landed."""

    def __init__(
        self, spec: PortSpec, events: WorkerEvents, *, start_error: Exception | None = None, pid: int | None = None,
    ):
        self.spec = spec
        self.events = events
        self.start_error = start_error
        self.fake_pid = pid  # what pid() reports while not stopped (#038 O4b); None by default
        self.start_calls = 0
        self.started_ok = False
        self.stopped = False
        self.stop_calls = 0
        self.submitted: list[str] = []
        self.busy = False

    @property
    def worker_id(self) -> str:
        return self.spec.worker_id

    # ---- WorkerPort ----------------------------------------------------------------

    def start(self) -> None:
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        self.started_ok = True

    def submit(self, prompt: str) -> bool:
        if self.stopped:
            return False
        self.submitted.append(prompt)
        return True

    def is_busy(self) -> bool:
        return self.busy

    def stop(self) -> None:
        self.stop_calls += 1
        self.stopped = True

    def pid(self) -> int | None:
        return None if self.stopped else self.fake_pid

    # ---- drivers: the test plays the process ---------------------------------------

    def _emit(self, name: str, *args, force: bool = False) -> None:
        if self.stopped and not force:
            return
        getattr(self.events, name)(*args)

    def started(self, *, force: bool = False) -> None:
        self._emit("on_started", force=force)

    def model_turn(self, count: int = 1, *, force: bool = False) -> None:
        for _ in range(count):
            self._emit("on_model_turn", force=force)

    def tool_call(self, name: str = "Edit", *, force: bool = False) -> None:
        self._emit("on_tool_call", name, force=force)

    def usage(self, tokens: int, *, force: bool = False) -> None:
        self._emit("on_usage", tokens, force=force)

    def turn_ended(self, text: str | None = "done", error: str | None = None, *, force: bool = False) -> None:
        self._emit("on_turn_ended", text, error, force=force)

    def exit(self, reason: str = "exit", *, force: bool = False) -> None:
        self._emit("on_process_exit", reason, force=force)

    def stream(self, raw: str, *, force: bool = False) -> None:
        self._emit("on_stream_line", raw, force=force)


class FakePortFactory:
    """A `PortFactory`: builds a `FakePort` per call and remembers it. `start_errors[worker_id]`
    makes that worker's `start()` raise; `build_errors[worker_id]` makes building it raise.
    `pids[worker_id]` is the PID that worker's next port reports (a list: one per port, in order;
    an int: every port), default None (#038 O4b)."""

    def __init__(self):
        self.ports: list[FakePort] = []
        self.start_errors: dict[str, Exception] = {}
        self.build_errors: dict[str, Exception] = {}
        self.pids: dict[str, int | list] = {}
        self._cond = threading.Condition()

    def __call__(self, spec: PortSpec, events: WorkerEvents) -> FakePort:
        if spec.worker_id in self.build_errors:
            raise self.build_errors[spec.worker_id]
        pid = self.pids.get(spec.worker_id)
        if isinstance(pid, list):
            pid = pid.pop(0) if pid else None
        port = FakePort(spec, events, start_error=self.start_errors.get(spec.worker_id), pid=pid)
        with self._cond:
            self.ports.append(port)
            self._cond.notify_all()
        return port

    def ports_for(self, worker_id: str) -> list[FakePort]:
        with self._cond:
            return [p for p in self.ports if p.worker_id == worker_id]

    def port(self, worker_id: str, timeout: float = 5.0) -> FakePort:
        """The newest port built for `worker_id`, waiting up to `timeout` for the launch."""
        with self._cond:
            ok = self._cond.wait_for(lambda: any(p.worker_id == worker_id for p in self.ports), timeout)
            if not ok:
                raise AssertionError(f"no port was built for {worker_id} within {timeout}s")
            return [p for p in self.ports if p.worker_id == worker_id][-1]


class FakeWorktreeOps:
    """Stands in for `scheduler.WorktreeOps`: records each call as `(name, args, kwargs)` and
    returns scripted results. `provision` creates the claim's directory under `worktree_root` (so a
    brief can be rendered from it) unless `provision_error` is set; `provision_gate`, if set, makes
    it wait on that event first (`provision_entered` is set on entry), to script a stop that races
    provisioning. `abandon_error` scripts a claim that has work to keep.

    For resume (#038 O4b): `merged[tip_sha]` is the merge SHA `is_merged` finds for that tip
    (default: none); `ancestors` holds the `(ancestor, descendant)` pairs `is_ancestor` answers
    True for; `primary_tree` is what `settle_primary_tree` returns (default: nothing found);
    `adopt_error` makes `adopt` raise; `raise_once[name]` makes the next call to that operation
    raise the given exception once (a crash in the middle of resume, with a BaseException).
    `branch_exists` answers for a claim branch `claim/<run>/<worker>` whether its claim directory
    exists (`provision` creates it), unless `branches[name]` says otherwise."""

    def __init__(self, worktree_root, *, base_branch: str = "main"):
        self.worktree_root = Path(worktree_root)
        self.base_branch = base_branch
        self.detached = False
        self.provision_error: Exception | None = None
        self.provision_gate: threading.Event | None = None
        self.provision_entered = threading.Event()
        self.abandon_error: Exception | None = None
        # #038 O7 review (N5): `abandon_gate` makes abandon wait on it (`abandon_entered` is set
        # on entry), to hold a claim disposal in progress.
        self.abandon_gate: threading.Event | None = None
        self.abandon_entered = threading.Event()
        self.close_results: list = []
        self.teardown_result = None
        self.merged: dict[str, str] = {}
        self.ancestors: set[tuple[str, str]] = set()
        self.primary_tree: dict | None = None
        self.primary_tree_error: Exception | None = None
        self.adopt_error: Exception | None = None
        self.raise_once: dict[str, BaseException] = {}
        self.branches: dict[str, bool] = {}
        # #038 O5a (step T3): chores. `open_chore_gate` makes open_chore wait on it first;
        # `open_chore_error` makes it raise; `chore_results` scripts close_chore's results (a
        # CloseResult or an exception; empty: no_changes), and `close_chore_gate` makes it wait
        # (`close_chore_entered` is set on entry).
        self.open_chore_gate: threading.Event | None = None
        self.open_chore_error: Exception | None = None
        self.chore_results: list = []
        self.close_chore_gate: threading.Event | None = None
        self.close_chore_entered = threading.Event()
        self._chores = 0
        # #038 O7: `commits_ahead` answers `ahead[branch]` (default 0).
        self.ahead: dict[str, int] = {}
        self.calls: list[tuple[str, tuple, dict]] = []
        self._lock = threading.Lock()

    def _record(self, name: str, *args, **kwargs) -> None:
        with self._lock:
            self.calls.append((name, args, kwargs))
            once = self.raise_once.pop(name, None)
        if once is not None:
            raise once

    def calls_to(self, name: str) -> list[tuple[tuple, dict]]:
        with self._lock:
            return [(a, k) for n, a, k in self.calls if n == name]

    def claim_dir(self, run_id: str, worker_id: str, worktree_root=None) -> Path:
        return worktree.claim_dir(worktree_root or self.worktree_root, run_id, worker_id)

    def current_branch(self, repo=None) -> str:
        self._record("current_branch", repo)
        if self.detached:
            raise worktree.WorktreeError(f"{repo} is on a detached HEAD")
        return self.base_branch

    def default_worktree_root(self, repo=None) -> Path:
        self._record("default_worktree_root", repo)
        return self.worktree_root

    def repo_key(self, repo=None) -> str:
        """Resume's per-repository grouping key (#038 O4b fix step F N2), without git: the
        normalized absolute path, as `worktree.repo_key` falls back to for a non-repository.
        Not recorded in `calls`."""
        return os.path.normcase(os.path.abspath(str(repo)))

    def provision(self, run_id, worker_id, *, repo, base_branch, worktree_root=None) -> Path:
        self._record("provision", run_id, worker_id, repo=repo, base_branch=base_branch, worktree_root=worktree_root)
        self.provision_entered.set()
        if self.provision_gate is not None:
            self.provision_gate.wait(10)
        if self.provision_error is not None:
            raise self.provision_error
        path = self.claim_dir(run_id, worker_id, worktree_root)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def abandon(self, run_id, worker_id, *, repo=None, force=False, worktree_root=None) -> None:
        self._record("abandon", run_id, worker_id, repo=repo, force=force, worktree_root=worktree_root)
        self.abandon_entered.set()
        if self.abandon_gate is not None:
            self.abandon_gate.wait(10)
        if self.abandon_error is not None:
            raise self.abandon_error

    def adopt(self, run_id, worker_id, *, repo=None) -> Path:
        self._record("adopt", run_id, worker_id, repo=repo)
        if self.adopt_error is not None:
            raise self.adopt_error
        return self.claim_dir(run_id, worker_id)

    def worktree_path_for(self, run_id, worker_id, *, repo=None) -> Path:
        self._record("worktree_path_for", run_id, worker_id, repo=repo)
        return self.claim_dir(run_id, worker_id)

    def _scripted_close(self, run_id, worker_id, runs_root):
        """The next of `close_results`: a CloseResult (for merged, no_changes and merge_failed
        the fake records close step 4's transitions first, as the real close does -- and returns
        `refused` if that compare-and-set loses), an exception to raise, or a callable
        `(run_id, worker_id, runs_root) -> CloseResult` (e.g. a ScriptedClose). Empty: no_changes."""
        with self._lock:
            entry = self.close_results.pop(0) if self.close_results else worktree.CloseResult(outcome="no_changes")
        if isinstance(entry, BaseException):
            raise entry
        if callable(entry) and not isinstance(entry, worktree.CloseResult):
            return entry(run_id, worker_id, runs_root)
        if entry.outcome in STEP4_OUTCOMES:
            refused = step4_enter(run_id, worker_id, runs_root)
            if refused is not None:
                return refused
            step4_leave(run_id, worker_id, runs_root, entry.outcome)
        return entry

    def close(self, run_id, worker_id, *, repo, runs_root=None, verify_command=None, allow_protected=False):
        self._record("close", run_id, worker_id, repo=repo, runs_root=runs_root,
                     verify_command=verify_command, allow_protected=allow_protected)
        return self._scripted_close(run_id, worker_id, runs_root)

    def retry_close(self, run_id, worker_id, *, repo, runs_root=None, verify_command=None, allow_protected=False,
                    approved_tip=None):
        # #038 O7 review (B1): `approved_tip` is recorded only when the scheduler passed one.
        bound = {"approved_tip": approved_tip} if approved_tip is not None else {}
        self._record("retry_close", run_id, worker_id, repo=repo, runs_root=runs_root,
                     verify_command=verify_command, allow_protected=allow_protected, **bound)
        return self._scripted_close(run_id, worker_id, runs_root)

    def teardown(self, run_id, claim_id, *, repo, runs_root=None, worktree_root=None):
        self._record("teardown", run_id, claim_id, repo=repo, runs_root=runs_root, worktree_root=worktree_root)
        return self.teardown_result or worktree.TeardownResult(outcome="removed")

    def open_chore(self, run_id, *, repo, base_branch, purpose, worktree_root=None, runs_root=None):
        self._record("open_chore", run_id, repo=repo, base_branch=base_branch, purpose=purpose,
                     worktree_root=worktree_root, runs_root=runs_root)
        if self.open_chore_gate is not None:
            self.open_chore_gate.wait(10)
        if self.open_chore_error is not None:
            raise self.open_chore_error
        with self._lock:
            self._chores += 1
            chore_id = f"c{self._chores}"
        return worktree.ChoreHandle(
            run_id=run_id, chore_id=chore_id, branch=f"chore/{run_id}/{chore_id}",
            # the real layout, <worktree_root>/<run>/chores/<chore_id> (live check, issue 15)
            path=worktree.claim_dir(worktree_root or self.worktree_root, run_id, chore_id),
            base_branch=base_branch, base_sha="b" * 40, purpose=purpose,
        )

    def close_chore(self, run_id, chore_id, *, repo, runs_root=None, verify_command=None, allow_protected=False):
        self._record("close_chore", run_id, chore_id, repo=repo, runs_root=runs_root,
                     verify_command=verify_command, allow_protected=allow_protected)
        self.close_chore_entered.set()
        if self.close_chore_gate is not None:
            self.close_chore_gate.wait(10)
        with self._lock:
            entry = self.chore_results.pop(0) if self.chore_results else worktree.CloseResult(outcome="no_changes")
        if isinstance(entry, BaseException):
            raise entry
        return entry

    def is_merged(self, repo, base_ref, tip_sha):
        self._record("is_merged", repo, base_ref, tip_sha)
        return self.merged.get(tip_sha)

    def branch_exists(self, branch, cwd=None) -> bool:
        self._record("branch_exists", branch, cwd=cwd)
        if branch in self.branches:
            return self.branches[branch]
        parts = branch.split("/")
        return len(parts) == 3 and parts[0] == "claim" and self.claim_dir(parts[1], parts[2]).is_dir()

    def commits_ahead(self, repo, base_ref, branch) -> int:
        self._record("commits_ahead", repo, base_ref, branch)
        return self.ahead.get(branch, 0)

    def is_ancestor(self, repo, ancestor, descendant):
        self._record("is_ancestor", repo, ancestor, descendant)
        return ancestor == descendant or (ancestor, descendant) in self.ancestors

    def settle_primary_tree(self, repo, *, owned_tips=(), chore_runs=(), on_reclaim=None, wait_sec=None):
        self._record("settle_primary_tree", repo, owned_tips=list(owned_tips), chore_runs=list(chore_runs))
        if self.primary_tree_error is not None:
            raise self.primary_tree_error
        found = dict(self.primary_tree or {})
        for record in found.pop("reclaimed_records", []):
            if on_reclaim is not None:
                on_reclaim(record)
        return found or {"merge_lock": "free", "merge_head": None, "merge_head_action": "none", "index_lock": None}


class FakeProcessOps:
    """Stands in for `scheduler.ProcessOps` (#038 O4b): `identities[pid]` is what `identity(pid)`
    returns -- `(state, creation time)` -- default `("dead", None)`; `kill_tree(pid)` records the
    PID in `killed` (and marks it dead), or raises `kill_errors[pid]` if one is set. Every call is
    recorded in `calls`."""

    def __init__(self):
        self.identities: dict[int, tuple[str, int | None]] = {}
        self.kill_errors: dict[int, Exception] = {}
        self.killed: list[int] = []
        self.calls: list[tuple[str, int]] = []
        self._lock = threading.Lock()

    def identity(self, pid: int) -> tuple[str, int | None]:
        with self._lock:
            self.calls.append(("identity", pid))
            return self.identities.get(pid, ("dead", None))

    def kill_tree(self, pid: int) -> None:
        with self._lock:
            self.calls.append(("kill_tree", pid))
            error = self.kill_errors.get(pid)
            if error is None:
                self.killed.append(pid)
                self.identities[pid] = ("dead", None)
        if error is not None:
            raise error
