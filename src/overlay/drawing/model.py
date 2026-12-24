"""
The overlay's drawing store (#081 A1b): every marker, highlight and caption the agents draw, with
its owner, id, geometry, props, lifetime and paint order, and the rules that go with them.

Qt-free on purpose: the bridge and the middle-man import `commands.py`, which imports this, and
neither may load Qt. Python owns whether a drawing exists (plan D4: appear, expire, removal); the
store reads an injected clock, so lifetimes are tested with a fake one.

Nothing draws from the store yet. `OverlayWindow` keeps its own lists until A2b.

The rules (plan 4.2, D2, D12, D13, D16):

  * Replace per owner and kind: a `PutItems` with `replace=True` removes that owner's drawings of
    that kind first; another owner's drawings are never touched.
  * Captions stack and are never replaced: the newest is slot 0 of `captions()`, each keeps its own
    lifetime, and at most `limits.max_captions` live across all owners, a new one pushing out the
    oldest. This is the one cross-owner rule.
  * An `OUTSIDE` drawing with no duration or a duration of 0 or less lives
    `limits.outside_default_lifetime_sec` (30 s); any other owner's lasts until cleared. A
    non-outside caption with a finite duration of 0 or less is not added at all (it used to flash
    for one frame), so it can never push a live caption out.
  * One cap per owner and no total (D16): `max_drawings_per_owner` live drawings of every kind;
    past it that owner's own oldest go first. Nothing counts drawings across owners.
  * Items per command and label and caption lengths are capped; text is cut to exactly the cap and
    ends in an ellipsis. Each cap, when hit, is logged once per (cap, owner).
"""

import logging
import math
import re
from dataclasses import dataclass, fields, replace
from enum import Enum
from types import MappingProxyType
from typing import Any, Callable, Collection, Dict, List, Mapping, Optional, Set, Tuple

from src.config import VisualConfig
from src.overlay.drawing import strokes
from src.transcript import log_once
from src.overlay_geometry import local_point

logger = logging.getLogger(__name__)

ELLIPSIS = "…"

KIND_MARKER = "marker"
KIND_HIGHLIGHT = "highlight"
KIND_TEXT = "text"
KIND_CAPTION = "caption"
KIND_IMAGE = "image"
KIND_GROUP = "group"
KIND_LINE = "line"
KIND_PATH = "path"
KIND_ELLIPSE = "ellipse"
KIND_MARK = "mark"
KIND_SPOTLIGHT = "spotlight"

# The kinds `PutStrokes` carries: outlines `Stroke.qml` draws.
STROKE_KINDS = (KIND_LINE, KIND_PATH, KIND_ELLIPSE, KIND_MARK)

FIG_ID_PATTERN = re.compile(r"^fig-[0-9a-f]{16}\Z")

# Paint order: highlights (spotlights share the slot; they have no row of their own to paint), images,
# strokes (lines, paths, ellipses, marks), markers, text notes, captions, groups.
_KIND_ORDER = {
    KIND_SPOTLIGHT: 0,
    KIND_HIGHLIGHT: 0,
    KIND_IMAGE: 1,
    KIND_LINE: 2,
    KIND_PATH: 2,
    KIND_ELLIPSE: 2,
    KIND_MARK: 2,
    KIND_MARKER: 3,
    KIND_TEXT: 4,
    KIND_CAPTION: 5,
    KIND_GROUP: 6,
}

EFFECT_FADE = "fade"
EFFECT_PULSE = "pulse"
EFFECT_GLOW = "glow"
EFFECT_DRAW_ON = "draw_on"
EFFECT_COLOUR_TO = "colour_to"
EFFECT_ORDER = (EFFECT_FADE, EFFECT_PULSE, EFFECT_GLOW, EFFECT_DRAW_ON, EFFECT_COLOUR_TO)


class Owner(str, Enum):
    FRONTLINE = "frontline"
    MIDDLEMAN = "middleman"
    ORCHESTRATOR = "orchestrator"
    OUTSIDE = "outside"
    USER = "user"  # only through clear_all(), never the queue


_VC_DEFAULTS: Mapping[str, Any] = {f.name: f.default for f in fields(VisualConfig)}


@dataclass(frozen=True)
class DrawingLimits:
    """The store's caps. Shared defaults come from `src.config.VisualConfig`."""
    max_drawings_per_owner: int = _VC_DEFAULTS["max_drawings_per_owner"]
    max_items_per_command: int = _VC_DEFAULTS["max_items_per_command"]
    max_captions: int = _VC_DEFAULTS["max_captions"]
    max_label_chars: int = _VC_DEFAULTS["max_label_chars"]
    max_caption_chars: int = _VC_DEFAULTS["max_caption_chars"]
    outside_default_lifetime_sec: float = _VC_DEFAULTS["outside_default_lifetime_sec"]
    # #081 A3/A4a S0: effects and time
    fade_in_ms: int = _VC_DEFAULTS["fade_in_ms"]
    fade_out_ms: int = _VC_DEFAULTS["fade_out_ms"]
    pulse_period_ms: int = _VC_DEFAULTS["pulse_period_ms"]
    pulse_amount: float = _VC_DEFAULTS["pulse_amount"]
    glow_radius: int = _VC_DEFAULTS["glow_radius"]
    draw_on_ms: int = _VC_DEFAULTS["draw_on_ms"]
    colour_to_ms: int = _VC_DEFAULTS["colour_to_ms"]
    max_animating: int = _VC_DEFAULTS["max_animating"]
    # #081 A4a: text notes and formulas
    max_note_chars: int = _VC_DEFAULTS["max_note_chars"]
    max_note_lines: int = _VC_DEFAULTS["max_note_lines"]
    text_note_color: str = _VC_DEFAULTS["text_note_color"]
    text_note_outline_max_chars: int = _VC_DEFAULTS["text_note_outline_max_chars"]
    text_note_max_width: int = _VC_DEFAULTS["text_note_max_width"]
    text_note_font_px: int = _VC_DEFAULTS["text_note_font_px"]
    max_formulas_per_note: int = _VC_DEFAULTS["max_formulas_per_note"]
    max_pinned_math_bytes: int = _VC_DEFAULTS["max_pinned_math_bytes"]
    caption_font_px: int = _VC_DEFAULTS["caption_font_px"]
    # #081 A4b: images and groups
    max_image_bytes: int = _VC_DEFAULTS["max_image_bytes"]
    max_image_dimension: int = _VC_DEFAULTS["max_image_dimension"]
    max_unshown_images: int = _VC_DEFAULTS["max_unshown_images"]
    # #068: strokes
    max_points_per_path: int = _VC_DEFAULTS["max_points_per_path"]
    # #068 P2: spotlights (screen-wide, every owner) and how dark the dim around them is
    max_spotlights: int = 8
    spotlight_dim: float = 0.40

    @classmethod
    def from_visual_config(cls, cfg: Any) -> "DrawingLimits":
        """Reads each field off `cfg` by name (src.config.VISUAL_CONFIG in the app)."""
        return cls(**{f.name: getattr(cfg, f.name, f.default) for f in fields(cls)})


