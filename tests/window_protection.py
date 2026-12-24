"""
Shared helpers for the focus-protection and click-through tests (backlog #042).

Both the real assertions and the negative controls go through the functions here, so a
control that passes proves the same code the real tests rely on would have caught the
removal.

Not a test module itself (pytest only collects `test_*.py`).

Two measured facts shape these helpers:

1. Qt already supplies `WS_EX_TOPMOST | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`
   to the overlay from its own window flags, so a style readback taken from `OverlayWindow`
   cannot prove that `configure_overlay_window` sets them. `donor_window()` therefore hands
   out a frameless `QWidget` whose Qt-provided extended style is exactly `0x0`: every bit read
   back afterwards can only have come from `configure_overlay_window`.
2. `configure_overlay_window` passes `SWP_SHOWWINDOW`, so it maps whatever window it is given.
   The donor sits 4000 px off the top-left of the virtual screen at 1x1 and is hidden again in
   teardown, so nothing appears on screen.
"""

import ast
import os
import sys
from contextlib import contextmanager

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import win32con
import win32gui
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QWindow
from PyQt6.QtWidgets import QWidget

from src import win32_window


def is_click_through(window) -> bool:
    """
    True for a QWidget with WA_TransparentForMouseEvents or a QWindow with
    WindowTransparentForInput, false otherwise (#081 A2a, plan §4.3 and decision 8).
    """
    if isinstance(window, QWidget):
        return bool(window.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
    if isinstance(window, QWindow):
        return bool(window.flags() & Qt.WindowType.WindowTransparentForInput)
    return False

# --- Extended window styles -------------------------------------------------------------

EX_STYLE_BITS = {
    "TOPMOST": win32_window.WS_EX_TOPMOST,
    "TRANSPARENT": win32_window.WS_EX_TRANSPARENT,
    "LAYERED": win32_window.WS_EX_LAYERED,
    "NOACTIVATE": win32_window.WS_EX_NOACTIVATE,
    "TOOLWINDOW": win32_window.WS_EX_TOOLWINDOW,
}

# The full bitmask `configure_overlay_window` is required to apply (ARCHITECTURE.md §2).
REQUIRED_EX_STYLES = ("TOPMOST", "TRANSPARENT", "LAYERED", "NOACTIVATE", "TOOLWINDOW")

SW_HIDE = 0
GA_ROOT = 2  # GetAncestor: walk up to the root window, past any child control


def decode_ex_style(value: int):
    """The names of the protection bits present in an extended style, for readable failures."""
    return sorted(name for name, bit in EX_STYLE_BITS.items() if value & bit)


def missing_ex_styles(value: int, required=REQUIRED_EX_STYLES):
    """The required protection bits that are absent from `value`."""
    return [name for name in required if not value & EX_STYLE_BITS[name]]


def assert_overlay_protected(ex_style: int, what: str = "overlay window"):
    """
    Raises AssertionError naming every missing protection bit.

    This is the single assertion behind the style tests and their negative controls.
    """
    missing = missing_ex_styles(ex_style)
    assert not missing, (
        f"{what} lost {', '.join(missing)}: extended style {hex(ex_style)} "
        f"has only {decode_ex_style(ex_style)}. Focus protection and click-through are hard "
        f"rules (the project's Key Rules 1 and 2)."
    )


# --- A recording stand-in for win32gui --------------------------------------------------

class RecordingWin32:
    """
    Stands in for the `win32gui` module inside `src.win32_window`.

    Installed with `monkeypatch.setattr(win32_window, "win32gui", RecordingWin32())`, which
    rebinds the name inside that module only; the real `win32gui` module object is never
    mutated, so other importers (and other tests) are unaffected.
    """

    def __init__(self, initial_ex_style: int = 0):
        self.initial_ex_style = initial_ex_style
        self.ex_styles = {}
        self.get_window_long_calls = []
        self.set_window_long_calls = []
        self.set_window_pos_calls = []

    # Win32 spellings, deliberately not snake_case: these shadow win32gui's own names.
    def GetWindowLong(self, hwnd, index):
        self.get_window_long_calls.append((hwnd, index))
        return self.ex_styles.get(hwnd, self.initial_ex_style)

    def SetWindowLong(self, hwnd, index, value):
        self.set_window_long_calls.append((hwnd, index, value))
        self.ex_styles[hwnd] = value

    def SetWindowPos(self, hwnd, insert_after, x, y, width, height, flags):
        self.set_window_pos_calls.append(
            {"hwnd": hwnd, "insert_after": insert_after, "x": x, "y": y,
             "width": width, "height": height, "flags": flags}
        )

    # --- convenience accessors used by the tests ---

    @property
    def applied_ex_style(self) -> int:
        """The extended style handed to the last SetWindowLong(GWL_EXSTYLE) call."""
        exstyle_calls = [c for c in self.set_window_long_calls if c[1] == win32con.GWL_EXSTYLE]
        assert exstyle_calls, "no SetWindowLong(GWL_EXSTYLE) call was made"
        return exstyle_calls[-1][2]

    @property
    def last_window_pos(self) -> dict:
        assert self.set_window_pos_calls, "no SetWindowPos call was made"
        return self.set_window_pos_calls[-1]


def install_recording_win32(monkeypatch, initial_ex_style: int = 0) -> RecordingWin32:
    """Swaps `src.win32_window`'s `win32gui` for a recorder for the duration of one test."""
    recorder = RecordingWin32(initial_ex_style)
    monkeypatch.setattr(win32_window, "win32gui", recorder)
    return recorder


# --- A real, never-visible window to read styles back from ------------------------------

@contextmanager
def donor_window():
    """
    Yields `(widget, hwnd)` for a 1x1 frameless window parked off the virtual screen.

    It carries none of the overlay's Qt flags on purpose (measured Qt extended style: 0x0),
    so every protection bit read back after `configure_overlay_window` is evidence about that
    function rather than about Qt. Hidden again in teardown because
    `configure_overlay_window` maps the window via `SWP_SHOWWINDOW`.
    """
    widget = QWidget()
    widget.setWindowFlags(Qt.WindowType.FramelessWindowHint)
    widget.setGeometry(-4000, -4000, 1, 1)
    hwnd = int(widget.winId())
    try:
        yield widget, hwnd
    finally:
        try:
            win32gui.ShowWindow(hwnd, SW_HIDE)
        except Exception:
            pass
        widget.close()


def read_ex_style(hwnd: int) -> int:
    """The live extended style of a real window handle."""
    return win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)


