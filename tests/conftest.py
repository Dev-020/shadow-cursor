"""
Shared pytest fixtures.

#038 O1 S3 nit: closing ledger connections after every test lets Windows delete pytest's
`tmp_path` folder afterwards. An open sqlite3 connection is an open file handle, and Windows
(unlike POSIX) refuses to delete a file -- or a directory containing one -- while any handle to
it is still open, which otherwise surfaces as WinError 32 from tmp_path's own teardown.
"""

from __future__ import annotations

import gc
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
from collections.abc import Collection, Iterable, MutableMapping
from pathlib import Path

# #038 live-check review (B1): `src.config` reads the SHADOW_CURSOR_* overrides (target repo,
# orchestrator engine, per-role models and efforts, ...) when its configs are built at import. A
# test run from a shell that exports them -- the live check's -- would otherwise point the suite at
# the user's repo and engines. Clear them before anything from `src` is imported; tests that need
# one set it with monkeypatch.
#
# #081 A0: one name is kept. SHADOW_CURSOR_DESKTOP_TESTS is the desktop tests' own switch
# (tests/test_desktop_protection.py reads it in a module-level skipif, after this file has run);
# it selects which tests run and points the app at nothing. Clearing it made those tests skip
# always, even with their documented command.
DESKTOP_TESTS_VAR = "SHADOW_CURSOR_DESKTOP_TESTS"

# #088: the second kept name. `src.config` loads the repo's `.env` when imported, which would put
# the user's SHADOW_CURSOR_* settings (a target repo, say) back after the clearing below. This
# switch makes it skip `.env`; it is set to "1" right after the clearing, and subprocesses the
# tests start inherit it.
SKIP_DOTENV_VAR = "SHADOW_CURSOR_SKIP_DOTENV"

# #099: the third kept name. `src/main.py` claims a per-user mutex first thing; a test that starts it
# in a subprocess must not claim the real `Local\ShadowCursor.App`, which a running Shadow Cursor
# holds. This override names a mutex of the run's own; subprocesses inherit it.
INSTANCE_MUTEX_VAR = "SHADOW_CURSOR_INSTANCE_MUTEX"


def _clear_shadow_cursor_env(
    environ: MutableMapping[str, str],
    keep: frozenset[str] = frozenset({DESKTOP_TESTS_VAR, SKIP_DOTENV_VAR, INSTANCE_MUTEX_VAR}),
) -> None:
    """Delete every SHADOW_CURSOR_* name (case-insensitive) from `environ` except those in `keep`."""
    for name in [n for n in environ if n.upper().startswith("SHADOW_CURSOR_") and n not in keep]:
        del environ[name]


_clear_shadow_cursor_env(os.environ)
os.environ[SKIP_DOTENV_VAR] = "1"  # #088: after the clearing, before any `src` import
os.environ[INSTANCE_MUTEX_VAR] = rf"Local\ShadowCursor.Tests-{os.getpid()}-{uuid.uuid4().hex[:8]}"  # #099

# #062 H1 step 1: redirect LOCALAPPDATA to a session scratch folder before `src.config` or any
# other `src` module is imported, so default `HistoryConfig`, `EngineConfig` and
# `ledger.default_runs_root()` paths never touch the user's real `%LOCALAPPDATA%\ShadowCursor`.
_REAL_LOCALAPPDATA_VAR = "SC_TEST_REAL_LOCALAPPDATA"
if _REAL_LOCALAPPDATA_VAR in os.environ:
    REAL_LOCALAPPDATA: str | None = os.environ[_REAL_LOCALAPPDATA_VAR] or None
else:
    REAL_LOCALAPPDATA = os.environ.get("LOCALAPPDATA")
    os.environ[_REAL_LOCALAPPDATA_VAR] = REAL_LOCALAPPDATA or ""
TEST_LOCALAPPDATA: str = tempfile.mkdtemp(prefix="shadow-cursor-tests-")
os.environ["LOCALAPPDATA"] = TEST_LOCALAPPDATA

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from src.orchestration import ledger

