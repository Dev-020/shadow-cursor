"""
Tests for GlobalHotkeyListener (src/hotkey.py) and modal foreground activation
(src/win32_window.py) when running over fullscreen/borderless games like League of Legends.

Run: python -m pytest -q tests/test_hotkey.py
"""

import os
import sys
import types

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import win32con
from PyQt6.QtWidgets import QApplication

from src import hotkey as hotkey_module
from src import win32_window
from src.hotkey import GlobalHotkeyListener
import pytest


def test_hotkey_listener_installs_and_removes_low_level_keyboard_hook(monkeypatch):
    added = []
    removed = []

    fake_keyboard = types.SimpleNamespace(
        add_hotkey=lambda hk, cb: (added.append((hk, cb)) or "hook-token-1"),
        remove_hotkey=lambda token: removed.append(token),
    )
    monkeypatch.setitem(sys.modules, "keyboard", fake_keyboard)

    listener = GlobalHotkeyListener()
    assert listener._install_keyboard_hook() is True
    assert len(added) == 1
    assert added[0][0] == "ctrl+alt+space"

    fired = []
    listener.hotkey_triggered.connect(lambda: fired.append(True))

    # Simulate WH_KEYBOARD_LL firing while a game blocks RegisterHotKey
    added[0][1]()
    assert fired == [True]

    listener._remove_keyboard_hook()
    assert removed == ["hook-token-1"]
    assert listener._keyboard_hook is None


def test_hotkey_listener_debounces_duplicate_events_across_backends(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(hotkey_module.time, "time", lambda: clock[0])

    listener = GlobalHotkeyListener()
    fired = []
    listener.hotkey_triggered.connect(lambda: fired.append(clock[0]))

    # 1. WH_KEYBOARD_LL fires at t=100.000
    assert listener.trigger_if_debounced() is True
    # 2. WM_HOTKEY arrives 2ms later at t=100.002 -> suppressed by 250ms debounce
    clock[0] = 100.002
    assert listener.trigger_if_debounced() is False
    assert fired == [100.0]

    # 3. Next intentional press at t=100.300 -> fires
    clock[0] = 100.300
    assert listener.trigger_if_debounced() is True
    assert fired == [100.0, 100.300]


def test_allow_modal_foreground_activation_skips_noactivate_windows(monkeypatch):
    class FakeWin32Gui:
        def GetWindowLong(self, hwnd, index):
            assert index == win32con.GWL_EXSTYLE
            return win32_window.WS_EX_NOACTIVATE | win32_window.WS_EX_TOPMOST

    monkeypatch.setattr(win32_window, "win32gui", FakeWin32Gui())
    assert win32_window.allow_modal_foreground_activation(0x1111) is False


@pytest.mark.medium
def test_allow_modal_foreground_activation_attaches_and_detaches_for_modal_window(monkeypatch):
    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841

    class FakeWin32Gui:
        def GetWindowLong(self, hwnd, index):
            # Interactive modal window (PromptBarWindow / DashboardCanvas): no WS_EX_NOACTIVATE
            return win32_window.WS_EX_TOPMOST | win32_window.WS_EX_TOOLWINDOW

    calls = []

    class FakeUser32:
        def GetForegroundWindow(self):
            return 0x9999  # e.g. League of Legends HWND

        def GetWindowThreadProcessId(self, hwnd, _pid_ptr):
            assert hwnd == 0x9999
            return 4242

        def keybd_event(self, vk, scan, flags, extra):
            calls.append(("keybd_event", vk, flags))

        def AttachThreadInput(self, id_attach, id_attach_to, attach):
            calls.append(("AttachThreadInput", id_attach, id_attach_to, bool(attach)))
            return 1

        def IsWindowVisible(self, hwnd):
            return 1

        def BringWindowToTop(self, hwnd):
            calls.append(("BringWindowToTop", hwnd))
            return 1

        def SetForegroundWindow(self, hwnd):
            calls.append(("SetForegroundWindow", hwnd))
            return 1

    class FakeKernel32:
        def GetCurrentThreadId(self):
            return 7777

    fake_windll = types.SimpleNamespace(user32=FakeUser32(), kernel32=FakeKernel32())
    monkeypatch.setattr(win32_window, "win32gui", FakeWin32Gui())
    monkeypatch.setattr(win32_window.ctypes, "windll", fake_windll)

    # Run QTimer.singleShot synchronously to verify both attach and detach
    from PyQt6 import QtCore
    scheduled = []
    monkeypatch.setattr(QtCore.QTimer, "singleShot", lambda ms, fn: scheduled.append(fn))

    assert win32_window.allow_modal_foreground_activation(0x2222) is True
    assert calls == [
        ("keybd_event", win32_window.VK_NONAME, win32_window.KEYEVENTF_KEYUP),
        ("AttachThreadInput", 4242, 7777, True),
    ]
    assert len(scheduled) == 1

    # When the singleShot fires after activateWindow(), it brings the modal to top, focuses it, and detaches
    scheduled[0]()
    assert calls == [
        ("keybd_event", win32_window.VK_NONAME, win32_window.KEYEVENTF_KEYUP),
        ("AttachThreadInput", 4242, 7777, True),
        ("BringWindowToTop", 0x2222),
        ("SetForegroundWindow", 0x2222),
        ("AttachThreadInput", 4242, 7777, False),
    ]
