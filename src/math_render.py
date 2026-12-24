"""
Asynchronous LaTeX math renderer and LRU image cache (#061 M1).

Renders inline (`$...$`, `\\(...\\)`) and display (`$$...$$`, `\\[...\\]`) LaTeX formulas
off the Qt GUI thread using `ziamath` (with SVG 1.1 output rendered through `QSvgRenderer`
into premultiplied ARGB32 `QImage`s at the target device pixel ratio).

All findings and measurements come from the M0 probe (internal notes)
and internal notes:
- `ziamath.config.svg2 = False` is required so `QSvgRenderer` draws glyphs rather than only rules.
- Binary operators `∪ ∩ ∧ ∨ ×` are patched in `ziamath.operators.operators` with `mediummathspace`.
- Unary minus/plus after relations, open parens, or commas is inferred as `prefix` rather than `infix`.
- `\\qed` is mapped to `\\square`.
- Silent ziamath failures (unbalanced `{}` braces and unknown macros emitted as `<mi>\\foo</mi>`)
  are rejected so the caller keeps the readable LaTeX source text.
- Because `ziamath` uses module-level caches, rendering runs on a single background worker thread.
"""

from __future__ import annotations

import collections
import logging
import math
import queue
import re
import threading
from dataclasses import dataclass
from typing import Callable, Optional, Union

from PyQt6.QtCore import QByteArray, QObject, QRectF, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QFont, QFontMetrics, QImage, QPainter, QTextCharFormat
from PyQt6.QtSvg import QSvgRenderer

from src.math_span import MATH_SPAN as _span_pattern
from src.math_span import MAX_SOURCE_CHARS as _span_max_source_chars
from src.theme import COLOR_TEXT_PRIMARY, FONT_FAMILY_UI
from src.math_span import strip_delimiters

logger = logging.getLogger(__name__)

# What a math span is, and the longest formula source accepted: defined in the Qt-free
# `src/math_span.py` (#063 MM4) so `src/stream_text.py` uses the very same pattern. Shared with
# chat_widget.py.
MATH_SPAN = _span_pattern
_MATH_SPAN = MATH_SPAN

# Safety limits refusing oversized formulas before or after layout.
MAX_SOURCE_CHARS = _span_max_source_chars
MAX_IMAGE_DIMENSION = 4096

# Default LRU bounds: 256 rendered formulas or 16 MB of QImage pixel buffers.
DEFAULT_CACHE_MAX_ENTRIES = 256
DEFAULT_CACHE_MAX_BYTES = 16 * 1024 * 1024

# Top-level relations where long inline formulas may wrap (breaking after the relation, as TeX does).
# Longer macro names precede shorter prefixes (\implies before \iff, \leq before \le, \geq before \ge).
_RELATION_MACROS = (
    r"\implies",
    r"\approx",
    r"\equiv",
    r"\iff",
    r"\leq",
    r"\geq",
    r"\neq",
    r"\le",
    r"\ge",
    r"\to",
)
_RELATION_CHARS = ("=", "<", ">")

_QED_PATTERN = re.compile(r"\\qed(?![a-zA-Z])")

# Operators spaced as mediummathspace when used as infix binary operators (note 22).
_INFIX_MEDIUM_OPERATORS = ("∪", "∩", "∧", "∨", "×")

# Preceding `<mo>` tokens after which `-` / `\u2212` / `+` is a unary prefix operator, not infix.
_UNARY_PREDECESSOR_MOS = frozenset({
    "=", "(", ",", "[", "{", "<", ">",
    "\u2264", "\u2265", "\u2260", "\u2248", "\u2261",
    "\u2192", "\u21d2", "\u21d4", ":", ";",
})

CacheKey = tuple[str, bool, float, str, float]


class MathRenderError(ValueError):
    """Raised when a formula is malformed, contains unknown macros, or exceeds safety limits."""


@dataclass(frozen=True)
class FontMetricsSnapshot:
    """Thread-safe snapshot of `QFontMetrics` values needed by `pad()`."""
    ascent_px: float
    descent_px: float
    x_height_px: float

    def ascent(self) -> float:
        return self.ascent_px

    def descent(self) -> float:
        return self.descent_px

    def xHeight(self) -> float:  # noqa: N802 -- matches QFontMetrics.xHeight
        return self.x_height_px

    @classmethod
    def from_font(cls, font: QFont) -> "FontMetricsSnapshot":
        fm = QFontMetrics(font)
        return cls(
            ascent_px=float(fm.ascent()),
            descent_px=float(fm.descent()),
            x_height_px=float(fm.xHeight()),
        )




