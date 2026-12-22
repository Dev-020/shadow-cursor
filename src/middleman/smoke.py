"""
The middle-man's command-line smoke tool (#063 MM1 step 5), for the user's live check:

    python -m src.middleman.smoke [--engine claude|agy] [--root DIR]... [--image FILE]
                                  [--idle-stop-sec N] [--no-tools] [--show-access] [--show-command]
                                  [PROMPT ...]

It drives the real `MiddlemanHost` and `MiddlemanSession` with no app and no window (it never
starts a QApplication). Each positional argument is one turn; with none, prompts are read from
standard input, one per line, until `/quit` or the end of the input.

What it prints, for a terminal:

- the answer as it streams, a line per tool call (`[tool]`), a marked line per refused read
  (`[DENIED]`), a line per screen look (`[LOOK]` or `[LOOK REFUSED]`), the context size after each turn (`[context]`), notices and status lines
  (`[notice]`, `[status]`), session start and end (`[session]`), a turn's error (`[error]`);
- at the end, the raw stream file's path (`Raw stream:`): every stdout line of the engine.

`--show-access` prints the roots and every denied path and exits; `--show-command` prints the
command line and the settings the engine would be given and exits (the settings are written to a
scratch folder and discarded: nothing in the real profile changes). Neither starts an engine.
No environment variable's value is ever printed.

**The app's tools (#063 MM5a, decision 21).** When the engine has tools (`tools.tool_names(engine)`:
`list_files`, `search_files` and `look` on AGY; `look` on Claude) and `--no-tools` isn't given,
the command serves them itself: a `MiddlemanToolService`, behind the bridge app with only that service,
on a free port of 127.0.0.1 that it binds with port 0 (so it never touches the app's 32123 and runs beside
the app), and the session is given that URL. A `[tools]` line names them and the private port. The server
and the service stop with the run on every way it ends. If the server doesn't come up the run stops
with a reason (exit 1) and doesn't run without the tools: `--no-tools` is how to run without them. A
refusal by a tool prints as a `[DENIED]` line, as an engine's own refusal does. `--no-tools`, and an
engine with no tools, run exactly as MM1 did: no service, no server, no token, no MCP config.
With tools, `--show-command` also prints the MCP server's config path, its command, and the names of the
environment variables it sets (never a value: the profile is rendered with a placeholder that no service
ever issued, and only names are printed), the one grant per tool and the deny rules, as this run's own
profile would have them. `--show-access` prints the roots and the denied paths only. No token is printed
anywhere.

Exit codes: 0 normal; 1 a refused start (a read rule it can't enforce, a start-check failure, not
signed in); 2 a bad argument or image; 130 Ctrl+C (the host is shut down cleanly first).
It uses the real %LOCALAPPDATA% when the user runs it.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import queue
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional

from src.config import (
    ENGINE_CONFIG, MIDDLEMAN_CONFIG, ORCHESTRATION_CONFIG, EngineConfig, MiddlemanConfig, OrchestrationConfig,
)
from src.engine_profiles import (
    AGENTS_LOGIN_COMMAND,
    AGENT_MCP_SERVER_NAME,
    claude_middleman_mcp_config_path,
    claude_middleman_settings_path,
    is_claude_not_logged_in,
    middleman_profile_dir,
    prepare_middleman_agy_profile,
    prepare_middleman_claude_profile,
)
from src.middleman.access import AccessError, ReadAccess, build_read_access
from src.middleman import host as host_module
from src.middleman.host import HOST_ENGINES, MiddlemanHost
from src.middleman.tools import tool_names
from src.pointing import ScreenCapture
from src.transcript import log_once

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130


class SmokeError(Exception):
    """A problem to report on one line, with the exit code it ends the run with."""

    def __init__(self, message: str, code: int = EXIT_USAGE):
        super().__init__(message)
        self.code = code


# ---- the terminal ------------------------------------------------------------------------------


class Console:
    """Thread-safe output: streamed text goes out as it arrives, and every marked line starts on a
    line of its own."""

    def __init__(self, out):
        self._out = out
        self._lock = threading.Lock()
        self._at_line_start = True

    def text(self, delta: str) -> None:
        if not delta:
            return
        with self._lock:
            self._out.write(delta)
            self._out.flush()
            self._at_line_start = delta.endswith("\n")

    def line(self, text: str = "") -> None:
        with self._lock:
            if not self._at_line_start:
                self._out.write("\n")
            self._out.write(text + "\n")
            self._out.flush()
            self._at_line_start = True

    def end_line(self) -> None:
        with self._lock:
            if not self._at_line_start:
                self._out.write("\n")
                self._out.flush()
                self._at_line_start = True


class Printer:
    """The host's listener: prints each event, and lets the runner wait for a turn to end."""

    def __init__(self, console: Console, config: MiddlemanConfig):
        self.console = console
        self.config = config
        self._lock = threading.Lock()
        self._turn_events: Dict[str, threading.Event] = {}
        self.results: Dict[str, Optional[str]] = {}  # exchange id -> the turn's error, if any
        self.raw_paths: List[str] = []
        self._streamed = False

    def expect(self, exchange_id: str) -> threading.Event:
        event = threading.Event()
        with self._lock:
            self._turn_events[exchange_id] = event
        return event

    def on_session_started(self, info):
        if info.get("raw_stream_path") and info["raw_stream_path"] not in self.raw_paths:
            self.raw_paths.append(info["raw_stream_path"])
        roots = ", ".join(info.get("roots") or []) or "none"
        effort = f", effort {info['effort']}" if info.get("effort") else ""
        self.console.line(f"[session] {info.get('engine')} / {info.get('model')}{effort}; reads: {roots}")

    def on_session_ended(self, reason):
        self.console.line(f"[session ended] {reason}")

    def on_turn_started(self, context):
        self._streamed = False
        self.console.line()
        self.console.line(f"> {context.prompt}" + ("  (with an image)" if context.capture else ""))

    def on_text(self, context, delta):
        self._streamed = True
        self.console.text(delta)

    def on_tool(self, context, name):
        self.console.line(f"[tool] {name}")

    def on_denial(self, context, tool, detail):
        self.console.line(f"[DENIED] {tool}" + (f": {detail}" if detail else ""))

    def on_status(self, context, text):
        self.console.line(f"[status] {text}")

    def on_context(self, tokens):
        limit = int(self.config.context_limit_tokens)
        share = f" ({tokens * 100 // limit}% of {limit:,})" if limit > 0 else ""
        self.console.line(f"[context] {tokens:,} tokens{share}")

    def on_notice(self, text):
        self.console.line(f"[notice] {text}")

    def on_look(self, context, capture, refused):
        if capture is not None:
            self.console.line(f"[LOOK] {capture.image_width}×{capture.image_height} {capture.path}")
        if refused is not None:
            self.console.line(f"[LOOK REFUSED] {refused}")

    def on_elevation(self, context, goal, notes, target, refused=None):
        if refused is not None:
            self.console.line(f"[ELEVATION REFUSED] {refused}")
        elif target is not None:
            mode = "add" if target.get("live_run_id") else "start"
            repo = target.get("repo", "")
            self.console.line(f"[ELEVATION] {mode} {repo}: {goal}")

    def on_artifact(self, context, record=None, refused=None):
        if refused is not None:
            self.console.line(f"[ARTIFACT REFUSED] {refused}")
        elif record is not None:
            if isinstance(record, str):
                self.console.line(f"[ARTIFACT REFUSED] {record}")
            elif getattr(record, "kind", None) == "figure":
                self.console.line(f"[FIGURE] {record.title} v{record.version} {record.path}")
            else:
                self.console.line(f"[ARTIFACT] {record.title} v{record.version} {record.path}")

    def on_figure(self, context, record=None, refused=None):
        if refused is not None:
            self.console.line(f"[FIGURE REFUSED] {refused}")
        elif record is not None:
            if isinstance(record, str):
                self.console.line(f"[FIGURE REFUSED] {record}")
            else:
                self.console.line(f"[FIGURE] {record.title} v{record.version} {record.path}")

    def on_turn_ended(self, context, text, error):
        if error:
            self.console.line(f"[error] {error}")
        elif text and not self._streamed:
            self.console.line(text)  # an answer that arrived without a stream
        else:
            self.console.end_line()
        with self._lock:
            self.results[context.exchange_id] = error
            event = self._turn_events.get(context.exchange_id)
        if event is not None:
            event.set()


