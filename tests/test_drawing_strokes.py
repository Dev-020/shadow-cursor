"""
Stroke geometry (#068 P1): `svg_path`, `arrow_head` and `line_midpoint` on fixed inputs. Qt-free.
"""

import math
import re

import pytest

from src.overlay.drawing.strokes import WIDTHS, arrow_head, line_midpoint, svg_path

TOKEN = re.compile(r"[MLCZ]|-?\d+(?:\.\d+)?")


def parse(path):
    """The commands of an SVG path as (letter, [numbers]) pairs."""
    commands = []
    for token in TOKEN.findall(path):
        if token in "MLCZ":
            commands.append((token, []))
        else:
            commands[-1][1].append(float(token))
    return commands


def test_widths_are_two_three_and_five_pixels():
    assert WIDTHS == {"thin": 2, "normal": 3, "thick": 5}


def test_straight_open_and_closed_exact_strings():
    pts = [(0, 0), (10, 0), (10.04, 20.26)]
    assert svg_path(pts) == "M 0 0 L 10 0 L 10 20.3"
    assert svg_path(pts, closed=True) == "M 0 0 L 10 0 L 10 20.3 Z"
    assert svg_path([(1.5, 2.26), (3, 4)]) == "M 1.5 2.3 L 3 4"


def test_two_points_never_close_and_fewer_than_two_give_nothing():
    assert svg_path([(0, 0), (5, 5)], closed=True) == "M 0 0 L 5 5"
    assert svg_path([(0, 0)]) == ""
    assert svg_path([]) == ""


def test_negative_zero_is_written_as_zero():
    assert svg_path([(-0.01, 0), (5, -0.04)]) == "M 0 0 L 5 0"


@pytest.mark.parametrize("closed", [False, True])
def test_smooth_passes_through_every_input_point(closed):
    pts = [(0, 0), (100, 50), (200, 0), (300, 80), (150, 160)]
    commands = parse(svg_path(pts, closed=closed, smooth=True))
    assert commands[0] == ("M", [0.0, 0.0])
    curves = [c for c in commands if c[0] == "C"]
    assert len(curves) == (len(pts) if closed else len(pts) - 1)
    assert all(len(c[1]) == 6 for c in curves)
    ends = [(c[1][4], c[1][5]) for c in curves]
    assert ends[:len(pts) - 1] == [(float(x), float(y)) for x, y in pts[1:]]
    if closed:
        assert ends[-1] == (0.0, 0.0)
        assert commands[-1][0] == "Z"
    else:
        assert commands[-1][0] == "C"


def test_smooth_two_points_is_a_straight_line():
    assert svg_path([(0, 0), (40, 30)], smooth=True) == "M 0 0 L 40 30"


def test_smooth_handles_coincident_neighbours_without_dividing_by_zero():
    pts = [(0, 0), (0, 0), (50, 0), (50, 0), (100, 40)]
    path = svg_path(pts, smooth=True)
    assert "nan" not in path.lower() and "inf" not in path.lower()
    assert all(math.isfinite(n) for _, nums in parse(path) for n in nums)
    assert svg_path([(5, 5)] * 3, smooth=True).count("C") == 2


def test_smooth_collinear_points_stay_on_the_line():
    commands = parse(svg_path([(0, 0), (10, 0), (30, 0), (60, 0)], smooth=True))
    for letter, nums in commands:
        if letter == "C":
            assert nums[1] == nums[3] == nums[5] == 0.0


@pytest.mark.parametrize("name,width", sorted(WIDTHS.items()))
def test_arrow_head_points_away_from_previous_at_the_width_size(name, width):
    tip, left, right = arrow_head((100, 50), (0, 50), width)
    assert tip == [100.0, 50.0]
    length, half = 4 * width + 6, 2 * width + 3
    assert left[0] == pytest.approx(100 - length) and right[0] == pytest.approx(100 - length)
    assert sorted([left[1], right[1]]) == pytest.approx([50 - half, 50 + half])


def test_arrow_head_follows_the_direction_for_any_angle():
    tip, a, b = arrow_head((0, 0), (30, 40), 3)
    base = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    assert math.hypot(*base) == pytest.approx(18)
    assert base[0] / 18 == pytest.approx(0.6) and base[1] / 18 == pytest.approx(0.8)
    assert math.hypot(a[0] - b[0], a[1] - b[1]) == pytest.approx(2 * 9)


def test_arrow_head_on_coincident_points_points_along_x():
    tip, a, b = arrow_head((10, 10), (10, 10), 3)
    assert a[0] == pytest.approx(b[0]) and a[0] < 10


def test_arrow_head_caps_length_and_scales_half_width():
    tip, left, right = arrow_head((30, 50), (0, 50), 5, max_length=15.0)
    assert tip == [30.0, 50.0]
    assert left[0] == pytest.approx(15.0) and right[0] == pytest.approx(15.0)
    expected_half = 13.0 * (15.0 / 26.0)
    assert sorted([left[1], right[1]]) == pytest.approx([50.0 - expected_half, 50.0 + expected_half])
    # A cap larger than the full length leaves the head unchanged.
    assert arrow_head((30, 50), (0, 50), 5, max_length=100.0) == arrow_head((30, 50), (0, 50), 5)


def test_line_midpoint():
    assert line_midpoint([(0, 0), (10, 20)]) == (5.0, 10.0)


def test_ellipse_svg_is_two_arcs_from_the_leftmost_point_and_closes():
    from src.overlay.drawing.strokes import ellipse_svg
    assert ellipse_svg(100, 50, 80, 40) == "M 20 50 A 80 40 0 1 0 180 50 A 80 40 0 1 0 20 50 Z"
    assert ellipse_svg(10.25, 5, 4, 4) == "M 6.2 5 A 4 4 0 1 0 14.2 5 A 4 4 0 1 0 6.2 5 Z"
