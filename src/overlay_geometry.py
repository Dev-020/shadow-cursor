"""
The overlay's window rectangle: the whole desktop, but not a full-screen app (#038, issue 19;
at 100 % display scaling, see "Limits" below).

The overlay (`OverlayWindow` and its `DrawingsWindow`, #029) used to be exactly the virtual
desktop. Windows then counts it as a full-screen app: `SHQueryUserNotificationState` reads 2
(`QUNS_BUSY`), and the rule "turn on do not disturb automatically when using an app in
full-screen mode" silences every notification while Shadow Cursor runs.

Measured on the user's laptop (one 1920x1200 monitor, 2026-09-28; the probe is recorded in the
report of the O7 live-check fix step), with the overlay's real flags and styles:

    the virtual desktop exactly                 -> 2 (busy)
    1 px short on the bottom, top, right or left -> 5 (accepts notifications)
    1 px larger on every side                    -> 2 (busy)
    one window per monitor, exactly the monitor  -> 2 (busy)
    one window per monitor, 1 px short           -> 5
    the virtual desktop, not topmost             -> 2 (busy)

So Windows asks whether a window's rectangle *contains* a monitor's; being topmost is not what
it looks at. The overlay therefore stays one window per layer (the #029 order, the restack, the
dirty-rect path and the coordinates are unchanged) and gives up one pixel row or column on the
edge of the desktop, chosen so that no monitor is contained:

  * each monitor that touches a trimmed edge of the desktop's bounding box loses that one row
    or column from the overlay, so the rectangle no longer contains it;
  * the edges are tried smallest set first, in the order bottom, top, right, left: one monitor,
    side-by-side monitors whose bottoms line up, and monitors of different heights whose tops
    line up all need a single edge; monitors stacked vertically, or a 2x2 grid, need two;
  * a monitor that touches no edge of the desktop's bounding box (only possible with three or
    more monitors, e.g. a small screen between two portrait ones) can't be excluded by trimming
    one pixel: all four edges are trimmed and that monitor stays contained. `contained_monitors`
    says so, and the overlay logs it once.

Limits (review of the fix, nits N1 and N3):

  * **It holds at 100 % display scaling only.** At any other scale Qt treats the rectangle
    `setGeometry` gets as device-independent pixels, so the native window grows by the scale
    factor, can contain the monitor again, and Windows may count the overlay as a full-screen app
    once more. Fixing that belongs to the overlay-wide DPI work, not here.
  * **The dashboard, while it is open, is a full-screen window, and that is intended.** It
    covers the whole virtual desktop by design, so while it is open Windows may turn on Do Not
    Disturb and hold toasts back; notices still reach Chat.
  * A point clamped onto a monitor (src/bounds.py) can land on the row or column the overlay
    gave up. The overlay draws it on its own last row or column (`local_point`): the reported
    coordinates are unchanged, only where the point is drawn moves by that one pixel.

Rectangles here are monitors' (left, top, right, bottom), right/bottom exclusive, as
`EnumDisplayMonitors` returns them (src/bounds.py), and the result is the overlay's
(x, y, width, height) in the same global pixels. Pure functions: no Qt, no Windows calls.
"""

from itertools import combinations
from typing import Optional, Sequence, Tuple

LTRB = Tuple[int, int, int, int]
XYWH = Tuple[int, int, int, int]

# The order edges are tried in. The bottom row sits under the taskbar on most set-ups, so losing
# it there costs least; the top row is next (the pill and the caption stay 12 px and more below it).
EDGE_PREFERENCE = ("bottom", "top", "right", "left")

# How far each trimmed edge moves in. One pixel is all Windows' check needs (measured).
TRIM_PX = 1


def desktop_bounds(monitors: Sequence[LTRB]) -> LTRB:
    """The bounding box of every monitor: the virtual desktop, as (left, top, right, bottom)."""
    return (min(m[0] for m in monitors), min(m[1] for m in monitors),
            max(m[2] for m in monitors), max(m[3] for m in monitors))


def contains(outer: LTRB, inner: LTRB) -> bool:
    """True when `outer` covers every pixel of `inner` (equal counts as containing)."""
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _touches(bounds: LTRB, monitor: LTRB, edge: str) -> bool:
    index = {"left": 0, "top": 1, "right": 2, "bottom": 3}[edge]
    return monitor[index] == bounds[index]


def _trim(bounds: LTRB, edges: Sequence[str], px: int = TRIM_PX) -> LTRB:
    left, top, right, bottom = bounds
    if "left" in edges:
        left += px
    if "top" in edges:
        top += px
    if "right" in edges:
        right -= px
    if "bottom" in edges:
        bottom -= px
    return left, top, right, bottom


