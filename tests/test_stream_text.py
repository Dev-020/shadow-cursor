"""
#063 MM4 step 2: the rules for an answer that is still being written (`src/stream_text.py`):
`streamable` (what may be shown while formulas are open) and `split_chunks` (sealed chunks that never
change, plus a live one). Pure functions: no Qt, no display, no clock.

Run: python -m pytest -q tests/test_stream_text.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import stream_text
from src.math_span import MATH_SPAN, MAX_SOURCE_CHARS
from src.stream_text import CHUNK_WORDS, split_chunks, streamable


# ---- the module -----------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_module_is_qt_free_and_uses_the_renderers_own_pattern():
    code = ("import sys; import src.stream_text; "
            "bad = [m for m in sys.modules if m.split('.')[0].startswith(('PyQt', 'PySide'))]; "
            "sys.exit(1 if bad else 0)")
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    assert subprocess.run([sys.executable, "-c", code], cwd=root).returncode == 0

    from src import math_render
    assert stream_text.MATH_SPAN is math_render.MATH_SPAN is MATH_SPAN  # one pattern, so no disagreement
    assert stream_text.MAX_SOURCE_CHARS == math_render.MAX_SOURCE_CHARS == 2000
    assert CHUNK_WORDS == 350


def test_the_shared_pattern_still_finds_every_kind_of_span():
    """The pattern moved to `src/math_span.py` for MM4; it must find exactly what it always did."""
    text = r"A \(a\) and \[b\] and $c$ and $$d$$ and a price $5 and $6."
    assert MATH_SPAN.findall(text) == [r"\(a\)", r"\[b\]", "$c$", "$$d$$"]


# ---- streamable -----------------------------------------------------------------------------------


@pytest.mark.parametrize("text,shown", [
    ("The value $x^2 + ", "The value "),            # an open inline span is held, the text before it kept
    ("The value $x", "The value "),
    ("Then:\n\n$$\nx = y + ", "Then:\n\n"),          # an open display span
    ("Then \\[ a + b", "Then "),                    # an open \[
    ("Then \\(a + b", "Then "),                     # an open \(
    ("A $a$ and then $b", "A $a$ and then "),       # a closed span before it is passed
    ("A $$a$$ and then $$b", "A $$a$$ and then "),
])
def test_an_open_span_is_held_back_with_the_text_before_it_kept(text, shown):
    assert streamable(text) == shown


@pytest.mark.parametrize("text", [
    "The value $x^2$ is big",
    "Then:\n\n$$\nx = y\n$$\n\nDone",
    "Then \\[ a + b \\] done",
    "Then \\(a + b\\) done",
    "No math at all.",
    "",
])
def test_a_closed_span_is_passed(text):
    assert streamable(text) == text


def test_a_closed_inline_span_that_ends_the_text_waits_for_one_more_character():
    # "$x$5" is not math (a digit follows the closing $), so the span isn't safe until the next character
    assert streamable("A $x$") == "A "
    assert streamable("A $x$ ") == "A $x$ "
    assert streamable("A $x$5") == "A $x"  # not math: the second $ opens a new candidate, held to its line's end
    assert streamable("A $$x$$") == "A $$x$$"  # a display span doesn't care


@pytest.mark.parametrize("text", [
    "cost $\nnext line",              # a $ followed by a line break
    "cost $x\nnext line",             # an opened inline span whose line ended without a closing $
    "cost $ and $ again",             # a $ followed by a space opens nothing
    "pay $5 and $10 today\nmore",     # a price: released at the end of its line
    "pay $5 and $10 today.\r\nmore",
])
def test_an_inline_dollar_is_released_when_its_line_ends(text):
    assert streamable(text) == text


def test_a_price_is_held_no_longer_than_its_line():
    line = "It costs $5 and $10 today"
    assert streamable(line) == "It costs $5 and "  # on the line: held at the last $, which may still close
    assert streamable(line + "\nNext") == line + "\nNext"
    # the same inside a longer answer, where the text before the price is shown throughout
    assert streamable("Intro.\n\n" + line).startswith("Intro.\n\nIt costs $5 and ")
    assert streamable("Intro.\n\n" + line + "\n") == "Intro.\n\n" + line + "\n"


def test_a_lone_dollar_or_backslash_at_the_end_is_held_until_the_next_character():
    assert streamable("price $") == "price "
    assert streamable("price $ ") == "price $ "
    assert streamable("so \\") == "so "
    assert streamable("so \\ ") == "so \\ "
    assert streamable("path C:\\Users\\dev") == "path C:\\Users\\dev"  # a backslash that opens nothing


def test_a_delimiter_split_across_two_deltas_is_never_shown_half_written():
    # "$$" arrives as "$" then "$"; "\[" as "\" then "["
    assert streamable("x $") == "x "
    assert streamable("x $$") == "x "
    assert streamable("x \\") == "x "
    assert streamable("x \\[") == "x "


def test_a_display_span_that_never_closes_is_released_after_the_renderers_limit():
    for opener, name in (("$$", "dollars"), ("\\[", "bracket"), ("\\(", "paren")):
        held = "Intro. " + opener + "x" * MAX_SOURCE_CHARS
        assert len(held) - len("Intro. ") - len(opener) == MAX_SOURCE_CHARS
        assert streamable(held) == "Intro. ", name
        released = held + "x"
        assert streamable(released) == released, name  # 2,001 characters of source: plain text from here on


def test_a_display_formula_the_renderer_accepts_is_never_released_as_source():
    """A formula whose stripped source is <= MAX_SOURCE_CHARS is accepted by the renderer and never
    released as raw source mid-stream (#063 MM4 N2)."""
    source = "x" * MAX_SOURCE_CHARS
    final = "Then:\n\n$$" + source + "$$\n\nDone."
    [span] = MATH_SPAN.findall(final)
    assert len(span[2:-2]) <= MAX_SOURCE_CHARS
    opener = final.index("$$")
    for end in range(opener + 1, final.index("$$", opener + 2)):
        shown = streamable(final[:end])
        assert len(shown) <= opener, (
            f"at {end} characters the formula's source is shown as text ({len(shown) - opener} characters of it)"
        )


def test_text_inside_a_code_fence_follows_the_same_pattern_as_the_renderer():
    # the renderer's pattern runs over the whole text, fences included, so a formula in code is a formula
    assert streamable("```\nlet y = $x + 1") == "```\nlet y = "
    assert streamable("```\nlet y = $x + 1\n```") == "```\nlet y = $x + 1\n```"  # a line break released it
    assert streamable("```\nf = $a$ + $b$\n```") == "```\nf = $a$ + $b$\n```"


def test_streamable_never_shows_half_of_a_formula_and_only_ever_grows():
    doc = _answer(words=700)
    finals = [(m.start(), m.end()) for m in MATH_SPAN.finditer(doc)]
    assert len(finals) > 20
    previous = ""
    for k in range(len(doc) + 1):
        shown = streamable(doc[:k])
        assert doc[:k].startswith(shown)
        assert shown.startswith(previous), f"the shown text shrank at {k}"
        previous = shown
        cut = len(shown)
        assert not any(start < cut < end for start, end in finals), f"half a formula is shown at {k}"
    assert streamable(doc) == doc


# ---- split_chunks ---------------------------------------------------------------------------------


def test_chunks_are_cut_at_a_blank_line_then_a_first_column_line():
    assert split_chunks("a b\n\nc d", 1) == (["a b\n\n"], "c d")
    assert split_chunks("a b\nc d", 1) == ([], "a b\nc d")  # no blank line
    assert split_chunks("a b\n\n  indented\n\nlast", 1) == (["a b\n\n  indented\n\n"], "last")  # an indent isn't one
    assert split_chunks("a b\n\n\n\nc d", 1) == (["a b\n\n\n\n"], "c d")
    assert split_chunks("", 1) == ([], "") and split_chunks("one", 1) == ([], "one")


def test_a_chunk_is_sealed_only_after_it_reaches_the_word_limit():
    words = " ".join(["w"] * (CHUNK_WORDS - 1))
    assert split_chunks(words + "\n\nnext", None) == ([], words + "\n\nnext")  # 349 words
    words = " ".join(["w"] * CHUNK_WORDS)
    assert split_chunks(words + "\n\nnext") == ([words + "\n\n"], "next")  # 350
    # the first boundary after the limit, not the last
    text = words + "\n\nsecond paragraph\n\nthird"
    assert split_chunks(text) == ([words + "\n\n"], "second paragraph\n\nthird")


@pytest.mark.parametrize("item", ["- c", "* c", "+ c", "1. c", "23) c", "-\tc"])
def test_a_list_item_never_starts_a_chunk(item):
    assert split_chunks(f"a b\n\n{item}\n\nd", 1) == ([f"a b\n\n{item}\n\n"], "d")


@pytest.mark.parametrize("line", ["-5 degrees", "---", "#### Heading", "> quote", "**bold** start", "|a|b|", "1.5 is a number"])
def test_other_first_column_lines_can_start_a_chunk(line):
    assert split_chunks(f"a b\n\n{line}\n\nd", 1)[0][0] == "a b\n\n"


def test_a_list_with_blank_lines_between_items_and_nested_lines_stays_in_one_chunk():
    text = "Intro words\n\n- one\n\n  nested paragraph of item one\n\n    deeper\n\n- two\n\n3. three\n\nAfter the list"
    # no list item starts a chunk, so the list stays with the paragraph before it
    assert split_chunks(text, 1) == (["Intro words\n\n- one\n\n  nested paragraph of item one\n\n    deeper"
                                      "\n\n- two\n\n3. three\n\n"], "After the list")


def test_a_sealed_chunk_does_not_change_when_a_digit_becomes_a_numbered_item():
    """S5: A lone digit on the last line after a blank line is never sealed as a chunk boundary
    because it may become a numbered list item when '.' or ')' arrives (#063 MM4 S5)."""
    words = " ".join(f"w{i}" for i in range(360))
    text = words + ".\n\n1. first step\n\n2. second step\n"
    previous: list = []
    for end in range(1, len(text) + 1):
        sealed, _live = split_chunks(text[:end])
        assert sealed[:len(previous)] == previous, (
            f"the sealed chunks changed when the text grew to {text[end - 6:end]!r}"
        )
        previous = sealed


def test_a_loose_numbered_list_is_not_split_between_its_items():
    """S5: A loose numbered list whose stream paused after a digit on a new line is not split
    across views (#063 MM4 S5)."""
    para = " ".join(f"w{i}" for i in range(360)) + ".\n\n"
    text = para + "1. first step\n\n2"  # the stream stops between "2" and ". second step"
    sealed, _live = split_chunks(text)
    full_sealed, _ = split_chunks(text + ". second step\n")
    assert sealed == full_sealed, f"sealed {[s[-20:] for s in sealed]} vs {[s[-20:] for s in full_sealed]}"


def test_a_code_fence_is_never_split_even_with_blank_and_first_column_lines_inside():
    text = "Intro words\n\n```python\nx = 1\n\nprint(x)\n\n# a comment at the first column\n```\n\nafter"
    sealed, live = split_chunks(text, 1)
    assert sealed == ["Intro words\n\n", "```python\nx = 1\n\nprint(x)\n\n# a comment at the first column\n```\n\n"]
    assert live == "after"
    # a fence still open at the end of the text: nothing after its opener can be a boundary
    open_fence = "Intro words\n\n```\ncode\n\nmore code"
    assert split_chunks(open_fence, 1) == (["Intro words\n\n"], "```\ncode\n\nmore code")
    # a ~~~ fence and a longer closing fence
    tilde = "Intro words\n\n~~~\nx\n\ny\n~~~~\n\nafter"
    assert split_chunks(tilde, 1) == (["Intro words\n\n", "~~~\nx\n\ny\n~~~~\n\n"], "after")
    # a closing fence needs the same character: ``` doesn't close ~~~
    mixed = "Intro words\n\n~~~\nx\n```\n\ny\n"
    assert split_chunks(mixed, 1) == (["Intro words\n\n"], "~~~\nx\n```\n\ny\n")


def test_a_display_formula_is_never_split_but_a_chunk_may_start_with_one():
    text = "Intro words\n\n$$\nx = 1\n\ny = 2\n$$\n\nafter"
    assert split_chunks(text, 1) == (["Intro words\n\n", "$$\nx = 1\n\ny = 2\n$$\n\n"], "after")
    # still open at the end: no boundary inside it, whatever follows the blank line
    assert split_chunks("Intro words\n\n$$\nx = 1\n\ny", 1) == (["Intro words\n\n"], "$$\nx = 1\n\ny")
    assert split_chunks("Intro words\n\n\\[\nx\n\ny", 1)[0] == ["Intro words\n\n"]
    # an inline span that is open on its own line doesn't hold the next paragraph
    assert split_chunks("Intro words\n\nvalue $x\n\nnext", 1)[0] == ["Intro words\n\n", "value $x\n\n"]


def test_a_table_is_one_block():
    text = "Intro words\n\n| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n\nafter"
    assert split_chunks(text, 1) == (["Intro words\n\n", "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n\n"], "after")


def test_chunks_join_back_to_the_text_and_the_state_at_a_boundary_is_empty():
    doc = _answer(words=900)
    sealed, live = split_chunks(doc, 60)
    assert len(sealed) >= 5 and "".join(sealed) + live == doc
    # the live chunk alone, or any tail starting at a boundary, splits the same way as the whole
    for index in range(len(sealed)):
        tail = doc[sum(len(c) for c in sealed[:index]):]
        assert split_chunks(tail, 60) == (sealed[index:], live)


def test_sealed_chunks_are_stable_for_every_prefix_of_a_long_answer():
    doc = _answer(words=700)
    assert len(doc.split()) > 650
    limit = 45
    previous = []
    for k in range(len(doc) + 1):
        prefix = doc[:k]
        sealed, live = split_chunks(prefix, limit)
        assert "".join(sealed) + live == prefix
        assert sealed[:len(previous)] == previous, f"a sealed chunk changed at {k}"
        assert len(sealed) >= len(previous)
        previous = sealed
    assert len(previous) >= 8


def test_sealed_chunks_are_stable_with_the_real_limit_on_a_3000_word_answer():
    doc = _answer(words=3000)
    assert 2950 < len(doc.split()) < 3400 and len(MATH_SPAN.findall(doc)) >= 60
    previous = []
    # the text growing in order, in small steps and one character either side of every blank line:
    # each answer's sealed list extends the last, and the chunks join back to the text
    cuts = set(range(0, len(doc), 37)) | {len(doc)}
    cuts |= {m.end() + d for m in re.finditer(r"\n\n", doc) for d in (-1, 0, 1)}
    for k in sorted(c for c in cuts if 0 <= c <= len(doc)):
        sealed, live = split_chunks(doc[:k])
        assert "".join(sealed) + live == doc[:k]
        assert sealed[:len(previous)] == previous, f"a sealed chunk changed at {k}"
        previous = sealed
    assert len(previous) >= 6
    assert all(len(c.split()) >= CHUNK_WORDS for c in previous)
    assert all(len(c.split()) < CHUNK_WORDS + 160 for c in previous)  # cut at the first boundary after 350


def test_no_boundary_is_inside_a_fence_a_math_span_or_a_list_item_in_a_long_answer():
    doc = _answer(words=3000)
    blocks = _BLOCKS_OF[doc]
    sealed, _live = split_chunks(doc, 40)
    assert len(sealed) > 10
    position = 0
    for chunk in sealed:
        position += len(chunk)
        assert doc[position - 2:position] == "\n\n", position
        line = doc[position:].split("\n", 1)[0]
        assert line and line[0] not in " \t" and not re.match(r"(?:[-*+]|\d+[.)])\s", line), line
        assert not any(start < position < end for start, end in blocks), f"a boundary inside a block at {position}"
        assert len(chunk.split()) >= 40


# ---- a long, realistic answer, built here ---------------------------------------------------------

_WORDS = ("matrix vector eigenvalue basis kernel image rank trace norm inner product orthogonal subspace "
          "dimension linear map transform diagonal symmetric positive definite spectrum characteristic "
          "polynomial root multiplicity decomposition projection operator").split()

_BLOCKS_OF: dict = {}


def _sentence(seed: int, n: int = 14, math: bool = True) -> str:
    words = [_WORDS[(seed * 7 + i * 3) % len(_WORDS)] for i in range(n)]
    if math and seed % 2 == 0 and n > 3:
        words[3] = f"$a_{{{seed}}}$"
    if math and seed % 5 == 0 and n > 8:
        words[8] = f"\\(b^{seed}\\)"
    if seed % 11 == 0 and n > 6:
        words[5] = "$5 and $10"  # a price, which is not math
    return " ".join(words) + "."


def _paragraph(seed: int, sentences: int = 4) -> str:
    return " ".join(_sentence(seed * 10 + i) for i in range(sentences))


def _answer(words: int) -> str:
    """Headings, paragraphs with inline math, lists with blank lines between items and nested
    continuation lines, a fenced block with blank lines and first-column lines inside, display math
    across lines (with a blank line and a first-column line inside), a table and a quote, until about
    `words` words. Also records where the fences and display formulas are in `_BLOCKS_OF[text]`."""
    parts: list = []
    blocks: list = []
    position = 0
    count = 0

    def add(piece: str, block: bool = False) -> None:
        nonlocal position, count
        if block:
            blocks.append((position, position + len(piece)))
        parts.append(piece)
        position += len(piece)
        count += len(piece.split())

    n = 0
    while count < words:
        kind = n % 7
        if kind == 0:
            add(f"## Part {n // 7 + 1}: {_sentence(n, 5, False)}\n\n")
            add(_paragraph(n) + "\n\n")
        elif kind == 1:
            add(f"- {_sentence(n, 9)}\n\n  {_sentence(n + 1, 9)}\n\n- {_sentence(n + 2, 9)}\n\n"
                f"    nested: {_sentence(n + 3, 9)}\n\n- {_sentence(n + 4, 9)}\n\n")
            add(_paragraph(n + 5) + "\n\n")
        elif kind == 2:
            add("Here is a short program:\n\n")
            add(f"```python\ndef f_{n}(x):\n    return x\n\n# a comment at the first column\n\nprint(f_{n}(1))\n```\n\n", True)
            add(_paragraph(n + 6, 3) + "\n\n")
        elif kind == 3:
            add(f"So the result is\n\n")
            add(f"$$\nx_{n} = \\frac{{a}}{{b}}\n\n+ y_{n}\n$$\n\n", True)
            add(_paragraph(n + 7, 3) + "\n\n")
        elif kind == 4:
            add("| name | value |\n|---|---|\n| a | 1 |\n| b | 2 |\n\n")
            add(_paragraph(n + 8) + "\n\n")
        elif kind == 5:
            add(f"> {_sentence(n, 12)}\n\n")
            add(f"1. {_sentence(n + 1, 8)}\n2. {_sentence(n + 2, 8)}\n\n")
            add(_paragraph(n + 9) + "\n\n")
        else:
            add(f"\\[\nz_{n} = \\sum_i w_i\n\n= t\n\\]\n\n", True)
            add(_paragraph(n + 10, 5) + "\n\n")
        n += 1
    text = "".join(parts)
    _BLOCKS_OF[text] = blocks
    return text


def test_a_trailing_note_tag_is_never_shown_while_streaming():
    # #082 P2: the named tag is held back and removed like today's tags, an open quote included
    from src.pointing import hold_back_tags

    full = 'The save button is at the top.\n\n[NOTE at=600,655 text="Click ] here: $x$"] [MARKER at=1,2 label="a"]'
    shown_before = ""
    for k in range(len(full) + 1):
        shown = streamable(hold_back_tags(full[:k]))
        assert "[" not in shown.split("top.")[-1], (full[:k], shown)
        assert shown.startswith(shown_before), "the shown text only ever grows"
        shown_before = shown
    assert shown_before.rstrip() == "The save button is at the top."
