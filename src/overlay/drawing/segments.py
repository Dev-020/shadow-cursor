"""
Text note and caption math/text segment splitting (#081 A4a).

Pure Python, Qt-free: splits text using `src.math_span.MATH_SPAN` into
("text", text) and ("math", source, display) segments.
"""

from __future__ import annotations

from typing import Any, List, Optional, Tuple, Union

from src.math_span import MATH_SPAN, MAX_SOURCE_CHARS, strip_delimiters


class TextSegment(tuple):
    """A plain text segment: ('text', text)."""

    def __new__(cls, text: str, raw: Optional[str] = None):
        inst = super().__new__(cls, ("text", text))
        inst._raw = text if raw is None else raw
        return inst

    @property
    def kind(self) -> str:
        return "text"

    @property
    def text(self) -> str:
        return self[1]

    @property
    def original_text(self) -> str:
        return self._raw

    @property
    def raw(self) -> str:
        return self._raw

    def __repr__(self) -> str:
        return f"TextSegment({self.text!r})"


class MathSegment(tuple):
    """A math formula segment: ('math', source, display)."""

    def __new__(cls, source: str, display: bool, raw: Optional[str] = None):
        inst = super().__new__(cls, ("math", source, display))
        inst._raw = raw if raw is not None else (f"$${source}$$" if display else f"${source}$")
        return inst

    @property
    def kind(self) -> str:
        return "math"

    @property
    def source(self) -> str:
        return self[1]

    @property
    def display(self) -> bool:
        return self[2]

    @property
    def original_text(self) -> str:
        return self._raw

    @property
    def raw(self) -> str:
        return self._raw

    def __repr__(self) -> str:
        return f"MathSegment(source={self.source!r}, display={self.display!r})"


Segment = Union[TextSegment, MathSegment]


def segment_original_text(seg: Any) -> str:
    """Return the original raw text of a segment."""
    if hasattr(seg, "original_text"):
        return seg.original_text
    if hasattr(seg, "raw"):
        return seg.raw
    if isinstance(seg, tuple) and len(seg) >= 2:
        if seg[0] == "math":
            return f"$${seg[1]}$$" if len(seg) > 2 and seg[2] else f"${seg[1]}$"
        return seg[1]
    return str(seg)


def split_segments(text: Any, max_formulas: int = 8) -> Tuple[Segment, ...]:
    """
    Splits `text` with `MATH_SPAN` into TextSegment and MathSegment instances.
    Total: any input gives a tuple of segments, never raises.
    A source longer than `MAX_SOURCE_CHARS` or past `max_formulas` stays as text with delimiters.
    "".join of the segments' original texts restores the input.
    """
    if not isinstance(text, str) or not text:
        return ()

    if not isinstance(max_formulas, int) or max_formulas < 0:
        max_formulas = 0

    segments: List[Segment] = []
    last_end = 0
    formula_count = 0

    for match in MATH_SPAN.finditer(text):
        start, end = match.span()
        raw = match.group(0)
        source, display = strip_delimiters(raw)

        if len(source) <= MAX_SOURCE_CHARS and formula_count < max_formulas:
            if start > last_end:
                plain = text[last_end:start]
                segments.append(TextSegment(plain, plain))
            segments.append(MathSegment(source, display, raw))
            formula_count += 1
            last_end = end

    if last_end < len(text):
        plain = text[last_end:]
        segments.append(TextSegment(plain, plain))

    return tuple(segments)
