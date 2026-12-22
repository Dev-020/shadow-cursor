"""
DrawingListModel (#081 A2b Decision 10):
A QAbstractListModel exposing the DrawingStore's live drawings in paint order to QML.
Imported only by layer.py; tested without a window.
"""

import math
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from PyQt6.QtCore import QAbstractListModel, QByteArray, QModelIndex, QPointF, QRectF, Qt, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QPainterPath

from src.overlay.drawing.mathimages import text_px_to_font_pt
from src.overlay.drawing.model import (
    Drawing, DrawingLimits, DrawingStore, KIND_CAPTION, KIND_IMAGE, KIND_LINE, KIND_TEXT, STROKE_KINDS,
)
from src.overlay.drawing.strokes import arrow_head, svg_path
from src.theme import COLOR_DRAWING_TEXT, FONT_SIZE_3XL
import logging

logger = logging.getLogger(__name__)
from src.overlay.drawing.segments import split_segments


def _line_head_cap(points: Sequence[Any], heads: str) -> Optional[float]:
    """Maximum arrow-head length for a headed line: half its length with two heads, or length
    minus 4 px with one."""
    if len(points) < 2 or heads not in ("start", "end", "both"):
        return None
    (x1, y1), (x2, y2) = points[0], points[-1]
    length = math.hypot(x2 - x1, y2 - y1)
    if heads == "both":
        return length / 2.0
    return max(0.0, length - 4.0)


def _line_heads(geometry: Dict[str, Any]) -> List[List[List[float]]]:
    """The arrow-head triangles of a stored line, start head first: `[[tip, left, right], ...]`,
    none for `heads: "none"`. Computed from the stored points so the store holds no derived data."""
    points = geometry.get("points") or []
    heads = geometry.get("heads", "none")
    if len(points) < 2:
        return []
    width_px = float(geometry.get("width_px", 3))
    cap = _line_head_cap(points, heads)
    out: List[List[List[float]]] = []
    if heads in ("start", "both"):
        out.append(arrow_head(tuple(points[0]), tuple(points[1]), width_px, max_length=cap))
    if heads in ("end", "both"):
        out.append(arrow_head(tuple(points[-1]), tuple(points[-2]), width_px, max_length=cap))
    return out


def _line_shaft_svg(geometry: Dict[str, Any]) -> Optional[str]:
    """The path data of a headed line's shaft, stopping a pixel inside each head so its round cap
    cannot poke past the tip: each headed end moves toward the other by the capped head length
    minus 1. A line too short for that keeps 1 px, the moves shortened in proportion. None for a
    line without heads."""
    points = geometry.get("points") or []
    heads = geometry.get("heads", "none")
    if len(points) < 2 or heads not in ("start", "end", "both"):
        return None
    (x1, y1), (x2, y2) = points[0], points[-1]
    length = math.hypot(x2 - x1, y2 - y1)
    count = 2 if heads == "both" else 1
    width_px = float(geometry.get("width_px", 3))
    cap = _line_head_cap(points, heads)
    head_len = min(4.0 * width_px + 6.0, cap) if cap is not None else (4.0 * width_px + 6.0)
    move = max(0.0, head_len - 1.0)
    if length <= 1.0:
        move = 0.0
    elif move * count > length - 1.0:
        move = (length - 1.0) / count
    ux, uy = ((x2 - x1) / length, (y2 - y1) / length) if length > 0 else (0.0, 0.0)
    start = (x1 + ux * move, y1 + uy * move) if heads in ("start", "both") else (x1, y1)
    end = (x2 - ux * move, y2 - uy * move) if heads in ("end", "both") else (x2, y2)
    return svg_path([start, end])


def _stroke_bounds(kind: str, geometry: Dict[str, Any], heads: List[List[List[float]]]) -> List[float]:
    """`[x, y, w, h]` around a stroke's shaft points (an ellipse's `cx +- rx`, `cy +- ry`) and any
    head triangles, padded by the stroke's width: the box the glow's source covers."""
    pad = float(geometry.get("width_px", 3))
    if kind == "ellipse":
        xs = [geometry["cx"] - geometry["rx"], geometry["cx"] + geometry["rx"]]
        ys = [geometry["cy"] - geometry["ry"], geometry["cy"] + geometry["ry"]]
    else:
        xs = [float(p[0]) for p in geometry.get("points") or []]
        ys = [float(p[1]) for p in geometry.get("points") or []]
    for head in heads:
        xs.extend(float(p[0]) for p in head)
        ys.extend(float(p[1]) for p in head)
    if not xs:
        return [0.0, 0.0, 0.0, 0.0]
    x0, y0 = min(xs) - pad, min(ys) - pad
    return [x0, y0, max(xs) + pad - x0, max(ys) + pad - y0]


