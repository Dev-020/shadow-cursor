"""Monitor rectangle lookup helpers shared by the HUD and prompt capsule (#142)."""

from __future__ import annotations

from typing import Any, Iterable, Optional

from PyQt6.QtWidgets import QApplication

from src.win32_window import get_virtual_screen_geometry


def _extract_screen_rect(screen: Any) -> Optional[tuple[int, int, int, int]]:
    """Extracts `(x, y, w, h)` from a `QScreen`, `QRect`, or 4-tuple."""
    if screen is None:
        return None
    if isinstance(screen, (tuple, list)) and len(screen) == 4:
        return int(screen[0]), int(screen[1]), int(screen[2]), int(screen[3])
    for attr in ("availableGeometry", "geometry"):
        if hasattr(screen, attr):
            val = getattr(screen, attr)
            geom = val() if callable(val) else val
            if isinstance(geom, (tuple, list)) and len(geom) == 4:
                return int(geom[0]), int(geom[1]), int(geom[2]), int(geom[3])
            if hasattr(geom, "x") and hasattr(geom, "width"):
                return int(geom.x()), int(geom.y()), int(geom.width()), int(geom.height())
    if hasattr(screen, "x") and hasattr(screen, "width"):
        return int(screen.x()), int(screen.y()), int(screen.width()), int(screen.height())
    return None


def _monitor_rect_containing_point(
    cx: int,
    cy: int,
    screens: Optional[Iterable[Any]] = None,
) -> Optional[tuple[int, int, int, int]]:
    """
    Returns `(sx, sy, sw, sh)` of the monitor containing `(cx, cy)` from `screens`
    (defaults to `QApplication.screens()`), or `None` when `(cx, cy)` lies outside all
    listed screens.
    """
    if screens is None:
        screens = QApplication.screens()
    for screen in screens or ():
        rect = _extract_screen_rect(screen)
        if rect is not None and rect[2] > 0 and rect[3] > 0:
            sx, sy, sw, sh = rect
            if sx <= cx < sx + sw and sy <= cy < sy + sh:
                return rect
    return None


def monitor_rect_for_point(
    cx: int,
    cy: int,
    screens: Optional[Iterable[Any]] = None,
) -> tuple[int, int, int, int]:
    """
    Returns `(sx, sy, sw, sh)` of the monitor containing `(cx, cy)` from `screens`
    (defaults to `QApplication.screens()`), falling back to the first screen or the
    virtual screen geometry when `(cx, cy)` is outside all listed screens.
    """
    if screens is None:
        screens = QApplication.screens()
    rects: list[tuple[int, int, int, int]] = []
    for screen in screens or ():
        rect = _extract_screen_rect(screen)
        if rect is not None and rect[2] > 0 and rect[3] > 0:
            rects.append(rect)
            sx, sy, sw, sh = rect
            if sx <= cx < sx + sw and sy <= cy < sy + sh:
                return rect
    if rects:
        return rects[0]
    return get_virtual_screen_geometry()