def font_pixel_size(font: Union[QFont, float, int, None]) -> float:
    """Convert a `QFont` (or point size) to CSS pixels (`pt * 96 / 72`, 10 pt = 13.33 px)."""
    if isinstance(font, (int, float)):
        pt = float(font) if font > 0 else 10.0
        return round(pt * 96.0 / 72.0, 2)
    if isinstance(font, QFont):
        pt = font.pointSizeF()
        if pt > 0:
            return round(pt * 96.0 / 72.0, 2)
        px = font.pixelSize()
        if px > 0:
            return round(float(px), 2)
    return round(10.0 * 96.0 / 72.0, 2)


def make_cache_key(
    source: str,
    display: bool,
    font: Union[QFont, float, int, None],
    colour: str = COLOR_TEXT_PRIMARY,
    dpr: float = 1.0,
) -> CacheKey:
    """Build the canonical cache key `(source, display, pixel_size, colour, dpr)`."""
    return (
        source,
        bool(display),
        font_pixel_size(font),
        str(colour),
        round(float(dpr) if dpr and dpr > 0 else 1.0, 2),
    )


def has_balanced_braces(source: str) -> bool:
    """Return True if `{` and `}` are balanced in `source` (ignoring escaped `\\{` and `\\}`)."""
    depth = 0
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch == "\\":
            # Skip escaped character (e.g. \\, \{, \})
            if i + 1 < n and not source[i + 1].isalpha():
                i += 2
                continue
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0


def apply_source_mappings(source: str) -> str:
    """Apply pre-render LaTeX source mappings (`\\qed -> \\square`)."""
    return _QED_PATTERN.sub(r"\\square", source)


def has_unknown_macros(mathml_element) -> bool:
    """Return True if any MathML element is `<merror>` or has text starting with `\\`."""
    for elem in mathml_element.iter():
        if elem.tag == "merror":
            return True
        text = (elem.text or "").lstrip()
        if text.startswith("\\") and len(text) > 1:
            return True
    return False


# Guarded by _ziamath_lock; set once on first math worker use.
_ziamath_lock = threading.Lock()
_ziamath_configured = False


def ensure_ziamath_configured():
    """Configure `ziamath` once on first worker use (SVG 1.1, infix operator spacing, unary minus)."""
    global _ziamath_configured
    import ziamath as zm
    import ziamath.operators as zm_ops
    from ziamath.nodes import mrow as zm_mrow

    with _ziamath_lock:
        zm.config.svg2 = False
        for ch in _INFIX_MEDIUM_OPERATORS:
            zm_ops.operators[(ch, "infix")] = {
                "lspace": "mediummathspace",
                "rspace": "mediummathspace",
            }
        if not _ziamath_configured:
            orig_infer = zm_mrow.infer_opform

            def _patched_infer_opform(i: int, child, parent) -> None:
                orig_infer(i, child, parent)
                if (
                    child.get("form") == "infix"
                    and (child.text or "").strip() in ("\u2212", "-", "+")
                    and i > 0
                ):
                    prev = parent.element[i - 1]
                    if prev.tag == "mo" and (prev.text or "").strip() in _UNARY_PREDECESSOR_MOS:
                        child.set("form", "prefix")

            zm_mrow.infer_opform = _patched_infer_opform
            _ziamath_configured = True
    return zm


