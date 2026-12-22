"""
The tray toast's rate cap (#038 O7, internal notes decision 20; plan Q6). Qt-free.

Plan Q6: a notification at urgency `attention` or `urgent` also becomes a tray toast, at most one
a minute, the rest coalesced. `ToastLimiter` makes that decision and nothing else; the tray shows
what it returns (R3).

- `offer(run_id, urgency, text)` for each new notification: `info` never toasts. The first one
  toasts at once. Within `min_interval_sec` of the last toast, it is held.
- `flush()` on a timer tick: once the interval has passed, the held ones become one toast.
- A toast for several held notices says "3 more notices from run-0021" with the latest one's
  text. A notice offered after the interval while others are held joins them in that toast.
  When the runs' names wouldn't leave that text room, they are counted instead: "3 more notices
  from 10 runs" (review nit N9).
- The clock is injectable (`clock=`, default `time.monotonic`), so tests drive it.
- A toast's text is short (#038 issue 21: Windows cuts a long one off): at most
  `TOAST_TEXT_MAX_CHARS`, cut at a sentence or else a word boundary with an ellipsis, and "Full
  text in Chat." when cut. The Chat line keeps the full text; the title stays as it is. A notice
  with no text (only spaces or line breaks) says "(no text)", never an empty body.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

from src.config import ORCHESTRATION_CONFIG

TOAST_URGENCIES = ("attention", "urgent")
TITLE_PREFIX = "Shadow Cursor"

# #038 issue 21: a toast's text, including the note below when it is cut
TOAST_TEXT_MAX_CHARS = 120
FULL_TEXT_NOTE = "Full text in Chat."
ELLIPSIS = "…"
# Review nit N9: the smallest `max_chars` short_toast_text works with -- the ellipsis and the
# note (20 characters) plus 20 of the text. A smaller one is raised to it.
TOAST_TEXT_MIN_CHARS = 40
# Review nit N9: the body of a toast for a notice with no text
NO_TEXT = "(no text)"
_SENTENCE_ENDS = ".!?"


@dataclass(frozen=True)
class Toast:
    """One toast to show. `count` is how many notices it stands for (1 for a plain one);
    `urgency` is the highest among them (`urgent` shows the tray's warning icon)."""

    title: str
    text: str
    urgency: str
    run_id: str
    count: int = 1


@dataclass(frozen=True)
class _Held:
    run_id: str
    urgency: str
    text: str


def toast_title(run_id: str) -> str:
    """"Shadow Cursor · run-0021"."""
    return f"{TITLE_PREFIX} · {run_id}" if run_id else TITLE_PREFIX


class ToastLimiter:
    """See the module docstring. Not thread-safe: one owner (the Qt thread's watcher) calls it."""

    def __init__(self, min_interval_sec: float | None = None, *, clock: Callable[[], float] = time.monotonic):
        if min_interval_sec is None:
            min_interval_sec = ORCHESTRATION_CONFIG.toast_min_interval_sec
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._clock = clock
        self._last: float | None = None
        self._held: list[_Held] = []

    @property
    def held(self) -> int:
        """How many notices wait for the next toast."""
        return len(self._held)

    def offer(self, run_id: str, urgency: str, text: str) -> Toast | None:
        """A new notification. Returns the toast to show now, or None (`info`, or held)."""
        if urgency not in TOAST_URGENCIES:
            return None
        self._held.append(_Held(run_id=str(run_id or ""), urgency=urgency, text=str(text or "")))
        return self.flush()

    def flush(self) -> Toast | None:
        """The held notices as one toast once the interval since the last toast has passed; else
        None. Call it on a tick so held notices aren't left waiting for a newer one."""
        if not self._held or not self._interval_passed():
            return None
        held, self._held = self._held, []
        self._last = self._clock()
        return _toast_of(held)

    def _interval_passed(self) -> bool:
        return self._last is None or self._clock() - self._last >= self.min_interval_sec


def short_toast_text(text: str, max_chars: int = TOAST_TEXT_MAX_CHARS) -> str:
    """Issue 21: `text` as it fits a toast. Spaces within a line are collapsed and empty lines
    dropped; line breaks are kept. Text within `max_chars` comes back as it is. Longer text is cut
    to leave room for the ellipsis and the note: after the last sentence end in the second half of
    that room, else at the last word boundary (a single word longer than the room is cut inside
    it); trailing punctuation is dropped, then "…" and a new line "Full text in Chat.".
    `max_chars` is at least `TOAST_TEXT_MIN_CHARS` (40; a smaller one is raised to it), and the
    result is never longer than `max(max_chars, TOAST_TEXT_MIN_CHARS)`. Text that is only spaces
    and line breaks comes back empty; the toast built from it says `NO_TEXT` (`_toast_of`)."""
    max_chars = max(int(max_chars), TOAST_TEXT_MIN_CHARS)
    clean = _clean(text)
    if len(clean) <= max_chars:
        return clean
    suffix = f"{ELLIPSIS}\n{FULL_TEXT_NOTE}"
    room = max(1, max_chars - len(suffix))
    cut = -1
    # A sentence end: its punctuation followed by a space or a line break, within the room
    for i in range(room - 1, room // 2 - 1, -1):
        if clean[i] in _SENTENCE_ENDS and clean[i + 1] in " \n":
            cut = i + 1
            break
    if cut < 0:
        # A word boundary: the last space or line break at or before the room's end
        boundary = max(clean.rfind(" ", 0, room + 1), clean.rfind("\n", 0, room + 1))
        cut = boundary if boundary > 0 else room
    kept = clean[:cut].rstrip(" \n,;:-" + _SENTENCE_ENDS) or clean[:room]
    return kept + suffix


def _clean(text: str) -> str:
    """Spaces within a line collapsed, empty lines dropped, line breaks kept."""
    lines = [" ".join(line.split()) for line in str(text or "").splitlines()]
    return "\n".join(line for line in lines if line)


def _toast_of(held: list[_Held]) -> Toast:
    latest = held[-1]
    urgency = "urgent" if any(h.urgency == "urgent" for h in held) else "attention"
    latest_text = _clean(latest.text) or NO_TEXT
    if len(held) == 1:
        return Toast(title=toast_title(latest.run_id), text=short_toast_text(latest_text), urgency=urgency,
                     run_id=latest.run_id)
    runs: list[str] = []
    for h in held:
        if h.run_id not in runs:
            runs.append(h.run_id)
    where = " and ".join([", ".join(runs[:-1]), runs[-1]]) if len(runs) > 1 else runs[0]
    text = f"{len(held)} more notices from {where}\n{latest_text}"
    if len(runs) > 1 and len(text) > TOAST_TEXT_MAX_CHARS:
        # Review nit N9: the runs are counted, not named, so the latest notice's text keeps room
        text = f"{len(held)} more notices from {len(runs)} runs\n{latest_text}"
    return Toast(title=toast_title(latest.run_id), text=short_toast_text(text), urgency=urgency,
                 run_id=latest.run_id, count=len(held))
