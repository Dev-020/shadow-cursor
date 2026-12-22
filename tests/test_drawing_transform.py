"""
Tests for Transform (#081 A4b Decision 2):
3x3 affine and quad-to-quad projective matrix transforms.
"""

import math

import pytest

from src.overlay.drawing.transform import Transform


def test_transform_affine_exact_mappings():
    # 1. Identity
    t_id = Transform.affine(1, 0, 0, 1, 0, 0)
    assert t_id is not None
    assert t_id.is_affine()
    assert t_id.map_point(15.5, 42.25) == (15.5, 42.25)

    # 2. Translation
    t_trans = Transform.affine(1, 0, 0, 1, 50, -30)
    assert t_trans is not None
    assert t_trans.map_point(10, 20) == (60.0, -10.0)

    # 3. Scaling
    t_scale = Transform.affine(2.5, 0, 0, 4.0, 0, 0)
    assert t_scale is not None
    assert t_scale.map_point(10, 20) == (25.0, 80.0)

    # 4. Rotation (90 deg counter-clockwise: cos=0, sin=1)
    # x' = m11*x + m21*y + dx = 0*x - 1*y
    # y' = m12*x + m22*y + dy = 1*x + 0*y
    t_rot = Transform.affine(0, 1, -1, 0, 0, 0)
    assert t_rot is not None
    assert t_rot.map_point(10, 0) == (0.0, 10.0)
    assert t_rot.map_point(0, 10) == (-10.0, 0.0)

    # 5. Shear (x' = x + 0.5*y, y' = y)
    t_shear = Transform.affine(1, 0, 0.5, 1, 0, 0)
    assert t_shear is not None
    assert t_shear.map_point(10, 20) == (20.0, 20.0)


def test_transform_affine_degenerate_returns_none():
    # Zero determinant
    assert Transform.affine(0, 0, 0, 0, 10, 20) is None
    assert Transform.affine(1, 2, 2, 4, 0, 0) is None

    # NaN / infinities
    assert Transform.affine(float("nan"), 0, 0, 1, 0, 0) is None
    assert Transform.affine(1, float("inf"), 0, 1, 0, 0) is None
    assert Transform.affine(1, 0, 0, 1, float("-inf"), 0) is None

    # Wrong types
    assert Transform.affine(None, 0, 0, 1, 0, 0) is None
    assert Transform.affine("bad", 0, 0, 1, 0, 0) is None


def test_transform_quad_to_quad_maps_corners_within_1e9():
    src = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    dst = [(10.0, 20.0), (120.0, 15.0), (110.0, 95.0), (5.0, 105.0)]

    t = Transform.quad_to_quad(src, dst)
    assert t is not None
    assert not t.is_affine()

    for s, d in zip(src, dst):
        mapped = t.map_point(s[0], s[1])
        assert mapped is not None
        assert abs(mapped[0] - d[0]) < 1e-9
        assert abs(mapped[1] - d[1]) < 1e-9


def test_transform_quad_to_quad_keeps_three_collinear_points_collinear():
    src = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    dst = [(15.0, 25.0), (130.0, 10.0), (105.0, 90.0), (0.0, 80.0)]

    t = Transform.quad_to_quad(src, dst)
    assert t is not None

    # Three collinear points in src: (20, 20), (50, 50), (80, 80)
    p1 = t.map_point(20.0, 20.0)
    p2 = t.map_point(50.0, 50.0)
    p3 = t.map_point(80.0, 80.0)
    assert p1 is not None and p2 is not None and p3 is not None

    cross = (p2[0] - p1[0]) * (p3[1] - p1[1]) - (p2[1] - p1[1]) * (p3[0] - p1[0])
    assert abs(cross) < 1e-9


def test_transform_quad_to_quad_degenerate_returns_none():
    valid = [(0, 0), (100, 0), (100, 100), (0, 100)]

    # Collinear corners in src
    collinear_src = [(0, 0), (50, 0), (100, 0), (0, 100)]
    assert Transform.quad_to_quad(collinear_src, valid) is None

    # Collinear corners in dst
    collinear_dst = [(0, 0), (10, 10), (20, 20), (0, 100)]
    assert Transform.quad_to_quad(valid, collinear_dst) is None

    # Repeated corner in src
    repeated_src = [(0, 0), (0, 0), (100, 100), (0, 100)]
    assert Transform.quad_to_quad(repeated_src, valid) is None

    # Repeated corner in dst
    repeated_dst = [(0, 0), (100, 0), (100, 100), (100, 100)]
    assert Transform.quad_to_quad(valid, repeated_dst) is None

    # NaN / infinities
    nan_src = [(0, 0), (float("nan"), 0), (100, 100), (0, 100)]
    assert Transform.quad_to_quad(nan_src, valid) is None
    inf_dst = [(0, 0), (100, 0), (100, float("inf")), (0, 100)]
    assert Transform.quad_to_quad(valid, inf_dst) is None

    # Invalid length or types
    assert Transform.quad_to_quad([(0, 0), (1, 1)], valid) is None
    assert Transform.quad_to_quad(valid, "not-a-list") is None
    assert Transform.quad_to_quad(valid, [None, None, None, None]) is None

    # Fold that makes w <= 0 (e.g. corners 1 and 2 twisted/crossed)
    folded_dst = [(0, 0), (100, 100), (100, 0), (0, 100)]
    assert Transform.quad_to_quad(valid, folded_dst) is None


