"""
Main Entrypoint for Shadow Cursor.
Initializes Per-Monitor DPI, spawns the local HTTP bridge, and launches the overlay.
"""

import argparse
import functools
import sys
import os
import tempfile
import threading
import queue
import logging
from typing import Any, Optional

# Ensure project root is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# #079: launch flags (--target-repo, --set NAME=VALUE) become SHADOW_CURSOR_* variables here, before
# any `src` import below: `src.config` reads them when it is imported. Only when this file is run as
# the program, so importing `src.main` (tests, tools) never reads someone else's argv.
from src.launch_args import (
    LaunchArgumentError, add_launch_arguments, apply_launch_overrides, redirect_output_if_no_console,
)
from src.settings_store import apply_settings_file, launch_names, settings_path
from src.settings_editor import SettingsEditor
from src.single_instance import guard_single_instance
from src.orchestration.target import TargetState
import src
import src.middleman.access

if __name__ == "__main__":
    # #099: claim the one-instance mutex first. A second start exits here, before it touches the log.
    _no_console = sys.stdout is None or sys.stderr is None
    _instance = guard_single_instance(sys.argv[1:], _no_console)
    # Under pythonw (the launcher) there is no console: send stdout and stderr to the log file first,
    # before anything prints or `configure_logging()` binds sys.stderr.
    redirect_output_if_no_console()
    if _instance == "unavailable":
        print("[Shadow Cursor] Couldn't check for another running Shadow Cursor; starting anyway.")
    try:
        apply_launch_overrides(sys.argv[1:], os.environ)
    except LaunchArgumentError as _launch_error:
        print(f"[Shadow Cursor] {_launch_error}")
        if _no_console:  # nobody sees the log at this moment: say it in a box too
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, str(_launch_error), "Shadow Cursor", 0x10)
        sys.exit(2)
    apply_settings_file(os.environ)

from PyQt6.QtWidgets import QApplication

from src.capture_exclusion import CAPTURE_EXCLUSION, apply_hide_at_startup, save_hide_at_startup
from src.config import BRIDGE_CONFIG, CAPTURE_CONFIG, DASHBOARD_CONFIG, ENGINE_CONFIG, MIDDLEMAN_CONFIG, ORCHESTRATION_CONFIG
from src.win32_window import enable_dpi_awareness
from src.app_identity import install_app_identity, write_app_icon
from src.overlay.window import OverlayWindow
from src.bridge import run_bridge_server
from src.cli_session import EnginePool
from src.conversation import Conversations
from src.conversation_store import ConversationStore
from src.hud import HudWindow
from src.prompt_bar import PromptBarWindow
from src.hotkey import GlobalCancelHotkey, GlobalHotkeyListener
from src.focus_tracker import get_focus_tracker
from src.middleman.host import MiddlemanHost
from src.middleman.service import MiddlemanToolService
from src.middleman.turns import MiddlemanTurns
from src.dashboard import DashboardCanvas
from src import screen_capture
from src.orchestration import ledger, live_runs
from src.run_watcher import RunWatcher
from src.shutdown import install_quit_on_interrupt, make_cleanup
from src.transcript import TranscriptRecorder
from src.tray import TrayToasts, install_tray



class DevScriptAPI:
    """The in-process development API passed to run(api) (#081 A4b Decision 10)."""

    def __init__(self, overlay: Any):
        self._overlay = overlay

    def put(self, command: dict) -> None:
        from src.overlay.drawing.commands import put_owned, Owner
        put_owned(self._overlay.command_queue, Owner.OUTSIDE, command)

    def register_png(self, data: bytes) -> Optional[str]:
        figures = getattr(self._overlay, "figures", None)
        if figures is not None:
            return figures.register_png(data)
        return None

    def register_image(self, img: Any) -> Optional[str]:
        figures = getattr(self._overlay, "figures", None)
        if figures is not None:
            return figures.register_image(img)
        return None

    def clear(self) -> None:
        from src.overlay.drawing.commands import put_owned, Owner
        put_owned(self._overlay.command_queue, Owner.OUTSIDE, {"action": "clear"})


