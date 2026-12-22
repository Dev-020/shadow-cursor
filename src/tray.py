"""
System tray icon with Quit for Shadow Cursor (backlog #040, split from #034).

#034 gave the app one clean way to stop: Ctrl+C in the terminal that launched it. This adds a
second, terminal-free way that lands on exactly the same code path.

The Quit action calls `app.quit()` and nothing else. Everything after that is #034's: `aboutToQuit`
fires the `make_cleanup([...])` callable wired in `src/main.py`, which prints "Shutting down...",
stops the hotkey listener and the claude/agy processes, prints "Stopped.", and `app.exec()` returns
0. There is deliberately no second cleanup owner here, and `make_cleanup` is idempotent, so a Ctrl+C
racing a tray Quit cannot run cleanup twice.

Focus and click-through (the project's hard rules):
  * Nothing in this module calls SetForegroundWindow, SetWindowPos, SetWindowLong, activateWindow(),
    raise_() or setWindowFlag(s). `tests/test_tray.py` asserts that against this file's source.
  * The QMenu is created parentless and is never given an overlay or prompt-bar widget, so it cannot
    become a child of theirs and drag their window styles around.
  * What Qt does do, measured: a QMenu is a Qt::Popup (windowFlags 0x8800f009, with no
    WindowDoesNotAcceptFocus), and the Windows tray backend foregrounds its own helper window before
    popping the menu -- the standard Win32 workaround that makes a tray menu dismiss on an outside
    click. So the open menu does hold foreground. That is an explicit user action (they clicked the
    taskbar, which already gave foreground to the shell) and it leaves WS_EX_NOACTIVATE and
    WS_EX_TRANSPARENT on the overlay's HWND untouched.

#038 O7 adds tray toasts (`show_toast`, `TrayToasts`): the orchestration's `attention`/`urgent`
notifications, rate-capped by `ToastLimiter`. A toast is a shell notification; it activates no
window, and nothing is wired to its click.

#031 adds two checkable items, "Hide from screen capture" (this session) and "Always hide from
screen capture at startup" (saved for the next launch). They are plain callbacks with a checked
state: this module knows nothing about screen capture or Win32, and `src/main.py` connects them to
`src.capture_exclusion`. Toggling them calls no focus API.

A tray failure is never fatal: if the tray is unavailable, or construction raises, or the icon does
not appear, the app starts and runs normally and Ctrl+C still quits it.
"""

from typing import Any, Callable, NamedTuple, Optional

from PyQt6.QtCore import Qt, QPointF
from PyQt6.QtGui import QAction, QBrush, QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF, QTransform
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon

import src
from src.config import ANIMATION_CONFIG, VISUAL_CONFIG
from src.orchestration.toasts import Toast, ToastLimiter

# How long a toast asks to stay up; Windows applies its own notification timing on top.
TOAST_DURATION_MS = 10_000

# Windows picks the nearest of these for the taskbar's DPI instead of downscaling one large bitmap.
TRAY_ICON_SIZES = (16, 20, 24, 32, 48, 64)

TRAY_TOOLTIP = "Shadow Cursor"
QUIT_TEXT = "Quit Shadow Cursor"
TOGGLE_DASHBOARD_TEXT = "Toggle Full Shadow (Alt+F2)"
HIDE_FROM_CAPTURE_TEXT = "Hide from screen capture"
HIDE_AT_STARTUP_TEXT = "Always hide from screen capture at startup"
CLEAR_DRAWINGS_TEXT = "Clear drawings"

# Nominal polygon size; the glyph is scaled to the pixmap afterwards, so the value is arbitrary.
_NOMINAL_SIZE = 100.0


def _log(msg: str):
    print(f"[Shadow Cursor] {msg}", flush=True)


def cursor_polygon(size: float = _NOMINAL_SIZE) -> QPolygonF:
    """
    The shadow cursor's chevron: tip at (0, 0), pointing along +X.

    Duplicated from `OverlayWindow._draw_cursor` in `src/overlay/window.py` on purpose (#040 Q4, settled by
    the user 2026-09-18): importing overlay/window.py would couple the tray to the file #029 is rewriting.
    The agreed tidy-up is to move this one shape into `src/config.py` once #029 has landed, and have
    both the overlay and the tray read it from there. If you change one, change the other.
    """
    return QPolygonF([
        QPointF(0, 0),                        # Tip
        QPointF(-size, -size * 0.42),         # Top wing
        QPointF(-size * 0.68, 0),             # Inner notch
        QPointF(-size, size * 0.42),          # Bottom wing
    ])


