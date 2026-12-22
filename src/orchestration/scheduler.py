"""
The scheduler core, as a Python API (#038 O4a, plan §4 Component D).

Mechanics, not decisions. Every public function here is the continuation of one of plan §2's four
sources of a status change:

- an agent's tool call (`spawn`, `stop_worker`, `end_run`, `finish`, `retry_close`, `redirect`,
  `rebrief`, and `deliver` after the mail a tool files);
- a user action (`stop_run`, `extend_run`, a user-sourced `stop_worker`);
- a process event (the `WorkerEvents` a port calls: started, exited, turn ended, ...);
- a configured limit (plan Q12: the spawn cap and the wall-clock deadline inside the spawn
  compare-and-set, the turn and token caps on the port's own reports).

There is no timer loop, no polling thread, and no status inferred from git or from turn ends.
Every status change goes through `ledger.transaction()`/`transition()` or a `*_checked` ledger
function; the scheduler's own state is in memory only and says what is *in flight* (a port, a
close, a deferred stop), never what a record's status is.

Threads and locks:

- The in-memory maps below live under one `threading.Lock` (`_lock`). It is **never held while
  calling the ledger, git or a port** -- each method reads or updates the maps under the lock,
  releases it, then acts.
- Background work (provisioning and starting a spawned worker, disposing of a claim, a close and
  its continuation, a finalize) runs on the scheduler's own thread pool. `drain(timeout)` waits
  for it.
- Ports report on their own threads through a `_SchedulerEvents` per port; a handler never raises
  into the port.
- Each ledger connection is thread-local; background jobs close theirs when they finish.

Imports without Qt or a display: the production port, `worker.WorkerSession`, is imported only
when a port is actually built with no `port_factory` injected.

The in-memory state (all keyed by `(run_id, worker_id)` unless noted):

- `_live`: the `_LiveWorker` for each worker with a port this process launched (or is launching):
  its port, spec, worktree path, and the launch/release hand-off flags;
- `_closing`: workers with a close in flight (`ops.close`/`ops.retry_close` running); a disposal
  waits for it;
- `_outcome_pending`: workers whose close has returned and whose continuation (the outcome's
  mail, the deferred stop or exit) is still running; a FINISHING worker isn't finalized then;
- `_deferred_exits`: a process exit that arrived while the worker was CLOSING (or FINISHING with
  its close continuation still running), applied after the close outcome, as its reason
  ("exit" | "timeout");
- `_stop_sources`: the `(source, reason)` of a stop deferred because the worker was CLOSING;
  a cache of what `ledger.request_stop` persisted with the worker's `stop_requested` (its
  `stop_source` and `stop_reason`, #038 O4b), which a close's continuation falls back to;
- `_pending_disposals`: a claim disposal (decision 7) that waits for the close in flight to
  return, as its reason;
- `_close_results`: a merged or no-changes `CloseResult`, kept for the CLOSED notice;
- `_finalized`: workers whose finalize (FINISHING -> CLOSED) has begun (once per worker);
- `_briefs`: the orchestrator's brief text per worker, reused by a re-brief; a cache of the
  worker record's `brief` (written in the spawn compare-and-set, #038 O4b), which it falls back
  to after a restart;
- `_triggers` (keyed by `(run_id, agent_id)`): the newest mail id delivered as that agent's
  current turn (`deliver`/`current_trigger`);
- `_delivering`/`_deliver_again` (keyed by `(run_id, agent_id)`): one delivery at a time per
  recipient; a `deliver` that arrives meanwhile makes the running one look again;
- `_orchestrator_ports` (keyed by run_id): the orchestrator's port (`attach_orchestrator`), and
  `_orchestrator_started`, the runs whose orchestrator port is ready for a turn;
- `_cap_hit`: workers whose turn or token cap was already acted on (once per worker);
- `_deadline_noticed` (keyed by `(run_id, deadline iso)`): the wall-clock notice, sent once per
  deadline -- an `extend_run` moves the deadline, so passing the new one notices again.

The close (plan §4 C, D3): `finish`/`retry_close` return `{"closing"}` at once and run the close
on the executor. Its outcome becomes mail to the worker (kind `outcome`, from `system`, delivered
as its next turn), a notice to the orchestrator and, for some outcomes, a `notify` to the user
(`_CLOSE_NEXT_STEP` and `_after_close`). A merged or no-changes close leaves the worker FINISHING;
at the end of the turn that carried the outcome (or on a process exit) it is finalized: port
stopped, transcript closed, `ops.teardown` with the real worktree root, FINISHING -> CLOSED, a
notice to the orchestrator.

Resume (#038 O4b, `resume()`): once, at startup, before any tool call, it reconciles what a
crash left -- orphaned processes killed, the primary tree's leftovers settled, each live worker
settled by the §2 tables (a CLOSING one by its recorded close intent and `is_merged`, never by a
new merge), waiting approvals expired -- and returns the orchestrator's ledger summary per run.
`retry_close` on a worker left CLOSING with no close in flight settles it the same way.

Identity tokens (#038 O5a, decision 2): `tokens`, a `TokenRegistry`, holds one live token per
agent session. A worker's is issued at every session start (`_launch`: a spawn's start, a
re-brief, an urgent redirect's relaunch, resume's re-brief) and put in its `PortSpec.agent_token`;
issuing revokes the agent's previous token, and `_release` revokes the port's own token. The
orchestrator's comes from `issue_orchestrator_token` and is revoked when its attached port exits.
`shutdown()` closes the registry: every token revoked, none issued after.
`orchestrator_queue(run_id)` tells `ask_orchestrator` whether the run's orchestrator can take a
question now (attached, busy, and how much undelivered mail is queued for it).

Decisions and chores (#038 O5a step T3, decisions 11 and 13): `approve_result` records the
orchestrator's approval of a WORKING worker's result (`result_approved_at`, with its mail, in one
transaction) and delivers it; `finish(require_approval=True)` -- the worker's `finish_task` -- is
refused without it. The approval survives every close outcome that sends the work back, a
re-brief and resume; `redirect` clears it. `open_chore` opens a chore worktree on the executor and
waits up to `open_chore_wait_sec` (else `{"pending": true}`, the result later a notice);
`close_chore` returns `{"closing"}` at once and runs `worktree.close_chore` on the executor, never
with `allow_protected`, its outcome a notice (and `awaiting_user` a notify to the user).
`shutdown()` waits for chore jobs as it waits for closes.

The orchestrator's host (#038 O6, decisions 11-12; `orchestrator.RunHost`): `add_run_listener`
(called after `end_run`/`stop_run` commit) and `add_chore_listener` (a chore opened, its close
ended, it was torn down) let the host stop an ended run's orchestrator and keep its folders in
step; `detach_orchestrator` removes its port and revokes its token without a user notify. After a
chore's close ends `merged` or `no_changes` its worktree is torn down (`ops.teardown`; `kept` or
`cleanup_pending` is a notice). The orchestrator's PID and creation time are recorded on the run
at `on_started` (schema v5), cleared on exit, detach and shutdown, and `resume()` kills an orphaned
orchestrator by them exactly as it does a worker's.

The app's user controls (#038 O7, decisions 16-18): a close that returns `awaiting_user` because
its diff touches Q10's protected paths (`CloseResult.protected`) also files a WAITING approval --
requester the worker, command "merge <branch> into <base>", description the files -- one at a
time per worker (counting only the ones this scheduler filed), and tells `add_approval_listener`'s
listeners (RunHost keeps the ids, tips and files in memory; the user's approval re-drives the close
with `retry_close(allow_protected=True, approved_tip=<the tip it listed>)`, and a branch that moved
since waits for the user again, with a fresh approval). A dirty or switched primary tree files
none. `close_in_flight` tells RunHost's discard of kept work, and its approval, to wait.
A worker that leaves WORKING for STOPPED or INTERRUPTED has its WAITING approvals expired
(resolved DENIED, with an event saying why): nobody is left to act on them (#038 O7 R2).
"""

from __future__ import annotations

import dataclasses
import logging
import os
import signal
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as _wait_futures
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from src.config import ORCHESTRATION_CONFIG, OrchestrationConfig
from src.orchestration import ledger, summary, worktree
from src.orchestration.brief import render_brief
from src.orchestration.identity import TokenRegistry, TokenRegistryClosed
from src.orchestration.models import (
    RUN_TRANSITIONS,
    TERMINAL_TASK_STATUSES,
    TERMINAL_WORKER_STATES,
    WORKER_TRANSITIONS,
    ApprovalStatus,
    CloseIntent,
    RunRecord,
    RunStatus,
    TaskStatus,
    TransitionSource,
    WorkerRecord,
    WorkerState,
)
from src.orchestration.ports import PortFactory, PortSpec, WorkerEvents, WorkerPort

log = logging.getLogger(__name__)

TOOL = TransitionSource.TOOL
USER = TransitionSource.USER
PROCESS = TransitionSource.PROCESS
POLICY = TransitionSource.POLICY

ORCHESTRATOR = "orchestrator"
# The engines a worker can run on (worker.WORKER_ENGINES, restated so this module stays Qt-free).
WORKER_ENGINES = ("claude", "agy")

# How many times a compare-and-set that lost a race is re-read and retried before giving up.
_CAS_ATTEMPTS = 8

# An `outcome` mail up to this long is previewed whole in a delivery notice (a verify failure's
# output tail is at most 2000 characters, worktree._VERIFY_TAIL_CHARS).
_OUTCOME_WHOLE_CHARS = 4000

# Close outcomes (worktree.CLOSE_OUTCOMES) by what they mean for the worker.
_CLOSE_DONE = ("merged", "no_changes")
_CLOSE_WAITING = ("awaiting_user", "awaiting_lock")

# What a worker is told to do next after a close outcome that leaves it WORKING.
_CLOSE_NEXT_STEP = {
    "conflicts": "Merge the base branch into your worktree yourself, resolve the conflicts in these "
    "files, commit, then call finish_task again.",
    "verify_failed": "The verification command failed; its output's tail is above. Fix what it "
    "reports, commit, then call finish_task again.",
    "out_of_scope": "Revert your changes to these files, or ask the orchestrator to widen your "
    "scope; then commit and call finish_task again.",
    "uncommitted": "Commit (or remove) these uncommitted changes, then call finish_task again.",
    "moved": "Your branch or the base branch moved while the close ran. Call finish_task again to "
    "re-sync and re-verify.",
    "merge_failed": "The merge into the base branch failed and was aborted; nothing was merged. "
    "Call finish_task again; if it fails again, tell the orchestrator.",
}

_Key = tuple[str, str]

# #038 O5a (decision 11): finish_task's refusal before the orchestrator approved the result.
APPROVAL_REQUIRED = (
    "the orchestrator hasn't approved your result yet; call report_done and wait for its decision"
)

UNTRUSTED_CLOSE = (
    "{repo} isn't trusted any more, so nothing was merged. Trust it again in Full Shadow → Settings → "
    "Target & trust, then retry the close."
)

# Decision 11 (#038 O4b): a relaunched session repeats the orchestrator's mail that the previous
# session had already read, newest first, up to this many characters.
_READ_MAIL_CAP_CHARS = 6000


