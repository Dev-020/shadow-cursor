"""
Tray icon with Quit (src/tray.py, backlog #040).

No real tray and no display are needed: a QSystemTrayIcon can be built, wired and have its action
triggered without ever being shown, and QPainter renders into an offscreen QPixmap. What cannot be
asserted here is whether the icon *looks* right on a real taskbar; that is #040 AC #3, the user's
manual review.

Run: python -m pytest tests/test_tray.py
"""
# QT_QPA_PLATFORM: desktop-only (measured 2026-12-23, 12/39 failed offscreen:
# QSystemTrayIcon.isSystemTrayAvailable() is False under offscreen; #151).

import ast
import os
import signal
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

from src import tray as tray_module
from src.config import VISUAL_CONFIG
from src.shutdown import install_quit_on_interrupt, make_cleanup
from src.tray import (
    QUIT_TEXT,
    TRAY_ICON_SIZES,
    TRAY_TOOLTIP,
    draw_tray_pixmap,
    install_tray,
    make_tray_icon,
)

TRAY_SOURCE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "src", "tray.py")

# Calls that could move foreground or rewrite window styles. None of them belong in the tray path:
# the overlay's WS_EX_NOACTIVATE / WS_EX_TRANSPARENT and the prompt bar's focus handling are not
# this module's business (the project's hard rules 1 and 2).
FORBIDDEN_CALLS = (
    "SetForegroundWindow",
    "give_focus_back",
    "SetWindowPos",
    "SetWindowLong",
    "activateWindow",
    "raise_",
    "setWindowFlag",
    "setWindowFlags",
)


class FakeApp:
    """
    Same shape as tests/test_shutdown.py's stand-in: counts quit() without running a Qt loop.

    Any other attribute the tray reaches for is recorded rather than raising, so a test can assert
    that the Quit path uses app.quit() and nothing else.
    """

    def __init__(self):
        self.quit_calls = 0
        self.other_access = []

    def quit(self):
        self.quit_calls += 1

    def __getattr__(self, name):
        self.__dict__.setdefault("other_access", []).append(name)
        return lambda *args, **kwargs: None


@pytest.fixture(scope="module")
def app():
    # QSystemTrayIcon needs a QApplication, not a bare QCoreApplication. Nothing is ever shown.
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def installed(app):
    """install_tray against a FakeApp, with its log captured. Removes the icon afterwards."""
    fake, logs = FakeApp(), []
    handle = install_tray(fake, log=logs.append)
    yield fake, handle, logs
    if handle is not None:
        handle.tray.hide()


def _relative_luminance(qcolor) -> float:
    def channel(value):
        v = value / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = qcolor.red(), qcolor.green(), qcolor.blue()
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


# --- The drawn icon ---------------------------------------------------------------------------

@pytest.mark.medium
def test_icon_is_built_at_every_size(app):
    icon = make_tray_icon()
    assert not icon.isNull()
    sizes = sorted((s.width(), s.height()) for s in icon.availableSizes())
    assert sizes == sorted((n, n) for n in TRAY_ICON_SIZES)


@pytest.mark.medium
@pytest.mark.parametrize("px", TRAY_ICON_SIZES)
def test_each_pixmap_is_square_and_actually_draws_a_shape(app, px):
    pixmap = draw_tray_pixmap(px)
    assert (pixmap.width(), pixmap.height()) == (px, px)

    image = pixmap.toImage()
    alphas = [image.pixelColor(x, y).alpha()
              for x in range(px) for y in range(px)]
    # A shape, not a blank square and not a filled block: both opaque and transparent pixels.
    assert max(alphas) == 255, f"{px}px icon is blank"
    assert min(alphas) == 0, f"{px}px icon fills the whole square"


@pytest.mark.medium
def test_the_smallest_icon_still_carries_both_the_body_and_the_outline(app):
    """
    16 px is the size that breaks first, and it is the one that has to read on both taskbars: the
    dark body against a light taskbar, the light outline against a dark one. Assert both are painted.
    """
    px = min(TRAY_ICON_SIZES)
    image = draw_tray_pixmap(px).toImage()
    opaque = [image.pixelColor(x, y)
              for x in range(px) for y in range(px)
              if image.pixelColor(x, y).alpha() > 200]
    assert opaque, "16px icon has no solid pixels at all"

    luminances = [_relative_luminance(c) for c in opaque]
    assert min(luminances) < 0.2, "no dark body pixels: the icon would vanish on a light taskbar"
    assert max(luminances) > 0.5, "no bright outline pixels: the icon would vanish on a dark taskbar"