# ---- the private tool server (#063 MM5a, decision 21) ---------------------------------------------------

TOOL_SERVER_WAIT_SEC = 10.0
TOOL_SERVER_STOP_SEC = 3.0  # how long `stop()` waits for the server's thread

# What a placeholder token looks like in the profile rendered for --show-command. No service ever issued
# it and it is never printed: only the names of the environment variables are.
SHOW_PLACEHOLDER_TOKEN = "placeholder-not-a-token"


class ToolServer:
    """The middle-man's tool service behind the bridge app with only that service, on a free port of
    127.0.0.1: the socket is bound here with port 0 and handed to uvicorn already bound, so nothing can take
    the port in between, and 32123 is never touched. `start()` returns the base URL once the server
    answers (a bounded wait; `SmokeError` if it never does); `stop()` ends the server and its thread,
    safe to call twice and after a failed start. The thread is a daemon: it can't keep the process alive."""

    def __init__(self, service, *, wait_sec: float = TOOL_SERVER_WAIT_SEC):
        self._service = service
        self._wait_sec = wait_sec
        self._socket = None
        self._server = None
        self._thread = None
        self.url = ""

    def start(self) -> str:
        try:
            import uvicorn

            from src.bridge import create_bridge_app

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._socket = sock
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            self.url = f"http://127.0.0.1:{port}"
            app = create_bridge_app(
                queue.Queue(),
                monitor_source=lambda: [],
                middleman_tools=self._service,
                bridge_token=secrets.token_urlsafe(32),
            )
            self._server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, ws="none"))
            self._thread = threading.Thread(
                target=self._server.run, kwargs={"sockets": [sock]}, name="middleman-smoke-tools", daemon=True)
            self._thread.start()
            self._wait_until_answering()
        except SmokeError:
            self.stop()
            raise
        except Exception as e:  # noqa: BLE001 -- the reason is the type and text of what failed, never a token
            self.stop()
            raise SmokeError(
                f"the tools' server couldn't start ({type(e).__name__}: {e}). Nothing was run; "
                f"use --no-tools to run without the app's tools.", EXIT_REFUSED) from None
        return self.url

    def _wait_until_answering(self) -> None:
        """Waits, up to `wait_sec`, for the server to be up and for this very app to answer: `/mm/tools`
        with no token is a 401 from the middle-man's route."""
        deadline = time.monotonic() + self._wait_sec
        while time.monotonic() < deadline:
            if not self._thread.is_alive():
                break
            if getattr(self._server, "started", False):
                try:
                    urllib.request.urlopen(f"{self.url}/mm/tools", timeout=2).close()
                except urllib.error.HTTPError as e:
                    if e.code == 401:
                        return
                except OSError:
                    # Expected while server is still binding; retry until deadline.
                    pass
            time.sleep(0.05)
        raise SmokeError(
            f"the tools' server didn't come up within {self._wait_sec:g} seconds. Nothing was run; "
            f"use --no-tools to run without the app's tools.", EXIT_REFUSED)

    def stop(self) -> None:
        server, thread, sock = self._server, self._thread, self._socket
        self._server = self._thread = self._socket = None
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(TOOL_SERVER_STOP_SEC)
        if sock is not None:
            try:
                sock.close()
            except OSError as exc:
                log_once(f"middleman smoke: failed to close socket during stop: {exc}")


