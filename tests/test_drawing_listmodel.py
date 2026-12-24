"""Pin tests for DrawingListModel.data over every role, drawing kind, and state (#143 P4b)."""

import logging
import sys
from types import MappingProxyType, SimpleNamespace

import pytest
from PyQt6.QtCore import QModelIndex, Qt
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from src.overlay.drawing.listmodel import (
    DrawingListModel,
    ROLE_ANIMATE,
    ROLE_DRAWING_ID,
    ROLE_DRAWING_STATE,
    ROLE_EFFECTS,
    ROLE_GEOMETRY,
    ROLE_IMAGE_URL,
    ROLE_KIND,
    ROLE_OWNER,
    ROLE_PROPS,
    ROLE_SEGMENTS,
    ROLE_SLOT,
    ROLE_Z,
)
from src.overlay.drawing.mathimages import text_px_to_font_pt
from src.overlay.drawing.model import (
    Drawing,
    DrawingLimits,
    Effect,
    KIND_CAPTION,
    KIND_ELLIPSE,
    KIND_GROUP,
    KIND_HIGHLIGHT,
    KIND_IMAGE,
    KIND_LINE,
    KIND_MARK,
    KIND_MARKER,
    KIND_PATH,
    KIND_SPOTLIGHT,
    KIND_TEXT,
    Owner,
)
from src.theme import COLOR_DRAWING_TEXT