def start_dev_script(overlay: Any) -> Optional[threading.Thread]:
    """
    Checks SHADOW_CURSOR_DEV_SCRIPT; if set and a .py file exists, runs its run(api)
    on a daemon thread (#081 A4b Decision 10).
    """
    script_path = os.environ.get("SHADOW_CURSOR_DEV_SCRIPT")
    if not script_path:
        return None
    if not os.path.exists(script_path):
        logging.getLogger("src.main").warning("SHADOW_CURSOR_DEV_SCRIPT file not found: %s", script_path)
        return None
    if not (os.path.isfile(script_path) and script_path.lower().endswith(".py")):
        logging.getLogger("src.main").warning(
            "SHADOW_CURSOR_DEV_SCRIPT is not a .py file, not run: %s", script_path)
        return None

    api = DevScriptAPI(overlay)

    def _worker():
        try:
            import importlib.machinery
            import importlib.util
            # An explicit source loader: spec_from_file_location matches the suffix case-sensitively,
            # so GOOD.PY (the same file type on Windows) would otherwise find no loader.
            spec = importlib.util.spec_from_file_location(
                "dev_script", script_path,
                loader=importlib.machinery.SourceFileLoader("dev_script", script_path))
            if spec is None or spec.loader is None:
                logging.getLogger("src.main").warning("could not load spec for dev script: %s", script_path)
                return
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if hasattr(module, "run") and callable(module.run):
                module.run(api)
            else:
                logging.getLogger("src.main").warning("dev script has no run(api) function: %s", script_path)
        except Exception:
            logging.getLogger("src.main").exception("exception in dev script %s", script_path)

    t = threading.Thread(target=_worker, name="DevScriptThread", daemon=True)
    t.start()
    return t

def parse_args(argv=None):
    # allow_abbrev=False: the early launch-flag parser takes full names only, so this one must too
    # (else `--target` would parse here but never reach the environment).
    parser = argparse.ArgumentParser(description="Shadow Cursor", allow_abbrev=False)
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Populate the Full Shadow dashboard with sample steps/workers/log entries/chat "
        "for screenshots, instead of the live ledger-backed state (#038 Phase 2).",
    )
    add_launch_arguments(parser)  # --target-repo and --set (#079); applied earlier, at the top of this file
    return parser.parse_args(argv)


STALE_LAUNCHER_LINE = (
    "[Shadow Cursor] The Start-menu launcher was built for another Python; "
    "run: python tools/install_launcher.py"
)


def report_stale_launcher() -> bool:
    """#079: on a normal interpreter, say once at startup when the built launcher belongs to another
    Python. Reports only; never rebuilds. Best effort: any error is swallowed. Returns whether it
    printed."""
    try:
        from src.launcher import helper_python, launcher_status
        if helper_python() == sys.executable and launcher_status() == "stale":
            print(STALE_LAUNCHER_LINE)
            return True
    except Exception:  # noqa: BLE001 -- best-effort startup check; launcher metadata may be unreadable
        pass
    return False


def configure_logging():
    """#081 A3 S0 (decision 1): configure the 'src' logger with '[Shadow Cursor]' prefix."""
    logger = logging.getLogger("src")
    logger.setLevel(logging.WARNING)
    logger.propagate = False
    for h in logger.handlers:
        if getattr(h, "_shadow_cursor", False) or (
            isinstance(h, logging.StreamHandler)
            and getattr(getattr(h, "formatter", None), "_fmt", None) == "[Shadow Cursor] %(message)s"
        ):
            return logger
    handler = logging.StreamHandler()
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter("[Shadow Cursor] %(message)s"))
    handler._shadow_cursor = True
    logger.addHandler(handler)
    return logger


def _open_ledger_database(conversation_store=None):
    # #038 O1 S3 (S2): eagerly open/create-schema/legacy-import the ledger database here, on a
    # background thread, so the Qt thread never pays for it inline (S2's own measurement: ~6s
    # importing 100 old runs, which would otherwise freeze the UI on whichever ledger call --
    # dashboard construction, a chat launcher click -- happened to be first). Idempotent: a no-op
    # if something else already opened this database first.
    try:
        ledger.open_database()
    except ledger.LedgerError as e:
        print(f"[Shadow Cursor] ledger database warm-up failed: {e}", flush=True)
    if conversation_store is not None:
        conversation_store.start()


ORCHESTRATOR_OFF_LINE = (
    "[Shadow Cursor] The orchestrator is off. To turn it on: "
    "Full Shadow → Settings → Agents → Orchestrator, then restart."
)


def report_unfinished_runs_while_off(ledger_thread, *, list_runs=None):
    """#169: on a background thread after the ledger warm-up, print one line if the ledger holds
    unfinished, non-legacy runs. Read-only. A failure is silent apart from a log line."""
    def _check():
        if ledger_thread is not None:
            ledger_thread.join()
        try:
            reader = list_runs if list_runs is not None else ledger.list_runs
            from src.orchestration.models import TERMINAL_RUN_STATUSES
            runs = reader()
            count = sum(1 for r in runs if not r.legacy and r.status not in TERMINAL_RUN_STATUSES)
        except Exception as e:  # noqa: BLE001 -- best-effort read-only startup notice
            print(f"[Shadow Cursor] Could not count unfinished runs: {type(e).__name__}: {e}", flush=True)
            return
        if count > 0:
            print(
                f"[Shadow Cursor] {count} unfinished run(s) are kept; nothing changes them while the orchestrator is off.",
                flush=True,
            )

    thread = threading.Thread(target=_check, daemon=True, name="ShadowCursorUnfinishedRunsCheck")
    thread.start()
    return thread