def test_transform_map_point_near_zero_w_returns_none():
    # Construct a transform where w = 0 at (10, 0)
    # w = m13*x + m23*y + m33 = -0.1 * x + 0*y + 1 = 0 at x=10
    t = Transform(1, 0, -0.1, 0, 1, 0, 0, 0, 1.0)
    assert t.map_point(10.0, 0.0) is None
    # Finite point away from singularity works
    assert t.map_point(0.0, 0.0) == (0.0, 0.0)


def test_transform_quad_to_quad_matches_qt_transform():
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QPolygonF, QTransform

    quad_pairs = [
        (
            [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)],
            [(10.0, 20.0), (120.0, 15.0), (110.0, 95.0), (5.0, 105.0)],
        ),
        (
            [(50.0, 50.0), (250.0, 60.0), (220.0, 180.0), (30.0, 170.0)],
            [(80.0, 40.0), (300.0, 20.0), (280.0, 210.0), (70.0, 230.0)],
        ),
        (
            [(0.0, 0.0), (400.0, 0.0), (400.0, 300.0), (0.0, 300.0)],
            [(40.0, 50.0), (380.0, 70.0), (350.0, 270.0), (60.0, 250.0)],
        ),
    ]

    for src, dst in quad_pairs:
        t = Transform.quad_to_quad(src, dst)
        assert t is not None

        poly_src = QPolygonF([QPointF(x, y) for x, y in src])
        poly_dst = QPolygonF([QPointF(x, y) for x, y in dst])
        qt_t = QTransform()
        ok = QTransform.quadToQuad(poly_src, poly_dst, qt_t)
        assert ok is True

        qt_matrix = (
            qt_t.m11(), qt_t.m12(), qt_t.m13(),
            qt_t.m21(), qt_t.m22(), qt_t.m23(),
            qt_t.dx(), qt_t.dy(), qt_t.m33(),
        )

        for calc_val, qt_val in zip(t.matrix, qt_matrix):
            assert abs(calc_val - qt_val) < 1e-6

        # Check sample mapped points
        for test_pt in [(25.0, 25.0), (50.0, 75.0), (10.0, 90.0)]:
            calc_p = t.map_point(test_pt[0], test_pt[1])
            qt_p = qt_t.map(QPointF(test_pt[0], test_pt[1]))
            assert calc_p is not None
            assert abs(calc_p[0] - qt_p.x()) < 1e-6
            assert abs(calc_p[1] - qt_p.y()) < 1e-6


@pytest.mark.parametrize("bad", [10**400, "1", True, None])
def test_transform_rejects_huge_int_str_and_bool_without_raising(bad):
    good = [(0, 0), (100, 0), (100, 100), (0, 100)]
    assert Transform.affine(bad, 0, 0, 1, 0, 0) is None
    assert Transform.affine(1, 0, 0, 1, 0, bad) is None
    assert Transform.quad_to_quad([(bad, 0)] + good[1:], good) is None
    assert Transform.quad_to_quad(good, good[:3] + [(0, bad)]) is None
    assert Transform.affine(1, 0, 0, 1, 0, 0).map_point(bad, 0) is None
    assert Transform.affine(1, 0, 0, 1, 0, 0).map_point(0, bad) is None


def test_transform_map_point_behind_the_vanishing_line_returns_none():
    # w = 1 - 0.1 * x: zero at x = 10, negative beyond it (the mirrored side).
    t = Transform(1, 0, -0.1, 0, 1, 0, 0, 0, 1.0)
    assert t.map_point(5.0, 0.0) is not None
    assert t.map_point(20.0, 0.0) is None
    # An affine transform has w = 1 everywhere.
    assert Transform.affine(1, 0, 0, 1, 5, 5).map_point(-1e6, 1e6) == (-1e6 + 5, 1e6 + 5)
