"""
Decides when the overlay has to repaint, and how much of it (backlog #018).

The overlay covers the whole virtual screen, so an unconditional repaint every frame
costs a full-screen composite 60 times a second even while the cursor rests. This module
compares what the last frame drew with what this frame would draw:

  - nothing changed            -> no repaint at all
  - only the cursor moved      -> repaint the cursor and bubble rectangles, old and new
  - the AmbientRunPill changed -> repaint the pill's rectangle, old and new (#038 O7)
  - anything else changed      -> repaint everything

Since #029 the overlay is two windows. Since #081 A2b the drawings layer syncs
from the drawing store, so this module decides only for the cursor layer:

  - `dirty_rects` / `cursor_layer_changed` -> the cursor layer (pointer and speech bubble)

IMPORTANT: this only works while no paint path in `overlay/window.py` is time-derived. Checked
2026-09-18: no draw helper reads a clock or derives alpha from elapsed time, so equal
state means an identical frame. If a fade or a real pulsing ring is ever added, either
put its quantised phase in the snapshot or keep that element out of the skip, otherwise
the animation freezes whenever the rest of the state is still. (`_draw_marker`'s
"Pulsing ring" is only a comment; the ring is a fixed shape.)

Pure functions and plain tuples: no Qt, no Windows calls, testable without a display.
The thresholds themselves live on `AnimationConfig` (`src/config.py`) and are read at call time.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from src.config import ANIMATION_CONFIG

# A rectangle in overlay-local coordinates: (x, y, width, height)
Rect = Tuple[float, float, float, float]

# The thresholds, the rectangle padding and the full-repaint cadence live on AnimationConfig
# (src/config.py), beside the other animation settings. They are read at call time, so a caller
# or a test can change them on ANIMATION_CONFIG without reloading this module.


@dataclass(frozen=True)
class OverlaySnapshot:
    """Everything `OverlayWindow.paintEvent` reads, frozen for comparison with the next frame."""
    cursor_x: float
    cursor_y: float
    cursor_angle: float
    cursor_scale: float
    cursor_color: str
    mode: str
    label: str
    label_size: Tuple[float, float] = (0.0, 0.0)  # measured by the caller; Qt fonts stay out of here
    geometry: Tuple[int, int] = (0, 0)  # virtual screen (width, height)
    cursor_state: str = "idle"
    spinner_angle: float = 0.0
    elapsed_sec: int = 0
    breathe_phase: float = 0.0
    # #038 O7 (decision 21): the AmbientRunPill -- what it shows (text, colour, unread count), or
    # () while it is hidden -- and its box, measured by the overlay (None while hidden). The pill's
    # notice expiry is time-derived, so it is resolved into `pill` before the snapshot is taken.
    pill: Tuple = ()
    pill_box: Optional[Rect] = None


def _bubble_is_drawn(snap: OverlaySnapshot) -> bool:
    """The bubble only shows while the cursor dwells on a target or flies back."""
    return bool(snap.label) and snap.mode in ("dwelling", "returning")


def cursor_moved(previous: OverlaySnapshot, current: OverlaySnapshot) -> bool:
    """True when the pointer's position, heading, size or colour changed visibly."""
    if (
        abs(current.cursor_x - previous.cursor_x) >= ANIMATION_CONFIG.repaint_move_epsilon
        or abs(current.cursor_y - previous.cursor_y) >= ANIMATION_CONFIG.repaint_move_epsilon
        or abs(current.cursor_angle - previous.cursor_angle) >= ANIMATION_CONFIG.repaint_angle_epsilon
        or abs(current.cursor_scale - previous.cursor_scale) >= ANIMATION_CONFIG.repaint_scale_epsilon
        or current.cursor_color != previous.cursor_color
    ):
        return True
    if current.cursor_state == "thinking":
        return (
            abs(current.spinner_angle - previous.spinner_angle) >= 1.0
            or current.elapsed_sec != previous.elapsed_sec
        )
    if current.cursor_state == "approval_waiting":
        return abs(current.breathe_phase - previous.breathe_phase) >= 0.04
    return False


def cursor_layer_changed(previous: OverlaySnapshot, current: OverlaySnapshot) -> bool:
    """
    True when something the cursor layer draws, other than the pointer itself, changed.

    That is the bubble (its text, its measured size, and the mode that decides whether it shows),
    the pointer visual state, and the viewport.
    """
    return (
        previous.geometry != current.geometry
        or previous.mode != current.mode
        or previous.label != current.label
        or previous.label_size != current.label_size
        or previous.cursor_state != current.cursor_state
    )


