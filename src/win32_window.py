"""
Win32 Window Configuration and Native Desktop Hooks for Shadow Cursor.
Ensures zero focus stealing, full click-through, and persistent topmost layering.
"""

import sys
import ctypes
from ctypes import wintypes
import win32gui
import win32con
import win32api

from src.capture_exclusion import CAPTURE_EXCLUSION
from src.transcript import log_once

# Constants for Extended Window Styles
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080

SWP_NOACTIVATE = 0x0010
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040
SWP_NOZORDER = 0x0004

def enable_dpi_awareness():
    """Sets Per-Monitor DPI Awareness v2 so coordinates match physical pixels."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:  # noqa: BLE001 -- fall back to older DPI API when V2 is unavailable
        try:
            # Fallback to older API: PROCESS_PER_MONITOR_DPI_AWARE = 2
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception as exc:  # noqa: BLE001 -- best-effort startup DPI awareness; log once
            log_once(f"win32_window: SetProcessDpiAwareness fallback failed: {exc}")

def get_virtual_screen_geometry():
    """Returns the (x, y, width, height) of the entire virtual desktop across all displays."""
    x = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    y = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    width = win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN)
    height = win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN)
    return x, y, width, height

def get_overlay_geometry(log=None):
    """
    The overlay's (x, y, width, height) in global pixels (#038, issue 19): the virtual desktop,
    one pixel short on the edge(s) `src.overlay_geometry.overlay_rect` picks, so Windows doesn't
    count the overlay as a full-screen app (which turned on Do Not Disturb). That holds at 100 %
    display scaling; at other scales Qt sizes the window in device-independent pixels, so it can
    contain the monitor again (see the module's "Limits"). Built from the monitor list; if that
    can't be read, from `get_virtual_screen_geometry` less its bottom row.
    """
    from src.overlay_geometry import contained_monitors, overlay_rect

    virtual = get_virtual_screen_geometry()
    try:
        monitors = get_monitor_rects()
    except Exception as exc:  # noqa: BLE001 -- fall back to virtual desktop geometry minus bottom row
        log_once(f"win32_window: get_monitor_rects failed: {exc}")
        monitors = []
    rect = overlay_rect(monitors, virtual)
    still = contained_monitors(rect, monitors)
    if still and log is not None:
        log(f"[Shadow Cursor] The overlay still covers monitor(s) {list(still)} entirely; Windows "
            "may count it as a full-screen app there.")
    return rect

def get_primary_screen_geometry():
    """Returns the (x, y, width, height) of the primary display, in the same global pixels as
    `get_virtual_screen_geometry` (#038 O7: the AmbientRunPill sits at its top centre). Windows
    always puts the primary display's top-left corner at the origin."""
    width = win32api.GetSystemMetrics(win32con.SM_CXSCREEN)
    height = win32api.GetSystemMetrics(win32con.SM_CYSCREEN)
    return 0, 0, width, height

def configure_overlay_window(hwnd: int):
    """
    Configures a native Win32 window handle to be:
    - Click-through (WS_EX_TRANSPARENT)
    - Non-focus-stealing (WS_EX_NOACTIVATE)
    - Always on top (WS_EX_TOPMOST)
    - Excluded from taskbar and Alt+Tab (WS_EX_TOOLWINDOW)
    - Layered with alpha transparency (WS_EX_LAYERED)
    """
    if not hwnd or sys.platform != "win32":
        return

    # Retrieve current extended style
    current_ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)

    # Combine required styles
    new_ex_style = (
        current_ex_style
        | WS_EX_TOPMOST
        | WS_EX_TRANSPARENT
        | WS_EX_LAYERED
        | WS_EX_NOACTIVATE
        | WS_EX_TOOLWINDOW
    )

    win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, new_ex_style)

    # Reassert HWND_TOPMOST without activating
    win32gui.SetWindowPos(
        hwnd,
        win32con.HWND_TOPMOST,
        0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW
    )

def get_current_mouse_pos():
    """Returns the current real mouse cursor (x, y) coordinates."""
    try:
        return win32gui.GetCursorPos()
    except Exception as exc:  # noqa: BLE001 -- fallback to (0, 0) on UAC/secure desktop; log once
        log_once(f"win32_window: GetCursorPos failed: {exc}")
        return (0, 0)

def reassert_topmost(hwnd: int):
    """Silently brings the overlay back to the very top of the Z-order."""
    if hwnd and sys.platform == "win32":
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_TOPMOST,
            0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
        )

def get_window_rect(hwnd: int):
    """Returns the native window's (x, y, width, height) in physical pixels, or None."""
    if not hwnd or sys.platform != "win32":
        return None
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        return left, top, right - left, bottom - top
    except Exception as exc:  # noqa: BLE001 -- window may be closing/invalid; log once
        log_once(f"win32_window: GetWindowRect failed: {exc}")
        return None

