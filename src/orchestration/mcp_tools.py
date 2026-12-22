"""
The agent tools' service (#038 O5a, plan §4 Component E; brief decisions 1, 2, 4, 7, 8).

An agent's tool call arrives as

    MCP server (stdio, one per agent session) -> HTTP bridge (/orch/call) -> ToolService.call()
        -> the existing scheduler, planner and ledger API -> a result back the same way.

`ToolService` is the one place that owns authorization and idempotency; the scheduler stays the
only owner of lifecycle, and the handlers call the existing API rather than reimplementing it.
For every call, in order:

1. **resolve** the bearer token (`scheduler.tokens`) to `(run, agent, role)`. The run and the
   agent come only from the token, never from the arguments. Unknown or revoked: 401. A worker
   whose record is terminal (CLOSED, STOPPED, FAILED), or any token of a legacy run: 401;
2. the tool must exist (404) and belong to the caller's role (403, naming the role that has it)
   and to its engine (403): the engine is the worker record's (`worker.engine or run.engine`),
   and the orchestrator's is its run's (#038 O6: `run_command`, AGY's shell since O5b decision 8,
   reaches an AGY run's orchestrator too). `tools_for` lists the same set;
3. the arguments are checked against the spec's schema by hand -- type, required, length, enum,
   no unknown keys (422, naming the field);
4. **request-id dedupe** for a mutating tool (decision 7): the id is namespaced
   `"<agent_id>:<request_id>"` in the ledger's `requests` table. A seen id returns the recorded
   result plus `"replayed": true` and does nothing; a seen id recorded for a different tool is
   refused. Calls with the same id are serialized in memory, so a retry that arrives while the
   first call still runs waits for it and replays it. The handler runs; a non-refused result is
   recorded after it returns (`ledger.record_request`, keeping the first). **A refusal is never
   recorded**: a retry with the same id is decided again. Read-only tools ignore request ids.

   *Recorded in the operation's own transaction* (a replay never acts twice, crash or not): the
   mail tools (`tell`, `mail`, `tell_orchestrator`, `mail_orchestrator`, `report_done`, the
   question `ask_orchestrator` files -- `file_mail(request_id=)`), `answer`
   (`file_answer`), `redirect` (`file_redirect`), `plan_amend` (`amend_task_checked` /
   `widen_scope_checked`), `approve_result` when it approves (`approve_result_checked`),
   `spawn_worker` (`scheduler.spawn(request_id=)`), and `plan_add` (`ledger.open_tasks(request_id=)`,
   #038 O5b decision 10: duplicate tasks were the one real harm a crash-window replay could do).

   *Recorded after the call* -- a crash between the operation and the record leaves the id
   unrecorded, and a replay in that window is decided again:
   - compare-and-sets, whose replay gets "already" or a refusal and changes nothing:
     `plan_cancel` (PENDING only), `plan_retry` (only the chain's latest attempt), `stop_worker`,
     `rebrief` (INTERRUPTED only), `finish_task` and `end_run` (ACTIVE only), `approve_result`'s
     "already";
   - not compare-and-sets, so a replay in that window acts again: `notify_user` notifies twice;
     `report_progress` posts its line twice; `open_chore` may open a second chore; `retry_close`
     and `close_chore` start the close again if the first has already ended (a close that already
     merged then finds nothing new); `run_command` runs the command again, which for the
     allowlisted set is harmless (a second `git commit` finds nothing to commit);
   - `mark_mail_read` is idempotent (a second mark is "already read").
5. every result gets the caller's `unread` and `previews` (`scheduler.unread_summary`, which
   delivers nothing), so an agent mid-turn still sees new mail (decision 8).

A refusal (`{"refused": reason}`) is a result, not an HTTP error: the agent is meant to act on
it. `PlannerError` and `LedgerError` from a handler become refusals.

Timeouts (decision 4): the bridge runs each call on this service's own executor
(`start_call`) and waits `wait_sec(spec) = min(spec.timeout_sec + 5, tool_call_hard_cap_sec)`.
Past that it answers 504; the call may still finish, and its request id then replays its result.
Executor jobs close their thread's ledger connections when they end.

Step T1 wires `list_workers` and `plan_list`; step T2 the messaging tools (decisions 8-10:
`tell`, `mail`, `answer`, `read_mail`, `mark_mail_read`, the worker's `*_orchestrator` tools,
`report_progress`, `report_done`, and `ask_orchestrator` with its in-memory waiters); step T3 the
rest (decisions 11-13): the task store (`plan_add`, `plan_amend`, `plan_cancel`, `plan_retry`,
through `planner.py` with the run's recorded repo), the workers (`spawn_worker`, `stop_worker`,
`rebrief`), the decisions (`approve_result`, `redirect`, `retry_close`), `notify_user`, the chores
(`open_chore`, `close_chore`), `end_run`, and the worker's `finish_task`. A handler sets
`ctx.record = False` for a result that did nothing and isn't a refusal (ask's `busy`), and a
replay hook (`_REPLAY_HOOKS`) finishes idempotently what a first call may have left undone in a
crash and reports the current state (`answer`, `ask_orchestrator`). Qt-free. Tokens never
appear in a result, an exception's text, an event or a log line.

#038 O5b (decision 8) adds `run_command`, AGY's shell: `policy.check_command` against the
worker's worktree (from its ledger record, never the arguments; #038 O6 decision 7: for the
orchestrator, its folders from `orchestrator.orchestrator_roots`), then exactly the verdict's
tokens run without a shell, the program found on PATH alone (never in the worktree). Approvals
(decision 9): no path here allows an `approval`-class command, and nothing reads the ledger's
approvals table.
"""

from __future__ import annotations

import codecs
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from src.config import ORCHESTRATION_CONFIG, OrchestrationConfig
from src.orchestration import ledger, planner, policy
from src.orchestration.identity import AgentIdentity
from src.orchestration.models import TERMINAL_WORKER_STATES, RunStatus, TaskStatus, TransitionSource, WorkerState
from src.orchestration.tool_specs import (
    ORCHESTRATOR, RUN_COMMAND_TIMEOUT_SEC, WORKER, ToolSpec, get_spec, tools_for, tools_for_role,
)

log = logging.getLogger(__name__)

NOT_IMPLEMENTED = {"refused": "not implemented"}

# Decision 9: read_mail returns at most this many items, or this many characters of bodies.
READ_MAIL_MAX_ITEMS = 20
READ_MAIL_MAX_CHARS = 30_000
# The `requests` kind a tool's ids are recorded under, where it isn't the tool's own name.
_REQUEST_KINDS = {"spawn_worker": ledger.REQUEST_KIND_SPAWN}


# =========================================================================================
# Errors the bridge turns into HTTP statuses
# =========================================================================================


class ToolError(Exception):
    """A call refused before any handler ran. `status` is the HTTP status the bridge answers
    with; `body()` its JSON body. Never carries a token."""

    status = 400

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.message = message
        self.extra = extra

    def body(self) -> dict:
        return {"ok": False, "error": self.message, **self.extra}


class Unauthorized(ToolError):
    status = 401


class Forbidden(ToolError):
    status = 403


class UnknownTool(ToolError):
    status = 404


class InvalidArguments(ToolError):
    status = 422


class Unavailable(ToolError):
    status = 503


# =========================================================================================
# Argument validation (by hand: no new dependency)
# =========================================================================================


