"""
Unit tests for the reply-tag protocol (src/pointing.py).
Run: python -m pytest tests/test_pointing.py
"""

import base64
import os
import sys
from dataclasses import asdict

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.pointing import (
    AGY_COORDINATE_GRID,
    AGY_POINTING_RULES,
    CLAUDE_POINTING_RULES,
    ScreenCapture,
    coordinate_grid_for,
    build_agy_turn_message,
    build_claude_turn_content,
    build_overlay_commands,
    caption_repeats_sentence,
    parse_reply_tags,
    screenshot_point_to_global,
)

CAPTURE = ScreenCapture("shot.jpg", 1280, 800, 0, 0, 1920, 1200)


def test_parses_trailing_point_tag_and_strips_it():
    # Verbatim reply from the live agy probe (internal notes)
    reply = ("The Windows Start button is located at the far left of the taskbar in the "
             "bottom-left corner of your screen. [POINT:18,780:Start button]")
    result = parse_reply_tags(reply)
    assert result.found_tag
    assert result.point == (18, 780, "Start button")
    assert result.display_text.endswith("corner of your screen.")


def test_point_none_has_no_coordinates():
    result = parse_reply_tags("HTML is the structure of a web page. [POINT:none]")
    assert result.found_tag
    assert result.point is None
    assert result.display_text == "HTML is the structure of a web page."


def test_label_is_optional_and_whitespace_tolerated():
    assert parse_reply_tags("Here. [POINT: 40 , 12]\n").point == (40, 12, "")
    assert parse_reply_tags("Here. [point:40,12:Save]").point == (40, 12, "Save")


def test_tag_not_at_end_is_ignored():
    reply = "Earlier I said [POINT:1,2:old] but it moved."
    result = parse_reply_tags(reply)
    assert not result.found_tag
    assert result.display_text == reply


def test_leading_clear_is_stripped_and_applied():
    # Seen from Claude in the running app (backlog #035)
    result = parse_reply_tags("[CLEAR] Look at the Start button. [POINT:18,780:Start]")
    assert result.display_text == "Look at the Start button."
    assert result.clear
    assert result.point == (18, 780, "Start")


def test_leading_clear_alone_or_repeated_and_lowercase():
    result = parse_reply_tags("[clear]  [CLEAR] Done.")
    assert result.clear and result.found_tag
    assert result.display_text == "Done."


def test_other_leading_tags_and_mid_sentence_clear_stay_text():
    assert parse_reply_tags("[POINT:1,2:x] Look here.").display_text == "[POINT:1,2:x] Look here."
    mid = parse_reply_tags("Use [CLEAR] to reset.")
    assert mid.display_text == "Use [CLEAR] to reset." and not mid.clear


def test_rules_place_clear_among_the_end_tags_and_allow_several_marks():
    from src.pointing import HERMES_POINTING_RULES
    expected_math_rule = (
        "- Reply in one or two short, plain sentences. "
        "Write math in LaTeX: `$…$` inline, `$$…$$` for display. No other formatting."
    )
    for rules in (AGY_POINTING_RULES, CLAUDE_POINTING_RULES, HERMES_POINTING_RULES):
        assert "never at the start of the reply" in rules
        assert "Only one [POINT] per reply" in rules
        assert "more than one thing" in rules
        assert expected_math_rule in rules
        assert "No markdown." not in rules



def test_no_tag_keeps_text():
    result = parse_reply_tags("  Just an answer.  ")
    assert not result.found_tag
    assert result.display_text == "Just an answer."


def test_parses_a_block_of_mixed_tags_in_order():
    reply = ("Open Start, then Settings.\n\n[CLEAR] [MARKER:10,780:1. Open Start]\n"
             "[MARKER:60,700:2. Settings] [HIGHLIGHT:0,600,300,180:Start menu] "
             "[CAPTION:Click Start, then Settings] [POINT:10,780:Start]")
    tags = parse_reply_tags(reply)
    assert tags.display_text == "Open Start, then Settings."
    assert tags.clear
    assert tags.markers == [(10, 780, "1. Open Start"), (60, 700, "2. Settings")]
    assert tags.highlights == [(0, 600, 300, 180, "Start menu")]
    assert tags.caption == "Click Start, then Settings"
    assert tags.point == (10, 780, "Start")


def test_malformed_tags_are_stripped_but_ignored():
    tags = parse_reply_tags("Try this. [MARKER:ten,20:bad] [HIGHLIGHT:1,2,0,5:empty] [CAPTION:] [POINT:5,6:ok]")
    assert tags.display_text == "Try this."
    assert tags.markers == [] and tags.highlights == [] and tags.caption is None
    assert tags.point == (5, 6, "ok")


def test_commands_are_ordered_and_scaled_to_the_screen():
    tags = parse_reply_tags("x [CLEAR] [MARKER:10,780:1. Start] [HIGHLIGHT:0,600,300,180:Menu] [CAPTION:Go] [POINT:10,780:Start]")
    commands = build_overlay_commands(tags, CAPTURE, guidance_duration_sec=15, point_dwell_sec=3)
    # #082 P2: the drawings are one shapes command, in the order the reply wrote them
    assert [c["action"] for c in commands] == ["clear", "shapes", "caption", "cursor"]
    assert commands[1]["shapes"] == [{"kind": "marker", "x": 15, "y": 1170, "label": "1. Start"},
                                     {"kind": "highlight", "x": 0, "y": 900, "w": 450, "h": 270, "label": "Menu"}]
    assert commands[1]["duration"] == 15 and commands[1]["clear_existing"]
    assert commands[2] == {"action": "caption", "text": "Go", "duration": 15}
    assert commands[3] == {"action": "cursor", "x": 15, "y": 1170, "label": "Start", "duration": 3}


