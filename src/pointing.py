"""
Reply-tag protocol for the prompt bar.

Shadow Cursor takes the screenshot itself when a prompt is submitted, tells the
model where the image is, and the model answers with a normal sentence that ends
in tags such as [POINT:x,y:label]. The prompt bar strips the tags, shows the
sentence and turns the tags into overlay commands. Same design as farzaa/clicky and
jasonkneen/openclicky (internal notes, internal notes);
tags beat MCP tool calls on speed, cost and coordinate accuracy
(internal notes).

Pure functions only, so they can be unit-tested without Qt, agy or a display.
"""

import re
import base64
from dataclasses import dataclass, field
from typing import Optional, Tuple, List, Dict, Any

from src import tag_grammar
from src.config import MIDDLEMAN_CONFIG, ORCHESTRATION_CONFIG, VISUAL_CONFIG
from src.tag_grammar import ItemStyle, NoteTag


@dataclass
class ScreenCapture:
    """A screenshot saved to disk plus what is needed to map its pixels back to the desktop."""
    path: str
    image_width: int
    image_height: int
    monitor_left: int    # Global virtual-screen coordinates of the captured monitor
    monitor_top: int
    monitor_width: int
    monitor_height: int


@dataclass
class ReplyTags:
    display_text: str                                              # Reply with the tags removed
    point: Optional[Tuple[int, int, str]] = None                   # (x, y, label) in the engine's coordinates
    markers: List[Tuple[int, int, str]] = field(default_factory=list)
    highlights: List[Tuple[int, int, int, int, str]] = field(default_factory=list)  # (x, y, w, h, label)
    caption: Optional[str] = None
    clear: bool = False
    found_tag: bool = False                                        # Any tag, including [POINT:none]
    # [ELEVATE] (#038 O6, decision 15): hand this turn to the orchestrator. Only ever set when
    # parse_reply_tags is called with allow_elevation=True.
    elevate: bool = False
    # [DEEPER] (#063 MM9, decision 2): the frontline says a longer answer would help and the
    # middle-man should write it. Only ever set when parse_reply_tags is called with allow_deeper=True.
    # Not written to the transcript or the store: tags_json lists its fields by name, as for `elevate`.
    deeper: bool = False
    # [CARD:sentence] (#063 MM5b, decision 9): one-line takeaway for the response card. Only ever
    # set when parse_reply_tags is called with allow_card=True.
    card: Optional[str] = None
    # #082 P2: what the model asked for beyond today's tags, kept as given (colour as a name or
    # #RRGGBB, lifetime in seconds, both None when not given). marker_styles and highlight_styles run
    # parallel to markers and highlights.
    marker_styles: List[ItemStyle] = field(default_factory=list)
    highlight_styles: List[ItemStyle] = field(default_factory=list)
    notes: List[NoteTag] = field(default_factory=list)             # [NOTE at=x,y text="..."]
    caption_seconds: Optional[float] = None
    arrows: List[Tuple[int, int, int, int, str]] = field(default_factory=list)        # (x1, y1, x2, y2, label), the engine's coordinates
    arrow_styles: List[ItemStyle] = field(default_factory=list)
    paths: List[Tuple[Tuple[Tuple[int, int], ...], str]] = field(default_factory=list) # (points, label)
    path_styles: List[ItemStyle] = field(default_factory=list)
    # The drawings in the order the reply wrote them: ("marker" | "highlight" | "note" | "arrow" | "path", index into that list)
    drawing_order: List[Tuple[str, int]] = field(default_factory=list)


# Models sometimes open a reply with [CLEAR] (the rules say "put it first"). It carries no
# coordinates, so it is safe to honour there too; other leading tags stay text (backlog #035).
_LEADING_CLEAR = re.compile(r"^\s*\[CLEAR\]\s*", re.IGNORECASE)

# Fallback for vision models (e.g. Gemma/PaliGemma) trained to emit XML grounding syntax
_XML_POINT = re.compile(
    r"""<\s*point\s+x=["']?(\d+)["']?\s+y=["']?(\d+)["']?(?:\s+label=["']([^"']*)["'])?\s*(?:/>|>\s*(?:([^<]*)</point>)?)""",
    re.IGNORECASE,
)

def hold_back_tags(text: str) -> str:
    """Removes a complete trailing block of tags and any trailing partial tag from running text (#063 MM5b, decision 11).

    Applied before `stream_text.streamable`. A trailing partial tag is held from an unclosed `[` whose text
    so far is a prefix of a registered tag's name, or a registered name followed by `:` or a space (the
    named form, quotes understood: an open quote holds the tag until it closes). A `[` that cannot become
    a tag (a Markdown link, `[1]`, a bracket in a formula) is never held. The tag registry is
    src/tag_grammar.py.
    """
    if not text:
        return ""
    return tag_grammar.hold_back(_LEADING_CLEAR.sub("", text))


