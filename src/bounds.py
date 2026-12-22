"""
Monitor bounds checks for coordinates sent by agents (backlog #014).

Windows' virtual screen is the bounding box of all monitors, so it contains areas no
monitor shows: the gap under a shorter monitor, or space around monitors placed at
different heights. Coordinates are checked against the real monitor rectangles instead.
Points outside every monitor move to the nearest point on a monitor; regions are kept if
monitors fully cover them, trimmed to the monitor they overlap most, or moved onto the
nearest monitor when they overlap none. Callers are told when anything was adjusted.

Rectangles are (left, top, right, bottom) in global pixels, right/bottom exclusive, as
returned by EnumDisplayMonitors. Pure functions, testable without a display.
"""

from typing import List, Sequence, Tuple

from src.transcript import log_once

Rect = Tuple[int, int, int, int]


def _overlap(x: int, y: int, w: int, h: int, rect: Rect) -> Tuple[int, int, int, int]:
    left, top, right, bottom = rect
    ox1, oy1 = max(x, left), max(y, top)
    ox2, oy2 = min(x + w, right), min(y + h, bottom)
    return ox1, oy1, max(0, ox2 - ox1), max(0, oy2 - oy1)


def clamp_point(x: int, y: int, monitors: Sequence[Rect]) -> Tuple[int, int, bool]:
    """Returns (x, y, adjusted). Points on a monitor are unchanged."""
    if not monitors:
        return x, y, False
    for left, top, right, bottom in monitors:
        if left <= x < right and top <= y < bottom:
            return x, y, False
    best = None
    for left, top, right, bottom in monitors:
        cx = min(max(x, left), right - 1)
        cy = min(max(y, top), bottom - 1)
        distance = (cx - x) ** 2 + (cy - y) ** 2
        if best is None or distance < best[0]:
            best = (distance, cx, cy)
    return best[1], best[2], True


def clamp_region(x: int, y: int, w: int, h: int, monitors: Sequence[Rect]) -> Tuple[int, int, int, int, bool]:
    """Returns (x, y, w, h, adjusted) for a region given by its top-left corner and size."""
    if not monitors or w <= 0 or h <= 0:
        return x, y, w, h, False

    overlaps = [(_overlap(x, y, w, h, rect), rect) for rect in monitors]
    covered = sum(ow * oh for (_, _, ow, oh), _ in overlaps)  # monitors never overlap each other
    if covered >= w * h:
        return x, y, w, h, False  # fully visible, possibly spanning several monitors

    (ox, oy, ow, oh), _ = max(overlaps, key=lambda item: item[0][2] * item[0][3])
    if ow * oh > 0:
        return ox, oy, ow, oh, True  # trimmed to the monitor showing most of it

    # Entirely off-screen: move it onto the monitor nearest its centre, shrinking to fit
    cx, cy, _ = clamp_point(x + w // 2, y + h // 2, monitors)
    left, top, right, bottom = next(rect for rect in monitors if rect[0] <= cx < rect[2] and rect[1] <= cy < rect[3])
    nw, nh = min(w, right - left), min(h, bottom - top)
    nx = min(max(cx - nw // 2, left), right - nw)
    ny = min(max(cy - nh // 2, top), bottom - nh)
    return nx, ny, nw, nh, True


def monitor_rects_or_empty(source) -> List[Rect]:
    """Calls a monitor source, returning [] if it fails (checks are skipped rather than breaking the bridge)."""
    try:
        return list(source())
    except Exception as exc:  # noqa: BLE001 -- skip bounds checks rather than breaking the bridge
        log_once(f"bounds: monitor_rects failed: {exc}")
        return []
