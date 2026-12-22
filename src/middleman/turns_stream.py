"""Streaming text buffer and periodic panel-flush coordinator for `MiddlemanTurns` (#063 MM4, #144).

Job: accumulates `on_text` deltas per exchange (inserting paragraph breaks after tool calls),
manages the `QTimer` that flushes `streamable(hold_back_tags(ex.text))` to `Thread.set_partial`,
and stops the timer when no exchange is streaming or on shutdown.

Threads: all methods run on the Qt thread only (`QTimer.timeout` fires on the Qt thread).
"""

from __future__ import annotations

from typing import Any, Callable, Dict

from PyQt6.QtCore import QObject, QTimer

from src.middleman.turns_types import AGENT, _Exchange
from src.pointing import hold_back_tags
from src.stream_text import streamable


class StreamCoordinator:
    """Buffers streaming deltas and flushes partial replies to the timeline at a fixed interval."""

    def __init__(
        self,
        *,
        parent: QObject,
        thread: Any,
        stream_interval_ms: int,
        guard_fn: Callable[..., None],
        open_exchanges_getter: Callable[[], Dict[str, _Exchange]],
        closed_getter: Callable[[], bool],
    ) -> None:
        self._thread = thread
        self._guard = guard_fn
        self._open_exchanges_getter = open_exchanges_getter
        self._closed_getter = closed_getter
        self.timer = QTimer(parent)
        self.timer.setInterval(max(1, int(stream_interval_ms)))
        self.timer.timeout.connect(lambda: self._guard(self.flush))

    def handle_text(
        self, ex: _Exchange, delta: Any, set_activity_fn: Callable[[_Exchange, str], None]
    ) -> None:
        """Appends `delta` to `ex.text` and starts the stream timer if needed (Qt thread)."""
        if not isinstance(delta, str) or not delta:
            return
        if ex.after_tool and delta.strip():
            ex.after_tool = False
            if ex.text.strip():
                trailing = len(ex.text) - len(ex.text.rstrip("\n"))
                leading = len(delta) - len(delta.lstrip("\n"))
                if trailing + leading < 2:
                    ex.text += "\n" * (2 - trailing - leading)
        ex.text += delta
        ex.text_version += 1
        if delta.strip():
            set_activity_fn(ex, "text")
        if not ex.streaming:
            ex.streaming = True
            self.sync_timer()

    def sync_timer(self) -> None:
        """Runs the timer while any open exchange is streaming and not closed (Qt thread)."""
        streaming = not self._closed_getter() and any(
            ex.streaming for ex in self._open_exchanges_getter().values()
        )
        if streaming and not self.timer.isActive():
            self.timer.start()
        elif not streaming and self.timer.isActive():
            self.timer.stop()

    def flush(self) -> None:
        """Flushes changed streaming exchanges to `Thread.set_partial` (Qt thread)."""
        if self._closed_getter():
            self.timer.stop()
            return
        for ex in list(self._open_exchanges_getter().values()):
            if not ex.streaming or ex.shown_version == ex.text_version:
                continue
            ex.shown_version = ex.text_version
            shown = streamable(hold_back_tags(ex.text))
            if shown == ex.shown or not shown.strip():
                continue
            ex.shown = shown
            self._thread.set_partial(ex.exchange_id, AGENT, shown)
        self.sync_timer()

    def stop(self) -> None:
        """Stops the stream timer (Qt thread)."""
        self.timer.stop()
