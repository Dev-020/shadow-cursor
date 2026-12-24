"""
Overlay commands with owners (#081 A1b, plan D2 and 4.2).

Every command on the overlay queue is a dict. A producer puts it through `put_owned`, which stamps
it with the producer's owner (the bridge `outside`, the prompt bar `frontline`, the middle-man
`middleman`) and overwrites any owner the payload tried to claim. The overlay reads the owner back
with `owner_of` and turns the command into store operations with `to_store_ops`.

Qt-free: the bridge and the middle-man import this without loading Qt. Nothing draws from the store
yet (A2b), so until then `OverlayWindow` ignores the `owner` key.

`to_store_ops` is total: any input gives a list, never an exception. Its defaults match what
`OverlayWindow._apply_command` has always done; a bad value is corrected to the default or drops
the one item it belongs to.
"""

import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from src.config import VISUAL_CONFIG
from src.theme import COLOR_DRAWING_POINTER
from src.overlay.drawing.model import (
    AddCaption, AddText, ClearOwner, FIG_ID_PATTERN, KIND_ELLIPSE, KIND_GROUP, KIND_HIGHLIGHT, KIND_IMAGE, KIND_LINE, KIND_MARK, KIND_MARKER, KIND_PATH, KIND_TEXT, Owner, PutGroup, PutImage, PutItems, PutSpotlights, PutStrokes, parse_effects,
)
from src.overlay.drawing.strokes import DEFAULT_WIDTH, WIDTHS
from src.overlay.drawing.transform import Transform

logger = logging.getLogger(__name__)

DEFAULT_MARKER_COLOR = COLOR_DRAWING_POINTER.upper()
DEFAULT_CAPTION_DURATION = 4.0

# The owners a queued command may name. USER only ever comes through clear_all().
_QUEUE_OWNERS = (Owner.FRONTLINE, Owner.MIDDLEMAN, Owner.ORCHESTRATOR, Owner.OUTSIDE)

# GUI thread only (overlay command parsing runs on the Qt thread). Logged once per distinct value; a test can clear these.
_BAD_OWNERS_LOGGED: set = set()
_UNKNOWN_ACTIONS_LOGGED: set = set()
_BAD_TRANSFORMS_LOGGED: set = set()
_UNKNOWN_SHAPE_KINDS_LOGGED: set = set()
_SHAPE_CAP_LOGGED: set = set()

def _log_bad_transform_once(owner: Owner, detail: str) -> None:
    if owner not in _BAD_TRANSFORMS_LOGGED:
        _BAD_TRANSFORMS_LOGGED.add(owner)
        logger.warning("group command from owner %s has invalid transform: %s", owner.value, detail)
_MISSING = "<missing>"


@dataclass(frozen=True)
class ResetFlight:
    """The pointer part of a `clear`: that owner's flight goes back to following the mouse (D3,
    D15). Not a store operation; A2b routes it to the `Pointer`."""
    owner: Owner


@dataclass(frozen=True)
class PointerCommand:
    """A `cursor` or `cursor_state` command, passed through unchanged for the `Pointer`."""
    command: Mapping[str, Any]


def put_owned(queue: Any, owner: Owner, command: Mapping[str, Any]) -> None:
    """Puts a copy of `command` on `queue` stamped with `owner`, overwriting any owner already in
    it. The caller's dict is not changed."""
    stamped = dict(command)
    stamped["owner"] = Owner(owner).value
    queue.put(stamped)


def owner_of(command: Any) -> Owner:
    """The owner a queued command carries: frontline, middleman, orchestrator or outside. Anything
    else (missing, None, `user`, unknown text, a non-string) is `OUTSIDE`, logged once per distinct
    bad value."""
    value = command.get("owner", _MISSING) if isinstance(command, dict) else _MISSING
    if isinstance(value, str):
        try:
            owner = Owner(value)
        except ValueError:
            owner = None
        if owner in _QUEUE_OWNERS:
            return owner
    key = repr(value)[:80]
    if key not in _BAD_OWNERS_LOGGED:
        _BAD_OWNERS_LOGGED.add(key)
        logger.warning("overlay command with owner %s: treated as outside", key)
    return Owner.OUTSIDE