def with_tool_arguments(base: Callable[..., Any], bridge_url: str) -> Callable[..., Any]:
    """A session factory that gives the session its token and this run's private bridge URL: the host
    calls `factory(engine, access, events[, agent_token=token])`, and `base` (the real factory, or a
    test's) is called with `bridge_url=` as well when there is a token, and as before when there is none."""

    def factory(engine, access, events, agent_token=None):
        if agent_token is None:
            return base(engine, access, events)
        return base(engine, access, events, agent_token=agent_token, bridge_url=bridge_url)

    return factory


# ---- images --------------------------------------------------------------------------------------


def check_image(path: str) -> str:
    """Checks that the `--image` file is a readable image, writing nothing: returns its absolute
    path, or raises SmokeError (missing, unreadable or not an image). Run first, so a bad argument
    is reported before anything starts; the capture itself (`make_capture`, which on AGY puts a copy
    in the capture folder) is built only when a session is about to start."""
    from PIL import Image, UnidentifiedImageError

    path = os.path.abspath(os.path.expanduser(path))
    try:
        with Image.open(path) as image:
            image.load()
    except FileNotFoundError:
        raise SmokeError(f"--image: no such file: {path}") from None
    except UnidentifiedImageError:
        raise SmokeError(f"--image: not an image Pillow can read: {path}") from None
    except OSError as e:
        raise SmokeError(f"--image: can't read {path}: {e.strerror or e}") from None
    return path