def parse_reply_tags(reply_text: str, *, allow_elevation: bool = False,
                     allow_deeper: bool = False, allow_card: bool = False) -> ReplyTags:
    """The reply's trailing tags. `allow_elevation` (OrchestrationConfig.allow_model_elevation)
    also recognises [ELEVATE]; `allow_deeper` (the middle-man being on) also recognises [DEEPER];
    `allow_card` (middle-man replies, #063 MM5b) also recognises [CARD:sentence], anywhere in the
    trailing block. Without its flag a tag is left in the text and never acted on. Each tag is read in
    its positional form or, where the registry has one, its named form (src/tag_grammar.py)."""
    text = (reply_text or "").strip()
    tags = ReplyTags(display_text=text)
    enabled = tag_grammar.enabled_tags(allow_elevation=bool(allow_elevation), allow_deeper=bool(allow_deeper),
                                       allow_card=bool(allow_card))
    text, matches = tag_grammar.split_trailing(text, enabled)
    leading_clears = 0
    while True:
        match = _LEADING_CLEAR.match(text)
        if not match:
            break
        leading_clears += 1
        text = text[match.end():]
    tags.display_text = text
    tags.found_tag = bool(matches) or leading_clears > 0
    if leading_clears:
        tags.clear = True

    # Malformed tags are still stripped from the shown text, just not acted on
    for match in matches:
        match.apply(tags)

    # Fallback for open-weights / vision-grounding models that emit XML <point ...> tags
    if not tags.point:
        xml_match = _XML_POINT.search(tags.display_text)
        if xml_match:
            x = int(xml_match.group(1))
            y = int(xml_match.group(2))
            label = (xml_match.group(3) or xml_match.group(4) or "").strip()
            tags.point = (x, y, label)
            tags.found_tag = True
            cleaned = (tags.display_text[:xml_match.start()] + " " + tags.display_text[xml_match.end():]).strip()
            tags.display_text = re.sub(r"\s+", " ", cleaned).strip()

    return tags


# AGY answers in Gemini's native grounding grid, 0-1000 on each axis of the image, even when asked
# for pixels, so its rules ask for that grid and its tags are scaled here (backlog #033, internal notes).
# Claude answers in screenshot pixels (no grid).
AGY_COORDINATE_GRID = 1000
_ENGINE_COORDINATE_GRIDS = {"agy": AGY_COORDINATE_GRID, "pi": "pixels"}


def coordinate_grid_for(engine_name: str) -> Optional[int]:
    """The 0..N grid an engine's tags use, or None when they are screenshot pixels."""
    grid = _ENGINE_COORDINATE_GRIDS.get(engine_name)
    return grid if isinstance(grid, int) else None


def screenshot_point_to_global(x: float, y: float, capture: ScreenCapture,
                               coordinate_grid: Optional[int] = None) -> Tuple[int, int]:
    """
    Maps a point in the (possibly downscaled) screenshot to global virtual-screen coordinates.
    With coordinate_grid, x and y run 0..grid across the image instead of being pixels.
    """
    if coordinate_grid:
        x = float(x) / coordinate_grid * capture.image_width
        y = float(y) / coordinate_grid * capture.image_height
    clamped_x = max(0.0, min(float(x), float(capture.image_width)))
    clamped_y = max(0.0, min(float(y), float(capture.image_height)))
    scale_x = capture.monitor_width / capture.image_width
    scale_y = capture.monitor_height / capture.image_height
    return (
        round(capture.monitor_left + clamped_x * scale_x),
        round(capture.monitor_top + clamped_y * scale_y),
    )


_WORD = re.compile(r"[a-z0-9]+")


def caption_repeats_sentence(caption: str, sentence: str, overlap_threshold: float = 0.8) -> bool:
    """
    True when the caption covers the reply sentence: after normalising case and punctuation,
    the sentence is contained in the caption, or at least 80% of the sentence's words appear
    in the caption. A short caption that is only part of a longer sentence is kept.
    An empty sentence never counts as repeated.
    """
    caption_words = _WORD.findall((caption or "").lower())
    sentence_words = _WORD.findall((sentence or "").lower())
    if not caption_words or not sentence_words:
        return False
    caption_text, sentence_text = " ".join(caption_words), " ".join(sentence_words)
    if sentence_text in caption_text:
        return True
    caption_set = set(caption_words)
    shared = sum(1 for word in sentence_words if word in caption_set)
    return shared / len(sentence_words) >= overlap_threshold


