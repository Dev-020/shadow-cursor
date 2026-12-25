"""
PyQt6 Transparent Desktop Overlay for Shadow Cursor.
Provides 60 FPS GPU-accelerated rendering of the cursor, flight swoops, and bubbles.

Since backlog #029 the overlay is two windows, not one, so the response card can sit between
them (`src/zorder.py` holds the order and why):

  * `OverlayWindow`  — the cursor and its speech bubble, and the owner of all overlay state,
    the command queue and the single 60 FPS tick.
  * `DrawingsWindow` — everything the model drew: highlights, markers and the caption banner,
    painted in a second window of exactly the same geometry, one layer further back.

Both carry the same hard-rule protections, applied through `apply_layer_protection` and
`protect_layer_handle` so a third layer cannot be added without them.

#038 O7 adds the `AmbientRunPill`: the live run at a glance, painted by `OverlayWindow` itself
(no new window, no input), repainted through its own dirty rectangle only when it changes.

Both windows cover the virtual desktop less one pixel on an edge (#038 issue 19,
`src/overlay_geometry.py`): a window that contains a monitor is a "full-screen app" to Windows,
which then turns on Do Not Disturb. That holds at 100 % display scaling (see that module's
"Limits"). A global point is drawn through `local_point`, clamped to the window, so a point on
the row or column the overlay gave up is still drawn.
"""

import logging
import math
import queue
import re
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from PyQt6.QtCore import QPointF, QRect, QRectF, QTimer, Qt
from PyQt6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPolygonF, QTransform,
)
from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget

from src.command_limiter import OverlayCommandLimiter
from src.transcript import log_once
from src.config import ANIMATION_CONFIG, VISUAL_CONFIG
from src.theme import (
    BORDER_WIDTH_HAIRLINE,
    COLOR_ACCENT_BASE,
    COLOR_ACCENT_LINE,
    COLOR_ACCENT_STRONG,
    COLOR_ACCENT_TINT,
    COLOR_ACCENT_TINT_STRONG,
    COLOR_ACCENT_WASH,
    COLOR_DRAWING_LABEL_PLATE,
    COLOR_DRAWING_PLATE,
    COLOR_DRAWING_POINTER,
    COLOR_DRAWING_TEXT,
    COLOR_LINE_DEFAULT,
    COLOR_POINTER_EDGE,
    COLOR_POINTER_FILL,
    COLOR_SHADOW,
    COLOR_STATUS_ALERT_BASE,
    COLOR_STATUS_ALERT_LINE,
    COLOR_STATUS_ALERT_TEXT,
    COLOR_STATUS_ALERT_TINT,
    COLOR_SURFACE_DEEP,
    COLOR_SURFACE_GLASS,
    COLOR_TEXT_PRIMARY,
    FONT_FAMILY_UI,
    FONT_SIZE_2XS,
    FONT_SIZE_3XL,
    FONT_SIZE_MD,
    FONT_WEIGHT_MEDIUM,
    FONT_WEIGHT_REGULAR,
    FONT_WEIGHT_STRONG,
    OPACITY_BADGE_BORDER,
    OPACITY_BUBBLE,
    OPACITY_DRAWING_FILL,
    OPACITY_MARKER_FILL,
    OPACITY_PLATE,
    OPACITY_SHADOW_PILL,
    OPACITY_SHADOW_SOFT,
    RADIUS_LG,
    RADIUS_MD,
    RADIUS_SM,
    SHADOW_LG,
    SHADOW_MD,
)
from src.overlay.ambient_pill import (
    AmbientRunPill,
    PILL_BADGE_DIAMETER,
    PILL_BADGE_GAP,
    PILL_HEIGHT,
    PILL_PAD_X,
)
from src.overlay.drawing.commands import (
    PointerCommand,
    ResetFlight,
    owner_of,
    to_store_ops,
)
from src.overlay.drawing.engine import choose_drawing_engine
from src.overlay.drawing.model import (
    Drawing,
    DrawingLimits,
    DrawingStore,
    KIND_CAPTION,
    KIND_HIGHLIGHT,
    KIND_MARKER,
    Owner,
    _cut,
)
from src.overlay.pointer import Pointer
from src.overlay.protection import apply_layer_protection, protect_layer_handle
from src.overlay_geometry import local_point
from src.repaint import (
    OverlaySnapshot,
    Rect,
    dirty_rects,
    should_force_full_repaint,
)
from src.win32_window import (
    apply_stacking,
    get_current_mouse_pos,
    get_overlay_geometry,
    get_primary_screen_geometry,
    get_window_rect,
    reassert_topmost,
    set_window_rect,
)
from src.zorder import WindowStack

logger = logging.getLogger(__name__)


_RGBA_RE = re.compile(
    r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9]*\.?[0-9]+)\s*\)",
    re.IGNORECASE,
)


def _qcolor_with_alpha(
    color_css: str,
    alpha_override: Optional[float] = None,
    *,
    scale: float = 1.0,
) -> QColor:
    """Parse a theme CSS color (`#rrggbb` or `rgba(...)`) into a QColor, optionally overriding or scaling alpha."""
    m = _RGBA_RE.fullmatch(color_css.strip()) if isinstance(color_css, str) else None
    if m:
        r, g, b, a = int(m.group(1)), int(m.group(2)), int(m.group(3)), float(m.group(4))
        base = a if alpha_override is None else float(alpha_override)
        return QColor(r, g, b, max(0, min(255, int(round(base * float(scale) * 255.0)))))
    col = QColor(color_css)
    if alpha_override is not None:
        base = float(alpha_override)
    else:
        base = col.alphaF()
    col.setAlpha(max(0, min(255, int(round(base * float(scale) * 255.0)))))
    return col


def _qt_weight(weight: int) -> QFont.Weight:
    if weight >= FONT_WEIGHT_STRONG:
        return QFont.Weight.DemiBold
    if weight >= FONT_WEIGHT_MEDIUM:
        return QFont.Weight.Medium
    return QFont.Weight.Normal


def _make_font(family: str, px: float, weight: int = FONT_WEIGHT_REGULAR) -> QFont:
    font = QFont(family)
    font.setPointSizeF(float(px) * 72.0 / 96.0)
    font.setWeight(_qt_weight(weight))
    return font


