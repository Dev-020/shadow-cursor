"""
Which Shadow Cursor windows screen capture can see (backlog #031).

Every Shadow Cursor window is registered here when it shows (`win32_window.exclude_from_screen_capture`).
By default they stay capturable, so the Snipping Tool, screen sharing and recording show them. They
are excluded (`WDA_EXCLUDEFROMCAPTURE`) only for the length of Shadow Cursor's own `mss` grab, so the
model never sees Shadow Cursor in the screenshot it answers about; or for as long as the session
toggle "Hide from screen capture" is on, which brings back the former always-excluded behaviour.

Why it is built this way (probe: internal notes):

* The change applies to the very next grab, so no `DwmFlush` and no wait are needed.
* Any thread may set the affinity. The prompt bar and the HUD capture on the Qt thread, the
  middle-man's look tool on a background thread, so captures can overlap. A counter decides: the
  first capture to enter excludes the windows, the last to leave restores them.
* The counter, the toggle and the window set change under one lock. The affinity calls (about 24
  microseconds each) run inside it; the grab itself never does.

"Always hide from screen capture at startup" is a small JSON file (`{"hide_at_startup": true}`,
`CAPTURE_CONFIG.settings_path`) that sets the session toggle at launch. It moves into #067's
settings file once that exists.

Qt-free, and it imports nothing from `src.win32_window` (that module imports this one).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from contextlib import contextmanager
from typing import Callable, Optional

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _log(msg: str) -> None:
    print(msg, flush=True)


def _win32_set_affinity() -> Callable[[int, int], bool]:
    """`SetWindowDisplayAffinity` on win32, a no-op elsewhere."""
    if sys.platform != "win32":
        return lambda hwnd, affinity: True
    import ctypes
    from ctypes import wintypes

    # A private library handle, so the argument types set here don't leak into ctypes.windll.user32
    function = ctypes.WinDLL("user32").SetWindowDisplayAffinity
    function.argtypes = [wintypes.HWND, wintypes.DWORD]
    function.restype = wintypes.BOOL
    return lambda hwnd, affinity: bool(function(hwnd, affinity))


def _win32_is_window() -> Callable[[int], bool]:
    """`IsWindow` on win32; elsewhere every handle counts as alive."""
    if sys.platform != "win32":
        return lambda hwnd: True
    import ctypes
    from ctypes import wintypes

    function = ctypes.WinDLL("user32").IsWindow
    function.argtypes = [wintypes.HWND]
    function.restype = wintypes.BOOL
    return lambda hwnd: bool(function(hwnd))


class CaptureExclusion:
    """
    The shared guard. `register` every window; wrap each screen grab in `during_capture()`.

    `set_affinity(hwnd, affinity) -> bool` and `is_window(hwnd) -> bool` are injectable so tests
    never touch a real window; `log(msg)` receives the finished line, "[Shadow Cursor]" prefix included.
    """

    def __init__(self,
                 set_affinity: Optional[Callable[[int, int], bool]] = None,
                 is_window: Optional[Callable[[int], bool]] = None,
                 log: Optional[Callable[[str], None]] = None):
        self._set_affinity = set_affinity or _win32_set_affinity()
        self._is_window = is_window or _win32_is_window()
        self._log = log or _log
        self._lock = threading.Lock()
        self._windows: set[int] = set()
        self._warned: set[int] = set()
        self._captures = 0
        self._hidden = False

    @property
    def hidden(self) -> bool:
        """True while the session toggle "Hide from screen capture" is on."""
        with self._lock:
            return self._hidden

    @property
    def excluded(self) -> bool:
        """True while the windows are excluded: the toggle is on or a capture is running."""
        with self._lock:
            return self._hidden or self._captures > 0

    def register(self, hwnd: int) -> None:
        """
        Adds a window and gives it the current state at once: excluded while a capture is running
        or the toggle is on, capturable otherwise. A window can show mid-capture, and a window Qt
        recreates has a new handle. Registering the same handle again is harmless.
        """
        hwnd = int(hwnd)
        warnings: list[str] = []
        with self._lock:
            self._windows.add(hwnd)
            self._prune()
            if hwnd in self._windows:
                warnings = self._apply((hwnd,), self._wanted())
        self._emit_warnings(warnings)

    @contextmanager
    def during_capture(self):
        """
        Excludes every registered window for the body, which should be the `sct.grab(...)` call and
        nothing else. Overlapping captures share one exclusion: the last to leave restores the
        windows, unless the toggle is on. Leaving always runs, including when the grab raises, and
        a failed affinity call never stops the capture.
        """
        warnings: list[str] = []
        entered = False
        try:
            with self._lock:
                self._captures += 1
                entered = True
                if self._captures == 1 and not self._hidden:
                    self._prune()
                    warnings = self._apply(self._windows, WDA_EXCLUDEFROMCAPTURE)
            self._emit_warnings(warnings)
            yield
        finally:
            if entered:
                restore_warnings: list[str] = []
                with self._lock:
                    if self._captures > 0:
                        self._captures -= 1
                    if self._captures == 0 and not self._hidden:
                        self._prune()
                        restore_warnings = self._apply(self._windows, WDA_NONE)
                self._emit_warnings(restore_warnings)

    def set_hidden(self, on: bool) -> None:
        """
        The session toggle. On: every window is excluded now. Off: they are restored now, unless a
        capture is running, in which case the last capture to leave restores them.
        """
        on = bool(on)
        warnings: list[str] = []
        with self._lock:
            if on == self._hidden:
                return
            self._hidden = on
            if on:
                self._prune()
                warnings = self._apply(self._windows, WDA_EXCLUDEFROMCAPTURE)
            elif self._captures == 0:
                self._prune()
                warnings = self._apply(self._windows, WDA_NONE)
        self._emit_warnings(warnings)
        try:
            self._log(f"[Shadow Cursor] Hidden from screen capture: {'on' if on else 'off'}")
        except Exception:  # noqa: BLE001 -- best-effort diagnostic log
            pass

    def _wanted(self) -> int:
        return WDA_EXCLUDEFROMCAPTURE if (self._hidden or self._captures > 0) else WDA_NONE

    def _prune(self) -> None:
        """Drops handles whose window no longer exists. The caller holds the lock."""
        for hwnd in list(self._windows):
            try:
                alive = self._is_window(hwnd)
            except Exception as exc:  # noqa: BLE001 -- assume window is still alive if probe fails
                from src.transcript import log_once

                log_once(f"capture_exclusion: _is_window probe failed: {exc}")
                alive = True
            if not alive:
                self._windows.discard(hwnd)
                self._warned.discard(hwnd)

    def _apply(self, hwnds, affinity: int) -> list[str]:
        """Sets the affinity of each window. Returns warning lines (logged once per handle, after
        releasing the lock) and never raises."""
        warnings: list[str] = []
        for hwnd in list(hwnds):
            try:
                ok = self._set_affinity(hwnd, affinity)
            except Exception:
                ok = False
            if not ok and hwnd not in self._warned:
                self._warned.add(hwnd)
                warnings.append(f"[Shadow Cursor] Could not change capture visibility of window 0x{hwnd:X}")
        return warnings

    def _emit_warnings(self, warnings: list[str]) -> None:
        """Logs warning lines outside the lock, swallowing log errors."""
        for msg in warnings:
            try:
                self._log(msg)
            except Exception:
                pass


CAPTURE_EXCLUSION = CaptureExclusion()


def load_hide_at_startup(path: str, log: Callable[[str], None] = _log) -> bool:
    """
    Whether Shadow Cursor should start hidden from screen capture. A missing file means false. An
    unreadable or malformed file, or one with the wrong type, also means false, with one log line
    naming the file. Never raises.
    """
    try:
        with open(os.fspath(path), "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        return False
    except Exception as exc:
        log(f"[Shadow Cursor] Could not read the capture setting from {path}: {exc}; "
            "starting capturable")
        return False
    value = data.get("hide_at_startup", False) if isinstance(data, dict) else None
    if not isinstance(value, bool):
        log(f"[Shadow Cursor] The capture setting in {path} is not {{\"hide_at_startup\": true|false}}; "
            "starting capturable")
        return False
    return value


def save_hide_at_startup(path: str, on: bool, log: Callable[[str], None] = _log) -> bool:
    """
    Atomically writes the startup setting (a sibling temporary file, then `os.replace`, like
    `hud_presence.save_hud_state`). Returns True when written; a failure is logged, never raised.
    """
    tmp_path: Optional[str] = None
    try:
        target = os.path.abspath(os.fspath(path))
        folder = os.path.dirname(target)
        os.makedirs(folder, exist_ok=True)
        payload = json.dumps({"hide_at_startup": bool(on)}, indent=2) + "\n"
        fd, tmp_path = tempfile.mkstemp(prefix=f".{os.path.basename(target)}.", suffix=".tmp", dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
        os.replace(tmp_path, target)
        tmp_path = None
        return True
    except Exception as exc:
        if tmp_path is not None:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        log(f"[Shadow Cursor] Could not save the capture setting to {path}: {exc}")
        return False


def apply_hide_at_startup(guard: CaptureExclusion, path: str,
                          log: Callable[[str], None] = _log) -> bool:
    """
    Sets the session toggle from the saved startup setting. `main()` calls it before the first
    window shows. Returns the value applied.
    """
    on = load_hide_at_startup(path, log)
    guard.set_hidden(on)
    return on