@dataclass(frozen=True)
class Effect:
    """An overlay drawing effect (#081 A3, decision 2)."""
    kind: str
    params: MappingProxyType = MappingProxyType({})


def _frozen(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class Drawing:
    id: str                          # stable and unique for the drawing's life, never reused
    kind: str                        # "marker" | "highlight" | "caption"
    owner: Owner
    geometry: Mapping[str, Any]      # kind-specific, overlay-local pixels, already clamped
    props: Mapping[str, Any]         # per kind: label, colour, text
    z: int                           # the store's counter; paint order within a kind
    created_at: float
    expires_at: Optional[float]      # None: until cleared
    effects: Tuple[Effect, ...] = () # A3
    state: str = "entering"          # "entering" | "shown" | "leaving" (A3)
    leave_at: Optional[float] = None # A3
    animate: bool = False            # A3 (decision 6)
    parent: Optional[str] = None     # group id (A4b)


# -- store operations (what commands.to_store_ops produces) -------------------------------------

@dataclass(frozen=True)
class PutItems:
    """Markers or highlights. `items` is a tuple of (geometry, props) pairs in GLOBAL pixels:
    markers `({"x", "y"}, {"label", "color"})`, highlights `({"x", "y", "w", "h"}, {...})`."""
    owner: Owner
    kind: str
    items: Tuple[Tuple[Mapping[str, Any], Mapping[str, Any]], ...]
    replace: bool = True
    duration: Optional[float] = None
    effects: Tuple[Effect, ...] = ()


@dataclass(frozen=True)
class AddCaption:
    owner: Owner
    text: str
    duration: Optional[float] = None
    effects: Tuple[Effect, ...] = ()


@dataclass(frozen=True)
class AddText:
    owner: Owner
    x: float
    y: float
    text: str
    color: Optional[str] = None
    style: str = "auto"
    replace: bool = False
    duration: Optional[float] = None
    effects: Tuple[Effect, ...] = ()


@dataclass(frozen=True)
class PutImage:
    owner: Owner
    x: float
    y: float
    w: float
    h: float
    image_id: str
    fit: str = "contain"
    replace: bool = False
    duration: Optional[float] = None
    effects: Tuple[Effect, ...] = ()


@dataclass(frozen=True)
class PutGroup:
    owner: Owner
    transform: Any  # Transform
    children: Tuple[Mapping[str, Any], ...]
    replace: bool = False
    duration: Optional[float] = None
    effects: Tuple[Effect, ...] = ()


@dataclass(frozen=True)
class PutStrokes:
    """Lines, paths, ellipses and marks (#068 P1, P2). `items` is a tuple of `(kind, geometry, props)`
    in GLOBAL pixels, kind `line`, `path`, `ellipse` or `mark`. Geometry: `{"points": [[x, y], ...],
    "heads": "none"|"start"|"end"|"both"}` for a line, `{"points": [...], "closed": bool, "smooth":
    bool}` for a path, `{"x", "y", "rx", "ry"}` (centre and radii) for an ellipse, `{"x", "y", "w",
    "h", "style": "underline"|"strike"}` for a mark, all with `"width": "thin"|"normal"|"thick"`.
    Props: `{"label", "color"}`."""
    owner: Owner
    items: Tuple[Tuple[str, Mapping[str, Any], Mapping[str, Any]], ...]
    replace: bool = False
    duration: Optional[float] = None
    effects: Tuple[Effect, ...] = ()


@dataclass(frozen=True)
class PutSpotlights:
    """Spotlights (#068 P2). `items` is a tuple of `(geometry, props)` pairs, geometry
    `{"cx", "cy", "r"}` in GLOBAL pixels (the circle left undimmed), props unused."""
    owner: Owner
    items: Tuple[Tuple[Mapping[str, Any], Mapping[str, Any]], ...]
    replace: bool = False
    duration: Optional[float] = None
    effects: Tuple[Effect, ...] = ()


@dataclass(frozen=True)
class ClearOwner:
    owner: Owner


def _positive_finite(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _cut(text: str, cap: int) -> str:
    """`text` cut to exactly `cap` characters, the last one an ellipsis, when it is longer."""
    if cap < 1:
        return ""
    if len(text) <= cap:
        return text
    return text[:cap - 1] + ELLIPSIS


def _number_param(val: Any, min_val: float, max_val: float, is_int: bool = True) -> Optional[Any]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if isinstance(val, int):
        if val < min_val:
            clamped = min_val
        elif val > max_val:
            clamped = max_val
        else:
            clamped = val
        return int(round(clamped)) if is_int else float(clamped)
    try:
        if not math.isfinite(val):
            return None
    except (OverflowError, TypeError):
        return None
    clamped = max(min_val, min(max_val, val))
    return int(round(clamped)) if is_int else float(clamped)


def parse_effects(raw_effects: Any, limits: Optional[DrawingLimits] = None) -> Tuple[Effect, ...]:
    """Parses raw effects from a command or op. Total per item: an item that raises anything
    is dropped on its own and the rest of the list is kept. Missing parameters are omitted so
    the store's DrawingLimits can resolve them (F3)."""
    if not isinstance(raw_effects, (list, tuple)):
        return ()
    parsed: List[Effect] = []
    for item in raw_effects:
        try:
            if isinstance(item, str):
                kind = item.strip().lower()
                params: Dict[str, Any] = {}
            elif isinstance(item, dict):
                raw_kind = item.get("type") or item.get("kind")
                if not isinstance(raw_kind, str):
                    continue
                kind = raw_kind.strip().lower()
                params = dict(item)
                params.pop("type", None)
                params.pop("kind", None)
            elif isinstance(item, Effect):
                parsed.append(item)
                continue
            else:
                continue

            eff_params: Dict[str, Any] = {}
            if kind == EFFECT_FADE:
                if "in_ms" in params:
                    in_ms = _number_param(params["in_ms"], 0, 2000, is_int=True)
                    if in_ms is not None:
                        eff_params["in_ms"] = in_ms
                if "out_ms" in params:
                    out_ms = _number_param(params["out_ms"], 0, 2000, is_int=True)
                    if out_ms is not None:
                        eff_params["out_ms"] = out_ms
                parsed.append(Effect(EFFECT_FADE, MappingProxyType(eff_params)))
            elif kind == EFFECT_PULSE:
                if "period_ms" in params:
                    period_ms = _number_param(params["period_ms"], 300, 5000, is_int=True)
                    if period_ms is not None:
                        eff_params["period_ms"] = period_ms
                if "amount" in params:
                    amount = _number_param(params["amount"], 0.0, 0.5, is_int=False)
                    if amount is not None:
                        eff_params["amount"] = amount
                parsed.append(Effect(EFFECT_PULSE, MappingProxyType(eff_params)))
            elif kind == EFFECT_GLOW:
                if "radius" in params:
                    radius = _number_param(params["radius"], 2, 40, is_int=True)
                    if radius is not None:
                        eff_params["radius"] = radius
                colour = params.get("colour") or params.get("color")
                if isinstance(colour, str) and colour.strip():
                    eff_params["colour"] = colour.strip()
                parsed.append(Effect(EFFECT_GLOW, MappingProxyType(eff_params)))
            elif kind == EFFECT_DRAW_ON:
                if "duration_ms" in params:
                    duration_ms = _number_param(params["duration_ms"], 50, 5000, is_int=True)
                    if duration_ms is not None:
                        eff_params["duration_ms"] = duration_ms
                parsed.append(Effect(EFFECT_DRAW_ON, MappingProxyType(eff_params)))
            elif kind == EFFECT_COLOUR_TO:
                colour = params.get("colour") or params.get("color")
                if not isinstance(colour, str) or not colour.strip():
                    continue
                eff_params["colour"] = colour.strip()
                if "duration_ms" in params:
                    duration_ms = _number_param(params["duration_ms"], 50, 5000, is_int=True)
                    if duration_ms is not None:
                        eff_params["duration_ms"] = duration_ms
                parsed.append(Effect(EFFECT_COLOUR_TO, MappingProxyType(eff_params)))
        except Exception as e:
            log_once(f"overlay.model: parse_effects skipped effect ({type(e).__name__})")
            continue

    return tuple(parsed)


def _resolve_effects(
    drawing_kind: str,
    drawing_props: Mapping[str, Any],
    requested: Tuple[Effect, ...],
    limits: DrawingLimits,
) -> Tuple[Effect, ...]:
    if drawing_kind == KIND_CAPTION:
        applicable = (EFFECT_FADE, EFFECT_COLOUR_TO)
    elif drawing_kind in (KIND_TEXT, KIND_IMAGE, KIND_GROUP, KIND_SPOTLIGHT):
        applicable = (EFFECT_FADE,)
    elif drawing_kind in STROKE_KINDS:
        applicable = (EFFECT_FADE, EFFECT_GLOW, EFFECT_DRAW_ON, EFFECT_COLOUR_TO)
    else:
        applicable = (EFFECT_FADE, EFFECT_PULSE, EFFECT_GLOW, EFFECT_DRAW_ON, EFFECT_COLOUR_TO)

    by_kind: Dict[str, Effect] = {}
    for eff in requested:
        if eff.kind in applicable:
            by_kind[eff.kind] = eff  # last one wins

    # fade is always present (injected if missing, or missing params filled from limits)
    fade_params = dict(by_kind[EFFECT_FADE].params) if EFFECT_FADE in by_kind else {}
    fade_in = fade_params.get("in_ms", limits.fade_in_ms)
    fade_out = fade_params.get("out_ms", limits.fade_out_ms)
    by_kind[EFFECT_FADE] = Effect(
        EFFECT_FADE,
        MappingProxyType({"in_ms": fade_in, "out_ms": fade_out}),
    )

    # pulse: fills missing period_ms, amount from limits
    if EFFECT_PULSE in by_kind:
        p_params = dict(by_kind[EFFECT_PULSE].params)
        period_ms = p_params.get("period_ms", limits.pulse_period_ms)
        amount = p_params.get("amount", limits.pulse_amount)
        by_kind[EFFECT_PULSE] = Effect(
            EFFECT_PULSE,
            MappingProxyType({"period_ms": period_ms, "amount": amount}),
        )

    # glow: fills missing radius from limits; leaves colour out when not given
    if EFFECT_GLOW in by_kind:
        glow_params = dict(by_kind[EFFECT_GLOW].params)
        radius = glow_params.get("radius", limits.glow_radius)
        eff_dict: Dict[str, Any] = {"radius": radius}
        if "colour" in glow_params:
            eff_dict["colour"] = glow_params["colour"]
        by_kind[EFFECT_GLOW] = Effect(
            EFFECT_GLOW,
            MappingProxyType(eff_dict),
        )

    # draw_on: fills missing duration_ms from limits
    if EFFECT_DRAW_ON in by_kind:
        do_params = dict(by_kind[EFFECT_DRAW_ON].params)
        duration_ms = do_params.get("duration_ms", limits.draw_on_ms)
        by_kind[EFFECT_DRAW_ON] = Effect(
            EFFECT_DRAW_ON,
            MappingProxyType({"duration_ms": duration_ms}),
        )

    # colour_to: colour is required (already validated); fills missing duration_ms from limits
    if EFFECT_COLOUR_TO in by_kind:
        ct_params = dict(by_kind[EFFECT_COLOUR_TO].params)
        duration_ms = ct_params.get("duration_ms", limits.colour_to_ms)
        by_kind[EFFECT_COLOUR_TO] = Effect(
            EFFECT_COLOUR_TO,
            MappingProxyType({"colour": ct_params["colour"], "duration_ms": duration_ms}),
        )

    result = tuple(by_kind[k] for k in EFFECT_ORDER if k in by_kind)
    return result[:5]


class DrawingStore:
    def __init__(self, *, clock: Callable[[], float], geometry: Tuple[float, float, float, float],
                 limits: Optional[DrawingLimits] = None):
        self._clock = clock
        self._geometry = tuple(geometry)
        self._limits = limits if limits is not None else DrawingLimits()
        self._items: List[Drawing] = []
        self._next = 1
        self._logged: set = set()
        self.revision = 0

    # -- reading ---------------------------------------------------------------------------

    @property
    def limits(self) -> DrawingLimits:
        return self._limits

    @property
    def overlay_size(self) -> Tuple[float, float]:
        """The overlay's width and height: the local rectangle drawings are placed in."""
        return float(self._geometry[2]), float(self._geometry[3])

    def drawings(self) -> Tuple[Drawing, ...]:
        """Every live drawing in paint order: highlights, markers, captions; by `z` within a kind."""
        return tuple(sorted(self._items, key=lambda d: (_KIND_ORDER.get(d.kind, 99), d.z)))

    def captions(self) -> Tuple[Drawing, ...]:
        """The live non-leaving captions, newest first: slot 0 is the top slot (D13)."""
        return tuple(sorted((d for d in self._items if d.kind == KIND_CAPTION and d.state != "leaving"),
                            key=lambda d: d.z, reverse=True))

    # -- writing ---------------------------------------------------------------------------

    def set_geometry(self, rect: Tuple[float, float, float, float]) -> None:
        """The overlay's new rectangle, for drawings added later (existing ones are not moved)."""
        self._geometry = tuple(rect)

    def apply(self, op: Any) -> None:
        """One store operation. Anything else is a programming error (routing is A2b's job)."""
        now = self._clock()
        if isinstance(op, PutItems):
            changed = self._put_items(op)
        elif isinstance(op, AddCaption):
            changed = self._add_caption(op)
        elif isinstance(op, AddText):
            changed = self._add_text(op)
        elif isinstance(op, PutImage):
            changed = self._put_image(op)
        elif isinstance(op, PutGroup):
            changed = self._put_group(op)
        elif isinstance(op, PutStrokes):
            changed = self._put_strokes(op)
        elif isinstance(op, PutSpotlights):
            changed = self._put_spotlights(op)
        elif isinstance(op, ClearOwner):
            changed = self._mark_leaving(lambda d: d.owner == op.owner, now)
        else:
            raise TypeError(f"not a drawing store operation: {type(op).__name__}")
        if self._update_animating():
            changed = True
        if changed:
            self.revision += 1

    def tick(self) -> bool:
        """Advances states and removes drawings whose fade-out is complete. True when anything changed."""
        now = self._clock()
        changed = False

        kept = []
        for d in self._items:
            fade_eff = next((e for e in d.effects if e.kind == EFFECT_FADE), None)
            if fade_eff is not None:
                in_ms = fade_eff.params.get("in_ms", self._limits.fade_in_ms)
                out_ms = fade_eff.params.get("out_ms", self._limits.fade_out_ms)
            else:
                in_ms = self._limits.fade_in_ms
                out_ms = self._limits.fade_out_ms
            in_sec = in_ms / 1000.0
            out_sec = out_ms / 1000.0

            if d.state == "leaving":
                if d.leave_at is not None and now >= d.leave_at + out_sec:
                    changed = True
                    continue  # removed
                kept.append(d)
            else:
                if d.expires_at is not None and now >= d.expires_at:
                    d = replace(d, state="leaving", leave_at=now)
                    changed = True
                elif d.state == "entering" and now >= d.created_at + in_sec:
                    d = replace(d, state="shown")
                    changed = True
                kept.append(d)

        self._items = kept
        if self._update_animating():
            changed = True
        if changed:
            self.revision += 1
        return changed

    def spotlight_openings(self) -> Tuple[float, Tuple[Tuple[float, float, float], ...]]:
        """What the dim layer shows now: `(presence, circles)`, overlay-local. Each spotlight has its
        own presence from its fade timing, as `tick` reads it (entering: rising over the fade-in;
        shown: 1; leaving: falling over the fade-out from the presence it had when it began to
        leave, so one cleared during its fade-in never jumps up first). The dim's presence is the
        largest of the arriving ones (entering or shown) plus the largest of the leaving ones,
        capped at 1: a spotlight that replaces another keeps the dim at full strength through the
        cross-fade, a lone one comes and goes with its own fade, and spotlights entering together
        open fully while the dim fades in. Each circle is `(cx, cy, r * own / presence)`, so a
        spotlight that comes or goes beside another opens or closes its circle. Circles under 1 px
        are left out."""
        now = self._clock()
        own: List[Tuple[Drawing, float]] = []
        arriving: List[float] = []
        leaving: List[float] = []
        for d in self._items:
            if d.kind != KIND_SPOTLIGHT:
                continue
            fade = next((e for e in d.effects if e.kind == EFFECT_FADE), None)
            params = fade.params if fade is not None else {}
            in_sec = float(params.get("in_ms", self._limits.fade_in_ms)) / 1000.0
            out_sec = float(params.get("out_ms", self._limits.fade_out_ms)) / 1000.0
            if d.state == "leaving":
                leave_at = d.leave_at if d.leave_at is not None else now
                start = min(1.0, (leave_at - d.created_at) / in_sec) if in_sec > 0 else 1.0
                since = now - leave_at
                presence_i = start * (1.0 - since / out_sec) if out_sec > 0 else 0.0
                presence_i = max(0.0, min(1.0, presence_i))
                leaving.append(presence_i)
            else:
                if d.state == "entering":
                    presence_i = (now - d.created_at) / in_sec if in_sec > 0 else 1.0
                else:
                    presence_i = 1.0
                presence_i = max(0.0, min(1.0, presence_i))
                arriving.append(presence_i)
            own.append((d, presence_i))
        presence = min(1.0, max(arriving, default=0.0) + max(leaving, default=0.0))
        if presence <= 0:
            return 0.0, ()
        circles = []
        for d, p in sorted(own, key=lambda item: item[0].z):
            radius = float(d.geometry["r"]) * p / presence
            if radius >= 1.0:
                circles.append((float(d.geometry["cx"]), float(d.geometry["cy"]), radius))
        return presence, tuple(circles)

    def clear(self, owner: Owner) -> None:
        """Marks that owner's drawings of every kind as leaving."""
        now = self._clock()
        changed = self._mark_leaving(lambda d: d.owner == owner, now)
        if self._update_animating():
            changed = True
        if changed:
            self.revision += 1

    def clear_all(self) -> None:
        """Marks everything as leaving (the user's clear, plan D5)."""
        now = self._clock()
        changed = self._mark_leaving(lambda d: True, now)
        if self._update_animating():
            changed = True
        if changed:
            self.revision += 1

    # -- internals -------------------------------------------------------------------------

    def _mark_leaving(self, predicate: Callable[[Drawing], bool], now: float) -> bool:
        changed = False
        new_items = []
        for d in self._items:
            if predicate(d) and d.state != "leaving":
                d = replace(d, state="leaving", leave_at=now)
                changed = True
            new_items.append(d)
        self._items = new_items
        return changed

    def _update_animating(self) -> bool:
        cap = max(0, self._limits.max_animating)
        pulsing = [
            d for d in self._items
            if d.state != "leaving" and any(e.kind == EFFECT_PULSE for e in d.effects)
        ]
        pulsing.sort(key=lambda d: d.z, reverse=True)
        active_ids = {d.id for d in pulsing[:cap]}

        changed = False
        new_items = []
        for d in self._items:
            should_animate = d.id in active_ids
            if d.animate != should_animate:
                d = replace(d, animate=should_animate)
                changed = True
            new_items.append(d)
        self._items = new_items
        return changed

    def _log_cap_once(self, cap: str, owner: Owner, detail: str) -> None:
        key = (cap, owner)
        if key in self._logged:
            return
        self._logged.add(key)
        logger.warning("drawing cap %s hit for owner %s: %s", cap, owner.value, detail)

    def _expires_at(self, owner: Owner, duration: Any, now: float) -> Optional[float]:
        if _positive_finite(duration):
            return now + float(duration)
        if owner == Owner.OUTSIDE:
            return now + self._limits.outside_default_lifetime_sec
        return None

    def _new(self, owner: Owner, kind: str, geometry: Mapping[str, Any], props: Mapping[str, Any],
             now: float, expires_at: Optional[float], effects: Tuple[Effect, ...] = (),
             parent: Optional[str] = None) -> Drawing:
        number = self._next
        self._next += 1
        resolved_effects = _resolve_effects(kind, props, effects, self._limits)
        drawing = Drawing(
            id=f"d{number}",
            kind=kind,
            owner=owner,
            geometry=_frozen(geometry),
            props=_frozen(props),
            z=number,
            created_at=now,
            expires_at=expires_at,
            effects=resolved_effects,
            state="entering",
            leave_at=None,
            animate=False,
            parent=parent,
        )
        self._items.append(drawing)
        return drawing

    def _enforce_owner_cap(self, owner: Owner, now: float, protected_ids: Collection[str] = ()) -> bool:
        cap = max(0, self._limits.max_drawings_per_owner)
        mine = [d for d in self._items if d.owner == owner]
        if len(mine) <= cap:
            return False

        protected = set(protected_ids)
        for d in self._items:
            if d.id in protected or (d.parent is not None and d.parent in protected):
                protected.add(d.id)
                if d.parent is not None:
                    protected.add(d.parent)

        leaving_mine = sorted((d for d in mine if d.state == "leaving" and d.id not in protected), key=lambda d: d.z)
        live_mine = sorted((d for d in mine if d.state != "leaving" and d.id not in protected), key=lambda d: d.z)
        candidates = leaving_mine + live_mine

        to_remove = set()
        for d in candidates:
            if d.id in to_remove:
                continue
            family = {d.id}
            if d.kind == KIND_GROUP:
                for item in self._items:
                    if item.parent == d.id:
                        family.add(item.id)
            elif d.parent is not None:
                family.add(d.parent)
                for item in self._items:
                    if item.parent == d.parent:
                        family.add(item.id)

            if family & protected:
                continue

            to_remove.update(family)
            current_mine_left = len([x for x in mine if x.id not in to_remove])
            if current_mine_left <= cap:
                break

        removed_count = len([x for x in mine if x.id in to_remove])
        if removed_count == 0:
            return False
        self._items = [d for d in self._items if d.id not in to_remove]
        self._log_cap_once("max_drawings_per_owner", owner, f"the oldest {removed_count} removed")
        return True

    def _clean_label(self, raw: Any, owner: Owner, *, stringify: bool = True) -> str:
        """Collapse line breaks and cut a label to `max_label_chars`.

        `stringify=True` matches `_put_items`/`_put_strokes` (non-str truthy values become `str(raw)`);
        `stringify=False` matches `_put_group` (non-str values become `""`).
        """
        if stringify:
            label = raw or ""
            if not isinstance(label, str):
                label = str(label)
        else:
            label = raw if isinstance(raw, str) else ""
        label = re.sub(r"[\r\n\u2028\u2029]+", " ", label)
        if len(label) > self._limits.max_label_chars:
            self._log_cap_once("max_label_chars", owner, f"a label of {len(label)} characters cut")
            label = _cut(label, self._limits.max_label_chars)
        return label

    def _cap_command_items(self, raw_items: Any, owner: Owner) -> Tuple[Any, ...]:
        items = tuple(raw_items)
        cap = max(0, self._limits.max_items_per_command)
        if len(items) > cap:
            self._log_cap_once("max_items_per_command", owner, f"{len(items)} items, the first {cap} kept")
            items = items[:cap]
        return items

    def _enforce_created_owner_cap(self, owner: Owner, now: float, created_ids: List[str]) -> None:
        owner_cap = max(0, self._limits.max_drawings_per_owner)
        self._enforce_owner_cap(owner, now, protected_ids=created_ids[-owner_cap:] if owner_cap else ())

    def _map_group_point(self, child: Mapping[str, Any], transform: Any) -> Optional[Tuple[float, float]]:
        cx, cy = child.get("x"), child.get("y")
        if cx is None or cy is None:
            return None
        try:
            cx, cy = float(cx), float(cy)
        except (ValueError, TypeError):
            # Skip malformed coordinates (non-numeric x/y).
            return None
        pt = transform.map_point(cx, cy)
        if pt is None:
            return None
        return local_point(pt[0], pt[1], self._geometry)

    @staticmethod
    def _map_group_quad(
        child: Mapping[str, Any],
        transform: Any,
    ) -> Optional[Tuple[float, float, float, float, Tuple[float, float], Tuple[float, float], Tuple[float, float], Tuple[float, float]]]:
        x, y = child.get("x"), child.get("y")
        w, h = child.get("w"), child.get("h")
        if x is None or y is None or w is None or h is None:
            return None
        try:
            x, y, w, h = float(x), float(y), float(w), float(h)
        except (ValueError, TypeError):
            # Skip malformed rect (non-numeric x/y/w/h).
            return None
        c0 = transform.map_point(x, y)
        c1 = transform.map_point(x + w, y)
        c2 = transform.map_point(x + w, y + h)
        c3 = transform.map_point(x, y + h)
        if c0 is None or c1 is None or c2 is None or c3 is None:
            return None
        return x, y, w, h, c0, c1, c2, c3

    def _put_items(self, op: PutItems) -> bool:
        owner = Owner(op.owner)
        if op.kind not in (KIND_MARKER, KIND_HIGHLIGHT):
            raise ValueError(f"PutItems kind must be 'marker' or 'highlight', not {op.kind!r}")
        now = self._clock()
        changed = False
        if op.replace:
            if self._mark_leaving(lambda d: d.owner == owner and d.kind == op.kind and d.parent is None, now):
                changed = True

        items = self._cap_command_items(op.items, owner)
        if not items:
            return changed

        expires_at = self._expires_at(owner, op.duration, now)
        parsed_effs = op.effects if isinstance(op.effects, tuple) else parse_effects(op.effects)
        created_ids = []
        for geometry, props in items:
            gx, gy = float(geometry["x"]), float(geometry["y"])
            lx, ly = local_point(gx, gy, self._geometry)
            label = self._clean_label(props.get("label"), owner, stringify=True)
            color = props.get("color") or ""
            if op.kind == KIND_MARKER:
                local = {"x": lx, "y": ly}
            else:
                local = {"x": lx, "y": ly, "w": float(geometry.get("w", 0)), "h": float(geometry.get("h", 0))}
            created = self._new(owner, op.kind, local, {"label": label, "color": color}, now, expires_at, parsed_effs)
            created_ids.append(created.id)
            changed = True
        self._enforce_created_owner_cap(owner, now, created_ids)
        return changed

    def _put_strokes(self, op: PutStrokes) -> bool:
        owner = Owner(op.owner)
        now = self._clock()
        changed = False
        if op.replace:
            if self._mark_leaving(lambda d: d.owner == owner and d.kind in STROKE_KINDS, now):
                changed = True

        items = self._cap_command_items(op.items, owner)
        if not items:
            return changed

        expires_at = self._expires_at(owner, op.duration, now)
        parsed_effs = op.effects if isinstance(op.effects, tuple) else parse_effects(op.effects)
        created_ids = []
        for kind, geometry, props in items:
            if kind not in STROKE_KINDS:
                raise ValueError(f"PutStrokes kind must be 'line', 'path', 'ellipse' or 'mark', not {kind!r}")
            local_geometry = self._stroke_geometry(owner, kind, geometry)
            if local_geometry is None:
                continue
            label = self._clean_label(props.get("label"), owner, stringify=True)
            color = props.get("color") or ""
            created = self._new(owner, kind, local_geometry, {"label": label, "color": color},
                                now, expires_at, parsed_effs)
            created_ids.append(created.id)
            changed = True
        self._enforce_created_owner_cap(owner, now, created_ids)
        return changed

    def _stroke_geometry(self, owner: Owner, kind: str, geometry: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """A stroke's stored geometry from the op's global one: points converted to overlay-local
        and clamped, the SVG data built. None when fewer than two points are usable (an ellipse or
        a mark without a usable size is not stored either)."""
        if kind == KIND_ELLIPSE:
            return self._ellipse_geometry(geometry)
        if kind == KIND_MARK:
            return self._mark_geometry(geometry)
        local: List[Tuple[float, float]] = []
        for raw in geometry.get("points") or ():
            try:
                gx, gy = float(raw[0]), float(raw[1])
            except (TypeError, ValueError, IndexError, KeyError):
                # Skip malformed point entry (non-numeric or missing x/y).
                continue
            if not (math.isfinite(gx) and math.isfinite(gy)):
                continue
            point = local_point(gx, gy, self._geometry)
            if not local or local[-1] != point:  # clamping can make neighbours equal
                local.append(point)
        want_closed = False
        if kind != KIND_LINE:
            # A path that ends where it started is closed, flag or not; the repeated last point goes.
            want_closed = bool(geometry.get("closed")) or (len(local) > 2 and local[-1] == local[0])
            if want_closed and len(local) > 1 and local[-1] == local[0]:
                local = local[:-1]
        max_points = 2 if kind == KIND_LINE else max(2, self._limits.max_points_per_path)
        if len(local) > max_points:
            self._log_cap_once("max_points_per_path", owner, f"{len(local)} points, the first {max_points} kept")
            local = local[:max_points]
        if len(local) < 2:
            return None
        width_px = strokes.WIDTHS.get(geometry.get("width"), strokes.WIDTHS[strokes.DEFAULT_WIDTH])
        points = [[x, y] for x, y in local]
        if kind == KIND_LINE:
            heads = geometry.get("heads")
            if heads not in ("none", "start", "end", "both"):
                heads = "none"
            return {"points": points, "heads": heads, "width_px": width_px,
                    "svg": strokes.svg_path(local)}
        closed = want_closed and len(local) > 2
        smooth = bool(geometry.get("smooth"))
        return {"points": points, "closed": closed, "smooth": smooth, "width_px": width_px,
                "svg": strokes.svg_path(local, closed=closed, smooth=smooth)}

    @staticmethod
    def _finite(geometry: Mapping[str, Any], *names: str) -> Optional[List[float]]:
        """The named geometry values as finite floats, or None when any is missing or not one."""
        out = []
        for name in names:
            value = geometry.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            number = float(value)
            if not math.isfinite(number):
                return None
            out.append(number)
        return out

    def _ellipse_geometry(self, geometry: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """An ellipse's stored geometry: the centre overlay-local and clamped, radii in [4, 4000]
        (`ry` defaults to `rx`). None without a finite centre and a positive `rx`."""
        values = self._finite(geometry, "x", "y", "rx")
        if values is None or values[2] <= 0:
            return None
        ry = self._finite(geometry, "ry")
        if ry is None or ry[0] <= 0:
            ry = [values[2]]
        rx, ry_px = (max(4.0, min(4000.0, v)) for v in (values[2], ry[0]))
        cx, cy = local_point(values[0], values[1], self._geometry)
        width_px = strokes.WIDTHS.get(geometry.get("width"), strokes.WIDTHS[strokes.DEFAULT_WIDTH])
        return {"cx": cx, "cy": cy, "rx": rx, "ry": ry_px, "width_px": width_px,
                "svg": strokes.ellipse_svg(cx, cy, rx, ry_px), "label_at": [cx, cy - ry_px]}

    def _mark_geometry(self, geometry: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """A mark's stored geometry: the box's corners overlay-local and clamped; an underline sits
        2 px plus half the stroke below the box, a strike-through at its vertical middle, both from
        its left to its right edge; the label hangs from the top centre of the box. None without a finite box of positive size."""
        values = self._finite(geometry, "x", "y", "w", "h")
        if values is None or values[2] <= 0 or values[3] <= 0:
            return None
        x1, y1 = local_point(values[0], values[1], self._geometry)
        x2, y2 = local_point(values[0] + values[2], values[1] + values[3], self._geometry)
        if x2 <= x1:
            return None
        width_px = strokes.WIDTHS.get(geometry.get("width"), strokes.WIDTHS[strokes.DEFAULT_WIDTH])
        style = geometry.get("style")
        if style not in ("underline", "strike"):
            style = "underline"
        y = y2 + 2 + width_px / 2.0 if style == "underline" else (y1 + y2) / 2.0
        points = [[x1, y], [x2, y]]
        return {"points": points, "style": style, "width_px": width_px,
                "svg": strokes.svg_path([(x1, y), (x2, y)]), "label_at": [(x1 + x2) / 2.0, y1]}

    def _put_spotlights(self, op: PutSpotlights) -> bool:
        owner = Owner(op.owner)
        now = self._clock()
        changed = False
        if op.replace:
            if self._mark_leaving(lambda d: d.owner == owner and d.kind == KIND_SPOTLIGHT, now):
                changed = True

        items = self._cap_command_items(op.items, owner)

        expires_at = self._expires_at(owner, op.duration, now)
        parsed_effs = op.effects if isinstance(op.effects, tuple) else parse_effects(op.effects)
        created_ids = []
        for geometry, _props in items:
            values = self._finite(geometry, "cx", "cy", "r")
            if values is None or values[2] <= 0:
                continue
            cx, cy = local_point(values[0], values[1], self._geometry)
            created = self._new(owner, KIND_SPOTLIGHT, {"cx": cx, "cy": cy, "r": min(4000.0, values[2])}, {},
                                now, expires_at, parsed_effs)
            created_ids.append(created.id)
            changed = True
        if not created_ids:
            return changed

        # The screen-wide cap: the oldest non-leaving spotlights of any owner go first.
        max_spotlights = max(0, self._limits.max_spotlights)
        live = sorted((d for d in self._items if d.kind == KIND_SPOTLIGHT and d.state != "leaving"),
                      key=lambda d: d.z)
        for d in live[:max(0, len(live) - max_spotlights)]:
            self._log_cap_once("max_spotlights", d.owner, "the oldest spotlight removed early")
            self._mark_leaving(lambda x, gone=d.id: x.id == gone, now)
        self._enforce_created_owner_cap(owner, now, created_ids)
        return True

    def _add_caption(self, op: AddCaption) -> bool:
        owner = Owner(op.owner)
        text = op.text if isinstance(op.text, str) else ("" if op.text is None else str(op.text))
        text = re.sub(r"[\r\n\u2028\u2029]+", " ", text)
        if not text.strip():
            return False
        duration = op.duration
        if (owner != Owner.OUTSIDE and isinstance(duration, (int, float)) and not isinstance(duration, bool)
                and math.isfinite(duration) and duration <= 0):
            return False  # no lifetime at all: it would only flash, and could push a live caption out
        if len(text) > self._limits.max_caption_chars:
            self._log_cap_once("max_caption_chars", owner, f"a caption of {len(text)} characters cut")
            text = _cut(text, self._limits.max_caption_chars)
        now = self._clock()
        parsed_effs = op.effects if isinstance(op.effects, tuple) else parse_effects(op.effects)
        caption_d = self._new(owner, KIND_CAPTION, {}, {"text": text}, now,
                              self._expires_at(owner, op.duration, now), parsed_effs)
        self._enforce_owner_cap(owner, now, protected_ids={caption_d.id})
        self._enforce_caption_cap(owner, now)
        return True

    def _enforce_caption_cap(self, owner: Owner, now: float) -> bool:
        cap = max(0, self._limits.max_captions)
        active_captions = sorted(
            (d for d in self._items if d.kind == KIND_CAPTION and d.state != "leaving"),
            key=lambda d: (d.created_at, d.z)
        )
        extra = len(active_captions) - cap
        changed = False
        if extra > 0:
            target_ids = {d.id for d in active_captions[:extra]}
            any_marked = False
            new_items = []
            for d in self._items:
                if d.id in target_ids and d.state != "leaving":
                    d = replace(d, state="leaving", leave_at=now)
                    any_marked = True
                    changed = True
                new_items.append(d)
            self._items = new_items
            if any_marked:
                self._log_cap_once("max_captions", owner, f"the oldest {extra} removed early")
        return changed

    def _add_text(self, op: AddText) -> bool:
        owner = Owner(op.owner)
        now = self._clock()
        changed = False
        if op.replace:
            if self._mark_leaving(lambda d: d.owner == owner and d.kind == KIND_TEXT, now):
                changed = True

        gx, gy = float(op.x), float(op.y)
        lx, ly = local_point(gx, gy, self._geometry)
        local = {"x": lx, "y": ly}

        text = self._clean_note_text(op.text, owner)

        style = op.style if op.style in ("outline", "plate") else "auto"
        color = op.color if isinstance(op.color, str) and op.color else self._limits.text_note_color
        expires_at = self._expires_at(owner, op.duration, now)
        parsed_effs = op.effects if isinstance(op.effects, tuple) else parse_effects(op.effects)

        props = {"text": text, "color": color, "style": style}
        text_d = self._new(owner, KIND_TEXT, local, props, now, expires_at, parsed_effs)
        self._enforce_owner_cap(owner, now, protected_ids={text_d.id})
        return True
    def _clean_note_text(self, text: Any, owner: Owner) -> str:
        text_str = text if isinstance(text, str) else ("" if text is None else str(text))
        text_str = re.sub(r"\r\n|\r|\u2028|\u2029", "\n", text_str)
        lines = text_str.split("\n")
        if len(lines) > self._limits.max_note_lines:
            self._log_cap_once(
                "max_note_lines",
                owner,
                f"{len(lines)} lines, joined to {self._limits.max_note_lines}",
            )
            limit = self._limits.max_note_lines
            if limit <= 1:
                text_str = " ".join(lines)
            else:
                text_str = "\n".join(lines[:limit - 1] + [" ".join(lines[limit - 1:])])

        if len(text_str) > self._limits.max_note_chars:
            self._log_cap_once(
                "max_note_chars",
                owner,
                f"a text note of {len(text_str)} characters cut",
            )
            text_str = _cut(text_str, self._limits.max_note_chars)
        return text_str

    def _put_image(self, op: PutImage) -> bool:
        if not (isinstance(op.image_id, str) and FIG_ID_PATTERN.match(op.image_id)):
            return False
        now = self._clock()
        changed = False
        if op.replace:
            if self._mark_leaving(lambda d: d.owner == op.owner and d.kind == KIND_IMAGE and d.parent is None, now):
                changed = True

        gx, gy = float(op.x), float(op.y)
        lx, ly = local_point(gx, gy, self._geometry)
        vw = max(1.0, float(self._geometry[2]))
        vh = max(1.0, float(self._geometry[3]))
        w = min(max(1.0, float(op.w)), vw)
        h = min(max(1.0, float(op.h)), vh)

        fit = op.fit if op.fit in ("contain", "stretch") else "contain"
        props = {"image_id": op.image_id, "fit": fit}
        geometry = {"x": lx, "y": ly, "w": w, "h": h}
        expires_at = self._expires_at(op.owner, op.duration, now)
        parsed_effs = op.effects if isinstance(op.effects, tuple) else parse_effects(op.effects)
        image_d = self._new(op.owner, KIND_IMAGE, geometry, props, now, expires_at, parsed_effs)
        self._enforce_owner_cap(op.owner, now, protected_ids={image_d.id})
        return True

    def _cap_group_children(
        self,
        children: Tuple[Mapping[str, Any], ...],
        owner: Owner,
    ) -> Tuple[Mapping[str, Any], ...]:
        max_kids = min(max(0, self._limits.max_drawings_per_owner - 1), max(0, self._limits.max_items_per_command))
        if len(children) > max_kids:
            cap_name = (
                "max_drawings_per_owner"
                if (self._limits.max_drawings_per_owner - 1) <= self._limits.max_items_per_command
                else "max_items_per_command"
            )
            self._log_cap_once(cap_name, owner, f"{len(children)} children, kept {max_kids}")
            return children[:max_kids]
        return children

    def _group_marker_child(
        self,
        child: Mapping[str, Any],
        transform: Any,
        owner: Owner,
    ) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        pt = self._map_group_point(child, transform)
        if pt is None:
            return None
        lx, ly = pt
        label = self._clean_label(child.get("label"), owner, stringify=False)
        color = child.get("color")
        if not isinstance(color, str):
            color = ""
        return (KIND_MARKER, {"x": lx, "y": ly}, {"label": label, "color": color})

    def _group_text_child(
        self,
        child: Mapping[str, Any],
        transform: Any,
        owner: Owner,
    ) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        pt = self._map_group_point(child, transform)
        if pt is None:
            return None
        lx, ly = pt
        text_clean = self._clean_note_text(child.get("text", ""), owner)
        style_val = child.get("style", "auto")
        style = style_val if style_val in ("outline", "plate") else "auto"
        color_val = child.get("color")
        color = color_val if (isinstance(color_val, str) and color_val) else self._limits.text_note_color
        return (KIND_TEXT, {"x": lx, "y": ly}, {"text": text_clean, "color": color, "style": style})

    def _group_highlight_child(
        self,
        child: Mapping[str, Any],
        transform: Any,
        owner: Owner,
    ) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        mapped = self._map_group_quad(child, transform)
        if mapped is None:
            return None
        _x, _y, _w, _h, c0, c1, c2, c3 = mapped
        quad = [list(local_point(c[0], c[1], self._geometry)) for c in (c0, c1, c2, c3)]
        label = self._clean_label(child.get("label"), owner, stringify=False)
        color = child.get("color")
        if not isinstance(color, str):
            color = ""
        return (KIND_HIGHLIGHT, {"quad": quad}, {"label": label, "color": color})

    @staticmethod
    def _group_image_child(
        child: Mapping[str, Any],
        transform: Any,
        transform_cls: Any,
        bounds: Tuple[float, float, float, float],
    ) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        mapped = DrawingStore._map_group_quad(child, transform)
        if mapped is None:
            return None
        x, y, w, h, c0, c1, c2, c3 = mapped
        if w < 1.0 or h < 1.0:
            return None
        image_id = child.get("image_id")
        if not (isinstance(image_id, str) and FIG_ID_PATTERN.match(image_id)):
            return None
        fit = child.get("fit", "contain")
        if fit not in ("contain", "stretch"):
            fit = "contain"

        vx, vy, vw, vh = bounds
        dst_quad = [(c0[0] - vx, c0[1] - vy), (c1[0] - vx, c1[1] - vy),
                    (c2[0] - vx, c2[1] - vy), (c3[0] - vx, c3[1] - vy)]
        if any(ptx < -vw or ptx > 2.0 * vw or pty < -vh or pty > 2.0 * vh for ptx, pty in dst_quad):
            return None

        src_quad = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        img_trans = transform_cls.quad_to_quad(src_quad, dst_quad)
        if img_trans is None:
            return None
        return (
            KIND_IMAGE,
            {"x": x, "y": y, "w": w, "h": h, "matrix": list(img_trans.matrix)},
            {"image_id": image_id, "fit": fit},
        )

    def _clean_group_child(
        self,
        child: Any,
        transform: Any,
        transform_cls: Any,
        owner: Owner,
        bounds: Tuple[float, float, float, float],
    ) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        if not isinstance(child, dict):
            return None
        ckind = child.get("kind")
        if ckind == KIND_MARKER:
            return self._group_marker_child(child, transform, owner)
        if ckind == KIND_TEXT:
            return self._group_text_child(child, transform, owner)
        if ckind == KIND_HIGHLIGHT:
            return self._group_highlight_child(child, transform, owner)
        if ckind == KIND_IMAGE:
            return self._group_image_child(child, transform, transform_cls, bounds)
        return None

    def _put_group(self, op: PutGroup) -> bool:
        if op.transform is None:
            return False
        from src.overlay.drawing.transform import Transform
        if not isinstance(op.transform, Transform):
            return False

        kids = self._cap_group_children(op.children, op.owner)
        vx, vy, vw, vh = self._geometry
        bounds = (vx, vy, max(1.0, float(vw)), max(1.0, float(vh)))

        valid_children = []
        for child in kids:
            cleaned = self._clean_group_child(child, op.transform, Transform, op.owner, bounds)
            if cleaned is not None:
                valid_children.append(cleaned)
        if not valid_children:
            return False

        now = self._clock()
        if op.replace:
            replaced_group_ids = {d.id for d in self._items if d.owner == op.owner and d.kind == KIND_GROUP}
            self._mark_leaving(
                lambda d: d.id in replaced_group_ids or (d.parent is not None and d.parent in replaced_group_ids),
                now,
            )

        expires_at = self._expires_at(op.owner, op.duration, now)
        parsed_effs = op.effects if isinstance(op.effects, tuple) else parse_effects(op.effects)
        resolved_effs = _resolve_effects(KIND_GROUP, {}, parsed_effs, self._limits)

        group_d = self._new(op.owner, KIND_GROUP, {}, {"matrix": list(op.transform.matrix)}, now, expires_at, resolved_effs)
        created_ids = {group_d.id}
        for ckind, cgeom, cprops in valid_children:
            child_d = self._new(op.owner, ckind, cgeom, cprops, now, expires_at, resolved_effs, parent=group_d.id)
            created_ids.add(child_d.id)

        self._enforce_owner_cap(op.owner, now, protected_ids=created_ids)
        return True
