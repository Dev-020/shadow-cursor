"""
Transform (#081 A4b Decision 2):
3x3 projective and affine matrix transforms following QTransform's convention.
Pure Python, Qt-free.
"""

from dataclasses import dataclass
import math
from typing import Any, List, Optional, Sequence, Tuple


def _is_finite_number(val: Any) -> bool:
    """Same rules as commands._number: int or float only (no bool, no str)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    try:
        return math.isfinite(float(val))
    except (OverflowError, TypeError, ValueError):
        return False


def _det_3x3(m: Tuple[float, ...]) -> float:
    a, b, c, d, e, f, g, h, k = m
    return a * (e * k - f * h) - b * (d * k - f * g) + c * (d * h - e * g)


def _invert_3x3(m: Tuple[float, ...]) -> Optional[Tuple[float, ...]]:
    a, b, c, d, e, f, g, h, k = m
    A = e * k - f * h
    B = -(d * k - f * g)
    C = d * h - e * g
    det = a * A + b * B + c * C
    if not math.isfinite(det) or abs(det) < 1e-12:
        return None
    inv_det = 1.0 / det
    D = -(b * k - c * h)
    E = a * k - c * g
    F = -(a * h - b * g)
    G = b * f - c * e
    H = -(a * f - c * d)
    K = a * e - b * d
    res = (
        A * inv_det, D * inv_det, G * inv_det,
        B * inv_det, E * inv_det, H * inv_det,
        C * inv_det, F * inv_det, K * inv_det,
    )
    if not all(math.isfinite(x) for x in res):
        return None
    return res


def _mul_3x3(m1: Tuple[float, ...], m2: Tuple[float, ...]) -> Tuple[float, ...]:
    a1, b1, c1, d1, e1, f1, g1, h1, k1 = m1
    a2, b2, c2, d2, e2, f2, g2, h2, k2 = m2
    return (
        a1 * a2 + b1 * d2 + c1 * g2,  a1 * b2 + b1 * e2 + c1 * h2,  a1 * c2 + b1 * f2 + c1 * k2,
        d1 * a2 + e1 * d2 + f1 * g2,  d1 * b2 + e1 * e2 + f1 * h2,  d1 * c2 + e1 * f2 + f1 * k2,
        g1 * a2 + h1 * d2 + k1 * g2,  g1 * b2 + h1 * e2 + k1 * h2,  g1 * c2 + h1 * f2 + k1 * k2,
    )


def _check_three_collinear(pts: Sequence[Tuple[float, float]]) -> bool:
    """Returns True if any 3 of the 4 points are collinear (or repeated)."""
    triplets = ((0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3))
    for i, j, k in triplets:
        p0 = pts[i]
        p1 = pts[j]
        p2 = pts[k]
        cross = (p1[0] - p0[0]) * (p2[1] - p0[1]) - (p1[1] - p0[1]) * (p2[0] - p0[0])
        if abs(cross) < 1e-9:
            return True
    return False


def _square_to_quad(pts: Sequence[Tuple[float, float]]) -> Optional[Tuple[float, ...]]:
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = pts
    dx1 = x1 - x2
    dx2 = x3 - x2
    sx = x0 - x1 + x2 - x3
    dy1 = y1 - y2
    dy2 = y3 - y2
    sy = y0 - y1 + y2 - y3

    if abs(sx) < 1e-12 and abs(sy) < 1e-12:
        return (
            x1 - x0, y1 - y0, 0.0,
            x3 - x0, y3 - y0, 0.0,
            x0, y0, 1.0,
        )
    det = dx1 * dy2 - dy1 * dx2
    if not math.isfinite(det) or abs(det) < 1e-12:
        return None
    m13 = (sx * dy2 - sy * dx2) / det
    m23 = (dx1 * sy - dy1 * sx) / det
    m11 = x1 - x0 + m13 * x1
    m12 = y1 - y0 + m13 * y1
    m21 = x3 - x0 + m23 * x3
    m22 = y3 - y0 + m23 * y3
    res = (m11, m12, m13, m21, m22, m23, x0, y0, 1.0)
    if not all(math.isfinite(x) for x in res):
        return None
    return res


@dataclass(frozen=True)
class Transform:
    """
    3x3 matrix in QTransform row-vector convention:
      x' = (m11*x + m21*y + m31) / w
      y' = (m12*x + m22*y + m32) / w
      w  =  m13*x + m23*y + m33
    """
    m11: float
    m12: float
    m13: float
    m21: float
    m22: float
    m23: float
    m31: float
    m32: float
    m33: float

    @property
    def matrix(self) -> Tuple[float, ...]:
        return (self.m11, self.m12, self.m13, self.m21, self.m22, self.m23, self.m31, self.m32, self.m33)

    @classmethod
    def affine(cls, m11: Any, m12: Any, m21: Any, m22: Any, dx: Any, dy: Any) -> Optional["Transform"]:
        for val in (m11, m12, m21, m22, dx, dy):
            if not _is_finite_number(val):
                return None
        f_m11, f_m12 = float(m11), float(m12)
        f_m21, f_m22 = float(m21), float(m22)
        f_dx, f_dy = float(dx), float(dy)
        det = f_m11 * f_m22 - f_m12 * f_m21
        if not math.isfinite(det) or abs(det) < 1e-12:
            return None
        return cls(f_m11, f_m12, 0.0, f_m21, f_m22, 0.0, f_dx, f_dy, 1.0)

    @classmethod
    def quad_to_quad(
        cls,
        src: Sequence[Any],
        dst: Sequence[Any],
    ) -> Optional["Transform"]:
        if not (isinstance(src, (list, tuple)) and isinstance(dst, (list, tuple))):
            return None
        if len(src) != 4 or len(dst) != 4:
            return None

        clean_src: List[Tuple[float, float]] = []
        for pt in src:
            if not (isinstance(pt, (list, tuple)) and len(pt) == 2):
                return None
            if not (_is_finite_number(pt[0]) and _is_finite_number(pt[1])):
                return None
            clean_src.append((float(pt[0]), float(pt[1])))

        clean_dst: List[Tuple[float, float]] = []
        for pt in dst:
            if not (isinstance(pt, (list, tuple)) and len(pt) == 2):
                return None
            if not (_is_finite_number(pt[0]) and _is_finite_number(pt[1])):
                return None
            clean_dst.append((float(pt[0]), float(pt[1])))

        # Check for collinear corners (or repeated corners) in src or dst
        if _check_three_collinear(clean_src) or _check_three_collinear(clean_dst):
            return None

        s2q_src = _square_to_quad(clean_src)
        if s2q_src is None:
            return None
        q2s_src = _invert_3x3(s2q_src)
        if q2s_src is None:
            return None
        s2q_dst = _square_to_quad(clean_dst)
        if s2q_dst is None:
            return None

        m = _mul_3x3(q2s_src, s2q_dst)
        m33 = m[8]
        if not math.isfinite(m33) or abs(m33) < 1e-12:
            return None

        # Check determinant
        det = _det_3x3(m)
        if not math.isfinite(det) or abs(det) < 1e-12:
            return None

        # Check w > 0 at all 4 corners of src
        m13, m23 = m[2], m[5]
        for sx, sy in clean_src:
            w = m13 * sx + m23 * sy + m33
            if not math.isfinite(w) or w <= 1e-9:
                return None

        return cls(*m)

    def map_point(self, x: Any, y: Any) -> Optional[Tuple[float, float]]:
        if not (_is_finite_number(x) and _is_finite_number(y)):
            return None
        fx, fy = float(x), float(y)
        w = self.m13 * fx + self.m23 * fy + self.m33
        if not math.isfinite(w) or w <= 1e-9:
            return None
        x_prime = (self.m11 * fx + self.m21 * fy + self.m31) / w
        y_prime = (self.m12 * fx + self.m22 * fy + self.m32) / w
        if not (math.isfinite(x_prime) and math.isfinite(y_prime)):
            return None
        return (x_prime, y_prime)

    def is_affine(self) -> bool:
        return abs(self.m13) < 1e-9 and abs(self.m23) < 1e-9 and abs(self.m33 - 1.0) < 1e-9

    def det(self) -> float:
        return _det_3x3(self.matrix)
