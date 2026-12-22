"""
Tests for middle-man figures: spec validation, AST expression evaluator,
and out-of-process renderer (#063 MM12, Step 1).
"""

import ast
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

import numpy as np
from PIL import Image
import pytest

from src.config import MIDDLEMAN_CONFIG, MiddlemanConfig
import src.middleman.figures as figures_module
from src.middleman.figures import (
    MAX_ANNOTATIONS,
    MAX_AST_DEPTH,
    MAX_AST_NODES,
    MAX_BAR_CATEGORIES,
    MAX_BAR_GROUPS,
    MAX_EXPR_CHARS,
    MAX_FUNCTIONS,
    MAX_MARKED_POINTS,
    MAX_POINTS_PER_SERIES,
    MAX_SERIES,
    MAX_SHADE,
    MAX_SPEC_CHARS,
    MAX_TEXT_CHARS,
    MAX_TOTAL_DOLLARS,
    MAX_TOTAL_POINTS,
    Compiled,
    FigureRefusal,
    check_spec,
    compile_expression,
    draw_figure,
)

# Each real draw starts a matplotlib process (about 1 s alone). Under a full parallel run, six workers
# start them at once and the first import can pass 10 s, so the limit is generous: these tests check the
# result, not the speed (the overrun itself is tested with its own tiny timeout below).
DRAW_TIMEOUT = 60.0


# ---------------------------------------------------------------------------
# Module Isolation & Qt-free / Matplotlib-free checks
# ---------------------------------------------------------------------------