def _type_ok(value, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _check(value, schema: dict, path: str) -> None:
    expected = schema.get("type")
    if expected is not None and not _type_ok(value, expected):
        raise InvalidArguments(f"{path} must be of type {expected}", field=path)
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidArguments(f"{path} must be one of {schema['enum']}", field=path)
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise InvalidArguments(f"{path} must be at least {schema['minLength']} character(s) long", field=path)
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise InvalidArguments(
                f"{path} is {len(value):,} characters long; the limit is {schema['maxLength']:,}", field=path,
            )
    if expected in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidArguments(f"{path} must be at least {schema['minimum']}", field=path)
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidArguments(f"{path} must be at most {schema['maximum']}", field=path)
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise InvalidArguments(f"{path} needs at least {schema['minItems']} item(s)", field=path)
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise InvalidArguments(f"{path} has {len(value)} items; the limit is {schema['maxItems']}", field=path)
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                _check(item, items, f"{path}[{index}]")
    if isinstance(value, dict) and (expected == "object" or "properties" in schema):
        properties = schema.get("properties") or {}
        for name in schema.get("required") or ():
            if name not in value:
                raise InvalidArguments(f"{_join(path, name)} is required", field=_join(path, name))
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in properties:
                    raise InvalidArguments(f"{_join(path, name)} is not an argument of this tool", field=_join(path, name))
        for name, sub in properties.items():
            if name in value:
                _check(value[name], sub, _join(path, name))


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def validate_args(spec: ToolSpec, args) -> dict:
    """Checks `args` against `spec.input_schema`; returns a copy. Raises InvalidArguments naming
    the first field that fails."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise InvalidArguments("the arguments must be a JSON object", field="args")
    _check(args, spec.input_schema, "")
    return dict(args)


# =========================================================================================
# The service
# =========================================================================================


@dataclass
class CallContext:
    """What a handler gets besides its arguments. `request_id` is the namespaced id
    (`"<agent_id>:<request_id>"`) for a mutating tool called with one, else None; a handler that
    writes its own request row (a mail tool, spawn) passes it on."""

    service: "ToolService"
    identity: AgentIdentity
    spec: ToolSpec
    request_id: str | None = None
    # The caller's engine (the worker record's, else the run's; the orchestrator's is the run's).
    engine: str | None = None
    # A handler sets this False for a result that must not be recorded under its request id even
    # though it isn't a refusal: nothing was done, and a retry is decided again (ask's `busy`
    # and `unavailable`, decision 10).
    record: bool = True
    # The caller's token, for the ask's waiter (fix step F, B2: an answer goes only to a session
    # whose token still resolves). A secret: never in a repr, a result or a log line.
    token: str | None = field(default=None, repr=False)

    @property
    def scheduler(self):
        return self.service.scheduler

    @property
    def run_id(self) -> str:
        return self.identity.run_id

    @property
    def agent_id(self) -> str:
        return self.identity.agent_id

    @property
    def runs_root(self):
        return self.service.runs_root

    @property
    def config(self) -> OrchestrationConfig:
        return self.service.config

    @property
    def request_kind(self) -> str:
        return _REQUEST_KINDS.get(self.spec.name, self.spec.name)


Handler = Callable[[CallContext, dict], dict]


class ToolService:
    """`ToolService(scheduler, *, runs_root=None, config=...)`. `call(token, tool, args,
    request_id=None) -> dict` runs a call on the caller's thread; `start_call(...) -> (Future,
    wait_sec)` runs it on the service's executor for the bridge. `tools_for(token)` lists the
    caller's specs. `handlers` overrides handlers by tool name (tests); `command_runner` replaces
    `run_argv`, the runner `run_command` uses (tests)."""

    def __init__(
        self,
        scheduler,
        *,
        runs_root=None,
        config: OrchestrationConfig | None = None,
        handlers: dict[str, Handler] | None = None,
        max_threads: int = 16,
        command_runner: Callable[..., "CommandOutcome"] | None = None,
    ):
        self.scheduler = scheduler
        self.runs_root = runs_root if runs_root is not None else getattr(scheduler, "runs_root", None)
        self.config = config if config is not None else getattr(scheduler, "config", ORCHESTRATION_CONFIG)
        self._handlers: dict[str, Handler] = dict(_DEFAULT_HANDLERS)
        if handlers:
            self._handlers.update(handlers)
        self.command_runner = command_runner if command_runner is not None else run_argv
        self._executor = ThreadPoolExecutor(max_workers=max_threads, thread_name_prefix="tools")
        # Fix step F (B2): a revoked token wakes the asks, so one whose session ended stops
        # waiting at once rather than at its timeout.
        self._tokens = getattr(scheduler, "tokens", None)
        if self._tokens is not None and hasattr(self._tokens, "add_revoke_listener"):
            self._tokens.add_revoke_listener(self._on_token_revoked)
        self._lock = threading.Lock()
        self._open = True
        # Request-id serialization: namespaced key -> [lock, users].
        self._request_locks: dict[tuple[str, str], list] = {}
        # ask_orchestrator's waiters (decision 10), keyed by (run_id, question id) and guarded by
        # `waiters`: notified on an answer and at shutdown.
        self.waiters = threading.Condition()
        self._asks: dict[tuple[str, str], dict] = {}
        # One question in flight per worker: the ledger check and the filing happen under this.
        self._ask_file_lock = threading.Lock()

    # ---- authorization ------------------------------------------------------------------

    def _identity(self, token) -> AgentIdentity:
        return self._caller(token)[0]

    def _caller(self, token) -> tuple[AgentIdentity, str | None]:
        """The token's identity and the caller's engine: a worker's record's engine, else its
        run's; the orchestrator's is its run's (#038 O6: it runs on the run's engine, so on an AGY
        run it gets run_command). Raises ToolError."""
        if not self._is_open():
            raise Unavailable("orchestration isn't running")
        identity = self.scheduler.tokens.resolve(token)
        if identity is None:
            raise Unauthorized("unknown or expired agent token")
        try:
            run = ledger.get_run(identity.run_id, runs_root=self.runs_root)
        except ledger.LedgerError:
            raise Unauthorized("this token's run doesn't exist") from None
        if run.legacy:
            raise Unauthorized(f"run {identity.run_id} is a legacy (imported) run; it takes no tool calls")
        if identity.role == WORKER:
            try:
                worker = ledger.get_worker(identity.run_id, identity.agent_id, runs_root=self.runs_root)
            except ledger.LedgerError:
                raise Unauthorized(f"worker {identity.agent_id} doesn't exist") from None
            if worker.state in TERMINAL_WORKER_STATES:
                raise Unauthorized(f"worker {identity.agent_id} is {worker.state.value}; its session has ended")
            return identity, (worker.engine or run.engine)
        return identity, (run.engine or None)

    def _authorize(self, token, tool) -> tuple[AgentIdentity, ToolSpec, str | None]:
        identity, engine = self._caller(token)
        spec = get_spec(tool)
        if spec is None:
            raise UnknownTool(f"unknown tool {tool!r}")
        if not spec.allows(identity.role):
            has = " and ".join(spec.roles)
            raise Forbidden(f"{spec.name} is a tool of the {has}; a {identity.role} can't call it", role=spec.roles[0])
        if not spec.serves(engine):
            has = " and ".join(spec.engines or ())
            raise Forbidden(
                f"{spec.name} is a tool of {has} sessions; a {engine or 'session with no engine'} "
                f"{identity.role} can't call it", engine=engine,
            )
        return identity, spec, engine

    def tools_for(self, token) -> list[ToolSpec]:
        """The specs the token's role may call on its engine. Raises Unauthorized."""
        identity, engine = self._caller(token)
        return tools_for(identity.role, engine)

    def wait_sec(self, spec: ToolSpec | None) -> float:
        """How long the bridge waits for one call: min(spec.timeout_sec + 5, the hard cap)."""
        cap = float(self.config.tool_call_hard_cap_sec)
        if spec is None:
            return cap
        return min(float(spec.timeout_sec) + 5.0, cap)

    # ---- calls ---------------------------------------------------------------------------

    def call(self, token, tool: str, args=None, request_id: str | None = None) -> dict:
        """One tool call on the caller's thread. Raises ToolError before any handler runs;
        otherwise returns the result dict (a refusal included), with `unread` and `previews`."""
        identity, spec, engine = self._authorize(token, tool)
        args = validate_args(spec, args)
        explicit = args.pop("request_id", None)
        request_id = request_id if request_id is not None else explicit
        if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
            raise InvalidArguments("request_id must be a non-empty string", field="request_id")
        result = self._execute(identity, spec, args, request_id, token, engine)
        return self._with_unread(identity, result)

    def start_call(self, token, tool: str, args=None, request_id: str | None = None) -> tuple[Future, float]:
        """`call` on the service's executor, for the bridge: returns the future and how long to
        wait for it. The future raises ToolError for a call refused before its handler."""
        future = self.submit(self.call, token, tool, args, request_id)
        return future, self.wait_sec(get_spec(tool))

    def submit(self, fn: Callable, *args) -> Future:
        """Runs `fn(*args)` on the executor; the job closes its thread's ledger connections."""
        with self._lock:
            if not self._open:
                future: Future = Future()
                future.set_exception(Unavailable("orchestration isn't running"))
                return future
            return self._executor.submit(self._job, fn, args)

    def _job(self, fn: Callable, args: tuple):
        try:
            return fn(*args)
        finally:
            ledger.close_connections(self.runs_root)

    def _execute(
        self, identity: AgentIdentity, spec: ToolSpec, args: dict, request_id: str | None, token: str | None = None,
        engine: str | None = None,
    ) -> dict:
        handler = self._handlers.get(spec.name)
        if handler is None:
            return dict(NOT_IMPLEMENTED)
        if not spec.mutating or request_id is None:
            return self._run_handler(handler, CallContext(self, identity, spec, token=token, engine=engine), args)

        namespaced = f"{identity.agent_id}:{request_id.strip()}"
        ctx = CallContext(self, identity, spec, request_id=namespaced, token=token, engine=engine)
        with self._request_lock(identity.run_id, namespaced):
            seen = self._lookup(identity.run_id, namespaced)
            if seen is not None:
                return self._replay(ctx, seen)
            try:
                result = self._run_handler(handler, ctx, args, reraise_seen=True)
            except ledger.RequestSeen as e:  # a mail tool's own row (decision 7): replay it
                return self._replay(ctx, e.request)
            if ctx.record and "refused" not in result and not result.get("replayed"):
                try:
                    ledger.record_request(identity.run_id, namespaced, ctx.request_kind, result, runs_root=self.runs_root)
                except ledger.LedgerError as e:
                    log.warning("tools: %s's result for request %s wasn't recorded: %s", spec.name, request_id, e)
            return result

    def _run_handler(self, handler: Handler, ctx: CallContext, args: dict, *, reraise_seen: bool = False) -> dict:
        try:
            result = handler(ctx, args)
        except ledger.RequestSeen:
            if reraise_seen:
                raise
            return {"refused": "this request id was already used"}
        except ledger.Refused as e:
            return {"refused": e.reason}
        except (planner.PlannerError, ledger.LedgerError) as e:
            return {"refused": str(e)}
        if not isinstance(result, dict):
            raise TypeError(f"the {ctx.spec.name} handler returned {type(result).__name__}, not a dict")
        return dict(result)

    def _lookup(self, run_id: str, namespaced: str) -> dict | None:
        try:
            return ledger.lookup_request(run_id, namespaced, runs_root=self.runs_root)
        except ledger.LedgerError:
            return None

    def _replay(self, ctx: CallContext, seen: dict) -> dict:
        if seen.get("kind") != ctx.request_kind:
            raw = ctx.request_id.split(":", 1)[1] if ctx.request_id else ""
            return {"refused": f"request id {raw!r} was already used for {seen.get('kind')!r}, not {ctx.spec.name}"}
        result = seen.get("result")
        result = dict(result) if isinstance(result, dict) else {"result": result}
        hook = _REPLAY_HOOKS.get(ctx.spec.name)
        if hook is not None:
            # A replay does nothing twice; a hook only finishes, idempotently, what the first call
            # may have left undone in a crash, and reports the current state (answer, ask).
            try:
                result = dict(hook(ctx, result))
            except (planner.PlannerError, ledger.LedgerError) as e:
                log.warning("tools: replaying %s's request: %s", ctx.spec.name, e)
        result["replayed"] = True
        return result

    def _with_unread(self, identity: AgentIdentity, result: dict) -> dict:
        out = dict(result)
        try:
            summary = self.scheduler.unread_summary(identity.run_id, identity.agent_id)
        except Exception as e:  # noqa: BLE001 -- a result is never lost to its unread count
            log.warning("tools: unread summary for %s failed: %s", identity.agent_id, e)
            summary = {"unread": None, "previews": []}
        out["unread"] = summary.get("unread")
        out["previews"] = summary.get("previews", [])
        return out

    def _request_lock(self, run_id: str, namespaced: str):
        service = self
        key = (run_id, namespaced)

        class _Held:
            def __enter__(self_inner):
                with service._lock:
                    entry = service._request_locks.setdefault(key, [threading.Lock(), 0])
                    entry[1] += 1
                entry[0].acquire()
                self_inner.entry = entry

            def __exit__(self_inner, *exc):
                self_inner.entry[0].release()
                with service._lock:
                    self_inner.entry[1] -= 1
                    if self_inner.entry[1] == 0 and service._request_locks.get(key) is self_inner.entry:
                        del service._request_locks[key]
                return False

        return _Held()

    # ---- ask_orchestrator's waiters (decision 10) ---------------------------------------

    def ask_timeout(self, requested=None) -> float:
        """How long an ask waits: `requested` (the tool's `timeout_sec`) or
        `config.ask_timeout_sec`, clamped to [`config.ask_timeout_min_sec`,
        `config.ask_timeout_max_sec`] (decision 10: [5, 140] by default)."""
        value = float(requested) if requested is not None else float(self.config.ask_timeout_sec)
        return max(float(self.config.ask_timeout_min_sec), min(value, float(self.config.ask_timeout_max_sec)))

    def register_ask(self, run_id: str, question_id: str, token: str | None = None) -> dict:
        """Registers a waiter for `question_id`'s answer; `hand_answer` fills it. `token` is the
        asking session's (fix step F, B2): the waiter takes an answer only while it resolves."""
        waiter = {"reply": None, "token": token, "dismissed": False, "ended": False}
        with self.waiters:
            self._asks[(run_id, question_id)] = waiter
        return waiter

    def token_alive(self, token: str | None) -> bool:
        """True while `token` resolves in the scheduler's registry (True for no token: a waiter
        registered without one never ends early)."""
        if token is None or self._tokens is None:
            return True
        return self._tokens.resolve(token) is not None

    def _on_token_revoked(self) -> None:
        """The registry's revoke listener: wake every ask, so one whose session ended stops."""
        with self.waiters:
            self.waiters.notify_all()

    def dismiss_ask(self, run_id: str, question_id: str) -> bool:
        """N1 (fix step F): the orchestrator marked `question_id` read without answering it. The
        ask waiting on it, if any, ends at once as `dismissed`. True when one was waiting."""
        with self.waiters:
            waiter = self._asks.get((run_id, question_id))
            if waiter is None or waiter["reply"] is not None:
                return False
            waiter["dismissed"] = True
            self.waiters.notify_all()
            return True

    def unregister_ask(self, run_id: str, question_id: str, waiter: dict) -> None:
        with self.waiters:
            if self._asks.get((run_id, question_id)) is waiter:
                del self._asks[(run_id, question_id)]

    def hand_answer(self, run_id: str, question_id: str, reply) -> bool:
        """Gives `reply` (the MailRecord) to the ask waiting on `question_id`. False when no ask
        waits for it (it timed out, was released, or never waited), or -- fix step F, B2 -- when
        the waiting ask's session has ended (its token no longer resolves: a relaunch, a stop):
        the caller delivers instead, to the session that is live now."""
        with self.waiters:
            waiter = self._asks.get((run_id, question_id))
            if waiter is None or waiter.get("dismissed") or not self.token_alive(waiter.get("token")):
                return False
            if waiter["reply"] is None:
                waiter["reply"] = reply
                self.waiters.notify_all()
            return True

    def await_answer(self, run_id: str, question_id: str, waiter: dict, timeout: float):
        """Waits up to `timeout` for `waiter`'s reply; returns it or None (a timeout, the service
        shut down, the question dismissed -- `waiter["dismissed"]` -- or the asking session ended:
        its token was revoked, `waiter["ended"]`, fix step F B2). The waiter unregisters itself
        under the same lock `hand_answer` takes, so an answer after that finds no waiter and is
        delivered as mail."""
        deadline = time.monotonic() + timeout
        with self.waiters:
            try:
                while waiter["reply"] is None and not waiter.get("dismissed") and self._open:
                    if not self.token_alive(waiter.get("token")):
                        waiter["ended"] = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.waiters.wait(remaining)
                return waiter["reply"]
            finally:
                if self._asks.get((run_id, question_id)) is waiter:
                    del self._asks[(run_id, question_id)]

    # ---- lifecycle ---------------------------------------------------------------------

    def _is_open(self) -> bool:
        with self._lock:
            return self._open

    def shutdown(self) -> None:
        """Refuses new calls (503), releases every waiter (T2's asks end as `timeout`) and stops
        the executor without waiting for calls in flight."""
        with self._lock:
            if not self._open:
                return
            self._open = False
        if self._tokens is not None and hasattr(self._tokens, "remove_revoke_listener"):
            self._tokens.remove_revoke_listener(self._on_token_revoked)
        with self.waiters:
            self.waiters.notify_all()
        self._executor.shutdown(wait=False)


# =========================================================================================
# Handlers (step T1: the two read-only listings; T2: messaging; T3: the rest, below)
# =========================================================================================


def _list_workers(ctx: CallContext, args: dict) -> dict:
    """Compact rows: id, state, tasks, turns, branch, stop_requested, approved."""
    workers = ledger.list_workers(ctx.run_id, runs_root=ctx.runs_root)
    rows = [
        {
            "id": w.worker_id,
            "state": w.state.value,
            "tasks": list(w.task_ids),
            "turns": w.turns,
            "branch": w.branch,
            "stop_requested": bool(w.stop_requested),
            "approved": w.result_approved_at is not None,
        }
        for w in workers
    ]
    return {"workers": rows}


def _task_row(task) -> dict:
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status.value,
        "assignee": task.assignee,
        "depends_on": list(task.depends_on),
        "touches": list(task.touches),
        "outcome": task.outcome,
    }


def _plan_list(ctx: CallContext, args: dict) -> dict:
    """Compact rows (id, title, status, assignee, depends_on, touches, outcome), optionally one
    status; with `task_id`, that task in full."""
    task_id = args.get("task_id")
    if task_id is not None:
        task = planner.get_task(ctx.run_id, task_id, runs_root=ctx.runs_root)
        row = _task_row(task)
        row.update({
            "description": task.description,
            "amendments": list(task.amendments),
            "retry_of": task.retry_of,
            "worker_id": task.worker_id,
            "branch": task.branch,
        })
        return {"task": row}
    status = args.get("status")
    tasks = planner.list_tasks(
        ctx.run_id, status=TaskStatus(status) if status else None, runs_root=ctx.runs_root,
    )
    return {"tasks": [_task_row(t) for t in tasks]}


# =========================================================================================
# The messaging tools (step T2; decisions 8-10)
# =========================================================================================
#
# Recipients (plan Q3): a worker's mail tools always go to the orchestrator and take no `to`; the
# orchestrator's `tell`/`mail` go to a worker of its own run that isn't terminal. Every filing
# passes `trigger_delivery_id = scheduler.current_trigger(run, caller)`, so the hop cap counts
# from the delivery that started the caller's turn, and its request id to `file_mail`, which
# records it in the mail's own transaction: a replay never files twice (decision 7).


def _file(ctx: CallContext, to: str, kind: str, body: str, *, in_reply_to: str | None = None, result=None):
    """Files one mail from the caller. Returns the MailRecord, or a `{"refused": reason}` dict
    (a cap). `result(mail)` is the result recorded under the call's request id; it is the
    tool's own result, so a replay answers the same shape. Raises RequestSeen for a seen id."""
    filed = ledger.file_mail(
        ctx.run_id, ctx.agent_id, to, kind, body,
        trigger_delivery_id=ctx.scheduler.current_trigger(ctx.run_id, ctx.agent_id),
        in_reply_to=in_reply_to,
        request_id=ctx.request_id, request_kind=ctx.request_kind, request_result=result,
        runs_root=ctx.runs_root,
    )
    if isinstance(filed, ledger.MailRefusal):
        return {"refused": filed.reason}
    return filed


def _deliver(ctx: CallContext, recipient: str) -> None:
    """`scheduler.deliver`, after a filing that costs the recipient a turn. The mail is filed
    whatever happens here; a failure is logged and the mail waits for the next delivery."""
    try:
        ctx.scheduler.deliver(ctx.run_id, recipient)
    except Exception as e:  # noqa: BLE001 -- the mail is filed; it is delivered later
        log.warning("tools: delivering to %s after %s failed: %s", recipient, ctx.spec.name, e)


def _worker_recipient(ctx: CallContext, to: str) -> dict | None:
    """Q3: the orchestrator writes only to a worker of its own run that isn't terminal. A
    refusal dict, or None when `to` is fine."""
    try:
        worker = ledger.get_worker(ctx.run_id, to, runs_root=ctx.runs_root)
    except ledger.LedgerError:
        return {"refused": f"{to!r} isn't a worker of this run (see list_workers)"}
    if worker.state in TERMINAL_WORKER_STATES:
        return {"refused": f"{to} is {worker.state.value}; its session has ended"}
    return None


def _send(ctx: CallContext, to: str, kind: str, body: str, *, deliver: bool) -> dict:
    """Files one mail to `to` and, for a tool that costs a turn, delivers it. The result, the
    same live and replayed: `{"mailed": id, "to": to}`."""
    filed = _file(ctx, to, kind, body, result=lambda mail: {"mailed": mail.id, "to": to})
    if isinstance(filed, dict):
        return filed
    if deliver:
        _deliver(ctx, to)
    return {"mailed": filed.id, "to": to}


def _tell(ctx: CallContext, args: dict) -> dict:
    """The orchestrator -> a worker, at most 1,000 characters, kind note, then deliver: a turn
    for the worker if it is idle, shown at its next turn if it is busy."""
    to = args["to"].strip()
    return _worker_recipient(ctx, to) or _send(ctx, to, "note", args["text"], deliver=True)


def _mail(ctx: CallContext, args: dict) -> dict:
    """The orchestrator -> a worker, at most 8,000 characters, kind note, no delivery: read at
    the worker's next turn."""
    to = args["to"].strip()
    return _worker_recipient(ctx, to) or _send(ctx, to, "note", args["text"], deliver=False)


def _tell_orchestrator(ctx: CallContext, args: dict) -> dict:
    return _send(ctx, ORCHESTRATOR, "note", args["text"], deliver=True)


def _mail_orchestrator(ctx: CallContext, args: dict) -> dict:
    return _send(ctx, ORCHESTRATOR, "note", args["text"], deliver=False)


def _report_done(ctx: CallContext, args: dict) -> dict:
    """Kind report to the orchestrator, then deliver (a turn for it)."""
    return _send(ctx, ORCHESTRATOR, "report", args["summary"], deliver=True)


def _report_progress(ctx: CallContext, args: dict) -> dict:
    """A message on the worker's mirror channel (its room, `worker:<wid>` since #038 O7 -- the
    channel `file_mail` derives for its mail with the orchestrator) and an event. No mail and no
    delivery: it costs the orchestrator nothing. Recorded under its
    request id after it returns; a crash between the post and the record would post the line a
    second time on a retry, which is harmless (a progress line changes no state)."""
    text = args["text"].strip()
    message = ledger.append_message(ctx.run_id, ctx.agent_id, text, channel=ledger.worker_channel(ctx.agent_id), runs_root=ctx.runs_root)
    ledger.append_event(ctx.run_id, "status", f"{ctx.agent_id}: {text}", worker_id=ctx.agent_id, runs_root=ctx.runs_root)
    return {"posted": message.message_id}


def _mail_row(mail) -> dict:
    return {
        "id": mail.id, "from": mail.from_, "kind": mail.kind, "filed_at": mail.filed_at,
        "in_reply_to": mail.in_reply_to, "body": mail.body,
    }


def _read_mail(ctx: CallContext, args: dict) -> dict:
    """The caller's unread mail (`read_at` null), oldest first, whole bodies, at most
    READ_MAIL_MAX_ITEMS items or READ_MAIL_MAX_CHARS characters of bodies (always at least one
    item), with `more`: how many unread items were left out. Marks nothing. Its own keys are
    `mail` and `more`, beside the `unread`/`previews` every result carries."""
    unread = ledger.list_unread(ctx.run_id, ctx.agent_id, runs_root=ctx.runs_root)
    rows: list[dict] = []
    chars = 0
    for mail in unread:
        size = len(mail.body or "")
        if rows and (len(rows) >= READ_MAIL_MAX_ITEMS or chars + size > READ_MAIL_MAX_CHARS):
            break
        rows.append(_mail_row(mail))
        chars += size
    return {"mail": rows, "more": len(unread) - len(rows)}


def _mark_read_once(ctx: CallContext, recipient: str, mail_id: str) -> bool:
    """Marks `mail_id` in `recipient`'s mailbox read. Idempotent: True when marked now, False
    when it was already read. Raises LedgerError for an id not in that mailbox."""
    try:
        ledger.mark_read(ctx.run_id, recipient, mail_id, runs_root=ctx.runs_root)
        return True
    except ledger.LedgerError:
        read = ledger.list_mail(ctx.run_id, recipient, read=True, runs_root=ctx.runs_root)
        if any(m.id == mail_id for m in read):
            return False
        raise


def _mark_mail_read(ctx: CallContext, args: dict) -> dict:
    """The caller's own mailbox only: `{"marked": [...], "already_read": [...], "not_marked":
    {id: reason}}`. An id that isn't the caller's is refused by name, and the others are still
    marked. When no id was the caller's, the whole call is a refusal."""
    mine = {m.id for m in ledger.list_mail(ctx.run_id, ctx.agent_id, runs_root=ctx.runs_root)}
    marked: list[str] = []
    already: list[str] = []
    not_marked: dict[str, str] = {}
    for raw in args["ids"]:
        mail_id = raw.strip()
        if mail_id in marked or mail_id in already or mail_id in not_marked:
            continue
        if mail_id not in mine:
            not_marked[mail_id] = f"{mail_id} isn't in your mailbox"
            continue
        try:
            (marked if _mark_read_once(ctx, ctx.agent_id, mail_id) else already).append(mail_id)
        except ledger.LedgerError as e:
            not_marked[mail_id] = str(e)
    if not marked and not already:
        return {"refused": "; ".join(not_marked.values()), "not_marked": not_marked}
    if ctx.agent_id == ORCHESTRATOR:
        # N1 (fix step F): a question marked read without an answer releases its waiting ask.
        for mail_id in marked:
            ctx.service.dismiss_ask(ctx.run_id, mail_id)
    return {"marked": marked, "already_read": already, "not_marked": not_marked}


# ---- ask_orchestrator and answer (decision 10) -------------------------------------------


def _pending_question(ctx: CallContext):
    """This worker's question to the orchestrator still unread, if any. Derived from the
    ledger, not memory: one question in flight."""
    mails = ledger.list_mail(ctx.run_id, ORCHESTRATOR, from_=ctx.agent_id, read=False, runs_root=ctx.runs_root)
    return next((m for m in mails if m.kind == "question"), None)


def _find_reply(ctx: CallContext, worker_id: str, question_id: str):
    """The orchestrator's reply to `question_id` in `worker_id`'s mailbox, read or not."""
    mails = ledger.list_mail(ctx.run_id, worker_id, from_=ORCHESTRATOR, runs_root=ctx.runs_root)
    return next((m for m in mails if m.kind == "reply" and m.in_reply_to == question_id), None)


def _answered(ctx: CallContext, question_id: str, reply) -> dict:
    """The ask's answered result; the reply is marked read (the worker sees it in the result)."""
    try:
        _mark_read_once(ctx, ctx.agent_id, reply.id)
    except ledger.LedgerError as e:
        log.warning("tools: marking reply %s read: %s", reply.id, e)
    return {"status": "answered", "question_id": question_id, "answer": reply.body, "reply_id": reply.id}


def _timed_out(question_id: str) -> dict:
    return {
        "status": "timeout", "question_id": question_id,
        "note": "no answer yet; the orchestrator's answer will arrive as mail, with a turn",
    }


def _dismissed(question_id: str) -> dict:
    """N1 (fix step F): the orchestrator marked the question read without answering it."""
    return {
        "status": "dismissed", "question_id": question_id,
        "note": "the orchestrator dismissed your question without an answer; no answer will come. "
                "Carry on with your best judgement, or ask again with more context.",
    }


def _session_ended(question_id: str) -> dict:
    """B2 (fix step F): the asking session's token was revoked (a relaunch or a stop) while it
    waited. Nothing is marked read: an answer goes to the session that is live now, as mail."""
    return {
        "status": "session_ended", "question_id": question_id,
        "note": "this session ended while it waited; the answer goes to the worker's current session as mail",
    }


def _question_dismissed(ctx: CallContext, question_id: str) -> bool:
    """The caller's question was marked read (it has no reply: the caller checked that first)."""
    mails = ledger.list_mail(ctx.run_id, ORCHESTRATOR, from_=ctx.agent_id, runs_root=ctx.runs_root)
    question = next((m for m in mails if m.id == question_id), None)
    return question is not None and question.read_at is not None


def _ask_orchestrator(ctx: CallContext, args: dict) -> dict:
    """Decision 10 (an earlier bot project's contracts: never hangs, busy at once, one question in flight).

    1. Refused while this worker has a question to the orchestrator still unread; nothing filed.
    2. `scheduler.orchestrator_queue`: no orchestrator attached -> `{"status": "unavailable"}`;
       attached, busy and with undelivered mail already waiting -> `{"status": "busy",
       "waiting": N}`. Both at once, nothing filed, and nothing recorded under the request id (a
       retry is decided again).
    3. Otherwise the question is filed (kind question, recorded with its request id), a waiter
       is registered, the ledger is checked for a reply that landed between the filing and the
       registering, and the question is delivered (a turn for the orchestrator). The ask waits
       up to its timeout: answered -> `{"status": "answered", "question_id", "answer",
       "reply_id"}` with the reply marked read; otherwise `{"status": "timeout", "question_id"}`
       and the answer arrives later as mail, with a turn. `shutdown()` releases it as a timeout.

    Fix step F: the waiter carries this session's token (B2). When the token is revoked while
    the ask waits (an urgent redirect's relaunch, a stop), the ask ends at once as
    `session_ended`; an answer then goes to the live session as a turn, and this ask never marks
    it read. When the orchestrator marks the question read without answering (N1), the ask ends
    at once as `dismissed`, promising no mail.
    """
    service = ctx.service
    timeout = service.ask_timeout(args.get("timeout_sec"))
    with service._ask_file_lock:
        pending = _pending_question(ctx)
        if pending is not None:
            return {
                "refused": f"your question {pending.id} is still waiting for an answer; the answer "
                           "will arrive as mail",
            }
        queue = ctx.scheduler.orchestrator_queue(ctx.run_id)
        if not queue.get("attached"):
            ctx.record = False
            return {
                "status": "unavailable",
                "note": "no orchestrator session is running; use mail_orchestrator, or ask later",
            }
        waiting = int(queue.get("waiting") or 0)
        if queue.get("busy") and waiting >= 1:
            ctx.record = False
            return {
                "status": "busy", "waiting": waiting,
                "note": "the orchestrator is busy with turns already queued; use mail_orchestrator "
                        "instead, or ask later",
            }
        question = _file(
            ctx, ORCHESTRATOR, "question", args["question"],
            result=lambda mail: {"status": "asked", "question_id": mail.id},
        )
        if isinstance(question, dict):
            return question
        waiter = service.register_ask(ctx.run_id, question.id, ctx.token)
    try:
        # An answer that landed between the filing and the registering found no waiter and was
        # delivered as mail instead: the ledger has it. A dismissal in that window too (N1).
        reply = _find_reply(ctx, ctx.agent_id, question.id)
        if reply is None:
            if _question_dismissed(ctx, question.id):
                return _dismissed(question.id)
            _deliver(ctx, ORCHESTRATOR)
            reply = service.await_answer(ctx.run_id, question.id, waiter, timeout)
    finally:
        service.unregister_ask(ctx.run_id, question.id, waiter)
    if reply is not None:
        if not service.token_alive(ctx.token):
            # B2: handed over just as this session ended. Not marked read; the live session gets
            # it as a turn (`deliver` sends only what isn't delivered yet).
            _deliver(ctx, ctx.agent_id)
            return _session_ended(question.id)
        return _answered(ctx, question.id, reply)
    if waiter.get("dismissed"):
        return _dismissed(question.id)
    if waiter.get("ended"):
        return _session_ended(question.id)
    return _timed_out(question.id)


def _ask_replayed(ctx: CallContext, recorded: dict) -> dict:
    """A replayed ask doesn't ask or wait again: it reports the question's state now -- answered
    (the reply marked read) or still waiting (the answer will arrive as mail)."""
    question_id = recorded.get("question_id")
    if not question_id:
        return recorded
    reply = _find_reply(ctx, ctx.agent_id, question_id)
    if reply is not None:
        return _answered(ctx, question_id, reply)
    return _dismissed(question_id) if _question_dismissed(ctx, question_id) else _timed_out(question_id)


def _answer(ctx: CallContext, args: dict) -> dict:
    """Decision 10; fix step F (S4). The question must be a `question` mail to the orchestrator,
    from a worker of this run that isn't terminal, still unread. One ledger transaction
    (`ledger.file_answer`) files the `reply` with `in_reply_to` set, marks the question read by
    a compare-and-set on `read_at IS NULL` and records the request id: of two concurrent answers
    exactly one files a reply, and the other is refused ("already answered or marked read").
    Only after that commits is the reply handed to the waiting ask, or else delivered (a turn
    for the worker)."""
    question_id = args["question_id"].strip()
    filed = ledger.file_answer(
        ctx.run_id, question_id, args["text"],
        trigger_delivery_id=ctx.scheduler.current_trigger(ctx.run_id, ctx.agent_id),
        request_id=ctx.request_id, request_kind=ctx.request_kind,
        request_result=lambda mail: {"answered": question_id, "reply_id": mail.id, "to": mail.to},
        runs_root=ctx.runs_root,
    )
    if isinstance(filed, ledger.MailRefusal):
        return {"refused": filed.reason}
    return _finish_answer(ctx, question_id, filed, filed.to, mark_question=False)


def _finish_answer(ctx: CallContext, question_id: str, reply, to: str, *, mark_question: bool = True) -> dict:
    """`answer`'s hand-off, idempotent, so a replay can run it again after a crash: the reply
    handed to the ask waiting on it (only while that ask's session is live, B2), or else
    `deliver(run, worker)` (which delivers only mail not yet delivered). A replay
    (`mark_question`) also marks the question read, for a ledger from before fix step F S4,
    where the reply and the mark were two writes."""
    if mark_question:
        try:
            _mark_read_once(ctx, ORCHESTRATOR, question_id)
        except ledger.LedgerError as e:
            log.warning("tools: marking question %s read: %s", question_id, e)
    if not ctx.service.hand_answer(ctx.run_id, question_id, reply):
        _deliver(ctx, to)
    return {"answered": question_id, "reply_id": reply.id, "to": to}


def _answer_replayed(ctx: CallContext, recorded: dict) -> dict:
    question_id, reply_id, to = recorded.get("answered"), recorded.get("reply_id"), recorded.get("to")
    if not (question_id and reply_id and to):
        return recorded
    reply = next((m for m in ledger.list_mail(ctx.run_id, to, runs_root=ctx.runs_root) if m.id == reply_id), None)
    if reply is None:
        return recorded
    return _finish_answer(ctx, question_id, reply, to)


# =========================================================================================
# Step T3: the task store, workers, decisions, chores and the run (decisions 11-13)
# =========================================================================================
#
# Each calls the existing scheduler or planner API; none reimplements it. Which of them record
# their request id in their own transaction, and what a replay does for the rest, is listed in the
# module docstring (step 4). `PlannerError`/`LedgerError` become refusals (`_run_handler`).

_TOOL = TransitionSource.TOOL


def _repo_root(ctx: CallContext) -> str:
    """The run's recorded repository, which the task store checks `touches` against."""
    run = ledger.get_run(ctx.run_id, runs_root=ctx.runs_root)
    if not run.repo:
        raise planner.PlannerError(f"run {ctx.run_id} has no repo recorded, so touches can't be checked")
    return run.repo


def _added(records) -> dict:
    return {"added": dict(records.label_map), "tasks": [_task_row(t) for t in records]}


def _plan_add(ctx: CallContext, args: dict) -> dict:
    """`planner.add_tasks` with the run's repo: `{"added": {label: task id}, "tasks": [rows]}`.
    The request id is recorded in the batch's own transaction (#038 O5b decision 10): a replay,
    crash window or not, adds nothing and returns the recorded result."""
    records = planner.add_tasks(
        ctx.run_id, args["tasks"], repo_root=_repo_root(ctx),
        request_id=ctx.request_id, request_kind=ctx.request_kind, request_result=_added,
        runs_root=ctx.runs_root,
    )
    return _added(records)


def _plan_amend(ctx: CallContext, args: dict) -> dict:
    """`planner.amend_task`. On an IN_PROGRESS task, `touches` goes to `planner.widen_scope`
    instead (plan Q4: the orchestrator widens a live worker's scope), with the `note` in the
    same transaction -- one dated amendment and one mail, all or nothing (fix step F, S2);
    `depends_on` stays PENDING-only. An amendment to an IN_PROGRESS task is mailed to its worker
    (read at its next turn; not delivered). The request id is recorded in the amendment's own
    transaction (S3)."""
    task_id = args["task_id"].strip()
    note, depends_on, touches = args.get("note"), args.get("depends_on"), args.get("touches")
    if note is None and depends_on is None and touches is None:
        return {"refused": "plan_amend needs a note, depends_on or touches"}
    task = planner.get_task(ctx.run_id, task_id, runs_root=ctx.runs_root)
    trigger = ctx.scheduler.current_trigger(ctx.run_id, ORCHESTRATOR)
    if touches is not None and task.status == TaskStatus.IN_PROGRESS:
        if depends_on is not None:
            return {"refused": f"{task_id} is in progress; depends_on can only be amended on a pending task"}
        updated = planner.widen_scope(
            ctx.run_id, task_id, list(touches), repo_root=_repo_root(ctx), note=note, trigger_delivery_id=trigger,
            request_id=ctx.request_id, request_kind=ctx.request_kind,
            request_result=lambda task, mail: {"amended": task_id, "widened": True, "task": _task_row(task)},
            runs_root=ctx.runs_root,
        )
        return {"amended": task_id, "widened": True, "task": _task_row(updated)}
    updated = planner.amend_task(
        ctx.run_id, task_id, note=note, depends_on=depends_on, touches=touches,
        repo_root=_repo_root(ctx) if touches is not None else None, trigger_delivery_id=trigger,
        request_id=ctx.request_id, request_kind=ctx.request_kind,
        request_result=lambda task, mail: {"amended": task_id, "widened": False, "task": _task_row(task)},
        runs_root=ctx.runs_root,
    )
    return {"amended": task_id, "widened": False, "task": _task_row(updated)}


def _plan_cancel(ctx: CallContext, args: dict) -> dict:
    """`planner.cancel_task`: PENDING only (plan Q11); an IN_PROGRESS task is refused with a
    pointer to stop_worker."""
    task = planner.cancel_task(ctx.run_id, args["task_id"].strip(), reason=args["reason"], runs_root=ctx.runs_root)
    return {"cancelled": task.id}


def _plan_retry(ctx: CallContext, args: dict) -> dict:
    """`planner.retry_task`: a new task with `retry_of`."""
    failed_id = args["failed_id"].strip()
    retry = planner.retry_task(ctx.run_id, failed_id, note=args.get("note"), runs_root=ctx.runs_root)
    return {"retry": retry.id, "retry_of": failed_id, "task": _task_row(retry)}


def _spawn_worker(ctx: CallContext, args: dict) -> dict:
    """`scheduler.spawn`, with the namespaced request id (recorded inside the spawn's own
    compare-and-set): `{"worker_id", "state": "starting"}`."""
    return ctx.scheduler.spawn(
        ctx.run_id, [t.strip() for t in args["task_ids"]], engine=args.get("engine"),
        brief=args.get("brief", ""), request_id=ctx.request_id,
    )


def _spawn_replayed(ctx: CallContext, recorded: dict) -> dict:
    """A replayed spawn starts nothing; it reports the worker it started, as it is now."""
    worker_id = recorded.get("worker_id")
    if not worker_id:
        return recorded
    worker = ledger.get_worker(ctx.run_id, worker_id, runs_root=ctx.runs_root)
    return {"worker_id": worker_id, "state": worker.state.value}


def _stop_worker(ctx: CallContext, args: dict) -> dict:
    """`scheduler.stop_worker(source=tool)`: its whole task set cancelled (Q11); deferred while
    closing, moot while finishing."""
    return ctx.scheduler.stop_worker(ctx.run_id, args["worker_id"].strip(), source=_TOOL, reason=args["reason"])


def _rebrief(ctx: CallContext, args: dict) -> dict:
    """`scheduler.rebrief`, for an INTERRUPTED worker."""
    return ctx.scheduler.rebrief(ctx.run_id, args["worker_id"].strip(), args.get("note", ""))


def _approve_result(ctx: CallContext, args: dict) -> dict:
    """`scheduler.approve_result`: the worker must be WORKING; approving twice is "already"."""
    worker_id = args["worker_id"].strip()
    return ctx.scheduler.approve_result(
        ctx.run_id, worker_id, args.get("note", ""),
        request_id=ctx.request_id, request_kind=ctx.request_kind,
        request_result=lambda record, mail: {"approved": worker_id, "mailed": mail.id},
    )


def _redirect(ctx: CallContext, args: dict) -> dict:
    """`scheduler.redirect`, which also clears the worker's approval, urgent or not. Its request
    id is recorded in the redirect mail's own transaction (fix step F, S3): a replay, urgent or
    not, returns the recorded `{"mailed", "urgent"}` and neither files, relaunches nor delivers
    again."""
    urgent = bool(args.get("urgent", False))
    return ctx.scheduler.redirect(
        ctx.run_id, args["worker_id"].strip(), args["text"], urgent=urgent,
        request_id=ctx.request_id, request_kind=ctx.request_kind,
        request_result=lambda mail: {"mailed": mail.id, "urgent": urgent},
    )


def _retry_close(ctx: CallContext, args: dict) -> dict:
    """`scheduler.retry_close`, never with `allow_protected` (Q10: only the user's path passes
    it). It re-drives a close that returned awaiting_user or awaiting_lock (`{"closing"}`), or
    recovers a worker left CLOSING with no close in flight (`{"recovering"}`); either way the
    outcome is a notice."""
    return ctx.scheduler.retry_close(ctx.run_id, args["worker_id"].strip())


def _notify_user(ctx: CallContext, args: dict) -> dict:
    """`ledger.notify` at `urgency` (info, attention or urgent). The toast rate cap is O7's."""
    record = ledger.notify(ctx.run_id, args["text"], urgency=args.get("urgency", "info"), runs_root=ctx.runs_root)
    return {"notified": record.id, "urgency": record.urgency}


def _open_chore(ctx: CallContext, args: dict) -> dict:
    """`scheduler.open_chore`: `{"chore_id", "path", "branch"}` within `open_chore_wait_sec`,
    else `{"pending": true}` with the result as a notice."""
    return ctx.scheduler.open_chore(ctx.run_id, args["purpose"])


def _close_chore(ctx: CallContext, args: dict) -> dict:
    """`scheduler.close_chore`: `{"closing"}` at once; the outcome is a notice."""
    return ctx.scheduler.close_chore(ctx.run_id, args["chore_id"].strip())


def _end_run(ctx: CallContext, args: dict) -> dict:
    """`scheduler.end_run`: refused while anything in the run is live."""
    return ctx.scheduler.end_run(ctx.run_id, failed=bool(args.get("failed", False)), reason=args.get("reason", ""))


def _finish_task(ctx: CallContext, args: dict) -> dict:
    """The worker's `finish_task`: `scheduler.finish(require_approval=True)`. `{"closing"}` at
    once and the outcome as the worker's next turn; refused before the orchestrator's approval."""
    return ctx.scheduler.finish(ctx.run_id, ctx.agent_id, require_approval=True)


# =========================================================================================
# run_command: AGY's shell (#038 O5b decision 8)
# =========================================================================================
#
# Claude's shell is its Bash tool, checked by the PreToolUse hook; AGY has no native shell grant,
# so its workers run commands through this tool. The policy (`policy.check_command`) is the same
# one the hook asks, with the worker's worktree (from its ledger record) as the only root. What
# runs is exactly `verdict.argv`, the tokens the verdict was decided on: no shell and no
# re-parsing. The program is found on PATH alone, skipping `.`, relative entries and any entry
# inside the worker's folder, and run by its absolute path, so a `git.exe` or `git.bat` planted in
# the worktree never runs under an allowed name (CreateProcess would otherwise search the parent's
# current directory first). On Windows only a real `.exe` runs: a batch file goes through
# cmd.exe, which parses its arguments again.

# The longest a command may run, whatever the config says: the kill and the reply still fit the
# spec's 145 s, and the bridge's 150 s.
RUN_COMMAND_TIMEOUT_CAP_SEC = RUN_COMMAND_TIMEOUT_SEC - 10
# After a timeout, how long run_argv waits for the killed process to exit; then, either way, how
# long it waits for the output readers to reach the end of both pipes (a grandchild can hold them
# open). The cap plus both waits stays under the bridge's wait for the call (fix step F, N4).
RUN_KILL_WAIT_SEC = 5.0
RUN_DRAIN_WAIT_SEC = 5.0
# run_argv keeps each stream's tail only (fix step F, N1): this much beyond what cap_output keeps.
RUN_OUTPUT_MARGIN_CHARS = 1_024
_READ_CHUNK = 65_536
_CREATE_NO_WINDOW = 0x08000000
DENIAL_DETAIL_CHARS = 120


@dataclass(frozen=True)
class CommandOutcome:
    """What one command did: its exit code (None when killed), each stream's output (its tail,
    after `stdout_cut` / `stderr_cut` earlier characters were dropped while reading), and whether
    its timeout killed it."""

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    stdout_cut: int = 0
    stderr_cut: int = 0


class _TailReader:
    """Reads one pipe to its end on a daemon thread, decoding UTF-8 (bad bytes replaced), and
    keeps only the last `keep` characters and the count of those dropped before them."""

    def __init__(self, pipe, keep: int, name: str):
        self._pipe = pipe
        self._keep = max(0, int(keep))
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._lock = threading.Lock()
        self._text = ""
        self._cut = 0
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()

    def _add(self, text: str) -> None:
        with self._lock:
            self._text += text
            if len(self._text) > 2 * self._keep + _READ_CHUNK:
                self._trim()

    def _trim(self) -> None:
        extra = len(self._text) - self._keep
        if extra > 0:
            self._cut += extra
            self._text = self._text[extra:]

    def _run(self) -> None:
        read = getattr(self._pipe, "read1", self._pipe.read)
        try:
            while True:
                chunk = read(_READ_CHUNK)
                if not chunk:
                    break
                self._add(self._decoder.decode(chunk))
            self._add(self._decoder.decode(b"", final=True))
        except (OSError, ValueError):  # the pipe was closed under us
            pass

    def result(self) -> tuple[str, int]:
        """(the kept tail, the characters dropped before it), as of now."""
        with self._lock:
            self._trim()
            return self._text, self._cut


def run_argv(
    argv: Sequence[str], *, cwd: str, env: dict, timeout: float, keep_chars: int | None = None,
) -> CommandOutcome:
    """Runs `argv` (argv[0] an absolute path) with no shell, no stdin and no window, in `cwd` with
    exactly `env`. Past `timeout` seconds its process tree is killed (`worktree._kill_tree`) and
    `timed_out` is True. Each stream is read as it comes and only its last `keep_chars`
    characters are kept (default: the config's run_command_output_chars plus a margin), with the
    count of those dropped; the readers get RUN_DRAIN_WAIT_SEC after the process ends."""
    from src.orchestration.worktree import _kill_tree

    if keep_chars is None:
        keep_chars = int(ORCHESTRATION_CONFIG.run_command_output_chars) + RUN_OUTPUT_MARGIN_CHARS
    proc = subprocess.Popen(
        list(argv), shell=False, cwd=cwd, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        start_new_session=(os.name != "nt"),
    )
    readers = (_TailReader(proc.stdout, keep_chars, "run-argv-stdout"),
               _TailReader(proc.stderr, keep_chars, "run-argv-stderr"))
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            proc.wait(timeout=RUN_KILL_WAIT_SEC)
        except subprocess.TimeoutExpired:
            pass
    drain_until = time.monotonic() + RUN_DRAIN_WAIT_SEC
    for reader in readers:
        reader.thread.join(max(0.0, drain_until - time.monotonic()))
    (out, out_cut), (err, err_cut) = (r.result() for r in readers)
    for reader, pipe in zip(readers, (proc.stdout, proc.stderr)):
        if not reader.thread.is_alive():  # a reader still blocked keeps its pipe; it ends with the pipe
            try:
                pipe.close()
            except OSError:
                pass
    return CommandOutcome(None if timed_out else proc.returncode, out, err, timed_out, out_cut, err_cut)


def command_env(environ=None) -> dict:
    """The app's environment minus every `SC_*` variable (an agent token among them), plus
    `GIT_TERMINAL_PROMPT=0`, so git never waits for a password, and #038 O6
    `GIT_OPTIONAL_LOCKS=0`, so a `git status` never takes the tree's `index.lock` (the
    orchestrator's reads run in the primary tree)."""
    environ = os.environ if environ is None else environ
    env = {k: v for k, v in environ.items() if not k.upper().startswith("SC_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _pathext() -> list[str]:
    raw = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    return [e.strip().lower() for e in raw.split(";") if e.strip()]


def resolve_executable(name: str, roots: Sequence[str], *, path: str | None = None) -> tuple[str | None, str]:
    """`(absolute path, "")` for the program `name` on PATH (`path`, default the app's), or
    `(None, why)`. A PATH entry that is `.`, relative, or inside a root is skipped, and so is a
    match that resolves into a root. On Windows the first match (PATH order, then PATHEXT order)
    must be a `.exe`: a `.bat`, `.cmd`, `.ps1` or anything else is refused, naming it."""
    if not name or "/" in name or "\\" in name or os.path.isabs(name):
        return None, f"`{name}` isn't available on this machine: name a program without a path."
    search = os.environ.get("PATH", "") if path is None else path
    windows = os.name == "nt"
    lower = name.lower()
    if windows:
        extensions = _pathext() + [".ps1"]
        has_extension = any(lower.endswith(e) for e in extensions)
        candidates = [name] if has_extension else [name + e for e in extensions]
    else:
        candidates = [name]
    for entry in search.split(os.pathsep):
        folder = entry.strip().strip('"')
        if not folder or folder == "." or not os.path.isabs(folder):
            continue
        if policy.path_inside(folder, roots):
            continue
        for candidate in candidates:
            full = os.path.join(folder, candidate)
            if not os.path.isfile(full) or policy.path_inside(full, roots):
                continue
            if windows and not full.lower().endswith(".exe"):
                return None, (
                    f"`{name}` isn't available on this machine as a program: the first match on PATH "
                    f"is {os.path.basename(full)}, a batch or script file, and only real executables "
                    "(.exe) run here, since a batch file would parse the arguments again."
                )
            if not windows and not os.access(full, os.X_OK):
                continue
            return os.path.abspath(full), ""
    return None, f"`{name}` isn't available on this machine."


def _tail(text: str, keep: int, cut: int = 0) -> str:
    """`text`'s last `keep` characters, after a line saying how much was cut (`cut` characters
    were already dropped before `text`)."""
    keep = max(0, keep)
    drop = max(0, len(text) - keep)
    if not drop and not cut:
        return text
    return f"[... {cut + drop:,} earlier characters cut ...]\n" + text[drop:]


def cap_output(stdout: str, stderr: str, cap: int, *, stdout_cut: int = 0, stderr_cut: int = 0) -> tuple[str, str]:
    """Both streams' tails within `cap` characters together (the cut notes aside): each gets
    half, and a stream that needs less leaves the rest to the other. `stdout_cut` / `stderr_cut`
    count characters already dropped before each (run_argv keeps tails only); the cut notes
    include them."""
    cap = max(0, int(cap))
    n_out, n_err = len(stdout) + stdout_cut, len(stderr) + stderr_cut
    if n_out + n_err <= cap:
        return stdout, stderr
    half = cap // 2
    if n_out <= half:
        return stdout, _tail(stderr, cap - n_out, stderr_cut)
    if n_err <= half:
        return _tail(stdout, cap - n_err, stdout_cut), stderr
    return _tail(stdout, cap - half, stdout_cut), _tail(stderr, half, stderr_cut)


def _record_denial(ctx: CallContext, detail: str) -> None:
    """The work-log event a denied run_command leaves (decision 7), in WorkerSession's form:
    "<wid> was denied run_command: <the reason, 120 chars>" (the orchestrator's: "orchestrator
    was denied run_command: …", with no worker id)."""
    text = f"{ctx.agent_id} was denied run_command"
    detail = (detail or "").strip()
    if detail:
        text += f": {detail[:DENIAL_DETAIL_CHARS]}"
    try:
        if ctx.identity.role == ORCHESTRATOR:
            ledger.append_event(ctx.run_id, "tool", text, runs_root=ctx.runs_root)
            return
        worker = ledger.get_worker(ctx.run_id, ctx.agent_id, runs_root=ctx.runs_root)
        task_id = worker.task_ids[0] if len(worker.task_ids) == 1 else None
        ledger.append_event(ctx.run_id, "tool", text, task_id=task_id, worker_id=ctx.agent_id, runs_root=ctx.runs_root)
    except ledger.LedgerError as e:
        log.warning("tools: %s's run_command denial wasn't recorded: %s", ctx.agent_id, e)


def _worker_command_place(ctx: CallContext, args: dict) -> dict | tuple[list[str], list[str], str]:
    """A worker's (roots, read_roots, cwd) for run_command, or a refusal. The roots are its
    worktree from its ledger record, never the arguments; `cwd` is relative to it."""
    worker = ledger.get_worker(ctx.run_id, ctx.agent_id, runs_root=ctx.runs_root)
    if worker.state == WorkerState.CLOSING:
        return {"refused": "your work is being closed; no command runs now. Wait for the close's outcome."}
    if worker.state != WorkerState.WORKING:
        return {"refused": f"you are {worker.state.value}; commands run only while you are working"}
    if not worker.worktree_path:
        return {"refused": "you have no worktree, so no command can run"}
    root = os.path.abspath(worker.worktree_path)
    roots = [root]

    rel = (args.get("cwd") or "").strip() or "."
    if os.path.isabs(rel) or rel.startswith(("/", "\\")) or (len(rel) > 1 and rel[1] == ":"):
        return {"refused": "cwd must be a folder relative to your worktree's root, e.g. src/app"}
    cwd = os.path.normpath(os.path.join(root, rel))
    if not policy.path_inside(cwd, roots, on_error=False):
        reason = policy.deny_reason(f"The folder `{rel}` is outside your worktree; run commands from inside it.")
        _record_denial(ctx, reason)
        return {"refused": reason}
    if not os.path.isdir(cwd):
        return {"refused": f"`{rel}` isn't a folder in your worktree"}
    return roots, [], cwd


def _orchestrator_command_place(ctx: CallContext, args: dict) -> dict | tuple[list[str], list[str], str]:
    """#038 O6 decision 7: the orchestrator's (roots, read_roots, cwd) for run_command, or a
    refusal. The folders come from `orchestrator.orchestrator_roots` at the call (the run's record
    and git's open chores), never from the arguments. `cwd` is relative to its workspace (the
    default) or absolute; either way `check_command` confines it (read-class commands may also
    run in a read root)."""
    from src.orchestration import orchestrator  # lazy: keeps this module's imports as they were

    run = ledger.get_run(ctx.run_id, runs_root=ctx.runs_root)
    if run.status != RunStatus.ACTIVE:
        return {"refused": f"the run is {run.status.value}; no command runs now"}
    roots = orchestrator.orchestrator_roots(
        run, runs_root=ctx.runs_root, worktree_root=getattr(ctx.scheduler, "worktree_root", None),
    )
    workspace = str(orchestrator.workspace_dir(run.run_id, runs_root=ctx.runs_root))
    given = (args.get("cwd") or "").strip() or "."
    cwd = os.path.normpath(os.path.join(os.path.abspath(workspace), given))
    if not policy.path_inside(cwd, [*roots.write, *roots.read], on_error=False):
        reason = policy.deny_reason(
            f"The folder `{given}` is outside your folders (your workspace, your open chores, the "
            "repository and your run's folders); run commands from inside one of them."
        )
        _record_denial(ctx, reason)
        return {"refused": reason}
    if not os.path.isdir(cwd):
        return {"refused": f"`{given}` isn't a folder"}
    return list(roots.write), list(roots.read), cwd


def _run_command(ctx: CallContext, args: dict) -> dict:
    """Decision 8. Refused (a result, not an HTTP error) when the worker isn't WORKING (CLOSING:
    "your work is being closed"), has no worktree, names a `cwd` outside it, or the policy denies
    the command, or the program isn't on PATH; a denial is also a work-log event. #038 O6
    (decision 7): the orchestrator's folders come from `orchestrator_roots` instead
    (`_orchestrator_command_place`). Otherwise runs `verdict.argv` and returns `{"exit_code",
    "stdout", "stderr", "timed_out"}`, the streams' tails within `run_command_output_chars`
    together."""
    place = (_orchestrator_command_place if ctx.identity.role == ORCHESTRATOR else _worker_command_place)(ctx, args)
    if isinstance(place, dict):
        return place
    roots, read_roots, cwd = place

    verdict = policy.check_command(args["command"], roots=roots, cwd=cwd, read_roots=read_roots)
    if not verdict.allowed:
        _record_denial(ctx, verdict.reason)
        return {"refused": verdict.reason}

    # The program is never looked up inside any of the caller's folders, readable ones included.
    exe, why = resolve_executable(verdict.argv[0], [*roots, *read_roots])
    if exe is None:
        _record_denial(ctx, why)
        return {"refused": why}
    is_msys = os.path.isfile(os.path.join(os.path.dirname(exe), "msys-2.0.dll"))
    if is_msys:
        for arg in verdict.argv[1:]:
            if arg.startswith("@"):
                reason = policy.deny_reason(
                    f"`{policy._short(arg)}`: an argument starting with @ is read as a file of arguments "
                    "by this program; quote it differently or use a path."
                )
                _record_denial(ctx, reason)
                return {"refused": reason}

    limit = max(1, min(int(ctx.config.run_command_timeout_sec), RUN_COMMAND_TIMEOUT_CAP_SEC))
    requested = args.get("timeout_sec")
    timeout = limit if requested is None else max(1, min(int(requested), limit))
    env = command_env()
    if is_msys:
        old_msys = env.get("MSYS")
        env["MSYS"] = f"{old_msys} noglob" if old_msys else "noglob"
    try:
        outcome = ctx.service.command_runner(
            [exe, *verdict.argv[1:]], cwd=cwd, env=env, timeout=timeout,
            keep_chars=int(ctx.config.run_command_output_chars) + RUN_OUTPUT_MARGIN_CHARS,
        )
    except OSError as e:
        return {"refused": f"`{verdict.argv[0]}` couldn't be started: {e.strerror or type(e).__name__}"}
    stdout, stderr = cap_output(
        outcome.stdout or "", outcome.stderr or "", ctx.config.run_command_output_chars,
        stdout_cut=int(outcome.stdout_cut or 0), stderr_cut=int(outcome.stderr_cut or 0),
    )
    return {"exit_code": outcome.exit_code, "stdout": stdout, "stderr": stderr, "timed_out": bool(outcome.timed_out)}


_DEFAULT_HANDLERS: dict[str, Handler] = {
    "list_workers": _list_workers,
    "plan_list": _plan_list,
    # step T2: messaging
    "tell": _tell,
    "mail": _mail,
    "answer": _answer,
    "read_mail": _read_mail,
    "mark_mail_read": _mark_mail_read,
    "tell_orchestrator": _tell_orchestrator,
    "ask_orchestrator": _ask_orchestrator,
    "mail_orchestrator": _mail_orchestrator,
    "report_progress": _report_progress,
    "report_done": _report_done,
    # step T3: the task store, workers, decisions, chores, the run
    "plan_add": _plan_add,
    "plan_amend": _plan_amend,
    "plan_cancel": _plan_cancel,
    "plan_retry": _plan_retry,
    "spawn_worker": _spawn_worker,
    "stop_worker": _stop_worker,
    "rebrief": _rebrief,
    "approve_result": _approve_result,
    "redirect": _redirect,
    "retry_close": _retry_close,
    "notify_user": _notify_user,
    "open_chore": _open_chore,
    "close_chore": _close_chore,
    "end_run": _end_run,
    "finish_task": _finish_task,
    # #038 O5b: AGY's shell
    "run_command": _run_command,
}

# Replay hooks: `hook(ctx, recorded_result) -> result` for a replayed request id (`_replay`).
_REPLAY_HOOKS: dict[str, Callable[[CallContext, dict], dict]] = {
    "answer": _answer_replayed,
    "ask_orchestrator": _ask_replayed,
    "spawn_worker": _spawn_replayed,
}

# Every catalogued tool has its handler (NOT_IMPLEMENTED stays only as `_execute`'s guard).
if set(_DEFAULT_HANDLERS) != {s.name for s in tools_for_role(ORCHESTRATOR) + tools_for_role(WORKER)}:
    raise RuntimeError("mcp_tools: the handlers and the tool catalogue disagree")