def build_run_host(
    demo: bool,
    *,
    scheduler_factory=None,
    tools_factory=None,
    host_factory=None,
    is_trusted=None,
    verify_for=None,
    config=None,
):
    """#038 O6 (decision 17): the orchestration engine -- the Scheduler (default runs root), its
    ToolService and the RunHost -- or None. `--demo` and a disabled orchestrator (#169) build none
    of it (returns None before importing or building anything). A failure building any of it is
    printed, whatever was already built is shut down, and None comes back: the frontline still
    starts, and the bridge runs without the agent tools. The factories and config are for tests."""
    config = ORCHESTRATION_CONFIG if config is None else config
    if demo or not config.enabled:
        return None
    scheduler = tools = None
    try:
        if scheduler_factory is None:
            from src.orchestration.scheduler import Scheduler as scheduler_factory
        if tools_factory is None:
            from src.orchestration.mcp_tools import ToolService as tools_factory
        if host_factory is None:
            from src.orchestration.orchestrator import RunHost as host_factory
        scheduler = scheduler_factory()
        if verify_for is not None:
            scheduler.set_verify_for(verify_for)
        tools = tools_factory(scheduler)
        kwargs = {"engine_config": ENGINE_CONFIG}
        if is_trusted is not None:
            kwargs["is_trusted"] = is_trusted
        return host_factory(scheduler, tools, **kwargs)
    except Exception as e:  # noqa: BLE001 -- the frontline must start regardless
        print(f"[Shadow Cursor] Orchestration unavailable, it couldn't be built: {type(e).__name__}: {e}", flush=True)
        for name, part in (("tool service", tools), ("scheduler", scheduler)):
            if part is None:
                continue
            try:
                part.shutdown()
            except Exception as stop_error:  # noqa: BLE001 -- best-effort cleanup of partly built orchestration component
                print(f"[Shadow Cursor] Stopping the partly built {name} failed: {stop_error}", flush=True)
        return None


def build_middleman_tools(demo: bool, *, service_factory=None, config=None):
    """#063 MM5a (decision 22): the middle-man's tool service (`MiddlemanToolService`: its tokens and its
    file tools), or None: in --demo, when `MiddlemanConfig.enabled` is off, or when building it failed
    (one line, the exception's type only). With None the bridge has no `/mm/*` routes answering and the
    middle-man's host starts its sessions with no tools: the app runs as it did before. It starts no
    thread (the service's executor creates its own on the first call). `service_factory` and `config` are
    for tests."""
    config = MIDDLEMAN_CONFIG if config is None else config
    if demo or not config.enabled:
        return None
    try:
        factory = service_factory if service_factory is not None else MiddlemanToolService
        return factory()
    except Exception as e:  # noqa: BLE001 -- the app starts regardless, without the middle-man's tools
        print(f"[Shadow Cursor] Middle-man tools unavailable, they couldn't be built: {type(e).__name__}", flush=True)
        return None


def build_middleman_artifacts(
    demo: bool,
    runs_root=None,
    *,
    store_factory=None,
    config=None,
):
    """#063 MM11: builds one ArtifactStore for the host and turn controller, or None in --demo
    or when middle-man is disabled. `store_factory` and `config` are for tests."""
    config = MIDDLEMAN_CONFIG if config is None else config
    if demo or not config.enabled:
        return None
    try:
        if store_factory is not None:
            return store_factory(config.artifacts_dir, runs_root=runs_root, config=config)
        from src.middleman.artifacts import ArtifactStore
        return ArtifactStore(config.artifacts_dir, runs_root=runs_root, config=config)
    except Exception as e:
        print(f"[Shadow Cursor] Middle-man artifacts unavailable, they couldn't be built: {type(e).__name__}: {e}", flush=True)
        return None


def build_middleman_host(listener, tools=None, capture_fn=None, elevation_target=None, artifacts=None):
    """#063 MM3: the middle-man's host, for the turn controller's `host_factory`. It starts no
    process (the first prompt does). MM5a: `tools` is the already built tool service, handed to the
    host and nothing else (this runs on the Qt thread, so it builds and starts nothing); None builds the
    host as before, and its sessions have no tools. MM5b: `capture_fn` (e.g.
    `screen_capture.capture_cursor_monitor_to_file`) for the host's look tool. MM10: `elevation_target`
    for elevation proposals to the orchestrator. MM11: `artifacts` store for artifact tools."""
    return MiddlemanHost(
        listener,
        config=MIDDLEMAN_CONFIG,
        tools=tools,
        capture_fn=capture_fn,
        elevation_target=elevation_target,
        artifacts=artifacts,
    )


