"""
The shapes between the scheduler and a live agent process (#038 O4a, plan §4 Component D).

Qt-free on purpose: `scheduler.py` (O4a step D2) imports these without Qt or a display, while
the production port, `worker.WorkerSession`, is a Qt-signalling `BaseCliSession`. Tests stand in
for a port with a scripted fake that implements `WorkerPort` and drives a `WorkerEvents`.

    scheduler --PortFactory(spec, events)--> WorkerPort --calls--> WorkerEvents (the scheduler's)

A port reports; the scheduler decides. Nothing here changes a status.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol, runtime_checkable

from src.orchestration.models import RunRecord, TaskRecord, WorkerRecord


@dataclass(frozen=True)
class PortSpec:
    """Everything a port needs to run one worker: read from the ledger by the scheduler, then
    handed over. The port never reads the ledger for these itself.

    - `run`, `worker`, `tasks`: the records as the scheduler read them (the worker's whole task
      set, in `worker.task_ids` order);
    - `worktree_path`: the worker's own worktree, its process's working directory;
    - `engine`: "claude" or "agy";
    - `brief`: the orchestrator's brief text for this worker (may be empty);
    - `turns_used`: model turns this worker already used (its `turns` telemetry), so a re-briefed
      port's budget carries over;
    - `note`: an extra paragraph the scheduler puts at the top of the brief, e.g. "you were
      interrupted" on a re-brief, or "you were stopped mid-turn and redirected: ..." (D3);
    - `agent_token`: this session's identity token (#038 O5a, decision 2), issued by the
      scheduler at every session start and written into the session's MCP config in its profile.
      None writes no MCP server, as before O5a. A secret: kept out of the spec's repr.
    """

    run: RunRecord
    worker: WorkerRecord
    tasks: list[TaskRecord]
    worktree_path: str
    engine: str
    brief: str = ""
    turns_used: int = 0
    note: str = ""
    agent_token: str | None = field(default=None, repr=False)

    @property
    def worker_id(self) -> str:
        return self.worker.worker_id

    @property
    def run_id(self) -> str:
        return self.run.run_id


@runtime_checkable
class WorkerPort(Protocol):
    """One live agent process. Production: `worker.WorkerSession`."""

    def start(self) -> None:
        """Launch the process. Raises if it can't be launched. Once it is ready for its first
        prompt, the port calls `events.on_started()` exactly once, from another thread -- never
        from inside `start()`'s own call."""

    def submit(self, prompt: str) -> None:
        """Queue one turn. Turns run one at a time, in order."""

    def is_busy(self) -> bool:
        """A turn is running or queued."""

    def stop(self) -> None:
        """Kill the process. It never restarts, and no event (in particular no
        `on_process_exit`) follows an explicit stop()."""

    def pid(self) -> int | None:
        """The OS process id of the running agent process, or None when there is none (not
        started yet, stopped, exited) or it isn't known. #038 O4b: the scheduler records it with
        the process's creation time at `on_started`, so a resume after a hard crash can kill an
        orphaned process -- and never a process that has since reused the PID."""


class WorkerEvents:
    """What a port reports, as calls. The scheduler builds one per (run_id, agent_id) and
    overrides these; the base class ignores everything, so a subclass only overrides what it
    needs. Calls arrive on the port's reader/watchdog threads; an exception raised here is logged
    by the port and never kills its reader thread.

    - `on_started()`: the process is ready for its first prompt (once per port);
    - `on_model_turn()`: one engine model turn -- Claude: each `assistant` message; AGY: each
      new `agent_response` step (one model call), counted when it is first seen;
    - `on_tool_call(name)`: one tool use, by the tool's name;
    - `on_usage(tokens)`: tokens the engine reported since the last call (a delta: the scheduler
      accumulates it on the worker record, so it carries over re-briefs);
    - `on_turn_ended(text, error)`: the turn's `result` arrived; exactly one of the two is set
      (`text` may be "" for an empty answer);
    - `on_process_exit(reason)`: the process was lost -- "exit" (it exited) or "timeout" (no
      `result` within the worker turn timeout; the port killed it). Never after an explicit
      stop(), and the port never restarts;
    - `on_stream_line(raw)`: one raw stdout line, before parsing -- the transcript.
    """

    def on_started(self) -> None:
        pass

    def on_model_turn(self) -> None:
        pass

    def on_tool_call(self, name: str) -> None:
        pass

    def on_usage(self, tokens: int) -> None:
        pass

    def on_turn_ended(self, text: str | None, error: str | None) -> None:
        pass

    def on_process_exit(self, reason: str) -> None:
        pass

    def on_stream_line(self, raw: str) -> None:
        pass


# port_factory(spec, events) -> a port, not yet started. `Scheduler(port_factory=None)` means
# `worker.WorkerSession`.
PortFactory = Callable[[PortSpec, WorkerEvents], WorkerPort]

