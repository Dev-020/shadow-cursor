import ctypes
import platform
import threading
from typing import Callable, Iterable, Optional, Set

import win32gui

from src.transcript import log_once

# Win32 Constants
EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000

# WINEVENTPROC callback type
# void CALLBACK WinEventProc(HWINEVENTHOOK hWinEventHook, DWORD event, HWND hwnd, LONG idObject, LONG idChild, DWORD dwEventThread, DWORD dwmsEventTime);
WINEVENTPROC = ctypes.WINFUNCTYPE(
    None, 
    ctypes.c_void_p, # hWinEventHook
    ctypes.c_ulong,  # event
    ctypes.c_void_p, # hwnd
    ctypes.c_long,   # idObject
    ctypes.c_long,   # idChild
    ctypes.c_ulong,  # dwEventThread
    ctypes.c_ulong   # dwmsEventTime
)

def restore_target(
    current_fg: int, 
    own_hwnds: Set[int], 
    last_external: Optional[int],
    has_focus: bool = False,
) -> Optional[int]:
    """
    Decision helper to determine which window should receive focus back.
    
    If neither our window handles have foreground focus nor does the widget
    hold active UI focus (`has_focus`), we should NOT steal focus from the user.
    """
    if current_fg not in own_hwnds and not has_focus:
        return None
    
    # Current foreground is one of ours or widget held active UI focus.
    # Return last external if it's valid and not one of our own.
    if last_external is not None and last_external not in own_hwnds:
        return last_external
    
    return None

class FocusTracker:
    """
    Passively tracks the last external window that had foreground focus.
    """
    def __init__(self, own_hwnds_provider: Callable[[], Iterable[int]], disabled: bool = False):
        self.own_hwnds_provider = own_hwnds_provider
        self.disabled = disabled
        self.last_external_hwnd: Optional[int] = None
        self._hook: Optional[int] = None
        self._callback_ref = None # Keep reference to prevent GC
        
        if platform.system() != "Windows":
            self.disabled = True

    def on_foreground_changed(self, hwnd: int) -> None:
        """Updates the last known external HWND if the new foreground window is not ours."""
        if not hwnd:
            return
        
        own_hwnds = set(self.own_hwnds_provider())
        if hwnd not in own_hwnds:
            self.last_external_hwnd = hwnd

    def _callback(self, hWinEventHook, event, hwnd, idObject, idChild, dwEventThread, dwmsEventTime):
        # cast hwnd (void_p) to int
        hwnd_int = ctypes.cast(hwnd, ctypes.c_void_p).value
        self.on_foreground_changed(hwnd_int)

    def start(self) -> None:
        """Installs the Win32 event hook to monitor foreground changes."""
        if self.disabled or self._hook is not None:
            return

        try:
            user32 = ctypes.windll.user32
            self._callback_ref = WINEVENTPROC(self._callback)
            
            hook = user32.SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND,
                EVENT_SYSTEM_FOREGROUND,
                None,
                self._callback_ref,
                0,
                0,
                WINEVENT_OUTOFCONTEXT
            )
            if not hook:
                log_once("FocusTracker: SetWinEventHook returned null handle")
                self._hook = None
                self._callback_ref = None
                self.disabled = True
                return
            self._hook = hook
        except Exception as e:
            # Fail gracefully in environments where SetWinEventHook might fail
            print(f"FocusTracker: Failed to start hook: {e}")
            self.disabled = True

    def stop(self) -> None:
        """Removes the Win32 event hook."""
        if self._hook is not None:
            try:
                ctypes.windll.user32.UnhookWinEvent(self._hook)
            except Exception as e:
                print(f"FocusTracker: Failed to stop hook: {e}")
            finally:
                self._hook = None
                self._callback_ref = None


# Touched on the Qt GUI thread (and tests); guarded by _GLOBAL_TRACKER_LOCK.
_GLOBAL_TRACKER: Optional[FocusTracker] = None
_GLOBAL_TRACKER_LOCK = threading.Lock()


def get_focus_tracker(
    own_hwnds_provider: Optional[Callable[[], Iterable[int]]] = None,
    disabled: bool = False,
) -> FocusTracker:
    """Returns the process-wide FocusTracker singleton, initializing it if needed."""
    global _GLOBAL_TRACKER
    with _GLOBAL_TRACKER_LOCK:
        if _GLOBAL_TRACKER is None:
            provider = own_hwnds_provider if own_hwnds_provider is not None else (lambda: set())
            _GLOBAL_TRACKER = FocusTracker(provider, disabled=disabled)
        elif own_hwnds_provider is not None:
            _GLOBAL_TRACKER.own_hwnds_provider = own_hwnds_provider
        return _GLOBAL_TRACKER


def set_focus_tracker(tracker: Optional[FocusTracker]) -> None:
    """Sets or clears the process-wide FocusTracker singleton (useful in tests)."""
    global _GLOBAL_TRACKER
    with _GLOBAL_TRACKER_LOCK:
        _GLOBAL_TRACKER = tracker


def give_focus_back(
    own_hwnds: Iterable[int],
    previous_hwnd: Optional[int],
    had_focus: bool,
) -> None:
    """Returns foreground focus to the last external window when Shadow Cursor held focus."""
    tracker = get_focus_tracker()
    try:
        cur_fg = int(win32gui.GetForegroundWindow())
    except Exception as e:
        log_once(f"focus_tracker: give_focus_back GetForegroundWindow failed ({type(e).__name__})")
        cur_fg = 0
    target = restore_target(
        cur_fg,
        set(own_hwnds),
        tracker.last_external_hwnd or previous_hwnd,
        has_focus=bool(had_focus),
    )
    if target:
        try:
            win32gui.SetForegroundWindow(target)
        except Exception as e:
            log_once(f"focus_tracker: give_focus_back SetForegroundWindow failed ({type(e).__name__})")