def test_caption_repeating_the_sentence_is_detected():
    sentence = "Click the Start button, then open Settings."
    assert caption_repeats_sentence("Click the Start button, then open Settings", sentence)  # punctuation/case
    assert not caption_repeats_sentence("open settings", sentence)                           # subset of sentence (#108)
    assert not caption_repeats_sentence("Start button then Settings", sentence)              # partial overlap (#108)
    assert caption_repeats_sentence("Click the Start button then Settings please", sentence)  # covers >=80% of sentence words
    assert caption_repeats_sentence("Extra note: Click the Start button, then open Settings.", sentence)  # sentence in caption
    assert not caption_repeats_sentence("Press Win + I for a shortcut", sentence)
    assert not caption_repeats_sentence("Anything", "")                                       # tags-only reply


def test_requested_caption_named_in_reply_is_shown_and_full_repeat_dropped():
    requested = parse_reply_tags("I've shown a caption saying Step one for 5 seconds. [CAPTION:Step one]")
    commands = build_overlay_commands(requested, CAPTURE, 15, 3)
    assert commands == [{"action": "caption", "text": "Step one", "duration": 15}]

    full_repeat = parse_reply_tags("Open Settings from Start. [CAPTION:Open Settings from Start.]")
    assert build_overlay_commands(full_repeat, CAPTURE, 15, 3) == []


def test_duplicate_caption_is_dropped_but_distinct_caption_kept():
    duplicate = parse_reply_tags("Open Settings from Start. [CAPTION:Open Settings from Start] [POINT:none]")
    assert [c["action"] for c in build_overlay_commands(duplicate, CAPTURE, 15, 3)] == []
    distinct = parse_reply_tags("Open Settings from Start. [CAPTION:Shortcut: Win + I] [POINT:none]")
    assert [c["action"] for c in build_overlay_commands(distinct, CAPTURE, 15, 3)] == ["caption"]
    tags_only = parse_reply_tags("[CAPTION:Open Settings from Start]")
    assert [c["action"] for c in build_overlay_commands(tags_only, CAPTURE, 15, 3)] == ["caption"]


def test_commands_without_screenshot_keep_only_coordinate_free_tags():
    tags = parse_reply_tags("x [CLEAR] [MARKER:1,2:a] [HIGHLIGHT:1,2,3,4:b] [CAPTION:Hi] [POINT:1,2:c]")
    commands = build_overlay_commands(tags, None, guidance_duration_sec=15, point_dwell_sec=3)
    assert [c["action"] for c in commands] == ["clear", "caption"]


def test_highlight_is_clamped_to_the_screenshot():
    tags = parse_reply_tags("x [HIGHLIGHT:1200,700,500,500:edge]")
    region = build_overlay_commands(tags, CAPTURE, 15, 3)[0]["shapes"][0]
    assert region["x"] + region["w"] == 1920 and region["y"] + region["h"] == 1200


def test_maps_downscaled_screenshot_to_primary_monitor():
    capture = ScreenCapture("shot.jpg", 1280, 800, 0, 0, 1920, 1200)
    assert screenshot_point_to_global(18, 780, capture) == (27, 1170)


def test_maps_with_negative_monitor_offset():
    # Secondary monitor to the left of the primary one
    capture = ScreenCapture("shot.jpg", 1280, 720, -2560, 0, 2560, 1440)
    assert screenshot_point_to_global(640, 360, capture) == (-1280, 720)


def test_clamps_coordinates_outside_the_image():
    capture = ScreenCapture("shot.jpg", 1280, 800, 0, 0, 1920, 1200)
    assert screenshot_point_to_global(5000, -30, capture) == (1920, 0)


def test_agy_uses_the_0_to_1000_grid_and_claude_uses_pixels():
    assert coordinate_grid_for("agy") == AGY_COORDINATE_GRID == 1000
    assert coordinate_grid_for("claude") is None
    assert "0 to 1000" in AGY_POINTING_RULES and "integer pixels" not in AGY_POINTING_RULES
    assert "integer pixels" in CLAUDE_POINTING_RULES and "0 to 1000" not in CLAUDE_POINTING_RULES


def test_grid_coordinates_map_to_the_same_place_as_pixels():
    capture = ScreenCapture("shot.jpg", 1280, 800, 0, 0, 1920, 1200)
    # Save button centre from the AGY probe: pixels (1140,722) = grid (890.6,902.5)
    assert screenshot_point_to_global(890.625, 902.5, capture, 1000) == screenshot_point_to_global(1140, 722, capture)
    assert screenshot_point_to_global(1000, 1000, capture, 1000) == (1920, 1200)
    assert screenshot_point_to_global(500, 500, capture, 1000) == (960, 600)


def test_grid_coordinates_beyond_1000_are_clamped():
    capture = ScreenCapture("shot.jpg", 1280, 800, -2560, 0, 2560, 1440)
    assert screenshot_point_to_global(1200, -5, capture, 1000) == (0, 0)