def _stderr_note(text: str) -> None:
    """Write to the real stderr; never raise (pytest's console capture can leave it a dead handle)."""
    for stream in (sys.__stderr__, sys.stderr):
        if stream is None:
            continue
        try:
            stream.write(text if text.endswith("\n") else text + "\n")
            stream.flush()
            return
        except (OSError, ValueError, AttributeError):
            continue


# #066 item 5: catch exceptions escaping Qt slots so they fail the test instead of aborting.
_QT_SLOT_EXCEPTIONS: list[tuple[type[BaseException], BaseException, object]] = []
_PREV_EXCEPTHOOK = sys.excepthook


def _qt_slot_excepthook(exc_type, exc_value, exc_tb):
    _QT_SLOT_EXCEPTIONS.append((exc_type, exc_value, exc_tb))
    _stderr_note("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
    if _PREV_EXCEPTHOOK is not sys.__excepthook__:
        _PREV_EXCEPTHOOK(exc_type, exc_value, exc_tb)


sys.excepthook = _qt_slot_excepthook


# #133 Wanted 3: worktree and branch guard.
def _guard_repo() -> Path:
    override = os.environ.get("SC_TEST_GUARD_REPO")
    return Path(override) if override else Path(__file__).resolve().parents[1]


def _is_git_repo(repo: Path) -> bool:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0
    except OSError:
        return False


def _repo_refs_snapshot(repo: Path) -> tuple[dict[str, str | None], frozenset[str]]:
    if not _is_git_repo(repo):
        return {}, frozenset()
    try:
        wt_res = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
        br_res = subprocess.run(
            ["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", "refs/heads"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return {}, frozenset()

    if wt_res.returncode != 0 or br_res.returncode != 0:
        return {}, frozenset()

    worktrees: dict[str, str | None] = {}
    current_wt: str | None = None
    for line in wt_res.stdout.splitlines():
        if line.startswith("worktree "):
            current_wt = line[len("worktree "):].strip()
            worktrees[current_wt] = None
        elif line.startswith("branch ") and current_wt is not None:
            worktrees[current_wt] = line[len("branch "):].strip()
        elif not line.strip():
            current_wt = None

    branches = frozenset(
        line.strip()
        for line in br_res.stdout.splitlines()
        if line.strip()
    )
    return worktrees, branches


def _added(before: Collection[str], after: Collection[str]) -> list[str]:
    return sorted(set(after) - set(before))


def _norm_guard_path(path: str | Path) -> str:
    try:
        resolved = str(Path(path).resolve())
    except OSError:
        resolved = os.path.abspath(str(path))
    return resolved.replace("\\", "/").rstrip("/").casefold()


def _under(path: str | Path, roots: Iterable[Path]) -> bool:
    norm_p = _norm_guard_path(path)
    for root in roots:
        norm_r = _norm_guard_path(root)
        if norm_r and (norm_p == norm_r or norm_p.startswith(norm_r + "/")):
            return True
    return False


def _test_made(
    added_worktrees: dict[str, str | None],
    added_branches: set[str],
    temp_roots: list[Path],
) -> tuple[list[str], list[str]]:
    flagged_wt: list[str] = []
    non_temp_branches: set[str] = set()
    for wt_path, branch_ref in added_worktrees.items():
        if _under(wt_path, temp_roots):
            flagged_wt.append(wt_path)
        elif branch_ref is not None:
            non_temp_branches.add(branch_ref)
    flagged_br = sorted(br for br in added_branches if br not in non_temp_branches)
    return sorted(flagged_wt), flagged_br


def _guard_temp_roots(session) -> list[Path]:
    override = os.environ.get("SC_TEST_GUARD_TEMP_ROOTS")
    if override is not None:
        return [Path(p) for p in override.split(os.pathsep) if p]
    roots: list[Path] = [Path(tempfile.gettempdir()), Path(TEST_LOCALAPPDATA)]
    config = getattr(session, "config", None)
    tmp_factory = getattr(config, "_tmp_path_factory", None) if config is not None else None
    if tmp_factory is not None:
        try:
            basetemp = tmp_factory.getbasetemp()
        except Exception:
            basetemp = None
        if basetemp is not None:
            roots.append(Path(basetemp))
    return roots


_GUARD_ACTIVE: bool = False
_SESSION_GUARD_REPO: Path | None = None
_INITIAL_WORKTREES: dict[str, str | None] = {}
_INITIAL_BRANCHES: frozenset[str] = frozenset()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "medium: one machine (real Qt windows, git repos in temp folders, subprocesses, threads, fake CLIs, localhost)",
    )
    config.addinivalue_line(
        "markers",
        "large: a real desktop, real CLIs, or several processes end to end",
    )
    # ziamath 0.13 and ziafont import `importlib.resources as pkg_resources` (the standard library, not
    # setuptools) and call its `path()`, which Python 3.12 deprecates. It fires once, at import. We can't
    # change the library (#158 replaces it); every other DeprecationWarning stays visible.
    config.addinivalue_line(
        "filterwarnings",
        r"ignore:path is deprecated\. Use files\(\) instead:DeprecationWarning",
    )


def pytest_sessionstart(session):
    global _GUARD_ACTIVE, _SESSION_GUARD_REPO, _INITIAL_WORKTREES, _INITIAL_BRANCHES
    if hasattr(session.config, "workerinput"):
        return
    repo = _guard_repo()
    if _is_git_repo(repo):
        _SESSION_GUARD_REPO = repo
        _INITIAL_WORKTREES, _INITIAL_BRANCHES = _repo_refs_snapshot(repo)
        _GUARD_ACTIVE = True


def pytest_sessionfinish(session, exitstatus):
    ledger.close_connections()
    shutil.rmtree(TEST_LOCALAPPDATA, ignore_errors=True)
    if hasattr(session.config, "workerinput"):
        return
    if _GUARD_ACTIVE and _SESSION_GUARD_REPO is not None:
        if _is_git_repo(_SESSION_GUARD_REPO):
            after_wt, after_br = _repo_refs_snapshot(_SESSION_GUARD_REPO)
            added_wt_paths = _added(_INITIAL_WORKTREES, after_wt)
            added_wt_map = {wt: after_wt[wt] for wt in added_wt_paths}
            added_br_set = set(_added(_INITIAL_BRANCHES, after_br))
            flagged_wt, flagged_br = _test_made(
                added_wt_map,
                added_br_set,
                _guard_temp_roots(session),
            )
            flagged_wt_set = set(flagged_wt)
            flagged_br_set = set(flagged_br)
            for wt in flagged_wt:
                _stderr_note(f"test run added worktree {wt}")
            for br in flagged_br:
                _stderr_note(f"test run added branch {br}")
            for wt in added_wt_paths:
                if wt not in flagged_wt_set:
                    _stderr_note(f"not flagged: worktree {wt} (outside temp)")
            for br in sorted(added_br_set):
                if br not in flagged_br_set:
                    _stderr_note(f"not flagged: branch {br} (outside temp)")
            if flagged_wt or flagged_br:
                session.exitstatus = 1


@pytest.fixture(autouse=True)
def _fail_on_qt_slot_exception():
    _QT_SLOT_EXCEPTIONS.clear()
    yield
    if _QT_SLOT_EXCEPTIONS:
        exc_type, exc_value, _ = _QT_SLOT_EXCEPTIONS[0]
        _QT_SLOT_EXCEPTIONS.clear()
        pytest.fail(f"an exception escaped a Qt slot: {exc_type.__name__}: {exc_value}")


# ShadowCursorMathRenderer is the app's long-lived idle worker thread; keep it out of leaked-thread waits.
_THREAD_ALLOWLIST = frozenset({"ShadowCursorMathRenderer"})


@pytest.fixture(scope="module", autouse=True)
def _module_boundary_teardown(request):
    from PyQt6 import sip
    from PyQt6.QtCore import QCoreApplication, QEvent
    from PyQt6.QtGui import QGuiApplication
    from PyQt6.QtWidgets import QApplication
    from src.config import HISTORY_CONFIG

    start_record_transcript = HISTORY_CONFIG.record_transcript
    start_env = {
        k: v for k, v in os.environ.items() if k.upper().startswith("SHADOW_CURSOR_")
    }
    start_thread_idents = {t.ident for t in threading.enumerate()}

    def _safe_unwrap(obj) -> int | None:
        try:
            if sip.isdeleted(obj):
                return None
            return sip.unwrapinstance(obj)
        except RuntimeError:
            return None

    start_qt = QApplication.instance()
    start_gui = QGuiApplication.instance()
    start_widgets = {
        ptr for w in (start_qt.topLevelWidgets() if isinstance(start_qt, QApplication) else ())
        if (ptr := _safe_unwrap(w)) is not None
    }
    start_windows = {
        ptr for win in (start_gui.topLevelWindows() if isinstance(start_gui, QGuiApplication) else ())
        if (ptr := _safe_unwrap(win)) is not None
    }

    yield

    end_qt = QApplication.instance()
    end_gui = QGuiApplication.instance()
    if isinstance(end_gui, QGuiApplication):
        def _close_new_top_levels() -> None:
            cur_qt = QApplication.instance()
            cur_gui = QGuiApplication.instance()
            widget_handles = set()
            if isinstance(cur_qt, QApplication):
                for w in list(cur_qt.topLevelWidgets()):
                    try:
                        h = w.windowHandle()
                        if h is not None:
                            ptr = _safe_unwrap(h)
                            if ptr is not None:
                                widget_handles.add(ptr)
                    except RuntimeError:
                        pass

            if isinstance(cur_gui, QGuiApplication):
                for win in list(cur_gui.topLevelWindows()):
                    ptr = _safe_unwrap(win)
                    if ptr is not None and ptr not in start_windows and ptr not in widget_handles:
                        try:
                            win.close()
                            win.destroy()
                            win.deleteLater()
                        except RuntimeError:
                            pass

            if isinstance(cur_qt, QApplication):
                for w in list(cur_qt.topLevelWidgets()):
                    ptr = _safe_unwrap(w)
                    if ptr is not None and ptr not in start_widgets:
                        try:
                            w.close()
                            w.deleteLater()
                        except RuntimeError:
                            pass

        _close_new_top_levels()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        end_gui.processEvents()
        gc.collect()
        _close_new_top_levels()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        end_gui.processEvents()

    HISTORY_CONFIG.record_transcript = start_record_transcript

    # #102: prevent transcripts written in shared TEST_LOCALAPPDATA from leaking into later test modules.
    shutil.rmtree(os.path.join(TEST_LOCALAPPDATA, "ShadowCursor", "transcripts"), ignore_errors=True)

    for k in [k for k in os.environ if k.upper().startswith("SHADOW_CURSOR_")]:
        if k not in start_env:
            del os.environ[k]
    for k, v in start_env.items():
        os.environ[k] = v

    mod_name = getattr(request.module, "__name__", "<module>")
    for t in threading.enumerate():
        if t.ident in start_thread_idents or t.name == "MainThread" or t.name in _THREAD_ALLOWLIST:
            continue
        if (
            t.name.startswith("ShadowCursor")
            or t.name.startswith("mm-tools_")
            or "_stderr_loop" in t.name
            or "_stdout_loop" in t.name
        ):
            t.join(timeout=2.0)
            if t.is_alive():
                _stderr_note(f"leaked thread {t.name} after {mod_name}")


@pytest.fixture(autouse=True)
def _close_ledger_connections_after_test():
    os.environ.pop("SC_BRIDGE_TOKEN", None)
    yield
    os.environ.pop("SC_BRIDGE_TOKEN", None)
    ledger.close_connections()


@pytest.fixture(scope="session")
def _app_identity_scratch(tmp_path_factory):
    return tmp_path_factory.mktemp("app-identity")


@pytest.fixture(autouse=True)
def _no_real_app_identity(monkeypatch, _app_identity_scratch):
    """#038 issue 21: no test sets this process's real app id, writes the real registry or the
    real %LOCALAPPDATA%. A test that reaches `install_app_identity` or `write_app_icon` without its
    own seam (main() with every piece faked, say) gets a recorder and a temp icon path instead.

    Review nit N7: the two Windows calls themselves (`_set_app_id`, `_register`) are recorders
    too, so even a direct call can't reach the real API. Function-scoped, through monkeypatch:
    each test's changes are undone after it, and `src.app_identity` itself holds no test hook, so
    importing it outside pytest is unaffected (tests/test_app_identity.py checks that in a
    process of its own)."""
    from src import app_identity

    calls = []

    def set_app_id(app_id):
        calls.append(("set_app_id", app_id))

    def register(*args):
        calls.append(("register", *args))

    monkeypatch.setattr(app_identity, "_set_app_id", set_app_id)
    monkeypatch.setattr(app_identity, "_register", register)
    monkeypatch.setattr(app_identity, "real_calls", lambda: app_identity.IdentityCalls(
        set_app_id=set_app_id, register=register,
    ))
    monkeypatch.setattr(app_identity, "app_icon_path",
                        lambda localappdata=None: _app_identity_scratch / app_identity.APP_ICON_FILE)
    return calls


@pytest.fixture(autouse=True)
def _pin_drawing_engine_to_widgets(monkeypatch):
    """#081 A2b Decision 14: tests stay on 'widgets' so no normal-run test builds a
    real Qt Quick window by accident; tests that want 'quick' pass drawing_engine=
    and a fake or test factory."""
    from src.config import VISUAL_CONFIG
    monkeypatch.setattr(VISUAL_CONFIG, "drawing_engine", "widgets")


@pytest.fixture(autouse=True)
def _isolate_orchestration_target_repo(monkeypatch):
    from src.config import ORCHESTRATION_CONFIG
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "target_repo", None)


# Files whose tests create a HudWindow. The flush used to sit in HudWindow.closeEvent (#151); it costs
# time with real windows (about +10 s over these files), so only these files get it, not the whole suite.
_HUD_FLUSH_FILES = frozenset({
    "test_hud.py", "test_hud_artifact.py", "test_hud_elevation.py", "test_deeper_seam.py",
    "test_prompt_bar_deeper.py", "test_main_wiring.py", "test_window_protection.py",
})


@pytest.fixture(autouse=True)
def _flush_qt_events_after_test(request):
    """Flush pending Qt events and deferred deletions after each HUD test (moved from HudWindow.closeEvent, #151)."""
    yield
    if os.path.basename(str(request.node.fspath)) not in _HUD_FLUSH_FILES:
        return
    from PyQt6.QtCore import QCoreApplication, QEvent
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        app.processEvents()


@pytest.fixture
def orchestrator_on(monkeypatch):
    """Turn the orchestrator switch on for a test or module (non-autouse, #169)."""
    from src.config import ORCHESTRATION_CONFIG

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", True)
    monkeypatch.setenv("SHADOW_CURSOR_ORCHESTRATOR_ENABLED", "1")
    return ORCHESTRATION_CONFIG


@pytest.fixture(autouse=True)
def _never_steal_the_real_foreground(request, monkeypatch):
    """Tests never run the foreground unlock against the user's real desktop.

    `exclude_from_screen_capture` (called on every window a test shows) also runs
    `allow_modal_foreground_activation`, which sends a no-op key, attaches this thread's input to the
    thread of whatever window the user has in front, and calls `SetForegroundWindow`. In a parallel run
    that moves the user's focus, and it hung a worker for good once (the run stalled in
    `win32_window._finish`, 2026-12-12). `tests/test_hotkey.py` tests the function itself with fake
    Win32 objects, and the desktop tests (SHADOW_CURSOR_DESKTOP_TESTS=1) want the real thing: both keep it.
    """
    if os.path.basename(str(request.node.fspath)) == "test_hotkey.py" or os.environ.get("SHADOW_CURSOR_DESKTOP_TESTS") == "1":
        return
    from src import win32_window

    monkeypatch.setattr(win32_window, "allow_modal_foreground_activation", lambda hwnd: False)