def render(
    src: str,
    display: bool,
    px: float,
    color_hex: str,
    dpr: float,
) -> tuple[QImage, float]:
    """Render LaTeX `src` into a premultiplied ARGB32 `QImage` and return `(img, baseline_px)`.

    Raises `MathRenderError` if `src` is empty, exceeds `MAX_SOURCE_CHARS`, has unbalanced braces,
    emits an unknown macro in MathML, fails inside `ziamath`/`QSvgRenderer`, or exceeds
    `MAX_IMAGE_DIMENSION`.
    """
    if not isinstance(src, str) or not src.strip():
        raise MathRenderError("Empty math source")
    if len(src) > MAX_SOURCE_CHARS:
        raise MathRenderError(f"Math source length {len(src)} exceeds limit {MAX_SOURCE_CHARS}")
    if not has_balanced_braces(src):
        raise MathRenderError("Unbalanced braces in math source")

    zm = ensure_ziamath_configured()
    mapped_src = apply_source_mappings(src)

    try:
        m = zm.Latex(mapped_src, size=px, color=color_hex, inline=not display, margin=0)
    except Exception as exc:
        raise MathRenderError(f"ziamath failed: {exc}") from exc

    if has_unknown_macros(m.mathml):
        raise MathRenderError("Unknown LaTeX macro in MathML output")

    try:
        svg_bytes = m.svg().encode("utf-8")
    except Exception as exc:
        raise MathRenderError(f"SVG generation failed: {exc}") from exc

    r = QSvgRenderer(QByteArray(svg_bytes))
    if not r.isValid():
        raise MathRenderError("Invalid SVG produced by renderer")

    vb = r.viewBoxF()
    if vb.width() <= 0 or vb.height() <= 0:
        raise MathRenderError("Empty SVG viewBox")

    base = float(m.node.bbox.ymax + m.margin)
    shift = (math.ceil(base * dpr) - base * dpr) / dpr  # baseline on a whole device pixel
    w_px = math.ceil(vb.width() * dpr)
    h_px = math.ceil((vb.height() + shift) * dpr)

    if w_px <= 0 or h_px <= 0 or w_px > MAX_IMAGE_DIMENSION or h_px > MAX_IMAGE_DIMENSION:
        raise MathRenderError(f"Rendered math dimensions {w_px}x{h_px} exceed safety limit")

    img = QImage(w_px, h_px, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    img.setDevicePixelRatio(dpr)
    p = QPainter(img)
    r.render(p, QRectF(0, shift, vb.width(), vb.height()))
    p.end()
    return img, base + shift


def pad(
    img: QImage,
    base: float,
    fm: Union[QFontMetrics, FontMetricsSnapshot],
    dpr: float,
) -> tuple[QImage, QTextCharFormat.VerticalAlignment]:
    """Pad an inline formula image according to the M0 hybrid alignment rule."""
    h = img.height() / dpr
    d = h - base
    descent = float(fm.descent())
    if d <= descent:
        top = 0.0
        bottom = descent - d
        align = QTextCharFormat.VerticalAlignment.AlignBaseline
    else:
        hx = float(fm.xHeight()) / 2.0
        ascent = float(fm.ascent())
        big_a = math.ceil(max(base, d + hx, ascent, descent + hx) * dpr) / dpr
        top = big_a - base
        bottom = (big_a - hx) - d
        align = QTextCharFormat.VerticalAlignment.AlignMiddle

    out_h = max(1, math.ceil((h + top + bottom) * dpr))
    out = QImage(img.width(), out_h, QImage.Format.Format_ARGB32_Premultiplied)
    out.fill(0)
    out.setDevicePixelRatio(dpr)
    p = QPainter(out)
    p.drawImage(QRectF(0, top, img.width() / dpr, h), img)
    p.end()
    out.vertical_alignment = align
    out.alignment = align
    out.baseline = base + top
    return out, align


def _consume_delimiter(source: str, pos: int) -> int:
    """Advance past a `\\left` or `\\right` delimiter token starting at or after `pos`."""
    n = len(source)
    while pos < n and source[pos].isspace():
        pos += 1
    if pos >= n:
        return pos
    if source[pos] == "\\":
        pos += 1
        if pos < n and source[pos].isalpha():
            while pos < n and source[pos].isalpha():
                pos += 1
        elif pos < n:
            pos += 1
        return pos
    return pos + 1


def _consume_brace_group(source: str, pos: int) -> int:
    """Advance past an optional `{...}` group after `\\begin` or `\\end`."""
    n = len(source)
    while pos < n and source[pos].isspace():
        pos += 1
    if pos < n and source[pos] == "{":
        depth = 0
        while pos < n:
            if source[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            if source[pos] == "{":
                depth += 1
            elif source[pos] == "}":
                depth -= 1
                if depth == 0:
                    return pos + 1
            pos += 1
    return pos


def _match_relation_at(source: str, pos: int) -> Optional[int]:
    """If a top-level relation starts at `pos`, return its end index; otherwise `None`."""
    ch = source[pos]
    if ch in _RELATION_CHARS:
        # Consume contiguous '=' / '<' / '>' characters (e.g. '==') as one relation token
        end = pos + 1
        while end < len(source) and source[end] == "=":
            end += 1
        return end
    if ch == "\\":
        for macro in _RELATION_MACROS:
            if source.startswith(macro, pos):
                end = pos + len(macro)
                if end == len(source) or not source[end].isalpha():
                    return end
    return None


def split_at_relations(source: str) -> list[str]:
    """Split `source` after top-level relations (`=`, `<`, `>`, `\\le`, `\\ge`, `\\leq`, `\\geq`,
    `\\neq`, `\\approx`, `\\equiv`, `\\to`, `\\iff`, `\\implies`) at depth 0 (outside `{}`,
    `\\left...\\right`, and `\\begin...\\end`).
    """
    if not source or not source.strip():
        return [source] if source else []

    pieces: list[str] = []
    brace_depth = 0
    left_right_depth = 0
    env_depth = 0
    piece_start = 0
    has_lhs_token = False

    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch.isspace():
            i += 1
            continue

        # Check for \left, \right, \begin, \end before generic backslash handling
        if ch == "\\":
            if source.startswith(r"\left", i) and (i + 5 == n or not source[i + 5].isalpha()):
                left_right_depth += 1
                has_lhs_token = True
                i = _consume_delimiter(source, i + 5)
                continue
            if source.startswith(r"\right", i) and (i + 6 == n or not source[i + 6].isalpha()):
                i = _consume_delimiter(source, i + 6)
                left_right_depth = max(0, left_right_depth - 1)
                has_lhs_token = True
                continue
            if source.startswith(r"\begin", i) and (i + 6 == n or not source[i + 6].isalpha()):
                env_depth += 1
                has_lhs_token = True
                i = _consume_brace_group(source, i + 6)
                continue
            if source.startswith(r"\end", i) and (i + 4 == n or not source[i + 4].isalpha()):
                i = _consume_brace_group(source, i + 4)
                env_depth = max(0, env_depth - 1)
                has_lhs_token = True
                continue

            # Escaped non-alpha character (e.g. \{, \}, \\)
            if i + 1 < n and not source[i + 1].isalpha():
                has_lhs_token = True
                i += 2
                continue

        if ch == "{":
            brace_depth += 1
            has_lhs_token = True
            i += 1
            continue
        if ch == "}":
            brace_depth = max(0, brace_depth - 1)
            has_lhs_token = True
            i += 1
            continue

        if brace_depth == 0 and left_right_depth == 0 and env_depth == 0:
            rel_end = _match_relation_at(source, i)
            if rel_end is not None:
                if has_lhs_token and source[rel_end:].strip():
                    piece = source[piece_start:rel_end].strip()
                    if piece:
                        pieces.append(piece)
                    piece_start = rel_end
                    has_lhs_token = False
                i = rel_end
                continue

        has_lhs_token = True
        if ch == "\\":
            i += 1
            while i < n and source[i].isalpha():
                i += 1
        else:
            i += 1

    tail = source[piece_start:].strip()
    if tail:
        pieces.append(tail)
    elif not pieces:
        pieces.append(source.strip())
    return pieces


class MathRenderer(QObject):
    """Single-worker off-thread LaTeX renderer with bounded LRU image cache.

    - `request(source, display, font, colour, dpr) -> Optional[QImage]` returns the cached
      `QImage` (carrying `.vertical_alignment`) or `None` while queuing a background render.
    - `rendered(key)` is emitted on the Qt thread when a background render finishes.
    """

    rendered = pyqtSignal(object)
    _worker_done = pyqtSignal(object)

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
        render_fn: Optional[Callable[[str, bool, float, str, float], tuple[QImage, float]]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(1, int(max_bytes))
        self._render_fn = render_fn or render

        self._lock = threading.Lock()
        self._cache: collections.OrderedDict[CacheKey, QImage] = collections.OrderedDict()
        self._cache_bytes = 0
        self._failed: set[CacheKey] = set()
        self._in_flight: set[CacheKey] = set()
        self._idle_event = threading.Event()
        self._idle_event.set()

        self._queue: queue.Queue[Optional[tuple[CacheKey, FontMetricsSnapshot]]] = queue.Queue()
        self._worker_done.connect(self._on_worker_done)

        self._worker = threading.Thread(
            target=self._worker_loop,
            name="ShadowCursorMathRenderer",
            daemon=True,
        )
        self._worker.start()

    @pyqtSlot(object)
    def _on_worker_done(self, key: object) -> None:
        self.rendered.emit(key)

    @property
    def cache_bytes(self) -> int:
        with self._lock:
            return self._cache_bytes

    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def is_failed(self, key: CacheKey) -> bool:
        with self._lock:
            return key in self._failed

    def request(
        self,
        source: str,
        display: bool,
        font: Union[QFont, float, int, None] = None,
        colour: str = COLOR_TEXT_PRIMARY,
        dpr: float = 1.0,
    ) -> Optional[QImage]:
        """Return the cached `QImage` (with `.vertical_alignment`) or `None`, queuing a render on miss."""
        if isinstance(font, QFont):
            qfont = font
        else:
            qfont = QFont(FONT_FAMILY_UI[0])
            qfont.setPointSizeF(float(font) if isinstance(font, (int, float)) and font > 0 else 10.0)

        key = make_cache_key(source, display, qfont, colour, dpr)

        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached
            if key in self._failed:
                return None
            if key in self._in_flight:
                return None
            self._in_flight.add(key)
            self._idle_event.clear()

        fm_snapshot = FontMetricsSnapshot.from_font(qfont)
        self._queue.put((key, fm_snapshot))
        return None

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """Block until the background render queue is empty (for tests)."""
        return self._idle_event.wait(timeout=timeout)

    def shutdown(self) -> None:
        """Stop the background worker thread cleanly."""
        self._queue.put(None)

    def _store_cached(self, key: CacheKey, img: QImage) -> None:
        img_bytes = max(1, int(img.sizeInBytes()))
        with self._lock:
            if key in self._cache:
                old = self._cache.pop(key)
                self._cache_bytes -= max(1, int(old.sizeInBytes()))
            while self._cache and (
                len(self._cache) >= self.max_entries
                or (self._cache_bytes + img_bytes > self.max_bytes and len(self._cache) >= 1)
            ):
                _, evicted = self._cache.popitem(last=False)
                self._cache_bytes -= max(1, int(evicted.sizeInBytes()))
            self._cache[key] = img
            self._cache_bytes += img_bytes

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            key, fm_snapshot = item
            source, display, px, colour, dpr = key
            try:
                raw_img, base = self._render_fn(source, display, px, colour, dpr)
                if display:
                    final_img = raw_img
                    align = QTextCharFormat.VerticalAlignment.AlignNormal
                    final_img.vertical_alignment = align
                    final_img.alignment = align
                    final_img.baseline = base
                else:
                    final_img, _align = pad(raw_img, base, fm_snapshot, dpr)
                self._store_cached(key, final_img)
            except Exception as exc:
                with self._lock:
                    first_failure = key not in self._failed
                    self._failed.add(key)
                if first_failure:
                    logger.warning("Math render failed for %r: %s", source[:80], exc)
            finally:
                with self._lock:
                    self._in_flight.discard(key)
                    if not self._in_flight and self._queue.empty():
                        self._idle_event.set()
                self._queue.task_done()
                try:
                    self._worker_done.emit(key)
                except RuntimeError:
                    break


# Guarded by _shared_renderer_lock; accessed by GUI thread and callers requesting the singleton.
_shared_renderer: Optional[MathRenderer] = None
_shared_renderer_lock = threading.Lock()


def shared_math_renderer() -> MathRenderer:
    """Return the application-wide `MathRenderer` singleton."""
    global _shared_renderer
    with _shared_renderer_lock:
        if _shared_renderer is not None:
            try:
                _shared_renderer.objectName()
            except RuntimeError:
                _shared_renderer.shutdown()
                _shared_renderer = None
        if _shared_renderer is None:
            _shared_renderer = MathRenderer()
        return _shared_renderer

