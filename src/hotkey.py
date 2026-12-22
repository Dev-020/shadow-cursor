"""
Global Hotkey Listener for Shadow Cursor.
Registers Ctrl + Alt + Space to toggle the floating prompt bar using both a low-level
keyboard hook (WH_KEYBOARD_LL via `keyboard`, so games like League of Legends that
suppress Alt+Space before OS hotkeys cannot swallow it) and native Win32 RegisterHotKey.
"""

import threading
import time
import ctypes
from ctypes import wintypes
from typing import Any, Callable, Optional
import win32con
from PyQt6.QtCore import QThread, pyqtSignal

class MSG(ctypes.Structure):
    _fields_ = [
        ('hwnd', wintypes.HWND),
        ('message', wintypes.UINT),
        ('wParam', wintypes.WPARAM),
        ('lParam', wintypes.LPARAM),
        ('time', wintypes.DWORD),
        ('pt', wintypes.POINT)
    ]

class GlobalHotkeyListener(QThread):
    hotkey_triggered = pyqtSignal()

    def __init__(
        self,
        hotkey_id: int = 1001,
        modifiers: int = win32con.MOD_CONTROL | win32con.MOD_ALT,
        vk: int = win32con.VK_SPACE,
        hotkey: str = "ctrl+alt+space",
    ):
        super().__init__()
        self.hotkey_id = hotkey_id
        self.modifiers = modifiers
        self.vk = vk
        self.hotkey = hotkey
        self.running = True
        self.thread_id = None
        self.last_triggered_time = 0.0
        self._lock = threading.Lock()
        self._keyboard_hook = None

    def trigger_if_debounced(self) -> bool:
        """Emits hotkey_triggered at most once per 250ms across both hook backends."""
        with self._lock:
            now = time.time()
            if now - self.last_triggered_time < 0.25:  # 250ms debounce
                return False
            self.last_triggered_time = now
        self.hotkey_triggered.emit()
        return True

    def _install_keyboard_hook(self) -> bool:
        if not self.hotkey:
            return False
        try:
            import keyboard
            self._keyboard_hook = keyboard.add_hotkey(
                self.hotkey,
                self.trigger_if_debounced,
            )
            return True
        except Exception as exc:  # noqa: BLE001 -- optional keyboard hook; Win32 RegisterHotKey still runs
            from src.transcript import log_once

            log_once(f"hotkey: keyboard.add_hotkey failed: {exc}")
            self._keyboard_hook = None
            return False

    def _remove_keyboard_hook(self):
        hook = self._keyboard_hook
        self._keyboard_hook = None
        if hook is not None:
            try:
                import keyboard
                keyboard.remove_hotkey(hook)
            except Exception as exc:  # noqa: BLE001 -- best-effort hook cleanup on shutdown
                from src.transcript import log_once

                log_once(f"hotkey: keyboard.remove_hotkey failed: {exc}")

    def run(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self.thread_id = kernel32.GetCurrentThreadId()

        kb_installed = self._install_keyboard_hook()

        # MOD_NOREPEAT (0x4000) prevents repetitive firing when keys are held down
        flags = self.modifiers | 0x4000
        registered = bool(user32.RegisterHotKey(0, self.hotkey_id, flags, self.vk))
        if not registered:
            # Fallback without MOD_NOREPEAT if older Windows build
            registered = bool(user32.RegisterHotKey(0, self.hotkey_id, self.modifiers, self.vk))

        if not registered and not kb_installed:
            # Neither backend could register the hotkey
            return

        try:
            msg = MSG()
            # Ensure thread message queue exists even if RegisterHotKey did not register
            user32.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 0)
            while self.running:
                # GetMessageW blocks until a message arrives (zero CPU usage)
                res = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
                if res <= 0:
                    break
                if msg.message == 0x0312:  # WM_HOTKEY
                    if msg.wParam == self.hotkey_id:
                        self.trigger_if_debounced()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if registered:
                user32.UnregisterHotKey(0, self.hotkey_id)
            self._remove_keyboard_hook()

    def stop(self):
        self.running = False
        self._remove_keyboard_hook()
        if self.thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, win32con.WM_QUIT, 0, 0)
        self.wait(1000)


CANCEL_HOTKEY_ID = 1002
MOD_NOREPEAT = 0x4000
_WM_SYNC_CANCEL_HOTKEY = win32con.WM_APP + 1