# --- Static guard over the source tree ---------------------------------------------------

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))

# `SetForegroundWindow` is only allowed in the modules below. `focus_tracker.give_focus_back`
# (called by `hud.py` and `prompt_bar.py`) and `DashboardCanvas.dismiss` return focus to the
# user's own window; `win32_window.allow_modal_foreground_activation` focuses interactive
# modals that opt out of `WS_EX_NOACTIVATE`. Anywhere else it would be Shadow Cursor taking
# focus, which the project's Key Rule 1 forbids.
FOREGROUND_ALLOWED = {
    "focus_tracker.py": "give_focus_back restores the user's own window",
    "dashboard.py": "DashboardCanvas.dismiss restores the user's own window",
    "win32_window.py": "allow_modal_foreground_activation focuses interactive modals without WS_EX_NOACTIVATE",
}

# Only the interactive prompt surfaces may call `focus_tracker.give_focus_back`, which wraps
# `win32gui.SetForegroundWindow`.
GIVE_FOCUS_BACK_ALLOWED = {
    "hud.py": "HudWindow restores the user's own window on minimize/restore/close",
    "prompt_bar.py": "PromptBarWindow.hide_bar restores the user's own window",
}


def source_files():
    """Every Python file under `src/`, as (relative name, absolute path)."""
    found = []
    for root, _dirs, files in os.walk(SRC_DIR):
        for name in sorted(files):
            if name.endswith(".py"):
                path = os.path.join(root, name)
                found.append((os.path.relpath(path, SRC_DIR).replace("\\", "/"), path))
    return sorted(found)


def _referenced_names(node) -> set:
    """Every identifier mentioned anywhere inside an expression, bare or dotted."""
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
    return names


def _calls_to(tree, function_name):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = getattr(func, "attr", None) or getattr(func, "id", None)
            if called == function_name:
                yield node


def setwindowpos_violations(source: str, label: str = "<source>"):
    """
    Every `SetWindowPos` call in `source` whose flags do not mention `SWP_NOACTIVATE`.

    ARCHITECTURE.md §2.4: "Whenever the overlay is repositioned or its Z-order reasserted,
    SWP_NOACTIVATE is mandatory." The flags are the last positional argument; any other call
    shape is reported too rather than silently skipped.
    """
    violations = []
    for call in _calls_to(ast.parse(source), "SetWindowPos"):
        if call.keywords or len(call.args) != 7:
            violations.append(
                f"{label}:{call.lineno}: SetWindowPos with an unexpected signature "
                f"({len(call.args)} positional args, {len(call.keywords)} keywords); "
                f"check by hand that SWP_NOACTIVATE is passed"
            )
            continue
        if "SWP_NOACTIVATE" not in _referenced_names(call.args[-1]):
            violations.append(f"{label}:{call.lineno}: SetWindowPos without SWP_NOACTIVATE")
    return violations


def setforegroundwindow_sites(source: str):
    """The line numbers of every `SetForegroundWindow` call in `source`."""
    return [call.lineno for call in _calls_to(ast.parse(source), "SetForegroundWindow")]


def give_focus_back_sites(source: str):
    """The line numbers of every `give_focus_back` call in `source`."""
    return [call.lineno for call in _calls_to(ast.parse(source), "give_focus_back")]


def read_source(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()