def spotlight_painter_path(width: float, height: float, circles: Any) -> QPainterPath:
    """The dim's shape, odd-even filled: the layer's rectangle, then the union of the circles
    (`(cx, cy, r)`), so overlapping spotlights merge into one opening."""
    items = [(float(cx), float(cy), float(r)) for cx, cy, r in circles]
    # Group the circles into clusters by overlap; a lone circle is added as it is and keeps its
    # curves, only a cluster of two or more goes through `united`.
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            dist = ((items[i][0] - items[j][0]) ** 2 + (items[i][1] - items[j][1]) ** 2) ** 0.5
            if dist < items[i][2] + items[j][2]:
                parent[find(i)] = find(j)
    clusters: dict = {}
    for i in range(len(items)):
        clusters.setdefault(find(i), []).append(items[i])
    union = QPainterPath()
    for members in clusters.values():
        if len(members) == 1:
            cx, cy, r = members[0]
            union.addEllipse(QPointF(cx, cy), r, r)
            continue
        merged = QPainterPath()
        for cx, cy, r in members:
            circle = QPainterPath()
            circle.addEllipse(QPointF(cx, cy), r, r)
            merged = merged.united(circle)
        union.addPath(merged.simplified())
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.OddEvenFill)
    path.addRect(QRectF(0.0, 0.0, float(width), float(height)))
    path.addPath(union)
    return path


def _half(value: float) -> str:
    text = f"{round(value * 2.0) / 2.0:.1f}"
    return text[:-2] if text.endswith(".0") else text


def painter_path_svg(path: QPainterPath) -> str:
    """A painter path as SVG path data (`M`, `L`, `C`; numbers rounded to 0.5 px; each subpath
    closed with `Z`)."""
    parts: List[str] = []
    open_subpath = False
    count = path.elementCount()
    i = 0
    while i < count:
        element = path.elementAt(i)
        kind = element.type
        if kind == QPainterPath.ElementType.MoveToElement:
            if open_subpath:
                parts.append("Z")
            parts.append(f"M {_half(element.x)} {_half(element.y)}")
            open_subpath = True
        elif kind == QPainterPath.ElementType.LineToElement:
            parts.append(f"L {_half(element.x)} {_half(element.y)}")
        elif kind == QPainterPath.ElementType.CurveToElement and i + 2 < count:
            c2, end = path.elementAt(i + 1), path.elementAt(i + 2)
            parts.append(f"C {_half(element.x)} {_half(element.y)} {_half(c2.x)} {_half(c2.y)} "
                         f"{_half(end.x)} {_half(end.y)}")
            i += 2
        i += 1
    if open_subpath:
        parts.append("Z")
    return " ".join(parts)


ROLE_DRAWING_ID = Qt.ItemDataRole.UserRole + 1
ROLE_KIND = Qt.ItemDataRole.UserRole + 2
ROLE_OWNER = Qt.ItemDataRole.UserRole + 3
ROLE_GEOMETRY = Qt.ItemDataRole.UserRole + 4
ROLE_PROPS = Qt.ItemDataRole.UserRole + 5
ROLE_Z = Qt.ItemDataRole.UserRole + 6
ROLE_DRAWING_STATE = Qt.ItemDataRole.UserRole + 7
ROLE_SLOT = Qt.ItemDataRole.UserRole + 8
ROLE_EFFECTS = Qt.ItemDataRole.UserRole + 9
ROLE_ANIMATE = Qt.ItemDataRole.UserRole + 10
ROLE_SEGMENTS = Qt.ItemDataRole.UserRole + 11
ROLE_IMAGE_URL = Qt.ItemDataRole.UserRole + 12


