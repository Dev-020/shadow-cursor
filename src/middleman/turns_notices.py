"""Notice, tool, status, activity, and denial event handling for `MiddlemanTurns` (#144).

Job: records tool calls, status/activity updates, general notices, and file-read denials onto
the active exchange or buffers pre-turn notices until the next turn starts.

Threads: all methods run on the Qt thread only.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, Optional

from src.middleman.turns_types import (
    AGENT,
    HANDOFF_STATUS_TEXT,
    TOOL_STATUS_TEXT,
    WRITING_STATUS_TEXT,
    _Exchange,
    _Notice,
)
from src.transcript import local_iso

# AGY's `detail` is the engine's whole message ("Permission denied for read_file(C:\work\repo\.env).
# Matches user-configured deny rule"); the notice names just the path. Greedy, so a ")" inside the
# path doesn't cut it short: it runs to the last ")" before the end of the sentence.
_READ_FILE_PATH = re.compile(
    r"""read_file\s*\(\s*(.+)\s*\)\.?(?:\s|$)|read_file\W{1,6}["']([^"']+)["']""",
    re.IGNORECASE | re.DOTALL,
)


def _denied_path(detail: str) -> str:
    """The path in a denial's `detail` when it names one after `read_file`; else the detail as given."""
    match = _READ_FILE_PATH.search(detail)
    if match:
        path = (match.group(1) or match.group(2) or "").strip().strip("\"'").strip()
        if path:
            return path
    return detail


class NoticeCoordinator:
    """Handles tool, status, activity, notice, and denial events on the Qt thread."""

    def __init__(
        self,
        *,
        thread: Any,
        open_exchanges_getter: Callable[[], Dict[str, _Exchange]],
    ) -> None:
        self._thread = thread
        self._open_exchanges_getter = open_exchanges_getter
        self.waiting_notices: list[_Notice] = []

    def attach_notice(self, ex: _Exchange, notice: _Notice) -> None:
        ex.notices.append(notice)
        self._thread.add_part(ex.exchange_id, "notice", agent=AGENT, text=notice.text, data=notice.data)

    def handle_tool(self, ex: Optional[_Exchange], name: Any) -> None:
        if ex is None:
            return
        label = name.strip() if isinstance(name, str) and name.strip() else "tool"
        if label.lower() in ("look", "mcp__shadow-cursor__look"):
            return
        ex.notices.append(_Notice(text=label, data=None, ts=local_iso(time.time()), kind="tool"))
        self._thread.add_part(ex.exchange_id, "tool", agent=AGENT, text=label)
        ex.after_tool = True
        self.set_activity(ex, "tool")

    def handle_status(self, ex: Optional[_Exchange], text: Any) -> None:
        if ex is not None and isinstance(text, str) and text.strip():
            label = text.strip()
            ex.activity = ""
            self.set_status(ex, label[:1].upper() + label[1:] + "…")

    def set_activity(self, ex: _Exchange, activity: str) -> None:
        if ex.activity == activity:
            return
        ex.activity = activity
        if activity == "tool":
            self.set_status(ex, TOOL_STATUS_TEXT)
        else:
            self.set_status(ex, HANDOFF_STATUS_TEXT if ex.handoff else WRITING_STATUS_TEXT)

    def set_status(self, ex: _Exchange, text: str) -> None:
        if ex.handoff:
            self._thread.set_state(ex.exchange_id, "running", text)
        else:
            self._thread.set_status(ex.engine, text, target=AGENT)

    def handle_notice(self, text: Any) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        notice = _Notice(text=text, data=None, ts=local_iso(time.time()))
        running = [ex for ex in self._open_exchanges_getter().values() if ex.started_at is not None]
        if running:
            self.attach_notice(running[0], notice)
        else:
            self.waiting_notices.append(notice)

    def handle_denial(self, ex: Optional[_Exchange], tool: Any, detail: Any) -> None:
        tool_name = tool if isinstance(tool, str) else ""
        detail_text = detail if isinstance(detail, str) else ""
        notice = _Notice(
            text=f"Couldn't read {_denied_path(detail_text) or 'a file'}",
            data={"tool": tool_name, "detail": detail_text},
            ts=local_iso(time.time()),
        )
        if ex is not None:
            self.attach_notice(ex, notice)
        else:
            self.waiting_notices.append(notice)

    def flush_waiting_notices(self, ex: _Exchange) -> None:
        waiting = list(self.waiting_notices)
        self.waiting_notices.clear()
        for notice in waiting:
            self.attach_notice(ex, notice)