class SchedulerError(Exception):
    """A scheduler call that can't be answered with a refusal dict (start_run's detached HEAD, a
    call after shutdown())."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class WorktreeOps:
    """The worktree operations the scheduler calls, injected (decision 8) so tests script close
    outcomes and races without git. The defaults are the real `worktree.py` functions, called with
    the same keyword arguments."""

    provision: Callable[..., Any] = worktree.provision
    close: Callable[..., Any] = worktree.close
    retry_close: Callable[..., Any] = worktree.retry_close
    teardown: Callable[..., Any] = worktree.teardown
    abandon: Callable[..., Any] = worktree.abandon
    adopt: Callable[..., Any] = worktree.adopt
    is_merged: Callable[..., Any] = worktree.is_merged
    # #038 O4b (step R3): whether a STARTING leftover's claim branch was ever created.
    branch_exists: Callable[..., Any] = worktree.branch_exists
    # #038 O4b: resume's close decision (decision 6) and its primary-tree step (decision 9).
    is_ancestor: Callable[..., Any] = worktree.is_ancestor
    settle_primary_tree: Callable[..., Any] = worktree.settle_primary_tree
    worktree_path_for: Callable[..., Any] = worktree.worktree_path_for
    current_branch: Callable[..., Any] = worktree.current_branch
    default_worktree_root: Callable[..., Any] = worktree.default_worktree_root
    # #038 O4b fix step F (N2): resume groups runs by repository (the git common dir), not by the
    # path string each run recorded.
    repo_key: Callable[..., Any] = worktree.repo_key
    # #038 O5a (step T3, decision 13): the orchestrator's chores, run on the executor.
    open_chore: Callable[..., Any] = worktree.open_chore
    close_chore: Callable[..., Any] = worktree.close_chore
    # #038 O7 (decision 14): kept work -- how many commits a claim branch has over the base.
    commits_ahead: Callable[..., Any] = worktree.commits_ahead
    # #038 issue 20: kept work across runs -- every claim/* branch in the target repo.
    claim_branches: Callable[..., Any] = worktree.claim_branches
    # Review nit N6: every claim's worktree path from one `git worktree list`.
    worktree_paths: Callable[..., Any] = worktree.worktree_paths_by_branch


class _StopFromRecord(tuple):
    """A `(source, reason)` stop the close continuation read from the worker's record rather
    than from the `_stop_sources` cache (#038 O4b, `_end_close`): its own `stop_worker` call is
    applying it too, so the continuation leaves that call's notices to it."""

    __slots__ = ()


def _stop_of(worker: WorkerRecord) -> tuple[TransitionSource, str] | None:
    """A worker record's persisted stop as `(source, reason)`, or None when none is requested.
    No recorded source (a pre-v3 database) or an unknown one means `tool` (decision 1)."""
    if not worker.stop_requested:
        return None
    try:
        source = TransitionSource(worker.stop_source) if worker.stop_source else TOOL
    except ValueError:
        source = TOOL
    return source, worker.stop_reason or ""


def _format_read_mail(mails: list, cap: int) -> str:
    """The already-read block (decision 11): `mails` newest first; entries are kept whole while
    they fit in `cap` characters (the newest is cut to fit when it alone doesn't), and a
    truncation line says how many older ones were left out."""
    heading = (
        "Mail from the orchestrator that your previous session had already read (newest first). "
        "It is repeated here because this session starts without it; it still applies unless "
        "newer mail says otherwise:"
    )
    entries: list[str] = []
    used = 0
    shown = 0
    cut = False
    for mail in mails:
        entry = f"- {mail.id} ({mail.kind}, filed {mail.filed_at}):\n{(mail.body or '').strip()}"
        room = cap - used
        if len(entry) > room:
            if not entries and room > 3:
                entries.append(entry[: room - 3].rstrip() + "...")
                shown += 1
                cut = True
            break
        entries.append(entry)
        used += len(entry) + 1
        shown += 1
    lines = [heading, *entries]
    left_out = len(mails) - shown
    if left_out > 0 or cut:
        parts = []
        if cut:
            parts.append("the newest message was cut short")
        if left_out > 0:
            parts.append(f"{left_out} older message{'s' if left_out != 1 else ''} not shown")
        lines.append(f"[truncated at {cap:,} characters: {'; '.join(parts)}]")
    return "\n".join(lines)


# How resume's per-worker actions read in the user's notify.
_RESUME_NOTIFY_WORDS = {
    "rebriefed": "worker(s) re-briefed",
    "stopped": "worker(s) stopped",
    "failed_start": "worker(s) still starting, marked failed",
    "finalized": "worker(s) finalized",
    "reverted_to_interrupted": "worker(s) whose close hadn't merged, left interrupted",
    "error": "worker(s) resume couldn't settle",
}


def _resume_note(reverted: bool, *, restarted: bool = True) -> str:
    """The note a worker re-briefed by resume (or by retry_close's recovery) starts with
    (answer 4): the app restarted -- or, for retry_close's recovery (`restarted=False`, #038 O4b
    fix step F N4), that the recovery ended its session -- and, after a close that didn't
    complete, that `finish_task` must be called again."""
    if restarted:
        text = "The app restarted while you were working, and your previous session ended with it."
    else:
        text = (
            "Your close was left unfinished, and your previous session was ended while the "
            "orchestrator's retry_close settled it."
        )
    text += (
        " Your worktree and your commits are as you left them; check `git status` and `git log` "
        "there, then carry on."
    )
    if reverted:
        text += (
            "\n\nAn earlier finish_task call of yours did not complete: nothing was merged, and your "
            "tasks are in progress again. Any earlier message telling you to wait for your close's "
            "outcome no longer applies. When your work is ready, call finish_task again."
        )
    return text


def _repo_key(repo) -> str:
    return os.path.normcase(os.path.abspath(str(repo)))


def _single_intent(tasks: list) -> CloseIntent | None:
    """The one close intent every task in `tasks` carries (decision 6), or None when there are no
    tasks, one has none, they differ, or it lacks a tip or a base ref."""
    if not tasks or any(t.close_intent is None for t in tasks):
        return None
    intents = {
        (t.close_intent.tip_sha, t.close_intent.base_ref, t.close_intent.base_sha) for t in tasks
    }
    if len(intents) != 1:
        return None
    intent = tasks[0].close_intent
    if not intent.tip_sha or not intent.base_ref:
        return None
    return intent


def _describe_primary_tree(repo, found: dict) -> tuple[dict, list[str]]:
    """`settle_primary_tree`'s findings as the report's `repo` entry (text per item), and what of
    it waits on the user (decision 9)."""
    waits: list[str] = []
    described = {"path": str(repo)}
    lock = str(found.get("merge_lock") or "free")
    if lock == "reclaimed":
        described["merge_lock"] = "a stale merge.lock was reclaimed"
    elif lock.startswith("busy"):
        described["merge_lock"] = f"held by a live owner; the MERGE_HEAD check was skipped ({lock})"
        waits.append(f"merge.lock in {repo} is held by a live process ({lock})")
    else:
        described["merge_lock"] = "free"
    head = found.get("merge_head")
    action = found.get("merge_head_action") or "none"
    if not head and action in ("none", "skipped"):
        described["merge_head"] = "none" if action == "none" else "not checked (merge.lock busy)"
    elif action == "aborted":
        described["merge_head"] = f"{head}: aborted (the app's own close or chore left it)"
    elif action == "left":
        described["merge_head"] = (
            f"{head}: left alone, it isn't the app's; closes on this repo wait for the user until it is resolved"
        )
        waits.append(
            f"a merge in progress in {repo} (MERGE_HEAD {head}) isn't the app's: finish or abort it; "
            "closes on this repo wait until then"
        )
    elif action == "abort_failed":
        described["merge_head"] = f"{head}: the app's own, but `git merge --abort` didn't clear it"
        waits.append(f"`git merge --abort` didn't clear MERGE_HEAD {head} in {repo}; resolve it by hand")
    else:
        described["merge_head"] = f"{head}: {action}"
    index_lock = found.get("index_lock")
    if index_lock:
        described["index_lock"] = f"{index_lock} exists; left in place (never deleted)"
        waits.append(f"{index_lock} was left by a git command; remove it once no git command is running there")
    else:
        described["index_lock"] = "none"
    return described, waits


def _kill_process_tree(pid: int) -> None:
    """Kills process `pid` and every process it started (#038 O4b, decision 2): on Windows
    `taskkill /PID <pid> /T /F`, elsewhere SIGKILL to the process. Raises OSError when it
    couldn't."""
    pid = int(pid)
    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[:300]
            raise OSError(f"taskkill /PID {pid} /T /F failed ({result.returncode}): {detail}")
        return
    os.kill(pid, signal.SIGKILL)


@dataclass
class ProcessOps:
    """The process operations resume needs to clean up after a hard crash (#038 O4b, decision
    2), injected like `WorktreeOps` so tests fake them. `identity(pid)` returns
    `("dead" | "alive" | "unknown", creation time or None)` -- the creation time pins a live
    process's identity, so a PID the OS has reused is told apart; `kill_tree(pid)` kills the
    process and its children (raising when it can't). The defaults are real."""

    identity: Callable[..., Any] = worktree._process_identity
    kill_tree: Callable[..., Any] = _kill_process_tree


@dataclass(eq=False)
class _LiveWorker:
    """One worker's in-flight port and the hand-off between the thread launching it and whoever
    stops it. Mutable fields change only under `Scheduler._lock`.

    `busy` is True while the launch thread is inside a step (provisioning, building the port,
    `start()`): a release asked for then is parked in `pending_release` and carried out by the
    launch thread at the end of that step, so a claim is never disposed of under a provisioning
    that is still running, and a port started after a stop is stopped at once.

    A relaunch (`relaunch=True`: an urgent redirect or a re-brief) reuses the worker's existing
    worktree -- nothing is provisioned -- and its `on_started` doesn't move the worker (it is
    already WORKING); `note` goes at the top of its brief, and the mail ids in `skip_mail` are
    marked delivered by that brief without being previewed in it (the note already says them)."""

    run_id: str
    worker_id: str
    engine: str
    brief: str = ""
    worktree_root: str | None = None
    worktree_path: str | None = None
    provisioned: bool = False
    port: WorkerPort | None = None
    spec: PortSpec | None = None
    busy: bool = False
    pending_release: dict | None = None
    released: bool = False
    exited: str | None = None  # the reason, once the port reported its process lost
    relaunch: bool = False
    note: str = ""
    skip_mail: tuple = ()
    started: bool = False  # on_started was applied: the brief is submitted, mail can be delivered
    finalize_after_turn: bool = False  # FINISHING: the outcome turn has been submitted
    pid: int | None = None  # the port's process id, once recorded on the worker (#038 O4b)
    # Turn accounting (fix S1): turns this scheduler submitted to the port, and the port's
    # on_turn_ended reports received. A port's is_busy() goes False before its on_turn_ended
    # reaches the scheduler, so the outcome can be delivered while the finish_task turn's end is
    # still in flight; `outcome_turn` is the outcome turn's sequence number, and the worker is
    # finalized only at that turn's end (`_after_turn_ended`).
    turns_submitted: int = 0
    turns_ended: int = 0
    outcome_turn: int | None = None
    # #038 O5a: this port's identity token (a secret: kept out of the repr); revoked by `_release`.
    token: str | None = dataclasses.field(default=None, repr=False)

    @property
    def key(self) -> _Key:
        return (self.run_id, self.worker_id)


class _SchedulerEvents(WorkerEvents):
    """The `WorkerEvents` the scheduler hands one port. Forwards each call to the scheduler with
    the port's `_LiveWorker`; an exception is logged, never raised into the port's thread."""

    def __init__(self, scheduler: "Scheduler", live: _LiveWorker):
        self._scheduler = scheduler
        self._live = live

    def _call(self, name: str, *args) -> None:
        try:
            getattr(self._scheduler, name)(self._live, *args)
        except Exception:  # noqa: BLE001 -- never into the port's reader thread
            log.exception("scheduler: %s for %s raised", name, self._live.worker_id)

    def on_started(self) -> None:
        self._call("_on_started")

    def on_model_turn(self) -> None:
        self._call("_on_model_turn")

    def on_tool_call(self, name: str) -> None:
        self._call("_on_tool_call", name)

    def on_usage(self, tokens: int) -> None:
        self._call("_on_usage", tokens)

    def on_turn_ended(self, text: str | None, error: str | None) -> None:
        self._call("_on_turn_ended", text, error)

    def on_process_exit(self, reason: str) -> None:
        self._call("_on_process_exit", reason)

    def on_stream_line(self, raw: str) -> None:
        self._call("_on_stream_line", raw)


class _OrchestratorEvents(WorkerEvents):
    """The `WorkerEvents` for a run's orchestrator port (`attach_orchestrator`). Its turns and
    tool calls count against no worker cap; what matters is when it is ready for a turn (mail is
    delivered) and when its process is lost (the user is told; the run stays ACTIVE)."""

    def __init__(self, scheduler: "Scheduler", run_id: str, port: WorkerPort):
        self._scheduler = scheduler
        self._run_id = run_id
        self._port = port

    def _call(self, name: str, *args) -> None:
        try:
            getattr(self._scheduler, name)(self._run_id, self._port, *args)
        except Exception:  # noqa: BLE001 -- never into the port's reader thread
            log.exception("scheduler: %s for %s's orchestrator raised", name, self._run_id)

    def on_started(self) -> None:
        self._call("_on_orchestrator_started")

    def on_turn_ended(self, text: str | None, error: str | None) -> None:
        self._call("_on_orchestrator_turn_ended")

    def on_process_exit(self, reason: str) -> None:
        self._call("_on_orchestrator_exit", reason)


@dataclass(eq=False)
class _ChoreOpen:
    """One `open_chore` in flight (#038 O5a, decision 13): the hand-off between the caller
    waiting up to `open_chore_wait_sec` and the executor job. `result` and `abandoned` change only
    under `lock`, so the result goes either to the caller or, once it gave up, to a notice."""

    purpose: str
    run_id: str = ""
    lock: Any = dataclasses.field(default_factory=threading.Lock)
    done: threading.Event = dataclasses.field(default_factory=threading.Event)
    result: dict | None = None
    abandoned: bool = False


class Scheduler:
    """See the module docstring. `port_factory=None` means `worker.WorkerSession`; `ops=None`
    means the real worktree functions; `process_ops=None` the real process operations (#038 O4b);
    `worktree_root=None` means `worktree.default_worktree_root` of the run's repo (resolved once
    per repo, outside any transaction)."""

    def __init__(
        self,
        *,
        runs_root=None,
        config: OrchestrationConfig = ORCHESTRATION_CONFIG,
        port_factory: PortFactory | None = None,
        ops: WorktreeOps | None = None,
        worktree_root=None,
        background_threads: int = 8,
        process_ops: ProcessOps | None = None,
        tokens: TokenRegistry | None = None,
    ):
        self.runs_root = runs_root
        # #038 O5a (decision 2): the agents' identity tokens, in memory only.
        self.tokens = tokens if tokens is not None else TokenRegistry()
        self.config = config
        self.ops = ops if ops is not None else WorktreeOps()
        self.process_ops = process_ops if process_ops is not None else ProcessOps()
        self.worktree_root = str(worktree_root) if worktree_root is not None else None
        self._port_factory = port_factory

        self._lock = threading.Lock()
        # Notified whenever a close ends or a background job finishes (shutdown() waits on it).
        self._changed = threading.Condition(self._lock)
        self._executor = ThreadPoolExecutor(max_workers=background_threads, thread_name_prefix="scheduler")
        self._executor_open = True
        self._futures: set[Future] = set()
        self._accepting = True
        self._shut_down = False

        # In-memory state (module docstring). Guarded by _lock.
        self._live: dict[_Key, _LiveWorker] = {}
        self._closing: set[_Key] = set()
        # #038 O4b fix step F: keys whose `_closing` reservation is retry_close's recovery's, held
        # through decision 7, so a stop meanwhile defers to it (S6); and keys a re-brief is
        # registering a new port for, which shutdown() waits for (S3).
        self._recovering: set[_Key] = set()
        self._relaunching: set[_Key] = set()
        self._outcome_pending: set[_Key] = set()
        self._deferred_exits: dict[_Key, str] = {}
        self._stop_sources: dict[_Key, tuple[TransitionSource, str]] = {}
        self._pending_disposals: dict[_Key, str] = {}
        self._close_results: dict[_Key, Any] = {}
        self._finalized: set[_Key] = set()
        self._briefs: dict[_Key, str] = {}
        self._triggers: dict[tuple[str, str], str] = {}
        self._delivering: set[tuple[str, str]] = set()
        self._deliver_again: set[tuple[str, str]] = set()
        self._orchestrator_ports: dict[str, WorkerPort] = {}
        self._orchestrator_started: set[str] = set()
        # #038 O5a: the orchestrator token live when each run's port was attached; revoked when
        # that port exits.
        self._orchestrator_tokens: dict[str, str | None] = {}
        # #038 O5a (step T3, decision 13): chore jobs on the executor (shutdown() waits for them
        # like closes), and the chores whose close is in flight (a second close_chore is refused).
        self._chore_jobs: set[object] = set()
        self._closing_chores: set[_Key] = set()
        # #038 O5a fix step F (B1): runs whose end_run is between its chore check and its commit;
        # open_chore/close_chore refuse them, so no chore job starts on a run that is ending.
        self._ending: set[str] = set()
        self._cap_hit: set[_Key] = set()
        self._deadline_noticed: set[tuple[str, str]] = set()
        self._worktree_roots: dict[str, str] = {}
        # #038 O6 (decision 12): the PID recorded for each run's attached orchestrator port.
        self._orchestrator_pids: dict[str, int] = {}
        # #038 O6 (decisions 11-12): RunHost's listeners. Run listeners are called as
        # fn(run_id, status) after end_run/stop_run commit; chore listeners as
        # fn(run_id, chore_id, change) after a chore opened, a chore close ended ("closed") or a
        # chore was torn down ("torn_down"). A listener's exception is logged, never raised.
        self._run_listeners: list[Callable[[str, str], None]] = []
        self._chore_listeners: list[Callable[[str, str, str], None]] = []
        # #038 O7 (decisions 17-18): RunHost's listener for the protected-close approvals this
        # scheduler files, called as fn(run_id, approval_id, worker_id, tip_sha, files). The ids
        # live in the host's memory only: a ledger row alone never approves anything.
        self._approval_listeners: list[Callable[..., None]] = []
        # #038 O7 review (N1, B1): the protected-close approval this scheduler filed for each
        # worker, {key: (approval_id, tip_sha, files)}. "One WAITING approval per worker" counts
        # only these, never a ledger row alone; a close waiting on another tip or another
        # protected set expires the old one and files a fresh one.
        self._filed_approvals: dict[_Key, tuple[str, str | None, tuple[str, ...]]] = {}
        # #038 O7 review (N5): workers whose claim disposal (`_dispose_claim`) is running now;
        # `close_in_flight` covers them, so RunHost's discard never races one.
        self._disposing: set[_Key] = set()
        self._verify_for: Callable[[str], str | None] | None = None

        # Transcript files are written under their own lock: file I/O, not scheduler state.
        self._transcript_lock = threading.Lock()
        self._transcripts: dict[_Key, Any] = {}
        # Keys whose transcript was closed by a release: a stream line already past
        # `_on_stream_line`'s check doesn't reopen it (fix N2). A relaunch reopens its key.
        self._transcripts_closed: set[_Key] = set()

    # =====================================================================================
    # Runs
    # =====================================================================================

    def start_run(self, goal: str, *, repo, engine: str = "claude", source: TransitionSource = TOOL) -> RunRecord:
        """Decision 3: a run records its target `repo` and, as its base branch, the branch checked
        out there now (`current_branch`, which refuses a detached HEAD). Raises SchedulerError when
        the run can't start."""
        self._require_accepting()
        if source not in RUN_TRANSITIONS[(None, RunStatus.ACTIVE)]:
            raise SchedulerError(f"a run can't be started by source {source.value!r}")
        if engine not in WORKER_ENGINES:
            raise SchedulerError(f"unknown engine {engine!r}; expected one of {WORKER_ENGINES}")
        try:
            base_branch = self.ops.current_branch(repo)
        except Exception as e:  # noqa: BLE001 -- WorktreeError (detached HEAD, not a repo) and kin
            raise SchedulerError(f"can't start a run in {repo}: {e}") from e
        run = ledger.open_run(goal, engine, base_branch=base_branch, repo=str(repo), runs_root=self.runs_root)
        self._event(run.run_id, "status", f"run {run.run_id} started ({source.value}) in {repo} on {base_branch}")
        return run

    def extend_run(self, run_id: str, seconds: float, *, source: TransitionSource = USER) -> dict:
        """Plan Q12 / decision 9: moves the run's wall-clock deadline `seconds` later.
        Returns `{"run_id", "deadline"}` or `{"refused": reason}`."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        try:
            run = ledger.extend_run(run_id, seconds, source=source, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        deadline = ledger.run_deadline(run, self.config.run_wall_clock_sec)
        return {"run_id": run_id, "deadline": deadline.isoformat() if deadline else None}

    def end_run(self, run_id: str, *, failed: bool = False, reason: str = "") -> dict:
        """The orchestrator's `end_run` (source tool): ACTIVE -> DONE, or -> FAILED. Refused while
        any worker isn't terminal or any task is IN_PROGRESS or CLOSING, with the reason naming
        them. Returns `{"ended": status}` or `{"refused": reason}`.

        #038 O5a fix step F (B1): also refused while the run has a chore close in flight or an
        `open_chore` whose result hasn't reached anyone yet, naming them: their outcome is a
        notice to the orchestrator, which an ended run can't take. From the check to the commit
        the run is `_ending`, and open_chore/close_chore refuse it."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        with self._lock:
            chores = self._chores_in_flight(run_id)
            if chores:
                return {"refused": f"run {run_id} still has live work: {chores}; wait for its notice"}
            self._ending.add(run_id)
        try:
            run = ledger.end_run_checked(run_id, failed=failed, reason=reason, source=TOOL, runs_root=self.runs_root)
        except ledger.Refused as e:
            return {"refused": e.reason}
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        finally:
            with self._lock:
                self._ending.discard(run_id)
        self._notify_run_ended(run_id, run.status.value, reason, source=TOOL)
        self._fire_run_listeners(run_id, run.status.value)
        return {"ended": run.status.value}

    def _notify_run_ended(self, run_id: str, status: str, reason: str, *, source: TransitionSource) -> None:
        """Live check (issue 5): a run's end reaches the user as a notification carrying its
        summary (end_run's reason, or why it was stopped), not only as a ledger event. Urgent when
        it failed or something other than the user or the orchestrator stopped it; `attention` (a
        toast, plan Q6) when it is done; `info` when the user stopped it themselves.

        The `urgent` branch for a source other than the user or the orchestrator (TOOL) is
        unreachable today: `models.RUN_TRANSITIONS` lets only TOOL or USER end a run. It is kept so
        that a future source allowed to end a run (a resume, a guard) is loud by default."""
        what = {"done": "is done", "failed": "failed", "cancelled": "was stopped"}.get(status, f"ended ({status})")
        text = f"Run {run_id} {what}" + (f": {reason.strip()}" if reason and reason.strip() else ".")
        if status == "failed" or source not in (TOOL, USER):
            urgency = "urgent"
        elif source == USER:
            urgency = "info"
        else:
            urgency = "attention"
        self._notify(run_id, text, urgency=urgency)

    def _chores_in_flight(self, run_id: str) -> str:
        """Under `self._lock`: the run's chore jobs whose outcome is still to come, as text for a
        refusal ("" when none) -- closes in flight, and opens whose result neither reached the
        waiting call nor went out as a notice yet."""
        parts = []
        closing = sorted(c for (r, c) in self._closing_chores if r == run_id)
        if closing:
            parts.append("chores " + ", ".join(f"{c} (closing)" for c in closing))
        opening = [
            j.purpose for j in self._chore_jobs
            if isinstance(j, _ChoreOpen) and j.run_id == run_id and (j.abandoned or not j.done.is_set())
        ]
        if opening:
            parts.append("open_chore " + ", ".join(f"({p!r}) pending" for p in sorted(opening)))
        return "; ".join(parts)

    def stop_run(
        self, run_id: str, *, source: TransitionSource = USER, failed: bool = False, reason: str = ""
    ) -> dict:
        """Stop run (plan §2 Run table): first the run ACTIVE -> CANCELLED (or -> FAILED), so no
        spawn can start after it; then every PENDING task -> CANCELLED; then `stop_worker` for
        every live worker (a CLOSING one gets the deferred stop). A run that has already ended is
        still swept (its PENDING tasks and live workers), so a stop_run that was cut short can be
        repeated. Returns `{"run": status, "cancelled_tasks": [...], "workers": {id: result}}` or
        `{"refused": reason}`."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        to = RunStatus.FAILED if failed else RunStatus.CANCELLED
        try:
            [run] = ledger.transition(
                run_id, "run", [run_id], expect=RunStatus.ACTIVE, to=to, source=source,
                runs_root=self.runs_root, closed_at=_now_iso(),
            )
            run_status = run.status.value
            ended_now = True
        except ledger.LedgerError as e:
            ended_now = False
            try:
                run = ledger.get_run(run_id, runs_root=self.runs_root)
            except ledger.LedgerError as e2:
                return {"refused": str(e2)}
            if run.status == RunStatus.ACTIVE or run.legacy:
                return {"refused": str(e)}
            run_status = run.status.value
        why = reason or f"the run was stopped ({source.value})"
        if reason:
            self._event(run_id, "status", f"run {run_id} stopped ({source.value}): {reason}")

        cancelled = self._cancel_pending_tasks(run_id, source, why)
        results: dict[str, dict] = {}
        try:
            workers = ledger.list_workers(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            workers = []
        for w in workers:
            if w.state not in TERMINAL_WORKER_STATES:
                results[w.worker_id] = self._stop_worker(run_id, w.worker_id, source=source, reason=why)
        if ended_now:
            self._notify_run_ended(run_id, run_status, why, source=source)
        self._fire_run_listeners(run_id, run_status)
        return {"run": run_status, "cancelled_tasks": cancelled, "workers": results}

    def _cancel_pending_tasks(self, run_id: str, source: TransitionSource, why: str) -> list[str]:
        for _ in range(_CAS_ATTEMPTS):
            try:
                pending = [
                    t.id for t in ledger.list_tasks(run_id, runs_root=self.runs_root)
                    if t.status == TaskStatus.PENDING
                ]
            except ledger.LedgerError:
                return []
            if not pending:
                return []
            try:
                ledger.transaction(
                    run_id,
                    [{"kind": "task", "ids": pending, "expect": TaskStatus.PENDING, "to": TaskStatus.CANCELLED,
                      "fields": {"outcome": why, "closed_at": _now_iso()}}],
                    source=source, runs_root=self.runs_root,
                )
                return pending
            except ledger.IllegalTransition:
                continue  # a task moved under us; read again
            except ledger.LedgerError as e:
                self._event(run_id, "error", f"stop_run couldn't cancel pending tasks: {e}")
                return []
        return []

    # =====================================================================================
    # Spawn
    # =====================================================================================

    def spawn(
        self,
        run_id: str,
        task_ids: list[str],
        *,
        engine: str | None = None,
        brief: str = "",
        request_id: str | None = None,
    ) -> dict:
        """The spawn compare-and-set (plan §2), then provisioning and the start on the background
        executor (decision 2). Returns `{"worker_id", "state": "starting"}` as soon as the
        compare-and-set commits, or `{"refused": reason}` with nothing changed. A `request_id`
        seen before returns that spawn's worker (`state` as it is now) and starts nothing. A
        provisioning or start failure arrives later as a notice to the orchestrator."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        engine = engine or run.engine
        if engine not in WORKER_ENGINES:
            return {"refused": f"unknown engine {engine!r}; expected one of {WORKER_ENGINES}"}
        try:
            root = self._worktree_root_for(run)
        except Exception as e:  # noqa: BLE001 -- the repo isn't a repository, or similar
            return {"refused": f"can't find where {run_id}'s worktrees go: {e}"}

        # The recorded path, resolved as worktree.provision resolves it -- here, before the
        # compare-and-set's transaction, which only joins the worker id on (fix N4).
        claims_dir = Path(root).resolve() if root else None
        created: list[bool] = []

        def _created(_run, _tasks, _all_tasks) -> None:
            # Runs under the ledger's write lock only when this call is the one that spawns (not
            # for a request id seen before): the flag that says "launch it".
            created.append(True)

        try:
            worker = ledger.spawn_worker_checked(
                run_id, task_ids,
                engine=engine,
                max_workers=self.config.max_workers,
                max_spawns=self.config.max_spawns_per_run,
                wall_clock_sec=self.config.run_wall_clock_sec,
                worktree_path=(lambda wid: str(claims_dir / run_id / wid)) if claims_dir is not None else None,
                request_id=request_id,
                validate=_created,
                brief=brief,
                runs_root=self.runs_root,
            )
        except ledger.SpawnRefused as e:
            self._check_deadline(run_id)
            return {"refused": e.reason}
        except ledger.LedgerError as e:
            return {"refused": str(e)}

        if created:
            live = _LiveWorker(
                run_id=run_id, worker_id=worker.worker_id, engine=engine, brief=brief,
                worktree_root=root, busy=True,  # the launch job owns it from here
            )
            with self._lock:
                self._live[live.key] = live
                self._briefs[live.key] = brief
            if self._submit(self._launch, live) is None:
                # Shut down between the compare-and-set and here: nothing was provisioned.
                with self._lock:
                    live.busy = False
                self._release(live, dispose=False)
        return {"worker_id": worker.worker_id, "state": worker.state.value}

    def _launch(self, live: _LiveWorker) -> None:
        """Background: provision the claim, build the port, start it. `on_started` then moves the
        worker to WORKING. Between steps the launch hands over to a stop that arrived meanwhile.
        A relaunch (redirect, re-brief) skips provisioning: the worker is WORKING already and its
        worktree exists."""
        run_id, worker_id = live.key
        if not self._launch_checkpoint(live):
            return
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            self._launch_failed(live, f"its records couldn't be read: {e}")
            return
        expected = WorkerState.WORKING if live.relaunch else WorkerState.STARTING
        if worker.state != expected:
            # A stop won before the launch began: nothing was provisioned here, nothing to dispose
            # of (a relaunch's stop disposes of the claim itself).
            with self._lock:
                live.busy = False
            self._release(live, dispose=False)
            return

        if live.relaunch:
            path = live.worktree_path
        else:
            try:
                path = self.ops.provision(
                    run_id, worker_id, repo=run.repo, base_branch=run.base_branch, worktree_root=live.worktree_root,
                )
            except Exception as e:  # noqa: BLE001 -- WorktreeError or anything else: the start failed
                self._launch_failed(live, f"provisioning its worktree failed: {e}")
                return
            with self._lock:
                live.provisioned = True
                live.worktree_path = str(path)
            if not self._launch_checkpoint(live):
                return

        try:
            tasks = [ledger.get_task(run_id, t, runs_root=self.runs_root) for t in worker.task_ids]
            # #038 O5a (decision 2): a new token for every session start; issuing revokes the
            # worker's previous one. Refused once shut down (TokenRegistryClosed): a failed launch.
            token = self.tokens.issue(run_id, worker_id, "worker")
            with self._lock:
                live.token = token
            spec = PortSpec(
                run=run, worker=worker, tasks=tasks, worktree_path=str(path), engine=live.engine,
                brief=live.brief, turns_used=worker.turns, note=live.note, agent_token=token,
            )
            port = self._make_port(spec, _SchedulerEvents(self, live))
        except Exception as e:  # noqa: BLE001
            self._launch_failed(live, f"building its session failed: {e}")
            return
        with self._lock:
            live.spec = spec
            live.port = port
        if not self._launch_checkpoint(live):
            return

        try:
            port.start()
        except Exception as e:  # noqa: BLE001 -- WorkerStartError or anything else
            self._launch_failed(live, f"starting its session failed: {e}")
            return
        self._launch_checkpoint(live, final=True)

    def _launch_checkpoint(self, live: _LiveWorker, *, final: bool = False) -> bool:
        """The end of one launch step. Returns True to go on to the next step (the launch keeps
        `busy`), or False when the launch must stop here: the scheduler shut down (the port is
        stopped, no status changes), or a release was asked for meanwhile (carried out now).
        With `final`, the launch is over either way and `busy` is cleared."""
        port = None
        pending = None
        with self._lock:
            if self._shut_down:
                live.busy = False
                live.released = True
                if self._live.get(live.key) is live:
                    del self._live[live.key]
                port = live.port
                action = "shutdown"
            elif live.released:
                live.busy = False
                action = "gone"
            elif live.pending_release is not None:
                live.busy = False
                pending, live.pending_release = live.pending_release, None
                action = "release"
            else:
                if final:
                    live.busy = False
                return True
        if action == "shutdown" and port is not None:
            self._stop_port(port)
            self._clear_pid(live)
        elif action == "release":
            self._release(live, **pending)
        return False

    def _launch_failed(self, live: _LiveWorker, reason: str) -> None:
        with self._lock:
            live.busy = False
            # A stop parked meanwhile already moved the worker out of STARTING; _start_failed
            # finds that and releases (with disposal) all the same.
            pending, live.pending_release = live.pending_release, None
        if self._is_shut_down():
            # No status change after shutdown() (fix N1): the records stay for O4b's resume.
            self._release(live, dispose=False)
            self._event(live.run_id, "status", f"{live.worker_id}: its launch failed after shutdown ({reason}); left for resume", live.worker_id)
            return
        if live.relaunch:
            self._relaunch_failed(live, reason, pending)
            return
        self._start_failed(live, reason)

    def _relaunch_failed(self, live: _LiveWorker, reason: str, pending: dict | None) -> None:
        """A redirect's or re-brief's new session didn't start: the worker is WORKING with no
        process, which is a lost process -- WORKING -> INTERRUPTED (source process) and a notice.
        A stop that arrived meanwhile has already moved it; then only its parked release runs."""
        if pending is not None:
            self._release(live, **pending)
            return
        if not self._interrupt(live.run_id, live.worker_id, f"its new session failed to start ({reason})", live=live):
            self._release(live, dispose=False)

    def _start_failed(self, live: _LiveWorker, reason: str) -> None:
        """Plan §2: provisioning or the start failed after the spawn compare-and-set. In one
        transaction (source process): the worker STARTING -> FAILED and its tasks IN_PROGRESS ->
        PENDING with the assignment cleared. Then the port is stopped, whatever was provisioned
        is disposed of (decision 7) and the orchestrator gets a notice. A stop that won the race
        has already moved the worker; then only the release happens."""
        run_id, worker_id = live.key
        failed = False
        returned: list[str] = []
        for _ in range(_CAS_ATTEMPTS):
            try:
                worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
            except ledger.LedgerError:
                break
            if worker.state != WorkerState.STARTING:
                break
            returned = self._set_tasks_in(run_id, worker, TaskStatus.IN_PROGRESS)
            ops = [{"kind": "worker", "ids": [worker_id], "expect": WorkerState.STARTING, "to": WorkerState.FAILED}]
            if returned:
                ops.append({
                    "kind": "task", "ids": returned, "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.PENDING,
                    "fields": {"assignee": None, "worker_id": None, "claimed_at": None},
                })
            try:
                ledger.transaction(
                    run_id, ops, source=PROCESS, runs_root=self.runs_root,
                    events=[{"category": "error", "text": f"{worker_id} failed to start: {reason}", "worker_id": worker_id}],
                )
                failed = True
                break
            except ledger.IllegalTransition:
                continue
            except ledger.LedgerError as e:
                self._event(run_id, "error", f"{worker_id}: its failed start couldn't be recorded: {e}", worker_id)
                break
        self._release(live, dispose=True, reason=f"its start failed: {reason}")
        if failed:
            tasks_text = f" Its tasks {', '.join(returned)} are pending again." if returned else ""
            self._notice(run_id, f"Worker {worker_id} failed to start: {reason}.{tasks_text}")

    def _make_port(self, spec: PortSpec, events: WorkerEvents) -> WorkerPort:
        if self._port_factory is not None:
            return self._port_factory(spec, events)
        from src.orchestration.worker import WorkerSession  # PyQt6: only when a real port is built

        return WorkerSession(spec, events, config=self.config, runs_root=self.runs_root)

    def worktree_root_for(self, run: RunRecord) -> str | None:
        """#038 O6: the directory `run`'s worker and chore worktrees go under (the orchestrator's
        folders use the same one). None for a run with no repo."""
        return self._worktree_root_for(run)

    def _worktree_root_for(self, run: RunRecord) -> str | None:
        """The directory claims go under: the scheduler's `worktree_root`, or the repo's default
        (git, so resolved here, outside any transaction, and cached per repo)."""
        if self.worktree_root is not None:
            return self.worktree_root
        if not run.repo:
            return None
        with self._lock:
            cached = self._worktree_roots.get(run.repo)
        if cached is not None:
            return cached
        root = str(self.ops.default_worktree_root(run.repo))
        with self._lock:
            self._worktree_roots[run.repo] = root
        return root

    # =====================================================================================
    # Stop
    # =====================================================================================

    def stop_worker(
        self, run_id: str, worker_id: str, *, source: TransitionSource = TOOL, reason: str = ""
    ) -> dict:
        """Plan Q11: stops the whole set.
        - STARTING, WORKING or INTERRUPTED -> STOPPED and every IN_PROGRESS task of the set ->
          CANCELLED, in one transaction with `source`; then the port is stopped (an explicit stop,
          not a process event) and the claim disposed of (decision 7). Returns
          `{"stopped": worker_id, "cancelled": [task ids]}`.
        - CLOSING -> `request_stop`, the source remembered, `{"deferred": "closing"}`; applied
          after the close outcome (`_end_close`).
        - FINISHING -> `{"moot": "merged; finishing"}`, and the user is told.
        - Terminal -> `{"already": state}`."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        self._check_deadline(run_id)
        return self._stop_worker(run_id, worker_id, source=source, reason=reason)

    def _stop_worker(
        self, run_id: str, worker_id: str, *, source: TransitionSource, reason: str, notify_user: bool = True,
        defer_to_recovery: bool = True,
    ) -> dict:
        """`notify_user=False` leaves the user's notice about a moot or deferred stop to the
        caller (the turn cap words its own, fix N3).

        While retry_close's recovery holds the worker's close reservation (`_recovering`, #038
        O4b fix step F S6) the stop is deferred to it, as to a close: persisted and remembered,
        `{"deferred": "closing"}`, and applied once the recovery is done. The recovery's own
        stops (decision 7) pass `defer_to_recovery=False`."""
        key = (run_id, worker_id)
        for _ in range(_CAS_ATTEMPTS):
            try:
                worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
            except ledger.LedgerError as e:
                return {"refused": str(e)}
            state = worker.state
            if state in TERMINAL_WORKER_STATES:
                return {"already": state.value}
            if defer_to_recovery and state in (WorkerState.CLOSING, WorkerState.WORKING, WorkerState.INTERRUPTED):
                with self._lock:
                    recovering = key in self._recovering
                if recovering:
                    result = self._defer_stop(run_id, worker_id, source=source, reason=reason, notify_user=notify_user)
                    if result is not None:
                        return result
                    continue  # the recovery ended meanwhile: apply the stop to the state it left
            if state == WorkerState.FINISHING:
                if notify_user:
                    self._notify(
                        run_id,
                        f"A stop of {worker_id} ({source.value}) is moot: its work was merged and it is finishing.",
                    )
                return {"moot": "merged; finishing"}
            if state == WorkerState.CLOSING:
                result = self._defer_stop(run_id, worker_id, source=source, reason=reason, notify_user=notify_user)
                if result is not None:
                    return result
                continue  # the close ended meanwhile: apply the stop to the state it left

            allowed = WORKER_TRANSITIONS.get((state, WorkerState.STOPPED), frozenset())
            if source not in allowed:
                return {"refused": f"a {source.value} stop can't stop a {state.value} worker"}
            cancelled = self._set_tasks_in(run_id, worker, TaskStatus.IN_PROGRESS)
            outcome = f"stopped ({source.value})" + (f": {reason}" if reason else "")
            ops = [{"kind": "worker", "ids": [worker_id], "expect": state, "to": WorkerState.STOPPED}]
            if cancelled:
                ops.append({
                    "kind": "task", "ids": cancelled, "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.CANCELLED,
                    "fields": {"outcome": outcome, "closed_at": _now_iso()},
                })
            try:
                ledger.transaction(
                    run_id, ops, source=source, runs_root=self.runs_root,
                    events=[{"category": "status", "text": f"{worker_id} {outcome}", "worker_id": worker_id}],
                )
            except ledger.IllegalTransition:
                continue  # lost a race (it started, closed, or exited): read again
            except ledger.LedgerError as e:
                return {"refused": str(e)}
            self._after_stopped(run_id, worker_id, was=state, source=source, reason=reason, cancelled=cancelled)
            return {"stopped": worker_id, "cancelled": cancelled}
        return {"refused": f"{worker_id}'s state kept changing; try again"}

    def _defer_stop(
        self, run_id: str, worker_id: str, *, source: TransitionSource, reason: str, notify_user: bool = True
    ) -> dict | None:
        """A stop that arrives during a close (plan §2): `stop_requested` persisted, the source
        remembered for the close's continuation (`_end_close`); `{"deferred": "closing"}`.
        Returns None when the close turned out to have ended already (the caller applies the stop
        to the state it left). A worker left CLOSING with no close in flight (one that couldn't be
        recorded, or one from before a restart) can't change status: its port is stopped (no
        status change, no disposal), `stop_requested` stays for O4b's resume, and the result is
        `{"deferred": "resume"}` (fix S2)."""
        key = (run_id, worker_id)
        try:
            ledger.request_stop(run_id, worker_id, source=source, reason=reason, runs_root=self.runs_root)
        except ledger.LedgerError:
            return None  # it became terminal meanwhile; the caller reads it again
        with self._lock:
            self._stop_sources[key] = (source, reason)
            in_flight = key in self._closing
        if not in_flight:
            # No close of ours is in flight. Either one just ended (the worker has left CLOSING,
            # and its continuation has already looked for deferred stops), or none is running for
            # it (a close that couldn't be recorded, or a CLOSING record from before a restart,
            # which O4b's resume settles from the persisted stop_requested).
            try:
                still_closing = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state == WorkerState.CLOSING
            except ledger.LedgerError:
                still_closing = False
            if not still_closing:
                with self._lock:
                    self._stop_sources.pop(key, None)
                return None
            self._stop_left_for_resume(run_id, worker_id, source, notify_user=notify_user)
            return {"deferred": "resume"}
        if notify_user:
            self._notify(
                run_id,
                f"A stop of {worker_id} ({source.value}) waits for its close to finish; "
                "it is applied after the close outcome.",
            )
        return {"deferred": "closing"}

    def _stop_left_for_resume(
        self, run_id: str, worker_id: str, source: TransitionSource, *, notify_user: bool = True
    ) -> None:
        """A stop of a worker stuck CLOSING (no close in flight: the close couldn't be recorded,
        or it predates this process). No status can change, but the stop isn't dropped: the port
        is stopped so the worker spends no more turns (no status change, no disposal -- the claim
        stays for resume), `stop_requested` stays persisted for O4b's resume, and it is recorded."""
        with self._lock:
            live = self._live.get((run_id, worker_id))
        if live is not None:
            self._release(live, dispose=False)
        self._event(
            run_id, "status",
            f"{worker_id}: stop ({source.value}) while CLOSING with no close in flight; its process was "
            "stopped and the stop is left for resume",
            worker_id,
        )
        if notify_user:
            self._notify(
                run_id,
                f"A stop of {worker_id} ({source.value}) can't be applied yet: its close couldn't be "
                "recorded and it is left CLOSING. Its process was stopped; the stop is left for resume.",
                urgency="attention",
            )

    def _after_stopped(
        self, run_id: str, worker_id: str, *, was: WorkerState, source: TransitionSource, reason: str,
        cancelled: list[str],
    ) -> None:
        key = (run_id, worker_id)
        with self._lock:
            live = self._live.get(key)
            self._stop_sources.pop(key, None)
        why = f"stopped ({source.value})" + (f": {reason}" if reason else "")
        self._expire_worker_approvals(run_id, worker_id, f"it was {why}")
        if live is not None:
            self._release(live, dispose=True, reason=why)
        elif was != WorkerState.STARTING:
            # No port of ours (an INTERRUPTED worker's port is already gone): its claim is still
            # on disk. A STARTING worker with no launch of ours has provisioned nothing here.
            self._schedule_disposal(run_id, worker_id, why)
        if source != TOOL:
            tasks_text = f" Its tasks {', '.join(cancelled)} were cancelled." if cancelled else ""
            # A user's stop (stop_run included) isn't news to the user once the run has ended.
            self._notice(
                run_id, f"Worker {worker_id} was {why}.{tasks_text}",
                if_ended=None if source == USER else "attention",
            )

    def _persisted_stop(self, run_id: str, worker_id: str) -> tuple[TransitionSource, str] | None:
        """The worker's persisted `stop_requested` as `(source, reason)`, or None (#038 O4b,
        decision 1). A stop recorded with no source -- a database from before schema v3, or an
        unreadable value -- is applied with source `tool`."""
        try:
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return None
        return _stop_of(worker)

    def _set_tasks_in(self, run_id: str, worker: WorkerRecord, status: TaskStatus) -> list[str]:
        """The ids of `worker`'s tasks that are in `status` now, in the set's order."""
        wanted = set(worker.task_ids)
        try:
            tasks = ledger.list_tasks(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return []
        by_id = {t.id: t for t in tasks if t.id in wanted}
        return [t for t in worker.task_ids if t in by_id and by_id[t].status == status]

    # =====================================================================================
    # Releasing a port and disposing of a claim (decision 7)
    # =====================================================================================

    def _release(self, live: _LiveWorker, *, dispose: bool, reason: str = "") -> None:
        """Retires `live`'s port: stops it (an explicit stop, so no process event follows), then
        flushes and closes its transcript and, with `dispose`, schedules the disposal of its
        claim if one was provisioned. Exactly once per `_LiveWorker`. While the launch thread is inside a step the
        request is parked and the launch thread carries it out at the end of that step."""
        with self._lock:
            if live.released:
                return
            if live.busy:
                prior = live.pending_release or {}
                live.pending_release = {
                    "dispose": dispose or prior.get("dispose", False),
                    "reason": reason or prior.get("reason", ""),
                }
                return
            live.released = True
            if self._live.get(live.key) is live:
                del self._live[live.key]
            port = live.port
            provisioned = live.provisioned
            token = live.token
        # #038 O5a: the session's token dies with its port -- only this port's own token (a newer
        # session of the same worker keeps the one it was issued).
        if token is not None:
            self.tokens.revoke(live.run_id, live.worker_id, token=token)
        # Stop, then flush and close (the finalize order): no line is written after the close,
        # and `_write_transcript` won't reopen it (fix N2).
        if port is not None:
            self._stop_port(port)
        self._clear_pid(live)
        self._close_transcript(live.key)
        if dispose and provisioned:
            self._schedule_disposal(live.run_id, live.worker_id, reason)

    def _stop_port(self, port: WorkerPort) -> None:
        try:
            port.stop()
        except Exception:  # noqa: BLE001
            log.exception("scheduler: stopping a port raised")

    def _schedule_disposal(self, run_id: str, worker_id: str, reason: str) -> None:
        if self._submit(self._dispose_claim, run_id, worker_id, reason) is None:
            self._event(run_id, "status", f"{worker_id}: claim left in place (the scheduler is shut down)", worker_id)

    def _dispose_claim(self, run_id: str, worker_id: str, reason: str = "") -> str:
        """Decision 7: a stopped or failed worker's claim is abandoned only if its branch has no
        commits beyond the base and its worktree is clean -- `ops.abandon` without `force`
        refuses both (uncommitted changes, and a branch `git branch -d` won't delete) -- and is
        otherwise kept, naming the branch in the notice. Never while a close for this worker is in
        flight: then it is parked in `_pending_disposals` and runs as that close's continuation
        (`_end_close`). Returns "removed", "kept" or "deferred"."""
        key = (run_id, worker_id)
        with self._lock:
            if key in self._closing:
                self._pending_disposals[key] = reason
                return "deferred"
            self._pending_disposals.pop(key, None)
            self._disposing.add(key)  # N5: close_in_flight covers it until it is done
        try:
            return self._dispose_claim_now(run_id, worker_id, reason)
        finally:
            with self._lock:
                self._disposing.discard(key)

    def _dispose_claim_now(self, run_id: str, worker_id: str, reason: str) -> str:
        branch = f"claim/{run_id}/{worker_id}"
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            root = self._worktree_root_for(run)
            self.ops.abandon(run_id, worker_id, repo=run.repo, worktree_root=root)
        except Exception as e:  # noqa: BLE001 -- work to keep, or it couldn't be removed
            text = (
                f"Worker {worker_id}'s claim was kept: branch {branch} and its worktree were not "
                f"removed ({e}). Nothing with commits or uncommitted work is deleted."
            )
            self._event(run_id, "status", text, worker_id)
            self._notice(run_id, text, if_ended="info")  # an ended run's user hears of it, as before
            return "kept"
        self._event(run_id, "status", f"{worker_id}: claim {branch} removed ({reason or 'disposed of'})", worker_id)
        return "removed"

    # =====================================================================================
    # Process events (WorkerEvents, via _SchedulerEvents)
    # =====================================================================================

    def _is_current(self, live: _LiveWorker) -> bool:
        with self._lock:
            return not self._shut_down and not live.released and self._live.get(live.key) is live

    def _on_started(self, live: _LiveWorker) -> None:
        """STARTING -> WORKING (source process), then the brief. If that loses to a stop, the port
        is stopped and the claim disposed of. A relaunch's worker is WORKING already: its brief
        carries the relaunch's note. Either brief carries the worker's undelivered mail."""
        if not self._is_current(live):
            return
        run_id, worker_id = live.key
        if live.relaunch:
            try:
                state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
            except ledger.LedgerError:
                return
            if state != WorkerState.WORKING:
                return  # a stop or a close moved it meanwhile; whoever did that owns the port
        else:
            try:
                ledger.transition(
                    run_id, "worker", [worker_id], expect=WorkerState.STARTING, to=WorkerState.WORKING,
                    source=PROCESS, runs_root=self.runs_root,
                )
            except ledger.LedgerError:
                try:
                    state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
                except ledger.LedgerError:
                    state = None
                if state == WorkerState.WORKING:
                    return  # a repeated on_started
                self._release(live, dispose=True, reason="a stop won the race against its start")
                return
        with self._lock:
            if live.started:
                return
            live.started = True
            port, spec, skip = live.port, live.spec, set(live.skip_mail)
        if port is None or spec is None:
            return
        self._record_pid(live, port)
        unread, new = self._unread_and_new(run_id, worker_id)
        note = spec.note
        if live.relaunch:
            # Decision 11 (#038 O4b): a new session starts blank, so it gets every mail not yet
            # read -- delivered to the previous session or not -- and, before that, the
            # orchestrator's mail the previous session had already read.
            shown = [m for m in unread if m.id not in skip]
            already_read = self._read_mail_block(run_id, worker_id)
            if already_read:
                note = (note + "\n\n" if note else "") + already_read
        else:
            shown = [m for m in new if m.id not in skip]
        if shown:
            note = (note + "\n\n" if note else "") + self._mail_notice(unread, shown, relaunch=live.relaunch)
        with self._lock:
            live.turns_submitted += 1
        if port.submit(render_brief(dataclasses.replace(spec, note=note))) is False:
            with self._lock:
                live.turns_submitted -= 1
            return
        self._mark_delivered(run_id, worker_id, new)

    def _record_pid(self, live: _LiveWorker, port: WorkerPort) -> None:
        """Decision 2 (#038 O4b): records the port's process id and its creation time on the
        worker (telemetry), so a resume after a hard crash can kill the orphan and nothing else.
        Nothing is recorded when the port doesn't know its PID or the process is already gone.
        A port released meanwhile has its PID cleared again at once."""
        try:
            pid = port.pid()
        except Exception:  # noqa: BLE001 -- a port with no PID to give
            pid = None
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return
        try:
            state, started = self.process_ops.identity(pid)
        except Exception:  # noqa: BLE001 -- recorded without a creation time: resume won't kill it
            state, started = "unknown", None
        if state == "dead":
            return
        with self._lock:
            if live.released:
                return
            live.pid = pid
        try:
            ledger.update_worker_telemetry(
                live.run_id, live.worker_id, pid=pid, pid_started=started, runs_root=self.runs_root,
            )
        except ledger.LedgerError as e:
            self._event(live.run_id, "status", f"{live.worker_id}: its process id wasn't recorded: {e}", live.worker_id)
            return
        with self._lock:
            released = live.released
            if released and live.pid == pid:
                live.pid = None
        if released:
            # A release in between has run `_clear_pid` already -- before this write, and taking
            # `live.pid` with it -- so the record is cleared here by the local `pid` (a
            # compare-and-clear: a newer port's PID stays; #038 O4b fix step F N1).
            try:
                ledger.clear_worker_pid(live.run_id, live.worker_id, pid, runs_root=self.runs_root)
            except ledger.LedgerError as e:
                log.warning("scheduler: clearing %s's process id failed: %s", live.worker_id, e)

    def _clear_pid(self, live: _LiveWorker) -> None:
        """The port is stopped: its PID leaves the worker record -- only if the record still names
        this port's PID (a newer port of the same worker may have recorded its own)."""
        with self._lock:
            pid, live.pid = live.pid, None
        if pid is None:
            return
        try:
            ledger.clear_worker_pid(live.run_id, live.worker_id, pid, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            log.warning("scheduler: clearing %s's process id failed: %s", live.worker_id, e)

    def _on_process_exit(self, live: _LiveWorker, reason: str) -> None:
        """Plan §2: WORKING -> INTERRUPTED (source process) and a notice; no restart. STARTING ->
        the failed-start path. CLOSING -> recorded, applied after the close outcome. FINISHING ->
        the finalize path (source process), or, while its close's continuation still runs,
        recorded for it."""
        if not self._is_current(live):
            return
        run_id, worker_id = live.key
        key = live.key
        with self._lock:
            live.exited = reason
        what = "timed out" if reason == "timeout" else "exited"
        for _ in range(_CAS_ATTEMPTS):
            try:
                state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
            except ledger.LedgerError:
                return
            if state == WorkerState.STARTING:
                self._start_failed(live, f"its process {what} before it was ready")
                return
            if state == WorkerState.WORKING:
                if self._interrupt(run_id, worker_id, f"its process {what}", live=live):
                    return
                continue  # lost a race (a stop, or a close's step 4): read again
            if state in (WorkerState.CLOSING, WorkerState.FINISHING):
                with self._lock:
                    ours = key in self._closing or key in self._outcome_pending
                    if ours:
                        self._deferred_exits[key] = reason
                if ours:
                    self._event(run_id, "status", f"{worker_id}: process {what} during its close; applied after the outcome", worker_id)
                    return
                if state == WorkerState.FINISHING:
                    self._event(run_id, "status", f"{worker_id}: process {what} while finishing", worker_id)
                    self._schedule_finalize(run_id, worker_id, PROCESS)
                    return
                # CLOSING with no close of ours in flight: either one just ended (read again and
                # apply the exit to the state it left) or it predates this process (O4b's resume
                # settles it; the port is gone either way).
                try:
                    again = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
                except ledger.LedgerError:
                    return
                if again == WorkerState.CLOSING:
                    with self._lock:
                        self._deferred_exits[key] = reason  # for O4b's resume, as _defer_stop keeps its source
                    self._release(live, dispose=False)
                    self._event(run_id, "status", f"{worker_id}: process {what} while CLOSING with no close in flight; left for resume", worker_id)
                    return
                continue
            return  # INTERRUPTED or terminal: nothing left to change

    def _interrupt(self, run_id: str, worker_id: str, why: str, *, live: _LiveWorker | None = None) -> bool:
        """WORKING -> INTERRUPTED (source process): the port is released (the worktree stays, for a
        re-brief) and the orchestrator gets a notice. Returns False if the worker wasn't WORKING
        (the compare-and-set lost); True once it is handled (recorded, or the failure logged)."""
        try:
            ledger.transition(
                run_id, "worker", [worker_id], expect=WorkerState.WORKING, to=WorkerState.INTERRUPTED,
                source=PROCESS, runs_root=self.runs_root,
            )
        except ledger.IllegalTransition:
            return False
        except ledger.LedgerError as e:
            self._event(run_id, "error", f"{worker_id}: its interruption couldn't be recorded: {e}", worker_id)
            return True
        self._expire_worker_approvals(run_id, worker_id, f"it was interrupted: {why}")
        if live is None:
            with self._lock:
                live = self._live.get((run_id, worker_id))
        if live is not None:
            self._release(live, dispose=False)  # the process is gone; the worktree stays
        self._notice(
            run_id,
            f"Worker {worker_id} was interrupted: {why}. It was not restarted; re-brief it or stop it.",
        )
        return True

    def _on_model_turn(self, live: _LiveWorker) -> None:
        """Plan Q12: each model turn counts on the worker record (so it carries over re-briefs),
        then the caps are checked."""
        if not self._is_current(live):
            return
        worker = self._bump(live, "turns", 1)
        if worker is not None:
            self._check_caps(live, worker)

    def _on_tool_call(self, live: _LiveWorker, name: str) -> None:
        """The caps are checked at each tool call too (plan Q12)."""
        if not self._is_current(live):
            return
        try:
            worker = ledger.get_worker(live.run_id, live.worker_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return
        self._check_caps(live, worker)

    def _on_usage(self, live: _LiveWorker, tokens: int) -> None:
        """Decision 10: reported usage accumulates on the record; a set `worker_max_tokens` is a
        cap like the turn cap."""
        if not self._is_current(live):
            return
        try:
            tokens = int(tokens)
        except (TypeError, ValueError):
            return
        if tokens <= 0:
            return
        worker = self._bump(live, "tokens", tokens)
        if worker is not None:
            self._check_caps(live, worker)

    def _on_turn_ended(self, live: _LiveWorker, text: str | None, error: str | None) -> None:
        if not self._is_current(live):
            return
        with self._lock:
            # Never more ends than submits: a stray report can't bank an end for a later turn.
            live.turns_ended = min(live.turns_ended + 1, live.turns_submitted)
            ended = live.turns_ended
        self._check_deadline(live.run_id)
        self._after_turn_ended(live, ended)

    def _after_turn_ended(self, live: _LiveWorker, ended: int) -> None:
        """`ended` is this turn end's sequence number. A FINISHING worker is finalized (source
        tool) at the end of the turn that carried its close's outcome -- its `outcome_turn`, not
        an earlier turn whose end arrived late (fix S1); otherwise the mail that waited for the
        turn to end is delivered as the next turn (for a FINISHING worker that is the outcome;
        `deliver` finalizes one with nothing left to deliver).

        The outcome turn has ended when this is its end by sequence number, or when the port is
        already idle at this turn end: the outcome turn was queued in the port before this end
        was reported, so an idle port has run it too (its own end is then a no-op: finalize runs
        once). A turn end with the port still busy and too early a sequence number is a late end
        of an earlier turn; the outcome turn is still running."""
        run_id, worker_id = live.key
        try:
            state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
        except ledger.LedgerError:
            return
        if state == WorkerState.FINISHING:
            with self._lock:
                outcome_sent = live.finalize_after_turn and live.outcome_turn is not None
                carried = outcome_sent and ended >= live.outcome_turn
                port = live.port
            if outcome_sent and not carried and port is not None:
                try:
                    carried = not port.is_busy()
                except Exception:  # noqa: BLE001 -- unknown: wait for the outcome turn's own end
                    carried = False
            if carried:
                self._schedule_finalize(run_id, worker_id, TOOL)
                return
        self.deliver(run_id, worker_id)

    def _on_stream_line(self, live: _LiveWorker, raw: str) -> None:
        with self._lock:
            if self._shut_down or live.released:
                return
        self._write_transcript(live.key, raw)

    def _bump(self, live: _LiveWorker, field_name: str, by: int) -> WorkerRecord | None:
        """Adds to a telemetry counter atomically (a field op whose value is computed from the
        record inside the write transaction); None if the worker is terminal or gone."""
        try:
            [worker] = ledger.transaction(
                live.run_id,
                [{"kind": "worker", "ids": [live.worker_id],
                  "fields": {field_name: lambda r: int(getattr(r, field_name) or 0) + by}}],
                source=PROCESS, runs_root=self.runs_root,
            )
        except ledger.LedgerError:
            return None
        return worker

    # =====================================================================================
    # finish and retry_close: the close (plan §4 C), on the executor
    # =====================================================================================

    def finish(self, run_id: str, worker_id: str, *, require_approval: bool = False) -> dict:
        """The `finish_task` continuation. Refused unless the worker is WORKING, has no
        `stop_requested` (decision 4) and has no close in flight (then `{"already": "closing"}`).
        Otherwise returns `{"closing": worker_id}` at once and runs `ops.close(...)` on the
        executor with the run's repo, the app config's verify command and `runs_root`; the
        outcome arrives as the worker's next turn (`_after_close`).

        `require_approval=True` (#038 O5a, decision 11: the worker's `finish_task` tool) also
        refuses a worker whose result the orchestrator hasn't approved (`approve_result`)."""
        return self._begin_close(
            run_id, worker_id, retry=False, allow_protected=False, require_approval=require_approval,
        )

    def retry_close(
        self, run_id: str, worker_id: str, *, allow_protected: bool = False, approved_tip: str | None = None,
    ) -> dict:
        """The orchestrator's re-drive after `awaiting_user`/`awaiting_lock` (or any outcome that
        left the worker WORKING): `ops.retry_close(...)`, with the same refusals and returns as
        `finish`. `allow_protected=True` is how the user's approval re-drives a protected close
        (O5a decides who may pass it); `approved_tip` (#038 O7 review, B1) binds it to the claim
        tip the user approved: a branch that moved since waits for the user again.

        On a CLOSING worker with no close in flight (a close that couldn't be recorded, or one
        from before a restart; #038 O4b decision 13) it returns `{"recovering": worker_id}` at
        once and settles the close from the ledger on the executor, as resume does -- merged or no
        changes -> finalized; otherwise the tasks back to IN_PROGRESS and the worker INTERRUPTED,
        then re-briefed, stopped or left as resume would; git that can't tell leaves it CLOSING --
        holding the close reservation meanwhile. What it did arrives as a notice to the
        orchestrator (`_recover_job`)."""
        return self._begin_close(
            run_id, worker_id, retry=True, allow_protected=allow_protected, approved_tip=approved_tip,
        )

    def _begin_close(
        self, run_id: str, worker_id: str, *, retry: bool, allow_protected: bool, require_approval: bool = False,
        approved_tip: str | None = None,
    ) -> dict:
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        self._check_deadline(run_id)
        key = (run_id, worker_id)
        with self._lock:
            if key in self._closing or key in self._outcome_pending:
                return {"already": "closing"}
            self._closing.add(key)  # reserved first, so two calls can't both start a close
        refusal = None
        run = None
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            refusal = str(e)
        else:
            if retry and worker.state == WorkerState.CLOSING:
                # #038 O4b (decision 13): a CLOSING worker with no close in flight (a close that
                # couldn't be recorded, or one from before a restart) -- we hold the reservation,
                # so none is. retry_close settles it from the ledger as resume would: it never
                # merges, so it isn't refused for a stop requested (decision 7 applies it). It
                # reads git, so it runs on the executor like a close (triage C), keeping the
                # reservation until it is done.
                if self._submit(self._recover_job, run_id, worker_id) is not None:
                    return {"recovering": worker_id}
                refusal = "the scheduler is shut down"
            elif worker.state != WorkerState.WORKING:
                refusal = f"{worker_id} is {worker.state.value}, not working; only a working worker can be closed"
            elif worker.stop_requested:
                refusal = f"{worker_id} has a stop requested; it can't be closed"
            elif require_approval and worker.result_approved_at is None:
                refusal = APPROVAL_REQUIRED
            elif not run.repo:
                refusal = f"run {run_id} has no repo recorded, so nothing can be merged (#056)"
        if refusal is None:
            what = "retry_close" if retry else "finish"
            self._event(run_id, "status", f"{worker_id}: {what}: the close started", worker_id)
            if self._submit(
                self._close_job, run_id, worker_id, retry, allow_protected, run.repo, approved_tip,
            ) is not None:
                return {"closing": worker_id}
            refusal = "the scheduler is shut down"
        self._end_close(run_id, worker_id, None, None, ran=False)
        return {"refused": refusal}

    def _close_job(
        self, run_id: str, worker_id: str, retry: bool, allow_protected: bool, repo: str,
        approved_tip: str | None = None,
    ) -> None:
        """Background: the close itself (git; no scheduler lock held), then its continuation."""
        if self._is_shut_down():
            # Queued before shutdown(), run after it: the close never began (fix N1).
            self._event(run_id, "status", f"{worker_id}: the close didn't begin (the scheduler is shut down)", worker_id)
            self._end_close(run_id, worker_id, None, None, ran=False)
            return
        fn = self.ops.retry_close if retry else self.ops.close
        # B1: the approved tip goes only where one was approved (the user's re-drive).
        bound = {"approved_tip": approved_tip} if approved_tip is not None else {}
        result = error = None
        command, refusal = self._verify_command_for_close(repo)
        if refusal is not None:
            result = worktree.CloseResult("awaiting_user", message=refusal)
        else:
            try:
                result = fn(
                    run_id, worker_id, repo=repo, runs_root=self.runs_root,
                    verify_command=command, allow_protected=allow_protected, **bound,
                )
                if not isinstance(result, worktree.CloseResult):
                    raise TypeError(f"the close returned {result!r}, not a CloseResult")
            except Exception as e:  # noqa: BLE001 -- CloseRecordFailed, or anything unexpected
                if self._is_shut_down():
                    # Live check: a close that shutdown stopped waiting for can fail as the interpreter
                    # exits ("can't create new thread"). It is left for resume (an event says so), so
                    # one line, not a traceback in the user's terminal.
                    log.warning("scheduler: the close of %s ended after shutdown (%s: %s); left for resume",
                                worker_id, type(e).__name__, e)
                    # Live-check review (N10): the traceback still reaches a debug log.
                    log.debug("scheduler: the close of %s after shutdown raised", worker_id, exc_info=True)
                else:
                    log.exception("scheduler: the close of %s raised", worker_id)
                result, error = None, e
        if result is not None:
            summary = (result.message or "").strip().splitlines()[:1]
            self._event(
                run_id, "status",
                f"{worker_id}: close outcome {result.outcome}" + (f": {summary[0][:300]}" if summary else ""),
                worker_id,
            )
        self._end_close(run_id, worker_id, result, error, ran=True)

    def _end_close(self, run_id: str, worker_id: str, result, error, *, ran: bool) -> None:
        """The close is over (or was refused before it began): out of `_closing` -- with the
        stop, exit and disposal deferred meanwhile taken in the same locked section, so nothing
        deferred just as it ends is lost -- then the continuation: the outcome's messages, the
        deferred stop or exit, the parked disposal. An exit that arrives while the continuation
        runs is picked up at its end."""
        key = (run_id, worker_id)
        missing = object()
        with self._lock:
            self._closing.discard(key)
            self._outcome_pending.add(key)
            stop = self._stop_sources.pop(key, None)
            exited = self._deferred_exits.pop(key, None)
            disposal = self._pending_disposals.pop(key, missing)
            self._changed.notify_all()
        if stop is None and ran:
            # The in-memory source is a cache of the persisted stop (#038 O4b): a stop requested
            # during this close that the cache doesn't hold is still applied, with its own source.
            # (A close that never ran leaves a persisted stop alone: `finish` refuses a worker
            # with one, and that refusal changes nothing.)
            #
            # Such a stop is one whose `_defer_stop` persisted it but reached its locked section
            # after this close left `_closing`: that caller then sees no close in flight and
            # applies the stop itself (`_stop_worker` reads the state again). Both paths may act,
            # so this one sends a notice only when its own compare-and-set made the transition
            # (the stop's, inside `_stop_worker`); the "moot" and "left for resume" notices are
            # the caller's (`_apply_deferred(from_record=True)`, told by the stop's type,
            # `_StopFromRecord`), so the race never sends two.
            persisted = self._persisted_stop(run_id, worker_id)
            stop = _StopFromRecord(persisted) if persisted is not None else None
        deliver_now = False
        try:
            if ran:
                deliver_now = self._after_close(run_id, worker_id, result, error, stop, exited)
            elif not self._is_shut_down():
                self._apply_deferred(run_id, worker_id, stop, exited)
            if disposal is not missing:
                self._schedule_disposal(run_id, worker_id, disposal)
        finally:
            with self._lock:
                self._outcome_pending.discard(key)
                late = self._deferred_exits.pop(key, None)
                self._changed.notify_all()  # shutdown() waits for continuations too
        if self._is_shut_down():
            return
        if late is not None:
            self._apply_deferred(run_id, worker_id, None, late)
        elif deliver_now:
            self.deliver(run_id, worker_id)

    def _apply_deferred(
        self, run_id: str, worker_id: str, stop: tuple[TransitionSource, str] | None, exited: str | None,
        *, from_record: bool = False,
    ) -> str | None:
        """Plan §2 notes: what was deferred during the close, applied to the state it left.
        - FINISHING (merged or no changes): a stop is moot (the user is told the work was
          merged); an exit finalizes now (source process). Returns "finalized" or "moot".
        - WORKING (a merge_failed revert, or an outcome from steps 1-3): a stop is applied now with
          its recorded source (STOPPED, tasks CANCELLED; "stopped"); otherwise an exit ->
          INTERRUPTED ("interrupted"). INTERRUPTED (retry_close's recovery left it so, #038 O4b
          fix step F S6): a stop is applied the same way; an exit changes nothing.
        - Still CLOSING (the close couldn't be recorded): nothing can move. A stop stops the port
          (no status change, no disposal; `stop_requested` stays for O4b's resume, fix S2;
          "released"); an exited port is released ("exited").
        Returns None when nothing was applied (or the scheduler is shut down: no status changes).

        `from_record` (#038 O4b): the stop was read from the record, not handed over through the
        cache, so the `stop_worker` call that requested it is applying it too (see `_end_close`).
        Then only a compare-and-set of this path's own sends a notice: a stop while WORKING still
        goes through `_stop_worker` (whose notice follows its own transition only), but the moot
        notice (FINISHING) and the left-for-resume handling (CLOSING) are left to that caller."""
        if stop is None and exited is None:
            return None
        key = (run_id, worker_id)
        if self._is_shut_down():
            self._event(run_id, "status", f"{worker_id}: deferred stop/exit left for resume (the scheduler is shut down)", worker_id)
            return None
        try:
            state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
        except ledger.LedgerError:
            return None
        if state == WorkerState.FINISHING:
            if stop is not None and not from_record:
                self._notify(
                    run_id,
                    f"A stop of {worker_id} ({stop[0].value}) is moot: its work was merged before the "
                    "stop could apply, and it is finishing.",
                )
            if exited is not None:
                self._event(run_id, "status", f"{worker_id}: process {exited} during its close; finalizing", worker_id)
                self._schedule_finalize(run_id, worker_id, PROCESS)
                return "finalized"
            return "moot"
        if state in (WorkerState.WORKING, WorkerState.INTERRUPTED):
            if stop is not None:
                source, reason = stop
                self._stop_worker(run_id, worker_id, source=source, reason=reason)
                return "stopped"
            if state == WorkerState.INTERRUPTED:
                return None  # its process is gone already: nothing to apply an exit to
            what = "timed out" if exited == "timeout" else "exited"
            if self._interrupt(run_id, worker_id, f"its process {what} during its close"):
                return "interrupted"
            return None
        if state == WorkerState.CLOSING:
            if stop is not None and not from_record:
                with self._lock:
                    # Kept (with the persisted stop_requested) for O4b's resume.
                    self._stop_sources[key] = stop
                self._stop_left_for_resume(run_id, worker_id, stop[0])
            if exited is not None:
                with self._lock:
                    live = self._live.get(key)
                if live is not None:
                    self._release(live, dispose=False)
                self._event(run_id, "status", f"{worker_id}: process {exited} while CLOSING; left for resume", worker_id)
            return "released" if stop is not None else "exited"
        return None

    def _after_close(self, run_id: str, worker_id: str, result, error, stop, exited) -> bool:
        """Turns the close's outcome into messages (the O3 hand-over's list) and applies what was
        deferred. Returns True when the worker's outcome mail should be delivered now."""
        key = (run_id, worker_id)
        if self._is_shut_down():
            what = result.outcome if result is not None else f"{type(error).__name__}: {error}"
            self._event(run_id, "status", f"{worker_id}: close ended ({what}) after shutdown; left for resume", worker_id)
            return False
        try:
            state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
        except ledger.LedgerError:
            state = None
        if result is not None and result.outcome in _CLOSE_DONE and state == WorkerState.FINISHING:
            with self._lock:
                self._close_results[key] = result
        applied = self._apply_deferred(
            run_id, worker_id, stop, exited, from_record=isinstance(stop, _StopFromRecord),
        )

        if error is not None:
            merged = getattr(error, "merge_sha", None)
            what = (
                "the close couldn't be recorded" if isinstance(error, worktree.CloseRecordFailed)
                else "the close failed unexpectedly"
            )
            detail = f"{type(error).__name__}: {error}" + (f" (merge {merged} exists)" if merged else "")
            if applied not in ("stopped", "finalized"):
                self._mail(
                    run_id, worker_id, "outcome",
                    "Your close couldn't be recorded. Wait: don't change anything in your worktree "
                    "until the orchestrator tells you what happens next.",
                )
            self._notice(
                run_id,
                f"Worker {worker_id}: {what}: {detail}. Its records are left as they are for resume; "
                "don't retry it blindly. If it is left CLOSING, retry_close settles it from the "
                "ledger (it never merges).",
            )
            self._notify(run_id, f"Worker {worker_id}: {what}: {detail}", urgency="urgent")
            return applied is None

        outcome = result.outcome
        if outcome == "refused":
            self._notice(run_id, f"Worker {worker_id}'s close was refused: {result.message}")
            return False
        if outcome in _CLOSE_DONE:
            if state != WorkerState.FINISHING:
                self._notice(
                    run_id,
                    f"Worker {worker_id}'s close returned {outcome}, but the worker is "
                    f"{state.value if state else 'unreadable'}, not finishing: {result.message}",
                )
                return False
            if applied == "finalized":
                return False
            if outcome == "merged":
                body = (
                    f"Your work was merged into the base branch as {result.merge_sha}. Your tasks "
                    "are complete. End your turn now; don't change anything else in your worktree."
                )
            else:
                body = (
                    "Your branch had nothing new over the base branch, so there was nothing to "
                    "merge. Your tasks are complete. End your turn now."
                )
            self._mail(run_id, worker_id, "outcome", body)
            return True  # the orchestrator's notice comes once it is CLOSED

        # Outcomes that leave the worker WORKING (steps 1-3, merge_failed, awaiting_*).
        first = (result.message or "").strip().splitlines()[:1]
        short = first[0][:300] if first else ""
        if applied != "stopped":
            lines = [f"Your close ended as {outcome}."]
            if result.message and result.message.strip():
                lines.append(result.message.strip())
            if result.files:
                lines.append("Files: " + ", ".join(result.files))
            if outcome in _CLOSE_WAITING:
                who = "the user" if outcome == "awaiting_user" else "the merge lock"
                lines.append(
                    f"The close is waiting on {who}. Stay idle until you are told; the orchestrator "
                    "re-drives the close."
                )
            else:
                lines.append(_CLOSE_NEXT_STEP.get(outcome, "Tell the orchestrator, then do what it says."))
            self._mail(run_id, worker_id, "outcome", "\n".join(lines))
        files = f" ({len(result.files)} file{'s' if len(result.files) != 1 else ''})" if result.files else ""
        if outcome == "awaiting_user" and getattr(result, "protected", False) and applied != "stopped":
            self._file_protected_approval(run_id, worker_id, result)
        if outcome in _CLOSE_WAITING and applied != "stopped":
            who = "the user" if outcome == "awaiting_user" else "the merge lock"
            self._notice(
                run_id,
                f"Worker {worker_id}'s close is {outcome}{files}: {short}. Re-drive it with "
                "retry_close once that is resolved.",
            )
            self._notify(run_id, f"Worker {worker_id}'s close is waiting on {who}: {short}", urgency="attention")
        else:
            self._notice(run_id, f"Worker {worker_id}'s close: {outcome}{files}" + (f": {short}" if short else ""))
        return applied is None

    def _file_protected_approval(self, run_id: str, worker_id: str, result) -> str | None:
        """#038 O7 (decision 17): a close waiting on the user because its diff touches Q10's
        protected paths files a WAITING approval -- requester the worker, command "merge <branch>
        into <base>", description the protected files, one per line -- unless the approval this
        scheduler filed for the worker is still WAITING for the same tip and the same files (O7
        review N1: a ledger row this scheduler didn't file never counts). One still WAITING for
        another tip or another protected set is expired (DENIED, with an event) and a fresh one
        filed, so the card always lists what would merge (B1). The approval listeners (RunHost)
        are told its id, tip and files. A dirty or switched primary tree files none
        (`result.protected` is False). Never raises. Returns the new approval's id, or None."""
        key = (run_id, worker_id)
        tip = getattr(result, "tip_sha", None)
        files = tuple(result.files or ())
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            with self._lock:
                filed = self._filed_approvals.get(key)
            previous = ledger.get_approval(run_id, filed[0], runs_root=self.runs_root) if filed else None
        except ledger.LedgerError as e:
            self._event(run_id, "error", f"{worker_id}: the protected close's approval wasn't filed: {e}", worker_id)
            return None
        if previous is not None and previous.status == ApprovalStatus.WAITING:
            if (filed[1], filed[2]) == (tip, files):
                return None  # the card already lists exactly this close
            try:
                ledger.resolve_approval(run_id, filed[0], ApprovalStatus.DENIED, runs_root=self.runs_root)
            except ledger.LedgerError:
                pass  # the user's decision won meanwhile
            else:
                self._event(
                    run_id, "approval",
                    f"approval {filed[0]} expired: {worker_id}'s close now waits on "
                    f"{'another tip' if filed[1] != tip else 'other protected files'}; a fresh approval is filed",
                    worker_id,
                )
        with self._lock:
            if self._filed_approvals.get(key) == filed:
                self._filed_approvals.pop(key, None)
        if not self._worker_is_working(run_id, worker_id):
            return None  # stopped or interrupted meanwhile: nobody would act on the approval
        branch = worktree.branch_name(run_id, worker_id)
        try:
            approval_id = ledger.request_approval(
                run_id, f"merge {branch} into {run.base_branch}", "\n".join(result.files), worker_id,
                runs_root=self.runs_root,
            )
        except ledger.LedgerError as e:
            self._event(run_id, "error", f"{worker_id}: the protected close's approval wasn't filed: {e}", worker_id)
            return None
        self._event(run_id, "approval", f"{worker_id}: approval {approval_id} filed: its close touches protected paths", worker_id)
        with self._lock:
            self._filed_approvals[key] = (approval_id, tip, files)
            listeners = list(self._approval_listeners)
        for fn in listeners:
            try:
                fn(run_id, approval_id, worker_id, tip, list(files))
            except Exception:  # noqa: BLE001 -- a listener never breaks the close's continuation
                log.exception("scheduler: an approval listener raised for %s %s", run_id, approval_id)
        if not self._worker_is_working(run_id, worker_id):
            # It left WORKING between the check above and the filing: its own transition's
            # expiry ran before this approval existed.
            self._expire_worker_approvals(run_id, worker_id, "it left WORKING while the approval was filed")
        return approval_id

    def _worker_is_working(self, run_id: str, worker_id: str) -> bool:
        try:
            return ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state == WorkerState.WORKING
        except ledger.LedgerError:
            return False

    def _expire_worker_approvals(self, run_id: str, worker_id: str, why: str) -> list[str]:
        """#038 O7 (R2, settled by the Orchestrator): a worker that left WORKING for STOPPED or
        INTERRUPTED can't act on an approval any more, so each of its WAITING approvals (a
        protected close's) is resolved DENIED, with an event saying why; the dashboard's card then
        shows it resolved (`approval_resolved`). Never raises. Returns the expired ids."""
        with self._lock:
            self._filed_approvals.pop((run_id, worker_id), None)
        try:
            waiting = [
                a for a in ledger.list_approvals(run_id, runs_root=self.runs_root)
                if a.status == ApprovalStatus.WAITING and a.requester == worker_id
            ]
        except ledger.LedgerError:
            return []
        expired = []
        for a in waiting:
            try:
                ledger.resolve_approval(run_id, a.approval_id, ApprovalStatus.DENIED, runs_root=self.runs_root)
            except ledger.LedgerError:
                continue  # resolved meanwhile (the user's decision won)
            self._event(run_id, "approval", f"approval {a.approval_id} expired: {worker_id} left WORKING ({why})", worker_id)
            expired.append(a.approval_id)
        return expired

    def close_in_flight(self, run_id: str, worker_id: str) -> bool:
        """#038 O7 (decision 16): whether a close, its continuation, or a claim disposal (parked or
        running, O7 review N5) is in flight for the worker in this process (RunHost's discard and
        approval wait for it)."""
        key = (run_id, worker_id)
        with self._lock:
            return (
                key in self._closing or key in self._outcome_pending or key in self._recovering
                or key in self._pending_disposals or key in self._disposing
            )

    # =====================================================================================
    # Finalize: FINISHING -> CLOSED
    # =====================================================================================

    def _schedule_finalize(self, run_id: str, worker_id: str, source: TransitionSource) -> None:
        # On the executor: never stop a port from its own reader thread.
        if self._submit(self._finalize, run_id, worker_id, source) is None:
            self._event(run_id, "status", f"{worker_id}: finalize left for resume (the scheduler is shut down)", worker_id)

    def _finalize(self, run_id: str, worker_id: str, source: TransitionSource) -> None:
        """Plan §4 D: stop the port -> flush and close the transcript -> `ops.teardown(...)` with
        the real worktree root -> FINISHING -> CLOSED (source tool after the outcome turn ended,
        process after an exit) -> a notice to the orchestrator. A `cleanup_pending` or `kept`
        teardown is recorded and noticed, never an error. Once per worker."""
        key = (run_id, worker_id)
        with self._lock:
            if self._shut_down or key in self._finalized:
                return
            self._finalized.add(key)
            live = self._live.get(key)
        try:
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            with self._lock:
                self._finalized.discard(key)
            return
        if worker.state != WorkerState.FINISHING:
            with self._lock:
                self._finalized.discard(key)
            return
        with self._lock:
            result = self._close_results.pop(key, None)

        if live is not None:
            self._release(live, dispose=False)  # stops the port, flushes and closes the transcript
        else:
            self._close_transcript(key)

        teardown = None
        problem = None
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            root = self._worktree_root_for(run)
            teardown = self.ops.teardown(run_id, worker_id, repo=run.repo, runs_root=self.runs_root, worktree_root=root)
        except Exception as e:  # noqa: BLE001 -- reported, never raised: the work is merged either way
            problem = f"{type(e).__name__}: {e}"

        try:
            ledger.transition(
                run_id, "worker", [worker_id], expect=WorkerState.FINISHING, to=WorkerState.CLOSED,
                source=source, runs_root=self.runs_root,
            )
        except ledger.LedgerError as e:
            self._event(run_id, "error", f"{worker_id}: FINISHING -> CLOSED couldn't be recorded: {e}", worker_id)
            self._notice(run_id, f"Worker {worker_id} finished, but closing its record failed: {e}")
            return

        tasks = ", ".join(worker.task_ids)
        merge_sha = (result.merge_sha if result is not None else None) or getattr(teardown, "merge_sha", None)
        outcome = result.outcome if result is not None else getattr(teardown, "close_outcome", None)
        if outcome == "merged" or merge_sha:
            what = f"its tasks {tasks} were merged as {merge_sha}"
        elif outcome == "no_changes":
            what = f"its tasks {tasks} are complete; there was nothing to merge"
        else:
            what = f"its tasks {tasks} are complete"
        text = f"Worker {worker_id} is closed: {what}."
        if problem is not None:
            text += f" Its teardown failed ({problem}); its claim was left in place."
        elif teardown is not None and teardown.outcome == "cleanup_pending":
            text += f" Cleanup is pending: {teardown.message}"
        elif teardown is not None and teardown.outcome == "kept":
            text += f" Its claim was kept: {teardown.message}"
        if problem is not None or (teardown is not None and teardown.outcome != "removed"):
            self._event(run_id, "status", f"{worker_id}: teardown: {problem or teardown.outcome}", worker_id)
        self._notice(run_id, text)
        if teardown is not None and teardown.outcome == "cleanup_pending":
            self._notify(run_id, f"Worker {worker_id}'s work is merged; cleanup is pending: {teardown.message}")

    # =====================================================================================
    # Delivery: mail as a turn
    # =====================================================================================

    def deliver(self, run_id: str, recipient: str) -> dict:
        """Plan §4 D. An idle recipient with unread, undelivered mail gets one turn: a notice with
        the count and up to `unread_preview_count` previews (`from`, kind, the first
        `unread_preview_chars` of the body; a short `outcome` mail whole, and outcome mail first).
        Every undelivered mail the notice announced is then `mark_delivered`, and the newest is
        the recipient's current trigger (`current_trigger`). A busy recipient's mail waits: its
        `on_turn_ended` calls `deliver` again (the hold-until-result queue, both engines).

        Recipients: a worker with a started port of this scheduler's, WORKING or FINISHING (or
        CLOSING with no close in flight: a close that couldn't be recorded), and the run's
        attached orchestrator once its port is ready. A FINISHING worker's delivery is its
        outcome turn, at whose end it is finalized; with nothing left to deliver it is finalized
        now. One delivery per recipient at a time.

        Returns `{"delivered": n, "trigger": mail id}` when a turn was submitted, else
        `{"delivered": 0}` (nothing new) or `{"delivered": 0, "waiting": reason}`."""
        rkey = (run_id, recipient)
        with self._lock:
            if self._shut_down:
                return {"delivered": 0, "waiting": "the scheduler is shut down"}
            if rkey in self._delivering:
                self._deliver_again.add(rkey)
                return {"delivered": 0, "waiting": "a delivery to it is in progress"}
            self._delivering.add(rkey)
            self._deliver_again.discard(rkey)
        done = False
        try:
            while True:
                result = self._deliver_once(run_id, recipient)
                with self._lock:
                    again = rkey in self._deliver_again
                    self._deliver_again.discard(rkey)
                    if not again or result.get("delivered"):
                        self._delivering.discard(rkey)
                        done = True
                        return result
        finally:
            if not done:
                with self._lock:
                    self._delivering.discard(rkey)
                    self._deliver_again.discard(rkey)

    def _deliver_once(self, run_id: str, recipient: str) -> dict:
        live = None
        state = None
        if recipient == ORCHESTRATOR:
            with self._lock:
                port = self._orchestrator_ports.get(run_id)
                ready = run_id in self._orchestrator_started
            if port is None:
                return {"delivered": 0, "waiting": "no orchestrator session is attached"}
            if not ready:
                return {"delivered": 0, "waiting": "the orchestrator's session isn't ready yet"}
        else:
            key = (run_id, recipient)
            try:
                state = ledger.get_worker(run_id, recipient, runs_root=self.runs_root).state
            except ledger.LedgerError as e:
                return {"delivered": 0, "waiting": str(e)}
            with self._lock:
                live = self._live.get(key)
                in_close = key in self._closing
                port = live.port if live is not None and live.started and not live.released else None
                carrying = live is not None and live.finalize_after_turn
            if state not in (WorkerState.WORKING, WorkerState.FINISHING, WorkerState.CLOSING) or (
                state == WorkerState.CLOSING and in_close
            ):
                why = f"{recipient} is {state.value}" + ("; its close is in flight" if in_close else "")
                return {"delivered": 0, "waiting": why}
            if state == WorkerState.FINISHING and carrying:
                return {"delivered": 0, "waiting": f"{recipient} is finishing"}
            if port is None:
                if state == WorkerState.FINISHING:
                    self._finalize_if_idle(run_id, recipient, live)
                return {"delivered": 0, "waiting": f"{recipient} has no live session"}
        try:
            busy = port.is_busy()
        except Exception:  # noqa: BLE001
            busy = True
        if busy:
            return {"delivered": 0, "waiting": f"{recipient} is busy; its mail is delivered when its turn ends"}
        unread, new = self._unread_and_new(run_id, recipient)
        if not new:
            if state == WorkerState.FINISHING:
                self._finalize_if_idle(run_id, recipient, live)
            return {"delivered": 0}
        finishing = live is not None and state == WorkerState.FINISHING
        if live is not None:
            with self._lock:
                # Counted before the submit (its end can't arrive first); for a FINISHING worker
                # this turn is the outcome's, and its sequence number is what finalizes it.
                live.turns_submitted += 1
                if finishing:
                    live.finalize_after_turn = True
                    live.outcome_turn = live.turns_submitted
        try:
            ok = port.submit(self._mail_notice(unread, new))
        except Exception as e:  # noqa: BLE001
            log.warning("scheduler: delivering to %s failed: %s", recipient, e)
            ok = False
        if ok is False:
            if live is not None:
                with self._lock:
                    live.turns_submitted -= 1
                    if finishing:
                        live.finalize_after_turn = False
                        live.outcome_turn = None
            return {"delivered": 0, "waiting": f"{recipient}'s session didn't take the turn"}
        trigger = self._mark_delivered(run_id, recipient, new)
        return {"delivered": len(new), "trigger": trigger}

    def _finalize_if_idle(self, run_id: str, worker_id: str, live: _LiveWorker | None) -> None:
        """A FINISHING worker with no outcome turn to run (none left to deliver, or no live
        session) is finalized now -- unless its close's continuation hasn't delivered yet."""
        key = (run_id, worker_id)
        with self._lock:
            if key in self._closing or key in self._outcome_pending or key in self._finalized:
                return
            if live is not None and live.finalize_after_turn:
                return
        self._schedule_finalize(run_id, worker_id, TOOL)

    def unread_summary(self, run_id: str, recipient: str) -> dict:
        """`{"unread": N, "previews": [...]}` for O5a to attach to every tool result, so an agent
        mid-turn still sees new mail. Previews as in `deliver` (outcome mail first, then mail not
        yet delivered, then the rest, each in filing order): `{"id", "from", "kind", "preview",
        "truncated"}`. Reads only; delivers nothing."""
        unread, _ = self._unread_and_new(run_id, recipient)
        return {"unread": len(unread), "previews": self._previews(unread)}

    def current_trigger(self, run_id: str, agent: str) -> str | None:
        """The newest mail id delivered as `agent`'s current turn; O5a passes it to `file_mail` as
        `trigger_delivery_id`, so hops are counted from the delivery that started the turn."""
        with self._lock:
            return self._triggers.get((run_id, agent))

    def _unread_and_new(self, run_id: str, recipient: str) -> tuple[list, list]:
        try:
            unread = ledger.list_unread(run_id, recipient, runs_root=self.runs_root)
        except ledger.LedgerError:
            return [], []
        return unread, [m for m in unread if m.delivered_at is None]

    def _mark_delivered(self, run_id: str, recipient: str, mails: list) -> str | None:
        last = None
        for mail in mails:
            try:
                ledger.mark_delivered(run_id, recipient, mail.id, runs_root=self.runs_root)
                last = mail.id
            except ledger.LedgerError as e:
                self._event(run_id, "status", f"mail {mail.id} to {recipient} not marked delivered: {e}")
        if last is not None:
            with self._lock:
                self._triggers[(run_id, recipient)] = last
        return last

    def _previews(self, mails: list) -> list[dict]:
        count = max(0, int(self.config.unread_preview_count))
        chars = max(0, int(self.config.unread_preview_chars))
        ordered = sorted(mails, key=lambda m: (m.kind != "outcome", m.delivered_at is not None))
        previews = []
        for mail in ordered[:count]:
            body = mail.body or ""
            whole = (mail.kind == "outcome" and len(body) <= _OUTCOME_WHOLE_CHARS) or len(body) <= chars
            previews.append({
                "id": mail.id, "from": mail.from_, "kind": mail.kind,
                "preview": body if whole else body[:chars].rstrip() + "...",
                "truncated": not whole,
            })
        return previews

    def _mail_notice(self, unread: list, new: list, *, relaunch: bool = False) -> str:
        """The turn a delivery submits: the unread count and previews of the new mail. For a
        relaunched session (`relaunch`), `new` is every unread mail it is shown, whether or not
        the previous session was delivered it."""
        previews = self._previews(new)
        count = len(unread)
        plural = "s" if count != 1 else ""
        if relaunch:
            lines = [f"[mail] You have {count} unread message{plural} (none of it was marked read before this session):"]
        else:
            lines = [f"[mail] You have {count} unread message{plural} ({len(new)} new):"]
        lines += [f"- {p['id']} from {p['from']} ({p['kind']}): {p['preview']}" for p in previews]
        rest = len(new) - len(previews)
        if rest > 0:
            lines.append(f"- ... and {rest} more{'' if relaunch else ' new'}.")
        lines.append(
            "Read them in full with read_mail, and mark each one read with mark_mail_read once you "
            "have dealt with it."
        )
        return "\n".join(lines)

    def _read_mail_block(self, run_id: str, worker_id: str) -> str:
        """Decision 11 (#038 O4b): the orchestrator's earlier mail to `worker_id` that was
        already read, newest first, under a heading saying the previous session had read it,
        capped at `_READ_MAIL_CAP_CHARS` characters with a truncation line. "" when there is
        none. A relaunch (rebrief, urgent redirect, resume) starts a blank session, which would
        otherwise lose every earlier redirect and answer."""
        try:
            mails = ledger.list_mail(run_id, worker_id, from_=ORCHESTRATOR, read=True, runs_root=self.runs_root)
        except ledger.LedgerError:
            return ""
        if not mails:
            return ""
        return _format_read_mail(list(reversed(mails)), _READ_MAIL_CAP_CHARS)

    # =====================================================================================
    # redirect and rebrief: same worker, a fresh session
    # =====================================================================================

    def redirect(
        self, run_id: str, worker_id: str, text: str, *, urgent: bool = False,
        request_id: str | None = None, request_kind: str = "redirect", request_result=None,
    ) -> dict:
        """Mail from the orchestrator to the worker (kind `note`, hops from the orchestrator's
        current trigger), delivered as usual. `urgent=True` on a WORKING worker with a started
        port is a kill and a fresh briefing: the port is stopped (an explicit stop, not a process
        event: no INTERRUPTED), and a new port starts in the same worktree with the brief, "you
        were stopped mid-turn and redirected: <text>" and its unread mail. Same worker, no spawn
        counted, turns carried over. On any other worker the urgent part doesn't apply and the
        mail is delivered as usual. Returns `{"mailed": mail id, "delivered": bool}` or
        `{"mailed", "redirected": "restarted"}` (plus `"urgent": why not` when it didn't apply),
        or `{"refused": reason}`.

        #038 O5a (decision 11): filing the redirect's mail and clearing the worker's
        `result_approved_at` are one write (`ledger.file_redirect`), urgent or not: the
        orchestrator changed what it wants, so an earlier approval no longer holds. A refused
        mail clears nothing.

        #038 O5a fix step F (S3): with a `request_id`, that write also records the request
        (`request_result(mail)`); an id already recorded raises ledger.RequestSeen before anything
        is filed, relaunched or delivered, for the caller to replay."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        self._check_deadline(run_id)
        if not isinstance(text, str) or not text.strip():
            return {"refused": "a redirect needs text"}
        text = text.strip()
        key = (run_id, worker_id)
        try:
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if worker.state in TERMINAL_WORKER_STATES:
            return {"refused": f"{worker_id} is {worker.state.value}"}
        try:
            mail = ledger.file_redirect(
                run_id, worker_id, text,
                trigger_delivery_id=self.current_trigger(run_id, ORCHESTRATOR),
                request_id=request_id, request_kind=request_kind, request_result=request_result,
                runs_root=self.runs_root,
            )
        except ledger.RequestSeen:
            raise
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if isinstance(mail, ledger.MailRefusal):
            return {"refused": mail.reason}
        result: dict = {"mailed": mail.id}
        if urgent:
            with self._lock:
                live = self._live.get(key)
                ready = (
                    live is not None and live.started and not live.busy and not live.released
                    and live.port is not None and key not in self._closing and key not in self._outcome_pending
                )
            if ready and worker.state == WorkerState.WORKING:
                note = f"You were stopped mid-turn and redirected by the orchestrator:\n{text}"
                if self._relaunch(run_id, worker_id, note=note, old=live, skip_mail=(mail.id,)):
                    self._event(run_id, "status", f"{worker_id}: stopped mid-turn and redirected (urgent)", worker_id)
                    result["redirected"] = "restarted"
                    return result
            result["urgent"] = f"not applied: {worker_id} is {worker.state.value} with no running turn to stop"
        delivered = self.deliver(run_id, worker_id)
        result["delivered"] = bool(delivered.get("delivered"))
        return result

    def rebrief(self, run_id: str, worker_id: str, note: str = "") -> dict:
        """INTERRUPTED -> WORKING (source tool): the existing worktree is adopted (not provisioned
        again), and a new port starts there with the brief, "you were interrupted", the note and
        the unread mail. Same worker, no spawn counted, turns carried over (O4b's resume reuses
        this). Returns `{"rebriefed": worker_id, "state": "working"}` or `{"refused": reason}`."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        self._check_deadline(run_id)
        text = (
            "You were interrupted: your previous session ended before it finished. Your worktree "
            "and your commits are as you left them; check `git status` and `git log` there, then "
            "carry on."
        )
        if note and note.strip():
            text += f"\n\nFrom the orchestrator: {note.strip()}"
        return self._rebrief(run_id, worker_id, text)

    def _rebrief(self, run_id: str, worker_id: str, text: str) -> dict:
        """`rebrief`'s mechanics, with the note (`text`) the new session starts with; resume
        passes its own. A worktree that can't be adopted is refused with `"adopt_failed": True`
        and changes nothing.

        #038 O4b fix step F (S3): the new port is registered (`_live`, and `_relaunching`, which
        shutdown() waits for) **before** INTERRUPTED -> WORKING, under the lock that sees
        shutdown() begin. Once shutdown has begun the re-brief is refused with `"shut_down":
        True` and changes nothing: the worker stays INTERRUPTED with its `resume_mark`, for the
        next resume. A stop persisted while the worktree was being adopted refuses it too
        (`"stop_requested": True`), leaving the stop to whoever applies it."""
        key = (run_id, worker_id)
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if worker.state != WorkerState.INTERRUPTED:
            return {"refused": f"{worker_id} is {worker.state.value}, not interrupted"}
        try:
            path = self.ops.adopt(run_id, worker_id, repo=run.repo)
        except Exception as e:  # noqa: BLE001 -- WorktreeError: the claim or its worktree is gone
            return {"refused": f"{worker_id}'s worktree can't be adopted: {e}", "adopt_failed": True}
        try:
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)  # adopt ran git
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if worker.state != WorkerState.INTERRUPTED:
            return {"refused": f"{worker_id} is {worker.state.value}, not interrupted"}
        if worker.stop_requested:
            return {"refused": f"a stop of {worker_id} was requested meanwhile", "stop_requested": True}
        live = self._prepare_relaunch(run_id, worker_id, note=text, old=None, worktree_path=str(path))
        if live is None:
            return {"refused": f"{worker_id}'s new session couldn't be prepared"}
        with self._lock:
            if not self._accepting or self._shut_down:
                return {
                    "refused": "the scheduler is shut down; the worker is left INTERRUPTED for resume",
                    "shut_down": True,
                }
            if key in self._relaunching:
                return {"refused": f"a re-brief of {worker_id} is already starting"}
            self._relaunching.add(key)
            old = self._live.get(key)
        try:
            if old is not None:
                self._release(old, dispose=False)
            with self._lock:
                self._live[key] = live
            try:
                ledger.transition(
                    run_id, "worker", [worker_id], expect=WorkerState.INTERRUPTED, to=WorkerState.WORKING,
                    source=TOOL, runs_root=self.runs_root,
                )
            except ledger.LedgerError as e:
                # A stop (or another move) won: the port was never started. A release parked on it
                # meanwhile (a stop's, with disposal) is carried out now.
                with self._lock:
                    live.busy = False
                    pending, live.pending_release = live.pending_release, None
                self._release(live, **(pending or {"dispose": False}))
                return {"refused": str(e)}
            if not self._start_relaunch(live):
                # Only when shutdown() stopped waiting for this re-brief (its wait timed out).
                self._event(
                    run_id, "error",
                    f"{worker_id}: re-briefed, but its new session couldn't be launched (the scheduler is shut down)",
                    worker_id,
                )
                return {"refused": "the scheduler is shut down; the worker is left WORKING for resume"}
        finally:
            with self._lock:
                self._relaunching.discard(key)
                self._changed.notify_all()
        return {"rebriefed": worker_id, "state": WorkerState.WORKING.value}

    def _relaunch(
        self, run_id: str, worker_id: str, *, note: str, old: _LiveWorker | None,
        worktree_path: str | None = None, skip_mail: tuple = (),
    ) -> bool:
        """Retires `old` (an explicit stop: no process event, no status change) and launches a
        new port for the same worker in its existing worktree. False if the scheduler is shut
        down. (An urgent redirect's; a re-brief registers its port itself, `_rebrief`.)"""
        key = (run_id, worker_id)
        live = self._prepare_relaunch(
            run_id, worker_id, note=note, old=old, worktree_path=worktree_path, skip_mail=skip_mail,
        )
        if live is None:
            return False
        if old is not None:
            self._release(old, dispose=False)
        with self._lock:
            if self._shut_down:
                return False
            self._live[key] = live
        return self._start_relaunch(live)

    def _prepare_relaunch(
        self, run_id: str, worker_id: str, *, note: str, old: _LiveWorker | None,
        worktree_path: str | None = None, skip_mail: tuple = (),
    ) -> _LiveWorker | None:
        """The `_LiveWorker` of a relaunch (busy: its launch hasn't run), from `old` or the
        records. None, with an event, when they can't be read."""
        key = (run_id, worker_id)
        with self._lock:
            brief = self._briefs.get(key)
        engine = old.engine if old is not None else None
        root = old.worktree_root if old is not None else None
        path = worktree_path or (old.worktree_path if old is not None else None)
        if engine is None or root is None or path is None or brief is None:
            try:
                run = ledger.get_run(run_id, runs_root=self.runs_root)
                worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
                engine = engine or worker.engine or run.engine
                root = root or self._worktree_root_for(run)
                path = path or worker.worktree_path
            except Exception as e:  # noqa: BLE001
                self._event(run_id, "error", f"{worker_id}: its new session couldn't be prepared: {e}", worker_id)
                return None
            if brief is None:
                # `_briefs` is a cache of the record's brief (#038 O4b): after a restart it is
                # empty, and the brief the orchestrator spawned the worker with is on the record.
                brief = worker.brief or ""
                with self._lock:
                    self._briefs.setdefault(key, brief)
        return _LiveWorker(
            run_id=run_id, worker_id=worker_id, engine=engine, brief=brief, worktree_root=root,
            worktree_path=str(path) if path else None, provisioned=True, busy=True,
            relaunch=True, note=note, skip_mail=tuple(skip_mail),
        )

    def _start_relaunch(self, live: _LiveWorker) -> bool:
        """Launches a registered relaunch's port on the executor. False (the port released, no
        status change) once the scheduler is shut down."""
        with self._transcript_lock:
            self._transcripts_closed.discard(live.key)  # the new session appends to the same transcript
        if self._submit(self._launch, live) is None:
            with self._lock:
                live.busy = False
            self._release(live, dispose=False)
            return False
        return True

    # =====================================================================================
    # approve_result and chores (#038 O5a step T3, decisions 11 and 13)
    # =====================================================================================

    def approve_result(
        self, run_id: str, worker_id: str, note: str = "", *,
        request_id: str | None = None, request_kind: str = "approve_result", request_result=None,
    ) -> dict:
        """Decision 11: the orchestrator approves a WORKING worker's result. `result_approved_at`
        is set and the approval mail (from the orchestrator, kind `note`, hops from its current
        trigger) is filed in one transaction (`ledger.approve_result_checked`), then delivered: a
        turn for the worker, which writes its session log if its conventions ask for one, commits
        and calls `finish_task`. Returns `{"approved": worker_id, "mailed": mail id, "delivered":
        bool}`, `{"already": "approved", "approved_at": time}` when it was approved before (nothing
        is mailed again), or `{"refused": reason}` (not WORKING, or the mail refused by a cap:
        nothing is approved).

        #038 O5a fix step F (S3): with a `request_id`, the approval's transaction also records the
        request (`request_result(record, mail)`); an id already recorded raises
        ledger.RequestSeen, for the caller to replay."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        self._check_deadline(run_id)
        body = (
            "The orchestrator approved your result. Now write your session log if your conventions "
            "ask for one, commit everything, and call finish_task; its outcome arrives as your next turn."
        )
        if isinstance(note, str) and note.strip():
            body += f"\n\nFrom the orchestrator: {note.strip()}"
        try:
            worker, mail = ledger.approve_result_checked(
                run_id, worker_id, mail_body=body,
                trigger_delivery_id=self.current_trigger(run_id, ORCHESTRATOR),
                request_id=request_id, request_kind=request_kind, request_result=request_result,
                runs_root=self.runs_root,
            )
        except ledger.RequestSeen:
            raise
        except ledger.Refused as e:
            return {"refused": e.reason}
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if mail is None:
            return {"already": "approved", "approved_at": worker.result_approved_at}
        delivered = self.deliver(run_id, worker_id)
        return {"approved": worker_id, "mailed": mail.id, "delivered": bool(delivered.get("delivered"))}

    def open_chore(self, run_id: str, purpose: str) -> dict:
        """Decision 13: runs `ops.open_chore` (a worktree on a new `chore/<run>/c<n>` branch at the
        base branch's tip; git) on the executor and waits up to `config.open_chore_wait_sec` for
        it. Returns `{"chore_id", "path", "branch"}`; `{"pending": True}` when it takes longer --
        its result then arrives as a `system` notice to the orchestrator; or `{"refused": reason}`
        (a run that isn't active, no repo, or an open that failed within the wait)."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        if not isinstance(purpose, str) or not purpose.strip():
            return {"refused": "open_chore needs a purpose"}
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if run.legacy or run.status != RunStatus.ACTIVE:
            return {"refused": f"run {run_id} is {run.status.value}; no chore can be opened"}
        if not run.repo or not run.base_branch:
            return {"refused": f"run {run_id} has no repo or base branch recorded, so no chore can be opened"}
        try:
            root = self._worktree_root_for(run)
        except Exception as e:  # noqa: BLE001 -- the repo isn't a repository, or similar
            return {"refused": f"can't find where {run_id}'s worktrees go: {e}"}
        job = _ChoreOpen(purpose=purpose.strip(), run_id=run_id)
        with self._lock:
            if run_id in self._ending:
                return {"refused": f"run {run_id} is ending; no chore can be opened"}
            self._chore_jobs.add(job)
        # B1 (fix step F): registered first, then the run read again, so an end_run either sees
        # this job (and waits for it) or has already ended the run (and this refuses).
        refusal = self._run_not_active(run_id, "no chore can be opened")
        if refusal is not None:
            self._chore_job_done(job)
            return refusal
        if self._submit(self._open_chore_job, run_id, run.repo, run.base_branch, root, job) is None:
            self._chore_job_done(job)
            return {"refused": "the scheduler is shut down"}
        job.done.wait(float(self.config.open_chore_wait_sec))
        with job.lock:
            if job.result is not None:
                return dict(job.result)
            job.abandoned = True  # the job sends its result as a notice instead
        return {"pending": True, "note": "the chore is still opening; its id, path and branch arrive as a notice"}

    def _open_chore_job(self, run_id: str, repo: str, base_branch: str, root, job: _ChoreOpen) -> None:
        """Background: the open itself (git), then its result to the waiting `open_chore`, or --
        once that call has given up -- as a notice to the orchestrator. Exactly one of the two:
        the hand-off happens under `job.lock`."""
        try:
            if self._is_shut_down():
                result = {"refused": "the scheduler is shut down"}
            else:
                try:
                    handle = self.ops.open_chore(
                        run_id, repo=repo, base_branch=base_branch, purpose=job.purpose,
                        worktree_root=root, runs_root=self.runs_root,
                    )
                    result = {"chore_id": handle.chore_id, "path": str(handle.path), "branch": handle.branch}
                except Exception as e:  # noqa: BLE001 -- WorktreeError and kin: reported, never raised
                    log.warning("scheduler: open_chore for %s failed: %s", run_id, e)
                    result = {"refused": f"the chore couldn't be opened: {e}"}
            with job.lock:
                job.result = result
                late = job.abandoned
            if "chore_id" in result:
                # #038 O6 (decision 11): the orchestrator's folders gain the chore before its
                # result reaches it (the waiting call, or the notice below).
                self._fire_chore_listeners(run_id, result["chore_id"], "opened")
            job.done.set()
            if late:
                if "refused" in result:
                    self._notice(run_id, f"Your open_chore ({job.purpose}) failed: {result['refused']}")
                else:
                    self._notice(
                        run_id,
                        f"Chore {result['chore_id']} is open ({job.purpose}): its worktree is {result['path']}, "
                        f"on branch {result['branch']}. Commit your changes there, then call close_chore.",
                    )
        finally:
            self._chore_job_done(job)

    def close_chore(self, run_id: str, chore_id: str) -> dict:
        """Decision 13: returns `{"closing": chore_id}` at once and runs `ops.close_chore` (the
        close queue's steps, without task statuses; git) on the executor, **never** with
        `allow_protected`: a protected path waits for the user (Q10). The outcome is a `system`
        notice to the orchestrator; `awaiting_user` also sends the user a `notify` at urgency
        `attention`. A second call while one is in flight: `{"refused": "already closing"}`.
        Calling it again after an outcome is its retry.

        #038 O5a fix step F (S1): refused unless the run is ACTIVE, as `open_chore` is (a stopped
        run merges nothing more into the base branch); and refused while an `end_run` of the run
        is committing (B1). The run is read again after the close registers, so an `end_run`
        either sees the close in flight (and is refused) or has already ended the run."""
        if not self._accepting:
            return {"refused": "the scheduler is shut down"}
        try:
            worktree.chore_branch_name(run_id, chore_id)  # validates the id; no git
        except worktree.WorktreeError as e:
            return {"refused": str(e)}
        refusal = self._run_not_active(run_id, "no chore can be closed")
        if refusal is not None:
            return refusal
        key = (run_id, chore_id)
        job = object()
        with self._lock:
            if run_id in self._ending:
                return {"refused": f"run {run_id} is ending; no chore can be closed"}
            if key in self._closing_chores:
                return {"refused": "already closing"}
            self._closing_chores.add(key)
            self._chore_jobs.add(job)
        refusal = self._run_not_active(run_id, "no chore can be closed")
        repo = None
        if refusal is None:
            try:
                repo = ledger.get_run(run_id, runs_root=self.runs_root).repo
            except ledger.LedgerError as e:
                refusal = {"refused": str(e)}
        if refusal is None and not repo:
            refusal = {"refused": f"run {run_id} has no repo recorded, so nothing can be merged"}
        if refusal is not None:
            with self._lock:
                self._closing_chores.discard(key)
            self._chore_job_done(job)
            return refusal
        self._event(run_id, "status", f"chore {chore_id}: close_chore: the close started")
        if self._submit(self._close_chore_job, run_id, chore_id, repo, job) is None:
            with self._lock:
                self._closing_chores.discard(key)
            self._chore_job_done(job)
            return {"refused": "the scheduler is shut down"}
        return {"closing": chore_id}

    def _close_chore_job(self, run_id: str, chore_id: str, repo: str, job: object) -> None:
        """Background: the chore's close (git; no scheduler lock held), then its outcome as a
        notice. The chore stops counting as closing before the notice goes out, so the turn that
        notice starts may call close_chore again."""
        key = (run_id, chore_id)
        try:
            if self._is_shut_down():
                with self._lock:
                    self._closing_chores.discard(key)
                self._event(run_id, "status", f"chore {chore_id}: the close didn't begin (the scheduler is shut down)")
                return
            result = error = None
            command, refusal = self._verify_command_for_close(repo)
            if refusal is not None:
                result = worktree.CloseResult("awaiting_user", message=refusal)
            else:
                try:
                    result = self.ops.close_chore(
                        run_id, chore_id, repo=repo, runs_root=self.runs_root,
                        verify_command=command, allow_protected=False,
                    )
                    if not isinstance(result, worktree.CloseResult):
                        raise TypeError(f"close_chore returned {result!r}, not a CloseResult")
                except Exception as e:  # noqa: BLE001 -- CloseRecordFailed, or anything unexpected
                    log.exception("scheduler: the close of chore %s raised", chore_id)
                    result, error = None, e
            with self._lock:
                self._closing_chores.discard(key)
            self._chore_outcome(run_id, chore_id, result, error)
            if result is not None and result.outcome in _CLOSE_DONE:
                self._teardown_chore(run_id, chore_id, repo)
            else:
                self._fire_chore_listeners(run_id, chore_id, "closed")
        finally:
            self._chore_job_done(job)

    def _teardown_chore(self, run_id: str, chore_id: str, repo: str) -> None:
        """#038 O6 (decision 12): after a chore's close ended `merged` or `no_changes`, its
        worktree and branch go (`ops.teardown`, on the executor: this runs in the close's job).
        `kept` or `cleanup_pending` is a notice to the orchestrator; a teardown that raises is
        one too. Then the chore listeners fire ("torn_down"), whatever the teardown did, so the
        orchestrator's folders follow git."""
        try:
            try:
                run = ledger.get_run(run_id, runs_root=self.runs_root)
                root = self._worktree_root_for(run)
                result = self.ops.teardown(run_id, chore_id, repo=repo, runs_root=self.runs_root, worktree_root=root)
            except Exception as e:  # noqa: BLE001 -- reported, never raised: the work is merged either way
                log.warning("scheduler: the teardown of chore %s failed: %s", chore_id, e)
                self._notice(
                    run_id,
                    f"Chore {chore_id}'s work is on the base branch, but its teardown failed "
                    f"({type(e).__name__}: {e}); its worktree and branch were left in place.",
                )
                return
            outcome = getattr(result, "outcome", None)
            if outcome == "cleanup_pending":
                self._notice(run_id, f"Chore {chore_id}'s work is on the base branch; cleanup is pending: {result.message}")
            elif outcome == "kept":
                self._notice(run_id, f"Chore {chore_id}'s worktree and branch were kept: {result.message}")
        finally:
            self._fire_chore_listeners(run_id, chore_id, "torn_down")

    def _chore_outcome(self, run_id: str, chore_id: str, result, error) -> None:
        """A chore close's outcome as a notice to the orchestrator (which fixes the chore itself:
        the whole message, a verify failure's output tail included); `awaiting_user` also a
        `notify` to the user at urgency `attention`, and an unexpected failure an urgent one."""
        if error is not None:
            merged = getattr(error, "merge_sha", None)
            detail = f"{type(error).__name__}: {error}" + (f" (merge {merged} exists)" if merged else "")
            self._notice(
                run_id,
                f"Chore {chore_id}'s close failed unexpectedly: {detail}. Check the base branch before "
                "calling close_chore again.",
                if_ended=None,  # the urgent notify below tells the user either way
            )
            self._notify(run_id, f"Chore {chore_id}'s close failed unexpectedly: {detail}", urgency="urgent")
            return
        outcome = result.outcome
        files = f" ({', '.join(result.files)})" if result.files else ""
        message = (result.message or "").strip()
        if outcome == "merged":
            text = f"Chore {chore_id}'s close: merged into the base branch as {result.merge_sha}."
        elif outcome == "no_changes":
            text = f"Chore {chore_id}'s close: its branch had nothing new over the base branch; nothing was merged."
        elif outcome in _CLOSE_WAITING:
            who = "the user" if outcome == "awaiting_user" else "the merge lock"
            text = (
                f"Chore {chore_id}'s close is {outcome}{files}: {message}\nIt waits on {who}; call "
                "close_chore again once that is resolved."
            )
        else:
            text = (
                f"Chore {chore_id}'s close ended as {outcome}{files}: {message}\nFix it in the chore's "
                "worktree, commit, then call close_chore again."
            )
        mailed = self._notice(run_id, text)
        if outcome == "awaiting_user" and mailed is not None:
            # When the notice wasn't mailed, the user already has its whole text (fix step F, B1).
            first = message.splitlines()[:1]
            self._notify(
                run_id, f"Chore {chore_id}'s close is waiting on the user: {first[0][:300] if first else ''}",
                urgency="attention",
            )

    def _run_not_active(self, run_id: str, what: str) -> dict | None:
        """A `{"refused"}` naming the run's status when it isn't ACTIVE (or can't be read), else
        None."""
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            return {"refused": str(e)}
        if run.legacy or run.status != RunStatus.ACTIVE:
            return {"refused": f"run {run_id} is {run.status.value}; {what}"}
        return None

    def _chore_job_done(self, job) -> None:
        with self._lock:
            self._chore_jobs.discard(job)
            self._changed.notify_all()

    # =====================================================================================
    # Resume (#038 O4b, plan §4 D "resume()", brief decisions 2-13)
    # =====================================================================================

    def resume(self, *, run_ids=None, may_work_in: Callable[[str], bool] | None = None) -> dict:
        """Reconciles what a crash (or a `shutdown()` that left work mid-flight) left in the
        ledger, once, at startup, before any tool call reaches the scheduler. Mechanics only:
        every status change goes through the §2 tables with a named source; it never merges,
        never deletes work, and reads git only for a CLOSING worker's close decision, a re-brief's
        note and the primary tree's leftovers. In order:

        1. orphaned worker processes (a recorded PID still alive with the recorded creation time)
           are killed (decision 2); a PID the OS reused is cleared;
        2. each repository's primary tree: a stale `merge.lock` reclaimed, an owned `MERGE_HEAD`
           aborted, an `index.lock` reported (decision 9);
        3. each worker that isn't terminal: STARTING -> failed (5); FINISHING -> finalized (8);
           CLOSING -> the close decision (6); WORKING -> INTERRUPTED; then the rest (7): a
           persisted stop applied, a worker with only ended tasks or in an ended run stopped, the
           turn cap applied, else a re-brief in its adopted worktree (only for workers this crash
           interrupted, decision 4, and never beside a process of theirs that may still be
           running: those are left interrupted, waiting on the user);
        4. every WAITING approval expired (denied) (decision 10);
        5. the orchestrator's summary (`summary.ledger_summary`) and one `notify` per run (12).

        Resumes every non-legacy run that is ACTIVE, or has a non-terminal worker, or has a
        CLOSING task (only those among `run_ids`, if given). Returns `{"runs": {run_id:
        {"workers": {worker_id: action}, "approvals_expired": [...], "repo": {...},
        "anomalies": [...], "orchestrator_brief": str}}}` with `action` one of `rebriefed`,
        `left_interrupted`, `stopped`, `failed_start`, `finalized`, `reverted_to_interrupted`,
        `skipped_live`, `skipped_terminal` (or `error`, with the anomaly, when resume couldn't
        settle it). Idempotent: running it again, or after a crash in the middle of it, converges
        on the same ledger state; a worker this scheduler already has a port or a close in flight
        for is `skipped_live`. A `shutdown()` during it stops it before the next worker (no
        status change after shutdown; the next resume carries on). It doesn't start the
        orchestrator (O6 submits its summary)."""
        self._require_accepting()
        try:
            all_runs = ledger.list_runs(runs_root=self.runs_root)
        except ledger.LedgerError as e:
            raise SchedulerError(f"resume can't read the runs: {e}") from e
        wanted = None if run_ids is None else set(run_ids)
        candidates = [r for r in all_runs if not r.legacy and (wanted is None or r.run_id in wanted)]
        runs = [r for r in candidates if self._needs_resume(r)]
        entries: dict[str, dict] = {
            r.run_id: {"workers": {}, "approvals_expired": [], "repo": {}, "anomalies": []} for r in runs
        }
        waits: dict[str, list[str]] = {r.run_id: [] for r in runs}

        maybe_live = self._resume_orphans(candidates, entries, waits)
        self._resume_primary_trees(runs, all_runs, entries, waits)
        for run in runs:
            entry = entries[run.run_id]
            try:
                workers = ledger.list_workers(run.run_id, runs_root=self.runs_root)
            except ledger.LedgerError as e:
                self._resume_anomaly(run.run_id, entry, f"its workers couldn't be read: {e}")
                workers = []
            shut_down = False
            for w in workers:
                if self._is_shut_down():
                    shut_down = True
                    break
                try:
                    action = self._resume_worker(
                        run.run_id, w.worker_id, entry, waits[run.run_id],
                        live_orphan=(run.run_id, w.worker_id) in maybe_live,
                        may_work_in=may_work_in,
                    )
                except Exception as e:  # noqa: BLE001 -- one worker's trouble doesn't stop the rest
                    log.exception("scheduler: resuming %s raised", w.worker_id)
                    self._resume_anomaly(run.run_id, entry, f"{w.worker_id}: resume couldn't settle it: {e}", w.worker_id)
                    action = "error"
                entry["workers"][w.worker_id] = action
            shut_down = shut_down or self._is_shut_down()
            if shut_down:
                self._resume_anomaly(
                    run.run_id, entry, "the scheduler was shut down during resume; the next resume carries on",
                )
            else:
                entry["approvals_expired"] = self._expire_approvals(run.run_id)
            try:
                brief = summary.ledger_summary(
                    run.run_id, runs_root=self.runs_root, config=self.config, resume_actions=entry,
                )
            except ledger.LedgerError as e:
                brief = f"The ledger summary of run {run.run_id} couldn't be written: {e}"
            text = None if shut_down else self._resume_notify_text(run.run_id, entry, waits[run.run_id])
            if text is not None:
                self._notify(run.run_id, text, urgency="attention" if waits[run.run_id] else "info")
            entry["orchestrator_brief"] = brief
        return {"runs": entries}

    def _needs_resume(self, run: RunRecord) -> bool:
        if run.status == RunStatus.ACTIVE:
            return True
        try:
            workers = ledger.list_workers(run.run_id, runs_root=self.runs_root)
            tasks = ledger.list_tasks(run.run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return False
        return any(w.state not in TERMINAL_WORKER_STATES for w in workers) or any(
            t.status == TaskStatus.CLOSING for t in tasks
        )

    def _resume_anomaly(self, run_id: str, entry: dict | None, text: str, worker_id: str | None = None) -> None:
        if entry is not None:
            entry["anomalies"].append(text)
        self._event(run_id, "status", f"resume: {text}", worker_id)

    # ---- step 1: orphaned processes (decision 2) --------------------------------------

    def _resume_orphans(self, candidates: list[RunRecord], entries: dict, waits: dict) -> set[_Key]:
        """Every recorded worker PID of the runs considered -- terminal workers too: a crash
        between a stop's transition and its port stop leaves one -- except this scheduler's own
        ports. A live process whose creation time equals the recorded one is killed with its
        children; a dead one's PID is cleared, and so is a killed one's (answer 3), and one whose
        PID the OS has reused (a live process with another creation time: the recorded one is
        provably gone; fix step F S2). One with no recorded creation time, one that can't be
        queried and a failed kill are left recorded and reported (an anomaly the user may have to
        act on).

        Returns the `(run_id, worker_id)` of every worker whose recorded process may still be
        running (fix step F S7): resume doesn't re-brief those beside it."""
        maybe_live: set[_Key] = set()
        for run in candidates:
            if run.orchestrator_pid is not None:
                # #038 O6 (decision 12): the run's orchestrator process, exactly as a worker's.
                problem = self._kill_orchestrator_orphan(run)
                if problem is not None:
                    self._resume_anomaly(run.run_id, entries.get(run.run_id), problem)
                    if run.run_id in waits:
                        waits[run.run_id].append(problem)
            try:
                workers = ledger.list_workers(run.run_id, runs_root=self.runs_root)
            except ledger.LedgerError:
                continue
            for w in workers:
                if w.pid is None:
                    continue
                with self._lock:
                    ours = (run.run_id, w.worker_id) in self._live
                if ours:
                    continue
                problem, alive = self._kill_orphan(run.run_id, w)
                if alive:
                    maybe_live.add((run.run_id, w.worker_id))
                if problem is not None:
                    self._resume_anomaly(run.run_id, entries.get(run.run_id), problem, w.worker_id)
                    if run.run_id in waits:
                        waits[run.run_id].append(problem)
        return maybe_live

    def _kill_orphan(self, run_id: str, worker: WorkerRecord) -> tuple[str | None, bool]:
        """`(problem or None, whether the recorded process may still be running)`."""
        wid, pid, recorded = worker.worker_id, worker.pid, worker.pid_started
        try:
            state, started = self.process_ops.identity(pid)
        except Exception as e:  # noqa: BLE001
            return f"{wid}: its recorded process {pid} couldn't be queried ({e}); not killed", True
        if state == "dead":
            self._forget_pid(run_id, wid, pid)
            return None, False
        if state != "alive":
            return (
                f"{wid}: its recorded process {pid} exists but can't be queried; not killed (if it is "
                "the worker's orphaned process, end it by hand)"
            ), True
        if recorded is None:
            return f"{wid}: process {pid} is alive but no creation time was recorded for it; not killed", True
        if started is None:
            return f"{wid}: process {pid} is alive but its creation time can't be read; not killed", True
        if started != recorded:
            # Fix step F (S2): the PID was reused, so the recorded process is gone. Cleared
            # (compare-and-clear), recorded, and not a wait: nothing is the user's to end.
            self._forget_pid(run_id, wid, pid)
            self._event(
                run_id, "status",
                f"resume: {wid}'s recorded process {pid} is gone (the PID now belongs to a process "
                "started at another time); its PID was cleared and nothing was killed",
                wid,
            )
            return None, False
        try:
            self.process_ops.kill_tree(pid)
        except Exception as e:  # noqa: BLE001
            return f"{wid}: its orphaned process {pid} couldn't be killed: {e}", True
        self._forget_pid(run_id, wid, pid)
        self._event(run_id, "status", f"resume killed {wid}'s orphaned process {pid} and its children", wid)
        return None, False

    def _kill_orchestrator_orphan(self, run: RunRecord) -> str | None:
        """#038 O6 (decision 12): `_kill_orphan` for the run's recorded orchestrator process --
        killed only while alive with the recorded creation time; a dead or reused PID cleared.
        Skipped while this scheduler has an orchestrator port attached for the run. Returns the
        problem to report, or None."""
        with self._lock:
            if run.run_id in self._orchestrator_ports:
                return None
        pid, recorded = run.orchestrator_pid, run.orchestrator_pid_started
        try:
            state, started = self.process_ops.identity(pid)
        except Exception as e:  # noqa: BLE001
            return f"the orchestrator's recorded process {pid} couldn't be queried ({e}); not killed"
        if state == "dead":
            self._forget_orchestrator_pid(run.run_id, pid)
            return None
        if state != "alive":
            return (
                f"the orchestrator's recorded process {pid} exists but can't be queried; not killed (if "
                "it is the orphaned orchestrator, end it by hand)"
            )
        if recorded is None:
            return f"the orchestrator's process {pid} is alive but no creation time was recorded for it; not killed"
        if started is None:
            return f"the orchestrator's process {pid} is alive but its creation time can't be read; not killed"
        if started != recorded:
            self._forget_orchestrator_pid(run.run_id, pid)
            self._event(
                run.run_id, "status",
                f"resume: the orchestrator's recorded process {pid} is gone (the PID now belongs to a "
                "process started at another time); its PID was cleared and nothing was killed",
            )
            return None
        try:
            self.process_ops.kill_tree(pid)
        except Exception as e:  # noqa: BLE001
            return f"the orchestrator's orphaned process {pid} couldn't be killed: {e}"
        self._forget_orchestrator_pid(run.run_id, pid)
        self._event(run.run_id, "status", f"resume killed the orchestrator's orphaned process {pid} and its children")
        return None

    def _forget_pid(self, run_id: str, worker_id: str, pid: int) -> None:
        try:
            ledger.clear_worker_pid(run_id, worker_id, pid, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            log.warning("scheduler: clearing %s's process id at resume failed: %s", worker_id, e)

    # ---- step 2: the primary tree (decision 9) ----------------------------------------

    def _resume_primary_trees(self, runs: list[RunRecord], all_runs: list[RunRecord], entries: dict, waits: dict) -> None:
        """Per repository -- keyed by its git common dir (`repo_key`), so runs that recorded the
        same repository under different paths (its root, a subdirectory, a linked worktree) are
        settled once, with the owned tips and chore runs of every run on it (fix step F N2)."""
        keys: dict[str, str] = {}

        def key_of(repo) -> str:
            path = str(repo)
            if path not in keys:
                try:
                    keys[path] = str(self.ops.repo_key(path))
                except Exception:  # noqa: BLE001 -- not a repository: its own path
                    keys[path] = _repo_key(path)
            return keys[path]

        groups: dict[str, list[RunRecord]] = {}
        for run in runs:
            if run.repo:
                groups.setdefault(key_of(run.repo), []).append(run)
        for rkey, group in groups.items():
            repo = group[0].repo
            same = [r for r in all_runs if not r.legacy and r.repo and key_of(r.repo) == rkey]
            owned: set[str] = set()
            for r in same:
                try:
                    tasks = ledger.list_tasks(r.run_id, runs_root=self.runs_root)
                except ledger.LedgerError:
                    continue
                for t in tasks:
                    if t.status == TaskStatus.CLOSING and t.close_intent is not None and t.close_intent.tip_sha:
                        owned.add(t.close_intent.tip_sha)

            def on_reclaim(record: dict, group=group, repo=repo) -> None:
                for r in group:
                    self._event(
                        r.run_id, "status",
                        f"resume reclaimed a stale merge.lock in {repo}: its owner (pid {record.get('pid')}) was gone",
                    )

            try:
                found = self.ops.settle_primary_tree(
                    repo, owned_tips=sorted(owned), chore_runs=[r.run_id for r in same], on_reclaim=on_reclaim,
                    wait_sec=self.config.merge_lock_wait_sec,
                )
            except Exception as e:  # noqa: BLE001 -- git, or not a repository
                text = f"the primary-tree check of {repo} failed: {e}"
                for r in group:
                    self._resume_anomaly(r.run_id, entries[r.run_id], text)
                    waits[r.run_id].append(text)
                continue
            described, waiting = _describe_primary_tree(repo, found or {})
            for r in group:
                entries[r.run_id]["repo"] = dict(described)
                waits[r.run_id].extend(waiting)
                for key in ("merge_lock", "merge_head", "index_lock"):
                    if key in described and described[key] not in ("free", "none"):
                        self._event(r.run_id, "status", f"resume: {repo}: {key}: {described[key]}")

    # ---- step 3: each worker (decisions 4-8) ------------------------------------------

    def _resume_worker(self, run_id: str, worker_id: str, entry: dict, waits: list, *, live_orphan: bool = False, may_work_in: Callable[[str], bool] | None = None) -> str:
        key = (run_id, worker_id)
        worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        if worker.state in TERMINAL_WORKER_STATES:
            return "skipped_terminal"
        with self._lock:
            busy = key in self._live or key in self._closing or key in self._outcome_pending
        if busy:
            return "skipped_live"
        state = worker.state
        if state == WorkerState.STARTING:
            return self._resume_starting(run_id, worker, entry)
        if state == WorkerState.FINISHING:
            return self._resume_finishing(run_id, worker_id, entry)
        if state == WorkerState.CLOSING:
            return self._settle_closing(run_id, worker_id, entry, waits, recovery=False, live_orphan=live_orphan, may_work_in=may_work_in)
        if state == WorkerState.WORKING:
            try:
                ledger.transaction(
                    run_id,
                    [{
                        "kind": "worker", "ids": [worker_id], "expect": WorkerState.WORKING, "to": WorkerState.INTERRUPTED,
                        "fields": {"resume_mark": "interrupted"},  # a re-brief is owed, even if resume is cut short
                    }],
                    source=PROCESS, runs_root=self.runs_root,
                    events=[{
                        "category": "status", "worker_id": worker_id,
                        "text": f"{worker_id} was working when the app stopped; interrupted by resume, to be re-briefed",
                    }],
                )
            except ledger.LedgerError as e:
                self._resume_anomaly(run_id, entry, f"{worker_id}: its interruption couldn't be recorded: {e}", worker_id)
                return "error"
            return self._resume_interrupted(
                run_id, worker_id, entry, waits, crash=True, reverted=False, live_orphan=live_orphan, may_work_in=may_work_in,
            )
        # INTERRUPTED: by this crash (a resume that was cut short marked it) or before it.
        crash, reverted = self._resume_marked(run_id, worker_id)
        return self._resume_interrupted(
            run_id, worker_id, entry, waits, crash=crash, reverted=reverted, live_orphan=live_orphan, may_work_in=may_work_in,
        )

    def _resume_marked(self, run_id: str, worker_id: str) -> tuple[bool, bool]:
        """Whether an INTERRUPTED worker was interrupted by a resume rather than before the crash
        -- so a resume cut short after the interruption still re-briefs it next time -- and
        whether that was a close's revert (its "close did not complete" notice is then owed, and
        the re-brief says finish_task must be called again). Read from the worker's
        `resume_mark`, which resume writes in the same transaction as the interruption; a resume
        that couldn't re-brief it marks it "left", and later resumes leave it to the orchestrator
        too. Events are never read for this."""
        try:
            mark = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).resume_mark
        except ledger.LedgerError:
            return False, False
        if mark == "interrupted":
            return True, False
        if mark == "reverted":
            return True, True
        return False, False

    def _resume_starting(self, run_id: str, worker: WorkerRecord, entry: dict) -> str:
        """Decision 5: the claim disposed of (O4a decision 7), then STARTING -> FAILED and its
        tasks back to PENDING (source process, in one transaction), then a notice. The spawn stays
        counted.

        Disposal comes first (fix step F S1): a crash after it leaves the worker STARTING, and the
        next resume disposes of it again -- idempotent: with nothing left on disk its notice says
        there was nothing to clean up -- before it moves the worker. The other order would leave
        a FAILED (terminal, so skipped) worker whose claim nobody disposes of."""
        worker_id = worker.worker_id
        cleanup = ""
        if self._claim_exists(run_id, worker) is False:
            # Never provisioned (or disposed of already): no branch and no worktree, so there is
            # no claim to keep or remove (and no "claim was kept" notice for one that never existed).
            cleanup = " Nothing had been provisioned for it, so there was nothing to clean up."
            self._event(run_id, "status", f"{worker_id}: no claim branch or worktree exists; nothing to clean up", worker_id)
        else:
            self._dispose_claim(run_id, worker_id, "it was still starting when the app stopped")
        returned = self._set_tasks_in(run_id, worker, TaskStatus.IN_PROGRESS)
        ops = [{"kind": "worker", "ids": [worker_id], "expect": WorkerState.STARTING, "to": WorkerState.FAILED}]
        if returned:
            ops.append({
                "kind": "task", "ids": returned, "expect": TaskStatus.IN_PROGRESS, "to": TaskStatus.PENDING,
                "fields": {"assignee": None, "worker_id": None, "claimed_at": None},
            })
        try:
            ledger.transaction(
                run_id, ops, source=PROCESS, runs_root=self.runs_root,
                events=[{
                    "category": "error", "worker_id": worker_id,
                    "text": f"{worker_id} was still starting when the app stopped; marked failed by resume",
                }],
            )
        except ledger.LedgerError as e:
            self._resume_anomaly(run_id, entry, f"{worker_id}: its failed start couldn't be recorded: {e}", worker_id)
            return "error"
        tasks_text = f" Its tasks {', '.join(returned)} are pending again." if returned else ""
        self._notice(
            run_id,
            f"Worker {worker_id} was still starting when the app stopped: it is marked failed.{tasks_text} "
            f"Its spawn still counts against the run's budget.{cleanup}",
        )
        return "failed_start"

    def _claim_exists(self, run_id: str, worker: WorkerRecord) -> bool | None:
        """Whether a STARTING leftover got as far as a claim (decision 5, triage D): its claim
        branch exists, or its recorded worktree directory does. None when git can't tell (the
        claim is then disposed of as usual, which keeps anything it can't remove safely)."""
        if worker.worktree_path and Path(worker.worktree_path).exists():
            return True
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            if not run.repo:
                return None  # never git in the current directory
            return bool(self.ops.branch_exists(worktree.branch_name(run_id, worker.worker_id), cwd=run.repo))
        except Exception as e:  # noqa: BLE001 -- not a repository, an invalid id, git failing
            log.warning("scheduler: checking %s's claim branch failed: %s", worker.worker_id, e)
            return None

    def _resume_finishing(self, run_id: str, worker_id: str, entry: dict) -> str:
        """Decision 8: finalized without a port -- transcript closed, teardown with the real
        worktree root, FINISHING -> CLOSED (source process), a notice (`_finalize`)."""
        self._finalize(run_id, worker_id, PROCESS)
        try:
            state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
        except ledger.LedgerError as e:
            state = None
            self._resume_anomaly(run_id, entry, f"{worker_id}: its finalize couldn't be checked: {e}", worker_id)
        if state == WorkerState.CLOSED:
            return "finalized"
        self._resume_anomaly(run_id, entry, f"{worker_id}: it is {state.value if state else 'unknown'} after its finalize", worker_id)
        return "error"

    def _settle_closing(
        self, run_id: str, worker_id: str, entry: dict, waits: list, *, recovery: bool, live_orphan: bool = False,
        may_work_in: Callable[[str], bool] | None = None,
    ) -> str:
        """Decision 6, for a CLOSING worker with no close in flight, holding the close
        reservation (`_closing`) so a stop meanwhile is deferred to this call. With `recovery`
        (retry_close) the caller has reserved it already, and keeps it through decision 7 (fix
        step F S6): the caller (`_recover_closing`) drops it and applies what was deferred.

        All its CLOSING tasks carry one close intent. `is_merged` finds the recorded tip as a
        merge's second parent on the recorded base -> COMPLETE (`merged`) and FINISHING (source
        tool: this continues the close's tool call), then finalized; the tip is already in the
        recorded base SHA -> the same with `no_changes`; otherwise (a missing or split intent is
        an anomaly) -> tasks back to IN_PROGRESS and the worker to INTERRUPTED in one transaction
        (decision 3), then decision 7 with a note saying the close didn't complete. Never merges.

        Unknown merged-ness never moves state (triage B): when `is_merged` or `is_ancestor` raises,
        the worker and its tasks are left CLOSING, untouched -- a revert after a merge that really
        happened would later be recorded as `no_changes` -- and the action is `error`, with the
        anomaly and a wait on the user (`waits`; retry_close's recovery notifies the user itself).
        retry_close settles it once git answers."""
        key = (run_id, worker_id)
        if not recovery:
            with self._lock:
                if key in self._closing or key in self._outcome_pending:
                    return "skipped_live"
                self._closing.add(key)
        who = "retry_close" if recovery else "resume"
        outcome = None
        stop0 = None
        stop_c = None
        reverted = False
        unknown = None  # why git couldn't tell whether the close merged (triage B)
        try:
            with self._lock:
                # Stale entries from before (a stop or exit left for resume): the record is the
                # truth from here on (answer 2).
                self._stop_sources.pop(key, None)
                self._deferred_exits.pop(key, None)
            run = ledger.get_run(run_id, runs_root=self.runs_root)
            worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
            if worker.state != WorkerState.CLOSING:
                self._resume_anomaly(run_id, entry, f"{worker_id} is {worker.state.value}, no longer closing", worker_id)
                return "error"
            stop0 = _stop_of(worker)
            closing_ids = self._set_tasks_in(run_id, worker, TaskStatus.CLOSING)
            tasks = [ledger.get_task(run_id, t, runs_root=self.runs_root) for t in closing_ids]
            intent = _single_intent(tasks)
            if intent is None:
                self._resume_anomaly(
                    run_id, entry,
                    f"{worker_id}: its closing tasks ({', '.join(closing_ids) or 'none'}) don't carry one "
                    "recorded close intent; treated as a close that didn't merge",
                    worker_id,
                )
            merge_sha = None
            if intent is not None:
                try:
                    merge_sha = self.ops.is_merged(run.repo, intent.base_ref, intent.tip_sha)
                except Exception as e:  # noqa: BLE001 -- can't tell: nothing moves (triage B)
                    unknown = f"is_merged failed ({e})"
                if unknown is None and merge_sha:
                    outcome = "merged"
                elif unknown is None and intent.base_sha:
                    try:
                        if self.ops.is_ancestor(run.repo, intent.tip_sha, intent.base_sha):
                            outcome = "no_changes"
                    except Exception as e:  # noqa: BLE001
                        unknown = f"the no-changes check (is_ancestor) failed ({e})"
            if unknown is not None:
                pass  # left CLOSING, untouched; reported below, outside the reservation
            elif outcome is not None:
                if outcome == "merged":
                    text = f"{who} found the merge {merge_sha} of {intent.tip_sha} into {intent.base_ref}"
                else:
                    text = (
                        f"{who} found nothing to merge: {intent.tip_sha} is already in {intent.base_ref} "
                        f"at {intent.base_sha}"
                    )
                ops = [{"kind": "worker", "ids": [worker_id], "expect": WorkerState.CLOSING, "to": WorkerState.FINISHING}]
                if closing_ids:
                    ops.insert(0, {
                        "kind": "task", "ids": closing_ids, "expect": TaskStatus.CLOSING, "to": TaskStatus.COMPLETE,
                        "fields": {"outcome": outcome, "closed_at": _now_iso()},
                    })
                try:
                    ledger.transaction(
                        run_id, ops, source=TOOL, runs_root=self.runs_root,
                        events=[{"category": "status", "text": text, "worker_id": worker_id}],
                    )
                except ledger.LedgerError as e:
                    self._resume_anomaly(run_id, entry, f"{worker_id}: its {outcome} close couldn't be recorded: {e}", worker_id)
                    return "error"
                with self._lock:
                    self._close_results[key] = worktree.CloseResult(
                        outcome, merge_sha=merge_sha, tip_sha=intent.tip_sha, base_sha=intent.base_sha, message=text,
                    )
            else:
                tip = intent.tip_sha if intent is not None else None
                what = f"no merge of {tip}" if tip else "no single close intent"
                steps = []
                if closing_ids:
                    steps.append({"source": PROCESS, "ops": [{
                        "kind": "task", "ids": closing_ids, "expect": TaskStatus.CLOSING, "to": TaskStatus.IN_PROGRESS,
                    }]})
                steps.append({"source": TOOL, "ops": [
                    {"kind": "worker", "ids": [worker_id], "expect": WorkerState.CLOSING, "to": WorkerState.WORKING},
                ]})
                steps.append({"source": PROCESS, "ops": [{
                    "kind": "worker", "ids": [worker_id], "expect": WorkerState.WORKING, "to": WorkerState.INTERRUPTED,
                    "fields": {"resume_mark": "reverted"},  # its notice and a finish_task-again re-brief are owed
                }]})
                try:
                    ledger.transaction_steps(
                        run_id, steps, runs_root=self.runs_root,
                        events=[{
                            "category": "status", "worker_id": worker_id,
                            "text": f"{who}: {worker_id}'s close did not complete ({what}); its tasks are in "
                            "progress again and it is interrupted, to be re-briefed",
                        }],
                    )
                except ledger.LedgerError as e:
                    self._resume_anomaly(run_id, entry, f"{worker_id}: its close couldn't be put back: {e}", worker_id)
                    return "error"
                reverted = True
        finally:
            if not recovery:
                stop_c = self._drop_reservation(run_id, worker_id)

        if unknown is not None:
            text = (
                f"{worker_id}: {who} couldn't tell whether its close merged: {unknown}. It and its tasks "
                "are left CLOSING, untouched; retry_close settles it once git answers."
            )
            self._resume_anomaly(run_id, entry, text, worker_id)
            waits.append(f"{worker_id}'s close couldn't be checked ({unknown}); it is left CLOSING")
            if recovery:
                self._notify(
                    run_id,
                    f"Worker {worker_id}'s close couldn't be checked: {unknown}. It is left CLOSING; "
                    "retry_close settles it once git answers.",
                    urgency="attention",
                )
            if stop_c is not None:
                # A stop deferred to this call: nothing can move, so it is left for the next
                # settle (it is persisted), and the worker's session is stopped meanwhile.
                self._apply_deferred(run_id, worker_id, stop_c, None)
            return "error"

        if outcome is not None:
            stop = stop_c or stop0
            if stop is not None:
                # Stops that were ours: persisted before the reservation, or deferred to it. A stop
                # requested after it applies itself (it finds FINISHING: moot).
                self._notify(
                    run_id,
                    f"A stop of {worker_id} ({stop[0].value}) is moot: its work was merged before the "
                    "stop could apply, and it is finishing.",
                )
            return self._resume_finishing(run_id, worker_id, entry)

        with self._lock:
            live = self._live.get(key)
        if live is not None:
            self._release(live, dispose=False)  # a live session of a close left CLOSING (retry_close)
        tasks_text = f" Its tasks {', '.join(closing_ids)} are in progress again." if closing_ids else ""
        notice = (
            f"Worker {worker_id}'s close did not complete: nothing was merged ({what}).{tasks_text} "
            "It was told to call finish_task again once its work is ready."
        )
        return self._resume_interrupted(
            run_id, worker_id, entry, waits, crash=True, reverted=reverted, restarted=not recovery,
            live_orphan=live_orphan, revert_notice=notice, may_work_in=may_work_in,
        )

    def _drop_reservation(self, run_id: str, worker_id: str):
        """Leaves `_closing` (and retry_close's recovery's `_recovering`), taking in the same
        locked section what was deferred to the reservation meanwhile: the stop is returned, an
        exit is dropped (the port is released by whoever settles it), and a parked disposal is
        scheduled."""
        key = (run_id, worker_id)
        missing = object()
        with self._lock:
            self._closing.discard(key)
            self._recovering.discard(key)
            stop = self._stop_sources.pop(key, None)
            self._deferred_exits.pop(key, None)
            disposal = self._pending_disposals.pop(key, missing)
            self._changed.notify_all()
        if disposal is not missing:
            self._schedule_disposal(run_id, worker_id, disposal)
        return stop

    def _revert_notice(self, run_id: str, worker: WorkerRecord) -> str:
        """The "close did not complete" notice, from the ledger: for a worker marked "reverted"
        whose notice a crash may have lost (fix step F N3)."""
        tasks = self._set_tasks_in(run_id, worker, TaskStatus.IN_PROGRESS)
        tips = set()
        for t in tasks:
            try:
                intent = ledger.get_task(run_id, t, runs_root=self.runs_root).close_intent
            except ledger.LedgerError:
                continue
            if intent is not None and intent.tip_sha:
                tips.add(intent.tip_sha)
        what = f"no merge of {', '.join(sorted(tips))}" if tips else "no single close intent"
        tasks_text = f" Its tasks {', '.join(tasks)} are in progress again." if tasks else ""
        return (
            f"Worker {worker.worker_id}'s close did not complete: nothing was merged ({what}).{tasks_text} "
            "It was told to call finish_task again once its work is ready."
        )

    def _close_left_unfinished(self, run: RunRecord, worker: WorkerRecord) -> bool:
        """Whether the worker's re-brief must say an earlier finish_task didn't complete, read from
        the ledger (fix step F S3) rather than only from its `resume_mark`, which a crash right
        after INTERRUPTED -> WORKING clears: one of its IN_PROGRESS tasks carries a recorded close
        intent (a revert keeps it) whose tip `is_merged` doesn't find. Git that can't tell counts
        as unfinished: the ledger has the tasks in progress."""
        for tid in worker.task_ids:
            try:
                task = ledger.get_task(run.run_id, tid, runs_root=self.runs_root)
            except ledger.LedgerError:
                continue
            intent = task.close_intent
            if task.status != TaskStatus.IN_PROGRESS or intent is None or not intent.tip_sha:
                continue
            if not run.repo or not intent.base_ref:
                return True  # never git in the current directory
            try:
                if not self.ops.is_merged(run.repo, intent.base_ref, intent.tip_sha):
                    return True
            except Exception:  # noqa: BLE001 -- can't tell
                return True
        return False

    def _resume_interrupted(
        self, run_id: str, worker_id: str, entry: dict, waits: list, *, crash: bool, reverted: bool,
        restarted: bool = True, live_orphan: bool = False, revert_notice: str | None = None,
        may_work_in: Callable[[str], bool] | None = None,
    ) -> str:
        """Decision 7, for an INTERRUPTED worker: a persisted stop -> STOPPED with its source; only
        ended tasks (an anomaly) or an ended run -> STOPPED (tool); then, only for a worker this
        crash interrupted (decision 4; `crash`): the turn cap -> STOPPED (policy); a process of its
        that may still be running (`live_orphan`, fix step F S7) or a worktree that can't be
        adopted -> left INTERRUPTED with a notice and a wait on the user; else a re-brief with the
        resume note. A worker interrupted before the crash is otherwise left for the orchestrator.

        `reverted` (its close was put back, now or by a resume a crash cut short): the
        orchestrator's "close did not complete" notice is sent first (`revert_notice`, or one
        written from the ledger; fix step F N3). `restarted=False` is retry_close's recovery,
        which says so instead of "the app restarted" (N4). A re-brief that is lost re-reads the
        worker before reporting (S6); one refused because the scheduler shut down changes nothing
        (S3)."""
        worker = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        if worker.state != WorkerState.INTERRUPTED:
            if worker.state in TERMINAL_WORKER_STATES:
                return "skipped_terminal"
            return "skipped_live"
        run = ledger.get_run(run_id, runs_root=self.runs_root)
        if reverted:
            self._notice(run_id, revert_notice or self._revert_notice(run_id, worker))

        stop = _stop_of(worker)
        if stop is not None:
            source, reason = stop
            return self._resume_stop(
                run_id, worker_id, entry, source=source, restarted=restarted,
                reason=reason or ("a stop requested before the app restarted" if restarted else "a stop requested earlier"),
            )
        tasks = []
        for t in worker.task_ids:
            try:
                tasks.append(ledger.get_task(run_id, t, runs_root=self.runs_root))
            except ledger.LedgerError:
                pass
        if all(t.status in TERMINAL_TASK_STATUSES for t in tasks):
            self._resume_anomaly(run_id, entry, f"{worker_id} is interrupted but none of its tasks is open; stopped", worker_id)
            return self._resume_stop(run_id, worker_id, entry, source=TOOL, reason="all its tasks had already ended", restarted=restarted)
        if run.status != RunStatus.ACTIVE:
            return self._resume_stop(run_id, worker_id, entry, source=TOOL, reason=f"its run is {run.status.value}", restarted=restarted)
        if not crash:
            return "left_interrupted"
        when = "at resume" if restarted else "by retry_close's recovery"
        max_turns = self.config.worker_max_turns
        if max_turns and worker.turns >= max_turns:
            what = f"turn cap ({worker.turns} of {max_turns} turns)"
            action = self._resume_stop(run_id, worker_id, entry, source=POLICY, reason=f"reached its {what}", restarted=restarted)
            if action == "stopped":
                self._notify(run_id, f"Worker {worker_id} reached its {what} and was stopped {when}.", urgency="attention")
            return action

        if live_orphan:
            pid = worker.pid
            proc = f"its previous process{f' ({pid})' if pid else ''}"
            why = f"{proc} may still be running in its worktree"
            self._mark_left(run_id, worker_id, entry, why)
            self._resume_anomaly(run_id, entry, f"{worker_id}: not re-briefed: {why}; left interrupted", worker_id)
            self._notice(
                run_id,
                f"Worker {worker_id} was interrupted when the app stopped, but {why}, so it was not "
                "re-briefed beside it. It is left interrupted: once the user has ended that process, "
                "re-brief it or stop it.",
            )
            waits.append(f"{worker_id} was not re-briefed: {why}; end it, then it can be re-briefed")
            return "reverted_to_interrupted" if reverted else "left_interrupted"

        if may_work_in is not None and not may_work_in(run.repo):
            why = f"its repository {run.repo} isn't trusted any more"
            self._mark_left(run_id, worker_id, entry, why)
            self._resume_anomaly(run_id, entry, f"{worker_id}: not re-briefed: {why}; left interrupted", worker_id)
            self._notice(
                run_id,
                f"Worker {worker_id} was interrupted when the app stopped, but {why}, so it was not "
                "re-briefed. It is left interrupted: trust the repository again, or stop the worker.",
            )
            waits.append(f"{worker_id} was not re-briefed: {why}; trust the repository again, or stop the worker")
            return "reverted_to_interrupted" if reverted else "left_interrupted"

        note_reverted = reverted or self._close_left_unfinished(run, worker)
        result = self._rebrief(run_id, worker_id, _resume_note(note_reverted, restarted=restarted))
        if "rebriefed" in result:
            return "rebriefed"
        why = result.get("refused", "it couldn't be re-briefed")
        if result.get("shut_down"):
            # No status change after shutdown (S3): it stays INTERRUPTED with its mark, and the
            # next resume re-briefs it.
            self._event(run_id, "status", f"{worker_id}: not re-briefed: the scheduler shut down; left for the next resume", worker_id)
            return "reverted_to_interrupted" if reverted else "left_interrupted"
        # A lost re-brief: the worker may have moved meanwhile (S6). Report what it is.
        try:
            now = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            now = None
        if now is not None and now.state != WorkerState.INTERRUPTED:
            return self._action_of_state(now.state)
        stop = _stop_of(now) if now is not None else None
        if stop is not None:
            source, reason = stop
            return self._resume_stop(
                run_id, worker_id, entry, source=source, restarted=restarted,
                reason=reason or "a stop requested while it was being re-briefed",
            )
        self._mark_left(run_id, worker_id, entry, why)
        if restarted:
            self._notice(
                run_id,
                f"Worker {worker_id} was interrupted when the app stopped and couldn't be re-briefed: {why}. "
                "It is left interrupted: re-brief it once its worktree is back, or stop it.",
            )
            self._notify(
                run_id, f"Worker {worker_id} couldn't be resumed after the restart: {why}. Its claim is left as it is.",
                urgency="attention",
            )
        else:
            self._notice(
                run_id,
                f"Worker {worker_id}'s close was put back by retry_close's recovery, but it couldn't be "
                f"re-briefed: {why}. It is left interrupted: re-brief it once its worktree is back, or stop it.",
            )
            self._notify(
                run_id,
                f"Worker {worker_id} couldn't be re-briefed after retry_close put its close back: {why}. "
                "Its claim is left as it is.",
                urgency="attention",
            )
        waits.append(f"{worker_id} couldn't be resumed: {why}")
        return "reverted_to_interrupted" if reverted else "left_interrupted"

    def _mark_left(self, run_id: str, worker_id: str, entry: dict, why: str) -> None:
        """`resume_mark="left"`: later resumes leave the worker to the orchestrator (`_resume_marked`)."""
        try:
            ledger.transaction(
                run_id,
                [{"kind": "worker", "ids": [worker_id], "expect": WorkerState.INTERRUPTED, "fields": {"resume_mark": "left"}}],
                source=PROCESS, runs_root=self.runs_root,
                events=[{"category": "status", "worker_id": worker_id, "text": f"{worker_id} left interrupted by resume: {why}"}],
            )
        except ledger.LedgerError as e:
            self._resume_anomaly(run_id, entry, f"{worker_id}: its 'left interrupted' mark couldn't be recorded: {e}", worker_id)

    @staticmethod
    def _action_of_state(state: WorkerState) -> str:
        """What to report for a worker found in `state` where resume expected INTERRUPTED."""
        if state == WorkerState.STOPPED:
            return "stopped"
        if state in TERMINAL_WORKER_STATES:
            return "skipped_terminal"
        if state == WorkerState.INTERRUPTED:
            return "left_interrupted"
        return "skipped_live"

    def _resume_stop(
        self, run_id: str, worker_id: str, entry: dict, *, source: TransitionSource, reason: str, restarted: bool = True,
    ) -> str:
        """INTERRUPTED -> STOPPED with `source`, the tasks CANCELLED, the claim disposed of
        (`_stop_worker`) and a notice -- `_stop_worker` sends one for every source but `tool`,
        so resume sends that one itself (the orchestrator's new session doesn't remember)."""
        result = self._stop_worker(run_id, worker_id, source=source, reason=reason, defer_to_recovery=False)
        if "stopped" not in result:
            self._resume_anomaly(run_id, entry, f"{worker_id}: the stop ({source.value}: {reason}) wasn't applied: {result}", worker_id)
            return "error"
        if source == TOOL:
            cancelled = result.get("cancelled") or []
            tasks_text = f" Its tasks {', '.join(cancelled)} were cancelled." if cancelled else ""
            when = "at resume" if restarted else "by retry_close's recovery"
            self._notice(run_id, f"Worker {worker_id} was stopped {when}: {reason}.{tasks_text}")
        return "stopped"

    def _recover_job(self, run_id: str, worker_id: str) -> None:
        """Background (triage C): `retry_close`'s recovery of a CLOSING worker with no close in
        flight, on the executor like a close, holding the close reservation `_begin_close` took
        through decision 7 (so it serialises with that worker's close handling: a finish,
        retry_close or stop meanwhile sees a close in flight; fix step F S6). Its outcome -- what
        was done and any anomalies -- arrives as a notice to the orchestrator."""
        key = (run_id, worker_id)
        if self._is_shut_down():
            with self._lock:
                self._closing.discard(key)
                self._changed.notify_all()
            self._event(run_id, "status", f"{worker_id}: retry_close's recovery didn't begin (the scheduler is shut down); left for resume", worker_id)
            return
        result = self._recover_closing(run_id, worker_id)
        action = result["action"]
        if action == "error":
            what = "it couldn't be settled and is left as it was; retry_close again once the cause is fixed"
        else:
            what = summary.resume_action_text(action)
        text = f"retry_close's recovery of worker {worker_id} from the ledger: {what}."
        if result["anomalies"]:
            text += " What it found: " + " ".join(a.rstrip(".") + "." for a in result["anomalies"])
        self._notice(run_id, text)

    def _recover_closing(self, run_id: str, worker_id: str) -> dict:
        """`retry_close` on a CLOSING worker with no close in flight (decision 13): the caller
        holds the close reservation. Decision 6, then decision 7 as resume would, still holding it
        (a stop meanwhile is deferred: `_recovering`); then the reservation is dropped and a
        deferred stop applied to the state the recovery left (O4a's deferred-stop handling), and
        the worker is read again so the action reported is what it is now. Returns
        `{"recovered": worker_id, "action": action, "anomalies": [...]}` (`_recover_job` turns it
        into the orchestrator's notice)."""
        key = (run_id, worker_id)
        entry = {"anomalies": []}
        waits: list[str] = []
        with self._lock:
            self._recovering.add(key)
        self._event(run_id, "status", f"{worker_id}: retry_close on a CLOSING worker with no close in flight: settling it from the ledger", worker_id)
        try:
            action = self._settle_closing(run_id, worker_id, entry, waits, recovery=True)
        except Exception as e:  # noqa: BLE001
            log.exception("scheduler: retry_close's recovery of %s raised", worker_id)
            self._resume_anomaly(run_id, entry, f"{worker_id}: retry_close couldn't settle it: {e}", worker_id)
            action = "error"
        finally:
            stop = self._drop_reservation(run_id, worker_id)
        if stop is not None and not self._is_shut_down():
            try:
                state = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
            except ledger.LedgerError:
                state = None
            if state in (WorkerState.FINISHING, WorkerState.CLOSED):
                self._notify(
                    run_id,
                    f"A stop of {worker_id} ({stop[0].value}) is moot: its work was merged before the "
                    "stop could apply.",
                )
            elif state is not None:
                self._apply_deferred(run_id, worker_id, stop, None)
        try:
            now = ledger.get_worker(run_id, worker_id, runs_root=self.runs_root).state
        except ledger.LedgerError:
            now = None
        if now == WorkerState.STOPPED:
            action = "stopped"
        elif action in ("left_interrupted", "reverted_to_interrupted") and now is not None and now != WorkerState.INTERRUPTED:
            action = self._action_of_state(now)
        return {"recovered": worker_id, "action": action, "anomalies": entry["anomalies"]}

    # ---- steps 4 and 5: approvals, the user's notify (decisions 10, 12) ----------------

    def _expire_approvals(self, run_id: str) -> list[str]:
        """Decision 10: after a restart every requester's session is gone, so each WAITING
        approval is resolved DENIED (`scope` left as it is), with an event saying why."""
        try:
            approvals = ledger.list_approvals(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return []
        expired = []
        for a in approvals:
            if a.status != ApprovalStatus.WAITING:
                continue
            try:
                ledger.resolve_approval(run_id, a.approval_id, ApprovalStatus.DENIED, runs_root=self.runs_root)
            except ledger.LedgerError:
                continue  # resolved meanwhile
            self._event(run_id, "status", f"approval {a.approval_id} expired at resume: the requester's session ended")
            expired.append(a.approval_id)
        return expired

    def _resume_notify_text(self, run_id: str, entry: dict, waits: list) -> str | None:
        """The user's one notify for the run: what resume did, and what waits on them. None when
        it did nothing (a second resume), so running it again sends nothing new."""
        counts: dict[str, int] = {}
        for action in entry["workers"].values():
            if action not in ("skipped_live", "skipped_terminal", "left_interrupted"):
                counts[action] = counts.get(action, 0) + 1
        parts = [f"{n} {_RESUME_NOTIFY_WORDS.get(a, a)}" for a, n in counts.items()]
        if entry["approvals_expired"]:
            n = len(entry["approvals_expired"])
            parts.append(f"{n} waiting approval{'s' if n != 1 else ''} expired")
        if not parts and not waits and not entry["anomalies"]:
            return None
        text = f"Run {run_id} was resumed after the app restarted"
        text += (": " + "; ".join(parts) + ".") if parts else "."
        if waits:
            text += " Waiting on you: " + " ".join(w.rstrip(".") + "." for w in waits)
        elif entry["anomalies"]:
            text += f" {len(entry['anomalies'])} anomal{'ies' if len(entry['anomalies']) != 1 else 'y'} reported to the orchestrator."
        return text

    # =====================================================================================
    # The orchestrator's port
    # =====================================================================================

    def attach_orchestrator(self, run_id: str, port: WorkerPort, *, started: bool = False) -> WorkerEvents:
        """Registers the run's orchestrator port so `deliver(run_id, "orchestrator")` works (O6
        attaches the real session; tests a fake). Returns the `WorkerEvents` the port must
        report to: `on_started` (ready: waiting mail is delivered), `on_turn_ended` (the next
        delivery), `on_process_exit` (an urgent notify to the user; the run stays ACTIVE). Pass
        `started=True` for a port that is ready already. A later attach replaces the port. With
        none attached, orchestrator mail waits unread. Raises SchedulerError for an unknown run or
        one that isn't ACTIVE (#038 O6 fix step F, S1), or after shutdown."""
        self._require_accepting()
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            raise SchedulerError(str(e)) from e
        if run.status != RunStatus.ACTIVE:
            # #038 O6 fix step F (S1): an ended run takes no orchestrator.
            raise SchedulerError(f"run {run_id} is {run.status.value}; it takes no orchestrator")
        events = _OrchestratorEvents(self, run_id, port)
        with self._lock:
            self._orchestrator_ports[run_id] = port
            self._orchestrator_tokens[run_id] = self.tokens.current(run_id, ORCHESTRATOR)
            if started:
                self._orchestrator_started.add(run_id)
            else:
                self._orchestrator_started.discard(run_id)
        if started:
            self.deliver(run_id, ORCHESTRATOR)
        return events

    def issue_orchestrator_token(self, run_id: str) -> str:
        """#038 O5a (decision 2): a new identity token for `run_id`'s orchestrator session (O6
        writes it into that session's MCP config). Issuing revokes the previous one; the token is
        also revoked when the attached orchestrator port exits, and at shutdown. Raises
        SchedulerError for an unknown or legacy run, one that isn't ACTIVE (#038 O6 fix step F,
        S1), or after shutdown."""
        self._require_accepting()
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            raise SchedulerError(str(e)) from e
        if run.legacy:
            raise SchedulerError(f"run {run_id} is a legacy (imported) run; it has no orchestrator")
        if run.status != RunStatus.ACTIVE:
            # #038 O6 fix step F (S1): an ended run's orchestrator gets no token.
            raise SchedulerError(f"run {run_id} is {run.status.value}; it takes no orchestrator")
        try:
            return self.tokens.issue(run_id, ORCHESTRATOR, "orchestrator")
        except TokenRegistryClosed as e:
            raise SchedulerError("the scheduler is shut down") from e

    def orchestrator_queue(self, run_id: str) -> dict:
        """#038 O5a (decision 10): how ready `run_id`'s orchestrator is to take a question, for
        `ask_orchestrator`. `{"attached", "ready", "busy", "waiting"}`:

        - `attached`: an orchestrator port is attached (`attach_orchestrator`) and the scheduler
          isn't shut down;
        - `ready`: that port has started (a turn can be submitted to it);
        - `busy`: it can't take a turn now -- in a turn (`is_busy()`), or not started yet;
        - `waiting`: the orchestrator's unread mail not yet delivered (the turns queued for it).

        Reads only; delivers nothing."""
        with self._lock:
            port = None if self._shut_down else self._orchestrator_ports.get(run_id)
            ready = run_id in self._orchestrator_started
        if port is None:
            return {"attached": False, "ready": False, "busy": False, "waiting": 0}
        try:
            busy = bool(port.is_busy())
        except Exception:  # noqa: BLE001 -- a port that can't say is treated as busy
            busy = True
        _, new = self._unread_and_new(run_id, ORCHESTRATOR)
        return {"attached": True, "ready": ready, "busy": busy or not ready, "waiting": len(new)}

    def detach_orchestrator(self, run_id: str, port: WorkerPort) -> bool:
        """#038 O6 (decision 11): removes `port` as the run's orchestrator port -- when its run
        has left ACTIVE, or its host stops it -- and revokes the token that was live when it was
        attached. Its recorded PID is cleared. No user notify: this is not a crash. False (and
        nothing done) when `port` isn't the attached one. The caller stops the port itself."""
        with self._lock:
            if self._orchestrator_ports.get(run_id) is not port:
                return False
            del self._orchestrator_ports[run_id]
            self._orchestrator_started.discard(run_id)
            token = self._orchestrator_tokens.pop(run_id, None)
        self.tokens.revoke(run_id, ORCHESTRATOR, token=token)
        self._clear_orchestrator_pid(run_id)
        self._event(run_id, "status", "the orchestrator's session was detached")
        return True

    def _on_orchestrator_started(self, run_id: str, port: WorkerPort) -> None:
        with self._lock:
            if self._shut_down or self._orchestrator_ports.get(run_id) is not port:
                return
            self._orchestrator_started.add(run_id)
        self._record_orchestrator_pid(run_id, port)
        self.deliver(run_id, ORCHESTRATOR)

    def _record_orchestrator_pid(self, run_id: str, port: WorkerPort) -> None:
        """#038 O6 (decision 12): the orchestrator's process id and creation time on the run
        record, as `_record_pid` does for a worker. A port detached meanwhile has it cleared at
        once."""
        try:
            pid = port.pid()
        except Exception:  # noqa: BLE001 -- a port with no PID to give
            pid = None
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return
        try:
            state, started = self.process_ops.identity(pid)
        except Exception:  # noqa: BLE001 -- recorded without a creation time: resume won't kill it
            state, started = "unknown", None
        if state == "dead":
            return
        with self._lock:
            if self._orchestrator_ports.get(run_id) is not port:
                return
            self._orchestrator_pids[run_id] = pid
        try:
            ledger.record_orchestrator_pid(run_id, pid, started, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            self._event(run_id, "status", f"the orchestrator's process id wasn't recorded: {e}")
            return
        with self._lock:
            gone = self._orchestrator_ports.get(run_id) is not port
            if gone and self._orchestrator_pids.get(run_id) == pid:
                del self._orchestrator_pids[run_id]
        if gone:
            self._forget_orchestrator_pid(run_id, pid)

    def _clear_orchestrator_pid(self, run_id: str) -> None:
        with self._lock:
            pid = self._orchestrator_pids.pop(run_id, None)
        if pid is not None:
            self._forget_orchestrator_pid(run_id, pid)

    def _forget_orchestrator_pid(self, run_id: str, pid: int) -> None:
        try:
            ledger.clear_orchestrator_pid(run_id, pid, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            log.warning("scheduler: clearing %s's orchestrator process id failed: %s", run_id, e)

    # ---- listeners (#038 O6, decisions 11-12) -----------------------------------------

    def add_run_listener(self, fn: Callable[[str, str], None]) -> None:
        """`fn(run_id, status)` after `end_run` or `stop_run` has moved (or found) the run out of
        ACTIVE; `status` is its status value. Called on the caller's thread, after the commit."""
        with self._lock:
            self._run_listeners.append(fn)

    def add_chore_listener(self, fn: Callable[[str, str, str], None]) -> None:
        """`fn(run_id, chore_id, change)`, `change` one of "opened", "closed" (a close ended
        with the chore still open) and "torn_down" (after a merged or no-changes close's teardown).
        Called on the executor thread that did it."""
        with self._lock:
            self._chore_listeners.append(fn)

    def add_approval_listener(self, fn: Callable[..., None]) -> None:
        """#038 O7: `fn(run_id, approval_id, worker_id, tip_sha, files)` after a protected close's
        approval was filed (`_file_protected_approval`): the close's claim tip and protected files,
        which the user's approval is bound to (O7 review B1). Called on the executor thread of the
        close."""
        with self._lock:
            self._approval_listeners.append(fn)

    def set_verify_for(self, fn: Callable[[str], str | None] | None) -> None:
        """Stores a hook to look up verify command for a repository folder."""
        with self._lock:
            self._verify_for = fn

    def _verify_command_for_close(self, repo: str) -> tuple[str | None, str | None]:
        """(command, refusal) for a close: the hook's answer, the default when no hook is
        installed, or a refusal message when untrusted or reading it failed."""
        with self._lock:
            hook = self._verify_for
        if hook is None:
            return self.config.verify_command, None
        try:
            cmd = hook(repo)
        except Exception as e:
            return None, UNTRUSTED_CLOSE.format(repo=repo) + f" (its trust couldn't be read: {type(e).__name__}: {e})"
        if cmd is None:
            return None, UNTRUSTED_CLOSE.format(repo=repo)
        return cmd, None

    def _fire_run_listeners(self, run_id: str, status: str) -> None:
        with self._lock:
            listeners = list(self._run_listeners)
        for fn in listeners:
            try:
                fn(run_id, status)
            except Exception:  # noqa: BLE001 -- a listener never breaks the caller
                log.exception("scheduler: a run listener raised for %s", run_id)

    def _fire_chore_listeners(self, run_id: str, chore_id: str, change: str) -> None:
        with self._lock:
            listeners = list(self._chore_listeners)
        for fn in listeners:
            try:
                fn(run_id, chore_id, change)
            except Exception:  # noqa: BLE001 -- a listener never breaks the caller
                log.exception("scheduler: a chore listener raised for %s %s", run_id, chore_id)

    def _on_orchestrator_turn_ended(self, run_id: str, port: WorkerPort) -> None:
        with self._lock:
            if self._shut_down or self._orchestrator_ports.get(run_id) is not port:
                return
        self.deliver(run_id, ORCHESTRATOR)

    def _on_orchestrator_exit(self, run_id: str, port: WorkerPort, reason: str) -> None:
        """Plan §2 "Process death has an owner": for the orchestrator itself, the user is told
        (urgent). No restart; the run stays ACTIVE and its mail waits for a new attach."""
        with self._lock:
            if self._shut_down or self._orchestrator_ports.get(run_id) is not port:
                return
            del self._orchestrator_ports[run_id]
            self._orchestrator_started.discard(run_id)
            token = self._orchestrator_tokens.pop(run_id, None)
        # #038 O5a (decision 2): the exited session's token dies with it -- the token live when
        # the port was attached (or, if none was issued before the attach, whichever is live now).
        self.tokens.revoke(run_id, ORCHESTRATOR, token=token)
        self._clear_orchestrator_pid(run_id)
        what = "timed out" if reason == "timeout" else "exited"
        self._event(run_id, "error", f"the orchestrator's process {what}")
        self._notify(
            run_id,
            f"The orchestrator's session {what} and was not restarted. The run stays active: its "
            "workers carry on, and mail to the orchestrator waits until a new session is attached.",
            urgency="urgent",
        )

    # =====================================================================================
    # Budgets (plan Q12)
    # =====================================================================================

    def _check_caps(self, live: _LiveWorker, worker: WorkerRecord) -> None:
        reasons = []
        max_turns = self.config.worker_max_turns
        if max_turns and worker.turns >= max_turns:
            reasons.append(f"turn cap ({worker.turns} of {max_turns} turns)")
        max_tokens = self.config.worker_max_tokens
        if max_tokens is not None and worker.tokens >= max_tokens:
            reasons.append(f"token cap ({worker.tokens} of {max_tokens} tokens)")
        if not reasons:
            return
        with self._lock:
            if live.key in self._cap_hit:
                return
            self._cap_hit.add(live.key)
        # On the executor: stopping the port from the port's own reader thread is avoided.
        self._submit(self._apply_cap, live.run_id, live.worker_id, " and ".join(reasons))

    def _apply_cap(self, run_id: str, worker_id: str, what: str) -> None:
        """The cap takes the stop path with source policy: deferred while CLOSING, moot while
        FINISHING. The orchestrator gets the stop's notice; the user one `notify` that says what
        the stop actually did (fix N3). A background job: after shutdown() it changes nothing
        (fix N1)."""
        if self._is_shut_down():
            self._event(run_id, "status", f"{worker_id}: its {what} was reached; left for resume (the scheduler is shut down)", worker_id)
            return
        result = self._stop_worker(run_id, worker_id, source=POLICY, reason=f"reached its {what}", notify_user=False)
        if "stopped" in result:
            self._notify(run_id, f"Worker {worker_id} reached its {what} and was stopped.", urgency="attention")
        elif result.get("deferred") == "closing":
            self._notice(run_id, f"Worker {worker_id} reached its {what}; it is closing, so the stop waits for the outcome.")
            self._notify(
                run_id,
                f"Worker {worker_id} reached its {what} while closing; it is stopped after the close outcome.",
                urgency="attention",
            )
        elif result.get("deferred") == "resume":
            self._notice(run_id, f"Worker {worker_id} reached its {what} while left CLOSING; its process was stopped and the stop is left for resume.")
            self._notify(
                run_id,
                f"Worker {worker_id} reached its {what} while left CLOSING (its close couldn't be recorded); "
                "its process was stopped and the stop is left for resume.",
                urgency="attention",
            )
        elif "moot" in result:
            self._notify(
                run_id,
                f"Worker {worker_id} reached its {what}, but its work was already merged and it is finishing; "
                "no stop was needed.",
            )
        elif "refused" in result:
            self._notify(
                run_id, f"Worker {worker_id} reached its {what}, but stopping it was refused: {result['refused']}",
                urgency="attention",
            )
        # "already": the worker had ended by itself; nothing to tell.

    def _check_deadline(self, run_id: str) -> None:
        """Decision 9: the wall-clock limit has no timer. The first entry point or worker turn end
        that sees the deadline passed sends the notice (orchestrator and user), once per deadline.
        Running workers continue: only new spawns are refused."""
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return
        if run.status != RunStatus.ACTIVE or run.legacy:
            return
        deadline = ledger.run_deadline(run, self.config.run_wall_clock_sec)
        if deadline is None or datetime.now(timezone.utc) < deadline:
            return
        marker = (run_id, deadline.isoformat())
        with self._lock:
            if marker in self._deadline_noticed:
                return
            self._deadline_noticed.add(marker)
        text = (
            f"Run {run_id} reached its wall-clock limit ({deadline.isoformat()}): no new workers "
            "can start. Running workers continue until the user extends or stops the run."
        )
        self._notice(run_id, text)
        self._notify(run_id, text, urgency="attention")

    # =====================================================================================
    # Notices, notifications, events
    # =====================================================================================

    def _notice(self, run_id: str, text: str, *, if_ended: str | None = "attention"):
        """Decision 5: a notice to the orchestrator is mail from `system`. Refused by a cap -> an
        event plus a `notify` to the user. Never raises. Returns the MailRecord, or None.

        The run has ended (decision 6), so `file_mail` refuses it -> an event and, #038 O5a fix
        step F (B1), a `notify` to the user at urgency `if_ended` carrying the notice: no outcome
        that lands after a stop (a chore's close, a late open_chore, a close outcome) is left as
        an event only. `if_ended=None` for a notice that only restates what the user just did, or
        whose caller tells the user itself."""
        try:
            result = ledger.file_mail(
                run_id, ledger.SYSTEM_SENDER, ORCHESTRATOR, "notice", text, runs_root=self.runs_root,
            )
        except ledger.LedgerError as e:
            self._event(run_id, "status", f"notice to the orchestrator (not mailed: {e}): {text}")
            if if_ended is not None and self._run_has_ended(run_id):
                self._notify(
                    run_id, f"The run has ended, so this notice for the orchestrator came to you: {text}",
                    urgency=if_ended,
                )
            return None
        if isinstance(result, ledger.MailRefusal):
            self._event(run_id, "status", f"notice to the orchestrator refused ({result.reason}): {text}")
            self._notify(run_id, f"A notice to the orchestrator was refused ({result.reason}): {text}", urgency="attention")
            return None
        self._after_mail(run_id, ORCHESTRATOR)
        return result

    def _run_has_ended(self, run_id: str) -> bool:
        """The run exists, isn't legacy, and isn't ACTIVE."""
        try:
            run = ledger.get_run(run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            return False
        return not run.legacy and run.status != RunStatus.ACTIVE

    def _after_mail(self, run_id: str, recipient: str) -> None:
        """`deliver(run_id, recipient)` after every mail the scheduler files itself."""
        self.deliver(run_id, recipient)

    def _mail(self, run_id: str, to: str, kind: str, body: str, *, from_: str = ledger.SYSTEM_SENDER):
        """Files one mail without delivering it (the caller delivers). Refused by a cap -> an
        event plus an `attention` notify to the user; the run has ended -> an event. Never raises.
        Returns the MailRecord, or None."""
        try:
            result = ledger.file_mail(run_id, from_, to, kind, body, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            self._event(run_id, "status", f"mail to {to} (not filed: {e}): {body}")
            return None
        if isinstance(result, ledger.MailRefusal):
            self._event(run_id, "status", f"mail to {to} refused ({result.reason}): {body}")
            self._notify(run_id, f"Mail to {to} was refused ({result.reason}): {body}", urgency="attention")
            return None
        return result

    def _notify(self, run_id: str, text: str, *, urgency: str = "info") -> None:
        try:
            ledger.notify(run_id, text, urgency=urgency, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            log.warning("scheduler: notify for %s failed: %s", run_id, e)

    def _event(self, run_id: str, category: str, text: str, worker_id: str | None = None) -> None:
        try:
            ledger.append_event(run_id, category, text, worker_id=worker_id, runs_root=self.runs_root)
        except ledger.LedgerError as e:
            log.warning("scheduler: event for %s not recorded: %s", run_id, e)

    # =====================================================================================
    # Transcripts (decision 11)
    # =====================================================================================

    def transcript_path(self, run_id: str, worker_id: str) -> Path:
        """`<runs root>/runs/<run_id>/transcripts/<worker_id>.jsonl`, appended across re-briefs."""
        root = Path(self.runs_root) if self.runs_root is not None else ledger.default_runs_root()
        return root / "runs" / run_id / "transcripts" / f"{worker_id}.jsonl"

    def _write_transcript(self, key: _Key, raw: str) -> None:
        line = str(raw).rstrip("\r\n") + "\n"
        with self._transcript_lock:
            if key in self._transcripts_closed or self._shut_down:
                return  # released (or shut down) after the caller's check: never reopened
            handle = self._transcripts.get(key)
            try:
                if handle is None:
                    path = self.transcript_path(*key)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    handle = open(path, "a", encoding="utf-8", newline="\n")
                    self._transcripts[key] = handle
                handle.write(line)
                handle.flush()
            except OSError as e:
                log.warning("scheduler: transcript line for %s not written: %s", key[1], e)

    def _close_transcript(self, key: _Key) -> None:
        with self._transcript_lock:
            self._transcripts_closed.add(key)
            handle = self._transcripts.pop(key, None)
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass

    # =====================================================================================
    # Background work, drain, shutdown
    # =====================================================================================

    def _submit(self, fn: Callable, *args) -> Future | None:
        """Runs `fn(*args)` on the executor; None once the scheduler is shut down."""
        with self._lock:
            if not self._executor_open:
                return None
            future = self._executor.submit(self._run_job, fn, args)
            self._futures.add(future)
        future.add_done_callback(self._job_done)
        return future

    def _run_job(self, fn: Callable, args: tuple) -> None:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001
            log.exception("scheduler: background job %s raised", getattr(fn, "__name__", fn))
        finally:
            # Ledger connections are per thread; a pool thread closes its own after each job.
            ledger.close_connections(self.runs_root)

    def _job_done(self, future: Future) -> None:
        with self._lock:
            self._futures.discard(future)
            self._changed.notify_all()

    def drain(self, timeout: float | None = None) -> bool:
        """Waits until no background work is pending (including work that work submits). Returns
        False if `timeout` passed first. For tests and shutdown."""
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                pending = list(self._futures)
            if not pending:
                return True
            remaining = None if end is None else end - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            _wait_futures(pending, timeout=remaining)

    def shutdown(self) -> None:
        """The salvaged idea from `80d99a4`: stop accepting calls, wait up to
        `shutdown_close_wait_sec` for closes in flight and their continuations (the outcome's
        mail, the deferred stop or exit), then stop every port **without any status change** (a
        process event during shutdown is ignored, and a background job that runs after it --
        queued before, run after -- changes no status either: `_apply_cap`, `_apply_deferred`,
        `_finalize`, a failed launch, and a close that hadn't begun, fix N1). The records stay as
        they are, for O4b's resume. Idempotent."""
        with self._lock:
            if self._shut_down:
                return
            self._accepting = False
            end = time.monotonic() + float(self.config.shutdown_close_wait_sec)
            # A re-brief registering its port (`_relaunching`) finishes its INTERRUPTED -> WORKING
            # and its launch first, so a worker isn't left WORKING with no process (fix step F S3).
            # #038 O5a (decision 13): chore jobs (an open or a close on the executor) too.
            while self._closing or self._outcome_pending or self._relaunching or self._chore_jobs:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                self._changed.wait(remaining)
            self._shut_down = True
            self._executor_open = False
            ports = [live.port for live in self._live.values() if live.port is not None]
            stopped = list(self._live.values())
            for live in stopped:
                live.released = True
            self._live.clear()
            ports.extend(self._orchestrator_ports.values())
            self._orchestrator_tokens.clear()
            orchestrator_pids = list(self._orchestrator_pids.items())
            self._orchestrator_pids.clear()
        # #038 O5a (decision 2): every token revoked, and none issued from here on.
        self.tokens.close()
        for port in ports:
            self._stop_port(port)
        for live in stopped:
            self._clear_pid(live)  # telemetry, not a status: the stopped processes' PIDs go
        for run_id, pid in orchestrator_pids:
            self._forget_orchestrator_pid(run_id, pid)
        with self._transcript_lock:
            keys = list(self._transcripts)
        for key in keys:
            self._close_transcript(key)
        self._executor.shutdown(wait=False)

    def _require_accepting(self) -> None:
        if not self._accepting:
            raise SchedulerError("the scheduler is shut down")

    def _is_shut_down(self) -> bool:
        with self._lock:
            return self._shut_down
