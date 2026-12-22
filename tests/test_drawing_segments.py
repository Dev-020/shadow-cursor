"""
Tests for text note and caption segment splitting (#081 A4a Decision 5).
Run: python -m pytest tests/test_drawing_segments.py
"""

import random
import string
import subprocess
import sys

from src.math_span import MAX_SOURCE_CHARS
from src.overlay.drawing.segments import (
    MathSegment,
    Segment,
    TextSegment,
    segment_original_text,
    split_segments,
)
import pytest


def test_split_segments_plain_text():
    text = "Hello world! This is plain text with no math."
    segs = split_segments(text)
    assert len(segs) == 1
    assert isinstance(segs[0], TextSegment)
    assert segs[0] == ("text", text)
    assert segs[0].kind == "text"
    assert segs[0].text == text
    assert segs[0].original_text == text
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_one_inline_formula():
    text = "The area is $A = \\pi r^2$."
    segs = split_segments(text)
    assert len(segs) == 3
    assert segs[0] == ("text", "The area is ")
    assert isinstance(segs[1], MathSegment)
    assert segs[1] == ("math", "A = \\pi r^2", False)
    assert segs[1].kind == "math"
    assert segs[1].source == "A = \\pi r^2"
    assert segs[1].display is False
    assert segs[1].original_text == "$A = \\pi r^2$"
    assert segs[2] == ("text", ".")
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_display_formula():
    text = "Before $$E = mc^2$$ after"
    segs = split_segments(text)
    assert len(segs) == 3
    assert segs[0] == ("text", "Before ")
    assert isinstance(segs[1], MathSegment)
    assert segs[1] == ("math", "E = mc^2", True)
    assert segs[1].display is True
    assert segs[1].original_text == "$$E = mc^2$$"
    assert segs[2] == ("text", " after")
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_currency_stays_text():
    # $5 and $10 does not match math span (digit follows second $)
    text = "It costs $5 and $10 for two items."
    segs = split_segments(text)
    assert len(segs) == 1
    assert isinstance(segs[0], TextSegment)
    assert segs[0].text == text
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_latex_parentheses_and_brackets():
    text = r"Inline \(x + y\) and display \[a^2 + b^2 = c^2\] here"
    segs = split_segments(text)
    assert len(segs) == 5
    assert segs[0] == ("text", "Inline ")
    assert segs[1] == ("math", "x + y", False)
    assert segs[1].display is False
    assert segs[1].original_text == r"\(x + y\)"
    assert segs[2] == ("text", " and display ")
    assert segs[3] == ("math", "a^2 + b^2 = c^2", True)
    assert segs[3].display is True
    assert segs[3].original_text == r"\[a^2 + b^2 = c^2\]"
    assert segs[4] == ("text", " here")
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_special_chars_in_formula():
    text = r"Check $\alpha + \#1 ? \beta \\ \gamma$ formula"
    segs = split_segments(text)
    assert len(segs) == 3
    assert segs[1] == ("math", r"\alpha + \#1 ? \beta \\ \gamma", False)
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_source_over_max_source_chars_stays_text():
    long_source = "x" * (MAX_SOURCE_CHARS + 1)
    text = f"start ${long_source}$ end"
    segs = split_segments(text)
    # The oversized formula is rejected and remains plain text
    assert all(isinstance(s, TextSegment) for s in segs)
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_more_than_max_formulas():
    # Only the first max_formulas formulas become MathSegment; later ones stay text
    text = "$f_1$ $f_2$ $f_3$ $f_4$"
    segs = split_segments(text, max_formulas=2)
    math_segs = [s for s in segs if isinstance(s, MathSegment)]
    assert len(math_segs) == 2
    assert math_segs[0].source == "f_1"
    assert math_segs[1].source == "f_2"
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_unbalanced_dollars():
    text = "An unbalanced $dollar sign here with no pair"
    segs = split_segments(text)
    assert len(segs) == 1
    assert isinstance(segs[0], TextSegment)
    assert segs[0].text == text
    assert "".join(s.original_text for s in segs) == text


def test_split_segments_empty_and_non_string():
    assert split_segments("") == ()
    assert split_segments(None) == ()
    assert split_segments(12345) == ()
    assert split_segments([]) == ()


def test_split_segments_round_trip_invariance():
    samples = [
        "",
        "Plain text without any math.",
        "$x$",
        "$$x$$",
        r"\(a\) and \[b\]",
        "$5 and $10",
        "A $b$ C $d$ E",
        "Edge: $$$x$$$",
        "\\$ escaped dollar $y$",
        "Multi\nline $x\ny$ broken",
    ]
    for s in samples:
        segs = split_segments(s)
        reconstructed = "".join(segment_original_text(seg) for seg in segs)
        assert reconstructed == s


def test_split_segments_fuzz_never_raises():
    rng = random.Random(42)
    chars = string.ascii_letters + string.digits + "$#?\\{}[]() \t\n\r"
    for _ in range(500):
        length = rng.randint(0, 100)
        s = "".join(rng.choice(chars) for _ in range(length))
        max_f = rng.randint(-2, 10)
        segs = split_segments(s, max_formulas=max_f)
        assert isinstance(segs, tuple)
        assert "".join(s_item.original_text for s_item in segs) == s


@pytest.mark.medium
def test_importing_segments_loads_no_qt():
    code = (
        "import sys; import src.overlay.drawing.segments; "
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('PyQt6', 'PyQt5', 'PySide6', 'PySide2')); "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