def trimmed_edges(monitors: Sequence[LTRB]) -> Tuple[str, ...]:
    """The smallest set of desktop edges (in `EDGE_PREFERENCE` order) that every monitor
    touches at least one of; all four when no set does (a monitor touching none)."""
    monitors = [tuple(m) for m in monitors if m[2] > m[0] and m[3] > m[1]]
    if not monitors:
        return ("bottom",)
    bounds = desktop_bounds(monitors)
    for size in range(1, len(EDGE_PREFERENCE) + 1):
        for edges in combinations(EDGE_PREFERENCE, size):
            if all(any(_touches(bounds, m, e) for e in edges) for m in monitors):
                return edges
    return EDGE_PREFERENCE


def overlay_rect(monitors: Sequence[LTRB], virtual: Optional[XYWH] = None) -> XYWH:
    """
    The overlay's (x, y, width, height): the monitors' bounding box less one pixel on the edges
    `trimmed_edges` picks. With no monitor list (enumeration failed), `virtual` -- the
    (x, y, width, height) from `GetSystemMetrics` -- one pixel short at the bottom.
    """
    monitors = [tuple(m) for m in monitors if m[2] > m[0] and m[3] > m[1]]
    if not monitors:
        if virtual is None:
            raise ValueError("no monitors and no virtual screen to size the overlay from")
        x, y, w, h = virtual
        return int(x), int(y), int(w), max(1, int(h) - TRIM_PX)
    left, top, right, bottom = _trim(desktop_bounds(monitors), trimmed_edges(monitors))
    return left, top, right - left, bottom - top


def contained_monitors(rect: XYWH, monitors: Sequence[LTRB]) -> Tuple[LTRB, ...]:
    """The monitors the overlay's rectangle still fully covers (empty in every layout but the
    one `trimmed_edges` can't solve)."""
    x, y, w, h = rect
    outer = (x, y, x + w, y + h)
    return tuple(tuple(m) for m in monitors if contains(outer, tuple(m)))


def local_point(gx: float, gy: float, rect: XYWH) -> Tuple[float, float]:
    """A global point as the overlay draws it: relative to the overlay's origin, clamped to
    `0..width-1` and `0..height-1` (review nit N2). A point src/bounds.py clamped onto a
    monitor's last row or column, on an edge the overlay gave up, is then drawn on the overlay's
    own last row or column instead of just outside the window. Only for drawing: the reported
    coordinates are not changed."""
    x, y, w, h = rect
    lx = min(max(float(gx) - x, 0.0), float(max(0, w - 1)))
    ly = min(max(float(gy) - y, 0.0), float(max(0, h - 1)))
    return lx, ly


def hud_rect(requested: XYWH, monitor: XYWH, margin: int) -> XYWH:
    """Clamps `requested` `(x, y, width, height)` inside `monitor`'s margin box (#062 phase H2).

    - Clamps the size to at most `monitor`'s size less `margin` on every side.
    - Moves `(x, y)` so the rectangle lies wholly inside the monitor's margin box.
    - The returned rectangle can never contain `monitor`, so Windows never counts the HUD as a
      full-screen app (issue 19).
    - `monitor` is Qt's `QScreen.availableGeometry()` `(x, y, width, height)`, in the same logical
      pixels as the HUD's own geometry (`QWidget.geometry()` / `setGeometry()`). That keeps the
      clamp right at any display scaling, unlike the overlay's Win32 rectangles.
    """
    rx, ry, rw, rh = int(requested[0]), int(requested[1]), int(requested[2]), int(requested[3])
    mx, my, mw, mh = int(monitor[0]), int(monitor[1]), max(1, int(monitor[2])), max(1, int(monitor[3]))
    m = max(0, int(margin))

    box_left = mx + m
    box_top = my + m
    box_right = max(box_left + 1, mx + mw - m)
    box_bottom = max(box_top + 1, my + mh - m)
    box_w = box_right - box_left
    box_h = box_bottom - box_top

    w = min(max(1, rw), box_w)
    h = min(max(1, rh), box_h)

    # Even if margin <= 0, the HUD rectangle may never cover the whole monitor (issue 19).
    if w >= mw and h >= mh:
        h = max(1, mh - TRIM_PX)

    x = min(max(rx, box_left), box_right - w)
    y = min(max(ry, box_top), box_bottom - h)
    return x, y, w, h