# -- reading values from a command that may be anything -----------------------------------------

def _number(value: Any) -> Optional[float]:
    """`value` as a finite float, or None for anything that is not a plain finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _lifetime(command: Dict[str, Any]) -> Optional[float]:
    """A drawing command's duration: a positive finite number, else None (no duration)."""
    number = _number(command.get("duration"))
    return number if number is not None and number > 0 else None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _child_color(child: Dict[str, Any], default: Optional[str]) -> Optional[str]:
    """A group child's colour, cleaned like a top-level marker or highlight: a non-empty string,
    else the kind's default (`None` leaves the store's own default, for a text child)."""
    for key in ("color", "colour"):
        value = child.get(key)
        if isinstance(value, str) and value:
            return value
    return default


def _item_props(raw: Dict[str, Any], default_color: str) -> Dict[str, Any]:
    color = raw.get("color")
    return {
        "label": _text(raw.get("label")),
        "color": color if isinstance(color, str) and color else default_color,
    }


def _rect_coords(raw: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    x = _number(raw.get("x"))
    y = _number(raw.get("y"))
    w = _number(raw.get("w"))
    h = _number(raw.get("h"))
    if x is None or y is None or w is None or h is None:
        return None
    return x, y, w, h


def _marker_items(markers: List[Any]) -> Tuple:
    items = []
    for raw in markers:
        if not isinstance(raw, dict):
            continue
        x, y = _number(raw.get("x", 0)), _number(raw.get("y", 0))
        if x is None or y is None:
            continue
        items.append(({"x": x, "y": y}, _item_props(raw, DEFAULT_MARKER_COLOR)))
    return tuple(items)


def _highlight_items(regions: List[Any]) -> Tuple:
    items = []
    for raw in regions:
        if not isinstance(raw, dict):
            continue
        x, y = _number(raw.get("x", 0)), _number(raw.get("y", 0))
        w, h = _number(raw.get("w", 0)), _number(raw.get("h", 0))
        if x is None or y is None or w is None or h is None:
            continue
        items.append(({"x": x, "y": y, "w": w, "h": h}, _item_props(raw, VISUAL_CONFIG.highlight_color)))
    return tuple(items)


def _replace(command: Dict[str, Any], default: bool = True) -> bool:
    value = command.get("clear_existing", default)
    return default if value is None else bool(value)


# -- the `shapes` command: one list of drawings of different kinds (#082 P1) --------------------

def _clean_marker_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    items = _marker_items([raw])
    return items[0] if items else None


def _clean_highlight_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    items = _highlight_items([raw])
    return items[0] if items else None


def _clean_note_shape(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A note item cleaned like the `text` action: finite x and y, a string text (a missing one is
    empty), a non-empty colour string else None, a string style else "auto"."""
    x, y = _number(raw.get("x", 0)), _number(raw.get("y", 0))
    if x is None or y is None:
        return None
    text = raw.get("text", "")
    if not isinstance(text, str):
        return None
    color = raw.get("color")
    style = raw.get("style", "auto")
    return {"x": x, "y": y, "text": text,
            "color": color if isinstance(color, str) and color else None,
            "style": style if isinstance(style, str) else "auto"}


def _stroke_point(raw: Any) -> Optional[Tuple[float, float]]:
    """A point as a pair of finite numbers, from a list or tuple of exactly two; else None."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    x, y = _number(raw[0]), _number(raw[1])
    if x is None or y is None:
        return None
    return (x, y)


def _stroke_props(raw: Dict[str, Any]) -> Dict[str, Any]:
    color = raw.get("color")
    return {"label": _text(raw.get("label")), "color": color if isinstance(color, str) and color else None}


def _stroke_width(raw: Dict[str, Any]) -> str:
    width = raw.get("width")
    return width if isinstance(width, str) and width in WIDTHS else DEFAULT_WIDTH


def _clean_line(raw: Dict[str, Any], default_heads: str) -> Optional[Tuple]:
    """A line item: both ends valid and different. Unknown heads fall back to `default_heads`."""
    start, end = _stroke_point(raw.get("from")), _stroke_point(raw.get("to"))
    if start is None or end is None or start == end:
        return None
    heads = raw.get("heads")
    if not (isinstance(heads, str) and heads in ("none", "start", "end", "both")):
        heads = default_heads
    return (KIND_LINE, {"points": [list(start), list(end)], "heads": heads, "width": _stroke_width(raw)},
            _stroke_props(raw))


def _clean_line_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    return _clean_line(raw, "none")


def _clean_arrow_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    return _clean_line(raw, "end")


def _clean_path_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    """A path item: the valid points, consecutive duplicates removed, at least two left. The point
    cap is the store's (`max_points_per_path`, logged there). Two points closed is drawn open."""
    raw_points = raw.get("points")
    if not isinstance(raw_points, (list, tuple)):
        return None
    points: List[List[float]] = []
    for item in raw_points:
        point = _stroke_point(item)
        if point is None:
            continue
        if points and points[-1] == list(point):
            continue
        points.append(list(point))
    if len(points) < 2:
        return None
    closed = raw.get("closed") is True and len(points) > 2
    return (KIND_PATH, {"points": points, "closed": closed, "smooth": raw.get("smooth") is True,
                        "width": _stroke_width(raw)}, _stroke_props(raw))


def _radius(value: Any, low: float, high: float) -> Optional[float]:
    """A radius from a plain finite number above zero, clamped to [low, high]; else None."""
    number = _number(value)
    return max(low, min(high, number)) if number is not None and number > 0 else None


def _clean_ellipse_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    """An ellipse item (#068 P2): a finite centre and a positive `rx`; `ry` defaults to `rx`. Radii
    are clamped to [4, 4000]."""
    x, y = _number(raw.get("x")), _number(raw.get("y"))
    rx = _radius(raw.get("rx"), 4.0, 4000.0)
    if x is None or y is None or rx is None:
        return None
    ry = _radius(raw.get("ry"), 4.0, 4000.0) if raw.get("ry") is not None else rx
    if ry is None:
        ry = rx
    return (KIND_ELLIPSE, {"x": x, "y": y, "rx": rx, "ry": ry, "width": _stroke_width(raw)}, _stroke_props(raw))


def _clean_mark_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    """An underline or strike-through (#068 P2) on a box: finite x and y, a positive w and h. A
    `style` other than `strike` is `underline`."""
    x, y = _number(raw.get("x")), _number(raw.get("y"))
    w, h = _number(raw.get("w")), _number(raw.get("h"))
    if x is None or y is None or w is None or h is None or w <= 0 or h <= 0:
        return None
    style = "strike" if raw.get("style") == "strike" else "underline"
    return (KIND_MARK, {"x": x, "y": y, "w": w, "h": h, "style": style, "width": _stroke_width(raw)},
            _stroke_props(raw))


def _clean_spotlight_shape(raw: Dict[str, Any]) -> Optional[Tuple]:
    """A spotlight (#068 P2): a centre and a radius in [16, 4000], or a box it circles (centred on
    the box, `r = hypot(w, h) / 2 + 12`). Neither a usable `r` nor a positive `w` and `h`: dropped."""
    x, y = _number(raw.get("x")), _number(raw.get("y"))
    if x is None or y is None:
        return None
    r = _radius(raw.get("r"), 16.0, 4000.0)
    if r is not None:
        return ({"cx": x, "cy": y, "r": r}, {})
    w, h = _number(raw.get("w")), _number(raw.get("h"))
    if w is None or h is None or w <= 0 or h <= 0:
        return None
    r = max(16.0, min(4000.0, math.hypot(w, h) / 2.0 + 12.0))
    return ({"cx": x + w / 2.0, "cy": y + h / 2.0, "r": r}, {})


def _spotlight_ops(owner: Owner, cleaned: List[Any], duration: Optional[float], effects: Tuple) -> List[Any]:
    return [PutSpotlights(owner, tuple(cleaned), False, duration, effects=effects)]


def _stroke_ops(owner: Owner, cleaned: List[Any], duration: Optional[float], effects: Tuple) -> List[Any]:
    return [PutStrokes(owner, tuple(cleaned), False, duration, effects=effects)]


def _marker_ops(owner: Owner, cleaned: List[Any], duration: Optional[float], effects: Tuple) -> List[Any]:
    return [PutItems(owner, KIND_MARKER, tuple(cleaned), False, duration, effects=effects)]


def _highlight_ops(owner: Owner, cleaned: List[Any], duration: Optional[float], effects: Tuple) -> List[Any]:
    return [PutItems(owner, KIND_HIGHLIGHT, tuple(cleaned), False, duration, effects=effects)]


def _note_ops(owner: Owner, cleaned: List[Any], duration: Optional[float], effects: Tuple) -> List[Any]:
    return [AddText(owner, n["x"], n["y"], n["text"], color=n["color"], style=n["style"],
                    replace=False, duration=duration, effects=effects) for n in cleaned]


# Kind name -> (cleaner, builder of the store operations for that kind's cleaned items, group). The
# order here is the order of the operations a `shapes` command produces. A new kind is one entry.
# Kinds sharing a group (the strokes: line, arrow, path, ellipse and mark) are built together, in the order written.
_SHAPE_KINDS = {
    "marker": (_clean_marker_shape, _marker_ops, "marker"),
    "highlight": (_clean_highlight_shape, _highlight_ops, "highlight"),
    "note": (_clean_note_shape, _note_ops, "note"),
    "line": (_clean_line_shape, _stroke_ops, "stroke"),
    "arrow": (_clean_arrow_shape, _stroke_ops, "stroke"),
    "path": (_clean_path_shape, _stroke_ops, "stroke"),
    "ellipse": (_clean_ellipse_shape, _stroke_ops, "stroke"),
    "mark": (_clean_mark_shape, _stroke_ops, "stroke"),
    "spotlight": (_clean_spotlight_shape, _spotlight_ops, "spotlight"),
}


def _shapes_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    shapes = command.get("shapes")
    if not isinstance(shapes, list):
        return []
    cap = max(0, VISUAL_CONFIG.max_items_per_command)
    cleaned: Dict[str, List[Any]] = {group: [] for (_, _, group) in _SHAPE_KINDS.values()}
    count = 0
    for raw in shapes:
        if not isinstance(raw, dict):
            continue
        kind = raw.get("kind")
        entry = _SHAPE_KINDS.get(kind) if isinstance(kind, str) else None
        if entry is None:
            key = repr(kind)[:80]
            if key not in _UNKNOWN_SHAPE_KINDS_LOGGED:
                _UNKNOWN_SHAPE_KINDS_LOGGED.add(key)
                logger.warning("shapes item with unknown kind %s dropped", key)
            continue
        item = entry[0](raw)
        if item is None:
            continue
        if count >= cap:
            if owner not in _SHAPE_CAP_LOGGED:
                _SHAPE_CAP_LOGGED.add(owner)
                logger.warning("shapes command from owner %s has more than %d items: the rest dropped", owner.value, cap)
            break
        cleaned[entry[2]].append(item)
        count += 1

    duration = _lifetime(command)
    ops: List[Any] = [ClearOwner(owner)] if _replace(command) else []
    built = set()
    for _, build, group in _SHAPE_KINDS.values():
        if group not in built:
            built.add(group)
            if cleaned[group]:
                ops.extend(build(owner, cleaned[group], duration, effects))
    return ops


def to_store_ops(command: Any) -> List[Any]:
    """The store operations (and pointer operations) a queued command stands for. Total: `None`,
    a non-dict, wrong types, NaN, infinities and missing fields give a list (possibly empty), never
    an exception.

      cursors   -> [PutItems(marker)]          highlight -> [PutItems(highlight)]
      caption   -> [AddCaption]                clear     -> [ClearOwner, ResetFlight]
      shapes    -> [ClearOwner]? then one PutItems(marker), one PutItems(highlight), one AddText
                   per note and one PutStrokes for the lines, arrows, paths, ellipses and marks in the order written, then one PutSpotlights, all replace=False and sharing the command's duration and effects; the
                   ClearOwner comes unless clear_existing is false; no ResetFlight; bad or unknown
                   items are dropped alone, at most max_items_per_command are kept
      cursor, cursor_state -> [PointerCommand(command)]
      anything else -> [] (logged once per action name)
    """
    try:
        return _to_store_ops(command)
    except Exception:  # noqa: BLE001 -- the contract is "never raises"; a bug here must not kill the overlay
        logger.exception("overlay command could not be turned into drawing operations")
        return []


def _cursors_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    markers = command.get("markers")
    if not isinstance(markers, list):
        return []
    return [PutItems(owner, KIND_MARKER, _marker_items(markers), _replace(command), _lifetime(command), effects=effects)]


def _highlight_cmd_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    regions = command.get("regions")
    if not isinstance(regions, list):
        return []
    return [PutItems(owner, KIND_HIGHLIGHT, _highlight_items(regions), _replace(command), _lifetime(command), effects=effects)]


def _caption_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    text = command.get("text", "")
    if not isinstance(text, str):
        return []
    duration = _number(command.get("duration"))
    return [AddCaption(owner, text, DEFAULT_CAPTION_DURATION if duration is None else duration, effects=effects)]


def _text_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    x = _number(command.get("x", 0))
    y = _number(command.get("y", 0))
    if x is None or y is None:
        return []
    text = command.get("text", "")
    if not isinstance(text, str):
        return []
    color = command.get("color")
    color = color if isinstance(color, str) and color else None
    style = command.get("style", "auto")
    if not isinstance(style, str):
        style = "auto"
    return [AddText(owner, x, y, text, color=color, style=style, replace=_replace(command, False),
                    duration=_lifetime(command), effects=effects)]


def _image_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    rect = _rect_coords(command)
    if rect is None:
        return []
    x, y, w, h = rect
    image_id = command.get("image_id")
    if not (isinstance(image_id, str) and FIG_ID_PATTERN.match(image_id)):
        return []
    fit = command.get("fit", "contain")
    if fit not in ("contain", "stretch"):
        fit = "contain"
    return [PutImage(owner, x, y, w, h, image_id, fit=fit, replace=_replace(command, False),
                     duration=_lifetime(command), effects=effects)]


def _parse_group_transform(transform_raw: Any, owner: Owner) -> Optional[Transform]:
    if not isinstance(transform_raw, dict):
        _log_bad_transform_once(owner, "missing or non-dict transform")
        return None
    transform = None
    if "affine" in transform_raw:
        affine_vals = transform_raw.get("affine")
        if isinstance(affine_vals, (list, tuple)) and len(affine_vals) == 6:
            transform = Transform.affine(*affine_vals)
    elif "quad" in transform_raw:
        quad_raw = transform_raw.get("quad")
        if isinstance(quad_raw, dict):
            src_pts = quad_raw.get("from")
            dst_pts = quad_raw.get("to")
            if src_pts is not None and dst_pts is not None:
                transform = Transform.quad_to_quad(src_pts, dst_pts)
    if transform is None:
        _log_bad_transform_once(owner, "invalid or degenerate transform")
    return transform


def _clean_group_marker(ch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cx = _number(ch.get("x"))
    cy = _number(ch.get("y"))
    if cx is None or cy is None:
        return None
    return {
        "kind": "marker",
        "x": cx,
        "y": cy,
        "label": _text(ch.get("label")),
        "color": _child_color(ch, DEFAULT_MARKER_COLOR),
    }


def _clean_group_highlight(ch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rect = _rect_coords(ch)
    if rect is None:
        return None
    cx, cy, cw, ch_h = rect
    return {
        "kind": "highlight",
        "x": cx,
        "y": cy,
        "w": cw,
        "h": ch_h,
        "label": _text(ch.get("label")),
        "color": _child_color(ch, VISUAL_CONFIG.highlight_color),
    }


def _clean_group_text(ch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cx = _number(ch.get("x"))
    cy = _number(ch.get("y"))
    if cx is None or cy is None:
        return None
    return {
        "kind": "text",
        "x": cx,
        "y": cy,
        "text": _text(ch.get("text")),
        "color": _child_color(ch, None),
        "style": ch.get("style", "auto"),
    }


def _clean_group_image(ch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rect = _rect_coords(ch)
    cid = ch.get("image_id")
    if rect is None or not (isinstance(cid, str) and FIG_ID_PATTERN.match(cid)):
        return None
    cx, cy, cw, ch_h = rect
    fit = ch.get("fit", "contain")
    if fit not in ("contain", "stretch"):
        fit = "contain"
    return {
        "kind": "image",
        "x": cx,
        "y": cy,
        "w": cw,
        "h": ch_h,
        "image_id": cid,
        "fit": fit,
    }


_GROUP_CHILD_CLEANERS = {
    "marker": _clean_group_marker,
    "highlight": _clean_group_highlight,
    "text": _clean_group_text,
    "image": _clean_group_image,
}


def _group_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    transform = _parse_group_transform(command.get("transform"), owner)
    if transform is None:
        return []
    children_raw = command.get("children")
    if not isinstance(children_raw, list):
        children_raw = []
    valid_children = []
    for ch in children_raw:
        if not isinstance(ch, dict):
            continue
        ckind = ch.get("kind")
        cleaner = _GROUP_CHILD_CLEANERS.get(ckind) if isinstance(ckind, str) else None
        if cleaner is None:
            continue
        cleaned = cleaner(ch)
        if cleaned is not None:
            valid_children.append(cleaned)
    return [PutGroup(owner, transform, tuple(valid_children), replace=_replace(command, False),
                     duration=_lifetime(command), effects=effects)]


def _clear_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    return [ClearOwner(owner), ResetFlight(owner)]


def _pointer_ops(command: Dict[str, Any], owner: Owner, effects: Tuple) -> List[Any]:
    return [PointerCommand(command)]


_ACTION_HANDLERS = {
    "cursors": _cursors_ops,
    "highlight": _highlight_cmd_ops,
    "caption": _caption_ops,
    "text": _text_ops,
    "shapes": _shapes_ops,
    "image": _image_ops,
    "group": _group_ops,
    "clear": _clear_ops,
    "cursor": _pointer_ops,
    "cursor_state": _pointer_ops,
}


def _to_store_ops(command: Any) -> List[Any]:
    if not isinstance(command, dict):
        return []
    action = command.get("action")
    owner = owner_of(command)

    effects = parse_effects(command.get("effects")) if "effects" in command else ()

    handler = _ACTION_HANDLERS.get(action) if isinstance(action, str) else None
    if handler is not None:
        return handler(command, owner, effects)

    key = repr(action)[:80]
    if key not in _UNKNOWN_ACTIONS_LOGGED:
        _UNKNOWN_ACTIONS_LOGGED.add(key)
        logger.warning("overlay command with unknown action %s ignored", key)
    return []