def test_agy_reply_from_the_user_report_lands_on_the_right_column():
    # Real AGY reply on a 1280x800 capture of a 1920x1200 monitor (internal notes)
    tags = parse_reply_tags("See the right session. [HIGHLIGHT:580,135,405,600:Right Session Chat]")
    region = build_overlay_commands(tags, CAPTURE, 15, 3, coordinate_grid=1000)[0]["shapes"][0]
    assert (region["x"], region["y"], region["w"], region["h"]) == (1114, 162, 777, 720)
    # Read as pixels, as before the fix, the same tag started 244 px further left
    pixel_region = build_overlay_commands(tags, CAPTURE, 15, 3)[0]["shapes"][0]
    assert pixel_region["x"] == 870


def test_grid_applies_to_markers_and_point():
    tags = parse_reply_tags("x [MARKER:250,500:a] [POINT:750,250:b]")
    commands = build_overlay_commands(tags, CAPTURE, 15, 3, coordinate_grid=1000)
    assert commands[0]["shapes"][0] == {"kind": "marker", "x": 480, "y": 600, "label": "a"}
    assert (commands[1]["x"], commands[1]["y"]) == (1440, 300)


def test_agy_turn_message_names_screenshot_path_without_pixel_size():
    capture = ScreenCapture(r"C:\tmp\shot.jpg", 1280, 800, 0, 0, 1920, 1200)
    message = build_agy_turn_message("Where is the Start button?", capture)
    assert r"C:\tmp\shot.jpg" in message
    assert "1280" not in message and "800" not in message and "pixels" not in message  # backlog #039
    assert message.endswith("User question: Where is the Start button?")
    assert "\n" in message  # json.dumps escapes newlines, so the stdin line stays single-line


def test_turn_message_without_capture():
    message = build_agy_turn_message("Hello", None)
    assert "No screenshot" in message


@pytest.mark.medium
def test_claude_turn_content_puts_image_before_question(tmp_path):
    path = os.path.join(str(tmp_path), "screen-1.jpg")
    with open(path, "wb") as f:
        f.write(b"\xff\xd8fakejpeg")
    capture = ScreenCapture(path, 1280, 800, 0, 0, 1920, 1200)
    content = build_claude_turn_content("Where is Save?", capture)
    assert content[0]["type"] == "image"
    assert content[0]["source"]["media_type"] == "image/jpeg"
    assert base64.standard_b64decode(content[0]["source"]["data"]) == b"\xff\xd8fakejpeg"
    assert "1280x800" in content[1]["text"]
    assert content[1]["text"].endswith("User question: Where is Save?")


def test_claude_turn_content_without_capture_is_text_only():
    content = build_claude_turn_content("Hi", None)
    assert [block["type"] for block in content] == ["text"]


# ---- [DEEPER] (#063 MM9, decisions 1 to 3) -------------------------------------------------------

DEEPER_RULE_TEXT = (
    "- If a longer explanation would clearly help (a proof, a concept, how something works), still "
    "answer in one or two short sentences, then add [DEEPER] as the last tag. Never add it to a "
    "question that pointing answers."
)


def _pointing_module_built_with(monkeypatch, *, middleman_on, elevation_on=False):
    """A fresh copy of src/pointing.py whose rule constants are built with the middle-man (and
    model elevation) on or off. The constants are built when the module is imported, so this loads
    a copy under another name; the real `src.pointing` that other tests hold is left alone."""
    import importlib.util
    from src.config import MIDDLEMAN_CONFIG, ORCHESTRATION_CONFIG
    import src.pointing as real

    monkeypatch.setattr(MIDDLEMAN_CONFIG, "enabled", middleman_on)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "allow_model_elevation", elevation_on)
    spec = importlib.util.spec_from_file_location("pointing_fresh_copy", real.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "pointing_fresh_copy", module)
    spec.loader.exec_module(module)
    return module


def test_the_deeper_rule_is_the_wording_mm0_tested():
    from src.pointing import DEEPER_RULE
    assert DEEPER_RULE == DEEPER_RULE_TEXT
    assert "[DEEPER] as the last tag" in DEEPER_RULE
    assert "Never add it to a question that pointing answers." in DEEPER_RULE


def test_with_deeper_rule_appends_it_only_when_allowed():
    from src.pointing import DEEPER_RULE, with_deeper_rule
    assert with_deeper_rule("base rules", True) == "base rules\n" + DEEPER_RULE
    assert with_deeper_rule("base rules", False) == "base rules"


def test_the_three_engines_rules_hold_the_rule_when_the_middleman_is_on(monkeypatch):
    module = _pointing_module_built_with(monkeypatch, middleman_on=True)
    for rules in (module.AGY_POINTING_RULES, module.CLAUDE_POINTING_RULES, module.HERMES_POINTING_RULES):
        assert rules.endswith("\n" + DEEPER_RULE_TEXT)
        assert rules.count("[DEEPER]") == 1
        assert "ELEVATE" not in rules


def test_the_rules_are_unchanged_when_the_middleman_is_off(monkeypatch):
    on = _pointing_module_built_with(monkeypatch, middleman_on=True)
    off = _pointing_module_built_with(monkeypatch, middleman_on=False)
    for name in ("AGY_POINTING_RULES", "CLAUDE_POINTING_RULES", "HERMES_POINTING_RULES"):
        rules_off, rules_on = getattr(off, name), getattr(on, name)
        assert "DEEPER" not in rules_off
        # Off is exactly the on rules without the one appended paragraph, byte for byte
        assert rules_on == rules_off + "\n" + DEEPER_RULE_TEXT
        assert rules_off.endswith("end with [POINT:none].")