class DrawingListModel(QAbstractListModel):
    """
    QAbstractListModel representing drawings from the DrawingStore.
    Maintains one row per drawing in store.drawings() paint order.
    Diffs by id and never calls beginResetModel.

    Also carries the spotlight dim (#068 P2): `spotlightPath` and `spotlightOpacity`, which
    `sync_spotlights` keeps current and `SpotlightDim.qml` draws.
    """

    spotlightPathChanged = pyqtSignal()
    spotlightOpacityChanged = pyqtSignal()

    @pyqtProperty(str, notify=spotlightPathChanged)
    def spotlightPath(self) -> str:
        return self._spotlight_path

    @pyqtProperty(float, notify=spotlightOpacityChanged)
    def spotlightOpacity(self) -> float:
        return self._spotlight_opacity

    def sync_spotlights(self, store: DrawingStore) -> None:
        """Brings the dim's path and opacity up to the store's spotlight openings. Called every
        tick: it rebuilds the path only when the circles or the layer's size changed, and emits a
        signal only for a value that differs."""
        presence, circles = store.spotlight_openings()
        if not circles:
            path, opacity, key = "", 0.0, None
        else:
            width, height = store.overlay_size
            key = (width, height, circles)
            path = self._spotlight_path if key == self._spotlight_key else painter_path_svg(
                spotlight_painter_path(width, height, circles))
            opacity = presence * float(self._limits.spotlight_dim)
        self._spotlight_key = key
        if path != self._spotlight_path:
            self._spotlight_path = path
            self.spotlightPathChanged.emit()
        if opacity != self._spotlight_opacity:
            self._spotlight_opacity = opacity
            self.spotlightOpacityChanged.emit()

    def __init__(
        self,
        parent=None,
        math_images: Optional[Any] = None,
        figures: Optional[Any] = None,
        dpr: float = 1.0,
        limits: Optional[DrawingLimits] = None,
    ):
        super().__init__(parent)
        self._items: List[Tuple[Drawing, int]] = []  # [(drawing, slot), ...]
        self._math_images = math_images
        self._figures = figures
        self._logged_missing_figures: Set[str] = set()
        self._dpr = float(dpr) if (dpr and dpr > 0) else 1.0
        if limits is None:
            limits = DrawingLimits()
        self._limits = limits
        self._spotlight_path = ""
        self._spotlight_opacity = 0.0
        self._spotlight_key: Any = None

        if self._math_images is not None and hasattr(self._math_images, "ready"):
            try:
                self._math_images.ready.connect(self._on_math_ready)
            except (AttributeError, RuntimeError):
                pass

    @pyqtSlot(object)
    def _on_math_ready(self, owner_ids: Any) -> None:
        """Called when formula images are rendered and pinned by MathImages."""
        if not owner_ids:
            return
        owners_set = set(owner_ids) if isinstance(owner_ids, (set, list, tuple)) else {owner_ids}
        for row, (drawing, _slot) in enumerate(self._items):
            if drawing.id in owners_set:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx, [ROLE_SEGMENTS])

    def roleNames(self) -> Dict[int, QByteArray]:
        return {
            ROLE_DRAWING_ID: b"drawingId",
            ROLE_KIND: b"kind",
            ROLE_OWNER: b"owner",
            ROLE_GEOMETRY: b"geometry",
            ROLE_PROPS: b"props",
            ROLE_Z: b"z",
            ROLE_DRAWING_STATE: b"drawingState",
            ROLE_SLOT: b"slot",
            ROLE_EFFECTS: b"effects",
            ROLE_ANIMATE: b"animate",
            ROLE_SEGMENTS: b"segments",
            ROLE_IMAGE_URL: b"imageUrl",
        }

    def rowCount(self, parent=QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        drawing, slot = self._items[index.row()]
        if role == ROLE_DRAWING_ID:
            return drawing.id
        elif role == ROLE_KIND:
            return drawing.kind
        elif role == ROLE_OWNER:
            return drawing.owner.value if hasattr(drawing.owner, "value") else str(drawing.owner)
        elif role == ROLE_GEOMETRY:
            geometry = dict(drawing.geometry)
            heads: List[List[List[float]]] = []
            if drawing.kind == KIND_LINE:
                heads = _line_heads(geometry)
                geometry["heads_points"] = heads
                shaft = _line_shaft_svg(geometry)
                if shaft is not None:
                    geometry["shaft_svg"] = shaft
            if drawing.kind in STROKE_KINDS:
                geometry["bounds"] = _stroke_bounds(drawing.kind, geometry, heads)
            return geometry
        elif role == ROLE_PROPS:
            props = dict(drawing.props)
            if drawing.kind in STROKE_KINDS:
                # a colour QML can't read is left out, so Stroke.qml draws its default
                colour = props.get("color")
                if not (isinstance(colour, str) and colour.strip() and QColor.isValidColorName(colour.strip())):
                    props["color"] = ""
            return props
        elif role == ROLE_Z:
            return drawing.z
        elif role == ROLE_DRAWING_STATE:
            return getattr(drawing, "state", "shown")
        elif role == ROLE_SLOT:
            return slot
        elif role == ROLE_EFFECTS:
            out_effects = []
            for eff in getattr(drawing, "effects", ()):
                params = dict(eff.params)
                if eff.kind == "glow":
                    if "colour" in params:
                        col = params["colour"]
                        if col is not None:
                            col_str = str(col).strip()
                            if not (col_str and QColor.isValidColorName(col_str)):
                                del params["colour"]
                            else:
                                params["colour"] = col_str
                        else:
                            del params["colour"]
                    out_effects.append({"type": eff.kind, **params})
                elif eff.kind == "colour_to":
                    col = params.get("colour")
                    if not (isinstance(col, str) and QColor.isValidColorName(col)):
                        continue
                    out_effects.append({"type": eff.kind, **params})
                else:
                    out_effects.append({"type": eff.kind, **params})
            return out_effects
        elif role == ROLE_ANIMATE:
            return bool(getattr(drawing, "animate", False))
        elif role == ROLE_SEGMENTS:
            if drawing.kind not in (KIND_TEXT, KIND_CAPTION):
                return []
            props = getattr(drawing, "props", {})
            text = props.get("text", "") if hasattr(props, "get") else ""
            max_formulas = getattr(self._limits, "max_formulas_per_note", 8)
            raw_segments = split_segments(text, max_formulas=max_formulas)

            if drawing.kind == KIND_TEXT:
                text_px = float(getattr(self._limits, "text_note_font_px", 15.0))
                font_pt = text_px_to_font_pt(text_px)
                colour = props.get("color") if hasattr(props, "get") else None
                if not colour or not isinstance(colour, str):
                    colour = getattr(self._limits, "text_note_color", COLOR_DRAWING_TEXT.upper())
            else:  # KIND_CAPTION
                caption_px = float(getattr(self._limits, "caption_font_px", FONT_SIZE_3XL))
                font_pt = text_px_to_font_pt(caption_px)
                colour = COLOR_DRAWING_TEXT.upper()

            out = []
            for seg in raw_segments:
                if seg.kind == "text":
                    out.append({"kind": "text", "text": seg.text})
                elif seg.kind == "math":
                    url_str = ""
                    w = 0.0
                    h = 0.0
                    if self._math_images is not None:
                        url = self._math_images.request(
                            owner_id=drawing.id,
                            source=seg.source,
                            display=seg.display,
                            font_px=font_pt,
                            colour=colour,
                            dpr=self._dpr,
                        )
                        if url:
                            url_str = url
                            img = self._math_images.get_image_by_url(url)
                            if img is not None and not img.isNull():
                                w = float(img.width() / self._dpr)
                                h = float(img.height() / self._dpr)
                    raw_src = getattr(seg, "raw", None) or (f"$${seg.source}$$" if seg.display else f"${seg.source}$")
                    out.append({
                        "kind": "math",
                        "source": seg.source,
                        "display": bool(seg.display),
                        "raw": raw_src,
                        "url": url_str,
                        "width": float(w),
                        "height": float(h),
                    })
            return out
        elif role == ROLE_IMAGE_URL:
            if drawing.kind != KIND_IMAGE:
                return ""
            props = getattr(drawing, "props", {})
            img_id = props.get("image_id", "") if hasattr(props, "get") else ""
            if not img_id:
                return ""
            if self._figures is not None:
                img = self._figures.get(img_id)
                if img is not None and not img.isNull():
                    self._figures.pin(drawing.id, img_id)
                    return f"image://figure/{img_id}"
            if img_id not in self._logged_missing_figures:
                self._logged_missing_figures.add(img_id)
                logger.warning("drawing %s references unregistered figure id %s", drawing.id, img_id)
            return ""
        return None

    def sync(self, store: DrawingStore) -> None:
        """
        Diffs by id against store.drawings() and store.captions():
          - removes rows that are gone (beginRemoveRows)
          - inserts new ones at their paint-order position (beginInsertRows)
          - emits dataChanged for rows whose slot, props, geometry, state, effects, or animate changed
        Never calls beginResetModel.
        """
        drawings = store.drawings()
        captions = store.captions()

        # Build target list: (drawing, slot)
        existing_slots = {d.id: slot for d, slot in self._items}
        target: List[Tuple[Drawing, int]] = []
        for d in drawings:
            if d in captions:
                slot = captions.index(d)
            elif d.kind == KIND_CAPTION and d.id in existing_slots:
                slot = existing_slots[d.id]
            else:
                slot = -1
            target.append((d, slot))

        target_ids = {d.id for d, _ in target}

        # 1. Removals: walk backwards to keep indices stable
        i = len(self._items) - 1
        while i >= 0:
            if self._items[i][0].id not in target_ids:
                removed_id = self._items[i][0].id
                if self._math_images is not None:
                    self._math_images.release(removed_id)
                if self._figures is not None:
                    self._figures.release(removed_id)
                self.beginRemoveRows(QModelIndex(), i, i)
                del self._items[i]
                self.endRemoveRows()
            i -= 1

        # 2. Insertions and updates to match target exactly
        for target_idx, (target_drawing, target_slot) in enumerate(target):
            if target_idx < len(self._items) and self._items[target_idx][0].id == target_drawing.id:
                # Matching row at same position: check for changes
                old_drawing, old_slot = self._items[target_idx]
                changed = (
                    old_slot != target_slot
                    or old_drawing.props != target_drawing.props
                    or old_drawing.geometry != target_drawing.geometry
                    or getattr(old_drawing, "state", "shown") != getattr(target_drawing, "state", "shown")
                    or getattr(old_drawing, "animate", False) != getattr(target_drawing, "animate", False)
                    or getattr(old_drawing, "effects", ()) != getattr(target_drawing, "effects", ())
                )
                if changed:
                    if old_drawing.props != target_drawing.props:
                        if self._math_images is not None:
                            self._math_images.release(target_drawing.id)
                        if self._figures is not None:
                            self._figures.release(target_drawing.id)
                            if target_drawing.kind == KIND_IMAGE:
                                fig_id = target_drawing.props.get("image_id")
                                if fig_id:
                                    self._figures.pin(target_drawing.id, fig_id)
                    self._items[target_idx] = (target_drawing, target_slot)
                    idx = self.index(target_idx, 0)
                    self.dataChanged.emit(idx, idx, [ROLE_SLOT, ROLE_PROPS, ROLE_GEOMETRY, ROLE_DRAWING_STATE, ROLE_EFFECTS, ROLE_ANIMATE, ROLE_SEGMENTS, ROLE_IMAGE_URL])
            else:
                # Target row is not at target_idx
                existing_idx = None
                for k in range(target_idx, len(self._items)):
                    if self._items[k][0].id == target_drawing.id:
                        existing_idx = k
                        break

                if existing_idx is not None:
                    # Move row to target_idx
                    self.beginMoveRows(QModelIndex(), existing_idx, existing_idx, QModelIndex(), target_idx)
                    item = self._items.pop(existing_idx)
                    self._items.insert(target_idx, item)
                    self.endMoveRows()

                    old_drawing, old_slot = self._items[target_idx]
                    changed = (
                        old_slot != target_slot
                        or old_drawing.props != target_drawing.props
                        or old_drawing.geometry != target_drawing.geometry
                        or getattr(old_drawing, "state", "shown") != getattr(target_drawing, "state", "shown")
                        or getattr(old_drawing, "animate", False) != getattr(target_drawing, "animate", False)
                        or getattr(old_drawing, "effects", ()) != getattr(target_drawing, "effects", ())
                    )
                    if changed:
                        if old_drawing.props != target_drawing.props:
                            if self._math_images is not None:
                                self._math_images.release(target_drawing.id)
                            if self._figures is not None:
                                self._figures.release(target_drawing.id)
                                if target_drawing.kind == KIND_IMAGE:
                                    fig_id = target_drawing.props.get("image_id")
                                    if fig_id:
                                        self._figures.pin(target_drawing.id, fig_id)
                        self._items[target_idx] = (target_drawing, target_slot)
                        idx = self.index(target_idx, 0)
                        self.dataChanged.emit(idx, idx, [ROLE_SLOT, ROLE_PROPS, ROLE_GEOMETRY, ROLE_DRAWING_STATE, ROLE_EFFECTS, ROLE_ANIMATE, ROLE_SEGMENTS, ROLE_IMAGE_URL])
                else:
                    # Insert new row at target_idx
                    if self._figures is not None and target_drawing.kind == KIND_IMAGE:
                        fig_id = target_drawing.props.get("image_id")
                        if fig_id:
                            self._figures.pin(target_drawing.id, fig_id)
                    self.beginInsertRows(QModelIndex(), target_idx, target_idx)
                    self._items.insert(target_idx, (target_drawing, target_slot))
                    self.endInsertRows()
