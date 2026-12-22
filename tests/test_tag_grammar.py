"""
Unit tests for the tag grammar and registry (src/tag_grammar.py, #082 P2) as used through
src/pointing.py's parse_reply_tags and hold_back_tags.
Run: python -m pytest tests/test_tag_grammar.py
"""

import ast
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import tag_grammar, theme
from src.pointing import hold_back_tags, parse_reply_tags
from src.tag_grammar import ItemStyle, NoteTag


def _imports(module):
    """Every module `module`'s source imports, as dotted names; `from a import b` counts as `a.b`."""
    tree = ast.parse(open(module.__file__, encoding="utf-8").read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import would slip past these checks"
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    return imported


def _qt_or_src(imported):
    return {name for name in imported if name.split(".")[0] in {"PyQt6", "src"}}


def test_the_module_is_qt_and_config_free():
    # #136 step E: src.theme (generated constants) is the one module of the app it may import.
    assert _qt_or_src(_imports(tag_grammar)) == {"src.theme"}


def test_the_theme_it_imports_is_itself_qt_and_src_free():
    assert _qt_or_src(_imports(theme)) == set()


# ---- every tag in both forms -------------------------------------------------------------------

def test_point_in_both_forms():
    assert parse_reply_tags("Here. [POINT:600,655:Save]").point == (600, 655, "Save")
    assert parse_reply_tags('Here. [POINT at=600,655 label="Save"]').point == (600, 655, "Save")
    assert parse_reply_tags("Here. [POINT at=600,655]").point == (600, 655, "")


def test_named_point_without_at_is_malformed_not_none():
    tags = parse_reply_tags('Here. [POINT label="Save"]')
    assert tags.point is None and tags.found_tag and tags.display_text == "Here."


def test_marker_in_both_forms_and_with_colour_and_lifetime():
    assert parse_reply_tags("x [MARKER:1,2:a]").markers == [(1, 2, "a")]
    tags = parse_reply_tags('x [MARKER at=1,2 label="a" color=red for=30]')
    assert tags.markers == [(1, 2, "a")]
    assert tags.marker_styles == [ItemStyle("red", 30)]
    assert parse_reply_tags("x [MARKER:1,2:a]").marker_styles == [ItemStyle(None, None)]


def test_highlight_in_both_forms_needs_a_positive_box():
    assert parse_reply_tags("x [HIGHLIGHT:0,600,300,180:Menu]").highlights == [(0, 600, 300, 180, "Menu")]
    tags = parse_reply_tags('x [HIGHLIGHT box=0,600,300,180 label="Menu" color=#12AB34]')
    assert tags.highlights == [(0, 600, 300, 180, "Menu")]
    assert tags.highlight_styles == [ItemStyle("#12AB34", None)]
    for bad in ("[HIGHLIGHT box=1,2,0,5]", "[HIGHLIGHT box=1,2,3]", "[HIGHLIGHT at=1,2,3,4]"):
        tags = parse_reply_tags("x " + bad)
        assert tags.highlights == [] and tags.display_text == "x", bad


def test_caption_in_both_forms_with_a_lifetime():
    assert parse_reply_tags("x [CAPTION:Click Start]").caption == "Click Start"
    tags = parse_reply_tags('x [CAPTION text="Click Start" for=40]')
    assert tags.caption == "Click Start" and tags.caption_seconds == 40
    assert parse_reply_tags('x [CAPTION text=""]').caption is None
    assert parse_reply_tags("x [CAPTION]").caption is None


def test_clear_card_deeper_elevate_keep_their_form():
    tags = parse_reply_tags("x [CLEAR]", allow_card=True)
    assert tags.clear and tags.display_text == "x"
    assert parse_reply_tags("x [CARD:one line]", allow_card=True).card == "one line"
    assert parse_reply_tags("x [DEEPER]", allow_deeper=True).deeper
    assert parse_reply_tags("x [ELEVATE]", allow_elevation=True).elevate
    for named in ("[CLEAR now=1]", "[CARD text=\"a\"]"):
        tags = parse_reply_tags("x " + named, allow_card=True)
        assert not tags.found_tag and tags.display_text == "x " + named


def test_note_needs_at_and_text_and_has_no_positional_form():
    tags = parse_reply_tags('See. [NOTE at=600,655 text="Open this"]')
    assert tags.notes == [NoteTag(600, 655, "Open this", None, "auto", None)]
    assert tags.display_text == "See." and tags.found_tag
    for bad in ('[NOTE at=1,2]', '[NOTE text="a"]', '[NOTE at=1,2 text=""]', '[NOTE at=1,2 text="  "]',
                '[NOTE at=a,2 text="x"]', '[NOTE at=1,2,3 text="x"]'):
        tags = parse_reply_tags("See. " + bad)
        assert tags.notes == [] and tags.display_text == "See." and tags.found_tag, bad
    positional = parse_reply_tags("See. [NOTE:1,2:hello]")
    assert not positional.found_tag and positional.display_text == "See. [NOTE:1,2:hello]"


def test_note_options():
    tags = parse_reply_tags('x [NOTE at=1,2 text="a" color=red for=30 style=plate]')
    assert tags.notes == [NoteTag(1, 2, "a", "red", "plate", 30)]
    tags = parse_reply_tags('x [NOTE at=1,2 text="a" style=bogus color=chartreuse for=soon]')
    assert tags.notes == [NoteTag(1, 2, "a", None, "auto", None)]
    assert parse_reply_tags('x [NOTE at=1,2 text="a" style=OUTLINE]').notes[0].style == "outline"


# ---- quotes and text --------------------------------------------------------------------------

def test_quotes_decide_where_a_tag_ends():
    tags = parse_reply_tags('Done. [NOTE at=1,2 text="a ] b : c $x$"] [POINT:3,4:p]')
    assert tags.notes[0].text == "a ] b : c $x$"
    assert tags.point == (3, 4, "p") and tags.display_text == "Done."


def test_escaped_quote_and_backslash_and_latex_survive():
    tags = parse_reply_tags(r'Done. [NOTE at=1,2 text="say \"hi\" \\ \frac{1}{2} $\alpha$"]')
    assert tags.notes[0].text == 'say "hi" \\ \\frac{1}{2} $\\alpha$'


def test_an_unterminated_quote_is_malformed_and_removed():
    tags = parse_reply_tags('Done. [NOTE at=1,2 text="never closed]')
    assert tags.notes == [] and tags.display_text == "Done." and tags.found_tag
    # the next tag is still read
    tags = parse_reply_tags('Done. [NOTE at=1,2 text="never closed] [POINT:3,4:p]')
    assert tags.notes == [] and tags.point == (3, 4, "p") and tags.display_text == "Done."
    # no closing bracket at all: not a tag
    text = 'Done. [NOTE at=1,2 text="never closed'
    assert parse_reply_tags(text).display_text == text


def test_unknown_keys_are_ignored_and_bad_syntax_drops_the_tag():
    tags = parse_reply_tags('x [NOTE at=1,2 text="a" size=big]')
    assert tags.notes == [NoteTag(1, 2, "a", None, "auto", None)]
    for bad in ('[NOTE at=1,2 text="a" junk]', '[NOTE at=1,2 text="a"x]',
                '[NOTE at= text="a"]'):
        tags = parse_reply_tags("x " + bad)
        assert tags.notes == [] and tags.display_text == "x", bad


def test_key_case_and_name_case_are_lenient_values_are_not():
    assert parse_reply_tags('x [note AT=1,2 TEXT="a"]').notes[0].text == "a"


@pytest.mark.parametrize("value, expected", [
    ("30", 30), ("2.5", 2.5), ("0", None), ("-3", None), ("soon", None), ("30s", None), ("nan", None), ("inf", None),
])
def test_for_parses_a_positive_number_else_nothing(value, expected):
    tags = parse_reply_tags(f"x [MARKER at=1,2 for={value}]")
    assert tags.markers == [(1, 2, "")]
    assert tags.marker_styles[0].seconds == expected


@pytest.mark.parametrize("value, resolved", [
    ("red", "#EF4444"), ("RED", "#EF4444"), ("grey", "#6B7280"), ("gray", "#6B7280"), ("#12ab34", "#12AB34"),
    ("#fff", None), ("#12ab3", None), ("chartreuse", None), ("", None),
])
def test_resolve_color(value, resolved):
    assert tag_grammar.resolve_color(value) == resolved


def test_every_named_colour_resolves_to_a_hex():
    assert set(tag_grammar.NAMED_COLORS) == {"red", "orange", "yellow", "green", "blue", "purple", "pink",
                                             "white", "black", "gray", "grey"}
    for hex_color in tag_grammar.NAMED_COLORS.values():
        assert len(hex_color) == 7 and hex_color.startswith("#")


def test_a_bad_colour_is_ignored_silently():
    tags = parse_reply_tags("x [MARKER at=1,2 color=chartreuse]")
    assert tags.markers == [(1, 2, "")] and tags.marker_styles == [ItemStyle(None, None)]


# ---- where tags count ---------------------------------------------------------------------------

def test_a_tag_quoted_mid_sentence_stays_text():
    for reply in ('Write [NOTE at=1,2 text="x"] to add one.', 'Use [POINT at=1,2] for that, then stop.'):
        tags = parse_reply_tags(reply)
        assert not tags.found_tag and tags.display_text == reply


def test_a_leading_clear_is_honoured_with_named_tags():
    tags = parse_reply_tags('[CLEAR] Look here. [NOTE at=1,2 text="x"]')
    assert tags.clear and tags.display_text == "Look here." and len(tags.notes) == 1


def test_mixed_positional_and_named_tags_in_one_block():
    reply = ('Open Start.\n\n[CLEAR] [MARKER:10,780:1. Open Start] [MARKER at=60,700 label="2. Settings" color=blue]\n'
             '[HIGHLIGHT box=0,600,300,180 label="Menu"] [NOTE at=5,6 text="hint"] [CAPTION:Go] '
             '[POINT at=10,780 label="Start"]')
    tags = parse_reply_tags(reply)
    assert tags.display_text == "Open Start."
    assert tags.clear and tags.markers == [(10, 780, "1. Open Start"), (60, 700, "2. Settings")]
    assert tags.marker_styles == [ItemStyle(None, None), ItemStyle("blue", None)]
    assert tags.highlights == [(0, 600, 300, 180, "Menu")]
    assert tags.notes == [NoteTag(5, 6, "hint")]
    assert tags.caption == "Go" and tags.point == (10, 780, "Start")
    assert tags.drawing_order == [("marker", 0), ("marker", 1), ("highlight", 0), ("note", 0)]


def test_arrow_and_path_parse_in_named_form():
    # bare tags:
    arrow = parse_reply_tags("See. [ARROW from=1,2 to=3,4]")
    assert arrow.arrows == [(1, 2, 3, 4, "")]
    assert arrow.arrow_styles == [ItemStyle(None, None)]
    assert arrow.found_tag and arrow.display_text == "See."

    path = parse_reply_tags("See. [PATH points=1,2;3,4]")
    assert path.paths == [(((1, 2), (3, 4)), "")]
    assert path.path_styles == [ItemStyle(None, None)]
    assert path.found_tag and path.display_text == "See."

    # with label, colour, lifetime:
    tags = parse_reply_tags('See. [ARROW from=1,2 to=3,4 label="save" color=red for=30]')
    assert tags.arrows == [(1, 2, 3, 4, "save")]
    assert tags.arrow_styles == [ItemStyle("red", 30)]

    tags = parse_reply_tags('See. [PATH points=1,2;3,4;5,6 label="track" color=#12AB34 for=15.5]')
    assert tags.paths == [(((1, 2), (3, 4), (5, 6)), "track")]
    assert tags.path_styles == [ItemStyle("#12AB34", 15.5)]

    # key order free:
    tags = parse_reply_tags('See. [ARROW for=10 color=blue to=3,4 label="rev" from=1,2]')
    assert tags.arrows == [(1, 2, 3, 4, "rev")]
    assert tags.arrow_styles == [ItemStyle("blue", 10)]

    tags = parse_reply_tags('See. [PATH color=green label="loop" for=5 points=1,2;3,4]')
    assert tags.paths == [(((1, 2), (3, 4)), "loop")]
    assert tags.path_styles == [ItemStyle("green", 5)]

    # any case of the name and keys:
    tags = parse_reply_tags('See. [arrow FROM=1,2 TO=3,4 LABEL="go"] [Path POINTS=1,2;3,4]')
    assert tags.arrows == [(1, 2, 3, 4, "go")]
    assert tags.paths == [(((1, 2), (3, 4)), "")]


def test_path_points_count():
    tags2 = parse_reply_tags("Route. [PATH points=10,20;30,40]")
    assert tags2.paths == [(((10, 20), (30, 40)), "")]

    tags3 = parse_reply_tags("Route. [PATH points=1,2;3,4;5,6]")
    assert tags3.paths == [(((1, 2), (3, 4), (5, 6)), "")]

    pairs_str = ";".join(f"{i},{i * 2}" for i in range(70))
    expected_70 = tuple((i, i * 2) for i in range(70))
    tags70 = parse_reply_tags(f"Route. [PATH points={pairs_str}]")
    assert tags70.paths == [(expected_70, "")]


def test_arrow_and_path_malformed_and_dropped():
    # missing required keys:
    for bad in (
        '[ARROW to=3,4]',
        '[ARROW from=1,2]',
        '[ARROW label="only label"]',
        '[PATH label="only label"]',
        # one pair:
        '[PATH points=1,2]',
        # pair of three numbers:
        '[PATH points=1,2,3;4,5]',
        # negative or decimal numbers:
        '[ARROW from=-1,2 to=3,4]',
        '[ARROW from=1,-2 to=3,4]',
        '[ARROW from=1.5,2 to=3,4]',
        '[ARROW from=1,2 to=3.5,4]',
        '[PATH points=1,-2;3,4]',
        '[PATH points=1.5,2;3,4]',
        # space after semicolon ends bare word:
        '[PATH points=1,2; 3,4]',
        # bare tags:
        '[ARROW]',
        '[PATH]',
    ):
        tags = parse_reply_tags("See. " + bad)
        assert tags.arrows == [] and tags.paths == [] and tags.display_text == "See." and tags.found_tag, bad

    # positional form is not supported: never acted on, stays text (like [NOTE:...])
    for positional_tag in ('[ARROW:1,2,3,4:Save]', '[ARROW:1,2:3,4]', '[PATH:1,2;3,4:Route]'):
        reply = "See. " + positional_tag
        tags = parse_reply_tags(reply)
        assert not tags.found_tag and tags.display_text == reply
        assert tags.arrows == [] and tags.paths == []


def test_arrow_and_path_mid_sentence_stays_text():
    for reply in (
        'Use [ARROW from=1,2 to=3,4] to link them, then continue.',
        'Follow [PATH points=1,2;3,4 label="path"] to proceed.',
    ):
        tags = parse_reply_tags(reply)
        assert not tags.found_tag and tags.display_text == reply
        assert tags.arrows == [] and tags.paths == []


def test_a_flag_gated_tag_without_its_flag_stops_the_scan():
    reply = 'Short. [NOTE at=1,2 text="a"] [DEEPER]'
    off = parse_reply_tags(reply)
    assert not off.found_tag and off.display_text == reply
    on = parse_reply_tags(reply, allow_deeper=True)
    assert on.deeper and len(on.notes) == 1 and on.display_text == "Short."


# ---- streaming ------------------------------------------------------------------------------------

NOTE_TAG = '[NOTE at=600,655 text="check ] this: $[a]$"]'


def test_every_prefix_of_an_answer_ending_in_a_note_shows_no_tag():
    from src.stream_text import streamable
    full = f"Here is the answer.\n\n{NOTE_TAG}"
    for k in range(len(full) + 1):
        shown = streamable(hold_back_tags(full[:k]))
        assert "[N" not in shown and "[n" not in shown and "NOTE" not in shown and "at=" not in shown, (full[:k], shown)
        assert full[:k].startswith(shown.rstrip("\n").rstrip()) or shown == ""


def test_an_open_quote_holds_the_tag_until_it_closes():
    assert hold_back_tags('Hi [NOTE at=1,2 text="a ] still open') == "Hi "
    assert hold_back_tags('Hi [NOTE at=1,2 text="a \\" ] still open') == "Hi "
    assert hold_back_tags('Hi [NOTE at=1,2 text="a"') == "Hi "


def test_a_complete_trailing_block_is_removed():
    assert hold_back_tags(f"Hi. {NOTE_TAG} [POINT at=1,2]") == "Hi. "
    assert hold_back_tags(f"Hi. {NOTE_TAG} [CLEAR]") == "Hi. "


def test_brackets_that_cannot_become_a_tag_are_never_held():
    for text in ("Visit [the website](https://example.com) now.", "As shown [1], it holds.",
                 "Range [0, 100] is valid.", "The set [x = 1 and more", "Use [ARROW from=1,2 to=3,4] for that.",
                 'A [NOTE:1,2:x] positional note.'):
        assert hold_back_tags(text) == text, text


def test_a_partial_name_is_held_only_when_it_is_a_registered_prefix():
    assert hold_back_tags("Hi [NO") == "Hi "
    assert hold_back_tags("Hi [NOTE") == "Hi "
    assert hold_back_tags("Hi [NOTE ") == "Hi "
    assert hold_back_tags("Hi [POINT at=1,") == "Hi "
    assert hold_back_tags("Hi [NOTES") == "Hi [NOTES"
    assert hold_back_tags("Hi [XY") == "Hi [XY"


def test_a_mid_text_tag_with_text_after_it_is_not_removed():
    text = 'Use [NOTE at=1,2 text="x"] to add a note.'
    assert hold_back_tags(text) == text


def test_arrow_and_path_streaming_hold_and_release():
    assert hold_back_tags("Look. [ARROW from=10,20 to=") == "Look. "
    assert hold_back_tags("Look. [PATH points=1,2;3,") == "Look. "
    assert hold_back_tags('Look. [ARROW from=10,20 to=30,40 label="open') == "Look. "
    assert hold_back_tags('Look. [PATH points=1,2;3,4 label="open') == "Look. "

    # Releases complete tag: trailing tag removed while streaming, parsed on finish
    stream_held = hold_back_tags("Look. [ARROW from=10,20 to=30,40]")
    assert stream_held == "Look. "
    parsed = parse_reply_tags("Look. [ARROW from=10,20 to=30,40]")
    assert parsed.display_text == "Look." and parsed.arrows == [(10, 20, 30, 40, "")]


# ---- the rule texts come from the registry (#082 P2, decision 8) ----------------------------------
# Copied from main (245ea5d) before the registry replaced the hand-written strings. Only the NOTE
# lines are added; every other byte stays.

TODAYS_REPLY_RULES = (
    '- Reply in one or two short, plain sentences. Write math in LaTeX: `$…$` inline, `$$…$$` for display. No other formatting.\n'
    '- Then end the reply with one or more tags. Coordinates are integer pixels in the screenshot, origin top-left:\n'
    '  [POINT:x,y:label] fly the cursor to the one thing the user should look at (1-3 word label). Only one [POINT] per reply is used.\n'
    '  [MARKER:x,y:label] a labelled pin. Use several in one reply for multi-step instructions (labels like "1. Open Start") or when the user asks about several things at once.\n'
    '  [HIGHLIGHT:x,y,width,height:label] a box around a larger area such as a panel, dialog or section; several are allowed in one reply.\n'
    '  [CAPTION:text] a short banner at the top of the screen for an instruction worth keeping visible; it must add something your sentence does not say, never repeat it.\n'
    '  [CLEAR] remove earlier pins, highlights and banners. Put it first among the tags at the end, never at the start of the reply.\n'
    '- When the user asks about more than one thing, mark all of them in this reply with [MARKER] or [HIGHLIGHT] tags instead of asking them to ask again.\n'
    '- Use only the tags that genuinely help. If none apply, end with [POINT:none].'
)

TODAYS_MIDDLEMAN_PARAGRAPH_CLAUDE = (
    "You can point at and mark things on the user's screen by ending your answer with tags. Coordinates refer to the latest screenshot of the question (the last `look`, else the one sent with it). Coordinates are integer pixels in the screenshot, origin top-left:\n"
    '  [POINT:x,y:label] fly the cursor to the one thing the user should look at (1-3 word label). Only one [POINT] per reply is used.\n'
    '  [MARKER:x,y:label] a labelled pin. Use several in one reply for multi-step instructions (labels like "1. Open Start") or when the user asks about several things at once.\n'
    '  [HIGHLIGHT:x,y,width,height:label] a box around a larger area such as a panel, dialog or section; several are allowed in one reply.\n'
    '  [CAPTION:text] a short banner at the top of the screen for an instruction worth keeping visible; it must add something your sentence does not say, never repeat it.\n'
    '  [CLEAR] remove earlier pins, highlights and banners. Put it first among the tags at the end, never at the start of the reply.\n'
    '  [CARD:one sentence] a one-line takeaway worth showing by the cursor.\n'
    'Tags go at the very end of the answer, and only when they help.'
)

TODAYS_MIDDLEMAN_PARAGRAPH_AGY = (
    "You can point at and mark things on the user's screen by ending your answer with tags. Coordinates refer to the latest screenshot of the question (the last `look`, else the one sent with it). Coordinates are integers from 0 to 1000 relative to the screenshot: x=0 left edge, x=1000 right edge, y=0 top edge, y=1000 bottom edge (width and height on the same 0-1000 scale):\n"
    '  [POINT:x,y:label] fly the cursor to the one thing the user should look at (1-3 word label). Only one [POINT] per reply is used.\n'
    '  [MARKER:x,y:label] a labelled pin. Use several in one reply for multi-step instructions (labels like "1. Open Start") or when the user asks about several things at once.\n'
    '  [HIGHLIGHT:x,y,width,height:label] a box around a larger area such as a panel, dialog or section; several are allowed in one reply.\n'
    '  [CAPTION:text] a short banner at the top of the screen for an instruction worth keeping visible; it must add something your sentence does not say, never repeat it.\n'
    '  [CLEAR] remove earlier pins, highlights and banners. Put it first among the tags at the end, never at the start of the reply.\n'
    '  [CARD:one sentence] a one-line takeaway worth showing by the cursor.\n'
    'Tags go at the very end of the answer, and only when they help.'
)


ARROW_LINE = ('  [ARROW from=x1,y1 to=x2,y2 label="..."] an arrow from the first point to the second '
              '(1-3 word label), for when one thing leads to another.\n')
PATH_LINE = ('  [PATH points=x1,y1;x2,y2;x3,y3 label="..."] a line through two or more points, in the order '
             'given, such as a route or a sequence; end where you started for a closed shape.\n')
NOTE_LINE = ('  [NOTE at=x,y text="..."] a short note placed at that point; the text is shown exactly as you write it. '
             'Write \\" for a quote inside the text.\n')
NOTE_OPTIONS_LINE = ('  Add color=red and for=30 (a colour name, a lifetime in seconds) inside an [ARROW], [PATH] or [NOTE] '
                     'only when the user asks for them; otherwise leave both out.')
AGY_ORDER_SENTENCE = "In every pair of numbers x comes before y, unlike Gemini's own [ymin, xmin, ymax, xmax] boxes."
CAPTION_LINE_START = "  [CAPTION:text]"
PIXEL_SENTENCE = "Coordinates are integer pixels in the screenshot, origin top-left:"
GRID_SENTENCE = (
    "Coordinates are integers from 0 to 1000 relative to the screenshot: x=0 left edge, x=1000 right edge, "
    "y=0 top edge, y=1000 bottom edge (width and height on the same 0-1000 scale):"
)


def _with_note_lines(text, *, grid, before_marker="  [CLEAR]"):
    """`text` (today's rules) with the ARROW, PATH, NOTE and options lines inserted just before the [CLEAR] line, i.e. after [CAPTION]."""
    options = NOTE_OPTIONS_LINE + ((" " + AGY_ORDER_SENTENCE) if grid else "") + "\n"
    index = text.index(before_marker)
    return text[:index] + ARROW_LINE + PATH_LINE + NOTE_LINE + options + text[index:]


def _without_note_lines(text):
    return "".join(line for line in text.splitlines(keepends=True)
                   if not any(token in line for token in ("[NOTE", "[ARROW", "[PATH", "Add color=red")))


def test_the_frontline_rules_are_todays_text_plus_the_note_lines():
    from src.pointing import pointing_reply_rules
    assert pointing_reply_rules() == _with_note_lines(TODAYS_REPLY_RULES, grid=False)
    assert _without_note_lines(pointing_reply_rules()) == TODAYS_REPLY_RULES
    today_grid = TODAYS_REPLY_RULES.replace(PIXEL_SENTENCE, GRID_SENTENCE)
    assert pointing_reply_rules(grid=True) == _with_note_lines(today_grid, grid=True)
    assert _without_note_lines(pointing_reply_rules(grid=True)) == today_grid.replace(AGY_ORDER_SENTENCE, "")


def test_the_note_lines_follow_the_caption_line_and_precede_clear():
    from src.pointing import pointing_reply_rules
    rules = pointing_reply_rules()
    assert (rules.index(CAPTION_LINE_START) < rules.index(ARROW_LINE.strip()) < rules.index(PATH_LINE.strip())
            < rules.index(NOTE_LINE.strip()) < rules.index(NOTE_OPTIONS_LINE) < rules.index("  [CLEAR]"))
    assert rules.count("[NOTE") == 2 and rules.count("[ARROW") == 2 and rules.count("[PATH") == 2
    assert AGY_ORDER_SENTENCE not in rules


def test_each_engines_rules_carry_the_note_lines_and_only_agy_the_order_sentence():
    from src.pointing import AGY_POINTING_RULES, CLAUDE_POINTING_RULES, HERMES_POINTING_RULES, PI_POINTING_RULES
    for rules in (CLAUDE_POINTING_RULES, PI_POINTING_RULES, HERMES_POINTING_RULES, AGY_POINTING_RULES):
        assert ARROW_LINE in rules and PATH_LINE in rules and NOTE_LINE in rules and NOTE_OPTIONS_LINE in rules
    assert AGY_ORDER_SENTENCE in AGY_POINTING_RULES
    for rules in (CLAUDE_POINTING_RULES, PI_POINTING_RULES, HERMES_POINTING_RULES):
        assert AGY_ORDER_SENTENCE not in rules
    # the lines every engine had before are all still there, unchanged
    for rules in (CLAUDE_POINTING_RULES, PI_POINTING_RULES, HERMES_POINTING_RULES):
        assert TODAYS_REPLY_RULES in _without_note_lines(rules)


def test_the_middlemans_paragraph_is_todays_text_plus_the_note_lines():
    from src.middleman.instructions import middleman_pointing_paragraph
    for engine in ("claude", "pi"):
        assert middleman_pointing_paragraph(engine) == _with_note_lines(TODAYS_MIDDLEMAN_PARAGRAPH_CLAUDE, grid=False)
        assert _without_note_lines(middleman_pointing_paragraph(engine)) == TODAYS_MIDDLEMAN_PARAGRAPH_CLAUDE
    agy = middleman_pointing_paragraph("agy")
    assert agy == _with_note_lines(TODAYS_MIDDLEMAN_PARAGRAPH_AGY, grid=True)
    assert AGY_ORDER_SENTENCE in agy and AGY_ORDER_SENTENCE not in middleman_pointing_paragraph("claude")
    assert "[CARD:one sentence]" in agy


def test_the_registry_describes_every_tag_the_parser_reads():
    names = list(tag_grammar.REGISTRY)
    assert names == ["POINT", "MARKER", "HIGHLIGHT", "CAPTION", "ARROW", "PATH", "NOTE", "CLEAR", "CARD", "ELEVATE", "DEEPER"]
    assert {n for n, spec in tag_grammar.REGISTRY.items() if spec.flag} == {"CARD", "ELEVATE", "DEEPER"}
    assert {n for n, spec in tag_grammar.REGISTRY.items() if spec.rule_lines("frontline", "pixels")} == {
        "POINT", "MARKER", "HIGHLIGHT", "CAPTION", "ARROW", "PATH", "NOTE", "CLEAR"}
    assert tag_grammar.REGISTRY["NOTE"].positional is None
    assert tag_grammar.REGISTRY["ARROW"].positional is None
    assert tag_grammar.REGISTRY["PATH"].positional is None
    assert {k.name for k in tag_grammar.REGISTRY["NOTE"].keys if k.required} == {"at", "text"}
    assert {k.name for k in tag_grammar.REGISTRY["ARROW"].keys if k.required} == {"from", "to"}
    assert {k.name for k in tag_grammar.REGISTRY["PATH"].keys if k.required} == {"points"}


# ---- review S1/S2: prose brackets stay text; a newline inside a quote keeps the tag held -------------

@pytest.mark.parametrize("prose", [
    "[Note this overwrites the file]", "[Point and click]", "[Caption here]", "[Highlight the area]",
    "[POINT :1,2:x]",
])
def test_a_prose_bracket_starting_with_a_tag_name_stays_text(prose):
    reply = f"Done. {prose}"
    tags = parse_reply_tags(reply)
    assert not tags.found_tag and tags.display_text == reply
    # mid-reply, before a real tag, it stays and the real tag still parses
    tags = parse_reply_tags(f'Done. {prose} then. [NOTE at=1,2 text="x"]')
    assert tags.display_text == f"Done. {prose} then." and len(tags.notes) == 1
    assert hold_back_tags(reply) == reply


def test_a_real_note_right_after_a_prose_bracket_parses():
    tags = parse_reply_tags('See [Note this] [NOTE at=1,2 text="x"]')
    assert tags.display_text == "See [Note this]" and tags.notes == [NoteTag(1, 2, "x")]


def test_streaming_holds_only_while_the_text_can_still_become_key_equals():
    assert hold_back_tags("Hi [Note t") == "Hi "
    assert hold_back_tags("Hi [Note th") == "Hi "
    assert hold_back_tags("Hi [Note this ") == "Hi [Note this "
    assert hold_back_tags("Hi [Note at=1") == "Hi "


def test_a_newline_inside_a_quote_keeps_the_tag_held_while_streaming():
    from src.stream_text import streamable
    full = 'Done.\n\n[NOTE at=1,2 text="line one\nline two"]'
    for k in range(len(full) + 1):
        shown = streamable(hold_back_tags(full[:k]))
        assert "NOTE" not in shown and "line" not in shown, (full[:k], shown)
    assert hold_back_tags(full).strip() == "Done."
    assert parse_reply_tags(full).display_text == "Done." and parse_reply_tags(full).notes[0].text == "line one\nline two"
    # a newline outside quotes still releases a half-written named tag; positional keeps today's rule
    assert hold_back_tags("a [NOTE at=1,2\nb") == "a [NOTE at=1,2\nb"
    assert hold_back_tags("a [POINT:1,2\nb") == "a [POINT:1,2\nb"


def test_a_space_before_the_equals_sign_is_not_the_named_form():
    # review S1: after the name only `key=` makes a named tag; this is prose and stays text
    reply = 'x [NOTE at = 1,2 text="a"]'
    tags = parse_reply_tags(reply)
    assert not tags.found_tag and tags.display_text == reply
