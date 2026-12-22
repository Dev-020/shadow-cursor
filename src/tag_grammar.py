"""
The reply-tag grammar and the registry of tags (#082 P2). Qt-free and config-free.

Every tag the model writes is `[NAME ...]`. Today's tags keep their positional form
(`[POINT:x,y:label]`, `[CAPTION:text]`, `[CLEAR]`); the five drawing tags and the new `[NOTE]` also
have a named form, `[NAME key=value key="text" ...]`:

    name      letters, any case
    keys      letters, written in lower case; an unknown key is ignored
    values    a number list     integers split by `,`, points split by `;`     at=600,655
              a quoted text     "...", where \\" is a quote and \\\\ a backslash and every other
                                character is literal (`]`, `:`, `$`, other backslashes, so LaTeX survives)
              a bare word       [A-Za-z0-9#._-]+ (colours, `for=30`)
    a quote decides where a tag ends: a `]` inside "..." does not close it.

A missing or invalid required key drops that one tag; an invalid optional key is ignored. A dropped or
malformed tag is still removed from the shown text and never acted on. Only a trailing block of tags
counts (a tag quoted mid-sentence stays text), and a leading `[CLEAR]` is honoured by the caller.

Registered for #068:

    [ARROW from=x,y to=x,y label="..."]            from and to required, label optional
    [PATH points=x,y;x,y;... label="..."]          two or more points required, label optional
    both take the optional color= and for= of the other drawing tags.

One entry per tag in REGISTRY holds everything the rest of the app derives from it: the parser, the
streaming hold-back, the rule text of each audience (the frontline's rules, the middle-man's paragraph)
per coordinate style, the flag that enables it, and how its parsed form lands in a ReplyTags.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from src import theme


class ItemStyle(NamedTuple):
    """What a marker or highlight was asked to look like: the colour as written (a name or #RRGGBB)
    and the lifetime in seconds as written. None when the model gave none (or an invalid one)."""
    color: Optional[str] = None
    seconds: Optional[float] = None


class NoteTag(NamedTuple):
    x: int
    y: int
    text: str
    color: Optional[str] = None
    style: str = "auto"
    seconds: Optional[float] = None


NAMED_COLORS = {word: color.upper() for word, color in {
    "red": theme.COLOR_AGENT_RED, "orange": theme.COLOR_AGENT_ORANGE, "yellow": theme.COLOR_AGENT_YELLOW,
    "green": theme.COLOR_AGENT_GREEN, "blue": theme.COLOR_AGENT_BLUE, "purple": theme.COLOR_AGENT_PURPLE,
    "pink": theme.COLOR_AGENT_PINK, "white": theme.COLOR_AGENT_WHITE, "black": theme.COLOR_SHADOW,
    "gray": theme.COLOR_AGENT_GRAY, "grey": theme.COLOR_AGENT_GRAY,
}.items()}
NOTE_STYLES = ("auto", "outline", "plate")
_HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")


def resolve_color(value: Optional[str]) -> Optional[str]:
    """The `#RRGGBB` a colour value stands for, or None for no colour or one that is not valid."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _HEX_COLOR.fullmatch(text):
        return text.upper()
    return NAMED_COLORS.get(text.lower())


# ---- values -------------------------------------------------------------------------------------

_INVALID = object()
_INT_LIST = re.compile(r"\s*\d+(?:\s*,\s*\d+)*\s*")


def _ints(raw: str, count: int):
    if not _INT_LIST.fullmatch(raw):
        return _INVALID
    numbers = [int(piece) for piece in raw.split(",")]
    return tuple(numbers) if len(numbers) == count else _INVALID


def _conv_point(raw: str, quoted: bool):
    return _ints(raw, 2)


def _conv_points(raw: str, quoted: bool):
    pieces = raw.split(";")
    if len(pieces) < 2:
        return _INVALID
    points = []
    for piece in pieces:
        pair = _ints(piece, 2)
        if pair is _INVALID:
            return _INVALID
        points.append(pair)
    return tuple(points)


def _conv_box(raw: str, quoted: bool):
    box = _ints(raw, 4)
    return box if box is not _INVALID and box[2] > 0 and box[3] > 0 else _INVALID


def _conv_text(raw: str, quoted: bool):
    return raw


def _conv_color(raw: str, quoted: bool):
    return raw.strip() if resolve_color(raw) is not None else _INVALID


def _conv_seconds(raw: str, quoted: bool):
    try:
        number = float(raw.strip())
    except ValueError:
        return _INVALID
    if not (number == number and 0 < number < float("inf")):
        return _INVALID
    return int(number) if number == int(number) else number


def _conv_style(raw: str, quoted: bool):
    return raw.strip().lower() if raw.strip().lower() in NOTE_STYLES else _INVALID


_CONVERTERS: Dict[str, Callable[[str, bool], Any]] = {
    "point": _conv_point, "points": _conv_points, "box": _conv_box, "text": _conv_text,
    "color": _conv_color, "seconds": _conv_seconds, "style": _conv_style,
}


@dataclass(frozen=True)
class KeySpec:
    name: str
    kind: str                  # a key of _CONVERTERS
    required: bool = False


# ---- positional forms (today's tags, unchanged) --------------------------------------------------

def _split_label(payload: str, number_count: int):
    """'12,34:save button' -> ([12, 34], 'save button'); None when the numbers are malformed."""
    numbers_part, _, label = payload.partition(":")
    pieces = [piece.strip() for piece in numbers_part.split(",")]
    if len(pieces) != number_count or not all(piece.isdecimal() for piece in pieces):
        return None
    return [int(piece) for piece in pieces], label.strip()


def _positional_at(payload: str):
    parsed = _split_label(payload, 2)
    return {"at": (parsed[0][0], parsed[0][1]), "label": parsed[1]} if parsed else None


def _positional_box(payload: str):
    parsed = _split_label(payload, 4)
    if parsed and parsed[0][2] > 0 and parsed[0][3] > 0:
        return {"box": tuple(parsed[0]), "label": parsed[1]}
    return None


def _positional_text(payload: str):
    return {"text": payload} if payload else None


def _positional_flag(payload: str):
    return {}


# ---- how a parsed tag lands in a ReplyTags (duck typed: this module does not import it) -----------

def _style_of(fields: Dict[str, Any]) -> ItemStyle:
    return ItemStyle(fields.get("color"), fields.get("for"))


def _apply_point(tags, fields):
    tags.point = (fields["at"][0], fields["at"][1], fields.get("label", ""))


def _apply_marker(tags, fields):
    tags.drawing_order.append(("marker", len(tags.markers)))
    tags.markers.append((fields["at"][0], fields["at"][1], fields.get("label", "")))
    tags.marker_styles.append(_style_of(fields))


def _apply_highlight(tags, fields):
    x, y, w, h = fields["box"]
    tags.drawing_order.append(("highlight", len(tags.highlights)))
    tags.highlights.append((x, y, w, h, fields.get("label", "")))
    tags.highlight_styles.append(_style_of(fields))


def _apply_caption(tags, fields):
    tags.caption = fields["text"]
    tags.caption_seconds = fields.get("for")


def _apply_arrow(tags, fields):
    tags.drawing_order.append(("arrow", len(tags.arrows)))
    tags.arrows.append((fields["from"][0], fields["from"][1], fields["to"][0], fields["to"][1], fields.get("label", "")))
    tags.arrow_styles.append(_style_of(fields))


def _apply_path(tags, fields):
    tags.drawing_order.append(("path", len(tags.paths)))
    tags.paths.append((fields["points"], fields.get("label", "")))
    tags.path_styles.append(_style_of(fields))


def _apply_note(tags, fields):
    tags.drawing_order.append(("note", len(tags.notes)))
    tags.notes.append(NoteTag(fields["at"][0], fields["at"][1], fields["text"], fields.get("color"),
                              fields.get("style", "auto"), fields.get("for")))


def _apply_clear(tags, fields):
    tags.clear = True


def _apply_elevate(tags, fields):
    tags.elevate = True


def _apply_deeper(tags, fields):
    tags.deeper = True


def _apply_card(tags, fields):
    tags.card = fields["text"]


# ---- the registry --------------------------------------------------------------------------------

_PIXELS, _GRID = "pixels", "grid"
FRONTLINE, MIDDLEMAN = "frontline", "middleman"

AGY_ORDER_SENTENCE = ("In every pair of numbers x comes before y, unlike Gemini's own "
                      "[ymin, xmin, ymax, xmax] boxes.")


def _both(*lines: str) -> Dict[str, Tuple[str, ...]]:
    return {_PIXELS: tuple(lines), _GRID: tuple(lines)}


_POINT_LINE = ("  [POINT:x,y:label] fly the cursor to the one thing the user should look at (1-3 word label). "
               "Only one [POINT] per reply is used.")
_MARKER_LINE = ("  [MARKER:x,y:label] a labelled pin. Use several in one reply for multi-step instructions "
                "(labels like \"1. Open Start\") or when the user asks about several things at once.")
_HIGHLIGHT_LINE = ("  [HIGHLIGHT:x,y,width,height:label] a box around a larger area such as a panel, dialog or "
                   "section; several are allowed in one reply.")
_CAPTION_LINE = ("  [CAPTION:text] a short banner at the top of the screen for an instruction worth keeping "
                 "visible; it must add something your sentence does not say, never repeat it.")
_CLEAR_LINE = ("  [CLEAR] remove earlier pins, highlights and banners. Put it first among the tags at the end, "
               "never at the start of the reply.")
_CARD_LINE = "  [CARD:one sentence] a one-line takeaway worth showing by the cursor."
_ARROW_LINE = ("  [ARROW from=x1,y1 to=x2,y2 label=\"...\"] an arrow from the first point to the second "
               "(1-3 word label), for when one thing leads to another.")
_PATH_LINE = ("  [PATH points=x1,y1;x2,y2;x3,y3 label=\"...\"] a line through two or more points, in the order "
              "given, such as a route or a sequence; end where you started for a closed shape.")
_NOTE_LINE = ("  [NOTE at=x,y text=\"...\"] a short note placed at that point; the text is shown exactly as you "
              "write it. Write \\\" for a quote inside the text.")
_NOTE_OPTIONS_LINE = ("  Add color=red and for=30 (a colour name, a lifetime in seconds) inside an [ARROW], [PATH] "
                      "or [NOTE] only when the user asks for them; otherwise leave both out.")


@dataclass(frozen=True)
class TagSpec:
    name: str
    apply: Callable[[Any, Dict[str, Any]], None]
    positional: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None   # `[NAME:payload]` and `[NAME]`
    keys: Tuple[KeySpec, ...] = ()                                           # the named form `[NAME k=v]`
    flag: Optional[str] = None            # the parse_reply_tags keyword that enables it (None: always on)
    stream: bool = True                   # held back and removed by hold_back_tags while streaming
    rules: Dict[str, Dict[str, Tuple[str, ...]]] = field(default_factory=dict)  # audience -> style -> lines

    def rule_lines(self, audience: str, style: str) -> Tuple[str, ...]:
        return self.rules.get(audience, {}).get(style, ())

    def from_payload(self, payload: str) -> Optional[Dict[str, Any]]:
        """The fields of `[NAME:payload]` (payload "" for `[NAME]`), None when it is malformed."""
        if self.positional is not None:
            return self.positional(payload)
        return self.from_pairs({})

    def from_pairs(self, pairs: Dict[str, Tuple[str, bool]]) -> Optional[Dict[str, Any]]:
        """The fields of a named tag from its raw `key -> (value, was_quoted)` pairs; None drops the tag
        (a required key missing or invalid). An invalid optional key is left out."""
        fields: Dict[str, Any] = {}
        for key in self.keys:
            if key.name in pairs:
                raw, quoted = pairs[key.name]
                value = _CONVERTERS[key.kind](raw, quoted)
                if value is _INVALID or (key.required and key.kind == "text" and not raw.strip()):
                    if key.required:
                        return None
                    continue
                fields[key.name] = value
            elif key.required:
                return None
        return fields


_AT = KeySpec("at", "point", True)
_LABEL = KeySpec("label", "text")
_COLOR = KeySpec("color", "color")
_FOR = KeySpec("for", "seconds")

REGISTRY: Dict[str, TagSpec] = {spec.name: spec for spec in (
    TagSpec("POINT", _apply_point, _positional_at, (_AT, _LABEL),
            rules={FRONTLINE: _both(_POINT_LINE), MIDDLEMAN: _both(_POINT_LINE)}),
    TagSpec("MARKER", _apply_marker, _positional_at, (_AT, _LABEL, _COLOR, _FOR),
            rules={FRONTLINE: _both(_MARKER_LINE), MIDDLEMAN: _both(_MARKER_LINE)}),
    TagSpec("HIGHLIGHT", _apply_highlight, _positional_box, (KeySpec("box", "box", True), _LABEL, _COLOR, _FOR),
            rules={FRONTLINE: _both(_HIGHLIGHT_LINE), MIDDLEMAN: _both(_HIGHLIGHT_LINE)}),
    TagSpec("CAPTION", _apply_caption, _positional_text, (KeySpec("text", "text", True), _FOR),
            rules={FRONTLINE: _both(_CAPTION_LINE), MIDDLEMAN: _both(_CAPTION_LINE)}),
    TagSpec("ARROW", _apply_arrow, None, (KeySpec("from", "point", True), KeySpec("to", "point", True), _LABEL, _COLOR, _FOR),
            rules={FRONTLINE: _both(_ARROW_LINE), MIDDLEMAN: _both(_ARROW_LINE)}),
    TagSpec("PATH", _apply_path, None, (KeySpec("points", "points", True), _LABEL, _COLOR, _FOR),
            rules={FRONTLINE: _both(_PATH_LINE), MIDDLEMAN: _both(_PATH_LINE)}),
    TagSpec("NOTE", _apply_note, None, (_AT, KeySpec("text", "text", True), _COLOR, _FOR, KeySpec("style", "style")),
            rules={audience: {_PIXELS: (_NOTE_LINE, _NOTE_OPTIONS_LINE),
                              _GRID: (_NOTE_LINE, _NOTE_OPTIONS_LINE + " " + AGY_ORDER_SENTENCE)}
                   for audience in (FRONTLINE, MIDDLEMAN)}),
    TagSpec("CLEAR", _apply_clear, _positional_flag,
            rules={FRONTLINE: _both(_CLEAR_LINE), MIDDLEMAN: _both(_CLEAR_LINE)}),
    TagSpec("CARD", _apply_card, _positional_text, flag="allow_card",
            rules={MIDDLEMAN: _both(_CARD_LINE)}),
    # Their rule paragraphs are the separate ELEVATE_RULE and DEEPER_RULE of src/pointing.py, and they
    # have never been held back or removed while streaming (the parse after the stream handles them).
    TagSpec("ELEVATE", _apply_elevate, _positional_flag, flag="allow_elevation", stream=False),
    TagSpec("DEEPER", _apply_deeper, _positional_flag, flag="allow_deeper", stream=False),
)}

_STREAM_TAGS = {name: spec for name, spec in REGISTRY.items() if spec.stream}


def enabled_tags(*, allow_elevation: bool = False, allow_deeper: bool = False,
                 allow_card: bool = False) -> Dict[str, TagSpec]:
    flags = {"allow_elevation": allow_elevation, "allow_deeper": allow_deeper, "allow_card": allow_card}
    return {name: spec for name, spec in REGISTRY.items() if spec.flag is None or flags.get(spec.flag)}


def rule_lines(audience: str, style: str) -> List[str]:
    """The tag lines of the rules for one audience and coordinate style, in registry order."""
    lines: List[str] = []
    for spec in REGISTRY.values():
        lines.extend(spec.rule_lines(audience, style))
    return lines


# ---- scanning and parsing ------------------------------------------------------------------------

_NAME = re.compile(r"[A-Za-z]+")
_KEY = re.compile(r"[A-Za-z]+")
_BARE = re.compile(r"[A-Za-z0-9#._,;-]+")


@dataclass
class TagMatch:
    name: str
    start: int
    end: int                              # index just past the closing `]`
    spec: TagSpec
    fields: Optional[Dict[str, Any]]      # None: malformed, stripped from the text and never acted on

    def apply(self, tags) -> None:
        if self.fields is not None:
            self.spec.apply(tags, self.fields)


_KEY_EQ = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_KEY_PREFIX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _scan_named(text: str, start: int) -> int:
    """Index of the `]` that closes a named tag whose key/value part starts at `start`, quotes
    respected, or -1 when none closes it (an unterminated quote included)."""
    return _scan_named_ex(text, start)[0]


def _scan_named_ex(text: str, start: int) -> Tuple[int, bool]:
    """(the closing `]` index or -1, whether a newline was met outside every quote before it). The one
    scanner both the final parse and the streaming hold use, so they cannot disagree."""
    i, n, in_quote, newline = start, len(text), False, False
    while i < n:
        ch = text[i]
        if in_quote:
            if ch == "\\" and i + 1 < n and text[i + 1] in '"\\':
                i += 2
                continue
            if ch == '"':
                in_quote = False
        elif ch == '"':
            in_quote = True
        elif ch == "]":
            return i, newline
        elif ch == "\n":
            newline = True
        i += 1
    return -1, newline


def _read_quoted(text: str, i: int, limit: int):
    """('the text', index past the closing quote) for the quoted value opening at text[i], or None."""
    out: List[str] = []
    j = i + 1
    while j < limit:
        ch = text[j]
        if ch == "\\" and j + 1 < limit and text[j + 1] in '"\\':
            out.append(text[j + 1])
            j += 2
            continue
        if ch == '"':
            return "".join(out), j + 1
        out.append(ch)
        j += 1
    return None


def _parse_pairs(text: str, start: int, close: int) -> Optional[Dict[str, Tuple[str, bool]]]:
    pairs: Dict[str, Tuple[str, bool]] = {}
    i = start
    while True:
        while i < close and text[i].isspace():
            i += 1
        if i >= close:
            return pairs
        key = _KEY.match(text, i, close)
        if not key or key.end() >= close or text[key.end()] != "=":
            return None
        i = key.end() + 1
        if i < close and text[i] == '"':
            quoted = _read_quoted(text, i, close)
            if quoted is None:
                return None
            value, i, was_quoted = quoted[0], quoted[1], True
        else:
            bare = _BARE.match(text, i, close)
            if not bare:
                return None
            value, i, was_quoted = bare.group(), bare.end(), False
        if i < close and not text[i].isspace():
            return None
        pairs[key.group().lower()] = (value, was_quoted)


def find_tag_at(text: str, i: int, enabled: Dict[str, TagSpec]) -> Optional[TagMatch]:
    """The complete tag whose `[` is at text[i], if it is one of `enabled`, else None. A tag with a
    broken payload is still returned (fields None) so the caller strips it."""
    name = _NAME.match(text, i + 1)
    if not name or name.end() >= len(text):
        return None
    spec = enabled.get(name.group().upper())
    if spec is None:
        return None
    j, c = name.end(), text[name.end()]
    if c == "]":
        return TagMatch(spec.name, i, j + 1, spec, spec.from_payload(""))
    if c == ":" and spec.positional is not None:
        close = text.find("]", j + 1)
        if close < 0:
            return None
        return TagMatch(spec.name, i, close + 1, spec, spec.from_payload(text[j + 1:close].strip()))
    if c.isspace() and spec.keys:
        # the named form is the name, spaces, then `key=`; any other bracket (`[Note this ...]`) is prose
        first = j
        while first < len(text) and text[first].isspace():
            first += 1
        if not _KEY_EQ.match(text, first):
            return None
        close = _scan_named(text, j)
        if close < 0:
            close = text.find("]", j)          # an unterminated quote: malformed, ends at the first `]`
            if close < 0:
                return None
            return TagMatch(spec.name, i, close + 1, spec, None)
        pairs = _parse_pairs(text, j, close)
        return TagMatch(spec.name, i, close + 1, spec, None if pairs is None else spec.from_pairs(pairs))
    return None


def _ending_at_end(text: str, enabled: Dict[str, TagSpec]) -> Optional[TagMatch]:
    """The leftmost tag that runs to the end of `text` (trailing whitespace aside)."""
    end = len(text.rstrip())
    i = 0
    while True:
        i = text.find("[", i, end)
        if i < 0:
            return None
        match = find_tag_at(text, i, enabled)
        if match is not None and match.end == end:
            return match
        i += 1


def split_trailing(text: str, enabled: Dict[str, TagSpec]) -> Tuple[str, List[TagMatch]]:
    """(the text without its trailing block of tags, the block's tags in document order)."""
    found: List[TagMatch] = []
    while True:
        match = _ending_at_end(text, enabled)
        if match is None:
            break
        found.append(match)
        text = text[:match.start].rstrip()
    found.reverse()
    return text, found


# ---- streaming -----------------------------------------------------------------------------------

def _is_open_tag(text: str, i: int) -> bool:
    """True when text[i:] is the start of a streaming tag that has not closed yet and could still become one."""
    name = _NAME.match(text, i + 1)
    after = name.end() if name else i + 1
    if after >= len(text):
        if "\n" in text[i:]:
            return False
        if not name:
            return True                      # a lone `[` at the end
        prefix = name.group().upper()
        return any(tag.startswith(prefix) for tag in _STREAM_TAGS)
    spec = _STREAM_TAGS.get(name.group().upper()) if name else None
    if spec is None:
        return False
    c = text[after]
    if c == ":" and spec.positional is not None:
        return "\n" not in text[i:] and "]" not in text[after:]
    if c.isspace() and spec.keys:
        first = after
        while first < len(text) and text[first].isspace():
            first += 1
        if "\n" in text[after:first]:
            return False
        rest = text[first:]
        if rest and not _KEY_EQ.match(rest) and not _KEY_PREFIX.fullmatch(rest):
            return False                     # cannot become `key=` any more: prose
        close, newline_outside = _scan_named_ex(text, after)
        # an open quote keeps the tag held until it closes; a newline outside quotes releases it
        return close < 0 and not newline_outside
    return False


def hold_back(text: str) -> str:
    """`text` without a trailing partial tag and without a complete trailing block of tags."""
    i = 0
    while True:
        i = text.find("[", i)
        if i < 0:
            break
        if _is_open_tag(text, i):
            text = text[:i]
            break
        match = find_tag_at(text, i, _STREAM_TAGS)
        i = match.end if match is not None else i + 1
    while True:
        match = _ending_at_end(text, _STREAM_TAGS)
        if match is None:
            return text
        text = text[:match.start]
