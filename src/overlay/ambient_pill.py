"""
The AmbientRunPill and its text helpers (#038 O7), moved verbatim out of the former
`src/overlay.py` (#081 A1a). Display-only state; `OverlayWindow` paints it.
"""

import time
from typing import Callable, Optional, Tuple, Any

from src.config import VISUAL_CONFIG
from src.theme import COLOR_TEXT_PRIMARY


# Plan Q6: the notification urgencies that also show on the pill (and toast).
PILL_NOTICE_URGENCIES = ("attention", "urgent")

# The pill's box: one line of text, rounded ends, and room for the unread count's disc.
PILL_HEIGHT = 28.0
PILL_PAD_X = 14.0
PILL_BADGE_GAP = 8.0
PILL_BADGE_DIAMETER = 18.0


def elide_notice(text: str, max_chars: int) -> str:
    """One line, at most `max_chars` characters, an ellipsis marking a cut."""
    line = " ".join(str(text or "").split())
    if len(line) <= max_chars:
        return line
    return line[: max(0, max_chars - 1)].rstrip() + "\u2026"


class AmbientRunPill:
    """
    The AmbientRunPill (#038 O7, internal notes decision 21): the live run at a glance
    while the dashboard is closed -- "\u25cf run-0021 \u00b7 2 working \u00b7 3/5 done".

    Display-only state. `OverlayWindow` paints it in its own window, which keeps every focus and
    click-through flag (the project's rules 1-2): the pill is no window and takes no input. What it
    shows is `content()`; the overlay puts that in its frame snapshot, so the pill's rectangle is
    dirtied only when the content changes (src/repaint.py), however often the watcher reports.

    - Fed by the app's RunWatcher (`on_live_summary` each tick, `on_notification` each new
      notice) and the dashboard's `visibility_changed` (`set_dashboard_visible`). It polls nothing.
    - Hidden while no run is live, and while the dashboard is visible.
    - For `notice_sec` (10 s) after an `attention` or `urgent` notification it shows that
      notification's text instead, cut to `max_chars` (80), in the urgency's colour.
    - A small count shows the live run's unread `attention`+ notices; the dashboard marks them
      read when it shows the run, and the next summary brings the count down.
    - Plain text only: agent text is never rendered as rich text here.
    The clock is injectable (`clock=`, default `time.monotonic`), so tests drive the 10 s.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 notice_sec: Optional[float] = None, max_chars: Optional[int] = None):
        self._clock = clock
        self.notice_sec = float(VISUAL_CONFIG.pill_notice_sec if notice_sec is None else notice_sec)
        self.max_chars = int(VISUAL_CONFIG.pill_notice_max_chars if max_chars is None else max_chars)
        self.run_id: Optional[str] = None
        self.working = 0
        self.tasks_done = 0
        self.tasks_total = 0
        self.unread = 0
        self.dashboard_visible = False
        self._notice: Optional[Tuple[str, str, float]] = None  # (text, urgency, shown until)

    # -- inputs (RunWatcher and dashboard signals) ------------------------------------------

    def on_live_summary(self, snap: Any):
        """`RunWatcher.live_summary`: the live run (or none) and its counts."""
        self.run_id = getattr(snap, "run_id", None)
        workers = getattr(snap, "workers_by_state", None) or {}
        self.working = int(workers.get("working", 0))
        self.tasks_done = int(getattr(snap, "tasks_done", 0) or 0)
        self.tasks_total = int(getattr(snap, "tasks_total", 0) or 0)
        self.unread = int(getattr(snap, "unread_attention", 0) or 0)

    def on_notification(self, notification: Any):
        """`RunWatcher.notification_posted`: an attention/urgent notice shows for `notice_sec`."""
        urgency = getattr(notification, "urgency", "")
        if urgency not in PILL_NOTICE_URGENCIES:
            return
        text = elide_notice(getattr(notification, "text", ""), self.max_chars)
        self._notice = (text, urgency, self._clock() + self.notice_sec)

    def set_dashboard_visible(self, visible: bool):
        """`DashboardCanvas.visibility_changed`."""
        self.dashboard_visible = bool(visible)

    # -- what to paint ---------------------------------------------------------------------

    @property
    def visible(self) -> bool:
        return self.run_id is not None and not self.dashboard_visible

    def summary_text(self) -> str:
        return (f"\u25cf {self.run_id} \u00b7 {self.working} working \u00b7 "
                f"{self.tasks_done}/{self.tasks_total} done")

    def notice(self) -> Optional[Tuple[str, str]]:
        """The notice shown now, (text, urgency), or None once its time is up."""
        if self._notice is None:
            return None
        text, urgency, until = self._notice
        if self._clock() >= until:
            self._notice = None
            return None
        return text, urgency

    def content(self) -> Tuple:
        """(text, colour, unread count), or () while hidden. Compared frame to frame."""
        if not self.visible:
            return ()
        notice = self.notice()
        if notice is not None:
            text, urgency = notice
            color = VISUAL_CONFIG.pill_urgent_color if urgency == "urgent" else VISUAL_CONFIG.pill_attention_color
        else:
            text, color = self.summary_text(), COLOR_TEXT_PRIMARY
        return (text, color, self.unread)