ALL_ROLES = (
    ROLE_DRAWING_ID,
    ROLE_KIND,
    ROLE_OWNER,
    ROLE_GEOMETRY,
    ROLE_PROPS,
    ROLE_Z,
    ROLE_DRAWING_STATE,
    ROLE_SLOT,
    ROLE_EFFECTS,
    ROLE_ANIMATE,
    ROLE_SEGMENTS,
    ROLE_IMAGE_URL,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _model_with(items, **kwargs):
    model = DrawingListModel(**kwargs)
    model._items = list(items)
    return model


def _drawing(
    kind,
    *,
    drawing_id="d1",
    owner=Owner.FRONTLINE,
    geometry=None,
    props=None,
    z=1,
    state="shown",
    effects=(),
    animate=False,
):
    return Drawing(
        id=drawing_id,
        kind=kind,
        owner=owner,
        geometry=MappingProxyType(geometry or {}),
        props=MappingProxyType(props or {}),
        z=z,
        created_at=0.0,
        expires_at=None,
        effects=effects,
        state=state,
        animate=animate,
    )


def _sample_drawings():
    fade = (Effect("fade", MappingProxyType({"in_ms": 200, "out_ms": 400})),)
    return [
        (_drawing(KIND_MARKER, drawing_id="m1", geometry={"x": 10.0, "y": 20.0}, props={"label": "M", "color": "not-a-color"}, state="entering", effects=fade, animate=True), -1),
        (_drawing(KIND_HIGHLIGHT, drawing_id="h1", geometry={"x": 1.0, "y": 2.0, "w": 30.0, "h": 40.0}, props={"label": "H", "color": "#38BDF8"}, state="shown", effects=fade), -1),
        (_drawing(KIND_TEXT, drawing_id="t1", geometry={"x": 5.0, "y": 6.0}, props={"text": "Note", "color": "#AABBCC", "style": "plate"}, state="leaving", effects=fade), -1),
        (_drawing(KIND_CAPTION, drawing_id="c1", geometry={}, props={"text": "Cap"}, state="shown", effects=fade), 2),
        (_drawing(KIND_IMAGE, drawing_id="i1", geometry={"x": 0.0, "y": 0.0, "w": 20.0, "h": 20.0}, props={"image_id": "fig-0123456789abcdef", "fit": "contain"}, state="entering", effects=fade), -1),
        (_drawing(KIND_GROUP, drawing_id="g1", geometry={}, props={"matrix": [1, 0, 0, 0, 1, 0, 0, 0, 1]}, state="shown", effects=fade), -1),
        (_drawing(KIND_LINE, drawing_id="l1", geometry={"points": [[0.0, 0.0], [100.0, 0.0]], "heads": "both", "width_px": 4}, props={"label": "L", "color": " #00ff00 "}, state="shown", effects=fade), -1),
        (_drawing(KIND_LINE, drawing_id="l2", geometry={"points": [[0.0, 0.0], [20.0, 0.0]], "heads": "none", "width_px": 2}, props={"label": "L2", "color": "bogus"}, state="leaving", effects=fade), -1),
        (_drawing(KIND_PATH, drawing_id="p1", geometry={"points": [[0.0, 0.0], [10.0, 20.0], [30.0, 5.0]], "width_px": 3}, props={"color": "   "}, state="shown", effects=fade), -1),
        (_drawing(KIND_ELLIPSE, drawing_id="e1", geometry={"cx": 50.0, "cy": 40.0, "rx": 10.0, "ry": 20.0, "width_px": 2}, props={"color": 123}, state="entering", effects=fade), -1),
        (_drawing(KIND_MARK, drawing_id="k1", geometry={"points": [[10.0, 10.0], [40.0, 10.0]], "width_px": 3}, props={"color": "#ff0000"}, state="shown", effects=fade), -1),
        (_drawing(KIND_SPOTLIGHT, drawing_id="s1", geometry={"cx": 50.0, "cy": 50.0, "r": 30.0}, props={}, state="shown", effects=fade), -1),
    ]


def test_role_names_and_row_count_and_invalid_index(app):
    items = _sample_drawings()
    model = _model_with(items)
    assert model.roleNames() == {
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
    assert model.rowCount() == len(items)
    assert model.rowCount(model.index(0, 0)) == 0
    assert model.data(QModelIndex(), ROLE_DRAWING_ID) is None
    assert model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole) is None
    assert model.data(model.index(0, 0), Qt.ItemDataRole.UserRole + 999) is None


def test_data_every_role_over_every_kind_and_state(app):
    items = _sample_drawings()
    model = _model_with(items)

    for row, (drawing, slot) in enumerate(items):
        idx = model.index(row, 0)
        assert model.data(idx, ROLE_DRAWING_ID) == drawing.id
        assert model.data(idx, ROLE_KIND) == drawing.kind
        assert model.data(idx, ROLE_OWNER) == "frontline"
        assert model.data(idx, ROLE_Z) == drawing.z
        assert model.data(idx, ROLE_DRAWING_STATE) == drawing.state
        assert model.data(idx, ROLE_SLOT) == slot
        assert model.data(idx, ROLE_ANIMATE) is drawing.animate
        assert model.data(idx, ROLE_EFFECTS) == [{"type": "fade", "in_ms": 200, "out_ms": 400}]

        geom = model.data(idx, ROLE_GEOMETRY)
        props = model.data(idx, ROLE_PROPS)
        segments = model.data(idx, ROLE_SEGMENTS)
        img_url = model.data(idx, ROLE_IMAGE_URL)

        if drawing.kind == KIND_LINE:
            assert "bounds" in geom and "heads_points" in geom
            if drawing.geometry["heads"] == "both":
                assert len(geom["heads_points"]) == 2
                assert "shaft_svg" in geom
                # Valid stroke colour with spaces is kept unstripped.
                assert props["color"] == " #00ff00 "
            else:
                assert geom["heads_points"] == []
                assert "shaft_svg" not in geom
                assert props["color"] == ""
        elif drawing.kind in (KIND_PATH, KIND_ELLIPSE, KIND_MARK):
            assert "bounds" in geom and "heads_points" not in geom and "shaft_svg" not in geom
            if drawing.kind == KIND_MARK:
                assert props["color"] == "#ff0000"
            else:
                assert props["color"] == ""
        else:
            assert geom == dict(drawing.geometry)
            assert props == dict(drawing.props)

        if drawing.kind == KIND_TEXT:
            assert segments == [{"kind": "text", "text": "Note"}]
        elif drawing.kind == KIND_CAPTION:
            assert segments == [{"kind": "text", "text": "Cap"}]
        else:
            assert segments == []

        assert img_url == ""


def test_data_effects_role_quirks(app):
    class RedStr:
        def __str__(self):
            return " red "

    effects = (
        Effect("glow", MappingProxyType({"radius": 8, "colour": " #123456 "})),
        Effect("glow", MappingProxyType({"radius": 8, "colour": RedStr()})),
        Effect("glow", MappingProxyType({"radius": 8, "colour": None})),
        Effect("glow", MappingProxyType({"radius": 8, "colour": "   "})),
        Effect("glow", MappingProxyType({"radius": 8, "colour": "not-a-color"})),
        Effect("glow", MappingProxyType({"radius": 8})),
        Effect("colour_to", MappingProxyType({"colour": "#00ff00", "duration_ms": 100})),
        Effect("colour_to", MappingProxyType({"colour": " red ", "duration_ms": 100})),
        Effect("colour_to", MappingProxyType({"colour": RedStr(), "duration_ms": 100})),
        Effect("colour_to", MappingProxyType({"colour": "bogus", "duration_ms": 100})),
        Effect("pulse", MappingProxyType({"period_ms": 500, "amount": 0.1})),
    )
    model = _model_with([(_drawing(KIND_MARKER, effects=effects), -1)])
    assert model.data(model.index(0, 0), ROLE_EFFECTS) == [
        {"type": "glow", "radius": 8, "colour": "#123456"},
        {"type": "glow", "radius": 8, "colour": "red"},
        {"type": "glow", "radius": 8},
        {"type": "glow", "radius": 8},
        {"type": "glow", "radius": 8},
        {"type": "glow", "radius": 8},
        {"type": "colour_to", "colour": "#00ff00", "duration_ms": 100},
        # Unlike glow, colour_to does not strip whitespace (QColor.isValidColorName accepts it).
        {"type": "colour_to", "colour": " red ", "duration_ms": 100},
        {"type": "pulse", "period_ms": 500, "amount": 0.1},
    ]


def test_data_segments_role_text_and_caption_with_math_images(app):
    img = QImage(40, 20, QImage.Format.Format_ARGB32)
    img.fill(0xFFFFFFFF)
    requests = []

    class FakeMath:
        def request(self, **kw):
            requests.append(kw)
            if kw["source"] == "empty":
                return ""
            return f"image://math/{kw['source']}"

        def get_image_by_url(self, url):
            if url == "image://math/null":
                return QImage()
            return img

    limits = DrawingLimits(text_note_font_px=20, caption_font_px=24, text_note_color="#EEEEEE", max_formulas_per_note=4)
    text_d = _drawing(KIND_TEXT, drawing_id="t1", props={"text": "A $x$ B $$empty$$ C $null$", "color": 123})
    cap_d = _drawing(KIND_CAPTION, drawing_id="c1", props={"text": "Cap $y$", "color": "#111111"})
    model = _model_with([(text_d, -1), (cap_d, 0)], math_images=FakeMath(), dpr=2.0, limits=limits)

    text_segs = model.data(model.index(0, 0), ROLE_SEGMENTS)
    assert text_segs == [
        {"kind": "text", "text": "A "},
        {"kind": "math", "source": "x", "display": False, "raw": "$x$", "url": "image://math/x", "width": 20.0, "height": 10.0},
        {"kind": "text", "text": " B "},
        {"kind": "math", "source": "empty", "display": True, "raw": "$$empty$$", "url": "", "width": 0.0, "height": 0.0},
        {"kind": "text", "text": " C "},
        {"kind": "math", "source": "null", "display": False, "raw": "$null$", "url": "image://math/null", "width": 0.0, "height": 0.0},
    ]
    cap_segs = model.data(model.index(1, 0), ROLE_SEGMENTS)
    assert cap_segs[1]["url"] == "image://math/y"
    assert requests[0]["font_px"] == text_px_to_font_pt(20.0)
    assert requests[0]["colour"] == "#EEEEEE"
    assert requests[0]["dpr"] == 2.0
    assert requests[-1]["font_px"] == text_px_to_font_pt(24.0)
    assert requests[-1]["colour"] == COLOR_DRAWING_TEXT.upper()


def test_data_image_url_role_pin_and_missing_warning(app, caplog):
    valid_img = QImage(8, 8, QImage.Format.Format_ARGB32)
    valid_img.fill(0xFFFFFFFF)
    pinned = []

    class FakeFigures:
        def get(self, img_id):
            if img_id == "fig-ok":
                return valid_img
            if img_id == "fig-null":
                return QImage()
            return None

        def pin(self, drawing_id, img_id):
            pinned.append((drawing_id, img_id))

    model = _model_with([
        (_drawing(KIND_IMAGE, drawing_id="i1", props={"image_id": "fig-ok"}), -1),
        (_drawing(KIND_IMAGE, drawing_id="i2", props={"image_id": ""}), -1),
        (_drawing(KIND_IMAGE, drawing_id="i3", props={"image_id": "fig-null"}), -1),
        (_drawing(KIND_IMAGE, drawing_id="i4", props={"image_id": "fig-missing"}), -1),
        (_drawing(KIND_IMAGE, drawing_id="i5", props={"image_id": "fig-missing"}), -1),
    ], figures=FakeFigures())

    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.listmodel"):
        assert model.data(model.index(0, 0), ROLE_IMAGE_URL) == "image://figure/fig-ok"
        assert model.data(model.index(1, 0), ROLE_IMAGE_URL) == ""
        assert model.data(model.index(2, 0), ROLE_IMAGE_URL) == ""
        assert model.data(model.index(3, 0), ROLE_IMAGE_URL) == ""
        assert model.data(model.index(4, 0), ROLE_IMAGE_URL) == ""

    assert pinned == [("i1", "fig-ok")]
    warnings = [r.getMessage() for r in caplog.records]
    assert sum("fig-null" in m for m in warnings) == 1
    assert sum("fig-missing" in m for m in warnings) == 1


def test_data_duck_typed_drawing_fallbacks(app):
    stub = SimpleNamespace(
        id="stub1",
        kind=KIND_MARKER,
        owner="raw-owner",
        geometry={"x": 1.0, "y": 2.0},
        props={},
        z=7,
    )
    model = _model_with([(stub, 3)])
    idx = model.index(0, 0)
    assert model.data(idx, ROLE_OWNER) == "raw-owner"
    assert model.data(idx, ROLE_DRAWING_STATE) == "shown"
    assert model.data(idx, ROLE_EFFECTS) == []
    assert model.data(idx, ROLE_ANIMATE) is False
    assert model.data(idx, ROLE_SLOT) == 3