@pytest.mark.usefixtures("orchestrator_on")
def test_the_deeper_rule_comes_after_the_elevation_rule_when_both_are_on(monkeypatch):
    module = _pointing_module_built_with(monkeypatch, middleman_on=True, elevation_on=True)
    for rules in (module.AGY_POINTING_RULES, module.CLAUDE_POINTING_RULES, module.HERMES_POINTING_RULES):
        assert rules.index(module.ELEVATE_RULE) < rules.index(module.DEEPER_RULE)
        assert rules.endswith(module.ELEVATE_RULE + "\n" + DEEPER_RULE_TEXT)


def test_deeper_is_parsed_only_with_the_flag_and_stripped_from_the_text():
    tags = parse_reply_tags("The square root of 2 is irrational because no fraction squares to 2. [DEEPER]",
                            allow_deeper=True)
    assert tags.deeper and tags.found_tag
    assert tags.display_text == "The square root of 2 is irrational because no fraction squares to 2."
    assert tags.point is None and not tags.elevate

    plain = parse_reply_tags("Short answer. [DEEPER]")
    assert not plain.deeper and not plain.found_tag
    assert plain.display_text == "Short answer. [DEEPER]"


def test_deeper_is_recognised_anywhere_in_the_trailing_block_in_any_case():
    for reply in ("Short. [DEEPER] [POINT:none]", "Short. [POINT:none] [DEEPER]", "Short. [deeper]",
                  "Short. [Deeper]\n", "Short. [CLEAR] [deeper] [POINT:none]"):
        tags = parse_reply_tags(reply, allow_deeper=True)
        assert tags.deeper, reply
        assert tags.display_text == "Short.", reply
    both = parse_reply_tags("Short. [MARKER:1,2:a] [DeEpEr] [POINT:5,6:b]", allow_deeper=True)
    assert both.deeper and both.markers == [(1, 2, "a")] and both.point == (5, 6, "b")


def test_deeper_in_the_middle_of_a_sentence_is_never_a_tag():
    reply = "Add [DEEPER] when it helps, then stop."
    tags = parse_reply_tags(reply, allow_deeper=True)
    assert not tags.deeper and not tags.found_tag and tags.display_text == reply
    # A tag followed by more text is not trailing either
    tags = parse_reply_tags("Short. [DEEPER] and more words", allow_deeper=True)
    assert not tags.deeper and tags.display_text == "Short. [DEEPER] and more words"


def test_the_four_flag_combinations_each_recognise_exactly_their_own_tags():
    reply = "Short answer. [ELEVATE] [DEEPER] [POINT:3,4:x]"
    expectations = {
        # An unknown tag in the trailing block stops the scan (as it always did), so with only one
        # flag the other tag, and anything before it, stays in the text
        (False, False): (False, False, "Short answer. [ELEVATE] [DEEPER]"),
        (True, False): (False, False, "Short answer. [ELEVATE] [DEEPER]"),
        (False, True): (False, True, "Short answer. [ELEVATE]"),
        (True, True): (True, True, "Short answer."),
    }
    for (elevation, deeper), (want_elevate, want_deeper, want_text) in expectations.items():
        tags = parse_reply_tags(reply, allow_elevation=elevation, allow_deeper=deeper)
        assert (tags.elevate, tags.deeper, tags.display_text) == (want_elevate, want_deeper, want_text), (elevation, deeper)
        assert tags.point == (3, 4, "x") and tags.found_tag


def test_an_unrecognised_trailing_deeper_stops_the_scan_like_any_unknown_tag():
    tags = parse_reply_tags("Short. [POINT:3,4:x] [DEEPER]")
    assert not tags.found_tag and tags.point is None
    assert tags.display_text == "Short. [POINT:3,4:x] [DEEPER]"


@pytest.mark.parametrize("reply", [
    "Click Save at the top. [POINT:612,88:Save]",
    "HTML is the structure of a web page. [POINT:none]",
    "Open Start, then Settings.\n\n[CLEAR] [MARKER:10,780:1. Open Start] [MARKER:60,700:2. Settings] "
    "[HIGHLIGHT:0,600,300,180:Start menu] [CAPTION:Click Start, then Settings] [POINT:10,780:Start]",
    "[CLEAR] Look at the Start button. [POINT:18,780:Start]",
    "Plain answer with no tag.",
    "Earlier I said [POINT:1,2:old] but it moved.",
    "This needs code changes. [POINT:none] [ELEVATE]",
    "Say [ELEVATE] to hand off.",
    "",
])
@pytest.mark.parametrize("elevation", [False, True])
def test_every_existing_tag_parses_the_same_with_the_deeper_flag_on_or_off(reply, elevation):
    without = parse_reply_tags(reply, allow_elevation=elevation)
    with_flag = parse_reply_tags(reply, allow_elevation=elevation, allow_deeper=True)
    assert asdict(without) == asdict(with_flag)
    assert with_flag.deeper is False


def test_reply_tags_default_deeper_false_and_the_stored_tags_do_not_list_it():
    from src.pointing import ReplyTags
    from src.transcript import tags_json
    assert ReplyTags(display_text="x").deeper is False
    tags = parse_reply_tags("Short. [POINT:1,2:a] [DEEPER]", allow_deeper=True)
    stored = tags_json(tags, None)
    assert tags.deeper and "deeper" not in stored and "elevate" not in stored
    assert stored["found_tag"] is True and stored["point"] == {"x": 1, "y": 2, "label": "a"}