class GlobalCancelHotkey(QThread):
    """Registers Shift+Esc with Win32 RegisterHotKey only while a typed prompt is queued or running (#162b).

    Registration and release both happen on this thread's Win32 message loop; no `keyboard` hook
    is used. The press reaches the Qt thread through `cancel_triggered` (hard rule 10).
    """
    cancel_triggered = pyqtSignal()

    def __init__(
        self,
        hotkey_id: int = CANCEL_HOTKEY_ID,
        modifiers: int = win32con.MOD_SHIFT | MOD_NOREPEAT,
        vk: int = win32con.VK_ESCAPE,
        *,
        register_fn: Optional[Callable[[int, int, int], bool]] = None,
        unregister_fn: Optional[Callable[[int], Any]] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ):
        super().__init__()
        self.hotkey_id = hotkey_id
        self.modifiers = modifiers
        self.vk = vk
        self._register_fn = register_fn
        self._unregister_fn = unregister_fn
        self._log_fn = log_fn if log_fn is not None else (lambda msg: print(msg, flush=True))

        self._lock = threading.Lock()
        self._running = True
        self._want_registered = False
        self._attempt_gen = 0
        self._failed_gen = -1
        self._registered = False
        self._queue_ready = False
        self.thread_id: Optional[int] = None

    def _do_register(self) -> bool:
        if self._register_fn is not None:
            return bool(self._register_fn(self.hotkey_id, self.modifiers, self.vk))
        return bool(ctypes.windll.user32.RegisterHotKey(0, self.hotkey_id, self.modifiers, self.vk))

    def _do_unregister(self) -> None:
        if self._unregister_fn is not None:
            self._unregister_fn(self.hotkey_id)
            return
        ctypes.windll.user32.UnregisterHotKey(0, self.hotkey_id)

    def _reconcile(self) -> None:
        """Aligns actual RegisterHotKey state with `_want_registered`. Runs on this thread only."""
        with self._lock:
            want = self._want_registered
            attempt_gen = self._attempt_gen
        if want:
            if self._registered or self._failed_gen == attempt_gen:
                return
            try:
                ok = self._do_register()
            except Exception as exc:  # noqa: BLE001 -- registration failure must not kill the loop
                self._failed_gen = attempt_gen
                self._log_fn(
                    f"[Shadow Cursor] Shift+Esc global cancel hotkey unavailable ({exc}); "
                    "use Shift+Esc in the capsule or HUD."
                )
                return
            if ok:
                self._registered = True
                self._failed_gen = -1
            else:
                self._failed_gen = attempt_gen
                self._log_fn(
                    "[Shadow Cursor] Shift+Esc global cancel hotkey unavailable "
                    "(may be held by another app); use Shift+Esc in the capsule or HUD."
                )
        else:
            if self._registered:
                try:
                    self._do_unregister()
                except Exception as exc:  # noqa: BLE001 -- best-effort unregister
                    self._log_fn(f"[Shadow Cursor] Shift+Esc global cancel hotkey unregister failed: {exc}")
                self._registered = False
            self._failed_gen = -1

    def set_active(self, active: bool) -> None:
        """Requests Shift+Esc to be registered while `active` is True, and released when False."""
        want = bool(active)
        with self._lock:
            changed = want != self._want_registered
            if want and changed:
                self._attempt_gen += 1
            self._want_registered = want
            tid = self.thread_id
            ready = self._queue_ready and self._running
        if changed and tid and ready:
            ctypes.windll.user32.PostThreadMessageW(tid, _WM_SYNC_CANCEL_HOTKEY, 0, 0)

    def is_registered(self) -> bool:
        return self._registered

    def run(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        msg = MSG()
        # Ensure the thread's message queue exists before exposing thread_id.
        user32.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 0)
        with self._lock:
            self.thread_id = kernel32.GetCurrentThreadId()
            if not self._running:
                self._queue_ready = False
                return
            self._queue_ready = True
        self._reconcile()
        try:
            while self._running:
                res = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
                if res <= 0:
                    break
                if msg.message == _WM_SYNC_CANCEL_HOTKEY:
                    self._reconcile()
                elif msg.message == 0x0312 and msg.wParam == self.hotkey_id:  # WM_HOTKEY
                    if self._registered:
                        self.cancel_triggered.emit()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._registered:
                try:
                    self._do_unregister()
                except Exception as exc:  # noqa: BLE001 -- best-effort cleanup on shutdown
                    self._log_fn(f"[Shadow Cursor] Shift+Esc global cancel hotkey unregister failed: {exc}")
                self._registered = False
            with self._lock:
                self._queue_ready = False

    def stop(self):
        with self._lock:
            self._running = False
            self._want_registered = False
            tid = self.thread_id
            ready = self._queue_ready
        if tid and ready:
            ctypes.windll.user32.PostThreadMessageW(tid, win32con.WM_QUIT, 0, 0)
        self.wait(1000)

