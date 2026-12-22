"""Pointing-tag parsing, look-capture handling, and overlay command dispatch (#144).

Job: parses `[POINT]`, `[MARKER]`, `[HIGHLIGHT]`, `[CAPTION]`, `[CLEAR]`, `[CARD]` tags from
middle-man replies, tracks `last_frame` from turns and `look` tool calls, and dispatches owned
overlay commands (`Owner.MIDDLEMAN`) and response cards.

Threads: all methods run on the Qt thread only.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from src.config import ANIMATION_CONFIG, VISUAL_CONFIG, HistoryConfig
from src.middleman.turns_types import _Exchange, _Notice
from src.overlay.drawing.commands import put_owned
from src.overlay.drawing.model import Owner
from src.pointing import (
    ReplyTags,
    ScreenCapture,
    build_overlay_commands,
    coordinate_grid_for,
    parse_reply_tags,
)
from src.transcript import archive_capture, local_iso


@dataclass
class ParsedTurnReply:
    """Result of parsing reply tags from a completed or incomplete middle-man reply."""

    text: Optional[str]
    kept: str
    parsed: Optional[ReplyTags]
    raw_tags: Optional[str]
    card: Optional[str]


def _extract_raw_tags(text: str, parsed: ReplyTags) -> Optional[str]:
    if not parsed.found_tag:
        return None
    if parsed.display_text:
        idx = text.rfind(parsed.display_text)
        if idx >= 0:
            return text[idx + len(parsed.display_text):].strip() or None
        return text[len(parsed.display_text):].strip() or None
    return text.strip() or None


class PointingCoordinator:
    """Parses pointing tags, manages `last_frame`, and dispatches owned overlay commands."""

    def __init__(
        self,
        *,
        command_queue: Optional[Any],
        show_card: Optional[Callable[[str], None]],
        history_config: HistoryConfig,
        guard_fn: Callable[..., None],
    ) -> None:
        self._command_queue = command_queue
        self._show_card = show_card
        self._history = history_config
        self._guard = guard_fn
        self.last_frame: Optional[ScreenCapture] = None

    @staticmethod
    def parse_reply(text: Optional[str], error: Optional[str], written: str) -> ParsedTurnReply:
        """Strips pointing/card tags from `text` (or `written` on error) and returns `ParsedTurnReply`."""
        kept = written if error is not None else ""
        parsed: Optional[ReplyTags] = None
        raw_tags: Optional[str] = None
        card: Optional[str] = None

        if error is not None:
            if kept:
                kept = parse_reply_tags(kept, allow_card=True).display_text
        elif text:
            parsed = parse_reply_tags(text, allow_card=True)
            raw_tags = _extract_raw_tags(text, parsed)
            text = parsed.display_text
            card = parsed.card

        return ParsedTurnReply(text=text, kept=kept, parsed=parsed, raw_tags=raw_tags, card=card)

    def handle_look(
        self,
        ex: Optional[_Exchange],
        capture: Any,
        refused: Any,
        attach_notice_fn: Callable[[_Exchange, _Notice], None],
    ) -> None:
        """Records a screenshot taken or refused by the `look` tool (#063 MM5b, decision 5; Qt thread)."""
        if ex is None:
            path = getattr(capture, "path", None)
            if path:
                archive_capture(path, self._history.archive_dir)
            return

        if refused:
            notice = _Notice(
                text=f"Didn't look at the screen: {refused}",
                data={"tool": "look", "refused": str(refused)},
                ts=local_iso(time.time()),
            )
        else:
            w = getattr(capture, "image_width", None)
            h = getattr(capture, "image_height", None)
            data = {"tool": "look"}
            if w is not None and h is not None:
                data["width"] = w
                data["height"] = h
            notice = _Notice(text="Looked at the screen", data=data, ts=local_iso(time.time()))
            ex.capture = capture
            ex.look_captures.append((capture, notice))
            self.last_frame = capture
        attach_notice_fn(ex, notice)

    def warn_if_no_frame(
        self,
        ex: _Exchange,
        parsed: Optional[ReplyTags],
        attach_notice_fn: Callable[[_Exchange, _Notice], None],
    ) -> None:
        """Attaches a 'Not pointed' notice when `parsed` has pointing tags but no frame exists."""
        frame = ex.capture if ex.capture is not None else self.last_frame
        if (
            parsed
            and (parsed.point or parsed.markers or parsed.highlights or parsed.notes or parsed.arrows or parsed.paths)
            and frame is None
        ):
            notice = _Notice(
                text="Not pointed: no screenshot has been taken yet, so there was nothing to place the tags on.",
                data={"reason": "no_screenshot"},
                ts=local_iso(time.time()),
            )
            attach_notice_fn(ex, notice)

    def apply_pointing(
        self,
        ex: _Exchange,
        parsed: Optional[ReplyTags],
        card: Optional[str],
    ) -> None:
        """Dispatches overlay commands for `parsed`, updates `last_frame`, and shows `card`."""
        frame = ex.capture if ex.capture is not None else self.last_frame
        if parsed and self._command_queue is not None:
            commands = build_overlay_commands(
                parsed,
                frame,
                guidance_duration_sec=VISUAL_CONFIG.guidance_duration_sec,
                point_dwell_sec=ANIMATION_CONFIG.default_dwell_sec,
                coordinate_grid=coordinate_grid_for(ex.engine),
            )
            for cmd in commands:
                put_owned(self._command_queue, Owner.MIDDLEMAN, cmd)

        if ex.capture is not None:
            self.last_frame = ex.capture
        if card and self._show_card is not None:
            self._guard(self._show_card, card)