def build_middleman_turns(
    demo: bool,
    thread,
    store,
    overlay,
    engine_pool,
    *,
    turns_factory=None,
    config=None,
    tools=None,
    command_queue=None,
    show_card=None,
    capture_fn=None,
    run_host=None,
    elevation_target=None,
    artifacts=None,
    orchestration_config=None,
):
    """#063 MM3 (decision 13): the middle-man's turn controller for the HUD, or None: in --demo,
    when `MiddlemanConfig.enabled` is off, or when building it failed (printed). None leaves the
    HUD on the frontline, as before the middle-man existed. Call it on the Qt thread, with the
    timeline thread the HUD shows. `tools` (#063 MM5a) is the tool service the host is built with;
    `command_queue` (#063 MM5b) is the overlay command queue; `show_card` is the callback to show the
    middle-man's card; `capture_fn` is the capture function for the host's look tool; `run_host` (#063 MM10)
    is the orchestration host for elevation hand-offs; `artifacts` (#063 MM11) is the artifact store.
    `turns_factory`, `config` and `orchestration_config` are for tests."""
    config = MIDDLEMAN_CONFIG if config is None else config
    if demo or not config.enabled:
        return None
    orch_cfg = ORCHESTRATION_CONFIG if orchestration_config is None else orchestration_config
    if not orch_cfg.enabled:
        run_host = None
        elevation_target = None
    try:
        factory = turns_factory if turns_factory is not None else MiddlemanTurns
        host_kwargs = {}
        if tools is not None:
            host_kwargs["tools"] = tools
        if capture_fn is not None:
            host_kwargs["capture_fn"] = capture_fn
        elev_target = elevation_target if elevation_target is not None else (
            getattr(run_host, "elevation_target", None) if run_host is not None else None
        )
        if elev_target is not None:
            host_kwargs["elevation_target"] = elev_target
        if artifacts is not None:
            host_kwargs["artifacts"] = artifacts
        host_factory = functools.partial(build_middleman_host, **host_kwargs) if host_kwargs else build_middleman_host
        turns_kwargs = {}
        if command_queue is not None:
            turns_kwargs["command_queue"] = command_queue
        if show_card is not None:
            turns_kwargs["show_card"] = show_card
        if run_host is not None:
            turns_kwargs["run_host"] = run_host
        if artifacts is not None:
            turns_kwargs["artifacts"] = artifacts
        return factory(thread, store, overlay, engine_pool, host_factory=host_factory, **turns_kwargs)
    except Exception as e:  # noqa: BLE001 -- the app starts regardless, with the HUD on the frontline
        print(f"[Shadow Cursor] Middle-man unavailable, it couldn't be built: {type(e).__name__}: {e}", flush=True)
        return None


def middleman_target_text(turns) -> str:
    """The startup line saying the HUD's prompts go to the middle-man, and on which engine."""
    return (f"[Shadow Cursor] HUD prompts go to the middle-man ({turns.engine}, {turns.model}); "
            f"the chip in the HUD's bar switches to the frontline.")


def _run_host_startup(run_host, ledger_thread):
    """#038 O6 (decision 17): RunHost.startup() -- resume, then the orchestrators of the live
    runs -- once the ledger warm-up has finished. Runs on its own background thread."""
    if ledger_thread is not None:
        ledger_thread.join()
    try:
        report = run_host.startup()
    except Exception as e:  # noqa: BLE001 -- startup() never raises by contract; a backstop
        print(f"[Shadow Cursor] Orchestration startup failed: {type(e).__name__}: {e}", flush=True)
        return
    report = report if isinstance(report, dict) else {}
    if report.get("error") or report.get("refused"):
        print(f"[Shadow Cursor] Orchestration startup: {report.get('error') or report.get('refused')}", flush=True)
    started, skipped, failed = report.get("started") or [], report.get("skipped") or {}, report.get("failed") or {}
    if started or skipped or failed:
        print(f"[Shadow Cursor] Orchestration resumed: {len(started)} orchestrator(s) started, "
              f"{len(skipped)} run(s) left without one, {len(failed)} failed to start.", flush=True)


def orchestration_target_text(config, snapshot=None) -> str:
    """The startup line naming where hand-offs go: the orchestrator's engine and the target repo
    (SHADOW_CURSOR_ORCHESTRATOR_ENGINE and SHADOW_CURSOR_TARGET_REPO override the defaults). An
    engine that isn't one of the orchestrator's is said plainly: every hand-off will be refused."""
    from src.orchestration.orchestrator import ORCHESTRATOR_ENGINES
    from src.orchestration.target import SOURCE_WORDS

    engine = getattr(config, "orchestrator_engine", "claude")
    if snapshot and snapshot.get("path"):
        source_word = SOURCE_WORDS.get(snapshot.get("source"), snapshot.get("source"))
        trust_word = "trusted" if snapshot.get("trusted") else "read-only: not trusted, so hand-offs are refused until you trust it in Full Shadow → Settings → Target & trust"
        if engine not in ORCHESTRATOR_ENGINES:
            known = ", ".join(ORCHESTRATOR_ENGINES)
            return (
                f"[Shadow Cursor] Orchestration: unknown engine {engine!r} (expected one of {known}); "
                f"hand-offs will be refused. Target repo {snapshot['path']} ({source_word}), {trust_word}."
            )
        return f"[Shadow Cursor] Orchestration: engine {engine}, target repo {snapshot['path']} ({source_word}), {trust_word}."

    if snapshot and snapshot.get("error"):
        return f"[Shadow Cursor] Orchestration: engine {engine}, target repo error: {snapshot['error']}."

    repo = getattr(config, "target_repo", None) or "the repository of the working directory"
    colon = ":" if not getattr(config, "target_repo", None) else ""
    sep = ": " if colon else " "
    if engine not in ORCHESTRATOR_ENGINES:
        known = ", ".join(ORCHESTRATOR_ENGINES)
        target_label = "Target repo:" if colon else "Target repo"
        return (f"[Shadow Cursor] Orchestration: unknown engine {engine!r} (expected one of {known}); "
                f"hand-offs will be refused. {target_label} {repo}.")
    return f"[Shadow Cursor] Orchestration: engine {engine}, target repo{sep}{repo}."