def make_capture(path: str, engine: str, engine_config: EngineConfig, scratch: str) -> ScreenCapture:
    """The `--image` file as a ScreenCapture. The size is read with Pillow. The middle-man sends
    a JPEG (Claude inline, AGY by path), so a file in another format is re-encoded; on AGY the
    file goes into the capture folder, the one folder it may read besides the roots. Raises
    SmokeError for a file that is missing, unreadable or not an image, before any engine starts."""
    from PIL import Image, UnidentifiedImageError

    path = os.path.abspath(os.path.expanduser(path))
    try:
        with Image.open(path) as image:
            image.load()
            width, height = image.size
            is_jpeg = image.format == "JPEG"
            jpeg = image.convert("RGB") if not is_jpeg else None
            target = path
            if engine == "agy" or not is_jpeg:
                folder = engine_config.workspace_dir if engine == "agy" else scratch
                os.makedirs(folder, exist_ok=True)
                target = os.path.join(folder, f"smoke-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.jpg")
                if is_jpeg:
                    shutil.copyfile(path, target)
                else:
                    jpeg.save(target, "JPEG", quality=80)
    except FileNotFoundError:
        raise SmokeError(f"--image: no such file: {path}") from None
    except UnidentifiedImageError:
        raise SmokeError(f"--image: not an image Pillow can read: {path}") from None
    except OSError as e:
        raise SmokeError(f"--image: can't read {path}: {e.strerror or e}") from None
    return ScreenCapture(target, width, height, 0, 0, width, height)


# ---- --show-access and --show-command --------------------------------------------------------------


def print_access(console: Console, access: ReadAccess) -> None:
    if access.reads_nothing:
        console.line("roots: none. The middle-man would read no files.")
    else:
        console.line(f"roots ({len(access.roots)}):")
        for root in access.roots:
            console.line(f"  {root}")
    console.line(f"denied ({len(access.denied)}):")
    for item in access.denied:
        console.line(f"  [{'folder' if item.is_dir else 'file'}] {item.path}")


def smoke_instance() -> str:
    """This run's profile instance (`middleman/<engine>/smoke-<process id>`): its own folder, so a
    smoke run and the app, or two smoke runs, never overwrite each other's rules."""
    return f"smoke-{os.getpid()}"


def remove_profiles(engine_config: EngineConfig, instance: str) -> None:
    """Removes this run's profile folder on every engine (the rules it wrote at its start)."""
    for engine in HOST_ENGINES:
        shutil.rmtree(middleman_profile_dir(engine_config, engine, instance), ignore_errors=True)


def _with_real_home(rule: str, scratch_home: str, real_home: str) -> str:
    """A rule rendered in the scratch folder, as this run's own profile would have it: the scratch home
    (the grant on the schema folder is built from the home) replaced by the real one, in both slash forms."""
    for form in (lambda path: os.path.abspath(path), lambda path: os.path.abspath(path).replace(os.sep, "/")):
        rule = rule.replace(form(scratch_home), form(real_home))
    return rule


def mcp_server_lines(entry: Dict[str, Any], config_path: str) -> List[str]:
    """The MCP server's entry as lines for the terminal: where its config is written, what it runs, and the
    NAMES of the environment variables it sets. Never a value (one of them is the token)."""
    args = " ".join(str(arg) for arg in entry.get("args", []))
    return [
        f"MCP server ({AGENT_MCP_SERVER_NAME}), config file ({config_path}):",
        f"  command: {entry.get('command')} {args}".rstrip(),
        "  environment variables it sets (names only): " + ", ".join(sorted(entry.get("env", {}))),
    ]