@pytest.mark.medium
def test_body_and_outline_colours_come_from_the_visual_config_and_contrast(app):
    """
    Guards the light/dark-taskbar property at its source: a future edit that made the glyph one flat
    colour would leave it invisible on one of the two taskbars. Whether it looks good is AC #3.
    """
    from PyQt6.QtGui import QColor

    body = QColor(VISUAL_CONFIG.primary_color)
    outline = QColor(VISUAL_CONFIG.primary_border)
    assert body.isValid() and outline.isValid()
    assert abs(_relative_luminance(body) - _relative_luminance(outline)) > 0.5


# --- Menu wiring ------------------------------------------------------------------------------

@pytest.mark.medium
def test_the_menu_holds_exactly_one_enabled_quit_action(installed):
    import src
    _fake, handle, _logs = installed
    assert handle is not None, "no system tray on this machine; cannot test the menu wiring"
    actions = handle.menu.actions()
    assert len(actions) == 2
    assert actions[0].text() == f"Shadow Cursor {src.__version__}"
    assert not actions[0].isEnabled()
    assert actions[1].text() == QUIT_TEXT == "Quit Shadow Cursor"
    assert actions[1].isEnabled()
    assert handle.tray.toolTip() == TRAY_TOOLTIP


@pytest.mark.medium
def test_quit_goes_through_app_quit_and_touches_nothing_else_on_the_app(installed):
    """
    The whole design of #040: Quit calls app.quit() and stops. Cleanup stays #034's, reached only
    through aboutToQuit, so there is never a second cleanup owner to keep in step.
    """
    fake, handle, logs = installed
    assert handle is not None
    handle.quit_action.trigger()
    assert fake.quit_calls == 1
    assert fake.other_access == [], f"tray reached for app.{fake.other_access}"
    assert logs[-1] == "Quit selected from the tray, quitting..."


@pytest.mark.medium
def test_triggering_quit_twice_asks_the_app_twice_but_cleanup_stays_idempotent(installed):
    """A double-click through the menu is harmless: make_cleanup only ever runs its steps once."""
    fake, handle, logs = installed
    assert handle is not None
    order = []
    cleanup = make_cleanup([("engine processes", lambda: order.append("engines"))], log=logs.append)
    handle.quit_action.trigger()
    handle.quit_action.trigger()
    cleanup()
    cleanup()
    assert fake.quit_calls == 2
    assert order == ["engines"]


@pytest.mark.medium
def test_the_handle_keeps_the_menu_and_action_referenced(installed):
    """
    PyQt trap: setContextMenu does not take ownership, so a QMenu referenced only by that call can
    be garbage collected and the user gets an empty menu. main() keeps this handle for that reason.
    """
    _fake, handle, _logs = installed
    assert handle is not None
    assert handle.menu is not None and handle.quit_action is not None
    assert handle.tray.contextMenu() is handle.menu
    assert not handle.icon.isNull()


@pytest.mark.medium
def test_no_activated_handler_is_wired(installed):
    """Q7: a stray double-click on the icon must not summon anything."""
    _fake, handle, _logs = installed
    assert handle is not None
    assert handle.tray.receivers(handle.tray.activated) == 0


@pytest.mark.medium
def test_no_toast_click_handler_is_wired(installed):
    """#038 O7 (decision 20): a click on a toast summons nothing either; toasts never activate."""
    _fake, handle, _logs = installed
    assert handle is not None
    assert handle.tray.receivers(handle.tray.messageClicked) == 0


# --- The shutdown path ------------------------------------------------------------------------

@pytest.mark.medium
def test_tray_quit_runs_the_real_cleanup_and_exits_zero(app):
    """
    #040 AC #1's observable behaviour, minus the real engines: Quit -> app.quit() -> aboutToQuit ->
    make_cleanup prints "Shutting down...", runs every step in order, prints "Stopped.", exec() = 0.
    """
    order, logs = [], []
    cleanup = make_cleanup([("hotkey listener", lambda: order.append("hotkey")),
                            ("engine processes", lambda: order.append("engines"))], log=logs.append)
    app.aboutToQuit.connect(cleanup)
    handle = install_tray(app, log=logs.append)
    if handle is None:
        pytest.skip("no system tray on this machine")
    # Safety net (#063, #066 item 12): a loop that never accepts the quit must fail the test, not
    # freeze the suite. app.exit(99) is the watchdog's own exit code, which the quit never returns.
    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: app.exit(99))
    try:
        QTimer.singleShot(0, handle.quit_action.trigger)
        watchdog.start(10_000)
        exit_code = app.exec()
        assert exit_code != 99, ("the event loop never accepted the tray's quit within 10 s "
                                 "(see #066 item 12)")
        assert exit_code == 0
        assert order == ["hotkey", "engines"]
        assert logs == ["Quit selected from the tray, quitting...", "Shutting down...", "Stopped."]
    finally:
        watchdog.stop()
        app.aboutToQuit.disconnect(cleanup)
        handle.tray.hide()


