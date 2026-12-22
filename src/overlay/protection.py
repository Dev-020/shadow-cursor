"""
The Qt and Win32 halves of the two hard rules for every overlay layer window (the project's rules 1
and 2). Moved verbatim out of the former `src/overlay.py` (#081 A1a).
"""

from PyQt6.QtCore import Qt

from src.win32_window import (
    configure_overlay_window,
    exclude_from_screen_capture,
)


def apply_layer_protection(widget):
    """
    The Qt half of the two hard rules, for every QWidget overlay layer window (the project's Key Rules 1 and 2).

    Frameless, always on top, out of Alt+Tab, never focusable, translucent, and transparent to
    mouse events so clicks reach the application underneath. Both layer windows go through here,
    so a new layer cannot quietly miss one of them.
    """
    widget.setWindowFlags(
        Qt.WindowType.FramelessWindowHint |
        Qt.WindowType.WindowStaysOnTopHint |
        Qt.WindowType.Tool |
        Qt.WindowType.WindowDoesNotAcceptFocus
    )
    widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)


def apply_window_protection(window):
    """
    The Qt half of the two hard rules, for a QWindow / QQuickView layer (#081 A2a, plan §4.3).

    Frameless, always on top, out of Alt+Tab, never focusable, and transparent for input so
    clicks reach the application underneath.
    """
    window.setFlags(
        Qt.WindowType.FramelessWindowHint |
        Qt.WindowType.WindowStaysOnTopHint |
        Qt.WindowType.Tool |
        Qt.WindowType.WindowDoesNotAcceptFocus |
        Qt.WindowType.WindowTransparentForInput
    )


def protect_layer_handle(widget):
    """
    The Win32 half, applied on `showEvent` once the native handle exists: click-through and
    non-activating extended styles, then registered with the capture guard (#031) so the prompt
    bar's screenshots show the user's screen rather than Shadow Cursor (#006, #029, #031).
    Works on any QWidget or QWindow with a winId().
    """
    hwnd = int(widget.winId())
    configure_overlay_window(hwnd)
    exclude_from_screen_capture(hwnd)