def test_each_flag_recognises_its_own_tag_alone():
    elevated = "Needs code changes. [POINT:none] [ELEVATE]"
    deeper = "A proof helps. [POINT:none] [DEEPER]"
    assert parse_reply_tags(elevated, allow_elevation=True).elevate
    assert not parse_reply_tags(elevated, allow_deeper=True).elevate
    assert parse_reply_tags(deeper, allow_deeper=True).deeper
    assert not parse_reply_tags(deeper, allow_elevation=True).deeper
    both_flags = parse_reply_tags(elevated, allow_elevation=True, allow_deeper=True)
    assert both_flags.elevate and not both_flags.deeper
    both_flags = parse_reply_tags(deeper, allow_elevation=True, allow_deeper=True)
    assert both_flags.deeper and not both_flags.elevate


# ---- Card tag and hold_back_tags (#063 MM5b) ----------------------------------------------------


def test_card_tag_is_parsed_only_with_allow_card_and_stripped_from_text():
    reply = "Here is the answer. [CARD:The key takeaway.]"
    parsed = parse_reply_tags(reply, allow_card=True)
    assert parsed.card == "The key takeaway."
    assert parsed.display_text == "Here is the answer."
    assert parsed.found_tag is True

    plain = parse_reply_tags(reply, allow_card=False)
    assert plain.card is None
    assert plain.found_tag is False
    assert plain.display_text == reply


def test_card_tag_alone_and_with_every_other_tag():
    full = (
        "Answer.\n\n[CLEAR] [MARKER:10,20:btn] [HIGHLIGHT:0,0,10,20:box] "
        "[CAPTION:cap] [POINT:1,2:pt] [CARD:one-line takeaway]"
    )
    tags = parse_reply_tags(full, allow_card=True)
    assert tags.card == "one-line takeaway"
    assert tags.clear is True
    assert tags.markers == [(10, 20, "btn")]
    assert tags.highlights == [(0, 0, 10, 20, "box")]
    assert tags.caption == "cap"
    assert tags.point == (1, 2, "pt")
    assert tags.display_text == "Answer."

    # Card can appear earlier in trailing block
    reordered = "Answer. [CARD:first] [CLEAR] [POINT:5,6:target]"
    t2 = parse_reply_tags(reordered, allow_card=True)
    assert t2.card == "first"
    assert t2.clear is True
    assert t2.point == (5, 6, "target")
    assert t2.display_text == "Answer."


def test_empty_or_whitespace_card_tag_is_ignored():
    for tag in ("[CARD:]", "[CARD:   ]", "[card:]", "[CARD:\t\n]"):
        parsed = parse_reply_tags(f"Answer. {tag}", allow_card=True)
        assert parsed.card is None
        assert parsed.display_text == "Answer."


@pytest.mark.parametrize("reply", [
    "Click Save at the top. [POINT:612,88:Save]",
    "HTML is the structure of a web page. [POINT:none]",
    "Open Start, then Settings.\n\n[CLEAR] [MARKER:10,780:1. Open Start] [POINT:10,780:Start]",
    "Plain answer with no tag.",
    "Earlier I said [POINT:1,2:old] but it moved.",
    "",
])
def test_every_existing_tag_parses_the_same_with_allow_card_on_or_off(reply):
    without = parse_reply_tags(reply, allow_card=False)
    with_card = parse_reply_tags(reply, allow_card=True)
    assert asdict(without) == asdict(with_card)
    assert with_card.card is None


@pytest.mark.parametrize("tag", [
    "[POINT:10,20:target]",
    "[MARKER:10,20:step 1]",
    "[HIGHLIGHT:0,0,50,50:box]",
    "[CAPTION:visible instruction]",
    "[CLEAR]",
    "[CARD:one sentence takeaway]",
])
def test_every_prefix_of_an_answer_ending_in_tags_shows_no_tag(tag):
    from src.pointing import hold_back_tags
    from src.stream_text import streamable

    full = f"Here is the detailed answer.\n\n{tag}"
    tag_prefixes = [
        "[POINT", "[MARKER", "[HIGHLIGHT", "[CAPTION", "[CLEAR", "[CARD",
        "[point", "[marker", "[highlight", "[caption", "[clear", "[card",
    ]
    for k in range(len(full) + 1):
        prefix = full[:k]
        shown = streamable(hold_back_tags(prefix))
        for tp in tag_prefixes:
            assert tp not in shown, f"prefix {prefix!r} showed tag {tp!r} in {shown!r}"


def test_hold_back_tags_never_holds_markdown_links_footnotes_or_formulas():
    from src.pointing import hold_back_tags

    link = "Visit [the website](https://example.com) for details."
    assert hold_back_tags(link) == link

    footnote = "As shown earlier [1], the result holds."
    assert hold_back_tags(footnote) == footnote

    mid_bracket = "Values in range [0, 100] are valid."
    assert hold_back_tags(mid_bracket) == mid_bracket

    formula = "The expression $[a + b]$ is bounded."
    assert hold_back_tags(formula) == formula