def _is_finite_number(value: Any) -> bool:
    """True when value is a real finite number, and not a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        f = float(value)
        return math.isfinite(f)
    except (OverflowError, ValueError):
        return False


class RateLimitedErrorLogger:
    """Logs repeated errors at most once a second per (where, exception_type) key.
    The next line carries how many were suppressed."""
    def __init__(self, clock: Optional[Callable[[], float]] = None, logger_instance: Optional[logging.Logger] = None):
        self._clock = clock if clock is not None else time.time
        self._logger = logger_instance if logger_instance is not None else logger
        self._last_logged: Dict[Tuple[str, type], float] = {}
        self._suppressed: Dict[Tuple[str, type], int] = {}

    def set_clock(self, clock: Callable[[], float]) -> None:
        self._clock = clock

    def log(self, where: str, exc: Exception, details: str = "") -> None:
        key = (where, type(exc))
        now = self._clock()
        last = self._last_logged.get(key)
        if last is None or (now - last) >= 1.0:
            suppressed = self._suppressed.get(key, 0)
            if suppressed > 0:
                self._logger.error("%s: %d error(s) suppressed for %s", where, suppressed, type(exc).__name__)
                self._suppressed[key] = 0
            msg = f"{where}: {type(exc).__name__}: {exc}"
            if details:
                msg = f"{msg} ({details})"
            self._logger.error(msg)
            self._last_logged[key] = now
        else:
            self._suppressed[key] = self._suppressed.get(key, 0) + 1


# GUI thread only (called from overlay error handling on the Qt event loop).
_error_logger = RateLimitedErrorLogger()


def log_rate_limited_error(where: str, exc: Exception, details: str = "", logger_instance: Optional[RateLimitedErrorLogger] = None) -> None:
    target = logger_instance or _error_logger
    target.log(where, exc, details)


class DrawingsWindow(QWidget):
    """
    The bottom layer (#029): everything the model drew — highlights, markers and the caption
    banner — in its own window so the response card can sit above it and under the cursor.

    It holds no state. Geometry, coordinates and lifetimes stay with `OverlayWindow`'s store, which
    passes itself as `source`; this window only paints what is there and decides from the
    store's revision whether anything changed (#081 A2b).
    """

    def __init__(self, source: "OverlayWindow"):
        super().__init__()
        self.source = source
        self.vx, self.vy, self.vw, self.vh = source.vx, source.vy, source.vw, source.vh
        self.setGeometry(self.vx, self.vy, self.vw, self.vh)
        apply_layer_protection(self)
        self._last_painted_revision: Optional[int] = None

    def showEvent(self, event):
        super().showEvent(event)
        protect_layer_handle(self)

    def sync(self, store=None, force_full: bool = False):
        """
        Repaints only when store.revision changed or force_full is True (#081 A2b).
        """
        if store is None:
            store = self.source.store
        if force_full or self._last_painted_revision is None or self._last_painted_revision != store.revision:
            self.update()
            self._last_painted_revision = store.revision

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            # 1. Highlights and markers in paint order from store.drawings()
            for drawing in self.source.store.drawings():
                if getattr(drawing, "state", None) == "leaving":
                    continue
                if getattr(drawing, "parent", None) is not None:
                    continue
                if drawing.kind == KIND_HIGHLIGHT:
                    self._draw_highlight(painter, drawing)
                elif drawing.kind == KIND_MARKER:
                    self._draw_marker(painter, drawing)

            # 2. Captions from store.captions() stacked top-down, slot 0 at y=24.0, 6px gap
            font = _make_font(VISUAL_CONFIG.bubble_font_family, FONT_SIZE_3XL, FONT_WEIGHT_MEDIUM)
            fm = QFontMetrics(font)
            th = fm.height()
            pad_y = 10
            ch = th + pad_y * 2
            gap = 6.0

            cur_y = 24.0
            for caption in self.source.store.captions():
                text = caption.props.get("text", "")
                if text:
                    self._draw_caption(painter, text, y=cur_y)
                    cur_y += ch + gap
        except Exception as exc:
            log_rate_limited_error("DrawingsWindow.paintEvent", exc)
        finally:
            painter.end()

    @staticmethod
    def _unpack_drawing(obj: Any, default_color: str) -> Tuple[Any, str, str, bool]:
        if hasattr(obj, "geometry") and hasattr(obj, "props"):
            return obj.geometry, obj.props.get("label", ""), obj.props.get("color", default_color), True
        return obj, getattr(obj, "label", ""), getattr(obj, "color", default_color), False

    def _draw_marker(self, painter: QPainter, marker: Any):
        """Draws a persistent pin marker with mini label."""
        painter.save()
        try:
            src, label, color_val, is_store = self._unpack_drawing(marker, COLOR_DRAWING_POINTER)
            x = float(src.get("x", 0) if is_store else getattr(src, "x", 0))
            y = float(src.get("y", 0) if is_store else getattr(src, "y", 0))

            color = _qcolor_with_alpha(color_val)

            # Outer ring (a pulse was never implemented; this is a fixed shape)
            painter.setPen(QPen(color, 2))
            painter.setBrush(QBrush(_qcolor_with_alpha(color_val, OPACITY_MARKER_FILL)))
            painter.drawEllipse(QPointF(x, y), 10, 10)

            # Inner dot
            painter.setBrush(QBrush(color))
            painter.drawEllipse(QPointF(x, y), 4, 4)

            # Small label
            if label:
                font = _make_font(VISUAL_CONFIG.bubble_font_family, FONT_SIZE_MD, FONT_WEIGHT_STRONG)
                painter.setFont(font)
                fm = QFontMetrics(font)
                lw = fm.horizontalAdvance(label) + 12
                lh = fm.height() + 4

                lrect = QRectF(x + 14, y - lh / 2, lw, lh)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_DRAWING_LABEL_PLATE)))
                painter.drawRoundedRect(lrect, RADIUS_SM, RADIUS_SM)

                painter.setPen(_qcolor_with_alpha(COLOR_DRAWING_TEXT))
                painter.drawText(lrect, Qt.AlignmentFlag.AlignCenter, label)
        finally:
            painter.restore()

    def _draw_highlight(self, painter: QPainter, region: Any):
        """Draws a rounded box around an area with a small label chip above it."""
        painter.save()
        try:
            src, label, color_val, is_store = self._unpack_drawing(region, VISUAL_CONFIG.highlight_color)
            x = float(src.get("x", 0) if is_store else getattr(src, "x", 0))
            y = float(src.get("y", 0) if is_store else getattr(src, "y", 0))
            w = float(src.get("w", 0) if is_store else getattr(src, "w", 0))
            h = float(src.get("h", 0) if is_store else getattr(src, "h", 0))

            color = _qcolor_with_alpha(color_val)
            rect = QRectF(x, y, w, h)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(_qcolor_with_alpha(color_val, OPACITY_DRAWING_FILL)))
            painter.drawRoundedRect(rect, RADIUS_MD, RADIUS_MD)

            pen = QPen(color, 2.5)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect, RADIUS_MD, RADIUS_MD)

            if label:
                font = _make_font(VISUAL_CONFIG.bubble_font_family, FONT_SIZE_MD, FONT_WEIGHT_STRONG)
                painter.setFont(font)
                fm = QFontMetrics(font)
                lw = fm.horizontalAdvance(label) + 14
                lh = fm.height() + 6
                # Above the box when there is room, otherwise just inside its top edge
                ly = y - lh - 4 if y - lh - 4 >= 0 else y + 4
                lrect = QRectF(x, ly, lw, lh)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_DRAWING_LABEL_PLATE)))
                painter.drawRoundedRect(lrect, RADIUS_SM, RADIUS_SM)
                painter.setPen(color)
                painter.drawText(lrect, Qt.AlignmentFlag.AlignCenter, label)
        finally:
            painter.restore()

    def _draw_caption(self, painter: QPainter, text: str, y: float = 24.0):
        """Draws a centered status / thinking caption at the top of the screen."""
        font = _make_font(VISUAL_CONFIG.bubble_font_family, FONT_SIZE_3XL, FONT_WEIGHT_MEDIUM)
        fm = QFontMetrics(font)

        # Long captions are cut with an ellipsis rather than running off screen
        text = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(200, self.vw - 120))
        tw = fm.horizontalAdvance(text)
        th = fm.height()

        pad_x = 20
        pad_y = 10
        cw = tw + pad_x * 2
        ch = th + pad_y * 2

        cx = (self.vw - cw) / 2.0
        cy = float(y)

        rect = QRectF(cx, cy, cw, ch)

        painter.save()
        try:
            # Drop shadow
            painter.save()
            painter.translate(0, 2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_SHADOW, OPACITY_SHADOW_SOFT)))
            painter.drawRoundedRect(rect, RADIUS_MD, RADIUS_MD)
            painter.restore()

            # Background
            painter.setPen(QPen(QColor(VISUAL_CONFIG.primary_color), 1.5))
            painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_DRAWING_PLATE, OPACITY_PLATE)))
            painter.drawRoundedRect(rect, RADIUS_MD, RADIUS_MD)

            # Text
            painter.setFont(font)
            painter.setPen(_qcolor_with_alpha(COLOR_DRAWING_TEXT))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        finally:
            painter.restore()


def _pointer_attribute(name: str) -> property:
    """A read-write property forwarding `OverlayWindow.<name>` to `self.pointer.<name>`."""
    return property(lambda self: getattr(self.pointer, name),
                    lambda self, value: setattr(self.pointer, name, value),
                    doc=f"The pointer's `{name}` (#081 A1a).")


class OverlayWindow(QMainWindow):
    # Everything that read or wrote these on the window before the Pointer existed still does.
    cursor_x = _pointer_attribute("cursor_x")
    cursor_y = _pointer_attribute("cursor_y")
    cursor_angle = _pointer_attribute("cursor_angle")
    cursor_scale = _pointer_attribute("cursor_scale")
    cursor_color = _pointer_attribute("cursor_color")
    mode = _pointer_attribute("mode")
    active_flight = _pointer_attribute("active_flight")
    flight_start_time = _pointer_attribute("flight_start_time")
    flight_duration = _pointer_attribute("flight_duration")
    current_label = _pointer_attribute("current_label")
    dwell_start_time = _pointer_attribute("dwell_start_time")
    dwell_duration = _pointer_attribute("dwell_duration")
    cursor_state = _pointer_attribute("cursor_state")
    spinner_angle = _pointer_attribute("spinner_angle")
    turn_started_at = _pointer_attribute("turn_started_at")
    approval_badge_text = _pointer_attribute("approval_badge_text")
    breathe_phase = _pointer_attribute("breathe_phase")

    def __init__(
        self,
        command_queue: queue.Queue,
        stack: Optional[WindowStack] = None,
        *,
        drawing_engine: Optional[str] = None,
        quick_layer_factory: Optional[Callable] = None,
    ):
        super().__init__()
        self.command_queue = command_queue

        # The virtual desktop, one pixel short on an edge (#038 issue 19): a window whose rectangle
        # contains a monitor is a "full-screen app" to Windows, which then turns on Do Not Disturb.
        # (vx, vy) is this window's origin; every overlay-local coordinate is relative to it.
        self.vx, self.vy, self.vw, self.vh = get_overlay_geometry(log=lambda line: print(line, flush=True))
        self.setGeometry(self.vx, self.vy, self.vw, self.vh)

        # Window attributes for transparent non-activating overlay
        apply_layer_protection(self)

        # The Shadow Cursor's state and state machine (#081 A1a). The properties on the class
        # above delegate to it, so `overlay.cursor_x` and the rest read and write the pointer's own.
        # Position is relative to the virtual screen: (global_x - vx, global_y - vy)
        self.pointer = Pointer()

        # The overlay's drawing store (#081 A1b, A2b)
        self.store = DrawingStore(
            clock=time.time,
            geometry=(self.vx, self.vy, self.vw, self.vh),
            limits=DrawingLimits.from_visual_config(VISUAL_CONFIG),
        )
        
        # Caps how often agents can change what is drawn (backlog #013)
        self.limiter = OverlayCommandLimiter(ANIMATION_CONFIG.overlay_updates_per_sec, ANIMATION_CONFIG.overlay_update_burst)

        # The layer underneath this one, painting what the model drew (#029). Created here and
        # shown, hidden and closed with this window, so the two can never drift apart.
        self.drawings = DrawingsWindow(self)
        self._widgets_drawings: Optional[DrawingsWindow] = None
        self._deleted_quick_layer: Optional[Any] = None
        self._quick_layer_attempted: bool = False

        self.drawing_engine = choose_drawing_engine(
            drawing_engine or VISUAL_CONFIG.drawing_engine,
            (self.vx, self.vy, self.vw, self.vh),
            log=lambda line: print(line, flush=True),
        )
        self.quick_layer_factory = quick_layer_factory

        # Window layering (#029). The prompt bar joins the same stack when it is built; with no
        # prompt bar (HTTP bridge only, and the tests) the plan is simply cursor over drawings.
        self.stack = stack if stack is not None else WindowStack(apply_stacking)
        self.stack.register("cursor", lambda: (int(self.winId()), self.isVisible()))
        self.stack.register("drawings", lambda: (int(self.drawings.winId()), self.drawings.isVisible()))

        # The AmbientRunPill (#038 O7): top centre of the primary screen, painted by this window.
        # Fed by main.py's RunWatcher and the dashboard's visibility; hidden until a run is live.
        self.pill = AmbientRunPill()
        self.primary_geometry = get_primary_screen_geometry()
        self._pill_font = _make_font(VISUAL_CONFIG.bubble_font_family, FONT_SIZE_MD, FONT_WEIGHT_STRONG)
        self._pill_metrics = QFontMetrics(self._pill_font)
        self._pill_badge_font = _make_font(VISUAL_CONFIG.bubble_font_family, FONT_SIZE_2XS, FONT_WEIGHT_STRONG)
        self._pill_badge_metrics = QFontMetrics(self._pill_badge_font)
        self._pill_box_cache: Tuple[Tuple, Optional[Rect]] = ((), None)

        # Watchdog counter for reasserting topmost
        self.topmost_tick = 0

        # Screen-change tracking (#178): debounce Qt screen signals into one refresh, and remember
        # the native rectangle read back after the last apply so scaled displays never loop.
        self._applied_native_rect: Optional[Tuple[int, int, int, int]] = None
        self._connected_screens: List[Any] = []
        self._screen_change_timer = QTimer(self)
        self._screen_change_timer.setSingleShot(True)
        self._screen_change_timer.setInterval(500)
        self._screen_change_timer.timeout.connect(self.refresh_geometry)
        self._connect_screen_signals()

        # What the last painted frame showed, so an unchanged frame is not painted again (#018)
        self._last_painted: Optional[OverlaySnapshot] = None
        # Font metrics for the bubble, kept so the tick does not rebuild them every frame
        self._bubble_metrics = QFontMetrics(
            QFont(VISUAL_CONFIG.bubble_font_family, VISUAL_CONFIG.bubble_font_size, _qt_weight(FONT_WEIGHT_MEDIUM))
        )

        # 60 FPS animation timer (~16ms)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._animation_tick)
        self.timer.start(ANIMATION_CONFIG.timer_interval_ms)

    @staticmethod
    def _default_quick_layer_factory(engine: str, geometry: Tuple[int, int, int, int], protect: Callable) -> Any:
        from PyQt6.QtQuick import QQuickWindow
        from src.overlay.drawing.layer import create_quick_layer
        return create_quick_layer(engine, geometry, protect=protect, set_graphics_api=QQuickWindow.setGraphicsApi)

    def showEvent(self, event):
        super().showEvent(event)
        # Native Win32 extended flags (no focus stealing, full click-through) and capture exclusion
        protect_layer_handle(self)
        self._applied_native_rect = get_window_rect(int(self.winId()))

    def _connect_screen_signals(self) -> None:
        """Connects QApplication screen signals so display changes debounce into refresh_geometry."""
        app = QApplication.instance()
        if app is None:
            return
        app.screenAdded.connect(self._on_screen_added)
        app.screenRemoved.connect(self._on_screen_removed)
        app.primaryScreenChanged.connect(self._schedule_geometry_refresh)
        for screen in app.screens():
            self._watch_screen(screen)

    def _watch_screen(self, screen: Any) -> None:
        if screen is None or screen in self._connected_screens:
            return
        screen.geometryChanged.connect(self._schedule_geometry_refresh)
        self._connected_screens.append(screen)

    def _on_screen_added(self, screen: Any) -> None:
        self._watch_screen(screen)
        self._schedule_geometry_refresh()

    def _on_screen_removed(self, screen: Any) -> None:
        if screen in self._connected_screens:
            try:
                screen.geometryChanged.disconnect(self._schedule_geometry_refresh)
            except (TypeError, RuntimeError):
                pass
            self._connected_screens.remove(screen)
        self._schedule_geometry_refresh()

    def _schedule_geometry_refresh(self, *_args: Any) -> None:
        self._screen_change_timer.start()

    def _disconnect_screen_signals(self) -> None:
        self._screen_change_timer.stop()
        app = QApplication.instance()
        if app is not None:
            for sig, slot in (
                (app.screenAdded, self._on_screen_added),
                (app.screenRemoved, self._on_screen_removed),
                (app.primaryScreenChanged, self._schedule_geometry_refresh),
            ):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
        for screen in list(self._connected_screens):
            try:
                screen.geometryChanged.disconnect(self._schedule_geometry_refresh)
            except (TypeError, RuntimeError):
                pass
        self._connected_screens.clear()

    def _apply_layer_geometry(self, layer: Any, rect: Tuple[int, int, int, int]) -> None:
        vx, vy, vw, vh = rect
        if hasattr(layer, "vx"):
            layer.vx, layer.vy, layer.vw, layer.vh = vx, vy, vw, vh
        if hasattr(layer, "set_overlay_geometry") and callable(layer.set_overlay_geometry):
            layer.set_overlay_geometry(rect)
        else:
            layer.setGeometry(int(vx), int(vy), int(vw), int(vh))
        if layer.isVisible():
            set_window_rect(int(layer.winId()), rect)
            protect_layer_handle(layer)

    def refresh_geometry(self) -> bool:
        """Re-reads desktop and primary screen geometry and applies changes (#178).

        Returns True when a change was applied, False when nothing changed.
        """
        old_rect = (self.vx, self.vy, self.vw, self.vh)
        geometry_warnings: List[str] = []
        new_rect = get_overlay_geometry(log=geometry_warnings.append)
        new_primary = get_primary_screen_geometry()
        check_native = self.isVisible() or self._applied_native_rect is not None
        native_before = get_window_rect(int(self.winId())) if check_native else None
        window_moved = (
            self._applied_native_rect is not None
            and native_before is not None
            and native_before != self._applied_native_rect
        )
        if new_rect == old_rect and new_primary == self.primary_geometry and not window_moved:
            return False

        for line in geometry_warnings:
            print(line, flush=True)
        print(
            f"[Shadow Cursor] The screens changed: overlay was set to {old_rect}, "
            f"its window was at {native_before}, now set to {new_rect}.",
            flush=True,
        )

        self.vx, self.vy, self.vw, self.vh = new_rect
        self.setGeometry(int(self.vx), int(self.vy), int(self.vw), int(self.vh))
        if self.isVisible():
            set_window_rect(int(self.winId()), new_rect)
            protect_layer_handle(self)

        drawings = getattr(self, "drawings", None)
        if drawings is not None:
            self._apply_layer_geometry(drawings, new_rect)
        widgets_drawings = getattr(self, "_widgets_drawings", None)
        if widgets_drawings is not None and widgets_drawings is not drawings:
            self._apply_layer_geometry(widgets_drawings, new_rect)

        self.store.set_geometry(new_rect)
        self.store.clear_all()
        self.pointer.flight_owner = None
        self.pointer.reset_flight()
        mx, my = get_current_mouse_pos()
        self.pointer.cursor_x = (mx - self.vx) + ANIMATION_CONFIG.shadow_offset_x
        self.pointer.cursor_y = (my - self.vy) + ANIMATION_CONFIG.shadow_offset_y
        self.pointer.cursor_scale = 1.0

        self.primary_geometry = new_primary
        self._pill_box_cache = ((), None)

        if self.isVisible():
            self.stack.restack()
        self._applied_native_rect = get_window_rect(int(self.winId())) if self.isVisible() else None

        self._last_painted = None
        if drawings is not None:
            drawings.sync(self.store, force_full=True)
        self.update()
        return True

    def setVisible(self, visible: bool):
        """
        The two layers are shown and hidden together (#029).

        `setVisible` is the one place Qt funnels `show()`, `hide()` and `close()` through, so
        overriding it keeps the drawings layer from ever being on screen without the cursor
        layer, or left behind when this window goes away. The order is reasserted on the way up
        so the first frame is already correct instead of waiting for the ~2 s watchdog.
        """
        super().setVisible(visible)
        self._mirror_layers(visible)

    def _mirror_layers(self, visible: bool):
        """Shows or hides the drawings layer with this window, and reasserts the order on the way up."""
        drawings = getattr(self, "drawings", None)  # absent while __init__ applies window flags
        if drawings is None:
            return
        if visible and self.drawing_engine in ("quick", "software") and not self._quick_layer_attempted:
            self._quick_layer_attempted = True
            layer = None
            try:
                factory = self.quick_layer_factory or self._default_quick_layer_factory
                layer = factory(self.drawing_engine, (self.vx, self.vy, self.vw, self.vh), protect=protect_layer_handle)
                layer.failed.connect(self._on_quick_layer_failed)
                self._widgets_drawings = self.drawings
                self.drawings = layer
            except Exception as e:
                print(f"Failed to create Qt Quick drawings layer: {e}; falling back to 'widgets'", flush=True)
                if layer is not None:
                    try:
                        layer.setVisible(False)
                        if hasattr(layer, "deleteLater") and callable(layer.deleteLater):
                            layer.deleteLater()
                    except Exception as cleanup_err:
                        log_once(f"overlay: _mirror_layers cleanup failed ({type(cleanup_err).__name__})")
                self.drawing_engine = "widgets"
                if getattr(self, "_widgets_drawings", None) is not None:
                    self.drawings = self._widgets_drawings

        self.drawings.setVisible(visible)
        if visible:
            self.stack.restack()

    def _on_quick_layer_failed(self, message: str) -> None:
        print(f"Qt Quick drawings layer failed: {message}; falling back to 'widgets'", flush=True)
        QTimer.singleShot(0, self._fall_back_to_widgets)

    def _fall_back_to_widgets(self) -> None:
        """Falls back from Qt Quick layer to the widgets DrawingsWindow (#081 A2a, decision 6)."""
        try:
            if self._widgets_drawings is None or self.drawings is self._widgets_drawings:
                return
            quick_layer = self.drawings
            quick_layer.setVisible(False)
            if hasattr(quick_layer, "deleteLater") and callable(quick_layer.deleteLater):
                quick_layer.deleteLater()
            self._deleted_quick_layer = quick_layer
            self.drawings = self._widgets_drawings
            self._widgets_drawings = None
            self.drawing_engine = "widgets"
            if self.isVisible():
                self.drawings.setVisible(True)
            self.stack.restack()
        except Exception as e:
            print(f"Error falling back to widgets drawings layer: {e}", flush=True)

    @property
    def figures(self) -> Optional[Any]:
        """Exposes the FigureRegistry if the drawings layer is a Quick layer, else None (#081 A4b)."""
        if hasattr(self, "drawings") and hasattr(self.drawings, "figures"):
            return self.drawings.figures
        return None

    def closeEvent(self, event):
        self._disconnect_screen_signals()
        # Never leave the drawings layer behind as an orphan window,
        # and never touch a layer already passed to deleteLater() (#081 A2a, decision 6).
        drawings = getattr(self, "drawings", None)
        deleted = getattr(self, "_deleted_quick_layer", None)
        widgets_drawings = getattr(self, "_widgets_drawings", None)
        if drawings is not None and drawings is not deleted:
            try:
                drawings.close()
            except Exception:
                # Best-effort teardown on close; the window may already be destroyed.
                pass
        if widgets_drawings is not None and widgets_drawings is not drawings and widgets_drawings is not deleted:
            try:
                widgets_drawings.close()
            except Exception:
                # Best-effort teardown on close; the window may already be destroyed.
                pass
        super().closeEvent(event)

    def _process_commands(self):
        """Drains the command queue (HTTP bridge and prompt bar) and applies what the rate limiter allows."""
        batch = []
        while not self.command_queue.empty():
            try:
                batch.append(self.command_queue.get_nowait())
            except queue.Empty:
                break
        if batch:
            self.limiter.add(batch)
        for cmd in self.limiter.take_ready():
            self._apply_command(cmd)

    def set_cursor_state(self, state: str, elapsed: Optional[float] = None, badge_text: Optional[str] = None):
        """Transitions the pointer visual state: idle, thinking, run_active, approval_waiting (#043)."""
        self.pointer.set_state(state, elapsed, badge_text, now=time.time())

    def clear_all(self) -> None:
        """Removes every drawing, stops any pointer flight, and purges queued commands (plan D5)."""
        self.store.clear_all()
        self.pointer.flight_owner = None
        self.pointer.reset_flight()
        if hasattr(self.limiter, "clear") and callable(self.limiter.clear):
            self.limiter.clear()
        else:
            self.limiter.pending.clear()
        while not self.command_queue.empty():
            try:
                self.command_queue.get_nowait()
            except queue.Empty:
                break
        self.drawings.sync(self.store, force_full=True)
        self.update()

    def _apply_command(self, cmd: Any) -> None:
        action = "?"
        try:
            action = cmd.get("action") if isinstance(cmd, dict) else type(cmd).__name__
        except Exception:
            # Best-effort action name for rate-limited error logging below.
            pass
        owner_name = "?"
        try:
            o = owner_of(cmd)
            owner_name = o.value if hasattr(o, "value") else str(o)
        except Exception:
            # Best-effort owner name for rate-limited error logging below.
            pass
        try:
            owner = owner_of(cmd)
            ops = to_store_ops(cmd)
            for op in ops:
                if isinstance(op, ResetFlight):
                    self.pointer.reset_flight(op.owner)
                elif isinstance(op, PointerCommand):
                    self._apply_pointer_command(op.command, owner)
                else:
                    self.store.apply(op)
        except Exception as exc:
            log_rate_limited_error(
                "apply_command",
                exc,
                details=f"action={action!r}, owner={owner_name!r}",
            )

    def _apply_pointer_command(self, cmd: Mapping[str, Any], owner: Owner) -> None:
        action = cmd.get("action")
        if action == "cursor":
            x_val = cmd.get("x")
            y_val = cmd.get("y")
            if not _is_finite_number(x_val) or not _is_finite_number(y_val):
                logger.warning("cursor command dropped: non-finite coordinates (x=%r, y=%r)", x_val, y_val)
                return
            target_lx, target_ly = self._local(float(x_val), float(y_val))

            dur_val = cmd.get("duration")
            if _is_finite_number(dur_val):
                duration = max(0.0, min(30.0, float(dur_val)))
            else:
                duration = float(ANIMATION_CONFIG.default_dwell_sec)

            color_val = cmd.get("color")
            if isinstance(color_val, str) and QColor(color_val).isValid():
                color_hex = color_val
            else:
                color_hex = VISUAL_CONFIG.primary_color

            label_val = cmd.get("label")
            if isinstance(label_val, str):
                label = _cut(label_val, VISUAL_CONFIG.max_label_chars)
            else:
                label = ""

            self._start_flight(target_lx, target_ly, label, duration, color_hex, owner=owner)

        elif action == "cursor_state":
            state_val = cmd.get("state")
            if not isinstance(state_val, str):
                logger.warning("cursor_state command dropped: state is not a string (%r)", state_val)
                return
            elapsed_val = cmd.get("elapsed")
            if _is_finite_number(elapsed_val):
                elapsed = float(elapsed_val)
            else:
                elapsed = None

            badge_val = cmd.get("badge_text")
            if isinstance(badge_val, str):
                badge_text = _cut(badge_val, 60)
            else:
                badge_text = None

            self.set_cursor_state(state_val, elapsed, badge_text)

    def _local(self, gx, gy) -> Tuple[float, float]:
        """A global point in overlay-local coordinates for drawing, clamped to the window (review
        nit N2): a point clamped onto a monitor's last row or column, on an edge the overlay gave
        up (#038 issue 19), is drawn on the window's last row or column."""
        return local_point(float(gx), float(gy), (self.vx, self.vy, self.vw, self.vh))

    def _start_flight(self, target_x: float, target_y: float, label: str, dwell_duration: float, color_hex: str, owner: Optional[Any] = None):
        """Initiates a Bézier swoop toward the target element."""
        self.pointer.start_flight(target_x, target_y, label, dwell_duration, color_hex, time.time(), owner=owner)

    def _animation_tick(self):
        """60 FPS loop updating positions and repainting."""
        try:
            self._process_commands()
            now = time.time()

            # Periodic watchdog: win the topmost battle against newly focused windows, and put the
            # layers back in their wanted order — cursor, card, drawings (#029).
            self.topmost_tick += 1
            # (The literal cadence stays here and AnimationConfig.full_repaint_interval_frames follows
            # it, as #018 recorded; the repaint valve must not be able to drive the watchdog.)
            if self.topmost_tick % 120 == 0:  # ~every 2 seconds
                self.stack.restack()
                self.refresh_geometry()

            self.store.tick()

            # State Machine (the pointer's own, #081 A1a): where the shadow wants to be is the real
            # mouse in overlay-local coordinates plus the shadow offset.
            mx, my = get_current_mouse_pos()
            self.pointer.tick(now, ((mx - self.vx) + ANIMATION_CONFIG.shadow_offset_x,
                                    (my - self.vy) + ANIMATION_CONFIG.shadow_offset_y))

            self._repaint_what_changed()
        except Exception as exc:
            log_rate_limited_error("OverlayWindow._animation_tick", exc)

    def _snapshot(self) -> OverlaySnapshot:
        """Freezes everything paintEvent reads, so the next frame can be compared against it."""
        label_size = (0.0, 0.0)
        if self.current_label and self.mode in ("dwelling", "returning"):
            label_size = (float(self._bubble_metrics.horizontalAdvance(self.current_label)),
                          float(self._bubble_metrics.height()))
        elapsed_sec = int(time.time() - self.turn_started_at) if self.turn_started_at is not None else 0
        pill = self.pill.content()
        return OverlaySnapshot(
            cursor_x=self.cursor_x,
            cursor_y=self.cursor_y,
            cursor_angle=self.cursor_angle,
            cursor_scale=self.cursor_scale,
            cursor_color=self.cursor_color.name(),
            mode=self.mode,
            label=self.current_label,
            label_size=label_size,
            geometry=(self.vw, self.vh),
            cursor_state=self.cursor_state,
            spinner_angle=self.spinner_angle,
            elapsed_sec=elapsed_sec,
            breathe_phase=self.breathe_phase,
            pill=pill,
            pill_box=self._pill_box(pill),
        )

    def _pill_badge_width(self, unread: int) -> float:
        """Keep the 18 px disc for 1- and 2-digit counts; widen into a coral capsule for '99+'."""
        if not unread:
            return 0.0
        if unread < 100:
            return PILL_BADGE_DIAMETER
        return max(PILL_BADGE_DIAMETER, float(math.ceil(self._pill_badge_metrics.horizontalAdvance("99+")) + 8))

    def _pill_box(self, pill: Tuple) -> Optional[Rect]:
        """The pill's box in overlay-local coordinates for this content, or None while hidden:
        centred on the primary screen, `pill_top_margin` from its top. Measured once per content."""
        cached_for, box = self._pill_box_cache
        if pill == cached_for:
            return box
        if not pill:
            box = None
        else:
            text, _color, unread = pill
            width = self._pill_metrics.horizontalAdvance(text) + PILL_PAD_X * 2
            if unread:
                width += PILL_BADGE_GAP + self._pill_badge_width(unread)
            px, py, pw, _ph = self.primary_geometry
            x = (px - self.vx) + (pw - width) / 2.0
            y = (py - self.vy) + float(VISUAL_CONFIG.pill_top_margin)
            box = (float(x), float(y), float(width), PILL_HEIGHT)
        self._pill_box_cache = (pill, box)
        return box

    def _repaint_what_changed(self):
        """
        Repaints only what the frame actually changed (backlog #018), per layer since #029.

        The overlay spans the whole virtual screen, so repainting it every tick composites
        the full desktop area 60 times a second even while nothing moves. An identical frame
        is skipped entirely, and a frame where only the pointer moved repaints just the
        pointer and bubble rectangles, old position and new.

        One snapshot serves both layers, and each compares only the fields it paints: the
        drawings layer no longer repaints because the pointer moved, and this layer no longer
        repaints full-screen because a highlight appeared.
        """
        current = self._snapshot()

        # Safety valve: a full repaint on the topmost watchdog's cadence (~2 s) clears any
        # residue left by a dirty rectangle that was computed slightly too small.
        force_full = should_force_full_repaint(self.topmost_tick)
        self.drawings.sync(self.store, force_full=force_full)

        if force_full:
            self.update()
            self._last_painted = current
            return

        rects = dirty_rects(self._last_painted, current, VISUAL_CONFIG.cursor_size)
        if rects is None:
            self.update()
        elif rects:
            for x, y, w, h in rects:
                self.update(QRectF(x, y, w, h).toAlignedRect())
        else:
            # Nothing changed: no repaint, and _last_painted keeps pointing at the frame on
            # screen so movement below the threshold cannot accumulate unnoticed.
            return
        self._last_painted = current

    def paintEvent(self, event):
        """
        The top layer: the shadow cursor and its speech bubble only.

        Highlights, markers and the caption banner are painted by `DrawingsWindow`, one layer
        further back, so the response card can sit between them (#029). The bubble stays with
        the cursor because it is the cursor's own label (user decision, #029 Q1).
        """
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

            # 0. The AmbientRunPill (#038 O7), under the pointer. It paints what the last frame
            # snapshot recorded, so the pixels always match the rectangle repaint.py dirtied.
            if self._last_painted is not None:
                pill, box = self._last_painted.pill, self._last_painted.pill_box
            else:
                pill = self.pill.content()
                box = self._pill_box(pill)
            if pill and box is not None:
                self._draw_pill(painter, box, pill)

            # 1. Render Shadow Cursor / Spinner / Bloom / Badge (#043)
            self._draw_cursor(painter, self.cursor_x, self.cursor_y, self.cursor_angle, self.cursor_scale)

            # 2. Render Speech Bubble (when dwelling or near landing)
            if self.current_label and self.mode in ("dwelling", "returning"):
                self._draw_bubble(painter, self.cursor_x, self.cursor_y, self.current_label)
        except Exception as exc:
            log_rate_limited_error("OverlayWindow.paintEvent", exc)
        finally:
            painter.end()

    def _draw_pill(self, painter: QPainter, box: Rect, pill: Tuple):
        """The AmbientRunPill: a dark rounded pill, one line of plain text, and the unread count
        in a small coral disc at its right end."""
        text, color, unread = pill
        x, y, w, h = box
        rect = QRectF(x, y, w, h)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_SHADOW, OPACITY_SHADOW_PILL)))
        painter.drawRoundedRect(rect.translated(2, 3), h / 2, h / 2)
        painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_SURFACE_DEEP, OPACITY_PLATE)))
        painter.setPen(QPen(_qcolor_with_alpha(COLOR_LINE_DEFAULT), float(BORDER_WIDTH_HAIRLINE)))
        painter.drawRoundedRect(rect, h / 2, h / 2)

        badge_w = self._pill_badge_width(unread)
        text_w = w - PILL_PAD_X * 2 - ((PILL_BADGE_GAP + badge_w) if unread else 0.0)
        painter.setFont(self._pill_font)
        painter.setPen(QColor(color))
        painter.drawText(QRectF(x + PILL_PAD_X, y, text_w, h),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)

        if unread:
            d = PILL_BADGE_DIAMETER
            badge = QRectF(x + w - PILL_PAD_X - badge_w, y + (h - d) / 2, badge_w, d)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_STATUS_ALERT_BASE)))
            if badge_w <= d:
                painter.drawEllipse(badge)
            else:
                painter.drawRoundedRect(badge, d / 2, d / 2)
            painter.setFont(self._pill_badge_font)
            painter.setPen(_qcolor_with_alpha(COLOR_POINTER_FILL))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, str(unread) if unread < 100 else "99+")
        painter.restore()

    def _draw_cursor(self, painter: QPainter, x: float, y: float, angle_deg: float, scale: float):
        """Draws the directional pointer or state representation with Nocturne styling (#043)."""
        if self.cursor_state == "thinking":
            self._draw_thinking_spinner(painter, x, y, scale)
        elif self.cursor_state == "run_active":
            self._draw_run_active_pointer(painter, x, y, angle_deg, scale)
        elif self.cursor_state == "approval_waiting":
            self._draw_approval_waiting_pointer(painter, x, y, angle_deg, scale)
        else:
            self._draw_idle_pointer(painter, x, y, angle_deg, scale)

    _RUN_ACTIVE_GLOW = (
        (COLOR_ACCENT_WASH, 12.0),
        (COLOR_ACCENT_TINT_STRONG, 6.5),
        (COLOR_ACCENT_LINE, 3.0),
    )
    _APPROVAL_GLOW = (
        (COLOR_STATUS_ALERT_TINT, 12.0),
        (COLOR_STATUS_ALERT_LINE, 6.0),
    )
    _cached_pointer_poly: Optional[Tuple[float, QPolygonF]] = None

    @classmethod
    def _pointer_polygon(cls, size: float) -> QPolygonF:
        cached = cls._cached_pointer_poly
        if cached is not None and cached[0] == size:
            return cached[1]
        poly = QPolygonF([
            QPointF(0, 0),                       # Tip
            QPointF(-size, -size * 0.42),        # Top wing
            QPointF(-size * 0.68, 0),            # Inner notch
            QPointF(-size, size * 0.42),         # Bottom wing
        ])
        cls._cached_pointer_poly = (size, poly)
        return poly

    def _draw_pointer_chevron(
        self,
        painter: QPainter,
        x: float,
        y: float,
        angle_deg: float,
        scale: float,
        *,
        shadow_color: str,
        rim_color: str,
        glow: Tuple[Tuple[str, float], ...] = (),
        glow_scale: float = 1.0,
    ) -> None:
        poly = self._pointer_polygon(VISUAL_CONFIG.cursor_size)

        # 1. Optional bloom rings behind the pointer
        if glow:
            painter.save()
            painter.translate(x, y)
            painter.rotate(angle_deg)
            painter.scale(scale, scale)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for color_hex, width in glow:
                painter.setPen(QPen(
                    _qcolor_with_alpha(color_hex, scale=glow_scale),
                    width,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                ))
                painter.drawPolygon(poly)
            painter.restore()

        # 2. Drop shadow (+2, +3)
        painter.save()
        painter.translate(x + 2, y + 3)
        painter.rotate(angle_deg)
        painter.scale(scale, scale)
        painter.setBrush(QBrush(_qcolor_with_alpha(shadow_color)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPolygon(poly)
        painter.restore()

        # 3. Main pointer: Nocturne dark fill + rim
        painter.save()
        painter.translate(x, y)
        painter.rotate(angle_deg)
        painter.scale(scale, scale)
        painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_POINTER_FILL)))
        pen = QPen(_qcolor_with_alpha(rim_color), 1.5)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolygon(poly)
        painter.restore()

    def _draw_idle_pointer(self, painter: QPainter, x: float, y: float, angle_deg: float, scale: float):
        """Standard 24px chevron with Nocturne dark fill and crisp light border."""
        self._draw_pointer_chevron(
            painter, x, y, angle_deg, scale,
            shadow_color=SHADOW_LG[1].color,
            rim_color=COLOR_POINTER_EDGE,
        )

    def _draw_thinking_spinner(self, painter: QPainter, x: float, y: float, scale: float):
        """30px rotating arc spinner with elapsed seconds centered inside (#043)."""
        elapsed = int(time.time() - self.turn_started_at) if self.turn_started_at is not None else 0
        elapsed_str = f"{elapsed}s"

        painter.save()
        painter.translate(x, y)
        painter.scale(scale, scale)

        # 1. Outer soft glow bloom (10px bloom)
        glow_pen_1 = QPen(_qcolor_with_alpha(COLOR_ACCENT_TINT), 4.0)
        painter.setPen(glow_pen_1)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(0, 0), 17.5, 17.5)

        glow_pen_2 = QPen(_qcolor_with_alpha(COLOR_ACCENT_TINT_STRONG), 2.5)
        painter.setPen(glow_pen_2)
        painter.drawEllipse(QPointF(0, 0), 15.5, 15.5)

        # 2. Dark Nocturne fill and muted track
        ring_rect = QRectF(-14, -14, 28, 28)
        painter.setBrush(QBrush(_qcolor_with_alpha(COLOR_SURFACE_DEEP, OPACITY_PLATE)))
        track_pen = QPen(_qcolor_with_alpha(COLOR_ACCENT_TINT), 2.5)
        painter.setPen(track_pen)
        painter.drawEllipse(QPointF(0, 0), 14, 14)

        # 3. Rotating active arc (100 degrees)
        arc_pen = QPen(_qcolor_with_alpha(COLOR_ACCENT_BASE), 2.5)
        arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(arc_pen)
        start_angle_16th = int(-self.spinner_angle * 16)
        span_angle_16th = int(100 * 16)
        painter.drawArc(ring_rect, start_angle_16th, span_angle_16th)

        # 4. Centered elapsed time text
        font = _make_font(FONT_FAMILY_UI[0], FONT_SIZE_MD, FONT_WEIGHT_STRONG)
        painter.setFont(font)
        painter.setPen(_qcolor_with_alpha(COLOR_ACCENT_STRONG))
        text_rect = QRectF(-15, -15, 30, 30)
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, elapsed_str)

        painter.restore()

    def _draw_run_active_pointer(self, painter: QPainter, x: float, y: float, angle_deg: float, scale: float):
        """Steady 14px accent glow bloom held for the background run (#043)."""
        self._draw_pointer_chevron(
            painter, x, y, angle_deg, scale,
            shadow_color=SHADOW_MD[1].color,
            rim_color=COLOR_ACCENT_STRONG,
            glow=self._RUN_ACTIVE_GLOW,
        )

    def _draw_approval_waiting_pointer(self, painter: QPainter, x: float, y: float, angle_deg: float, scale: float):
        """Coral bloom and breathing badge when approval blocks a run (#043)."""
        alpha_factor = 0.45 + 0.55 * (0.5 + 0.5 * math.sin(self.breathe_phase))
        self._draw_pointer_chevron(
            painter, x, y, angle_deg, scale,
            shadow_color=SHADOW_MD[1].color,
            rim_color=COLOR_STATUS_ALERT_TEXT,
            glow=self._APPROVAL_GLOW,
            glow_scale=alpha_factor,
        )
        # Breathing pill badge riding the pointer
        self._draw_approval_badge(painter, x, y, alpha_factor)

    def _draw_approval_badge(self, painter: QPainter, x: float, y: float, alpha_factor: float):
        """Pill badge riding the pointer that breathes while waiting (#043)."""
        badge_text = f"⚠ {self.approval_badge_text}"
        font = _make_font(FONT_FAMILY_UI[0], FONT_SIZE_MD, FONT_WEIGHT_STRONG)
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(badge_text)

        bw = tw + 22.0
        bh = 26.0
        bx = x + 18.0
        by = y - 18.0

        bx = max(10.0, min(self.vw - bw - 10.0, bx))
        by = max(10.0, min(self.vh - bh - 10.0, by))

        badge_rect = QRectF(bx, by, bw, bh)

        painter.save()
        # Drop shadow
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(_qcolor_with_alpha(SHADOW_MD[1].color, scale=alpha_factor)))
        painter.drawRoundedRect(QRectF(bx, by + 3, bw, bh), bh / 2.0, bh / 2.0)

        # Pill background and coral border
        bg_color = _qcolor_with_alpha(COLOR_SURFACE_DEEP, OPACITY_BUBBLE, scale=alpha_factor)
        border_color = _qcolor_with_alpha(COLOR_STATUS_ALERT_BASE, OPACITY_BADGE_BORDER, scale=alpha_factor)
        painter.setBrush(QBrush(bg_color))
        painter.setPen(QPen(border_color, float(BORDER_WIDTH_HAIRLINE)))
        painter.drawRoundedRect(badge_rect, bh / 2.0, bh / 2.0)

        # Text
        painter.setFont(font)
        painter.setPen(_qcolor_with_alpha(COLOR_STATUS_ALERT_TEXT, scale=alpha_factor))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
        painter.restore()

    def _draw_bubble(self, painter: QPainter, target_x: float, target_y: float, text: str):
        """Draws a clean, rounded speech bubble with pointer tail matching Nocturne styling."""
        font = QFont(VISUAL_CONFIG.bubble_font_family, VISUAL_CONFIG.bubble_font_size, _qt_weight(FONT_WEIGHT_REGULAR))
        fm = QFontMetrics(font)
        
        text_w = fm.horizontalAdvance(text)
        pad_x = 15
        pad_y = 10
        bubble_w = min(max(text_w + pad_x * 2, 80), 420)
        text_rect_needed = fm.boundingRect(0, 0, bubble_w - pad_x * 2, 1000,
                                           Qt.TextFlag.TextWordWrap, text)
        bubble_h = text_rect_needed.height() + pad_y * 2
        
        # Position bubble offset to the right and above target
        bx = target_x + 18
        by = target_y - bubble_h - 12
        
        # Clamp within screen bounds
        bx = max(10.0, min(self.vw - bubble_w - 10.0, bx))
        by = max(10.0, min(self.vh - bubble_h - 10.0, by))
        
        bubble_rect = QRectF(bx, by, bubble_w, bubble_h)
        
        # Build unified bubble container with connecting tail
        path = QPainterPath()
        path.addRoundedRect(bubble_rect, RADIUS_LG, RADIUS_LG)
        
        tail_path = QPainterPath()
        if bx >= target_x:
            tail = QPolygonF([
                QPointF(bx + 14, by + bubble_h - 2),
                QPointF(bx + 4, by + bubble_h + 7),
                QPointF(bx + 26, by + bubble_h - 2),
            ])
        else:
            tail = QPolygonF([
                QPointF(bx + bubble_w - 26, by + bubble_h - 2),
                QPointF(bx + bubble_w - 4, by + bubble_h + 7),
                QPointF(bx + bubble_w - 14, by + bubble_h - 2),
            ])
        tail_path.addPolygon(tail)
        path = path.united(tail_path)

        # Drop shadow
        painter.save()
        painter.translate(0, 4)
        painter.fillPath(path, _qcolor_with_alpha(SHADOW_MD[1].color))
        painter.restore()
        
        # Fill & Hairline border
        painter.save()
        bg_color = _qcolor_with_alpha(COLOR_SURFACE_GLASS, OPACITY_BUBBLE)
        border_color = _qcolor_with_alpha(COLOR_LINE_DEFAULT)
        painter.setBrush(QBrush(bg_color))
        painter.setPen(QPen(border_color, float(BORDER_WIDTH_HAIRLINE)))
        painter.drawPath(path)
        
        # Text
        painter.setFont(font)
        painter.setPen(_qcolor_with_alpha(COLOR_TEXT_PRIMARY))
        content_rect = QRectF(bx + pad_x, by + pad_y, bubble_w - pad_x * 2, bubble_h - pad_y * 2)
        painter.drawText(content_rect, Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignVCenter, text)
        painter.restore()
