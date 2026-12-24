"""
Shared fixtures and helpers for the overlay command, store, pointer-state and Pointer tests (#146).

Not a test module itself (pytest only collects `test_*.py`). Import the fixtures by name; each
importing module gets its own `app` (module scope) and `overlay` (function scope).
"""

import queue
import sys

import pytest
from PyQt6.QtWidgets import QApplication

from src.overlay.drawing.model import DrawingStore
from src.overlay.window import OverlayWindow


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def overlay(app):
    window = OverlayWindow(queue.Queue())
    window.timer.stop()  # drive ticks by hand
    yield window
    window.close()


def send(overlay, *commands):
    """Queues the commands and processes the queue, as the running app does."""
    for command in commands:
        overlay.command_queue.put(command)
    overlay._process_commands()


def use_fake_clock(overlay, start: float = 1000.0, **store_kwargs) -> list[float]:
    """Gives `overlay` a fresh store on a fake clock; set or advance `clock[0]` to move time."""
    clock = [start]
    overlay.store = DrawingStore(
        clock=lambda: clock[0],
        geometry=(overlay.vx, overlay.vy, overlay.vw, overlay.vh),
        **store_kwargs,
    )
    return clock
