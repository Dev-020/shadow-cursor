"""
What a math span is in Markdown text, and the longest formula the renderer accepts (#061 M1).

Qt-free on purpose: the renderer (`src/math_render.py`), the Chat bubble and the reading panel's
streaming text rules (`src/stream_text.py`, #063 MM4) all decide "is this a complete formula" with
this one pattern, so they can never disagree. `src/math_render.py` re-exports both names.
"""

from __future__ import annotations

import re

# $$...$$, \[...\], \(...\), and $...$ (one line, no space just inside either $, not followed
# immediately by a digit). Shared with chat_widget.py.
MATH_SPAN = re.compile(
    r"\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$[^\s$](?:[^$\n]*?[^\s$])?\$(?![0-9])"
)

# Safety limit: the renderer refuses a formula whose source is longer than this.
MAX_SOURCE_CHARS = 2000


def strip_delimiters(literal: str) -> tuple[str, bool]:
    """Return `(source, display)` with the outer math delimiters removed."""
    if literal.startswith("$$") and literal.endswith("$$") and len(literal) >= 4:
        return literal[2:-2].strip(), True
    if literal.startswith(r"\[") and literal.endswith(r"\]") and len(literal) >= 4:
        return literal[2:-2].strip(), True
    if literal.startswith(r"\(") and literal.endswith(r"\)") and len(literal) >= 4:
        return literal[2:-2].strip(), False
    if literal.startswith("$") and literal.endswith("$") and len(literal) >= 2:
        return literal[1:-1].strip(), False
    return literal.strip(), False

