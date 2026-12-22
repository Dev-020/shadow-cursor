"""#099: only one Shadow Cursor at a time.

A per-user named mutex (`Local\\ShadowCursor.App`) is claimed first thing in `src/main.py`. A second
start finds it taken, says so and exits before it touches the log, the bridge, the hotkeys or any
window. Windows releases the mutex when the process ends (a crash or End task too), so nothing
stale can block a start.

The guard is a convenience, not a security boundary: when the mutex can't be made at all, the start
goes ahead ("unavailable"). Standard library and ctypes only, no `src` imports: this runs before
anything else in `main.py`."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Callable, Optional

MUTEX_NAME = r"Local\ShadowCursor.App"
ALREADY_RUNNING_MESSAGE = "Shadow Cursor is already running. Use its tray icon to open or quit it."
ALREADY_RUNNING_EXIT_CODE = 3
# A test seam, undocumented: the tests claim their own mutex so none of them touches the real one.
INSTANCE_MUTEX_VAR = "SHADOW_CURSOR_INSTANCE_MUTEX"

ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183
_SYNCHRONIZE = 0x00100000
_MB_ICONINFORMATION = 0x40


@dataclass(frozen=True)
class MutexCalls:
    """The two kernel calls, injectable so tests pass fakes."""
    create: Callable[[str], tuple[int, int]]  # (handle, last_error); handle 0 on failure
    close: Callable[[int], None]


def _real_calls() -> MutexCalls:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    def create(name: str) -> tuple[int, int]:
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, name)
        return (handle or 0), ctypes.get_last_error()

    def close(handle: int) -> None:
        kernel32.CloseHandle(handle)

    return MutexCalls(create=create, close=close)


# Handles this process holds, by mutex name. Never closed by the app: Windows frees them at exit.
# Touched only on the main thread at startup (and in tests via release_single_instance).
_held: dict[str, int] = {}


def claim_single_instance(name: str = MUTEX_NAME, calls: Optional[MutexCalls] = None) -> str:
    """"claimed" (this process now holds the mutex), "running" (another one does), or
    "unavailable" (the mutex couldn't be made: start anyway)."""
    try:
        if name in _held:
            return "running"
        if calls is None:
            if sys.platform != "win32":
                return "unavailable"
            calls = _real_calls()
        handle, last_error = calls.create(name)
        if not handle:
            if last_error == ERROR_ACCESS_DENIED:
                return "running"
            return "unavailable"
        if last_error == ERROR_ALREADY_EXISTS:
            calls.close(handle)
            return "running"
        _held[name] = handle
        return "claimed"
    except Exception as exc:  # noqa: BLE001 -- best-effort mutex; start anyway on failure
        print(f"[Shadow Cursor] single_instance: {exc}", flush=True)
        return "unavailable"


def release_single_instance(name: str = MUTEX_NAME, calls: Optional[MutexCalls] = None) -> None:
    """Close and forget a held handle. For tests only; the app never calls it."""
    handle = _held.pop(name, None)
    if handle is None:
        return
    try:
        if calls is None:
            calls = _real_calls()
        calls.close(handle)
    except Exception:  # noqa: BLE001 -- test-only best-effort mutex handle close
        pass


def is_instance_running(name: Optional[str] = None) -> bool:
    """True when another process holds the instance mutex (including elevated ones)."""
    target = name if name is not None else (os.environ.get(INSTANCE_MUTEX_VAR) or MUTEX_NAME)
    if target in _held:
        return True
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ctypes.set_last_error(0)
    handle = kernel32.OpenMutexW(_SYNCHRONIZE, False, target)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return ctypes.get_last_error() == ERROR_ACCESS_DENIED


def _message_box(message: str) -> None:
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, message, "Shadow Cursor", _MB_ICONINFORMATION)


def guard_single_instance(
    argv: list[str],
    no_console: bool,
    *,
    claim: Optional[Callable[[], str]] = None,
    out: Callable[[str], object] = print,
    show_box: Optional[Callable[[str], object]] = None,
) -> str:
    """Claim the instance mutex for this start. Returns "skipped" (`-h`/`--help`: help stays
    readable while the app runs), "claimed" or "unavailable". When another instance runs: says so
    (a printed line, plus a message box without a console) and exits with code 3."""
    if "-h" in argv or "--help" in argv:
        return "skipped"
    # The mutex name is read now (not at import): the tests point it at their own.
    result = claim() if claim is not None else claim_single_instance(os.environ.get(INSTANCE_MUTEX_VAR) or MUTEX_NAME)
    if result == "running":
        out(f"[Shadow Cursor] {ALREADY_RUNNING_MESSAGE}")
        if no_console:
            (show_box or _message_box)(ALREADY_RUNNING_MESSAGE)
        sys.exit(ALREADY_RUNNING_EXIT_CODE)
    return result