def cursor_rect(snap: OverlaySnapshot, cursor_size: float) -> Rect:
    """
    Bounding box of the pointer at any rotation, including its +2/+3 drop shadow.

    The chevron reaches `cursor_size` behind the tip and 0.42 of it to each side, so at
    any angle it stays inside a square of that radius centred on the tip. Extra padding is
    allocated for the 14px accent/alert bloom and the 30px thinking spinner.
    """
    padding = ANIMATION_CONFIG.repaint_rect_padding
    extra_reach = 16.0 if snap.cursor_state in ("thinking", "run_active", "approval_waiting") else 0.0
    reach = (cursor_size + extra_reach) * max(snap.cursor_scale, 0.0) + padding
    return (
        snap.cursor_x - reach,
        snap.cursor_y - reach,
        reach * 2 + 2,  # +2/+3: the shadow is drawn offset down-right of the pointer
        reach * 2 + 3,
    )


def badge_rect(snap: OverlaySnapshot) -> Optional[Rect]:
    """
    Bounding box of the approval-waiting badge pill, placed offset from pointer tip.
    """
    if snap.cursor_state != "approval_waiting":
        return None
    padding = ANIMATION_CONFIG.repaint_rect_padding
    bx = snap.cursor_x + 18.0
    by = snap.cursor_y - 18.0
    bw = 140.0
    bh = 28.0
    return (
        bx - padding,
        by - padding,
        bw + padding * 2 + 2,
        bh + padding * 2 + 3,
    )


def bubble_rect(snap: OverlaySnapshot) -> Optional[Rect]:
    """
    Bounding box of the speech bubble, mirroring `_draw_bubble`'s placement and clamping.
    None when no bubble is drawn this frame.
    """
    if not _bubble_is_drawn(snap):
        return None
    padding = ANIMATION_CONFIG.repaint_rect_padding
    text_w, text_h = snap.label_size
    bubble_w = text_w + 30  # pad_x 15 either side
    bubble_h = text_h + 20  # pad_y 10 top and bottom
    view_w, view_h = snap.geometry
    bx = snap.cursor_x + 18
    by = snap.cursor_y - bubble_h - 12
    bx = max(10.0, min(view_w - bubble_w - 10.0, bx))
    by = max(10.0, min(view_h - bubble_h - 10.0, by))
    return (
        bx - padding,
        by - padding,
        bubble_w + padding * 2 + 2,  # +2/+3 for the bubble's own drop shadow
        bubble_h + padding * 2 + 3,
    )


def pill_changed(previous: OverlaySnapshot, current: OverlaySnapshot) -> bool:
    """True when the AmbientRunPill shows something else, moved, or appeared or went (#038 O7).
    The run watcher reports every second; an unchanged pill must add no repaint."""
    return previous.pill != current.pill or previous.pill_box != current.pill_box


def pill_rect(snap: OverlaySnapshot) -> Optional[Rect]:
    """The pill's box with the repaint padding and room for its drop shadow; None while hidden."""
    if snap.pill_box is None:
        return None
    padding = ANIMATION_CONFIG.repaint_rect_padding
    x, y, w, h = snap.pill_box
    return (x - padding, y - padding, w + padding * 2 + 2, h + padding * 2 + 3)


def dirty_rects(previous: Optional[OverlaySnapshot], current: OverlaySnapshot,
                cursor_size: float) -> Optional[List[Rect]]:
    """
    What to repaint this frame.

      None  -> repaint the whole overlay (first frame, or something other than the cursor changed)
      []    -> repaint nothing, the frame is identical
      [...] -> repaint these rectangles only

    Rectangles cover both the old and the new position, so the pointer's (or the pill's)
    previous frame is erased as well as its new one drawn.
    """
    if previous is None or cursor_layer_changed(previous, current):
        return None
    rects: List[Rect] = []
    if cursor_moved(previous, current):
        rects.extend([cursor_rect(previous, cursor_size), cursor_rect(current, cursor_size)])
        for snap in (previous, current):
            rect = bubble_rect(snap)
            if rect is not None:
                rects.append(rect)
            brect = badge_rect(snap)
            if brect is not None:
                rects.append(brect)
    # The pill (#038 O7) only dirties its own rectangle, and only when it changed: the cursor's
    # 60 FPS path is never widened to the whole window for it.
    if pill_changed(previous, current):
        for snap in (previous, current):
            rect = pill_rect(snap)
            if rect is not None:
                rects.append(rect)
    return rects


def should_force_full_repaint(frame_counter: int, interval: Optional[int] = None) -> bool:
    """Safety valve: every `interval` frames, repaint everything regardless of the comparison.

    `interval` defaults to AnimationConfig.full_repaint_interval_frames.
    """
    if interval is None:
        interval = ANIMATION_CONFIG.full_repaint_interval_frames
    return interval > 0 and frame_counter % interval == 0