def set_window_rect(hwnd: int, rect):
    """Moves and resizes a native window in physical pixels without activating or restacking it."""
    if not hwnd or sys.platform != "win32":
        return
    x, y, w, h = rect
    win32gui.SetWindowPos(
        hwnd,
        0,
        int(x), int(y), int(w), int(h),
        SWP_NOZORDER | SWP_NOACTIVATE
    )

def _raise_visible_tooltips() -> None:
    """Keep visible Qt tooltip windows above every overlay layer without activating them (#110)."""
    if sys.platform != "win32":
        return
    try:
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        return
    app = QApplication.instance()
    if app is None:
        return
    for w in app.topLevelWidgets():
        try:
            if not w.isVisible():
                continue
            if w.windowType() != Qt.WindowType.ToolTip:
                continue
            hwnd = int(w.winId())
            if hwnd:
                win32gui.SetWindowPos(
                    hwnd,
                    win32con.HWND_TOPMOST,
                    0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                )
        except Exception as exc:  # noqa: BLE001 -- best-effort tooltip restack; log once and continue
            log_once(f"win32_window: tooltip restack failed: {exc}")
            continue


def apply_stacking(plan):
    """
    Applies a stacking plan from `src.zorder.stacking_plan`: (hwnd, insert_after) pairs, in order.

    Each call only reorders. No `SWP_SHOWWINDOW` (that belongs to `configure_overlay_window`,
    which maps the window), no move, no resize, and never an activation: a reassert that took
    focus would break hard rule 1 (the project's Key Rule 1).
    """
    if sys.platform != "win32":
        return
    for hwnd, insert_after in plan:
        if not hwnd:
            continue
        win32gui.SetWindowPos(
            hwnd,
            insert_after,
            0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
        )
    _raise_visible_tooltips()

WDA_EXCLUDEFROMCAPTURE = 0x00000011
VK_NONAME = 0xFC
KEYEVENTF_KEYUP = 0x0002


def allow_modal_foreground_activation(hwnd: int) -> bool:
    """
    Prepares Windows to let an interactive modal window (`PromptBarWindow` or `DashboardCanvas`)
    take foreground keyboard focus on its upcoming `activateWindow()` call, even when summoned
    from a low-level keyboard hook (`WH_KEYBOARD_LL`) over a fullscreen/borderless game.

    Never acts on non-activating windows (`WS_EX_NOACTIVATE`), so passive layers (`OverlayWindow`,
    `DrawingsWindow`, `ResponseCard`) cannot acquire focus through this helper.
    """
    if not hwnd or sys.platform != "win32":
        return False
    try:
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & WS_EX_NOACTIVATE:
            return False

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        fg_hwnd = user32.GetForegroundWindow()
        fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        cur_thread = kernel32.GetCurrentThreadId()

        # Unlock the Windows foreground lock for this process using a reserved no-op keyup
        # (VK_NONAME = 0xFC), so SetForegroundWindow inside Qt's activateWindow() succeeds
        # without synthesizing any key that a game or application binds.
        user32.keybd_event(VK_NONAME, 0, KEYEVENTF_KEYUP, 0)

        attached = False
        if fg_thread and cur_thread and fg_thread != cur_thread:
            attached = bool(user32.AttachThreadInput(fg_thread, cur_thread, True))

        def _finish():
            try:
                if user32.IsWindowVisible(hwnd):
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
            except Exception as exc:  # noqa: BLE001 -- best-effort foreground unlock; never retry SetForegroundWindow
                log_once(f"win32_window: foreground activation finish failed: {exc}")
            finally:
                if attached:
                    try:
                        user32.AttachThreadInput(fg_thread, cur_thread, False)
                    except Exception as exc:  # noqa: BLE001 -- best-effort thread input detach
                        log_once(f"win32_window: AttachThreadInput detach failed: {exc}")

        try:
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(0, _finish)
        except (ImportError, RuntimeError):
            _finish()
        return True
    except Exception as exc:  # noqa: BLE001 -- best-effort modal foreground unlock; log once and return False
        log_once(f"win32_window: allow_modal_foreground_activation failed: {exc}")
        return False


def exclude_from_screen_capture(hwnd: int):
    """
    Registers a window with the capture guard (`src.capture_exclusion`, #031). Shadow Cursor's
    windows stay visible to the Snipping Tool, screen sharing and recording, and are excluded
    only while Shadow Cursor takes its own screenshot (or while the "Hide from screen capture"
    toggle is on), so the prompt bar's screenshot shows the user's screen rather than Shadow
    Cursor. The name is kept from when this excluded the window for good (Windows 10 2004+).
    Also unlocks foreground activation when called on an interactive modal window
    (one without `WS_EX_NOACTIVATE`), leaving passive overlay layers untouched.
    """
    if hwnd and sys.platform == "win32":
        CAPTURE_EXCLUSION.register(hwnd)
        allow_modal_foreground_activation(hwnd)

def get_monitor_rects():
    """Returns (left, top, right, bottom) for every connected monitor, in global pixels."""
    return [tuple(rect) for _, _, rect in win32api.EnumDisplayMonitors()]