def start_run_host(run_host, ledger_thread, *, config=None):
    """Starts `_run_host_startup` on a daemon thread and returns it (None without a host or while
    the orchestrator is off, #169)."""
    config = ORCHESTRATION_CONFIG if config is None else config
    if run_host is None or not config.enabled:
        return None
    thread = threading.Thread(target=_run_host_startup, args=(run_host, ledger_thread), daemon=True,
                              name="ShadowCursorOrchestrationStartup")
    thread.start()
    return thread


def take_notification_cursor(demo: bool, *, config=None):
    """#038 O7 (decision 23): the notification rowid the RunWatcher starts after, taken before
    RunHost.startup() runs resume(), so notices from before this launch never toast and resume's
    own do. None in --demo, when the orchestrator is off (#169), or when the ledger couldn't be
    read (printed). O7 review (N3): the watcher is built anyway; without a cursor it takes one on
    its first successful tick and posts nothing that tick."""
    config = ORCHESTRATION_CONFIG if config is None else config
    if demo or not config.enabled:
        return None
    try:
        return int(live_runs.notification_cursor())
    except Exception as e:  # noqa: BLE001 -- the app starts regardless
        print(f"[Shadow Cursor] Notification cursor unavailable, the ledger couldn't be read: {type(e).__name__}: {e}. "
              "The run watcher takes it on its first tick.", flush=True)
        return None


def build_run_watcher(demo: bool, cursor, *, config=None):
    """#038 O7 (decisions 2 and 23): the app's one RunWatcher, after the RunHost (it needs the
    QApplication for its timer), or None: in --demo, when the orchestrator is off (#169), or when
    building it failed (printed). A `cursor` of None (it couldn't be read at launch) still builds
    it: the watcher takes the cursor on its first successful tick (O7 review N3). It is not started
    here: `connect_run_watcher` starts it once everything that follows it is connected."""
    config = ORCHESTRATION_CONFIG if config is None else config
    if demo or not config.enabled:
        return None
    try:
        return RunWatcher(cursor=cursor)
    except Exception as e:  # noqa: BLE001 -- the app starts regardless
        print(f"[Shadow Cursor] Run watcher unavailable, it couldn't be built: {type(e).__name__}: {e}", flush=True)
        return None


def connect_run_watcher(watcher, *, overlay, dashboard, toasts, config=None):
    """#038 O7 (decision 23): the overlay's AmbientRunPill and the tray toasts follow the watcher
    (the dashboard got it in its constructor); the pill hides while the dashboard is visible.
    Then the watcher's timer starts. A failure is printed, the timer is stopped, and the app
    carries on without it. Returns whether the watcher is running."""
    config = ORCHESTRATION_CONFIG if config is None else config
    if watcher is None or not config.enabled:
        return False
    try:
        pill = overlay.pill
        watcher.live_summary.connect(pill.on_live_summary)
        watcher.notification_posted.connect(pill.on_notification)
        dashboard.visibility_changed.connect(pill.set_dashboard_visible)
        if toasts is not None:
            watcher.notification_posted.connect(toasts.on_notification)
            watcher.live_summary.connect(toasts.on_tick)
        watcher.start()
        return True
    except Exception as e:  # noqa: BLE001 -- the app starts regardless
        print(f"[Shadow Cursor] Run watcher not connected: {type(e).__name__}: {e}", flush=True)
        try:
            watcher.stop()
        except Exception:  # noqa: BLE001 -- best-effort stop after failed watcher wiring
            pass
        return False