def test_hold_back_tags_strips_leading_clear():
    from src.pointing import hold_back_tags
    from src.stream_text import streamable

    text = "[CLEAR] Click the Save button."
    held = hold_back_tags(text)
    assert held == "Click the Save button."
    shown = streamable(held)
    assert "[CLEAR]" not in shown and "[clear]" not in shown.lower()

    multiline = "   [CLEAR]   \nLine 1\nLine 2"
    assert hold_back_tags(multiline) == "Line 1\nLine 2"


def test_pi_coordinate_scaling_pixels():
    assert coordinate_grid_for("pi") is None
    capture = ScreenCapture("shot.jpg", 1280, 800, 0, 0, 1920, 1200)
    # Point (18, 780) in 1280x800 shot maps to (27, 1170) on 1920x1200 monitor
    assert screenshot_point_to_global(18, 780, capture) == (27, 1170)


def test_build_pi_turn_message():
    from src.pointing import build_pi_turn_message
    capture = ScreenCapture("shot.jpg", 1920, 1080, 0, 0, 1920, 1080)
    msg = build_pi_turn_message("Where is the menu?", capture)
    assert "Screenshot size: 1920x1080 pixels." in msg
    assert "User question: Where is the menu?" in msg
    assert "Do NOT use XML tags like <point>" in msg

    no_cap_msg = build_pi_turn_message("Say hi", None)
    assert "No screenshot is available" in no_cap_msg
    assert "User question: Say hi" in no_cap_msg


def test_parse_reply_tags_xml_point_fallback():
    # When a vision model emits XML <point ...> tags at the beginning or middle
    reply = '<point x="323" y="142" /> Mendel\'s First Law is listed as "2.1 The Law of Segregation".'
    tags = parse_reply_tags(reply)
    assert tags.point == (323, 142, "")
    assert tags.found_tag is True
    assert tags.display_text == 'Mendel\'s First Law is listed as "2.1 The Law of Segregation".'

    # Self-closing with label
    reply_label = '<point x="100" y="200" label="Settings" /> Click here.'
    tags_label = parse_reply_tags(reply_label)
    assert tags_label.point == (100, 200, "Settings")
    assert tags_label.display_text == "Click here."



# ---- drawings become shapes commands (#082 P2) ----------------------------------------------------

def _commands(reply, capture=CAPTURE, grid=None, **kwargs):
    return build_overlay_commands(parse_reply_tags(reply, **kwargs), capture, 15, 3, coordinate_grid=grid)


def test_no_drawing_tags_means_no_shapes_command():
    assert [c["action"] for c in _commands("Here. [POINT:10,20:p] [CAPTION:Shortcut: Win + I]")] == ["caption", "cursor"]
    assert _commands("Here. [POINT:none]") == []


def test_every_mix_of_drawings_is_one_shapes_command_in_reply_order():
    commands = _commands('x [NOTE at=640,400 text="hi"] [HIGHLIGHT:0,600,300,180:Menu] [MARKER:10,780:1. Start]')
    assert len(commands) == 1
    assert commands[0] == {"action": "shapes", "clear_existing": True, "duration": 15, "shapes": [
        {"kind": "note", "x": 960, "y": 600, "text": "hi", "style": "auto"},
        {"kind": "highlight", "x": 0, "y": 900, "w": 450, "h": 270, "label": "Menu"},
        {"kind": "marker", "x": 15, "y": 1170, "label": "1. Start"},
    ]}
    for reply, kinds in (("x [MARKER:1,2:a]", ["marker"]), ("x [HIGHLIGHT:1,2,30,40:a]", ["highlight"]),
                         ('x [NOTE at=1,2 text="n"]', ["note"])):
        only, = _commands(reply)
        assert [s["kind"] for s in only["shapes"]] == kinds


def test_items_are_grouped_by_lifetime_in_order_of_first_appearance():
    commands = _commands('x [MARKER at=1,2 for=40] [NOTE at=3,4 text="a"] [MARKER at=5,6 for=40] '
                         '[HIGHLIGHT:0,0,10,10:h] [NOTE at=7,8 text="b" for=5]')
    assert [c["action"] for c in commands] == ["shapes"] * 3
    assert [c["duration"] for c in commands] == [40, 15, 5]
    assert [c["clear_existing"] for c in commands] == [True, False, False]
    assert [[s["kind"] for s in c["shapes"]] for c in commands] == [["marker", "marker"], ["note", "highlight"], ["note"]]


def test_for_is_clamped_and_a_missing_one_is_the_default():
    from src.config import VISUAL_CONFIG
    assert VISUAL_CONFIG.tag_max_lifetime_sec == 120
    durations = [c["duration"] for c in _commands('x [MARKER at=1,2 for=0.2] [MARKER at=1,2 for=9999] '
                                                  '[MARKER at=1,2 for=7] [MARKER at=1,2 for=soon]')]
    assert durations == [1, 120, 7, 15]
    caption, = _commands('Done. [CAPTION text="Shortcut: Win + I" for=999]')
    assert caption == {"action": "caption", "text": "Shortcut: Win + I", "duration": 120}


def test_colours_are_resolved_and_only_present_when_given():
    command, = _commands('x [MARKER at=1,2 color=red] [MARKER at=3,4 color=#12ab34] [MARKER at=5,6 color=mauve] '
                         '[NOTE at=7,8 text="n" color=blue style=outline] [HIGHLIGHT box=0,0,9,9 color=pink]')
    shapes = command["shapes"]
    assert [s.get("color") for s in shapes] == ["#EF4444", "#12AB34", None, "#3B82F6", "#EC4899"]
    assert shapes[3]["style"] == "outline"


