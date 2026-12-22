"""
Clean shutdown for Shadow Cursor (backlog #034).

While Qt's C++ event loop runs, Python only notices Ctrl+C when Python code next runs, which was
the 60 FPS animation callback: the KeyboardInterrupt was raised inside a Qt callback, PyQt aborted
the process, and the aboutToQuit cleanup (hotkey listener, engine processes) never ran.

Instead, SIGINT (and SIGBREAK, Ctrl+Break) ask the application to quit, and a short repeating
timer hands control to Python often enough for the handler to run promptly.
"""

import signal
from typing import Callable, Iterable, Optional, Tuple

from PyQt6.QtCore import QTimer

WAKE_INTERVAL_MS = 200


def _log(msg: str):
    print(f"[Shadow Cursor] {msg}", flush=True)


def install_quit_on_interrupt(app, interval_ms: int = WAKE_INTERVAL_MS, log: Callable[[str], None] = _log) -> QTimer:
    """
    Routes Ctrl+C / Ctrl+Break to app.quit() so the normal aboutToQuit cleanup runs.
    Returns the wake-up timer; keep a reference to it for the app's lifetime.
    """
    state = {"quitting": False}

    def handle(signum, _frame):
        if state["quitting"]:
            return  # a second press while shutting down changes nothing
        state["quitting"] = True
        log("Interrupt received, quitting...")
        app.quit()

    signal.signal(signal.SIGINT, handle)
    if hasattr(signal, "SIGBREAK"):  # Windows only
        signal.signal(signal.SIGBREAK, handle)

    timer = QTimer()
    timer.timeout.connect(lambda: None)  # returning to Python lets pending signal handlers run
    timer.start(interval_ms)
    return timer


def make_cleanup(steps: Iterable[Tuple[str, Callable[[], None]]],
                 log: Callable[[str], None] = _log) -> Callable[[], None]:
    """
    Builds the aboutToQuit handler: runs each (name, step) in order, once. A failing step is logged
    and does not stop the ones after it, so the engine processes are stopped even if the hotkey
    listener raises.
    """
    steps = list(steps)
    done = {"ran": False}

    def cleanup():
        if done["ran"]:
            return
        done["ran"] = True
        log("Shutting down...")
        for name, step in steps:
            try:
                step()
            except Exception as e:  # keep going: later steps still matter
                log(f"shutdown: {name} failed: {e}")
        log("Stopped.")

    return cleanup