def print_command_and_settings(console: Console, config: MiddlemanConfig, engine_config: EngineConfig,
                               access: ReadAccess, engine: str, instance: str = "app",
                               with_tools: bool = False) -> None:
    """Raises ValueError or OSError, before printing anything, when the settings can't be written
    (a path a rule can't carry). With `with_tools` the profile is rendered as a session with tools
    gets it, with a placeholder where the token goes, and the MCP server's config path, command and
    environment variable names are printed (never a value)."""
    from src.middleman.session import MiddlemanEvents, MiddlemanSession

    names = tool_names(engine) if with_tools else ()
    mcp = ({"agent_token": SHOW_PLACEHOLDER_TOKEN, "bridge_url": "http://127.0.0.1:<port>", "tools": names}
           if names else {})

    # The profile is written to a scratch folder with the real code, read back and discarded.
    settings_lines: List[str] = []
    scratch = tempfile.mkdtemp(prefix="middleman-show-")
    try:
        scratch_config = dataclasses.replace(engine_config, profiles_dir=scratch)
        if engine == "claude":
            env = prepare_middleman_claude_profile(scratch_config, access, **mcp)
            with open(claude_middleman_settings_path(scratch_config), encoding="utf-8") as handle:
                settings = json.load(handle)
            settings_lines.append(f"settings file ({claude_middleman_settings_path(engine_config, instance)}):")
            settings_lines += [f"  {line}" for line in json.dumps(settings, indent=2).splitlines()]
            if names:
                with open(claude_middleman_mcp_config_path(scratch_config), encoding="utf-8") as handle:
                    entry = json.load(handle)["mcpServers"][AGENT_MCP_SERVER_NAME]
                settings_lines += mcp_server_lines(entry, claude_middleman_mcp_config_path(engine_config, instance))
        else:
            env = prepare_middleman_agy_profile(scratch_config, access, instance, **mcp)
            home = middleman_profile_dir(scratch_config, "agy", instance)
            with open(os.path.join(home, ".gemini", "antigravity-cli", "settings.json"), encoding="utf-8") as handle:
                permissions = json.load(handle).get("permissions", {})
            real_home = middleman_profile_dir(engine_config, "agy", instance)
            real_settings = os.path.join(real_home, ".gemini", "antigravity-cli", "settings.json")
            settings_lines.append(f"AGY settings ({real_settings}):")
            for title, key in (("grants", "allow"), ("deny", "deny")):
                rules = [_with_real_home(rule, home, real_home) for rule in permissions.get(key, [])]
                settings_lines.append(f"  {title} ({len(rules)}):")
                settings_lines += [f"    {rule}" for rule in rules]
            if names:
                with open(os.path.join(home, ".gemini", "config", "mcp_config.json"), encoding="utf-8") as handle:
                    entry = json.load(handle)["mcpServers"][AGENT_MCP_SERVER_NAME]
                real_config = os.path.join(middleman_profile_dir(engine_config, "agy", instance), ".gemini", "config",
                                           "mcp_config.json")
                settings_lines += mcp_server_lines(entry, real_config)
        settings_lines.append("environment variables set (names only): " + ", ".join(sorted(env)))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    session = MiddlemanSession(engine, access, MiddlemanEvents(), config=config, engine_config=engine_config,
                               instance=instance, **({"agent_token": SHOW_PLACEHOLDER_TOKEN} if names else {}))
    command = session._command()
    console.line(f"command ({engine}):")
    index = 0
    while index < len(command):
        part = command[index]
        if part.startswith("--") and index + 1 < len(command) and not command[index + 1].startswith("--"):
            value = command[index + 1]
            console.line(f"  {part} {json.dumps(value) if part == '--system-prompt' else value}")
            index += 2
        else:
            console.line(f"  {part}")
            index += 1
    console.line(f"working folder: {session._workspace_dir()}")
    for line in settings_lines:
        console.line(line)