def test_claude_pixels_and_agy_grid_scale_each_axis_separately():
    # A wide image on a larger monitor makes the two axes scale differently (2x and 3x)
    wide = ScreenCapture("shot.jpg", 1000, 500, 100, 50, 2000, 1500)
    pixels, = _commands('x [MARKER:500,250:m] [NOTE at=250,125 text="n"] [HIGHLIGHT:0,0,500,250:h]', capture=wide)
    assert pixels["shapes"][0] == {"kind": "marker", "x": 1100, "y": 800, "label": "m"}
    assert (pixels["shapes"][1]["x"], pixels["shapes"][1]["y"]) == (600, 425)
    assert pixels["shapes"][2] == {"kind": "highlight", "x": 100, "y": 50, "w": 1000, "h": 750, "label": "h"}
    grid, = _commands('x [MARKER:500,500:m] [NOTE at=250,250 text="n"] [HIGHLIGHT:0,0,500,500:h]', capture=wide, grid=1000)
    assert grid["shapes"] == pixels["shapes"]


def test_notes_without_a_screenshot_are_dropped_with_the_other_drawings():
    commands = _commands('x [CLEAR] [NOTE at=1,2 text="n"] [MARKER:1,2:a] [CAPTION:Shortcut: Win + I] [POINT:1,2:c]',
                         capture=None)
    assert [c["action"] for c in commands] == ["clear", "caption"]


def test_clear_then_drawings_then_caption_then_cursor():
    commands = _commands('x [CLEAR] [NOTE at=1,2 text="n"] [MARKER at=1,2 for=9] [CAPTION:Shortcut: Win + I] [POINT:1,2:c]')
    assert [c["action"] for c in commands] == ["clear", "shapes", "shapes", "caption", "cursor"]
    assert [c.get("clear_existing") for c in commands] == [None, True, False, None, None]


def test_a_reply_with_drawings_replaces_every_kind_of_the_agents_earlier_drawings():
    # The intended change: the first shapes command clears the owner's markers, highlights and notes alike
    command, = _commands("x [MARKER:1,2:a]")
    assert command["clear_existing"] is True


def test_a_degenerate_highlight_is_dropped_and_the_rest_kept():
    tiny = ScreenCapture("s.jpg", 1000, 1000, 0, 0, 10, 10)
    command, = _commands("x [HIGHLIGHT:0,0,1,1:tiny] [MARKER:3,4:a]", capture=tiny)
    assert [s["kind"] for s in command["shapes"]] == ["marker"]
    assert _commands("x [HIGHLIGHT:0,0,1,1:tiny]", capture=tiny) == []


def test_shapes_commands_are_accepted_by_the_overlay_store():
    from src.overlay.drawing.commands import to_store_ops
    for command in _commands('x [MARKER at=1,2 color=red] [HIGHLIGHT:0,0,10,10:h] [NOTE at=3,4 text="n" style=plate] '
                             '[NOTE at=5,6 text="m" for=9]'):
        assert to_store_ops(command)


def test_hand_built_tags_still_draw_in_list_order_with_missing_styles_padded():
    from src.pointing import ReplyTags
    # no drawing_order and no style lists (as older code and tests build them)
    bare = ReplyTags(display_text="x", markers=[(1, 2, "a")], highlights=[(0, 0, 10, 10, "h")])
    command, = build_overlay_commands(bare, CAPTURE, 15, 3)
    assert [s["kind"] for s in command["shapes"]] == ["marker", "highlight"]
    # a drawing_order that covers only some items, and short style lists: no IndexError, list order
    partial = ReplyTags(display_text="x", markers=[(1, 2, "a"), (3, 4, "b")], drawing_order=[("marker", 0)])
    command, = build_overlay_commands(partial, CAPTURE, 15, 3)
    assert [s["label"] for s in command["shapes"]] == ["a", "b"]



def test_reply_tags_arrows_and_paths_in_reply_order():
    from src.tag_grammar import ItemStyle, NoteTag
    reply = (
        'Steps:\n'
        '[MARKER at=10,20 label="1" color=red for=10]\n'
        '[ARROW from=10,20 to=30,40 label="leads" color=blue for=20]\n'
        '[NOTE at=50,60 text="checkpoint"]\n'
        '[PATH points=50,60;70,80;90,100 label="route" color=#12AB34 for=30]'
    )
    tags = parse_reply_tags(reply)
    assert tags.display_text == "Steps:"
    assert tags.markers == [(10, 20, "1")]
    assert tags.marker_styles == [ItemStyle("red", 10)]
    assert tags.arrows == [(10, 20, 30, 40, "leads")]
    assert tags.arrow_styles == [ItemStyle("blue", 20)]
    assert tags.notes == [NoteTag(50, 60, "checkpoint")]
    assert tags.paths == [(((50, 60), (70, 80), (90, 100)), "route")]
    assert tags.path_styles == [ItemStyle("#12AB34", 30)]
    assert tags.drawing_order == [("marker", 0), ("arrow", 0), ("note", 0), ("path", 0)]