def draw_tray_pixmap(px: int) -> QPixmap:
    """
    One square transparent pixmap with the chevron centred, at the overlay's resting tilt.

    Light and dark taskbars are covered by the same pairing the overlay already uses: a dark body
    (`VisualConfig.primary_color`) that reads against a light taskbar, inside a bright outline
    (`primary_border`, whose config comment is "crisp bright border for contrast across dark & light
    apps") that reads against a dark one.

    The glyph is centred by measuring the polygon's bounding rectangle *after* rotation. An
    eyeballed translate clipped it into a corner at small sizes; measuring it frames the glyph
    correctly at every size, including the 16 px one that matters most.
    """
    tilt = ANIMATION_CONFIG.idle_cursor_angle  # -135 deg: tip up-left, the overlay's resting pose

    pixmap = QPixmap(px, px)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        poly = cursor_polygon()
        box = QTransform().rotate(tilt).map(poly).boundingRect()

        stroke = max(1.0, px / 14.0)           # border thickness in device pixels
        usable = max(1.0, px - stroke * 2.0)   # leave room for the stroke on every side
        scale = min(usable / box.width(), usable / box.height())

        painter.translate(px / 2.0, px / 2.0)
        painter.scale(scale, scale)
        painter.translate(-box.center().x(), -box.center().y())
        painter.rotate(tilt)

        pen = QPen(QColor(VISUAL_CONFIG.primary_border))
        pen.setWidthF(stroke / scale)          # so the stroke is `stroke` device pixels after scaling
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(QBrush(QColor(VISUAL_CONFIG.primary_color)))
        painter.drawPolygon(poly)
    finally:
        painter.end()

    return pixmap


def make_tray_icon() -> QIcon:
    """The tray icon, drawn in code at every size in TRAY_ICON_SIZES (the project has no assets)."""
    icon = QIcon()
    for size in TRAY_ICON_SIZES:
        icon.addPixmap(draw_tray_pixmap(size))
    return icon


class TrayHandle(NamedTuple):
    """
    Everything the tray needs kept alive.

    Not tidiness: in PyQt6 `QSystemTrayIcon.setContextMenu(menu)` does not hand ownership of a
    Python-created QMenu to the C++ side, so a menu referenced only by that call can be garbage
    collected and the user gets an empty or missing menu. `main()` keeps this handle for the app's
    lifetime, the same way it keeps the interrupt timer from #034.
    """
    tray: QSystemTrayIcon
    menu: QMenu
    quit_action: QAction
    icon: QIcon
    toggle_dashboard_action: Optional[QAction] = None
    hide_from_capture_action: Optional[QAction] = None
    hide_at_startup_action: Optional[QAction] = None
    clear_drawings_action: Optional[QAction] = None
    version_action: Optional[QAction] = None

    @property
    def visible(self) -> bool:
        return bool(self.tray.isVisible())


def _checkable(menu: QMenu, text: str, checked: bool, callback: Callable[[bool], Any]) -> QAction:
    """A checkable menu item that tells `callback` its new checked state when triggered.
    If `callback` explicitly returns `False`, the item's previous checked state is restored with signals blocked."""
    action = menu.addAction(text)
    action.setCheckable(True)
    action.setChecked(bool(checked))

    def _on_triggered(state: bool = False) -> None:
        if callback(bool(state)) is False:
            blocked = action.blockSignals(True)
            try:
                action.setChecked(not bool(state))
            finally:
                action.blockSignals(blocked)

    action.triggered.connect(_on_triggered)
    return action