# ---- the arguments -----------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.middleman.smoke",
        description="Drive the middle-man from the command line (no app, no window). Each prompt is one "
                    "turn; with none given, prompts are read from standard input, one per line, until /quit.",
    )
    parser.add_argument("prompts", nargs="*", metavar="PROMPT", help="one turn each")
    parser.add_argument("--engine", type=str.lower, choices=HOST_ENGINES,
                        help="claude or agy (default: the config's)")
    parser.add_argument("--root", action="append", metavar="FOLDER",
                        help="a folder it may read; repeatable (default: the config's roots, else the target repo)")
    parser.add_argument("--image", metavar="FILE", help="attach this image to the first prompt")
    parser.add_argument("--show-access", action="store_true",
                        help="print the roots and every denied path, then exit (no engine starts)")
    parser.add_argument("--show-command", action="store_true",
                        help="print the command line and the settings file's content, then exit (no engine starts)")
    parser.add_argument("--idle-stop-sec", type=float, metavar="SECONDS",
                        help="stop the session after this long idle (default: the config's)")
    parser.add_argument("--no-tools", action="store_true",
                        help="run without the app's tools (list_files and search_files on AGY): no tool server, "
                             "no token, no MCP config")
    return parser


# ---- running -------------------------------------------------------------------------------------------


def _prompts_from(stdin, console: Console):
    interactive = bool(getattr(stdin, "isatty", lambda: False)())
    while True:
        if interactive:
            console.text("you> ")
        line = stdin.readline()
        if not line:
            return
        line = line.strip()
        if line == "/quit":
            return
        if line:
            yield line


def _wait(event: threading.Event) -> None:
    while not event.wait(0.2):  # in slices, so Ctrl+C is heard on every platform
        pass


def run(args, console: Console, *, stdin, config: MiddlemanConfig, engine_config: EngineConfig,
        orchestration_config: OrchestrationConfig, session_factory, timer_factory) -> int:
    instance = smoke_instance()
    try:
        return _run(args, console, stdin=stdin, config=config, engine_config=engine_config,
                    orchestration_config=orchestration_config, session_factory=session_factory,
                    timer_factory=timer_factory, instance=instance)
    finally:
        remove_profiles(engine_config, instance)  # however the run ends