def cleanup_steps(
    hotkey_listener,
    run_host,
    engine_pool,
    cleanup_hotkeys,
    cleanup_dashboard,
    run_watcher=None,
    *,
    conversation_store=None,
    middleman_turns=None,
    middleman_tools=None,
    cancel_hotkey=None,
):
    """The aboutToQuit steps, in order (#034). #038 O6 (decision 17): the RunHost stops (its tool
    service, its orchestrators, then the scheduler and its workers) before the frontline's
    engine processes. #038 O7 (decision 23): the RunWatcher's timer stops first among the
    orchestration steps, before the RunHost and the dashboard. #062 H0: the ConversationStore
    stops after the engine processes so the last frontline turns are written. #063 MM3: the
    middle-man's turn controller stops beside them, after the hotkey listener (no more HUD input)
    and before the store, so its open exchanges and its last `end_session` are written. #063 MM5a: the
    middle-man's tool service stops right after the controller (its host has closed its token by
    then), and on its own when the controller couldn't be built."""
    steps = [("hotkey listener", hotkey_listener.stop)]
    if cancel_hotkey is not None:
        steps.append(("cancel hotkey", cancel_hotkey.stop))
    if run_watcher is not None:
        steps.append(("run watcher", run_watcher.stop))
    if run_host is not None:
        steps.append(("orchestration", run_host.shutdown))
    steps.append(("engine processes", engine_pool.shutdown))
    if middleman_turns is not None:
        steps.append(("middle-man", middleman_turns.shutdown))
    if middleman_tools is not None:
        steps.append(("middle-man tools", middleman_tools.shutdown))
    if conversation_store is not None:
        steps.append(("conversation store", conversation_store.stop))
    steps.extend([
        ("dashboard hotkey", cleanup_hotkeys),
        ("dashboard canvas", cleanup_dashboard),
    ])
    return steps