def test_arrow_and_path_scaled_with_pixels_and_grid():
    # Non-square capture offset from 0, 0
    capture = ScreenCapture("shot.png", 800, 600, 100, 200, 1600, 1200)

    # In pixels (no grid):
    tags_px = parse_reply_tags('Draw. [ARROW from=200,150 to=400,300 label="a"] [PATH points=100,100;300,300 label="p"]')
    cmds_px = build_overlay_commands(tags_px, capture, 15, 3)
    assert len(cmds_px) == 1
    shapes_px = cmds_px[0]["shapes"]
    # 200 * (1600/800) = 400 + 100 = 500
    # 150 * (1200/600) = 300 + 200 = 500
    # 400 * 2 = 800 + 100 = 900
    # 300 * 2 = 600 + 200 = 800
    assert shapes_px[0] == {"kind": "arrow", "from": [500, 500], "to": [900, 800], "label": "a"}
    assert shapes_px[1] == {"kind": "path", "points": [[300, 400], [700, 800]], "label": "p"}

    # In AGY's grid (0-1000):
    tags_grid = parse_reply_tags('Draw. [ARROW from=0,0 to=1000,1000 label="full"]')
    cmds_grid = build_overlay_commands(tags_grid, capture, 15, 3, coordinate_grid=1000)
    assert len(cmds_grid) == 1
    # 0,0 -> 100, 200
    # 1000, 1000 -> 100 + 1600 = 1700, 200 + 1200 = 1400
    assert cmds_grid[0]["shapes"][0] == {"kind": "arrow", "from": [100, 200], "to": [1700, 1400], "label": "full"}


def test_stroke_and_non_stroke_split_into_two_commands_with_draw_on():
    tags = parse_reply_tags('Look. [MARKER at=10,20 label="pin"] [ARROW from=10,20 to=30,40 label="arrow"] [NOTE at=50,60 text="note"]')
    cmds = build_overlay_commands(tags, CAPTURE, guidance_duration_sec=15, point_dwell_sec=3)
    assert len(cmds) == 2
    # Non-stroke group first
    assert cmds[0]["action"] == "shapes" and cmds[0]["clear_existing"] is True
    assert [s["kind"] for s in cmds[0]["shapes"]] == ["marker", "note"]
    assert "effects" not in cmds[0]

    # Stroke group second with draw-on effect
    assert cmds[1]["action"] == "shapes" and cmds[1]["clear_existing"] is False
    assert [s["kind"] for s in cmds[1]["shapes"]] == ["arrow"]
    assert cmds[1]["effects"] == [{"type": "draw_on"}]


def test_lifetime_splits_commands_within_stroke_and_non_stroke():
    tags = parse_reply_tags(
        'Look. [MARKER at=1,2 for=10] [ARROW from=1,2 to=3,4 for=20] '
        '[MARKER at=3,4 for=30] [ARROW from=5,6 to=7,8 for=40]'
    )
    cmds = build_overlay_commands(tags, CAPTURE, guidance_duration_sec=15, point_dwell_sec=3)
    assert len(cmds) == 4
    assert cmds[0]["shapes"][0]["kind"] == "marker" and cmds[0]["duration"] == 10 and cmds[0]["clear_existing"] is True
    assert "effects" not in cmds[0]
    assert cmds[1]["shapes"][0]["kind"] == "arrow" and cmds[1]["duration"] == 20 and cmds[1]["clear_existing"] is False
    assert cmds[1]["effects"] == [{"type": "draw_on"}]
    assert cmds[2]["shapes"][0]["kind"] == "marker" and cmds[2]["duration"] == 30 and cmds[2]["clear_existing"] is False
    assert "effects" not in cmds[2]
    assert cmds[3]["shapes"][0]["kind"] == "arrow" and cmds[3]["duration"] == 40 and cmds[3]["clear_existing"] is False
    assert cmds[3]["effects"] == [{"type": "draw_on"}]


def test_arrow_and_path_colors_resolve():
    tags = parse_reply_tags('Look. [ARROW from=1,2 to=3,4 color=red] [PATH points=1,2;3,4 color=#12ab34]')
    cmds = build_overlay_commands(tags, CAPTURE, 15, 3)
    assert len(cmds) == 1
    assert cmds[0]["shapes"][0]["color"] == "#EF4444"
    assert cmds[0]["shapes"][1]["color"] == "#12AB34"


def test_pointing_reply_rules_contain_arrow_and_path_lines():
    from src.pointing import pointing_reply_rules
    rules_px = pointing_reply_rules(grid=False)
    assert "  [ARROW from=x1,y1 to=x2,y2 label=\"...\"] an arrow from the first point to the second" in rules_px
    assert "  [PATH points=x1,y1;x2,y2;x3,y3 label=\"...\"] a line through two or more points" in rules_px

    rules_grid = pointing_reply_rules(grid=True)
    assert "  [ARROW from=x1,y1 to=x2,y2 label=\"...\"] an arrow from the first point to the second" in rules_grid
    assert "  [PATH points=x1,y1;x2,y2;x3,y3 label=\"...\"] a line through two or more points" in rules_grid


def test_hand_built_tags_with_arrows_and_paths_fall_back_to_list_order():
    from src.pointing import ReplyTags
    bare = ReplyTags(display_text="x", markers=[(1, 2, "m")], notes=[],
                     arrows=[(10, 20, 30, 40, "a")], paths=[(((1, 2), (3, 4)), "p")])
    cmds = build_overlay_commands(bare, CAPTURE, 15, 3)
    # marker is non-stroke, arrow and path are strokes
    assert len(cmds) == 2
    assert [s["kind"] for s in cmds[0]["shapes"]] == ["marker"]
    assert [s["kind"] for s in cmds[1]["shapes"]] == ["arrow", "path"]