@pytest.mark.medium
def test_a_tray_quit_racing_ctrl_c_still_cleans_up_exactly_once(app):
    """Both entry points call app.quit(); make_cleanup's `ran` guard is what keeps them safe."""
    names = ["SIGINT"] + (["SIGBREAK"] if hasattr(signal, "SIGBREAK") else [])
    saved = {name: signal.getsignal(getattr(signal, name)) for name in names}
    fake, order, logs = FakeApp(), [], []
    cleanup = make_cleanup([("engine processes", lambda: order.append("engines"))], log=logs.append)
    timer = install_quit_on_interrupt(fake, interval_ms=50, log=logs.append)
    handle = install_tray(fake, log=logs.append)
    try:
        if handle is not None:
            handle.quit_action.trigger()
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        cleanup()   # aboutToQuit fires once however many times quit() was asked for
        cleanup()
        assert order == ["engines"]
        assert logs.count("Shutting down...") == 1
    finally:
        timer.stop()
        if handle is not None:
            handle.tray.hide()
        for name, previous in saved.items():
            signal.signal(getattr(signal, name), previous)


# --- Failure handling: the app must run and quit with Ctrl+C regardless -------------------------

@pytest.mark.medium
def test_no_system_tray_returns_none_and_says_so(app, monkeypatch):
    logs = []
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    assert install_tray(FakeApp(), log=logs.append) is None
    assert logs == ["System tray unavailable; Ctrl+C in this terminal still quits."]


@pytest.mark.medium
def test_a_raising_constructor_is_swallowed(app, monkeypatch):
    logs = []

    class Exploding:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("Shell_NotifyIcon refused")

        @staticmethod
        def isSystemTrayAvailable():
            return True

    monkeypatch.setattr(tray_module, "QSystemTrayIcon", Exploding)
    assert install_tray(FakeApp(), log=logs.append) is None
    assert logs == ["Tray icon unavailable: Shell_NotifyIcon refused"]


@pytest.mark.medium
def test_an_icon_that_never_appears_warns_but_keeps_the_app_running(app, monkeypatch):
    logs = []
    monkeypatch.setattr(QSystemTrayIcon, "show", lambda self: None)  # show() that does nothing
    handle = install_tray(FakeApp(), log=logs.append)
    assert handle is not None, "a failed show() must not throw the handle away"
    assert handle.visible is False
    assert logs == ["Tray icon did not appear; Ctrl+C in this terminal still quits."]
    handle.tray.hide()


# --- Focus protection -------------------------------------------------------------------------

def focus_stealing_calls(source: str, label: str = "<source>"):
    """Every call in `source` naming one of FORBIDDEN_CALLS, bare or dotted."""
    offenders = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if called in FORBIDDEN_CALLS:
                offenders.append(f"{label}:{node.lineno}: calls {called}")
    return offenders


def test_the_tray_module_names_no_focus_stealing_call():
    """
    Source assertion in the style of tests/window_protection.py. The tray must never move foreground
    or rewrite window styles: the overlay's WS_EX_NOACTIVATE / WS_EX_TRANSPARENT and the prompt
    bar's focus handling are not this module's business (the project's hard rules 1 and 2).
    """
    with open(TRAY_SOURCE_PATH, "r", encoding="utf-8") as handle:
        source = handle.read()
    offenders = focus_stealing_calls(source, "src/tray.py")
    assert offenders == [], "; ".join(offenders)


def test_negative_control_the_detector_catches_a_focus_stealing_call():
    """
    Control for the test above: proves a passing assertion means the calls are absent, rather than
    the detector being blind. Same idea as the controls in tests/window_protection.py.
    """
    bare = focus_stealing_calls("def f(w):\n    SetForegroundWindow(w)\n")
    dotted = focus_stealing_calls("def f(w):\n    w.activateWindow()\n")
    assert len(bare) == 1 and "SetForegroundWindow" in bare[0]
    assert len(dotted) == 1 and "activateWindow" in dotted[0]