def main():
    configure_logging()
    print(f"[Shadow Cursor] Version {src.__version__}")
    report_stale_launcher()
    args = parse_args(sys.argv[1:])

    # 1. Configure Windows DPI awareness before GUI creation
    enable_dpi_awareness()

    # 1b. The app's own identity (#038 issue 21), before any window, tray icon or toast: toasts
    # say "Shadow Cursor", not "Python". Best effort, --demo too; its icon is written in step 4.
    install_app_identity()

    # 2. Thread-safe communication queue between HTTP bridge and PyQt6
    command_queue = queue.Queue()

    # Target & trust state (#056 / #067 P2)
    target_state = TargetState(
        settings_file=settings_path(os.environ),
        config=ORCHESTRATION_CONFIG,
        cwd_repo=src.middleman.access._cwd_repo,
        launch_target=(os.environ.get("SHADOW_CURSOR_TARGET_REPO") or "").strip() or None,
    )
    orch_enabled = ORCHESTRATION_CONFIG.enabled
    if not args.demo and orch_enabled:
        try:
            def _ledger_repos():
                runs = ledger.list_runs()
                repos = [r.repo for r in runs if not r.legacy and r.repo and r.repo.strip()]
                return list(dict.fromkeys(repos))

            trusted_migrated = target_state.migrate_from_ledger(_ledger_repos)
            if trusted_migrated:
                print(f"[Shadow Cursor] Trusted {len(trusted_migrated)} folder(s) that already had runs: {', '.join(trusted_migrated)}.")
        except Exception as e:
            print(f"[Shadow Cursor] Warning: ledger migration failed: {e}")

    # 2b. The orchestration engine (#038 O6): None in --demo, or when it couldn't be built. No
    # agent token exists until its startup() (step 4b) issues one, so no tool call reaches the
    # scheduler before resume() has run: the host is built gated, and its entries (the prompt
    # bar's hand-off, the dashboard's launcher and composer) wait for resume() to have run
    # (#038 O6 fix step F, S2).
    run_host = build_run_host(args.demo, is_trusted=target_state.is_trusted, verify_for=target_state.verify_command_for)
    if run_host is not None:
        target_state.set_run_control(run_host.active_run_ids, run_host.stop_run)

    # 2c. The middle-man's tool service (#063 MM5a): None in --demo, when the middle-man is turned off,
    # or when it couldn't be built. Built before the bridge thread starts, so `/mm/*` answers from the
    # first request, and handed to the middle-man's host below (step 6).
    middleman_tools = build_middleman_tools(args.demo)

    # 3. Start the FastAPI bridge in a daemon thread, with the agents' tools when there are any.
    # The bridge creates and writes its token only after binding the port (#159 F9).
    server_thread = threading.Thread(
        target=run_bridge_server,
        args=(command_queue, BRIDGE_CONFIG.host, BRIDGE_CONFIG.port),
        kwargs={"tools": run_host.tools if run_host is not None else None, "middleman_tools": middleman_tools},
        daemon=True,
        name="ShadowCursorBridgeThread"
    )
    server_thread.start()

    # 3b. Warm up the ledger database on a background thread, before the dashboard (step 7,
    # below) ever touches it from the Qt thread, then start the conversation store (#062 H0).
    conversation_store = ConversationStore()
    ledger_thread = threading.Thread(
        target=_open_ledger_database,
        args=(conversation_store,),
        daemon=True,
        name="ShadowCursorLedgerOpenThread",
    )
    ledger_thread.start()

    # 3c. The notification cursor (#038 O7): taken now, before RunHost.startup() (step 4b) runs
    # resume(), so resume's own notices toast and older ones never do. Before the QApplication, so
    # a first launch's one-time legacy import (behind the warm-up) delays startup, never a frame.
    notification_cursor = take_notification_cursor(args.demo)

    print(f"[Shadow Cursor] Overlay engine initializing...")
    print(f"[Shadow Cursor] Bridge active on http://{BRIDGE_CONFIG.host}:{BRIDGE_CONFIG.port}")
    print(f"[Shadow Cursor] Global Hotkey: Press Ctrl + Alt + Space to summon prompt bar.")
    if not args.demo and not orch_enabled:
        print(ORCHESTRATOR_OFF_LINE)
    elif run_host is not None:
        print(f"[Shadow Cursor] In the prompt bar, Alt + F1 hands the prompt to the orchestrator.")
        print(orchestration_target_text(ORCHESTRATION_CONFIG, target_state.snapshot()))
    print(f"[Shadow Cursor] Ready to receive commands from AI agents.")

    # 4. Launch PyQt6 Application
    app = QApplication(sys.argv)
    write_app_icon()  # the toast icon step 1b registered: the tray glyph, now that Qt can draw it

    # 4c. Screen-capture visibility (#031): Shadow Cursor's windows are capturable unless the saved
    # "Always hide from screen capture at startup" setting is on. Before any window shows.
    hide_at_startup = apply_hide_at_startup(CAPTURE_EXCLUSION, CAPTURE_CONFIG.settings_path)

    overlay = OverlayWindow(command_queue)
    overlay.show()
    start_dev_script(overlay)

    # 4a. The RunWatcher (#038 O7): built after the RunHost, none in --demo; started once the
    # dashboard, the pill and the tray toasts follow it (step 8)
    run_watcher = build_run_watcher(args.demo, notification_cursor)

    # 4b. Orchestration startup (#038 O6): resume, then the live runs' orchestrators, on a
    # background thread once the ledger warm-up is done. While off (#169), only report any
    # unfinished, non-legacy runs read-only.
    if not args.demo and not orch_enabled:
        report_unfinished_runs_while_off(ledger_thread)
    else:
        start_run_host(run_host, ledger_thread)

    # 5. Initialize Resident CLI Engine Pool, Conversations, Prompt Bar & HUD
    engine_pool = EnginePool()
    engine_pool.start()  # Warm agy now so the first prompt does not wait for startup
    recorder = TranscriptRecorder(store=conversation_store)
    conversations = Conversations() if args.demo else Conversations(runs_root=ledger.default_runs_root())
    demo_state_path = (
        os.path.join(tempfile.gettempdir(), f"shadow-cursor-demo-{os.getpid()}", "hud.json")
        if args.demo
        else None
    )
    demo_capsule_path = (
        os.path.join(tempfile.gettempdir(), f"shadow-cursor-demo-{os.getpid()}", "capsule.json")
        if args.demo
        else None
    )
    # The bar, its response card and the HUD join the overlay's layer stack, so the order stays
    # bar > shadow cursor > response card > hud > drawings (#029, #062)
    prompt_bar = PromptBarWindow(engine_pool, command_queue, recorder=recorder,
                                 stack=overlay.stack, overlay=overlay, run_host=run_host,
                                 conversations=conversations, state_path=demo_capsule_path)
    runs_root = None if args.demo else ledger.default_runs_root()
    middleman_artifacts = build_middleman_artifacts(args.demo, runs_root=runs_root)
    # The middle-man's turn controller (#063 MM3), on the Qt thread, with the timeline thread the
    # HUD shows; None in --demo, when it is turned off, or when it couldn't be built
    timeline = conversations.timeline()
    middleman_turns = build_middleman_turns(
        args.demo,
        timeline,
        conversation_store,
        overlay,
        engine_pool,
        tools=middleman_tools,
        command_queue=command_queue,
        show_card=getattr(prompt_bar, "show_middleman_card", None),
        capture_fn=screen_capture.capture_cursor_monitor_to_file,
        run_host=run_host,
        artifacts=middleman_artifacts,
    )
    if middleman_turns is not None:
        print(middleman_target_text(middleman_turns))
        mm_host = getattr(middleman_turns, "_host", None) or getattr(middleman_turns, "host", None)
        if mm_host is not None:
            target_state.add_listener(lambda old, new: mm_host.end_session_for_target_change())
    hud = HudWindow(engine_pool, timeline, prompt_bar=prompt_bar,
                    stack=overlay.stack, overlay=overlay, state_path=demo_state_path,
                    turns=middleman_turns)
    prompt_bar.set_hud(hud)
    prompt_bar.set_middleman_turns(middleman_turns)  # None in --demo, when off, or when it couldn't be built
    if middleman_turns is not None:
        hud.elevation_approved.connect(middleman_turns.approve_elevation)
        hud.elevation_declined.connect(middleman_turns.decline_elevation)
        hud.artifact_open_requested.connect(middleman_turns.open_artifact)
        hud.artifact_save_as_requested.connect(middleman_turns.save_artifact)

    # Passive foreground focus tracker (#090)
    focus_tracker = get_focus_tracker(
        own_hwnds_provider=getattr(prompt_bar, "_own_hwnds", lambda: set())
    )
    focus_tracker.start()

    # 6. Start Global Hotkey Listener (Ctrl + Alt + Space)
    hotkey_listener = GlobalHotkeyListener()
    hotkey_listener.hotkey_triggered.connect(prompt_bar.toggle_bar)
    hotkey_listener.start()

    # 6b. Global Shift+Esc cancel hotkey (#162b): registered only while a typed prompt is busy.
    cancel_hotkey = GlobalCancelHotkey()
    if hasattr(prompt_bar, "set_cancel_hotkey"):
        prompt_bar.set_cancel_hotkey(cancel_hotkey)
    cancel_hotkey.start()

    if args.demo:
        settings_editor = None
    else:
        settings_editor = SettingsEditor(
            settings_path(os.environ),
            launch_names(),
            recycle=engine_pool.recycle_when_idle,
        )

    # 7. Initialize Full Shadow Dashboard Stage (#044); ledger-backed by default, or --demo for
    # sample-data screenshots (#038 Phase 2)
    dashboard_canvas = DashboardCanvas(
        demo=args.demo,
        run_host=run_host,
        run_watcher=run_watcher,
        conversation_store=conversation_store,
        artifacts=middleman_artifacts,
        target_state=target_state,
        settings_editor=settings_editor,
    )
    prompt_bar.turn_recorded.connect(dashboard_canvas.inspector_widget.work_log_view.add_prompt_turn)

    # Register Alt + F2 global hotkey for Dashboard Mode
    try:
        import keyboard
        from PyQt6.QtCore import QTimer
        keyboard.add_hotkey(
            DASHBOARD_CONFIG.hotkey,
            lambda: QTimer.singleShot(0, dashboard_canvas.toggle_dashboard),
        )
        print(f"[Shadow Cursor] Full Shadow Hotkey: Press {DASHBOARD_CONFIG.hotkey.upper()} to toggle dashboard.")
    except Exception as e:
        print(f"[Shadow Cursor] Global hotkey ({DASHBOARD_CONFIG.hotkey}) unavailable: {e}", flush=True)

    def _cleanup_dashboard():
        try:
            dashboard_canvas.close()
        except Exception:  # noqa: BLE001 -- best-effort shutdown cleanup; must not abort remaining quit steps
            pass

    def _cleanup_hotkeys():
        try:
            import keyboard
            keyboard.unhook_all_hotkeys()
        except Exception:  # noqa: BLE001 -- best-effort shutdown cleanup; must not abort remaining quit steps
            pass

    def _cleanup_focus_tracker():
        try:
            focus_tracker.stop()
        except Exception:  # noqa: BLE001 -- best-effort shutdown cleanup; must not abort remaining quit steps
            pass

    # Clean shutdown (#034): Ctrl+C quits the event loop instead of aborting inside a Qt callback,
    # so this cleanup runs and the claude/agy processes are stopped
    app.aboutToQuit.connect(make_cleanup(cleanup_steps(
        hotkey_listener, run_host, engine_pool, _cleanup_hotkeys, _cleanup_dashboard, run_watcher,
        conversation_store=conversation_store, middleman_turns=middleman_turns, middleman_tools=middleman_tools,
        cancel_hotkey=cancel_hotkey,
    )))
    app.aboutToQuit.connect(_cleanup_focus_tracker)
    interrupt_timer = install_quit_on_interrupt(app)  # noqa: F841 - must live as long as the app

    # Tray icon with Quit (#040) and Toggle Full Shadow (#044)
    tray = install_tray(
        app,
        on_toggle_dashboard=dashboard_canvas.toggle_dashboard,
        hide_from_capture=CAPTURE_EXCLUSION.hidden,
        on_hide_from_capture=CAPTURE_EXCLUSION.set_hidden,
        hide_at_startup=hide_at_startup,
        on_hide_at_startup=lambda on: save_hide_at_startup(CAPTURE_CONFIG.settings_path, on),
        on_clear_drawings=overlay.clear_all,
    )

    # 8. The live run outside the dashboard (#038 O7): the overlay's AmbientRunPill and rate-capped
    # tray toasts follow the RunWatcher, which starts polling now
    toasts = TrayToasts(tray) if run_watcher is not None and tray is not None else None
    connect_run_watcher(run_watcher, overlay=overlay, dashboard=dashboard_canvas, toasts=toasts)

    print(f"[Shadow Cursor] Press Ctrl+C in this terminal to quit.")
    if tray is not None and tray.visible:
        print(f"[Shadow Cursor] Tray icon active: right-click it and choose Quit.")

    # Run the Qt event loop
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
