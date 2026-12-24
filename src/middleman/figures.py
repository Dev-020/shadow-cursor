"""
Declarative figure spec, expression compiler, and out-of-process renderer (#063 MM12).

Qt-free and matplotlib-free on purpose: safe to run on any worker thread,
and testable without QApplication or matplotlib in the main app process.
Matplotlib is isolated to `src.middleman.figure_render`.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    import numpy as np

from src.config import MIDDLEMAN_CONFIG
from src.launcher import helper_python
from src.transcript import log_once


# ---------------------------------------------------------------------------
# Caps and limits (Decision 1 & 2)
# ---------------------------------------------------------------------------

MAX_SPEC_CHARS = 200_000
MAX_TEXT_CHARS = 160
MAX_TOTAL_DOLLARS = 40
MAX_EXPR_CHARS = 300
MAX_AST_NODES = 200
MAX_AST_DEPTH = 40
MAX_FUNCTIONS = 8
MAX_SERIES = 8
MAX_POINTS_PER_SERIES = 2000
MAX_TOTAL_POINTS = 10000
MAX_BAR_CATEGORIES = 40
MAX_BAR_GROUPS = 4
MAX_SHADE = 4
MAX_MARKED_POINTS = 20
MAX_ANNOTATIONS = 20
MAX_AXIS_LIMIT = 1e12
POINTS_PER_FUNCTION = 600

# The repository root (src/middleman/figures.py -> root): the drawing process runs from here so
# `-m src.middleman.figure_render` finds `src` whatever folder the app was started from.
REPO_ROOT = str(Path(__file__).resolve().parents[2])

# Fixed color palette in order
PALETTE = (
    "#2563EB",  # blue
    "#DC2626",  # red
    "#059669",  # green
    "#D97706",  # amber
    "#7C3AED",  # purple
    "#DB2777",  # pink
    "#0891B2",  # cyan
    "#4B5563",  # slate gray
)

ALLOWED_NAMES = frozenset({"x", "pi", "e", "tau"})

ONE_ARG_FUNCTIONS: frozenset[str] = frozenset({
    "sin", "cos", "tan", "asin", "acos", "atan", "sinh", "cosh", "tanh",
    "exp", "log", "log10", "log2", "sqrt", "abs", "floor", "ceil", "sign",
})

TWO_ARG_FUNCTIONS: frozenset[str] = frozenset({
    "atan2", "hypot", "min", "max",
})

ALLOWED_FUNCTIONS: frozenset[str] = ONE_ARG_FUNCTIONS | TWO_ARG_FUNCTIONS

REFUSAL_ALLOWED_MSG = (
    "only arithmetic, x, pi, e, tau and these functions are allowed: "
    "sin, cos, tan, asin, acos, atan, sinh, cosh, tanh, exp, log, log10, "
    "log2, sqrt, abs, floor, ceil, sign, atan2, hypot, min, max"
)

# Allow-list of common mathtext backslash commands (Decision 1)
ALLOWED_MATHTEXT_COMMANDS: frozenset[str] = frozenset({
    # Greek lowercase
    r"\alpha", r"\beta", r"\gamma", r"\delta", r"\epsilon", r"\zeta", r"\eta",
    r"\theta", r"\iota", r"\kappa", r"\lambda", r"\mu", r"\nu", r"\xi",
    r"\pi", r"\rho", r"\sigma", r"\tau", r"\upsilon", r"\phi", r"\chi",
    r"\psi", r"\omega", r"\varepsilon", r"\vartheta", r"\varpi", r"\varrho",
    r"\varsigma", r"\varphi",
    # Greek uppercase
    r"\Gamma", r"\Delta", r"\Theta", r"\Lambda", r"\Xi", r"\Pi",
    r"\Sigma", r"\Upsilon", r"\Phi", r"\Psi", r"\Omega",
    # Common math symbols / operators
    r"\frac", r"\sqrt", r"\cdot", r"\times", r"\div", r"\pm", r"\mp",
    r"\le", r"\ge", r"\ne", r"\approx", r"\equiv", r"\sim", r"\simeq",
    r"\propto", r"\infty", r"\partial", r"\nabla", r"\sum", r"\prod",
    r"\int", r"\oint",
    # Functions
    r"\sin", r"\cos", r"\tan", r"\sec", r"\csc", r"\cot",
    r"\arcsin", r"\arccos", r"\arctan", r"\sinh", r"\cosh", r"\tanh",
    r"\ln", r"\log", r"\exp", r"\det", r"\deg", r"\dim", r"\gcd",
    r"\hom", r"\ker", r"\lg", r"\lim", r"\liminf", r"\limsup",
    r"\max", r"\min", r"\arg", r"\Pr", r"\sup", r"\inf",
    # Delimiters, spacing, and safe escapes
    r"\left", r"\right", r"\,", r"\:", r"\;", r"\!", r"\ ", r"\quad", r"\qquad",
    r"\{", r"\}", r"\%", r"\_", r"\&",
    # Relations & set theory
    r"\leftarrow", r"\rightarrow", r"\leftrightarrow",
    r"\Leftarrow", r"\Rightarrow", r"\Leftrightarrow",
    r"\to", r"\mapsto", r"\in", r"\notin", r"\subset", r"\subseteq",
    r"\supset", r"\supseteq", r"\cup", r"\cap", r"\setminus", r"\emptyset",
    # Accents and styling
    r"\hat", r"\bar", r"\vec", r"\tilde", r"\dot", r"\ddot",
    r"\mathbf", r"\mathit", r"\mathrm", r"\mathcal", r"\text", r"\mathstrut",
    # Miscellaneous symbols
    r"\prime", r"\angle", r"\perp", r"\circ", r"\bullet",
    r"\cdots", r"\ldots", r"\dots",
})


# ---------------------------------------------------------------------------
# Refusal Exception (Decision 1 & 3)
# ---------------------------------------------------------------------------

class FigureRefusal(ValueError):
    """Raised when a figure spec or expression is refused due to invalid input, caps, or syntax."""

    def __init__(self, field: str, reason: str):
        self.field = field
        self.reason = reason
        super().__init__(f"{field}: {reason}" if field else reason)


# ---------------------------------------------------------------------------
# The Evaluator (Decision 2)
# ---------------------------------------------------------------------------

_NUMPY_LOCK = threading.Lock()
_np: Any = None
_FUNCTION_MAP: dict[str, Callable] | None = None


def _get_numpy() -> Any:
    """Import numpy lazily with OPENBLAS_NUM_THREADS=1, restoring the env afterwards."""
    global _np
    if _np is not None:
        return _np
    with _NUMPY_LOCK:
        if _np is not None:
            return _np
        existing = sys.modules.get("numpy")
        if existing is not None:
            _np = existing
            return _np
        had_env = "OPENBLAS_NUM_THREADS" in os.environ
        if not had_env:
            os.environ["OPENBLAS_NUM_THREADS"] = "1"
        try:
            import numpy as np
        except Exception as exc:
            raise FigureRefusal("figure", f"numpy is unavailable: {exc}") from None
        finally:
            if not had_env:
                os.environ.pop("OPENBLAS_NUM_THREADS", None)
        _np = np
        return _np


def _get_function_map() -> dict[str, Callable]:
    """Return the numpy math function table, building it on first use."""
    global _FUNCTION_MAP
    if _FUNCTION_MAP is not None:
        return _FUNCTION_MAP
    np = _get_numpy()
    with _NUMPY_LOCK:
        if _FUNCTION_MAP is None:
            _FUNCTION_MAP = {
                "sin": np.sin,
                "cos": np.cos,
                "tan": np.tan,
                "asin": np.arcsin,
                "acos": np.arccos,
                "atan": np.arctan,
                "sinh": np.sinh,
                "cosh": np.cosh,
                "tanh": np.tanh,
                "exp": np.exp,
                "log": np.log,
                "log10": np.log10,
                "log2": np.log2,
                "sqrt": np.sqrt,
                "abs": np.abs,
                "floor": np.floor,
                "ceil": np.ceil,
                "sign": np.sign,
                "atan2": np.arctan2,
                "hypot": np.hypot,
                "min": np.minimum,
                "max": np.maximum,
            }
        return _FUNCTION_MAP


class Compiled:
    """Compiled arithmetic expression evaluating over numpy float64 arrays."""

    def __init__(self, text: str, evaluator_fn: Callable[[np.ndarray], Any]):
        self.text = text
        self._evaluator_fn = evaluator_fn

    def evaluate(self, xs: np.ndarray) -> np.ndarray:
        """Evaluates the compiled expression on `xs`.

        Non-finite values (inf, -inf, nan) are converted to NaN (gaps), not errors.
        """
        np = _get_numpy()
        xs_arr = np.asarray(xs, dtype=np.float64)
        with np.errstate(all="ignore"):
            res = self._evaluator_fn(xs_arr)
            if np.ndim(res) == 0:
                res = np.full(xs_arr.shape, res, dtype=np.float64)
            else:
                res = np.asarray(res, dtype=np.float64)
            return np.where(np.isfinite(res), res, np.nan)


def _check_ast_size(node: ast.AST, depth: int = 1) -> tuple[int, int]:
    """Measures total AST node count and maximum depth."""
    count = 1
    max_d = depth
    for child in ast.iter_child_nodes(node):
        c_count, c_depth = _check_ast_size(child, depth + 1)
        count += c_count
        if c_depth > max_d:
            max_d = c_depth
    return count, max_d


def _validate_ast_nodes(node: ast.AST) -> None:
    """Validates every AST node against the strict whitelist."""
    if isinstance(node, ast.Expression):
        _validate_ast_nodes(node.body)
        return

    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod)):
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        _validate_ast_nodes(node.left)
        _validate_ast_nodes(node.right)
        return

    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.UAdd, ast.USub)):
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        _validate_ast_nodes(node.operand)
        return

    if isinstance(node, ast.Constant):
        # Must be int or float, never bool, str, bytes, complex, None
        if not (type(node.value) in (int, float) and not isinstance(node.value, bool)):
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        return

    if isinstance(node, ast.Name):
        if not (node.id.isascii() and node.id in ALLOWED_NAMES):
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        return

    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        func_name = node.func.id
        if not (func_name.isascii() and func_name in ALLOWED_FUNCTIONS):
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        if node.keywords:
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        if func_name in ONE_ARG_FUNCTIONS and len(node.args) != 1:
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        if func_name in TWO_ARG_FUNCTIONS and len(node.args) != 2:
            raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)
        for arg in node.args:
            _validate_ast_nodes(arg)
        return

    raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)


def _build_evaluator(node: ast.AST) -> Callable[[np.ndarray], Any]:
    """Compiles the validated AST node into a fast numpy callable tree."""
    np = _get_numpy()
    if isinstance(node, ast.Constant):
        val = np.float64(float(node.value))
        return lambda xs: val

    if isinstance(node, ast.Name):
        name = node.id
        if name == "x":
            return lambda xs: xs
        elif name == "pi":
            val = np.float64(np.pi)
            return lambda xs: val
        elif name == "e":
            val = np.float64(np.e)
            return lambda xs: val
        elif name == "tau":
            val = np.float64(2.0 * np.pi)
            return lambda xs: val

    if isinstance(node, ast.UnaryOp):
        operand_fn = _build_evaluator(node.operand)
        if isinstance(node.op, ast.UAdd):
            return lambda xs: np.positive(operand_fn(xs))
        elif isinstance(node.op, ast.USub):
            return lambda xs: np.negative(operand_fn(xs))

    if isinstance(node, ast.BinOp):
        left_fn = _build_evaluator(node.left)
        right_fn = _build_evaluator(node.right)
        op = node.op
        if isinstance(op, ast.Add):
            return lambda xs: np.add(left_fn(xs), right_fn(xs))
        elif isinstance(op, ast.Sub):
            return lambda xs: np.subtract(left_fn(xs), right_fn(xs))
        elif isinstance(op, ast.Mult):
            return lambda xs: np.multiply(left_fn(xs), right_fn(xs))
        elif isinstance(op, ast.Div):
            return lambda xs: np.divide(left_fn(xs), right_fn(xs))
        elif isinstance(op, ast.Pow):
            return lambda xs: np.power(left_fn(xs), right_fn(xs))
        elif isinstance(op, ast.Mod):
            return lambda xs: np.mod(left_fn(xs), right_fn(xs))

    if isinstance(node, ast.Call):
        func_name = node.func.id  # type: ignore[union-attr]
        fn_impl = _get_function_map()[func_name]
        arg_fns = [_build_evaluator(arg) for arg in node.args]
        if len(arg_fns) == 1:
            f1 = arg_fns[0]
            return lambda xs: fn_impl(f1(xs))
        elif len(arg_fns) == 2:
            f1, f2 = arg_fns[0], arg_fns[1]
            return lambda xs: fn_impl(f1(xs), f2(xs))

    raise FigureRefusal("expr", REFUSAL_ALLOWED_MSG)


def compile_expression(text: str) -> Compiled:
    """Compiles an expression string into an AST-evaluated `Compiled` object.

    Follows Decision 2: max 300 chars, max 200 nodes, max depth 40.
    Whitelist-only AST traversal. No eval, exec, compile, or getattr.
    """
    if not isinstance(text, str):
        raise FigureRefusal("expr", "expression must be a string")
    text = text.strip()
    if not text:
        raise FigureRefusal("expr", "expression cannot be empty")
    if len(text) > MAX_EXPR_CHARS:
        raise FigureRefusal("expr", f"expression exceeds maximum length of {MAX_EXPR_CHARS} characters")

    # `^` is a power, with a power's precedence: read it as `**` before parsing. Safe because the
    # allow-list admits no string constants. `Compiled.text` keeps the text as the agent wrote it.
    try:
        tree = ast.parse(text.replace("^", "**"), mode="eval")
    except SyntaxError as e:
        raise FigureRefusal("expr", f"syntax error in expression: {e.msg}") from None

    node_count, max_depth = _check_ast_size(tree)
    if node_count > MAX_AST_NODES:
        raise FigureRefusal("expr", f"expression exceeds maximum of {MAX_AST_NODES} AST nodes")
    if max_depth > MAX_AST_DEPTH:
        raise FigureRefusal("expr", f"expression exceeds maximum depth of {MAX_AST_DEPTH}")

    _validate_ast_nodes(tree)
    evaluator_fn = _build_evaluator(tree.body)
    return Compiled(text, evaluator_fn)


# ---------------------------------------------------------------------------
# Checked Spec Structures (Decision 1 & 3)
# ---------------------------------------------------------------------------

@dataclass
class CheckedFunction:
    expr: str
    compiled: Compiled
    label: str | None = None
    style: str = "solid"
    fn_from: float | None = None
    fn_to: float | None = None


@dataclass
class CheckedSeries:
    points: list[tuple[float, float]]
    label: str | None = None
    kind: str = "line"


@dataclass
class CheckedBarGroup:
    values: list[float]
    label: str | None = None


@dataclass
class CheckedBars:
    categories: list[str]
    groups: list[CheckedBarGroup]


@dataclass
class CheckedShade:
    under: tuple[str, Compiled] | None = None
    between: tuple[tuple[str, Compiled], tuple[str, Compiled]] | None = None
    from_x: float = 0.0
    to_x: float = 0.0
    label: str | None = None


@dataclass
class CheckedPoint:
    x: float
    y: float
    label: str | None = None


@dataclass
class CheckedAnnotation:
    x: float
    y: float
    text: str


@dataclass
class CheckedAxisX:
    min: float
    max: float
    label: str | None = None
    log: bool = False


@dataclass
class CheckedAxisY:
    min: float | None = None
    max: float | None = None
    label: str | None = None
    log: bool = False


@dataclass
class CheckedSpec:
    x: CheckedAxisX | None
    y: CheckedAxisY
    functions: list[CheckedFunction] = field(default_factory=list)
    series: list[CheckedSeries] = field(default_factory=list)
    bars: CheckedBars | None = None
    shade: list[CheckedShade] = field(default_factory=list)
    points: list[CheckedPoint] = field(default_factory=list)
    annotations: list[CheckedAnnotation] = field(default_factory=list)
    title: str | None = None
    legend: bool | None = None
    grid: bool = True
    raw_spec: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Spec Validation (Decision 1 & 3)
# ---------------------------------------------------------------------------

_ALLOWED_TOP_KEYS = frozenset({
    "x", "y", "functions", "series", "bars", "shade",
    "points", "annotations", "title", "legend", "grid",
})


class _TextBudget:
    """Tracks the shared '$' limit across every validated text field in one spec."""

    def __init__(self) -> None:
        self.total_dollars = 0

    def check(self, field_name: str, val: Any) -> str:
        if not isinstance(val, str):
            raise FigureRefusal(field_name, "must be a string")
        if "\n" in val or "\r" in val:
            raise FigureRefusal(field_name, "must be a single line")
        if len(val) > MAX_TEXT_CHARS:
            raise FigureRefusal(field_name, f"exceeds maximum length of {MAX_TEXT_CHARS} characters")
        dollars = val.count("$")
        if dollars % 2 != 0:
            raise FigureRefusal(field_name, "unmatched '$' in text")
        self.total_dollars += dollars
        if self.total_dollars > MAX_TOTAL_DOLLARS:
            raise FigureRefusal(field_name, f"exceeds maximum of {MAX_TOTAL_DOLLARS} '$' characters in all")
        if val.endswith("\\"):
            raise FigureRefusal(field_name, "disallowed mathtext command '\\'")
        for m in re.finditer(r"\\([a-zA-Z]+|[^a-zA-Z])", val):
            cmd = m.group(0)
            if cmd not in ALLOWED_MATHTEXT_COMMANDS:
                raise FigureRefusal(field_name, f"disallowed mathtext command '{cmd}'")
        return val


def _check_known_keys(obj: dict, allowed: tuple[str, ...], field_name: str, where: str) -> None:
    for k in obj:
        if k not in allowed:
            raise FigureRefusal(field_name, f"unknown field '{k}' in {where}")


def _require_finite(val: Any, field_name: str, reason: str) -> float:
    if type(val) not in (int, float) or not math.isfinite(val):
        raise FigureRefusal(field_name, reason)
    return float(val)


def _check_limit(val: float, field_name: str, prefix: str) -> None:
    if abs(val) > MAX_AXIS_LIMIT:
        raise FigureRefusal(field_name, f"{prefix} must satisfy |value| <= {MAX_AXIS_LIMIT:.0e}")


def _check_optional_finite_limit(val: Any, field_name: str, finite_reason: str, limit_prefix: str) -> float | None:
    if val is None:
        return None
    num = _require_finite(val, field_name, finite_reason)
    _check_limit(num, field_name, limit_prefix)
    return num


def _check_optional_bool(obj: dict, key: str, field_name: str, reason: str) -> bool | None:
    if key in obj and obj[key] is not None:
        if not isinstance(obj[key], bool):
            raise FigureRefusal(field_name, reason)
        return obj[key]
    return None


def _check_optional_text(budget: _TextBudget, obj: dict, key: str, field_name: str) -> str | None:
    if key in obj and obj[key] is not None:
        return budget.check(field_name, obj[key])
    return None


def _require_list_section(val: Any, field_name: str, max_len: int, max_reason: str) -> list:
    if not isinstance(val, list):
        raise FigureRefusal(field_name, "must be a list")
    if len(val) > max_len:
        raise FigureRefusal(field_name, max_reason)
    return val


def _check_bar_group(g: Any, num_cats: int, budget: _TextBudget) -> CheckedBarGroup:
    if not isinstance(g, dict):
        raise FigureRefusal("bars", "each bar group must be an object")
    _check_known_keys(g, ("values", "label"), "bars", "bar group")
    if "values" not in g or not isinstance(g["values"], list):
        raise FigureRefusal("bars", "bar group requires 'values' list")
    vals = g["values"]
    if len(vals) != num_cats:
        raise FigureRefusal("bars", "values length must match categories length")
    checked_vals = []
    for v in vals:
        num = _require_finite(v, "bars", "all values must be finite numbers")
        _check_limit(num, "bars", "values")
        checked_vals.append(num)
    lbl = _check_optional_text(budget, g, "label", "bars")
    return CheckedBarGroup(values=checked_vals, label=lbl)


def _check_bar_categories(b_data: dict, budget: _TextBudget) -> list[str]:
    if "categories" not in b_data or not isinstance(b_data["categories"], list):
        raise FigureRefusal("bars", "bars requires 'categories' list")
    cats = b_data["categories"]
    if len(cats) > MAX_BAR_CATEGORIES:
        raise FigureRefusal("bars", f"exceeds maximum of {MAX_BAR_CATEGORIES} categories")
    if len(cats) == 0:
        raise FigureRefusal("bars", "categories cannot be empty")
    return [
        budget.check("bars", str(cat) if isinstance(cat, (int, float)) and not isinstance(cat, bool) else cat)
        for cat in cats
    ]


def _check_bar_groups(b_data: dict, num_cats: int, budget: _TextBudget) -> list[CheckedBarGroup]:
    if "groups" not in b_data or not isinstance(b_data["groups"], list):
        raise FigureRefusal("bars", "bars requires 'groups' list")
    groups = b_data["groups"]
    if len(groups) > MAX_BAR_GROUPS:
        raise FigureRefusal("bars", f"exceeds maximum of {MAX_BAR_GROUPS} groups")
    if len(groups) == 0:
        raise FigureRefusal("bars", "groups cannot be empty")
    return [_check_bar_group(g, num_cats, budget) for g in groups]


def _check_bars(spec: dict, budget: _TextBudget) -> CheckedBars | None:
    if "bars" not in spec or spec["bars"] is None:
        return None
    b_data = spec["bars"]
    if not isinstance(b_data, dict):
        raise FigureRefusal("bars", "must be an object")
    _check_known_keys(b_data, ("categories", "groups"), "bars", "'bars'")
    checked_cats = _check_bar_categories(b_data, budget)
    checked_groups = _check_bar_groups(b_data, len(checked_cats), budget)
    # "A figure with bars has no functions, series or shade."
    if spec.get("functions") or spec.get("series") or spec.get("shade"):
        raise FigureRefusal("bars", "a figure with bars cannot have functions, series, or shade")
    return CheckedBars(categories=checked_cats, groups=checked_groups)


def _check_axis_x(spec: dict, has_bars: bool, budget: _TextBudget) -> CheckedAxisX | None:
    if "x" not in spec or spec["x"] is None:
        if not has_bars:
            raise FigureRefusal("x", "'x' is required")
        return None
    x_data = spec["x"]
    if not isinstance(x_data, dict):
        raise FigureRefusal("x", "must be an object")
    _check_known_keys(x_data, ("min", "max", "label", "log"), "x", "'x'")
    if "min" not in x_data or "max" not in x_data:
        raise FigureRefusal("x", "'x' requires 'min' and 'max'")
    x_min = _require_finite(x_data["min"], "x", "'min' must be a finite number")
    x_max = _require_finite(x_data["max"], "x", "'max' must be a finite number")
    _check_limit(x_min, "x", "limits")
    _check_limit(x_max, "x", "limits")
    if x_min >= x_max:
        raise FigureRefusal("x", "min must be less than max")
    raw_x_log = _check_optional_bool(x_data, "log", "x", "'log' must be a boolean")
    x_log = bool(raw_x_log) if raw_x_log is not None else False
    if x_log and x_min <= 0:
        raise FigureRefusal("x", "log scale requires min > 0")
    x_label = _check_optional_text(budget, x_data, "label", "x")
    return CheckedAxisX(min=x_min, max=x_max, label=x_label, log=x_log)


def _check_axis_y(spec: dict, budget: _TextBudget) -> CheckedAxisY:
    if "y" not in spec or spec["y"] is None:
        return CheckedAxisY()
    y_data = spec["y"]
    if not isinstance(y_data, dict):
        raise FigureRefusal("y", "must be an object")
    _check_known_keys(y_data, ("min", "max", "label", "log"), "y", "'y'")
    y_min = _check_optional_finite_limit(y_data.get("min"), "y", "'min' must be a finite number", "limits")
    y_max = _check_optional_finite_limit(y_data.get("max"), "y", "'max' must be a finite number", "limits")
    if y_min is not None and y_max is not None and y_min >= y_max:
        raise FigureRefusal("y", "min must be less than max")
    raw_y_log = _check_optional_bool(y_data, "log", "y", "'log' must be a boolean")
    y_log = bool(raw_y_log) if raw_y_log is not None else False
    if y_log and y_min is not None and y_min <= 0:
        raise FigureRefusal("y", "log scale requires min > 0")
    y_label = _check_optional_text(budget, y_data, "label", "y")
    return CheckedAxisY(min=y_min, max=y_max, label=y_label, log=y_log)


def _check_function_bounds(fn: dict, checked_x: CheckedAxisX | None) -> tuple[float | None, float | None]:
    fn_from = _check_optional_finite_limit(fn.get("from"), "functions", "'from' must be a finite number", "'from'")
    fn_to = _check_optional_finite_limit(fn.get("to"), "functions", "'to' must be a finite number", "'to'")
    eff_from = checked_x.min if (fn_from is None and checked_x is not None) else fn_from
    eff_to = checked_x.max if (fn_to is None and checked_x is not None) else fn_to
    if eff_from is not None and eff_to is not None and eff_from >= eff_to:
        raise FigureRefusal("functions", "'from' must be less than 'to'")
    if checked_x and checked_x.log:
        if fn_from is not None and fn_from <= 0:
            raise FigureRefusal("functions", "log scale requires 'from' and 'to' > 0")
        if fn_to is not None and fn_to <= 0:
            raise FigureRefusal("functions", "log scale requires 'from' and 'to' > 0")
    return fn_from, fn_to


def _check_function_item(fn: Any, checked_x: CheckedAxisX | None, budget: _TextBudget) -> CheckedFunction:
    if not isinstance(fn, dict):
        raise FigureRefusal("functions", "each function must be an object")
    _check_known_keys(fn, ("expr", "label", "style", "from", "to"), "functions", "function")
    if "expr" not in fn or not isinstance(fn["expr"], str):
        raise FigureRefusal("functions", "function requires 'expr' string")
    expr_str = fn["expr"]
    compiled = compile_expression(expr_str)
    lbl = _check_optional_text(budget, fn, "label", "functions")
    style = fn.get("style", "solid")
    if style not in ("solid", "dashed", "dotted"):
        raise FigureRefusal("functions", "style must be one of: solid, dashed, dotted")
    fn_from, fn_to = _check_function_bounds(fn, checked_x)
    return CheckedFunction(expr=expr_str, compiled=compiled, label=lbl, style=style, fn_from=fn_from, fn_to=fn_to)


def _check_functions(spec: dict, checked_x: CheckedAxisX | None, budget: _TextBudget) -> list[CheckedFunction]:
    if "functions" not in spec or spec["functions"] is None:
        return []
    fns = _require_list_section(spec["functions"], "functions", MAX_FUNCTIONS, f"at most {MAX_FUNCTIONS} functions allowed")
    return [_check_function_item(fn, checked_x, budget) for fn in fns]


def _check_series_points(pts: list) -> list[tuple[float, float]]:
    checked_pts = []
    for pt in pts:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise FigureRefusal("series", "each point must be [x, y]")
        px = _require_finite(pt[0], "series", "all points must be finite numbers")
        py = _require_finite(pt[1], "series", "all points must be finite numbers")
        _check_limit(px, "series", "point coordinates")
        _check_limit(py, "series", "point coordinates")
        checked_pts.append((px, py))
    return checked_pts


def _check_series_item(s: Any, total_points: int, budget: _TextBudget) -> tuple[CheckedSeries, int]:
    if not isinstance(s, dict):
        raise FigureRefusal("series", "each series must be an object")
    _check_known_keys(s, ("points", "label", "kind"), "series", "series")
    if "points" not in s or not isinstance(s["points"], list):
        raise FigureRefusal("series", "series requires 'points' list")
    pts = s["points"]
    if len(pts) == 0:
        raise FigureRefusal("series", "points list cannot be empty")
    if len(pts) > MAX_POINTS_PER_SERIES:
        raise FigureRefusal("series", f"at most {MAX_POINTS_PER_SERIES} points per series allowed")
    total_points += len(pts)
    if total_points > MAX_TOTAL_POINTS:
        raise FigureRefusal("series", f"at most {MAX_TOTAL_POINTS} points in all allowed")
    checked_pts = _check_series_points(pts)
    lbl = _check_optional_text(budget, s, "label", "series")
    kind = s.get("kind", "line")
    if kind not in ("line", "scatter"):
        raise FigureRefusal("series", "kind must be 'line' or 'scatter'")
    return CheckedSeries(points=checked_pts, label=lbl, kind=kind), total_points


def _check_series(spec: dict, budget: _TextBudget) -> list[CheckedSeries]:
    if "series" not in spec or spec["series"] is None:
        return []
    series_list = _require_list_section(spec["series"], "series", MAX_SERIES, f"at most {MAX_SERIES} series allowed")
    checked: list[CheckedSeries] = []
    total_points = 0
    for s in series_list:
        item, total_points = _check_series_item(s, total_points, budget)
        checked.append(item)
    return checked


def _check_shade_expressions(
    sh: dict, has_under: bool
) -> tuple[tuple[str, Compiled] | None, tuple[tuple[str, Compiled], tuple[str, Compiled]] | None]:
    if has_under:
        u_expr = sh["under"]
        if not isinstance(u_expr, str):
            raise FigureRefusal("shade", "'under' must be an expression string")
        return (u_expr, compile_expression(u_expr)), None
    b_exprs = sh["between"]
    if not isinstance(b_exprs, (list, tuple)) or len(b_exprs) != 2:
        raise FigureRefusal("shade", "'between' must be a list of two expression strings")
    e1, e2 = b_exprs[0], b_exprs[1]
    if not isinstance(e1, str) or not isinstance(e2, str):
        raise FigureRefusal("shade", "'between' expressions must be strings")
    return None, ((e1, compile_expression(e1)), (e2, compile_expression(e2)))


def _check_shade_item(sh: Any, checked_x: CheckedAxisX | None, budget: _TextBudget) -> CheckedShade:
    if not isinstance(sh, dict):
        raise FigureRefusal("shade", "each shade region must be an object")
    _check_known_keys(sh, ("under", "between", "from", "to", "label"), "shade", "shade")
    has_under = "under" in sh and sh["under"] is not None
    has_between = "between" in sh and sh["between"] is not None
    if has_under == has_between:
        raise FigureRefusal("shade", "shade requires exactly one of 'under' or 'between'")
    if "from" not in sh or "to" not in sh:
        raise FigureRefusal("shade", "shade requires 'from' and 'to'")
    s_from = _require_finite(sh["from"], "shade", "'from' must be a finite number")
    s_to = _require_finite(sh["to"], "shade", "'to' must be a finite number")
    _check_limit(s_from, "shade", "limits")
    _check_limit(s_to, "shade", "limits")
    if s_from >= s_to:
        raise FigureRefusal("shade", "'from' must be less than 'to'")
    if checked_x and checked_x.log and (s_from <= 0 or s_to <= 0):
        raise FigureRefusal("shade", "log scale requires 'from' and 'to' > 0")
    lbl = _check_optional_text(budget, sh, "label", "shade")
    under_compiled, between_compiled = _check_shade_expressions(sh, has_under)
    return CheckedShade(under=under_compiled, between=between_compiled, from_x=s_from, to_x=s_to, label=lbl)


def _check_shade(spec: dict, checked_x: CheckedAxisX | None, budget: _TextBudget) -> list[CheckedShade]:
    if "shade" not in spec or spec["shade"] is None:
        return []
    shade_list = _require_list_section(spec["shade"], "shade", MAX_SHADE, f"at most {MAX_SHADE} shade regions allowed")
    return [_check_shade_item(sh, checked_x, budget) for sh in shade_list]


def _check_points(spec: dict, budget: _TextBudget) -> list[CheckedPoint]:
    if "points" not in spec or spec["points"] is None:
        return []
    pts_list = _require_list_section(spec["points"], "points", MAX_MARKED_POINTS, f"at most {MAX_MARKED_POINTS} points allowed")
    checked: list[CheckedPoint] = []
    for p in pts_list:
        if not isinstance(p, dict):
            raise FigureRefusal("points", "each point must be an object")
        _check_known_keys(p, ("x", "y", "label"), "points", "point")
        if "x" not in p or "y" not in p:
            raise FigureRefusal("points", "point requires 'x' and 'y'")
        px = _require_finite(p["x"], "points", "'x' must be a finite number")
        py = _require_finite(p["y"], "points", "'y' must be a finite number")
        _check_limit(px, "points", "coordinates")
        _check_limit(py, "points", "coordinates")
        lbl = _check_optional_text(budget, p, "label", "points")
        checked.append(CheckedPoint(x=px, y=py, label=lbl))
    return checked


def _check_annotations(spec: dict, budget: _TextBudget) -> list[CheckedAnnotation]:
    if "annotations" not in spec or spec["annotations"] is None:
        return []
    ann_list = _require_list_section(spec["annotations"], "annotations", MAX_ANNOTATIONS, f"at most {MAX_ANNOTATIONS} annotations allowed")
    checked: list[CheckedAnnotation] = []
    for a in ann_list:
        if not isinstance(a, dict):
            raise FigureRefusal("annotations", "each annotation must be an object")
        _check_known_keys(a, ("x", "y", "text"), "annotations", "annotation")
        if "x" not in a or "y" not in a or "text" not in a:
            raise FigureRefusal("annotations", "annotation requires 'x', 'y', and 'text'")
        ax = _require_finite(a["x"], "annotations", "'x' must be a finite number")
        ay = _require_finite(a["y"], "annotations", "'y' must be a finite number")
        _check_limit(ax, "annotations", "coordinates")
        _check_limit(ay, "annotations", "coordinates")
        txt = budget.check("annotations", a["text"])
        checked.append(CheckedAnnotation(x=ax, y=ay, text=txt))
    return checked


def check_spec(spec: dict) -> CheckedSpec:
    """Validates a figure spec dictionary according to Decision 1.

    Raises `FigureRefusal(field, reason)` on the first problem.
    """
    if not isinstance(spec, dict):
        raise FigureRefusal("spec", "spec must be an object")
    try:
        spec_json = json.dumps(spec)
    except (TypeError, ValueError) as e:
        raise FigureRefusal("spec", f"spec must be JSON serializable: {e}") from None
    if len(spec_json) > MAX_SPEC_CHARS:
        raise FigureRefusal("spec", f"spec exceeds maximum length of {MAX_SPEC_CHARS} characters")
    for k in spec:
        if k not in _ALLOWED_TOP_KEYS:
            raise FigureRefusal(k, f"unknown field '{k}'")

    budget = _TextBudget()
    checked_title = _check_optional_text(budget, spec, "title", "title")
    checked_legend = _check_optional_bool(spec, "legend", "legend", "must be a boolean")
    raw_grid = _check_optional_bool(spec, "grid", "grid", "must be a boolean")
    checked_grid = True if raw_grid is None else raw_grid
    checked_bars = _check_bars(spec, budget)
    checked_x = _check_axis_x(spec, checked_bars is not None, budget)
    checked_y = _check_axis_y(spec, budget)
    checked_functions = _check_functions(spec, checked_x, budget)
    checked_series = _check_series(spec, budget)
    checked_shade = _check_shade(spec, checked_x, budget)
    checked_points = _check_points(spec, budget)
    checked_annotations = _check_annotations(spec, budget)

    if not (checked_functions or checked_series or checked_bars or checked_shade or checked_points or checked_annotations):
        raise FigureRefusal("spec", "figure must contain at least one of functions, series, bars, shade, points, or annotations")

    return CheckedSpec(
        x=checked_x,
        y=checked_y,
        functions=checked_functions,
        series=checked_series,
        bars=checked_bars,
        shade=checked_shade,
        points=checked_points,
        annotations=checked_annotations,
        title=checked_title,
        legend=checked_legend,
        grid=checked_grid,
        raw_spec=spec,
    )


# ---------------------------------------------------------------------------
# Out-of-Process Drawing Execution (Decision 4 & 5)
# ---------------------------------------------------------------------------

def _cleanup_paths(*paths: str) -> None:
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _is_valid_png(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    size = os.path.getsize(path)
    if size == 0 or size > 5 * 1024 * 1024:
        return False
    with open(path, "rb") as f:
        header = f.read(8)
    return header == b"\x89PNG\r\n\x1a\n"


def draw_figure(
    spec: dict,
    png_path: str,
    thumb_path: str,
    *,
    timeout: float = 20.0,
    _sleep_hook: float | None = None,
) -> dict:
    """Draws a figure specification via an isolated subprocess.

    Follows Decision 5:
    - checks spec first, refusing at once without starting a process;
    - starts python -m src.middleman.figure_render with CREATE_NO_WINDOW;
    - sends JSON on stdin, never on command line;
    - kills on overrun ('The drawing took too long and was stopped.');
    - validates PNG signature and <5MB size on both output files;
    - removes any incomplete or invalid files on failure.
    """
    try:
        check_spec(spec)
    except FigureRefusal as e:
        return {"ok": False, "field": e.field, "reason": e.reason}
    except Exception as e:
        return {"ok": False, "field": "spec", "reason": str(e)}

    os.makedirs(os.path.dirname(os.path.abspath(png_path)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(thumb_path)), exist_ok=True)

    payload: dict[str, Any] = {
        "spec": spec,
        "png": os.path.abspath(png_path),
        "thumb": os.path.abspath(thumb_path),
    }
    if _sleep_hook is not None:
        payload["_sleep_hook"] = _sleep_hook
    stdin_bytes = json.dumps(payload).encode("utf-8")

    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW

    env = os.environ.copy()
    env["MPLBACKEND"] = "Agg"
    if MIDDLEMAN_CONFIG.figure_cache_dir:
        env["MPLCONFIGDIR"] = MIDDLEMAN_CONFIG.figure_cache_dir
        os.makedirs(MIDDLEMAN_CONFIG.figure_cache_dir, exist_ok=True)

    cmd = [helper_python(), "-m", "src.middleman.figure_render"]

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
            env=env,
            cwd=REPO_ROOT,
        )
    except Exception as e:
        _cleanup_paths(png_path, thumb_path)
        return {"ok": False, "field": "drawing", "reason": f"failed to start renderer: {e}"}

    try:
        stdout, stderr = proc.communicate(input=stdin_bytes, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except Exception as exc:  # noqa: BLE001 -- best-effort reap after kill
            log_once(f"middleman figures: proc.wait after kill failed: {exc}")
        _cleanup_paths(png_path, thumb_path)
        return {
            "ok": False,
            "field": "drawing",
            "reason": "The drawing took too long and was stopped.",
        }

    raw_stdout = stdout.decode("utf-8", errors="replace").strip()
    result_data: dict | None = None
    for line in raw_stdout.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                result_data = json.loads(line)
                break
            except json.JSONDecodeError:
                pass

    if proc.returncode != 0 or result_data is None or not result_data.get("ok"):
        _cleanup_paths(png_path, thumb_path)
        if result_data and not result_data.get("ok"):
            return {
                "ok": False,
                "field": result_data.get("field", "drawing"),
                "reason": result_data.get("reason", "drawing failed"),
            }
        err_msg = stderr.decode("utf-8", errors="replace").strip() or raw_stdout or "drawing process failed"
        return {"ok": False, "field": "drawing", "reason": err_msg}

    # Validate output files
    if not _is_valid_png(png_path) or not _is_valid_png(thumb_path):
        _cleanup_paths(png_path, thumb_path)
        return {
            "ok": False,
            "field": "drawing",
            "reason": "output was not a valid PNG or exceeded 5 MB",
        }

    return {"ok": True, "png": png_path, "thumb": thumb_path}
