"""Shared helpers for HUD, prompt-bar, and capsule tests (#146 P5a).

Kept outside `test_*.py` so pytest does not collect helpers as tests.
"""

from __future__ import annotations

from dataclasses import replace
import os
import time
from typing import Callable

from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QMouseEvent

from src import conversation_store as store
from src.cli_session import EnginePool
from src.config import ENGINE_CONFIG, HISTORY_CONFIG
from src.pointing import ScreenCapture


class FakeClock:
    """Monotonic test clock advanced explicitly by tests."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def mouse_press(widget, x: float, y: float, button=Qt.MouseButton.LeftButton) -> QMouseEvent:
    gx = float(widget.x()) + float(x)
    gy = float(widget.y()) + float(y)
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(float(x), float(y)),
        QPointF(gx, gy),
        button,
        button,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mousePressEvent(ev)
    return ev


def mouse_move_global(
    widget,
    gx: float,
    gy: float,
    buttons=Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    lx = float(gx) - float(widget.x())
    ly = float(gy) - float(widget.y())
    ev = QMouseEvent(
        QMouseEvent.Type.MouseMove,
        QPointF(lx, ly),
        QPointF(float(gx), float(gy)),
        Qt.MouseButton.NoButton,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mouseMoveEvent(ev)
    return ev


def mouse_release_global(
    widget,
    gx: float,
    gy: float,
    button=Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    lx = float(gx) - float(widget.x())
    ly = float(gy) - float(widget.y())
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(lx, ly),
        QPointF(float(gx), float(gy)),
        button,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mouseReleaseEvent(ev)
    return ev


def make_store_and_pool(tmp_path):
    """Build an isolated ConversationStore, HistoryConfig, EngineConfig, and EnginePool.

    Returns ``(runs_root, history, cs, config, pool)`` with FakeClaudeSession and
    FakeAgySession wired on ``pool.engines``. The caller owns closing ``pool`` and ``cs``.
    """
    from test_agy_session import FakeAgySession
    from test_claude_session import FakeClaudeSession

    runs_root = tmp_path / "runs"
    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()

    config = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path / "agy"),
        claude_workspace_dir=str(tmp_path / "claude"),
        profiles_dir=str(tmp_path / "engines"),
    )
    pool = EnginePool()
    pool.engines["claude"] = FakeClaudeSession(pool.signals, config)
    pool.engines["agy"] = FakeAgySession(pool.signals, config)
    return runs_root, history, cs, config, pool


def fake_capture(out_dir: str, **_kwargs) -> ScreenCapture:
    """Write a tiny placeholder JPEG in `out_dir` and return its ScreenCapture."""
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"screen-{int(time.time() * 1000)}.jpg")
    with open(path, "wb") as f:
        f.write(b"jpeg-bytes")
    return ScreenCapture(path, 1280, 800, 0, 0, 2560, 1600)


def wait_for_count(app, items: list, count: int, timeout: float = 15.0) -> None:
    """Pump Qt events until `len(items) >= count`, then assert exact equality."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if len(items) >= count:
            break
        time.sleep(0.01)
    app.processEvents()
    assert len(items) == count


def summoned_min_width_hud(app, middleman_available: bool):
    """Build and summon a HudWindow at its smallest effective width.

    Returns ``(hud, thread, vp_w)`` after asserting the reading panel is visible,
    viewport width is at least 350 px, and ``target_chip`` visibility matches
    ``middleman_available``. Caller closes ``hud``.
    """
    from src.conversation import Thread
    from src.hud import HudWindow

    class FakePool:
        def is_busy(self):
            return False

    class FakeTurns:
        pass

    pool = FakePool()
    thread = Thread("middleman" if middleman_available else "frontline", run_async=False)
    hud = HudWindow(pool, thread, turns=FakeTurns() if middleman_available else None)
    min_w = hud._effective_min_width()
    hud.resize(min_w, 500)
    hud.summon(previous_hwnd=0)
    app.processEvents()

    assert hud.reading_panel.isVisible()
    vp_w = hud.reading_panel.viewport().width()
    assert vp_w >= 350
    assert hud.target_chip.isVisible() is middleman_available
    return hud, thread, vp_w