def forbidden_tray_imports(source: str) -> set:
    """
    The modules in `source` the tray must not import: `src.prompt_bar`, `src.win32_window`, and
    `src.overlay` or anything under it (#081 A1a: the overlay is a package now, so a plain name
    match would let `from src.overlay.window import ...` through).
    """
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                # tray.py sits in `src`, so `from .x import y` is `src.x` and `from . import x` is
                # `src.x` for each name (a level of 2 or more would leave `src`, so it's skipped).
                if node.level != 1:
                    continue
                if node.module:
                    imported.add(f"src.{node.module}")
                else:
                    imported.update(f"src.{alias.name}" for alias in node.names)
            elif node.module:
                imported.add(node.module)
                if node.module == "src":  # `from src import overlay` imports src.overlay
                    imported.update(f"src.{alias.name}" for alias in node.names)
    return {name for name in imported
            if name in ("src.prompt_bar", "src.win32_window")
            or name == "src.overlay" or name.startswith("src.overlay.")}


def test_the_tray_module_does_not_import_the_overlay_or_prompt_bar():
    """
    Keeps the tray off #029's files, and keeps the menu from ever being parented to a window whose
    styles carry the hard rules.
    """
    with open(TRAY_SOURCE_PATH, "r", encoding="utf-8") as handle:
        source = handle.read()

    assert not forbidden_tray_imports(source)


@pytest.mark.parametrize("source", [
    "from src.overlay.window import OverlayWindow",
    "import src.overlay.window",
    "from src.overlay import OverlayWindow",
    "import src.overlay",
    "from src import overlay",
    "from .overlay import window",
    "from .overlay.window import OverlayWindow",
    "from . import overlay",
    "from .prompt_bar import PromptBar",
    "from src.prompt_bar import PromptBar",
    "from src.win32_window import configure_overlay_window",
])
def test_the_tray_import_check_catches_what_it_forbids(source):
    """Negative control: the same check the test above runs, on source it must reject."""
    assert forbidden_tray_imports(source)


def test_the_tray_import_check_lets_other_modules_through():
    assert not forbidden_tray_imports(
        "from src.overlay_geometry import local_point; from src.config import VISUAL_CONFIG; import src.tray_icon"
    )


# --- Clear drawings (Decision 8) --------------------------------------------------------------

@pytest.mark.medium
def test_tray_item_clear_drawings_appears_only_when_callback_given(app):
    fake, logs = FakeApp(), []
    # 1. Without callback: no clear drawings action
    handle = install_tray(fake, log=logs.append)
    assert handle is not None
    assert handle.clear_drawings_action is None
    texts = [a.text() for a in handle.menu.actions()]
    assert "Clear drawings" not in texts
    handle.tray.hide()

    # 2. With callback: clear drawings action present and wired
    cleared = []
    handle2 = install_tray(fake, log=logs.append, on_clear_drawings=lambda: cleared.append(True))
    assert handle2 is not None
    assert handle2.clear_drawings_action is not None
    assert handle2.clear_drawings_action.text() == "Clear drawings"
    handle2.clear_drawings_action.trigger()
    assert cleared == [True]
    handle2.tray.hide()


@pytest.mark.medium
def test_tray_item_clear_drawings_raising_callback_does_not_escape(app):
    fake, logs = FakeApp(), []
    def exploding_clear():
        raise RuntimeError("Clear failed explosion!")

    handle = install_tray(fake, log=logs.append, on_clear_drawings=exploding_clear)
    assert handle is not None
    # Triggering the action must not raise
    handle.clear_drawings_action.trigger()
    assert any("Clear drawings failed: Clear failed explosion!" in line for line in logs)
    handle.tray.hide()


@pytest.mark.medium
@pytest.mark.parametrize("initial", [False, True])
def test_tray_reverts_hide_at_startup_with_signals_blocked_when_callback_returns_false(app, initial):
    fake, logs = FakeApp(), []
    handle = install_tray(fake, log=logs.append, hide_at_startup=initial, on_hide_at_startup=lambda _on: False)
    assert handle is not None
    toggled = []
    handle.hide_at_startup_action.toggled.connect(toggled.append)
    handle.hide_at_startup_action.trigger()
    assert handle.hide_at_startup_action.isChecked() is initial
    assert toggled == [not initial]
    handle.tray.hide()


@pytest.mark.medium
def test_tray_version_line_reads_package_version(app, monkeypatch):
    import src
    monkeypatch.setattr(src, "__version__", "9.9.9")
    fake, logs = FakeApp(), []
    handle = install_tray(fake, log=logs.append)
    assert handle is not None
    try:
        actions = handle.menu.actions()
        assert actions[0].text() == "Shadow Cursor 9.9.9"
        assert not actions[0].isEnabled()
        assert actions[1] is handle.quit_action
    finally:
        handle.tray.hide()