def _lifetime_sec(seconds: Optional[float], guidance_duration_sec: float) -> float:
    """A drawing's lifetime: the model's `for=` clamped to [1, tag_max_lifetime_sec], else the default."""
    if seconds is None:
        return guidance_duration_sec
    return max(1.0, min(float(seconds), VISUAL_CONFIG.tag_max_lifetime_sec))


def _drawing_order(tags: ReplyTags) -> List[Tuple[str, int]]:
    """The drawings in reply order. A ReplyTags built by hand may not list them (or not all of them):
    then list order, markers, highlights, notes, arrows, paths."""
    count = (len(tags.markers) + len(tags.highlights) + len(tags.notes)
             + len(tags.arrows) + len(tags.paths))
    if len(set(tags.drawing_order)) == count == len(tags.drawing_order):
        return list(tags.drawing_order)
    return ([("marker", i) for i in range(len(tags.markers))]
            + [("highlight", i) for i in range(len(tags.highlights))]
            + [("note", i) for i in range(len(tags.notes))]
            + [("arrow", i) for i in range(len(tags.arrows))]
            + [("path", i) for i in range(len(tags.paths))])


def _style_at(styles: List[ItemStyle], index: int) -> ItemStyle:
    return styles[index] if index < len(styles) else ItemStyle()


def _shape_groups(tags: ReplyTags, capture: ScreenCapture, guidance_duration_sec: float,
                  coordinate_grid: Optional[int]) -> List[Tuple[float, bool, List[Dict[str, Any]]]]:
    """The reply's markers, highlights, notes, arrows and paths as `shapes` items in the screenshot's
    global coordinates, grouped by (lifetime, is_stroke) in order of first appearance."""
    groups: List[Tuple[float, bool, List[Dict[str, Any]]]] = []
    for kind, index in _drawing_order(tags):
        is_stroke = kind in ("arrow", "path")
        if kind == "marker":
            x, y, label = tags.markers[index]
            style = _style_at(tags.marker_styles, index)
            gx, gy = screenshot_point_to_global(x, y, capture, coordinate_grid)
            item = {"kind": "marker", "x": gx, "y": gy, "label": label}
        elif kind == "highlight":
            x, y, w, h, label = tags.highlights[index]
            style = _style_at(tags.highlight_styles, index)
            left, top = screenshot_point_to_global(x, y, capture, coordinate_grid)
            right, bottom = screenshot_point_to_global(x + w, y + h, capture, coordinate_grid)
            if not (right > left and bottom > top):
                continue
            item = {"kind": "highlight", "x": left, "y": top, "w": right - left, "h": bottom - top, "label": label}
        elif kind == "note":
            note = tags.notes[index]
            style = ItemStyle(note.color, note.seconds)
            gx, gy = screenshot_point_to_global(note.x, note.y, capture, coordinate_grid)
            item = {"kind": "note", "x": gx, "y": gy, "text": note.text, "style": note.style}
        elif kind == "arrow":
            x1, y1, x2, y2, label = tags.arrows[index]
            style = _style_at(tags.arrow_styles, index)
            gx1, gy1 = screenshot_point_to_global(x1, y1, capture, coordinate_grid)
            gx2, gy2 = screenshot_point_to_global(x2, y2, capture, coordinate_grid)
            item = {"kind": "arrow", "from": [gx1, gy1], "to": [gx2, gy2], "label": label}
        elif kind == "path":
            points, label = tags.paths[index]
            style = _style_at(tags.path_styles, index)
            global_points = [list(screenshot_point_to_global(x, y, capture, coordinate_grid)) for x, y in points]
            item = {"kind": "path", "points": global_points, "label": label}
        else:
            continue
        color = tag_grammar.resolve_color(style.color)
        if color:
            item["color"] = color
        duration = _lifetime_sec(style.seconds, guidance_duration_sec)
        for group_duration, group_stroke, items in groups:
            if group_duration == duration and group_stroke == is_stroke:
                items.append(item)
                break
        else:
            groups.append((duration, is_stroke, [item]))
    return groups


