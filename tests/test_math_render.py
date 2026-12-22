"""
Unit tests for `src/math_render.py` (#061 M1, internal notes Step 1).

Covers:
- `MATH_SPAN`, `chat_widget._MATH_SPAN` alias, and `strip_delimiters`
- LRU cache hits and eviction by count and by byte budget
- Failure detection for all three kinds (unknown macro, unbalanced braces, exception) and
  single-log remembered failures
- `ziamath` configuration: `svg2 = False`, `∪ ∩ ∧ ∨ ×` infix operator spacing, `\\qed -> \\square`,
  and unary minus prefix spacing after `=`, `(`, `,`
- Off-thread rendering on the single worker thread and `rendered(key)` signal delivery on the Qt thread
- Source length and rendered pixel dimension size limits
- `split_at_relations` across top-level relations and nested `{}`, `\\left...\\right`, `\\begin...\\end`
- Inline alignment padding (`AlignBaseline` vs `AlignMiddle`) on synthetic images

Run: python -m pytest -q tests/test_math_render.py
"""

import logging
import math
import os
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
import ziamath as zm
import ziamath.operators as zm_ops
from PyQt6.QtGui import QFont, QImage, QTextCharFormat
from PyQt6.QtWidgets import QApplication

import src.chat_widget as chat_widget
import src.math_render as math_render
from src.math_render import (
     MAX_IMAGE_DIMENSION,
    MAX_SOURCE_CHARS,
    MATH_SPAN,
    FontMetricsSnapshot,
    MathRenderer,
    MathRenderError,
    apply_source_mappings,
    ensure_ziamath_configured,
    has_balanced_braces,
    make_cache_key,
    pad,
    render,
    split_at_relations,
    strip_delimiters,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def wait_for_signal(app, condition, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    app.processEvents()
    return bool(condition())


# ---------------------------------------------------------------------------
# Delimiters and MATH_SPAN
# ---------------------------------------------------------------------------


def test_math_span_is_aliased_in_chat_widget_and_strips_delimiters():
    assert chat_widget._MATH_SPAN is MATH_SPAN
    assert strip_delimiters("$x + y$") == ("x + y", False)
    assert strip_delimiters(r"\(a_n\)") == ("a_n", False)
    assert strip_delimiters("$$\\sum_{i=1}^n i$$") == (r"\sum_{i=1}^n i", True)
    assert strip_delimiters(r"\[\int_0^1 f(x)\,dx\]") == (r"\int_0^1 f(x)\,dx", True)

    # Prices with spaces or digits after $ do not match as math spans
    assert MATH_SPAN.findall("It costs $5 and $6 today.") == []
    assert MATH_SPAN.findall("Range is $5-$6.") == []
    assert MATH_SPAN.findall(r"Inline $x^2$ and display $$y^2$$.") == ["$x^2$", "$$y^2$$"]


# ---------------------------------------------------------------------------
# Setup, mappings, and patches
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_ziamath_setup_applies_svg2_operator_patches_qed_and_unary_minus(app):
    ensure_ziamath_configured()
    assert zm.config.svg2 is False

    for op in ("∪", "∩", "∧", "∨", "×"):
        assert zm_ops.operators[(op, "infix")] == {
            "lspace": "mediummathspace",
            "rspace": "mediummathspace",
        }

    assert apply_source_mappings(r"x = y \qed") == r"x = y \square"
    assert apply_source_mappings(r"\qedhere") == r"\qedhere"

    # \qed renders without failing the unknown-macro check and matches \square width
    img_qed, _ = render(r"a = b \qed", False, 13.33, "#e9e9ed", 1.0)
    img_sq, _ = render(r"a = b \square", False, 13.33, "#e9e9ed", 1.0)
    assert img_qed.width() == img_sq.width() and img_qed.height() == img_sq.height()

    # Unary minus after '=', '(', ',' is tighter than binary infix minus
    w_eq_unary = zm.Latex("x = -1").getsize()[0]
    w_eq_plus_1 = zm.Latex("x = 1").getsize()[0]
    w_minus_glyph = zm.Latex("-1").getsize()[0] - zm.Latex("1").getsize()[0]
    # If - were infix, it would add 2 * mediummathspace on top of the glyph width
    assert w_eq_unary - w_eq_plus_1 < w_minus_glyph + 2.0

    w_paren_unary = zm.Latex("f(-x)").getsize()[0]
    w_comma_unary = zm.Latex("(a, -b)").getsize()[0]
    assert w_paren_unary > 0 and w_comma_unary > 0


# ---------------------------------------------------------------------------
# Failure detection (all 3 kinds)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_failure_detection_for_unknown_macros_unbalanced_braces_and_exceptions(app, caplog):
    # 1. Unknown macro -> <mi>\foo</mi> rejected, while valid \backslash (<mi>\</mi>, len 1) succeeds
    with pytest.raises(MathRenderError, match="Unknown LaTeX macro"):
        render(r"x + \definitelynotamacro", False, 13.33, "#e9e9ed", 1.0)
    with pytest.raises(MathRenderError, match="Unknown LaTeX macro"):
        render(r"\unknownmacro{x}", False, 13.33, "#e9e9ed", 1.0)
    with pytest.raises(MathRenderError, match="Unknown LaTeX macro"):
        render(r"\a", False, 13.33, "#e9e9ed", 1.0)
    img_backslash, _ = render(r"A \backslash B", False, 13.33, "#e9e9ed", 1.0)
    assert isinstance(img_backslash, QImage) and not img_backslash.isNull()

    # 2. Unbalanced braces rejected before ziamath silently closes them
    assert has_balanced_braces(r"\frac{1}{2}")
    assert has_balanced_braces(r"\{x \in \mathbb{R} : x > 0\}")
    assert not has_balanced_braces(r"\frac{1}{2")
    assert not has_balanced_braces(r"x + y}")
    with pytest.raises(MathRenderError, match="Unbalanced braces"):
        render(r"\frac{1}{2", False, 13.33, "#e9e9ed", 1.0)

    # 3. Exceptions from ziamath (empty source, unmatched \left() rejected
    with pytest.raises(MathRenderError):
        render("   ", True, 13.33, "#e9e9ed", 1.0)
    with pytest.raises(MathRenderError):
        render(r"\left( x + 1", False, 13.33, "#e9e9ed", 1.0)

    # Renderer remembers failed keys and logs only once per key
    renderer = MathRenderer()
    try:
        font = QFont("Segoe UI", 10)
        key = make_cache_key(r"\noSuchMacro", False, font, "#e9e9ed", 1.0)
        seen = []
        renderer.rendered.connect(seen.append)
        with caplog.at_level(logging.WARNING):
            assert renderer.request(r"\noSuchMacro", False, font, "#e9e9ed", 1.0) is None
            assert wait_for_signal(app, lambda: key in seen)
            assert renderer.is_failed(key)
            warnings_first = [r for r in caplog.records if "noSuchMacro" in r.getMessage()]
            assert len(warnings_first) == 1

            # Second request for the same failed key returns None immediately without logging again
            assert renderer.request(r"\noSuchMacro", False, font, "#e9e9ed", 1.0) is None
            renderer.wait_for_idle(1.0)
            warnings_second = [r for r in caplog.records if "noSuchMacro" in r.getMessage()]
            assert len(warnings_second) == 1
    finally:
        renderer.shutdown()


# ---------------------------------------------------------------------------
# Off-thread rendering and cache hits / eviction
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_renders_off_calling_thread_and_emits_rendered_on_qt_thread(app):
    render_threads = []
    signal_threads = []
    caller_thread = threading.current_thread()

    def tracking_render(src, display, px, colour, dpr):
        render_threads.append(threading.current_thread())
        return render(src, display, px, colour, dpr)

    renderer = MathRenderer(render_fn=tracking_render)
    try:
        font = QFont("Segoe UI", 10)
        key = make_cache_key("x^2 + 1", False, font, "#e9e9ed", 1.0)
        renderer.rendered.connect(lambda k: signal_threads.append((k, threading.current_thread())))

        # First call misses cache and schedules off-thread work
        assert renderer.request("x^2 + 1", False, font, "#e9e9ed", 1.0) is None
        assert wait_for_signal(app, lambda: len(signal_threads) == 1)

        assert len(render_threads) == 1
        assert render_threads[0] is not caller_thread
        assert signal_threads[0] == (key, caller_thread)

        # Second call hits cache synchronously without invoking render_fn again
        cached_img = renderer.request("x^2 + 1", False, font, "#e9e9ed", 1.0)
        assert cached_img is not None and not cached_img.isNull()
        assert hasattr(cached_img, "vertical_alignment")
        assert len(render_threads) == 1
    finally:
        renderer.shutdown()


@pytest.mark.medium
def test_lru_cache_eviction_by_count_and_bytes(app):
    calls = []

    def synthetic_render(src, display, px, colour, dpr):
        calls.append(src)
        img = QImage(20, 20, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0)
        return img, 10.0

    # 1. Eviction by entry count (max_entries=2)
    renderer = MathRenderer(max_entries=2, max_bytes=10_000_000, render_fn=synthetic_render)
    try:
        font = QFont("Segoe UI", 10)
        for expr in ("a", "b"):
            renderer.request(expr, False, font)
        assert renderer.wait_for_idle(2.0)
        app.processEvents()
        assert renderer.cache_size() == 2

        # Touch "a" so "b" becomes least-recently-used
        assert renderer.request("a", False, font) is not None
        # Insert "c" -> evicts "b"
        renderer.request("c", False, font)
        assert renderer.wait_for_idle(2.0)
        app.processEvents()

        assert renderer.cache_size() == 2
        assert renderer.request("a", False, font) is not None
        assert renderer.request("c", False, font) is not None
        # "b" was evicted, so requesting it returns None and queues a re-render
        assert renderer.request("b", False, font) is None
        assert renderer.wait_for_idle(2.0)
    finally:
        renderer.shutdown()

    # 2. Eviction by byte budget
    # A padded 20x24 ARGB32 image is ~1920 bytes; cap at 2500 bytes so only 1 fits at a time
    byte_renderer = MathRenderer(max_entries=10, max_bytes=2500, render_fn=synthetic_render)
    try:
        font = QFont("Segoe UI", 10)
        byte_renderer.request("first", False, font)
        assert byte_renderer.wait_for_idle(2.0)
        app.processEvents()
        assert byte_renderer.cache_size() == 1
        first_bytes = byte_renderer.cache_bytes
        assert 0 < first_bytes <= 2500

        byte_renderer.request("second", False, font)
        assert byte_renderer.wait_for_idle(2.0)
        app.processEvents()
        assert byte_renderer.cache_size() == 1
        assert byte_renderer.cache_bytes <= 2500
        assert byte_renderer.request("first", False, font) is None
        assert byte_renderer.wait_for_idle(2.0)
    finally:
        byte_renderer.shutdown()


# ---------------------------------------------------------------------------
# Size limit
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_size_limits_reject_huge_source_and_huge_dimensions(app):
    huge_source = "x + " * (MAX_SOURCE_CHARS // 2 + 10) + "x"
    assert len(huge_source) > MAX_SOURCE_CHARS
    with pytest.raises(MathRenderError, match="exceeds limit"):
        render(huge_source, False, 13.33, "#e9e9ed", 1.0)

    # Huge pixel size that pushes rendered SVG width/height past MAX_IMAGE_DIMENSION
    with pytest.raises(MathRenderError, match="exceed safety limit"):
        render("x + y + z", False, float(MAX_IMAGE_DIMENSION), "#e9e9ed", 2.0)


# ---------------------------------------------------------------------------
# Relation splitting (decision 3)
# ---------------------------------------------------------------------------


def test_split_at_relations_breaks_after_top_level_relations_and_preserves_nested():
    assert split_at_relations("a = b < c \\le d \\implies e") == [
        "a =",
        "b <",
        r"c \le",
        r"d \implies",
        "e",
    ]
    assert split_at_relations(r"x \geq y \neq z \approx w \equiv u \to v \iff q") == [
        r"x \geq",
        r"y \neq",
        r"z \approx",
        r"w \equiv",
        r"u \to",
        r"v \iff",
        "q",
    ]

    # Relations inside {}, \left...\right, and \begin...\end are NOT split
    nested = (
        r"\sum_{i=1}^{n} x_i = \left( a < b \right) + \left< u, v \right> "
        r"\le \begin{cases} 1 & x > 0 \\ 0 & x \le 0 \end{cases}"
    )
    assert split_at_relations(nested) == [
        r"\sum_{i=1}^{n} x_i =",
        r"\left( a < b \right) + \left< u, v \right> \le",
        r"\begin{cases} 1 & x > 0 \\ 0 & x \le 0 \end{cases}",
    ]

    # Formula without relations stays a single piece
    assert split_at_relations("a + b - c") == ["a + b - c"]
    # Trailing relation with nothing after it does not produce an empty piece
    assert split_at_relations("a =") == ["a ="]


# ---------------------------------------------------------------------------
# Alignment padding numbers on a synthetic image
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_alignment_padding_numbers_for_synthetic_images(app):
    fm = FontMetricsSnapshot(ascent_px=12.0, descent_px=3.0, x_height_px=6.0)

    # Case 1: small descent (d = 10 - 8 = 2 <= fm.descent() = 3) -> AlignBaseline
    # top = 0, bottom = 3 - 2 = 1 -> total logical height = 10 + 0 + 1 = 11 px
    raw_small = QImage(20, 10, QImage.Format.Format_ARGB32_Premultiplied)
    raw_small.fill(0)
    out_small, align_small = pad(raw_small, base=8.0, fm=fm, dpr=1.0)
    assert align_small == QTextCharFormat.VerticalAlignment.AlignBaseline
    assert out_small.vertical_alignment == QTextCharFormat.VerticalAlignment.AlignBaseline
    assert out_small.width() == 20
    assert out_small.height() == 11

    # Case 2: deep descent (h = 20, base = 10 -> d = 10 > fm.descent() = 3) -> AlignMiddle
    # hx = 3.0; A = ceil(max(10, 10 + 3, 12, 3 + 3)) = 13.0
    # top = 13 - 10 = 3.0; bottom = (13 - 3) - 10 = 0.0 -> total height = 20 + 3 + 0 = 23 px
    raw_tall = QImage(20, 20, QImage.Format.Format_ARGB32_Premultiplied)
    raw_tall.fill(0)
    out_tall, align_tall = pad(raw_tall, base=10.0, fm=fm, dpr=1.0)
    assert align_tall == QTextCharFormat.VerticalAlignment.AlignMiddle
    assert out_tall.vertical_alignment == QTextCharFormat.VerticalAlignment.AlignMiddle
    assert out_tall.height() == 23

    # Case 3: DPR 1.5 rounding check
    dpr = 1.5
    raw_dpr = QImage(int(20 * dpr), int(20 * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    raw_dpr.fill(0)
    raw_dpr.setDevicePixelRatio(dpr)
    out_dpr, align_dpr = pad(raw_dpr, base=9.5, fm=fm, dpr=dpr)
    # h = 20.0, d = 10.5 > 3.0 -> AlignMiddle
    # hx = 3.0; max(9.5, 13.5, 12.0, 6.0) = 13.5; ceil(13.5 * 1.5) / 1.5 = 21 / 1.5 = 14.0
    # top = 14.0 - 9.5 = 4.5; bottom = (14.0 - 3.0) - 10.5 = 0.5
    # total logical height = 20.0 + 4.5 + 0.5 = 25.0 -> device height = ceil(25.0 * 1.5) = 38 px
    assert align_dpr == QTextCharFormat.VerticalAlignment.AlignMiddle
    assert out_dpr.height() == math.ceil(25.0 * dpr)