def _run(args, console: Console, *, stdin, config: MiddlemanConfig, engine_config: EngineConfig,
         orchestration_config: OrchestrationConfig, session_factory, timer_factory, instance: str) -> int:
    overrides: Dict[str, Any] = {}
    if args.engine:
        overrides["engine"] = args.engine
    if args.root:
        overrides["read_roots"] = tuple(os.path.abspath(os.path.expanduser(root)) for root in args.root)
    if args.idle_stop_sec is not None:
        if args.idle_stop_sec <= 0:
            raise SmokeError("--idle-stop-sec must be more than 0")
        overrides["idle_stop_sec"] = args.idle_stop_sec
    config = dataclasses.replace(config, **overrides)
    engine = str(config.engine).strip().lower()
    if engine not in HOST_ENGINES:
        raise SmokeError(f"the middle-man's engine {engine!r} isn't claude or agy")
    names = tool_names(engine)
    with_tools = bool(names) and not getattr(args, "no_tools", False)

    image = check_image(args.image) if args.image else None  # a bad argument is reported first

    with tempfile.TemporaryDirectory(prefix="middleman-smoke-") as scratch:
        if args.show_access or args.show_command:
            try:
                access = build_read_access(config, orchestration_config)
            except AccessError as e:
                console.line(f"refused: {e}")
                return EXIT_REFUSED
            if args.show_access:
                print_access(console, access)
            if args.show_command:
                if args.show_access:
                    console.line()
                try:
                    print_command_and_settings(console, config, engine_config, access, engine, instance,
                                               with_tools=with_tools)
                except (ValueError, OSError) as e:
                    console.line(f"refused: {e}")
                    return EXIT_REFUSED
            return EXIT_OK

        printer = Printer(console, config)
        service = server = None
        host = None
        code = EXIT_OK
        made = None  # this run's own copy of the image (AGY's capture folder, or the scratch folder)
        try:
            tools_kwargs: Dict[str, Any] = {}
            if with_tools:
                # Fail closed: the tools' server is up and answering before any session starts, or the
                # run stops with the reason (SmokeError, exit 1); it never runs without them unless --no-tools.
                from src.middleman.service import MiddlemanToolService

                service = MiddlemanToolService()
                server = ToolServer(service)
                url = server.start()
                base = session_factory or host_module.default_session_factory(config, engine_config, instance)
                session_factory = with_tool_arguments(base, url)
                tools_kwargs["tools"] = service
                console.line(f"[tools] {', '.join(names)} (served on {url}, this run's own port)")
            artifacts_dir = os.path.join(scratch, "artifacts")
            runs_root = os.path.join(scratch, "runs")
            os.makedirs(artifacts_dir, exist_ok=True)
            os.makedirs(runs_root, exist_ok=True)
            from src.middleman.artifacts import ArtifactStore

            artifact_store = ArtifactStore(artifacts_dir, runs_root=runs_root)
            tools_kwargs["artifacts"] = artifact_store
            console.line(f"[artifacts] folder: {artifacts_dir}; ledger: {runs_root}")
            host = MiddlemanHost(
                printer, config=config, orchestration_config=orchestration_config, engine_config=engine_config,
                session_factory=session_factory, instance=instance, **tools_kwargs,
                **({"timer_factory": timer_factory} if timer_factory else {}),
            )
            prompts = list(args.prompts) if args.prompts else _prompts_from(stdin, console)
            for prompt in prompts:
                exchange_id = uuid.uuid4().hex
                done = printer.expect(exchange_id)
                capture = None
                if image is not None:  # the image goes with the first prompt only, built now: a session starts
                    capture = make_capture(image, engine, engine_config, scratch)
                    made = capture.path if capture.path != image else None  # never the user's own file
                    image = None
                result = host.submit(prompt, capture=capture, exchange_id=exchange_id)
                if "refused" in result:
                    console.line(f"[refused] {result['refused']}")
                    code = EXIT_REFUSED
                    break
                _wait(done)
                error = printer.results.get(exchange_id)
                if error and is_claude_not_logged_in(error):
                    console.line(f"[refused] Claude isn't signed in for Shadow Cursor's agents. "
                                 f"Run once: {AGENTS_LOGIN_COMMAND}")
                    code = EXIT_REFUSED
                    break
        except KeyboardInterrupt:
            console.line("[interrupted] shutting down")
            code = EXIT_INTERRUPTED
        finally:
            if host is not None:
                host.shutdown()  # closes the session's token
            if server is not None:
                server.stop()
            if service is not None:
                service.shutdown()
            if made is not None:
                try:
                    os.remove(made)  # however the run ends: the copy was only for this run
                except OSError as exc:
                    log_once(f"middleman smoke: failed to remove temp capture {made}: {exc}")
        if printer.raw_paths:
            console.line()
            console.line(f"Raw stream: {printer.raw_paths[-1]}")
        return code


def main(
    argv: Optional[List[str]] = None,
    *,
    stdin=None,
    stdout=None,
    config: Optional[MiddlemanConfig] = None,
    engine_config: Optional[EngineConfig] = None,
    orchestration_config: Optional[OrchestrationConfig] = None,
    session_factory: Optional[Callable[..., Any]] = None,
    timer_factory: Optional[Callable[..., Any]] = None,
) -> int:
    """The tool's entry. The keyword arguments replace its defaults (for tests): `session_factory`
    builds the session (the real MiddlemanSession by default)."""
    out = stdout if stdout is not None else sys.stdout
    if stdout is None and hasattr(out, "reconfigure"):
        try:
            out.reconfigure(errors="replace")  # a model's text must never crash a legacy console
        except (OSError, ValueError):
            # Best-effort console encoding setup; keep default if unsupported.
            pass
    console = Console(out)
    args = build_parser().parse_args(argv)
    try:
        return run(
            args, console, stdin=stdin if stdin is not None else sys.stdin,
            config=config or MIDDLEMAN_CONFIG, engine_config=engine_config or ENGINE_CONFIG,
            orchestration_config=orchestration_config or ORCHESTRATION_CONFIG,
            session_factory=session_factory, timer_factory=timer_factory,
        )
    except SmokeError as e:
        console.line(f"error: {e}")
        return e.code


if __name__ == "__main__":
    sys.exit(main())