def build_overlay_commands(tags: ReplyTags, capture: Optional[ScreenCapture],
                           guidance_duration_sec: float, point_dwell_sec: float,
                           coordinate_grid: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Turns parsed tags into overlay command dicts (the same shapes the HTTP bridge queues).
    Order: clear first, then the drawings, the banner, and the cursor flight last so it lands on top.
    The drawings (markers, highlights, notes, arrows, paths) are `shapes` commands, grouped by distinct
    lifetime and whether they are strokes in order of first appearance; stroke groups draw on by
    default; the first replaces the agent's earlier drawings of every kind (#082 P2, #068 P3).
    Anything with coordinates needs the screenshot the coordinates refer to.
    coordinate_grid: the engine's 0..N grid (coordinate_grid_for), or None for screenshot pixels.
    """
    commands: List[Dict[str, Any]] = []
    if tags.clear:
        commands.append({"action": "clear"})

    if capture is not None and _drawing_order(tags):
        for position, (duration, is_stroke, items) in enumerate(_shape_groups(tags, capture, guidance_duration_sec,
                                                                              coordinate_grid)):
            cmd: Dict[str, Any] = {
                "action": "shapes",
                "shapes": items,
                "clear_existing": position == 0,
                "duration": duration,
            }
            if is_stroke:
                cmd["effects"] = [{"type": "draw_on"}]
            commands.append(cmd)

    # A banner that only repeats the answer card is noise: the card wins (user decision, backlog #015)
    if tags.caption and not caption_repeats_sentence(tags.caption, tags.display_text):
        commands.append({"action": "caption", "text": tags.caption,
                         "duration": _lifetime_sec(tags.caption_seconds, guidance_duration_sec)})

    if capture is not None and tags.point:
        x, y, label = tags.point
        global_x, global_y = screenshot_point_to_global(x, y, capture, coordinate_grid)
        commands.append({"action": "cursor", "x": global_x, "y": global_y,
                         "label": label, "duration": point_dwell_sec})
    return commands


_POINTING_INTRO = "You are Shadow Cursor, a desktop assistant that can point at and mark things on the user's screen.\nRules:\n"
_PIXEL_COORDINATES = "Coordinates are integer pixels in the screenshot, origin top-left:"
# AGY's wording; on the synthetic probe in internal notes it was exact on every target with this sentence
_GRID_COORDINATES = (
    "Coordinates are integers from 0 to 1000 relative to the screenshot: x=0 left edge, x=1000 right edge, "
    "y=0 top edge, y=1000 bottom edge (width and height on the same 0-1000 scale):"
)


def pointing_reply_rules(grid: bool = False) -> str:
    """The frontline's reply rules, with the tag lines taken from the tag registry (src/tag_grammar.py).
    `grid` words the coordinates as AGY's 0-1000 grid (backlog #033) instead of screenshot pixels."""
    style = "grid" if grid else "pixels"
    lines = "".join(line + "\n" for line in tag_grammar.rule_lines(tag_grammar.FRONTLINE, style))
    return (
        "- Reply in one or two short, plain sentences. Write math in LaTeX: `$…$` inline, `$$…$$` for display. No other formatting.\n"
        "- Then end the reply with one or more tags. " + (_GRID_COORDINATES if grid else _PIXEL_COORDINATES) + "\n"
        + lines +
        "- When the user asks about more than one thing, mark all of them in this reply with [MARKER] or "
        "[HIGHLIGHT] tags instead of asking them to ask again.\n"
        "- Use only the tags that genuinely help. If none apply, end with [POINT:none]."
    )


_POINTING_REPLY_RULES = pointing_reply_rules()
_POINTING_REPLY_RULES_GRID = pointing_reply_rules(grid=True)

# #038 O6 (decision 15, plan Q5): the one paragraph the frontline's rules gain when
# OrchestrationConfig.allow_model_elevation is on. Off (the default), the rules are unchanged.
ELEVATE_RULE = (
    "- If answering needs real work rather than pointing (changing code or files, or a task with "
    "several steps in a project), say so in one short sentence and end the reply with [ELEVATE]. "
    "Shadow Cursor then hands the user's request and this screenshot to its orchestrator, which "
    "does the work. Use [ELEVATE] only for that, never for a question you can answer by pointing."
)


def with_elevation_rule(rules: str, allow_elevation: bool) -> str:
    """`rules` with ELEVATE_RULE appended when `allow_elevation`, else `rules` unchanged."""
    return f"{rules}\n{ELEVATE_RULE}" if allow_elevation else rules


# #063 MM9 (decisions 1 and 2): the paragraph the frontline's rules gain when the middle-man is on,
# so a question that deserves more than two sentences can say so. The wording is the one tested in
# MM0 (internal notes section 3.1a, Q8): 5 of 5 concept questions tagged, 0 of 15 pointing
# or how-to questions, on both engines. Off, the rules are unchanged.
DEEPER_RULE = (
    "- If a longer explanation would clearly help (a proof, a concept, how something works), still "
    "answer in one or two short sentences, then add [DEEPER] as the last tag. Never add it to a "
    "question that pointing answers."
)


def with_deeper_rule(rules: str, allow: bool) -> str:
    """`rules` with DEEPER_RULE appended when `allow`, else `rules` unchanged."""
    return f"{rules}\n{DEEPER_RULE}" if allow else rules


# Sent with every AGY turn. agy's stream-json mode does not load a GEMINI.md from its
# working directory (internal notes), and a
# restarted session starts a fresh conversation, so the rules travel with the turn.
AGY_POINTING_RULES = (
    _POINTING_INTRO +
    "- A screenshot of the user's screen is attached as a file path below. Open it with view_file "
    "only if the question is about something on screen. Do not use any other tools, including the "
    "shadow-cursor MCP tools.\n" +
    with_deeper_rule(
        with_elevation_rule(
            _POINTING_REPLY_RULES_GRID,  # backlog #033
            ORCHESTRATION_CONFIG.enabled and ORCHESTRATION_CONFIG.allow_model_elevation,
        ),
        MIDDLEMAN_CONFIG.enabled,
    )
)

# Passed as part of the query to Hermes; image travels via --image flag.
HERMES_POINTING_RULES = (
    _POINTING_INTRO +
    "- A screenshot of the user's screen, taken when they asked, is attached to the query.\n" +
    with_deeper_rule(
        with_elevation_rule(
            _POINTING_REPLY_RULES,
            ORCHESTRATION_CONFIG.enabled and ORCHESTRATION_CONFIG.allow_model_elevation,
        ),
        MIDDLEMAN_CONFIG.enabled,
    )
)

# Passed once per session as Claude Code's --system-prompt; the image travels inline with each turn.
CLAUDE_POINTING_RULES = (
    _POINTING_INTRO +
    "- A screenshot of the user's screen, taken when they asked, is attached to each question with its pixel size.\n" +
    with_deeper_rule(
        with_elevation_rule(
            _POINTING_REPLY_RULES,
            ORCHESTRATION_CONFIG.enabled and ORCHESTRATION_CONFIG.allow_model_elevation,
        ),
        MIDDLEMAN_CONFIG.enabled,
    )
)

# Passed once per session as Pi's --system-prompt; the image travels inline with each turn.
PI_POINTING_RULES = (
    _POINTING_INTRO +
    "- A screenshot of the user's screen, taken when they asked, is attached to each question with its pixel size.\n" +
    with_deeper_rule(
        with_elevation_rule(
            _POINTING_REPLY_RULES,
            ORCHESTRATION_CONFIG.enabled and ORCHESTRATION_CONFIG.allow_model_elevation,
        ),
        MIDDLEMAN_CONFIG.enabled,
    )
)


def build_claude_turn_content(user_prompt: str, capture: Optional[ScreenCapture]) -> list:
    """Content blocks for a Claude Code stream-json user message: screenshot first, then the question."""
    if capture is None:
        return [{"type": "text", "text": f"No screenshot is available. End with [POINT:none].\n\nUser question: {user_prompt}"}]
    with open(capture.path, "rb") as f:
        image_b64 = base64.standard_b64encode(f.read()).decode("ascii")
    return [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image_b64}},
        {"type": "text", "text": (
            f"Screenshot size: {capture.image_width}x{capture.image_height} pixels.\n\n"
            f"User question: {user_prompt}"
        )},
    ]


def build_agy_turn_message(user_prompt: str, capture: Optional[ScreenCapture]) -> str:
    if capture is None:
        screen_line = "No screenshot is available for this question. End with [POINT:none]."
    else:
        # No pixel size: AGY answers on the 0-1000 grid, and a stated size led it to estimate pixels
        # and convert them, shrinking x to 0.78 (backlog #039, internal notes). Claude keeps its size line.
        screen_line = f"Screenshot taken when the user asked: {capture.path}"
    return f"{AGY_POINTING_RULES}\n\n{screen_line}\n\nUser question: {user_prompt}"


def build_pi_turn_message(user_prompt: str, capture: Optional[ScreenCapture]) -> str:
    """Text message for a Pi RPC turn."""
    if capture is None:
        screen_line = "No screenshot is available. End with [POINT:none]."
    else:
        screen_line = f"Screenshot size: {capture.image_width}x{capture.image_height} pixels."
    return (
        f"{PI_POINTING_RULES}\n\n"
        f"{screen_line}\n\n"
        f"User question: {user_prompt}\n\n"
        f"Remember: Answer in 1-2 short sentences. End with square bracket tags (e.g. [POINT:x,y:label]). Do NOT use XML tags like <point>."
    )