def install_tray(
    app,
    log: Callable[[str], None] = _log,
    on_toggle_dashboard: Optional[Callable[[], None]] = None,
    hide_from_capture: bool = False,
    on_hide_from_capture: Optional[Callable[[bool], Any]] = None,
    hide_at_startup: bool = False,
    on_hide_at_startup: Optional[Callable[[bool], Any]] = None,
    on_clear_drawings: Optional[Callable[[], None]] = None,
) -> Optional[TrayHandle]:
    """
    Adds a tray icon with Quit (and optional Toggle Full Shadow, Clear drawings and screen-capture) actions.

    The two screen-capture items (#031) are checkable, start from `hide_from_capture` and
    `hide_at_startup`, and appear only when their callback is given; each callback receives the
    new checked state, and returning `False` unticks the item with signals blocked.

    Returns the handle to keep referenced, or None when there is no tray to install into. Never
    raises: a tray problem must not stop Shadow Cursor from starting, and Ctrl+C still quits.
    """
    try:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            log("System tray unavailable; Ctrl+C in this terminal still quits.")
            return None

        icon = make_tray_icon()

        menu = QMenu()  # parentless on purpose: never a child of the overlay or the prompt bar
        toggle_action = None
        if on_toggle_dashboard is not None:
            toggle_action = menu.addAction(TOGGLE_DASHBOARD_TEXT)
            toggle_action.triggered.connect(lambda _checked=False: on_toggle_dashboard())
            menu.addSeparator()

        clear_drawings_action = None
        if on_clear_drawings is not None:
            clear_drawings_action = menu.addAction(CLEAR_DRAWINGS_TEXT)
            def _handle_clear_drawings(_checked=False):
                try:
                    on_clear_drawings()
                except Exception as e:
                    log(f"Clear drawings failed: {e}")
            clear_drawings_action.triggered.connect(_handle_clear_drawings)
            menu.addSeparator()

        hide_action = None
        startup_action = None
        if on_hide_from_capture is not None:
            hide_action = _checkable(menu, HIDE_FROM_CAPTURE_TEXT, hide_from_capture, on_hide_from_capture)
        if on_hide_at_startup is not None:
            startup_action = _checkable(menu, HIDE_AT_STARTUP_TEXT, hide_at_startup, on_hide_at_startup)
        if hide_action is not None or startup_action is not None:
            menu.addSeparator()

        version_action = menu.addAction(f"Shadow Cursor {src.__version__}")
        version_action.setEnabled(False)

        quit_action = menu.addAction(QUIT_TEXT)
        quit_action.triggered.connect(lambda _checked=False: _quit(app, log))

        tray = QSystemTrayIcon(icon)
        tray.setToolTip(TRAY_TOOLTIP)
        tray.setContextMenu(menu)
        # No `activated` handler: a stray double-click must not summon a focus-taking window (Q7).
        tray.show()

        handle = TrayHandle(
            tray=tray,
            menu=menu,
            quit_action=quit_action,
            icon=icon,
            toggle_dashboard_action=toggle_action,
            hide_from_capture_action=hide_action,
            hide_at_startup_action=startup_action,
            clear_drawings_action=clear_drawings_action,
            version_action=version_action,
        )
        if not handle.visible:
            # Shell_NotifyIcon can fail transiently, e.g. while Explorer restarts. Say so once and
            # carry on; retrying on a timer would be a background loop nobody asked for.
            log("Tray icon did not appear; Ctrl+C in this terminal still quits.")
        return handle
    except Exception as e:  # a tray problem is never a reason to fail startup
        log(f"Tray icon unavailable: {e}")
        return None


def show_toast(handle: Optional[TrayHandle], toast: Toast, log: Callable[[str], None] = _log) -> bool:
    """
    #038 O7 (decision 20, plan Q6): one tray toast, `QSystemTrayIcon.showMessage` on the handle.
    `urgent` uses the warning icon, anything else the information one. Plain text only.

    A toast is a shell notification: it activates no window and moves no focus. Nothing is wired to
    `messageClicked`, so clicking it summons nothing (the same rule as the missing `activated`
    handler, Q7). No tray, or a tray that can't show messages, means no toast and no error; a
    failure is logged and False comes back.
    """
    if handle is None:
        return False
    try:
        if not handle.tray.supportsMessages():
            return False
        icon = (QSystemTrayIcon.MessageIcon.Warning if toast.urgency == "urgent"
                else QSystemTrayIcon.MessageIcon.Information)
        handle.tray.showMessage(toast.title, toast.text, icon, TOAST_DURATION_MS)
        return True
    except Exception as e:  # a toast is never worth an error
        log(f"Tray toast not shown: {e}")
        return False


class TrayToasts:
    """
    #038 O7 (decision 20): the RunWatcher's notifications as rate-capped tray toasts.

    `ToastLimiter` (src/orchestration/toasts.py, Qt-free) decides: `info` never toasts, the first
    `attention`/`urgent` notice toasts at once, and the rest within `toast_min_interval_sec` (60 s)
    are coalesced into the next toast ("3 more notices from run-0021", with the latest text).
    `on_tick` flushes held notices once the interval has passed; main.py connects it to the
    watcher's `live_summary`, which fires every tick. With no tray handle nothing is shown and
    nothing fails.
    """

    def __init__(self, handle: Optional[TrayHandle], limiter: Optional[ToastLimiter] = None,
                 show: Callable[..., bool] = show_toast, log: Callable[[str], None] = _log):
        self.handle = handle
        self.limiter = limiter if limiter is not None else ToastLimiter()
        self._show = show
        self._log = log
        self.shown_count = 0
        self.last_shown: Optional[Toast] = None

    def on_notification(self, notification) -> None:
        """`RunWatcher.notification_posted`."""
        toast = self.limiter.offer(getattr(notification, "run_id", ""), getattr(notification, "urgency", ""),
                                   getattr(notification, "text", ""))
        self._deliver(toast)

    def on_tick(self, _snapshot=None) -> None:
        """`RunWatcher.live_summary`: held notices go out once the interval has passed."""
        self._deliver(self.limiter.flush())

    def _deliver(self, toast: Optional[Toast]) -> None:
        if toast is None or self.handle is None:
            return
        if self._show(self.handle, toast, self._log):
            self.shown_count += 1
            self.last_shown = toast


def _quit(app, log: Callable[[str], None] = _log):
    """
    The Quit menu item. Mirrors `install_quit_on_interrupt`'s handler in `src/shutdown.py`: log,
    then ask the application to quit. The cleanup wired to `aboutToQuit` does the rest.
    """
    log("Quit selected from the tray, quitting...")
    app.quit()
