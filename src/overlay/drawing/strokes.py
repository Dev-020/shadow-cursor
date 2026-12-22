"""
Stroke geometry for the drawing store's `line`, `path`, `ellipse` and `mark` kinds (#068 P1, P2).

Qt-free: the store and the list model import this. A stroke is a list of overlay-local points; this
module turns them into the SVG path string `Stroke.qml` draws (`PathSvg`), the triangles of an
arrow's heads, and the point a label hangs from.
"""

import math
from typing import List, Optional, Sequence, Tuple

Point = Tuple[float, float]

# Stroke widths in pixels, by the names a command uses.
WIDTHS = {"thin": 2, "normal": 3, "thick": 5}
DEFAULT_WIDTH = "normal"

# Catmull-Rom parameterisation: 0.5 is the centripetal one (no cusps or loops at sharp turns).
_ALPHA = 0.5
_EPSILON = 1e-9


def _fmt(value: float) -> str:
    """A number rounded to 0.1 px, without a trailing `.0` and never `-0`."""
    rounded = round(float(value), 1)
    if rounded == 0:
        rounded = 0.0
    text = f"{rounded:.1f}"
    return text[:-2] if text.endswith(".0") else text


def _pt(point: Point) -> str:
    return f"{_fmt(point[0])} {_fmt(point[1])}"


def _dist(a: Point, b: Point) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _segment_controls(p0: Point, p1: Point, p2: Point, p3: Point) -> Tuple[Point, Point]:
    """The two Bezier control points of the centripetal Catmull-Rom segment from `p1` to `p2`,
    with `p0` before and `p3` after. A zero-length neighbour gives a third of the chord instead of
    dividing by zero; a zero-length segment gives a straight one."""
    d1 = _dist(p0, p1) ** _ALPHA
    d2 = _dist(p1, p2) ** _ALPHA
    d3 = _dist(p2, p3) ** _ALPHA
    third = ((p2[0] - p1[0]) / 3.0, (p2[1] - p1[1]) / 3.0)
    if d2 < _EPSILON:
        return p1, p2

    if d1 < _EPSILON:
        c1 = (p1[0] + third[0], p1[1] + third[1])
    else:
        d1s, d2s = d1 * d1, d2 * d2
        k = 3.0 * d1 * (d1 + d2)
        c1 = tuple((d1s * p2[i] - d2s * p0[i] + (2 * d1s + 3 * d1 * d2 + d2s) * p1[i]) / k for i in (0, 1))
    if d3 < _EPSILON:
        c2 = (p2[0] - third[0], p2[1] - third[1])
    else:
        d3s, d2s = d3 * d3, d2 * d2
        k = 3.0 * d3 * (d3 + d2)
        c2 = tuple((d3s * p1[i] - d2s * p3[i] + (2 * d3s + 3 * d3 * d2 + d2s) * p2[i]) / k for i in (0, 1))
    return c1, c2


def svg_path(points: Sequence[Point], closed: bool = False, smooth: bool = False) -> str:
    """The SVG path data (absolute commands, numbers rounded to 0.1 px) through `points`.

    Straight: `M x y L x y ...`, plus `Z` when `closed`. Smooth: a centripetal Catmull-Rom spline
    through every point as `C` segments; an open curve repeats its end points, a closed one wraps
    around and ends with `Z`. Two points smooth is a straight line. Fewer than two points give "".
    """
    pts = [(float(p[0]), float(p[1])) for p in points]
    n = len(pts)
    if n < 2:
        return ""
    if n == 2:
        closed = False
    if not smooth or n == 2:
        parts = [f"M {_pt(pts[0])}"] + [f"L {_pt(p)}" for p in pts[1:]]
        if closed:
            parts.append("Z")
        return " ".join(parts)

    parts = [f"M {_pt(pts[0])}"]
    segments = n if closed else n - 1
    for i in range(segments):
        if closed:
            p0, p1, p2, p3 = pts[(i - 1) % n], pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
        else:
            p0 = pts[i - 1] if i > 0 else pts[0]
            p1, p2 = pts[i], pts[i + 1]
            p3 = pts[i + 2] if i + 2 < n else pts[n - 1]
        c1, c2 = _segment_controls(p0, p1, p2, p3)
        parts.append(f"C {_pt(c1)} {_pt(c2)} {_pt(p2)}")
    if closed:
        parts.append("Z")
    return " ".join(parts)


def ellipse_svg(cx: float, cy: float, rx: float, ry: float) -> str:
    """The SVG path data of an ellipse (#068 P2): two `A` arcs from its leftmost point, ending with `Z`."""
    left, right = (cx - rx, cy), (cx + rx, cy)
    arc = f"A {_fmt(rx)} {_fmt(ry)} 0 1 0"
    return f"M {_pt(left)} {arc} {_pt(right)} {arc} {_pt(left)} Z"


def arrow_head(
    tip: Point,
    previous: Point,
    width_px: float,
    max_length: Optional[float] = None,
) -> List[List[float]]:
    """A filled triangle with its point at `tip`, pointing away from `previous`: `4 * width + 6`
    long, with a half-width of `2 * width + 3`, scaled down in proportion if `max_length` is
    smaller. Returns [tip, left, right]. If the two points coincide the head points along +x."""
    full_length = 4.0 * width_px + 6.0
    full_half = 2.0 * width_px + 3.0
    length = min(full_length, max(0.0, float(max_length))) if max_length is not None else full_length
    scale = (length / full_length) if full_length > 0.0 else 1.0
    half = full_half * scale
    dx, dy = tip[0] - previous[0], tip[1] - previous[1]
    norm = math.hypot(dx, dy)
    ux, uy = (1.0, 0.0) if norm < _EPSILON else (dx / norm, dy / norm)
    bx, by = tip[0] - ux * length, tip[1] - uy * length
    nx, ny = -uy, ux
    return [[float(tip[0]), float(tip[1])],
            [bx + nx * half, by + ny * half],
            [bx - nx * half, by - ny * half]]


def line_midpoint(points: Sequence[Point]) -> Point:
    """The middle of a line's two ends (the label's anchor)."""
    (x1, y1), (x2, y2) = points[0], points[-1]
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
