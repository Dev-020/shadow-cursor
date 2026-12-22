"""The middle-man's tool service (#063 MM5a step 2; brief decisions 1, 2, 4, 7).

A small service of its own, Qt-free, that answers the bridge's `/mm/tools` and `/mm/call`. It is
**not** the orchestration `ToolService`: it doesn't use `orchestration.identity.TokenRegistry`,
`orchestration.mcp_tools`, `orchestration.tool_specs`, the scheduler or the ledger (nothing here imports
them; a test checks it in a subprocess), because those resolve every call to a run, and the middle-man
has no run (plan §2 "The session's base"). So a middle-man token is unknown to the orchestration
service and an orchestration token is unknown here: each side answers the other's token with 401.

**One token per session.** `open_session(engine, access, on_refusal)` returns a new
`secrets.token_urlsafe(32)` bound to that engine and that `ReadAccess`, or `None` when the catalogue
(the `specs` this service was built with) has no tool for the engine. `close_session(token)` makes it
stop resolving; it is safe to call twice, with an unknown token and with `None`. Tokens live in memory
only. After `shutdown()` nothing resolves and `open_session` raises `ToolServiceClosed`.

**Tokens are secrets.** No repr of the service or of a session record holds one, no exception raised
here carries one, no log record names one, and no result holds one. The token is the key of the
registry and nothing else.

**A call whose session closes while it runs** is not cut off: the token stopped resolving for new
calls the moment the session closed, and the running call finishes on the executor and returns its
result. Its refusal, if any, is not delivered to `on_refusal` any more (the session is gone, so there is
no turn to tell); the host closes the token before it reports the session's end.

**A call** (`call`, or `start_call` on the service's executor for the bridge): the token resolves to its
session (401 otherwise), the tool must be in the catalogue (404) and be one the session's engine has
(403), the arguments must pass `tools.validate_args` (422); then the handler runs on the session's
`ReadAccess`. A path the read rules refuse (`files.Refused`) is a **result**, `{"refused": "<reason
line>"}`, never an error, and nothing else goes in it (no path, no hint that the path exists); the
session's `on_refusal(tool, detail)` is called once, outside any lock, with `detail` the path as asked
for, stripped and cut to `DENIAL_DETAIL_CHARS`. An `on_refusal` that raises is logged (its type only)
and doesn't touch the call. `body.request_id` is accepted by the route and ignored (decision 7: replay
matters only for a tool that changes something, and none here does).

Calls run on the service's own executor (4 threads); the service never holds its lock while a handler,
a callback or the executor runs.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

from . import files
from .access import ReadAccess
from .tools import TOOL_SPECS, InvalidArguments as ArgumentError, ToolSpec, validate_args

_log = logging.getLogger(__name__)

# What a refusal's detail is cut to. The same number as `src.orchestration.worker.DENIAL_DETAIL_CHARS`,
# which the session cuts a denial to; defined here because worker.py would pull in the ledger and the
# scheduler (a test keeps the two equal).
DENIAL_DETAIL_CHARS = 120

# No call blocks the bridge longer than this (AGY ends an MCP call at 180 s); the same number as the
# orchestration service's `tool_call_hard_cap_sec`.
TOOL_CALL_HARD_CAP_SEC = 150.0
WAIT_MARGIN_SEC = 5.0
MAX_THREADS = 4

Handler = Callable[[ReadAccess, dict], dict]


class ToolServiceClosed(RuntimeError):
    """`open_session()` after `shutdown()`."""


# ---- errors the bridge answers with (a copy of the orchestration ones, on purpose) -----------------------


class ToolError(Exception):
    """A call refused before any handler ran. `status` is the HTTP status the bridge answers with;
    `body()` its JSON body. Never carries a token."""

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


# ---- the sessions --------------------------------------------------------------------------------------------


@dataclass
class _Session:
    """What a token stands for. Holds no token."""

    engine: str
    access: ReadAccess = field(repr=False)
    on_refusal: Callable[[str, str], None] | None = field(default=None, repr=False)
    look: Callable[[], dict] | None = field(default=None, repr=False)
    elevate: Callable[[dict], dict] | None = field(default=None, repr=False)
    artifacts: Callable[[str, dict], dict] | None = field(default=None, repr=False)
    closed: bool = False

    def __repr__(self) -> str:
        return f"_Session(engine={self.engine!r}, closed={self.closed})"


def _fetch_url(access: ReadAccess, args: dict) -> dict:
    from . import web

    return web.fetch_url(access, **args)


def _web_search(access: ReadAccess, args: dict) -> dict:
    from . import web

    return web.web_search(access, **args)


def _default_handlers() -> dict[str, Handler]:
    return {
        "list_files": lambda access, args: files.list_files(access, **args),
        "search_files": lambda access, args: files.search_files(access, **args),
        "fetch_url": _fetch_url,
        "web_search": _web_search,
        "read_file": lambda access, args: files.read_file(access, **args),
    }


class MiddlemanToolService:
    """`MiddlemanToolService(specs=TOOL_SPECS)`. `handlers` overrides or adds handlers by tool name,
    each `fn(access, args) -> dict` (tests). `max_threads` and `hard_cap_sec` are the executor's size and
    the longest the bridge waits."""

    def __init__(
        self,
        specs: tuple[ToolSpec, ...] | list[ToolSpec] = TOOL_SPECS,
        *,
        handlers: dict[str, Handler] | None = None,
        max_threads: int = MAX_THREADS,
        hard_cap_sec: float = TOOL_CALL_HARD_CAP_SEC,
    ):
        self._specs = tuple(specs)
        self._by_name = {spec.name: spec for spec in self._specs}
        self._handlers = {**_default_handlers(), **(handlers or {})}
        self._hard_cap_sec = float(hard_cap_sec)
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        self._open = True
        self._executor = ThreadPoolExecutor(max_workers=max_threads, thread_name_prefix="mm-tools")

    def __repr__(self) -> str:
        with self._lock:
            return f"MiddlemanToolService({len(self._sessions)} session(s){'' if self._open else ', shut down'})"

    # ---- sessions ------------------------------------------------------------------------------------------

    def open_session(
        self,
        engine: str | None,
        access: ReadAccess,
        on_refusal: Callable[[str, str], None] | None = None,
        look: Callable[[], dict] | None = None,
        elevate: Callable[[dict], dict] | None = None,
        artifacts: Callable[[str, dict], dict] | None = None,
    ) -> str | None:
        """A new token for a session on `engine` reading through `access`, or `None` when the
        catalogue has no tool for that engine (the session then gets no token and no MCP server).
        Raises `ToolServiceClosed` after `shutdown()`."""
        if not self._is_open():
            raise ToolServiceClosed("the middle-man's tool service is shut down")
        if not any(spec.serves(engine) for spec in self._specs):
            return None
        token = secrets.token_urlsafe(32)
        with self._lock:
            if not self._open:
                raise ToolServiceClosed("the middle-man's tool service is shut down")
            self._sessions[token] = _Session(
                engine=engine, access=access, on_refusal=on_refusal, look=look, elevate=elevate, artifacts=artifacts,
            )
        return token

    def close_session(self, token) -> None:
        """The token stops resolving. Safe twice, with an unknown token and with None."""
        if not isinstance(token, str):
            return
        with self._lock:
            session = self._sessions.pop(token, None)
            if session is not None:
                session.closed = True

    def _is_open(self) -> bool:
        with self._lock:
            return self._open

    def _resolve(self, token) -> _Session:
        """The token's session. Raises `Unauthorized` for a missing, unknown or closed token and after
        `shutdown()`; the message is the same for all of them and names no token."""
        session = None
        if isinstance(token, str):
            with self._lock:
                if self._open:
                    session = self._sessions.get(token)
        if session is None:
            raise Unauthorized("unknown or expired token")
        return session

    # ---- the catalogue for a token ---------------------------------------------------------------------------

    def tools_for(self, token) -> list[ToolSpec]:
        """The specs the token's engine gets, in catalogue order. Raises `Unauthorized`."""
        session = self._resolve(token)
        return [spec for spec in self._specs if spec.serves(session.engine)]

    def wait_sec(self, spec: ToolSpec | None) -> float:
        """How long the bridge waits for one call: `min(spec.timeout_sec + 5, the hard cap)`; the hard
        cap for the listing (`None`)."""
        if spec is None:
            return self._hard_cap_sec
        return min(float(spec.timeout_sec) + WAIT_MARGIN_SEC, self._hard_cap_sec)

    # ---- calls -------------------------------------------------------------------------------------------------

    def call(self, token, tool: str, args=None, request_id: str | None = None) -> dict:
        """One tool call on the caller's thread. Raises `ToolError` before any handler ran; returns the
        result otherwise, a refusal included. `request_id` is accepted and ignored."""
        session = self._resolve(token)
        spec = self._by_name.get(tool) if isinstance(tool, str) else None
        if spec is None:
            raise UnknownTool(f"unknown tool {str(tool)[:80]!r}")
        if not spec.serves(session.engine):
            raise Forbidden(f"{spec.name} is not a tool of this session's engine", engine=session.engine)
        try:
            checked = validate_args(spec, args)
        except ArgumentError as exc:
            raise InvalidArguments(str(exc), field=exc.field) from None
        if spec.name == "look":
            if "look" in self._handlers:
                handler = self._handlers["look"]
                try:
                    return handler(session.access, checked)
                except files.Refused as refusal:
                    return {"refused": refusal.reason}
                except ArgumentError as exc:
                    raise InvalidArguments(str(exc), field=exc.field) from None
            if session.look is None:
                return {"refused": "Screenshots aren't available in this session."}
            return session.look()
        if spec.name == "propose_elevation":
            if "propose_elevation" in self._handlers:
                handler = self._handlers["propose_elevation"]
                try:
                    return handler(session.access, checked)
                except files.Refused as refusal:
                    return {"refused": refusal.reason}
                except ArgumentError as exc:
                    raise InvalidArguments(str(exc), field=exc.field) from None
            if session.elevate is None:
                return {"refused": "Shadow Cursor's orchestrator isn't available. Tell the user it can't be handed over now."}
            return session.elevate(checked)
        if spec.name in ("create_artifact", "update_artifact", "list_artifacts", "read_artifact", "create_figure", "update_figure"):
            if spec.name in self._handlers:
                handler = self._handlers[spec.name]
                try:
                    return handler(session.access, checked)
                except files.Refused as refusal:
                    return {"refused": refusal.reason}
                except ArgumentError as exc:
                    raise InvalidArguments(str(exc), field=exc.field) from None
            if session.artifacts is None:
                return {"refused": "Artifacts aren't available in this session."}
            return session.artifacts(spec.name, checked)
        handler = self._handlers.get(spec.name)
        if handler is None:
            raise UnknownTool(f"unknown tool {spec.name!r}")
        try:
            return handler(session.access, checked)
        except files.Refused as refusal:
            self._tell_refusal(session, spec.name, refusal)
            return {"refused": refusal.reason}
        except ArgumentError as exc:  # a bad argument the schema can't say (a name with a folder part)
            raise InvalidArguments(str(exc), field=exc.field) from None

    def _tell_refusal(self, session: _Session, tool: str, refusal: files.Refused) -> None:
        """`on_refusal(tool, detail)` once, outside any lock, unless the session closed meanwhile; an
        `on_refusal` that raises is logged by type and ignored."""
        notify = session.on_refusal
        if notify is None or session.closed:
            return
        detail = (refusal.path or "").strip()[:DENIAL_DETAIL_CHARS]
        try:
            notify(tool, detail)
        except Exception as exc:  # noqa: BLE001 -- a listener's bug never fails the call
            _log.warning("middleman tools: the refusal callback for %s raised %s", tool, type(exc).__name__)

    def start_call(self, token, tool: str, args=None, request_id: str | None = None) -> tuple[Future, float]:
        """`call` on the service's executor, for the bridge: the future and how long to wait for it. The
        future raises `ToolError` for a call refused before its handler."""
        future = self.submit(self.call, token, tool, args, request_id)
        return future, self.wait_sec(self._by_name.get(tool) if isinstance(tool, str) else None)

    def submit(self, fn: Callable, *args) -> Future:
        """Runs `fn(*args)` on the executor. After `shutdown()` the future holds `Unauthorized` (nothing
        resolves any more)."""
        with self._lock:
            if self._open:
                return self._executor.submit(fn, *args)
        future: Future = Future()
        future.set_exception(Unauthorized("unknown or expired token"))
        return future

    def shutdown(self) -> None:
        """Every token stops resolving, new calls are refused and the executor stops without waiting
        for calls in flight. Safe twice."""
        with self._lock:
            if not self._open:
                return
            self._open = False
            for session in self._sessions.values():
                session.closed = True
            self._sessions.clear()
        self._executor.shutdown(wait=False)
