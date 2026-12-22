"""
Rules for an answer that is still being written (#063 MM4, decisions 10 and 12). Pure functions on
text: no Qt, no I/O, so they can be tested exhaustively and used on any thread.

`streamable(text)` says how much of a growing answer may be shown. A formula is only shown once it
has closed, so a half-written `$x^2 + ...` never appears as LaTeX source: the text is cut at the
start of the first math span that has opened and might still close. It decides what a complete span
is with the renderer's own pattern (`src.math_span.MATH_SPAN`, which `src/math_render.py`
re-exports), so it cannot disagree with it. The renderer does not treat code fences specially
(its pattern runs over the whole text), and neither does this.

- An inline `$` closes on its own line only. Once a line break arrives without the closing `$`
  (or another `$` that cannot close it), it was not math and the text is released: "$5 and $10"
  is never held past its line.
- `$$`, `\\[` and `\\(` can span lines. One that has not closed after `MAX_SOURCE_CHARS` (2,000, the
  renderer's own limit) characters is released as plain text.
- A lone `$` or `\\` at the very end may be the start of `$$` or `\\[`, so it is held until the next
  character arrives. A finished inline `$...$` that ends the text is held for one more character,
  since the pattern does not count it as math when a digit follows.
- The final text of an answer is never passed through this: when the answer ends, an unclosed
  formula shows as plain text.

`split_chunks(text)` cuts a growing answer into blocks, so a view only ever redraws the last one:
sealed chunks (they never change as the text grows) and the live chunk (the tail).

- A chunk boundary is the first column of a line that follows a blank line, starts at the first
  column (no indent), is not a list item, and lies outside a code fence and outside a math span (a
  span still open at the end of the text counts: the boundary must be before it).
- A chunk is sealed at the first boundary after it holds `CHUNK_WORDS` words.
- **Stability:** `split_chunks(text + more)` returns the same sealed chunks, possibly followed by
  new ones; `"".join(sealed) + live == text`. A boundary's validity depends only on the text before
  it and on spans, fences and openers that cannot change once passed, which is what makes this so.
- Because a boundary is outside every fence and span, the state at the start of a chunk is empty:
  `split_chunks` on the live chunk alone returns the chunks `split_chunks` of the whole text would
  return after the sealed ones. A caller that keeps the sealed chunks can therefore pass only the
  tail, and the cost of an update does not depend on how long the answer is.
"""

from __future__ import annotations

import bisect
import re
from typing import List, Optional, Tuple

from src.math_span import MATH_SPAN, MAX_SOURCE_CHARS

# A chunk is sealed at the first boundary after this many words.
CHUNK_WORDS = 350

_OPENER = re.compile(r"[$\\]")
_LIST_ITEM = re.compile(r"(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def streamable(text: str) -> str:
    """The prefix of `text` that may be shown while the answer streams (decision 10): `text` cut at
    the start of the first math span that has opened and may still close. Everything else is kept.
    Only grows as `text` grows."""
    if not text:
        return ""
    n = len(text)
    pos = 0
    while True:
        found = _OPENER.search(text, pos)
        if found is None:
            return text
        o = found.start()
        match = MATH_SPAN.match(text, o)
        if match is not None:
            if text[o] == "$" and not text.startswith("$$", o) and match.end() == n:
                return text[:o]  # a digit after the closing $ would make it not math
            pos = match.end()
            continue
        if text[o] == "\\":
            if o + 1 >= n:
                return text[:o]  # may become \[ or \(
            if text[o + 1] in "[(":
                if n - o - 2 <= MAX_SOURCE_CHARS:
                    return text[:o]
                pos = o + 2  # too long for the renderer: plain text
            else:
                pos = o + 1
            continue
        if o + 1 >= n:
            return text[:o]  # a lone $ at the end may become $$ or the start of an inline span
        following = text[o + 1]
        if following == "$":
            if n - o - 2 <= MAX_SOURCE_CHARS:
                return text[:o]
            pos = o + 2
            continue
        if following.isspace():
            pos = o + 1  # a $ followed by a space opens nothing
            continue
        # An inline opener: it can only close on the next `$` of its own line.
        if text.find("\n", o + 1) < 0 and text.find("$", o + 1) < 0:
            return text[:o]
        pos = o + 1  # a line break, or a `$` that cannot close it, came first: not math


def split_chunks(text: str, chunk_words: Optional[int] = None) -> Tuple[List[str], str]:
    """`(sealed, live)` for `text` (decision 12). `chunk_words` overrides `CHUNK_WORDS`, for tests."""
    limit = CHUNK_WORDS if chunk_words is None else int(chunk_words)
    if not text:
        return [], ""
    spans = [(m.start(), m.end()) for m in MATH_SPAN.finditer(text)]
    span_starts = [s for s, _ in spans]
    cut = len(streamable(text))  # a boundary after a still-open span is inside it

    sealed: List[str] = []
    chunk_start = 0
    words = 0
    previous_blank = False
    fence: Optional[Tuple[str, int]] = None  # (character, length) of the open fence
    offset = 0
    for piece in text.split("\n"):
        start = offset
        offset += len(piece) + 1
        body = piece.rstrip("\r")
        blank = not body.strip()

        if (
            fence is None
            and previous_blank
            and not blank
            and body[0] not in " \t"
            and not _LIST_ITEM.match(body)
            and not (offset > len(text) and body.isdigit() and len(body) <= 9)
            and start > chunk_start
            and words >= limit
            and start <= cut
            and not _inside_span(spans, span_starts, start)
        ):
            sealed.append(text[chunk_start:start])
            chunk_start = start
            words = 0

        fence_match = _FENCE.match(body)
        if fence_match is not None:
            marks, rest = fence_match.group(1), fence_match.group(2)
            if fence is None:
                if marks[0] != "`" or "`" not in rest:  # a backtick fence's info string has none
                    fence = (marks[0], len(marks))
            elif marks[0] == fence[0] and len(marks) >= fence[1] and not rest.strip():
                fence = None

        words += len(body.split())
        previous_blank = blank
    return sealed, text[chunk_start:]


def _inside_span(spans: List[Tuple[int, int]], starts: List[int], position: int) -> bool:
    """True when `position` lies strictly inside a complete math span (a span may begin there)."""
    index = bisect.bisect_left(starts, position) - 1
    return index >= 0 and spans[index][0] < position < spans[index][1]