def test_figures_has_no_qt_imports():
    """src/middleman/figures.py must stay 100% Qt-free so it can run off-thread and headless."""
    source = Path(figures_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "PyQt6" not in imported
    assert "PyQt5" not in imported
    assert "PySide6" not in imported


def test_figure_render_has_no_qt_imports():
    """src/middleman/figure_render.py must stay 100% Qt-free."""
    render_path = Path(__file__).resolve().parent.parent / "src" / "middleman" / "figure_render.py"
    source = render_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "PyQt6" not in imported
    assert "PyQt5" not in imported
    assert "PySide6" not in imported


@pytest.mark.medium
def test_figures_module_does_not_import_matplotlib():
    """matplotlib must be imported ONLY in src/middleman/figure_render.py, never in figures.py."""
    source = Path(figures_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("matplotlib")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("matplotlib")

    # Also verify that importing figures in a fresh process does not load matplotlib
    cmd = [
        sys.executable,
        "-c",
        "import sys, src.middleman.figures; sys.exit(0 if 'matplotlib' not in sys.modules else 1)",
    ]
    res = subprocess.run(cmd, capture_output=True)
    assert res.returncode == 0, "importing figures imported matplotlib into sys.modules"


def test_figure_cache_dir_config():
    """MiddlemanConfig includes figure_cache_dir under cache / app data."""
    cfg = MiddlemanConfig()
    assert hasattr(cfg, "figure_cache_dir")
    assert "matplotlib" in cfg.figure_cache_dir.lower() or "cache" in cfg.figure_cache_dir.lower()


# ---------------------------------------------------------------------------
# The Evaluator (Decision 2)
# ---------------------------------------------------------------------------

def test_evaluator_arithmetic_and_constants():
    """Evaluates arithmetic operators: +, -, *, /, **, %, unary +, unary -."""
    xs = np.array([1.0, 2.0, 3.0, 4.0])
    assert np.allclose(compile_expression("x + 2").evaluate(xs), xs + 2.0)
    assert np.allclose(compile_expression("x - 1.5").evaluate(xs), xs - 1.5)
    assert np.allclose(compile_expression("3 * x").evaluate(xs), 3.0 * xs)
    assert np.allclose(compile_expression("x / 2").evaluate(xs), xs / 2.0)
    assert np.allclose(compile_expression("x ** 2").evaluate(xs), xs ** 2.0)
    assert np.allclose(compile_expression("x % 2").evaluate(xs), xs % 2.0)
    assert np.allclose(compile_expression("+x").evaluate(xs), +xs)
    assert np.allclose(compile_expression("-x").evaluate(xs), -xs)


def test_evaluator_caret_as_power():
    """^ is read as a power operator."""
    xs = np.array([2.0, 3.0, 4.0])
    compiled = compile_expression("x ^ 3")
    assert np.allclose(compiled.evaluate(xs), xs ** 3.0)
    assert np.allclose(compile_expression("2 ^ x").evaluate(xs), 2.0 ** xs)
    assert np.allclose(compile_expression("(x + 1) ^ 2").evaluate(xs), (xs + 1.0) ** 2.0)


@pytest.mark.parametrize("text, expected", [
    ("x^2+1", 10.0),
    ("2*x^2", 18.0),
    ("-x^2", -9.0),
    ("2^3^2", 512.0),
    ("x^2 - 4*x", -3.0),
    ("x^-1", 1.0 / 3.0),
    ("(x+1)^2", 16.0),
    ("e^x", math.e ** 3.0),
])
def test_evaluator_caret_has_power_precedence(text, expected):
    """^ is a power with a power's precedence and right associativity, evaluated at x = 3."""
    got = compile_expression(text).evaluate(np.array([3.0]))
    assert np.allclose(got, expected)


def test_evaluator_caret_keeps_text_as_written():
    assert compile_expression("x^2+1").text == "x^2+1"


def test_evaluator_double_caret_is_refused():
    with pytest.raises(FigureRefusal):
        compile_expression("x^^2")


def test_evaluator_caret_and_double_star_agree():
    xs = np.array([-2.0, 0.5, 3.0, 4.0])
    assert np.allclose(
        compile_expression("x ^ 3").evaluate(xs), compile_expression("x**3").evaluate(xs)
    )


def test_evaluator_xor_node_is_not_allowed():
    """No BitXor node can be built: the allow-list no longer admits it."""
    tree = ast.parse("x ^ 2", mode="eval")
    with pytest.raises(FigureRefusal):
        figures_module._validate_ast_nodes(tree)


def test_evaluator_length_cap_applies_to_text_as_written():
    """A 300-character expression with ^ is accepted: the cap is on what the agent wrote."""
    text = "x" + " " * 149 + "^" + " " * 148 + "2"
    assert len(text) == MAX_EXPR_CHARS
    compiled = compile_expression(text)
    assert compiled.text == text
    assert np.allclose(compiled.evaluate(np.array([3.0])), 9.0)


def test_evaluator_constants_pi_e_tau():
    """Named constants pi, e, tau match numpy values."""
    xs = np.array([0.0, 1.0])
    assert np.allclose(compile_expression("pi").evaluate(xs), np.pi)
    assert np.allclose(compile_expression("e").evaluate(xs), np.e)
    assert np.allclose(compile_expression("tau").evaluate(xs), 2.0 * np.pi)
    assert np.allclose(compile_expression("x * pi").evaluate(xs), xs * np.pi)


def test_evaluator_all_allowed_math_functions():
    """Tests all 18 one-arg and 4 two-arg functions against numpy."""
    xs = np.array([0.2, 0.5, 0.8])

    one_arg_tests = {
        "sin(x)": np.sin(xs),
        "cos(x)": np.cos(xs),
        "tan(x)": np.tan(xs),
        "asin(x)": np.arcsin(xs),
        "acos(x)": np.arccos(xs),
        "atan(x)": np.arctan(xs),
        "sinh(x)": np.sinh(xs),
        "cosh(x)": np.cosh(xs),
        "tanh(x)": np.tanh(xs),
        "exp(x)": np.exp(xs),
        "log(x)": np.log(xs),
        "log10(x)": np.log10(xs),
        "log2(x)": np.log2(xs),
        "sqrt(x)": np.sqrt(xs),
        "abs(-x)": np.abs(-xs),
        "floor(x * 10)": np.floor(xs * 10),
        "ceil(x * 10)": np.ceil(xs * 10),
        "sign(x - 0.5)": np.sign(xs - 0.5),
    }
    for expr, expected in one_arg_tests.items():
        res = compile_expression(expr).evaluate(xs)
        assert np.allclose(res, expected), f"Mismatch for {expr}"

    two_arg_tests = {
        "atan2(x, 1)": np.arctan2(xs, 1.0),
        "hypot(x, 2)": np.hypot(xs, 2.0),
        "min(x, 0.5)": np.minimum(xs, 0.5),
        "max(x, 0.5)": np.maximum(xs, 0.5),
    }
    for expr, expected in two_arg_tests.items():
        res = compile_expression(expr).evaluate(xs)
        assert np.allclose(res, expected), f"Mismatch for {expr}"


def test_evaluator_refuses_disallowed_constructs():
    """Refuses unauthorized calls, attributes, types, keywords, variables, and statements."""
    disallowed_expressions = [
        "__import__('os')",
        "x.__class__",
        "().__class__.__bases__[0]",
        "open('f')",
        "eval('1')",
        "exec('x = 1')",
        "lambda x: x",
        "[x for x in y]",
        "x if x else 1",
        "'a'",
        'b"a"',
        "1j",
        "True",
        "False",
        "None",
        "sin(x=1)",
        "sin(*a)",
        "sin()",
        "atan2(x)",
        "math.sin(x)",
        "numpy.sin(x)",
        "y",
        "x // 2",
        "x & 1",
        "x | 2",
        "~x",
        "x == 1",
        "x < 2",
    ]
    for expr in disallowed_expressions:
        with pytest.raises(FigureRefusal) as exc_info:
            compile_expression(expr)
        assert exc_info.value.field == "expr"
        assert "only arithmetic" in exc_info.value.reason or "syntax error" in exc_info.value.reason


def test_evaluator_size_limits():
    """Enforces max 300 chars, max 200 AST nodes, max depth 40."""
    # 301-character text
    long_expr = "x + " + "1 + " * 74 + "1"  # len > 300
    assert len(long_expr) > 300
    with pytest.raises(FigureRefusal) as exc_info:
        compile_expression(long_expr)
    assert exc_info.value.field == "expr"
    assert "300 characters" in exc_info.value.reason

    # > 200 nodes (within 300 chars)
    # Each "1+" is 2 nodes (Constant + Add). 70 additions = ~210 nodes
    many_nodes = " + ".join(["1"] * 70)
    assert len(many_nodes) <= 300
    tree = ast.parse(many_nodes, mode="eval")
    assert sum(1 for _ in ast.walk(tree)) > 200
    with pytest.raises(FigureRefusal) as exc_info:
        compile_expression(many_nodes)
    assert exc_info.value.field == "expr"
    assert "200 AST nodes" in exc_info.value.reason

    # Depth > 40
    deep_expr = "(-" * 41 + "x" + ")" * 41
    with pytest.raises(FigureRefusal) as exc_info:
        compile_expression(deep_expr)
    assert exc_info.value.field == "expr"
    assert "depth of 40" in exc_info.value.reason


def test_evaluator_edge_cases_gaps_not_errors():
    """9**9**9, exp(1000), 1/x at 0 and log(-1) finish at once with NaN (gaps), not errors."""
    xs = np.array([0.0])

    # 1/x at 0
    res_div0 = compile_expression("1 / x").evaluate(xs)
    assert np.isnan(res_div0[0])

    # log(-1)
    res_log = compile_expression("log(-1)").evaluate(xs)
    assert np.isnan(res_log[0])

    # exp(1000)
    res_exp = compile_expression("exp(1000)").evaluate(xs)
    assert np.isnan(res_exp[0])

    # 9**9**9
    res_pow = compile_expression("9 ** 9 ** 9").evaluate(xs)
    assert np.isnan(res_pow[0])


# ---------------------------------------------------------------------------
# Spec Validation (Decision 1 & 3)
# ---------------------------------------------------------------------------

def test_check_spec_unknown_top_level_field():
    """Unknown top-level fields are refused naming the field."""
    spec = {
        "x": {"min": -1, "max": 1},
        "functions": [{"expr": "x"}],
        "bogus_field": 123,
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "bogus_field"
    assert "unknown field 'bogus_field'" in exc_info.value.reason


def test_check_spec_x_axis_validation():
    """Validates min < max, finite, within 1e12, and log > 0."""
    # Missing x when not bars
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec({"functions": [{"expr": "x"}]})
    assert exc_info.value.field == "x"
    assert "'x' is required" in exc_info.value.reason

    # min >= max
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec({"x": {"min": 5, "max": 2}, "functions": [{"expr": "x"}]})
    assert exc_info.value.field == "x"
    assert "min must be less than max" in exc_info.value.reason

    # |value| > 1e12
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec({"x": {"min": 0, "max": 2e12}, "functions": [{"expr": "x"}]})
    assert exc_info.value.field == "x"
    assert "1e+12" in exc_info.value.reason or "1e12" in exc_info.value.reason

    # log with min <= 0
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec({"x": {"min": 0, "max": 10, "log": True}, "functions": [{"expr": "x"}]})
    assert exc_info.value.field == "x"
    assert "log scale requires min > 0" in exc_info.value.reason

    # unknown field in x
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec({"x": {"min": 1, "max": 10, "extra": 1}, "functions": [{"expr": "x"}]})
    assert exc_info.value.field == "x"
    assert "unknown field 'extra'" in exc_info.value.reason


def test_check_spec_y_axis_validation():
    """Validates y axis limits and log scale."""
    spec = {
        "x": {"min": 1, "max": 10},
        "y": {"min": 5, "max": 2},
        "functions": [{"expr": "x"}],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "y"
    assert "min must be less than max" in exc_info.value.reason

    spec["y"] = {"min": -1, "max": 10, "log": True}
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "y"
    assert "log scale requires min > 0" in exc_info.value.reason


def test_check_spec_bars_and_mutual_exclusion():
    """Bars allow no functions, series, or shade; categories and groups capped."""
    # Bars with functions is refused naming bars
    spec = {
        "bars": {
            "categories": ["A", "B"],
            "groups": [{"values": [1, 2]}],
        },
        "functions": [{"expr": "x"}],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "bars"
    assert "cannot have functions" in exc_info.value.reason

    # Bars values length mismatch
    spec_mismatch = {
        "bars": {
            "categories": ["A", "B", "C"],
            "groups": [{"values": [1, 2]}],
        }
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_mismatch)
    assert exc_info.value.field == "bars"
    assert "values length must match categories length" in exc_info.value.reason

    # More than 40 categories
    spec_too_many_cats = {
        "bars": {
            "categories": [f"C{i}" for i in range(41)],
            "groups": [{"values": [1] * 41}],
        }
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_too_many_cats)
    assert exc_info.value.field == "bars"
    assert "40 categories" in exc_info.value.reason


def test_check_spec_text_and_mathtext_rules():
    """Enforces single line, <= 160 chars, max 40 $ in all, and allowed mathtext backslashes."""
    # Multiline
    spec = {
        "x": {"min": 0, "max": 1},
        "functions": [{"expr": "x"}],
        "title": "Line 1\nLine 2",
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "title"
    assert "single line" in exc_info.value.reason

    # > 160 chars
    spec["title"] = "A" * 161
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "title"
    assert "160 characters" in exc_info.value.reason

    # Unmatched $
    spec["title"] = "Title with $unclosed math"
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "title"
    assert "unmatched '$'" in exc_info.value.reason

    # Disallowed backslash command
    spec["title"] = r"Title with $\disallowedcmd{x}$"
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "title"
    assert "disallowed mathtext command '\\disallowedcmd'" in exc_info.value.reason

    # Allowed backslash command works
    spec["title"] = r"Title with $\frac{\sin x}{x}$ and $\alpha \le \beta$"
    checked = check_spec(spec)
    assert checked.title == spec["title"]

    # More than 40 $ in all
    # 8 functions each with "$x$ $y$ $z$" = 6 dollars * 8 = 48 dollars
    spec_many_dollars = {
        "x": {"min": 0, "max": 1},
        "functions": [
            {"expr": "x", "label": "$a$ $b$ $c$"} for _ in range(8)
        ],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_many_dollars)
    assert "40 '$'" in exc_info.value.reason


def test_check_spec_functions_and_series_caps():
    """Enforces caps on functions (8), series (8), points per series (2000), total points (10000)."""
    # > 8 functions
    spec_fns = {
        "x": {"min": 0, "max": 1},
        "functions": [{"expr": "x"} for _ in range(9)],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_fns)
    assert exc_info.value.field == "functions"
    assert "8 functions" in exc_info.value.reason

    # > 8 series
    spec_ser = {
        "x": {"min": 0, "max": 1},
        "series": [{"points": [[0, 0]]} for _ in range(9)],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_ser)
    assert exc_info.value.field == "series"
    assert "8 series" in exc_info.value.reason

    # > 2000 points per series
    spec_pts = {
        "x": {"min": 0, "max": 1},
        "series": [{"points": [[float(i), float(i)] for i in range(2001)]}],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_pts)
    assert exc_info.value.field == "series"
    assert "2000 points" in exc_info.value.reason


def test_check_spec_empty_figure_refused():
    """A figure with no functions, series, bars, shade, points, or annotations is refused."""
    spec = {"x": {"min": 0, "max": 1}}
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "spec"


def test_check_spec_empty_series_points_refused():
    """A series with empty points list is refused (#063 MM12-REV-01)."""
    spec = {
        "x": {"min": 0, "max": 10},
        "series": [{"points": []}],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec)
    assert exc_info.value.field == "series"
    assert "empty" in exc_info.value.reason


def test_check_spec_log_scale_nonpositive_bounds_refused():
    """Non-positive bounds on log scale for functions and shade are refused (#063 MM12-REV-02)."""
    # 1. Function with from <= 0 on log scale
    spec_fn = {
        "x": {"min": 1, "max": 10, "log": True},
        "functions": [{"expr": "x", "from": 0, "to": 5}],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_fn)
    assert exc_info.value.field == "functions"
    assert "log scale requires" in exc_info.value.reason

    # 2. Function with to <= 0 on log scale
    spec_fn2 = {
        "x": {"min": 1, "max": 10, "log": True},
        "functions": [{"expr": "x", "from": -5, "to": -1}],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_fn2)
    assert exc_info.value.field == "functions"

    # 3. Shade with from <= 0 on log scale
    spec_sh = {
        "x": {"min": 1, "max": 10, "log": True},
        "shade": [{"under": "x", "from": 0, "to": 5}],
    }
    with pytest.raises(FigureRefusal) as exc_info:
        check_spec(spec_sh)
    assert exc_info.value.field == "shade"
    assert "log scale requires" in exc_info.value.reason

    # Positive bounds on log scale succeed
    spec_valid = {
        "x": {"min": 1, "max": 10, "log": True},
        "functions": [{"expr": "x", "from": 1, "to": 5}],
        "shade": [{"under": "x", "from": 1, "to": 5}],
    }
    checked = check_spec(spec_valid)
    assert checked.x is not None
    assert checked.x.log is True


# ---------------------------------------------------------------------------
# Out-of-Process Drawing Execution (Decision 4 & 5)
# ---------------------------------------------------------------------------

@pytest.mark.medium
def test_draw_figure_function_produces_png_and_thumbnail(tmp_path):
    """Draws a function curve and validates 1200x750 image and 320 px wide thumbnail."""
    png = str(tmp_path / "plot.png")
    thumb = str(tmp_path / "plot.thumb.png")
    spec = {
        "title": "Sine Wave",
        "x": {"min": -3.14, "max": 3.14, "label": "x"},
        "y": {"min": -1.5, "max": 1.5, "label": "sin(x)"},
        "functions": [
            {"expr": "sin(x)", "label": r"$\sin(x)$", "style": "solid"}
        ],
    }

    res = draw_figure(spec, png, thumb, timeout=DRAW_TIMEOUT)
    assert res["ok"] is True
    assert os.path.isfile(png)
    assert os.path.isfile(thumb)

    # Validate full image dimensions: 1200 x 750
    with Image.open(png) as im:
        assert im.size == (1200, 750)

    # Validate thumbnail dimensions: 320 x 200
    with Image.open(thumb) as im_thumb:
        assert im_thumb.size == (320, 200)


@pytest.mark.medium
def test_draw_figure_works_from_any_working_folder(tmp_path, monkeypatch):
    """The drawing process starts from the repository root, not the app's current folder."""
    out = tmp_path / "out"
    out.mkdir()
    png = str(out / "plot.png")
    thumb = str(out / "plot.thumb.png")
    spec = {
        "x": {"min": -2, "max": 2},
        "y": {"min": -1, "max": 5},
        "functions": [{"expr": "x^2+1"}],
    }
    monkeypatch.chdir(tmp_path)

    res = draw_figure(spec, png, thumb, timeout=DRAW_TIMEOUT)
    assert res["ok"] is True
    assert os.path.isfile(png)
    assert os.path.isfile(thumb)


@pytest.mark.medium
def test_draw_figure_series_scatter_and_line(tmp_path):
    """Draws line and scatter series and validates output."""
    png = str(tmp_path / "series.png")
    thumb = str(tmp_path / "series.thumb.png")
    spec = {
        "x": {"min": 0, "max": 10},
        "series": [
            {"points": [[0, 0], [5, 10], [10, 5]], "kind": "line", "label": "line"},
            {"points": [[1, 2], [3, 6], [7, 8]], "kind": "scatter", "label": "pts"},
        ],
    }

    res = draw_figure(spec, png, thumb, timeout=DRAW_TIMEOUT)
    assert res["ok"] is True
    with Image.open(png) as im:
        assert im.size == (1200, 750)
    with Image.open(thumb) as th:
        assert th.size == (320, 200)


@pytest.mark.medium
def test_draw_figure_bars(tmp_path):
    """Draws bar chart and validates output."""
    png = str(tmp_path / "bars.png")
    thumb = str(tmp_path / "bars.thumb.png")
    spec = {
        "title": "Quarterly Sales",
        "bars": {
            "categories": ["Q1", "Q2", "Q3", "Q4"],
            "groups": [
                {"values": [10, 15, 13, 17], "label": "2025"},
                {"values": [12, 18, 14, 20], "label": "2026"},
            ],
        },
    }

    res = draw_figure(spec, png, thumb, timeout=DRAW_TIMEOUT)
    assert res["ok"] is True
    with Image.open(png) as im:
        assert im.size == (1200, 750)
    with Image.open(thumb) as th:
        assert th.size == (320, 200)


@pytest.mark.medium
def test_draw_figure_shade_and_annotations(tmp_path):
    """Draws shaded regions, points, and annotations."""
    png = str(tmp_path / "shade.png")
    thumb = str(tmp_path / "shade.thumb.png")
    spec = {
        "x": {"min": 0, "max": 4},
        "functions": [{"expr": "sqrt(x)", "label": r"$\sqrt{x}$"}],
        "shade": [
            {"under": "sqrt(x)", "from": 1.0, "to": 3.0, "label": "area"}
        ],
        "points": [
            {"x": 1.0, "y": 1.0, "label": "(1,1)"}
        ],
        "annotations": [
            {"x": 2.0, "y": 0.5, "text": "integral"}
        ],
    }

    res = draw_figure(spec, png, thumb, timeout=DRAW_TIMEOUT)
    assert res["ok"] is True
    with Image.open(png) as im:
        assert im.size == (1200, 750)
    with Image.open(thumb) as th:
        assert th.size == (320, 200)


@pytest.mark.medium
def test_draw_figure_refused_spec_leaves_no_files(tmp_path):
    """An invalid spec is refused upfront and creates no files."""
    png = str(tmp_path / "invalid.png")
    thumb = str(tmp_path / "invalid.thumb.png")
    spec = {
        "x": {"min": 10, "max": 2},  # min >= max
        "functions": [{"expr": "x"}],
    }

    res = draw_figure(spec, png, thumb)
    assert res["ok"] is False
    assert res["field"] == "x"
    assert not os.path.exists(png)
    assert not os.path.exists(thumb)


@pytest.mark.medium
def test_draw_figure_timeout_kills_process_and_cleans_up(tmp_path):
    """A process that exceeds timeout is killed and reports overrun message."""
    png = str(tmp_path / "timeout.png")
    thumb = str(tmp_path / "timeout.thumb.png")
    spec = {
        "x": {"min": 0, "max": 10},
        "functions": [{"expr": "x"}],
    }

    # Use a tiny timeout and a sleep hook to simulate hang
    res = draw_figure(spec, png, thumb, timeout=0.15, _sleep_hook=1.5)
    assert res["ok"] is False
    assert res["field"] == "drawing"
    assert "The drawing took too long and was stopped." in res["reason"]
    assert not os.path.exists(png)
    assert not os.path.exists(thumb)


@pytest.mark.medium
def test_draw_figure_corrupted_png_is_refused(tmp_path, monkeypatch):
    """If renderer produces an invalid PNG, it is refused and cleaned up."""
    png = str(tmp_path / "corrupt.png")
    thumb = str(tmp_path / "corrupt.thumb.png")
    spec = {
        "x": {"min": 0, "max": 10},
        "functions": [{"expr": "x"}],
    }

    # Corrupt png right after draw_figure creates it
    real_is_valid = figures_module._is_valid_png

    def fake_is_valid(path: str) -> bool:
        return False

    monkeypatch.setattr(figures_module, "_is_valid_png", fake_is_valid)

    res = draw_figure(spec, png, thumb)
    assert res["ok"] is False
    assert res["field"] == "drawing"
    assert not os.path.exists(png)
    assert not os.path.exists(thumb)


@pytest.mark.medium
def test_draw_figure_spec_sent_on_stdin_not_cli_args(tmp_path, monkeypatch):
    """Verifies spec is passed via stdin, never on the command line."""
    png = str(tmp_path / "stdin_test.png")
    thumb = str(tmp_path / "stdin_test.thumb.png")
    spec = {
        "x": {"min": 0, "max": 5},
        "functions": [{"expr": "x^2"}],
    }

    captured_cmds: list[list[str]] = []
    real_popen = subprocess.Popen

    def mock_popen(cmd, *args, **kwargs):
        captured_cmds.append(cmd)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", mock_popen)

    res = draw_figure(spec, png, thumb)
    assert res["ok"] is True
    assert len(captured_cmds) == 1
    # Check that spec JSON or expr is NOT anywhere in the command line
    cmd_str = " ".join(captured_cmds[0])
    assert "x^2" not in cmd_str
    assert "functions" not in cmd_str


def test_check_spec_refuses_non_boolean_axis_log():
    for bad in ("false", "true", 1, 0, []):
        with pytest.raises(FigureRefusal) as info_x:
            check_spec({"x": {"min": 1, "max": 10, "log": bad}, "functions": [{"expr": "x"}]})
        assert info_x.value.field == "x"
        with pytest.raises(FigureRefusal) as info_y:
            check_spec({"x": {"min": 1, "max": 10}, "y": {"log": bad}, "functions": [{"expr": "x"}]})
        assert info_y.value.field == "y"


def test_check_spec_refuses_function_half_range_outside_x():
    # 'from' alone >= x.max
    with pytest.raises(FigureRefusal) as info_from:
        check_spec({"x": {"min": 0, "max": 10}, "functions": [{"expr": "x", "from": 15}]})
    assert info_from.value.field == "functions"
    # 'to' alone <= x.min
    with pytest.raises(FigureRefusal) as info_to:
        check_spec({"x": {"min": 1, "max": 10}, "functions": [{"expr": "x", "to": 0}]})
    assert info_to.value.field == "functions"
    # Valid half-ranges still pass
    checked = check_spec({"x": {"min": 0, "max": 10}, "functions": [{"expr": "x", "from": 2}]})
    assert len(checked.functions) == 1


# ---------------------------------------------------------------------------
# Lazy numpy loading (#155)
# ---------------------------------------------------------------------------

def _run_fresh_python(code: str, env_overrides: dict[str, str | None] | None = None) -> subprocess.CompletedProcess[str]:
    """Run Python code in a fresh subprocess rooted at the repository."""
    env = os.environ.copy()
    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    repo_root = str(Path(__file__).resolve().parent.parent)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_import_src_main_and_figure_users_do_not_load_numpy():
    """Importing src.main or any figure-using module must leave numpy out of sys.modules."""
    res_main = _run_fresh_python(
        "import sys, src.main; assert 'numpy' not in sys.modules, 'numpy loaded by src.main'"
    )
    assert res_main.returncode == 0, res_main.stderr or res_main.stdout

    res_users = _run_fresh_python(
        "import sys, src.middleman.figures, src.middleman.host, src.middleman.artifacts, "
        "src.hud, src.dashboard, src.launcher, src.overlay.window, src.overlay.drawing.layer; "
        "assert 'numpy' not in sys.modules, 'numpy loaded by figure-using modules'"
    )
    assert res_users.returncode == 0, res_users.stderr or res_users.stdout


def test_lazy_numpy_first_check_and_evaluate_in_fresh_process():
    """First figure check and evaluation loads numpy on demand and computes expected values."""
    code = """
import math, sys
from src.middleman.figures import check_spec
assert 'numpy' not in sys.modules
checked = check_spec({'x': {'min': 0, 'max': 3}, 'functions': [{'expr': 'sin(x) + 1'}]})
assert 'numpy' in sys.modules
ys = checked.functions[0].compiled.evaluate([0.0, 1.5])
assert len(ys) == 2
assert abs(float(ys[0]) - 1.0) < 1e-12
assert abs(float(ys[1]) - (math.sin(1.5) + 1.0)) < 1e-12
"""
    res = _run_fresh_python(code)
    assert res.returncode == 0, res.stderr or res.stdout


def test_lazy_numpy_first_use_from_worker_and_concurrent_threads():
    """First numpy load works from a worker thread and when two threads race at once."""
    worker_code = """
import math, sys, threading
from src.middleman.figures import compile_expression
assert 'numpy' not in sys.modules
out = {}
def run():
    out['ys'] = compile_expression('cos(x)').evaluate([0.0, math.pi])
t = threading.Thread(target=run)
t.start()
t.join()
assert abs(float(out['ys'][0]) - 1.0) < 1e-12
assert abs(float(out['ys'][1]) + 1.0) < 1e-12
"""
    res_worker = _run_fresh_python(worker_code, {"OPENBLAS_NUM_THREADS": None})
    assert res_worker.returncode == 0, res_worker.stderr or res_worker.stdout

    concurrent_code = """
import os, sys, threading
from src.middleman.figures import compile_expression
assert 'numpy' not in sys.modules
barrier = threading.Barrier(2)
results = [None, None]
errors = []
def run(idx):
    try:
        barrier.wait(timeout=10)
        results[idx] = compile_expression('sin(x) + x^2').evaluate([0.0, 1.0]).tolist()
    except BaseException as exc:
        errors.append(exc)
threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
for t in threads:
    t.start()
for t in threads:
    t.join()
assert not errors, errors
assert results[0] == results[1]
assert abs(results[0][0] - 0.0) < 1e-12
assert 'OPENBLAS_NUM_THREADS' not in os.environ
"""
    res_concurrent = _run_fresh_python(concurrent_code, {"OPENBLAS_NUM_THREADS": None})
    assert res_concurrent.returncode == 0, res_concurrent.stderr or res_concurrent.stdout


def test_lazy_numpy_preserves_openblas_env_unset_and_preset():
    """OPENBLAS_NUM_THREADS is unchanged after lazy numpy load (both unset and preset)."""
    unset_code = """
import os, sys
from src.middleman.figures import compile_expression
assert 'OPENBLAS_NUM_THREADS' not in os.environ
compile_expression('sin(x)').evaluate([0.0])
assert 'OPENBLAS_NUM_THREADS' not in os.environ
"""
    res_unset = _run_fresh_python(unset_code, {"OPENBLAS_NUM_THREADS": None})
    assert res_unset.returncode == 0, res_unset.stderr or res_unset.stdout

    preset_code = """
import os, sys
from src.middleman.figures import compile_expression
assert os.environ.get('OPENBLAS_NUM_THREADS') == '3'
compile_expression('sin(x)').evaluate([0.0])
assert os.environ.get('OPENBLAS_NUM_THREADS') == '3'
"""
    res_preset = _run_fresh_python(preset_code, {"OPENBLAS_NUM_THREADS": "3"})
    assert res_preset.returncode == 0, res_preset.stderr or res_preset.stdout


def test_failing_numpy_import_becomes_figure_refusal(tmp_path):
    """If numpy cannot be imported, figure compilation/checking/drawing refuses cleanly."""
    png = str(tmp_path / "fail.png")
    thumb = str(tmp_path / "fail.thumb.png")
    code = f"""
import os, sys
sys.modules['numpy'] = None
from src.middleman.figures import FigureRefusal, check_spec, compile_expression, draw_figure
try:
    compile_expression('x + 1')
    raise AssertionError('expected FigureRefusal from compile_expression')
except FigureRefusal:
    pass
try:
    check_spec({{'x': {{'min': 0, 'max': 1}}, 'functions': [{{'expr': 'x'}}]}})
    raise AssertionError('expected FigureRefusal from check_spec')
except FigureRefusal:
    pass
res = draw_figure({{'x': {{'min': 0, 'max': 1}}, 'functions': [{{'expr': 'x'}}]}}, {png!r}, {thumb!r})
assert res['ok'] is False
assert 'OPENBLAS_NUM_THREADS' not in os.environ
"""
    res = _run_fresh_python(code, {"OPENBLAS_NUM_THREADS": None})
    assert res.returncode == 0, res.stderr or res.stdout

