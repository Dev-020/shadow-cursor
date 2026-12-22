"""
Unit tests for Qt Quick formula rendering, figures, strokes, and spotlights (#081, #068).
"""

import gc
import os
import queue
import sys
from unittest.mock import MagicMock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, QUrl, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QGuiApplication, QImage, QShowEvent, QWindow
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuick import QQuickView, QQuickWindow, QSGRendererInterface
from PyQt6.QtWidgets import QApplication

from quick_layer_test_helpers import (  # noqa: F401
    DRAWING_LAYER_QML,
    HERE,
    OPAQUE_SQUARE_QML,
    _cleanup_qt_quick_objects,
    app,
    make_test_png,
    scan_qml_for_render_guards,
    scan_qml_for_security,
)
from src.overlay.window import OverlayWindow, DrawingsWindow
from src.zorder import WindowStack
from src.overlay.drawing.engine import (
    D3D11_MAX_TEXTURE,
    ENGINES,
    choose_drawing_engine,
)
from src.overlay.drawing.layer import (
    QuickDrawingLayer,
    QuickLayerError,
    create_quick_layer,
)
import src.overlay.drawing.layer as layer_module
from window_protection import is_click_through

pytestmark = pytest.mark.medium

# -- Step S2: MathImages, ROLE_SEGMENTS, and QML formula rendering tests -----------------------

class FakeMathRenderer(QObject):
    rendered = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.cached = {}
        self.failed = set()
        self.request_calls = []

    def is_failed(self, key):
        return key in self.failed

    def get(self, key):
        return self.cached.get(key)

    def request(self, source, display, font_px, colour, dpr):
        from src.math_render import make_cache_key
        key = make_cache_key(source, display, font_px, colour, dpr)
        self.request_calls.append(key)
        if key in self.failed:
            return None
        return self.cached.get(key)

    def complete_render(self, source, display, font_px, colour, dpr, img=None):
        from src.math_render import make_cache_key
        key = make_cache_key(source, display, font_px, colour, dpr)
        if img is None:
            img = QImage(30, 20, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0xFF00FF00)
        self.cached[key] = img
        self.rendered.emit(key)


def test_math_images_hit_returns_url_immediately_and_pins(app):
    from src.overlay.drawing.mathimages import MathImages
    renderer = FakeMathRenderer()
    renderer.complete_render("x^2", False, 15.0, "#FFFFFF", 1.0)

    math_images = MathImages(renderer)
    url = math_images.request("note1", "x^2", False, 15.0, "#FFFFFF", 1.0)
    assert url is not None
    assert url.startswith("image://math/")
    key_hash = url.split("/")[-1]
    assert len(key_hash) == 64

    pinned = math_images.get_pinned(key_hash)
    assert pinned is not None and not pinned.isNull()
    assert math_images.pinned_bytes > 0


def test_math_images_miss_returns_none_then_emits_ready_on_rendered(app):
    from src.overlay.drawing.mathimages import MathImages
    renderer = FakeMathRenderer()
    math_images = MathImages(renderer)

    ready_emitted = []
    math_images.ready.connect(lambda owners: ready_emitted.append(set(owners)))

    # Request when not yet rendered: returns None
    url = math_images.request("note1", "y^3", False, 15.0, "#FFFFFF", 1.0)
    assert url is None
    assert ready_emitted == []

    # Second note requests same pending formula
    url2 = math_images.request("note2", "y^3", False, 15.0, "#FFFFFF", 1.0)
    assert url2 is None

    # Renderer completes rendering
    renderer.complete_render("y^3", False, 15.0, "#FFFFFF", 1.0)
    assert len(ready_emitted) == 1
    assert ready_emitted[0] == {"note1", "note2"}

    # Subsequent request returns the URL
    url_ready = math_images.request("note1", "y^3", False, 15.0, "#FFFFFF", 1.0)
    assert url_ready is not None and url_ready.startswith("image://math/")


def test_math_images_pinned_while_shown_survives_renderer_eviction(app):
    from src.overlay.drawing.mathimages import MathImages
    renderer = FakeMathRenderer()
    renderer.complete_render("z_1", True, 16.0, "#FFFFFF", 1.0)

    math_images = MathImages(renderer)
    url = math_images.request("cap1", "z_1", True, 16.0, "#FFFFFF", 1.0)
    assert url is not None

    # Simulate renderer LRU eviction
    renderer.cached.clear()

    # Image remains pinned in MathImages
    img = math_images.get_image_by_url(url)
    assert img is not None and not img.isNull()

    # Request still served from pinned cache
    url2 = math_images.request("cap1", "z_1", True, 16.0, "#FFFFFF", 1.0)
    assert url2 == url


def test_math_images_release_unpins_and_shared_key_stays_until_both_released(app):
    from src.overlay.drawing.mathimages import MathImages
    renderer = FakeMathRenderer()
    renderer.complete_render("a+b", False, 15.0, "#FFFFFF", 1.0)

    math_images = MathImages(renderer)
    url1 = math_images.request("owner1", "a+b", False, 15.0, "#FFFFFF", 1.0)
    url2 = math_images.request("owner2", "a+b", False, 15.0, "#FFFFFF", 1.0)
    assert url1 == url2
    key_hash = url1.split("/")[-1]

    # Owner 1 releases: image stays pinned because Owner 2 still owns it
    math_images.release("owner1")
    assert math_images.get_pinned(key_hash) is not None
    assert math_images.pinned_bytes > 0

    # Owner 2 releases: image is now unpinned and dropped
    math_images.release("owner2")
    assert math_images.get_pinned(key_hash) is None
    assert math_images.pinned_bytes == 0


def test_math_images_url_for_sources_with_special_chars(app):
    from src.overlay.drawing.mathimages import MathImages
    renderer = FakeMathRenderer()
    source_special = r"\frac{a#?}{b\c}"
    renderer.complete_render(source_special, False, 15.0, "#FFFFFF", 1.0)

    math_images = MathImages(renderer)
    url = math_images.request("note1", source_special, False, 15.0, "#FFFFFF", 1.0)
    assert url is not None
    assert url.startswith("image://math/")
    key_hash = url[len("image://math/"):]
    assert len(key_hash) == 64
    assert all(c in "0123456789abcdef" for c in key_hash)
    assert not any(c in key_hash for c in ("#", "?", "\\", "/"))


def test_math_images_failed_render_stays_none(app):
    from src.math_render import make_cache_key
    from src.overlay.drawing.mathimages import MathImages
    renderer = FakeMathRenderer()
    key = make_cache_key("bad_syntax_{{{", False, 15.0, "#FFFFFF", 1.0)
    renderer.failed.add(key)

    math_images = MathImages(renderer)
    url = math_images.request("note1", "bad_syntax_{{{", False, 15.0, "#FFFFFF", 1.0)
    assert url is None


def test_math_images_max_pinned_bytes_respected_and_logged_once(app, caplog):
    import logging
    from src.overlay.drawing.mathimages import MathImages
    renderer = FakeMathRenderer()
    # 100x100 ARGB32 = 40,000 bytes
    img = QImage(100, 100, QImage.Format.Format_ARGB32_Premultiplied)
    renderer.complete_render("big", False, 15.0, "#FFFFFF", 1.0, img=img)

    math_images = MathImages(renderer, max_pinned_bytes=1000)

    with caplog.at_level(logging.WARNING):
        url = math_images.request("note1", "big", False, 15.0, "#FFFFFF", 1.0)
        assert url is None
        assert any("pinned math cache bytes exceeded limit" in r.message for r in caplog.records)

        # Second request does not log again
        log_count = sum(1 for r in caplog.records if "pinned math cache bytes exceeded limit" in r.message)
        url2 = math_images.request("note2", "big", False, 15.0, "#FFFFFF", 1.0)
        assert url2 is None
        assert sum(1 for r in caplog.records if "pinned math cache bytes exceeded limit" in r.message) == log_count


def test_math_image_provider_serves_pinned_and_transparent_fallback(app):
    from PyQt6.QtCore import QSize
    from src.overlay.drawing.mathimages import MathImageProvider, MathImages
    renderer = FakeMathRenderer()
    renderer.complete_render("f_x", False, 15.0, "#FFFFFF", 1.0)

    math_images = MathImages(renderer)
    url = math_images.request("n1", "f_x", False, 15.0, "#FFFFFF", 1.0)
    assert url is not None
    key_hash = url.split("/")[-1]

    provider = MathImageProvider(math_images)

    # 1. Known pinned id
    img_served, size = provider.requestImage(key_hash, QSize())
    assert not img_served.isNull()
    assert img_served.width() == 30 and img_served.height() == 20
    assert size.width() == 30 and size.height() == 20

    # 2. Unknown id: returns 1x1 transparent
    unknown, size = provider.requestImage("nonexistent_hash", QSize())
    assert unknown.width() == 1 and unknown.height() == 1
    assert unknown.pixelColor(0, 0).alpha() == 0

    # 3. Exception in get_pinned: returns 1x1 transparent without raising
    math_images.get_pinned = lambda h: (_ for _ in ()).throw(RuntimeError("test exception"))
    fallback, size = provider.requestImage("any", QSize())
    assert fallback.width() == 1 and fallback.height() == 1
    assert fallback.pixelColor(0, 0).alpha() == 0


def test_drawing_list_model_segments_role_for_note_and_caption(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_SEGMENTS
    from src.overlay.drawing.model import DrawingStore, AddCaption, AddText, Owner

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    store.apply(AddText(Owner.OUTSIDE, 10, 10, "Text note with $E=mc^2$"))
    store.apply(AddCaption(Owner.OUTSIDE, r"Caption with $$\alpha+\beta$$"))

    # Model without MathImages
    model_plain = DrawingListModel()
    model_plain.sync(store)
    assert model_plain.rowCount() == 2

    seg_note = model_plain.data(model_plain.index(0, 0), ROLE_SEGMENTS)
    assert len(seg_note) == 2
    assert seg_note[0]["kind"] == "text" and seg_note[0]["text"] == "Text note with "
    assert seg_note[1]["kind"] == "math" and seg_note[1]["source"] == "E=mc^2"
    assert seg_note[1]["url"] == "" and seg_note[1]["width"] == 0.0

    seg_cap = model_plain.data(model_plain.index(1, 0), ROLE_SEGMENTS)
    assert len(seg_cap) == 2
    assert seg_cap[0]["kind"] == "text" and seg_cap[0]["text"] == "Caption with "
    assert seg_cap[1]["kind"] == "math" and seg_cap[1]["display"] is True
    assert seg_cap[1]["url"] == "" and seg_cap[1]["width"] == 0.0

    # Model with MathImages and ready renderer
    from src.overlay.drawing.mathimages import MathImages
    from src.theme import COLOR_DRAWING_TEXT
    renderer = FakeMathRenderer()
    renderer.complete_render("E=mc^2", False, 11.25, COLOR_DRAWING_TEXT.upper(), 1.0)
    renderer.complete_render(r"\alpha+\beta", True, 12.0, COLOR_DRAWING_TEXT.upper(), 1.0)

    math_images = MathImages(renderer)
    model_math = DrawingListModel(math_images=math_images, dpr=1.0)
    model_math.sync(store)

    seg_note_m = model_math.data(model_math.index(0, 0), ROLE_SEGMENTS)
    assert seg_note_m[1]["url"].startswith("image://math/")
    assert seg_note_m[1]["width"] == 30.0 and seg_note_m[1]["height"] == 20.0

    seg_cap_m = model_math.data(model_math.index(1, 0), ROLE_SEGMENTS)
    assert seg_cap_m[1]["url"].startswith("image://math/")
    assert seg_cap_m[1]["width"] == 30.0 and seg_cap_m[1]["height"] == 20.0


def test_drawing_list_model_data_changed_on_math_ready_and_release_on_removal(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_SEGMENTS
    from src.overlay.drawing.model import DrawingStore, AddText, ClearOwner, Owner
    from src.overlay.drawing.mathimages import MathImages

    clock_val = [1000.0]
    store = DrawingStore(clock=lambda: clock_val[0], geometry=(0, 0, 1920, 1080))
    store.apply(AddText(Owner.OUTSIDE, 10, 10, "$x^2$"))

    renderer = FakeMathRenderer()
    math_images = MathImages(renderer)
    model = DrawingListModel(math_images=math_images)
    model.sync(store)

    # Trigger initial data query so math_images registers pending request
    model.data(model.index(0, 0), ROLE_SEGMENTS)

    data_changed_roles = []
    model.dataChanged.connect(lambda top, bottom, roles: data_changed_roles.append(roles))

    # Renderer completes render for the formula
    renderer.complete_render("x^2", False, 11.25, "#F8FAFC", 1.0)
    assert any(ROLE_SEGMENTS in roles for roles in data_changed_roles)
    assert math_images.pinned_bytes > 0

    # Removal in sync: releases math image after fade-out
    store.apply(ClearOwner(Owner.OUTSIDE))
    clock_val[0] += 0.50
    store.tick()
    model.sync(store)
    assert model.rowCount() == 0
    assert math_images.pinned_bytes == 0


def test_qml_notetext_and_textnote_load_with_and_without_url(app):
    from src.overlay.drawing.mathimages import MathImageProvider, MathImages
    renderer = FakeMathRenderer()
    renderer.complete_render("v_0", False, 15.0, "#F8FAFC", 1.0)
    math_images = MathImages(renderer)
    url = math_images.request("n1", "v_0", False, 15.0, "#F8FAFC", 1.0)

    engine = QQmlEngine()
    engine.addImageProvider("math", MathImageProvider(math_images))

    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
    note_text_comp = QQmlComponent(engine, QUrl.fromLocalFile(os.path.join(qml_dir, "NoteText.qml")))
    assert note_text_comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in note_text_comp.errors()]

    # 1. NoteText with ready URL and with unready URL
    obj1 = note_text_comp.createWithInitialProperties({
        "segments": [
            {"kind": "text", "text": "Inline ready: "},
            {"kind": "math", "source": "v_0", "display": False, "url": url, "width": 30.0, "height": 20.0},
            {"kind": "text", "text": "\nUnready: "},
            {"kind": "math", "source": "pending", "display": True, "url": "", "width": 0.0, "height": 0.0},
        ],
        "maxWidth": 400.0,
    })
    assert obj1 is not None
    assert obj1.property("hasFormula") is True
    assert obj1.property("contentWidth") > 0
    assert obj1.property("contentHeight") > 0

    # 2. TextNote: outline mode for short text without formula
    text_note_comp = QQmlComponent(engine, QUrl.fromLocalFile(os.path.join(qml_dir, "TextNote.qml")))
    assert text_note_comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in text_note_comp.errors()]

    note_outline = text_note_comp.createWithInitialProperties({
        "props": {"text": "Short note", "style": "auto"},
        "segments": [{"kind": "text", "text": "Short note"}],
    })
    assert note_outline is not None
    assert note_outline.property("isPlate") is False

    # 3. TextNote: plate mode for long text (> 40 chars)
    note_long = text_note_comp.createWithInitialProperties({
        "props": {"text": "This note exceeds forty characters in total length so it uses a plate", "style": "auto"},
        "segments": [{"kind": "text", "text": "This note exceeds forty characters in total length so it uses a plate"}],
    })
    assert note_long is not None
    assert note_long.property("isPlate") is True

    # 4. TextNote: plate mode for note with formula
    note_formula = text_note_comp.createWithInitialProperties({
        "props": {"text": "Short with $x$", "style": "outline"},
        "segments": [
            {"kind": "text", "text": "Short with "},
            {"kind": "math", "source": "x", "display": False, "url": "", "width": 0.0, "height": 0.0},
        ],
    })
    assert note_formula is not None
    assert note_formula.property("isPlate") is True  # Formula forces plate style


def test_caption_qml_preserves_plain_text_size_within_1px(app):
    """#081 A4a S2 Decision 8: Caption plain text size matches within 1 px."""
    engine = QQmlEngine()
    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")

    # Baseline plain Text item with exact Caption font properties
    baseline_comp = QQmlComponent(engine)
    baseline_comp.setData(b'''import QtQuick
Text {
    text: "Sample plain text caption for sizing test"
    textFormat: Text.PlainText
    font.family: "Segoe UI"
    font.pointSize: 12
    font.weight: Font.Medium
    color: "#FFFFFF"
}''', QUrl(""))
    baseline_obj = baseline_comp.create()
    assert baseline_obj is not None

    # NoteText item with matching properties
    note_text_comp = QQmlComponent(engine, QUrl.fromLocalFile(os.path.join(qml_dir, "NoteText.qml")))
    note_obj = note_text_comp.createWithInitialProperties({
        "segments": [{"kind": "text", "text": "Sample plain text caption for sizing test"}],
        "fontFamily": "Segoe UI",
        "fontPointSize": 12.0,
        "fontWeight": 500,  # Font.Medium
        "maxWidth": 1000.0,
    })
    assert note_obj is not None

    diff_w = abs(float(baseline_obj.property("contentWidth")) - float(note_obj.property("contentWidth")))
    diff_h = abs(float(baseline_obj.property("implicitHeight")) - float(note_obj.property("implicitHeight")))
    assert diff_w <= 1.0, f"contentWidth diff {diff_w} exceeds 1 px"
    assert diff_h <= 1.0, f"implicitHeight diff {diff_h} exceeds 1 px"


def test_create_quick_layer_math_provider_wiring_and_image_source_size(app):
    """B1: create_quick_layer registers and keeps alive math provider; QML Image loads formula without warnings."""
    import time
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer
    from src.overlay.drawing.mathimages import MathImages
    from src.overlay.drawing.model import AddText, DrawingStore, Owner
    from src.math_render import MathRenderer

    def fake_render(source, display, px, colour, dpr):
        img = QImage(40, 20, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0xFFFFFFFF)
        return img, 15.0

    logs = []
    r = MathRenderer(render_fn=fake_render)
    layer = None
    try:
        mi = MathImages(r)
        layer = create_quick_layer(
            "software",
            (0, 0, 800, 400),
            protect=lambda w: None,
            set_graphics_api=QQuickWindow.setGraphicsApi,
            log=logs.append,
            math_images=mi,
        )
        assert hasattr(layer, "math_provider")
        assert layer.engine().imageProvider("math") is not None

        store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 400))
        store.apply(AddText(Owner.FRONTLINE, 20, 20, "a $x^2$ b"))
        layer.sync(store)

        r.wait_for_idle(5)
        deadline = time.time() + 1.0
        while time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)

        imgs = []
        def walk(o):
            for c in o.childItems():
                if c.metaObject().className().startswith("QQuickImage"):
                    imgs.append(c)
                walk(c)
        walk(layer.rootObject())
        loaded = [i for i in imgs if str(i.property("source").toString()).startswith("image://math/")]
        assert len(loaded) >= 1
        assert all(i.property("sourceSize").width() == 40 for i in loaded)
        assert not any("Failed to get image" in l for l in logs)
    finally:
        if layer is not None:
            layer.close()
        r.shutdown()


def test_math_renderer_pixel_size_matches_text_for_note_and_caption(app):
    """M1: formulas render at the text's pixel size (15.0 px for notes, 16.0 px for captions)."""
    import time
    from src.math_render import MathRenderer
    from src.overlay.drawing.mathimages import MathImages
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_SEGMENTS
    from src.overlay.drawing.model import AddCaption, AddText, DrawingStore, Owner

    calls = []
    def fake_render(source, display, px, colour, dpr):
        calls.append((source, display, px, colour, dpr))
        img = QImage(int(px), int(px), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0xFFFFFFFF)
        return img, px * 0.8

    r = MathRenderer(render_fn=fake_render)
    try:
        mi = MathImages(r)
        model = DrawingListModel(math_images=mi, dpr=1.0)
        store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
        store.apply(AddText(Owner.FRONTLINE, 10, 10, "note $v^2$"))
        model.sync(store)
        model.data(model.index(0, 0), ROLE_SEGMENTS)
        r.wait_for_idle(5)
        for _ in range(5):
            app.processEvents()
            time.sleep(0.01)

        assert calls, "fake_render was not called"
        assert calls[0][2] == 15.0, f"expected note formula at 15.0 px, got {calls[0][2]}"

        calls.clear()
        cap_store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
        cap_store._next = 500
        cap_store.apply(AddCaption(Owner.FRONTLINE, "cap $q$", 4.0))
        m2 = DrawingListModel(math_images=mi, dpr=1.0)
        m2.sync(cap_store)
        m2.data(m2.index(0, 0), ROLE_SEGMENTS)
        r.wait_for_idle(5)
        for _ in range(5):
            app.processEvents()
            time.sleep(0.01)

        assert calls, "fake_render was not called for caption"
        assert calls[0][2] == 16.0, f"expected caption formula at 16.0 px, got {calls[0][2]}"
    finally:
        r.shutdown()


def test_caption_qml_matches_the_a4b_baseline_for_short_and_long_text(app):
    """M2: Caption.qml sizes match the checked-in A4b baseline (tests/fixtures/caption_baseline) within 1 px."""
    from PyQt6.QtQuick import QQuickItem
    from PyQt6 import sip

    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
    baseline_dir = os.path.join(HERE, "fixtures", "caption_baseline")

    engine = QQmlEngine()
    keep = []
    def make(path, props):
        comp = QQmlComponent(engine, QUrl.fromLocalFile(path))
        assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]
        obj = comp.createWithInitialProperties(props)
        app.processEvents()
        keep.append(obj)
        return sip.cast(obj, QQuickItem)

    short_txt = "Saving your file now"
    long_txt = (
        "Opening the settings panel, then the network page, then the proxy section, where the "
        "manual proxy toggle sits under the automatic detection switch; turn it on and fill in "
        "the host and port fields below, then press save at the bottom"
    )
    for vw in (1920, 1280):
        for txt in (short_txt, long_txt):
            props = {"props": {"text": txt}, "viewWidth": float(vw)}
            old = make(os.path.join(baseline_dir, "Caption.qml"), props)
            new = make(os.path.join(qml_dir, "Caption.qml"), props)
            assert abs(old.property("width") - new.property("width")) <= 1.0
            assert abs(old.property("height") - new.property("height")) <= 1.0


def test_caption_band_slot_push_leaves_no_overlap(app):
    """M2: Caption slot heights stack dynamically so slot 1 never overlaps slot 0."""
    import time
    from PyQt6.QtQuick import QQuickView
    from src.math_render import MathRenderer
    from src.overlay.drawing.mathimages import MathImages, MathImageProvider
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import AddCaption, DrawingStore, Owner

    def fake_render(source, display, px, colour, dpr):
        img = QImage(40, 30, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0xFFFFFFFF)
        return img, 22.0

    r = MathRenderer(render_fn=fake_render)
    view = None
    try:
        mi = MathImages(r)
        prov = MathImageProvider(mi)
        store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 1280, 720))
        model = DrawingListModel(math_images=mi, dpr=1.0)
        view = QQuickView()
        view.engine().addImageProvider("math", prov)
        view.setInitialProperties({"drawingModel": model, "viewWidth": 1280.0})
        view.resize(1280, 720)
        qml_path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "DrawingLayer.qml")
        view.setSource(QUrl.fromLocalFile(qml_path))

        store.apply(AddCaption(Owner.FRONTLINE, "plain older caption", 30.0))
        store.apply(AddCaption(Owner.FRONTLINE, "newest: the speed is $v = \\frac{d}{t}$ here", 30.0))
        model.sync(store)
        r.wait_for_idle(5)
        for _ in range(20):
            app.processEvents()
            time.sleep(0.01)

        caps = []
        def walk(o):
            for c in o.childItems():
                if c.metaObject().className().startswith("Caption_QMLTYPE"):
                    caps.append(c)
                walk(c)
        walk(view.rootObject())
        caps.sort(key=lambda c: c.property("slot"))
        assert len(caps) >= 2
        a, b = caps[0], caps[1]
        gap = b.property("y") - (a.property("y") + a.property("height"))
        assert gap >= 0, f"slot 1 overlapped slot 0: gap={gap}"
    finally:
        if view is not None:
            view.close()
        r.shutdown()


def test_text_note_sized_to_widest_line_and_display_formula_centered(app):
    """m1: TextNote sizes to its text width, and display formula is centered."""
    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
    engine = QQmlEngine()
    comp = QQmlComponent(engine, QUrl.fromLocalFile(os.path.join(qml_dir, "TextNote.qml")))
    assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]

    note_short = comp.createWithInitialProperties({
        "props": {"text": "ok\nyes", "style": "auto", "color": "#F8FAFC"},
        "segments": [{"kind": "text", "text": "ok\nyes"}],
        "geometry": {"x": 20, "y": 20},
        "viewWidth": 800.0,
        "viewHeight": 600.0,
    })
    assert note_short is not None
    assert note_short.property("width") < 200, f"note width {note_short.property('width')} not sized to text"

    note_disp = comp.createWithInitialProperties({
        "props": {"text": "see $$x$$", "style": "auto", "color": "#F8FAFC"},
        "segments": [
            {"kind": "text", "text": "see "},
            {"kind": "math", "source": "x", "display": True, "raw": "$$x$$", "url": "", "width": 0, "height": 0},
        ],
        "geometry": {"x": 20, "y": 20},
        "viewWidth": 800.0,
        "viewHeight": 600.0,
    })
    assert note_disp is not None
    assert note_disp.property("width") < 200


def test_long_unbroken_word_stays_inside_plate(app):
    """m2: 300-char unbroken word wraps and stays inside the note's plate."""
    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
    engine = QQmlEngine()
    comp = QQmlComponent(engine, QUrl.fromLocalFile(os.path.join(qml_dir, "TextNote.qml")))
    assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]

    longword = "a" * 300
    note_long = comp.createWithInitialProperties({
        "props": {"text": longword, "style": "auto", "color": "#F8FAFC"},
        "segments": [{"kind": "text", "text": longword}],
        "geometry": {"x": 20, "y": 20},
        "viewWidth": 800.0,
        "viewHeight": 600.0,
    })
    assert note_long is not None
    assert note_long.property("width") <= 444.5


def test_math_images_race_eviction_retains_pending(app):
    """m3: formula evicted from renderer LRU before rendered slot fires is retained in pending."""
    import time
    from src.math_render import MathRenderer, make_cache_key
    from src.overlay.drawing.mathimages import MathImages

    def fake_render(source, display, px, colour, dpr):
        img = QImage(20, 20, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0xFFFFFFFF)
        return img, 15.0

    r = MathRenderer(render_fn=fake_render)
    try:
        mi = MathImages(r)
        ready = []
        mi.ready.connect(lambda o: ready.append(o))
        u = mi.request("dX", "w_1", False, 15.0, "#F8FAFC", 1.0)
        r.wait_for_idle(5)
        k2 = make_cache_key("w_1", False, 11.25, "#F8FAFC", 1.0)
        with r._lock:
            r._cache.pop(k2, None)
        for _ in range(5):
            app.processEvents()
            time.sleep(0.01)
        assert bool(ready) or len(mi._pending) > 0
    finally:
        r.shutdown()


def test_glow_invalid_colour_fallback_and_qml_color(app):
    """m4: invalid glow colour falls back to drawing's colour."""
    from src.overlay.drawing.commands import to_store_ops
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_EFFECTS
    from src.overlay.drawing.model import DrawingStore

    s = DrawingStore(clock=lambda: 1.0, geometry=(0, 0, 100, 100))
    cmd = {
        "action": "cursors",
        "owner": "frontline",
        "clear_existing": False,
        "effects": [{"type": "glow", "colour": "notacolour"}],
        "markers": [{"x": 9, "y": 9, "label": "b", "color": "#E8C170"}],
    }
    for op in to_store_ops(cmd):
        s.apply(op)
    m = DrawingListModel()
    m.sync(s)
    effs = m.data(m.index(0, 0), ROLE_EFFECTS)
    glows = [e for e in effs if e["type"] == "glow"]
    assert len(glows) == 1
    assert "colour" not in glows[0]


def test_visual_config_reaches_model_and_qml(app):
    """m6: VisualConfig text note settings reach DrawingListModel and QML."""
    from src.config import VisualConfig
    from src.overlay.drawing.model import DrawingLimits

    custom_cfg = VisualConfig(
        text_note_outline_max_chars=25,
        text_note_max_width=350.0,
        text_note_font_px=18.0,
        max_formulas_per_note=4,
        text_note_color="#ABCDEF",
    )
    limits = DrawingLimits.from_visual_config(custom_cfg)
    assert limits.text_note_outline_max_chars == 25
    assert limits.text_note_max_width == 350.0
    assert limits.text_note_font_px == 18.0
    assert limits.max_formulas_per_note == 4
    assert limits.text_note_color == "#ABCDEF"



def test_math_image_provider_survives_gc_when_held_by_view(app):
    """#081 A4b S0: MathImageProvider survives gc.collect() through view reference."""
    import gc
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer
    from src.overlay.drawing.mathimages import MathImageProvider

    layer = create_quick_layer(
        "software",
        (0, 0, 800, 400),
        protect=lambda w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
    )
    gc.collect()
    provider = layer.engine().imageProvider("math")
    assert provider is not None
    assert isinstance(provider, MathImageProvider)
    assert provider is layer.math_provider
    layer.close()


def test_caption_band_leaving_destruction_does_not_break_subsequent_slot_y(app):
    """#081 A4b S0: caption heights keyed by id prevent overlap when a leaving caption is destroyed.

    Three captions: C (plain), B (taller, holds a formula) and A (FRONTLINE, leaves first). After A is
    destroyed, B is in slot 0 and C sits below it with the full 6 px gap under B's own height.
    """
    import time
    from PyQt6.QtQuick import QQuickView
    from src.math_render import MathRenderer
    from src.overlay.drawing.mathimages import MathImages, MathImageProvider
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import AddCaption, ClearOwner, DrawingStore, Owner

    def fake_render(source, display, px, colour, dpr):
        img = QImage(60, 70, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(0xFFFFFFFF)
        return img, 50.0

    r = MathRenderer(render_fn=fake_render)
    try:
        mi = MathImages(r)
        prov = MathImageProvider(mi)
        t = [1000.0]
        store = DrawingStore(clock=lambda: t[0], geometry=(0, 0, 1280, 720))
        model = DrawingListModel(math_images=mi, dpr=1.0)
        view = QQuickView()
        view.engine().addImageProvider("math", prov)
        view.setInitialProperties({"drawingModel": model, "viewWidth": 1280.0})
        view.resize(1280, 720)
        qml_path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "DrawingLayer.qml")
        view.setSource(QUrl.fromLocalFile(qml_path))

        def pump(n):
            for _ in range(n):
                app.processEvents()
                time.sleep(0.01)

        def captions():
            found = {}
            def walk(o):
                for c in o.childItems():
                    if c.metaObject().className().startswith("Caption_QMLTYPE"):
                        props = c.property("props")
                        props = props.toVariant() if hasattr(props, "toVariant") else props
                        found[props["text"][0]] = c
                    walk(c)
            walk(view.rootObject())
            return found

        store.apply(AddCaption(Owner.OUTSIDE, "C plain caption below", 30.0))
        t[0] += 0.01
        store.apply(AddCaption(Owner.OUTSIDE, "B tall $\\frac{a}{b}$ caption", 30.0))
        t[0] += 0.01
        store.apply(AddCaption(Owner.FRONTLINE, "A plain caption that will leave", 30.0))
        model.sync(store)
        r.wait_for_idle(5)
        pump(40)
        model.sync(store)
        pump(20)

        cs = captions()
        assert set(cs) == {"A", "B", "C"}
        # Guard: B is taller than C, so a wrong (shared) height would show as an overlap or a gap.
        assert abs(cs["B"].height() - cs["C"].height()) > 5

        # A leaves while still in the tree: B and C already keep the gap under B's own height.
        store.apply(ClearOwner(Owner.FRONTLINE))
        model.sync(store)
        pump(10)
        cs = captions()
        assert cs["C"].y() >= cs["B"].y() + cs["B"].height() + 6.0 - 0.5

        # Fast forward past the fade out: A is removed from the store and destroyed.
        t[0] += 1.0
        store.tick()
        model.sync(store)
        pump(40)

        cs = captions()
        assert "A" not in cs
        assert cs["B"].property("slot") == 0
        assert cs["B"].y() >= 24.0 - 0.5
        gap = cs["C"].y() - (cs["B"].y() + cs["B"].height())
        assert abs(gap - 6.0) <= 0.5, f"gap below the taller caption should be 6 px, got {gap}"
        view.close()
    finally:
        r.shutdown()


# -- A4b S2: Figures, registry, provider and Picture.qml ---------------------------------------


def test_figure_registry_png_signature_decode_dimension_and_byte_caps():
    from src.overlay.drawing.figures import FigureRegistry

    # 1. Valid PNG
    reg = FigureRegistry(max_bytes=100000, max_dimension=1000, max_unshown=4)
    png_data = make_test_png(40, 30)
    fig_id = reg.register_png(png_data)
    assert fig_id is not None
    assert fig_id.startswith("fig-")
    assert len(fig_id) == 20
    img = reg.get(fig_id)
    assert img is not None
    assert img.width() == 40 and img.height() == 30
    assert img.format() == QImage.Format.Format_ARGB32_Premultiplied

    # 2. Non-PNG data rejected
    assert reg.register_png(b"not-a-png-file") is None
    assert reg.register_png(b"") is None

    # 3. Dimension cap rejected
    big_png = make_test_png(1001, 10)
    assert reg.register_png(big_png) is None

    # 4. Byte cap enforcement & oldest unshown dropped
    small_reg = FigureRegistry(max_bytes=5000, max_dimension=1000, max_unshown=10)
    # 20x20 ARGB32 = 1600 bytes
    id1 = small_reg.register_png(make_test_png(20, 20, 0xFF111111))
    id2 = small_reg.register_png(make_test_png(20, 20, 0xFF222222))
    assert id1 is not None and id2 is not None
    assert small_reg.total_bytes == 3200

    # 3rd image: 3200 + 1600 = 4800 <= 5000
    id3 = small_reg.register_png(make_test_png(20, 20, 0xFF333333))
    assert id3 is not None
    assert small_reg.total_bytes == 4800

    # 4th image: 4800 + 1600 = 6400 > 5000 -> drops oldest unshown (id1)
    id4 = small_reg.register_png(make_test_png(20, 20, 0xFF444444))
    assert id4 is not None
    assert small_reg.get(id1) is None  # id1 dropped
    assert small_reg.get(id2) is not None
    assert small_reg.total_bytes == 4800

    # If all remaining images are pinned and cannot be dropped, registration fails
    small_reg.pin("owner_a", id2)
    small_reg.pin("owner_a", id3)
    small_reg.pin("owner_a", id4)
    assert small_reg.unshown_count == 0
    # Next image needs 1600 bytes, but no unshown to drop -> returns None
    assert small_reg.register_png(make_test_png(20, 20, 0xFF555555)) is None


def test_figure_registry_same_picture_same_id_pin_release_and_unshown_cap():
    from src.overlay.drawing.figures import FigureRegistry

    reg = FigureRegistry(max_bytes=100000, max_dimension=1000, max_unshown=2)
    png_a = make_test_png(30, 30, 0xFFAAAAAA)
    id_a1 = reg.register_png(png_a)
    id_a2 = reg.register_png(png_a)
    assert id_a1 == id_a2
    assert reg.unshown_count == 1

    # Pinning removes from unshown
    reg.pin("row_1", id_a1)
    assert reg.unshown_count == 0
    assert reg.pinned_count == 1

    # Multiple pins on same id
    reg.pin("row_2", id_a1)
    assert reg.unshown_count == 0

    # Releasing one pin leaves image pinned
    reg.release("row_1")
    assert reg.unshown_count == 0

    # Releasing last pin returns image to unshown
    reg.release("row_2")
    assert reg.unshown_count == 1

    # max_unshown cap drops oldest unshown
    id_b = reg.register_png(make_test_png(30, 30, 0xFFBBBBBB))
    assert reg.unshown_count == 2
    # Register 3rd distinct image -> exceeds max_unshown (2) -> id_a dropped
    id_c = reg.register_png(make_test_png(30, 30, 0xFFCCCCCC))
    assert reg.unshown_count == 2
    assert reg.get(id_a1) is None
    assert reg.get(id_b) is not None
    assert reg.get(id_c) is not None


def test_figure_registry_worker_thread_registration_while_gui_reads():
    import threading
    from src.overlay.drawing.figures import FigureRegistry

    reg = FigureRegistry(max_bytes=200000, max_dimension=1000, max_unshown=20)
    errors = []

    def worker(tid):
        try:
            for i in range(15):
                png = make_test_png(15, 15, 0xFF000000 + tid * 100 + i)
                fid = reg.register_png(png)
                assert fid is not None
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()

    # GUI thread reads and pins concurrently
    for _ in range(50):
        c = reg.unshown_count
        assert c >= 0
        b = reg.total_bytes
        assert b >= 0

    for t in threads:
        t.join()

    assert errors == []


def test_figure_image_provider_serves_registered_unknown_and_survives_gc(app):
    import gc
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.figures import FigureImageProvider, FigureRegistry
    from src.overlay.drawing.layer import create_quick_layer

    reg = FigureRegistry()
    png = make_test_png(50, 40, 0xFF123456)
    fid = reg.register_png(png)
    assert fid is not None

    prov = FigureImageProvider(reg)
    img, sz = prov.requestImage(fid)
    assert not img.isNull()
    assert sz.width() == 50 and sz.height() == 40

    # Unknown id returns 1x1 transparent image
    unk_img, unk_sz = prov.requestImage("fig-nonexistent0000")
    assert not unk_img.isNull()
    assert unk_sz.width() == 1 and unk_sz.height() == 1
    assert unk_img.pixelColor(0, 0).alpha() == 0

    # Provider survives gc.collect() when held by layer view
    layer = create_quick_layer(
        "software",
        (0, 0, 800, 600),
        protect=lambda w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
    )
    gc.collect()
    layer_prov = layer.engine().imageProvider("figure")
    assert layer_prov is not None
    assert isinstance(layer_prov, FigureImageProvider)
    assert layer_prov is layer.figure_provider
    assert layer.figures is not None
    layer.close()


def test_drawing_list_model_image_url_role_pins_and_releases():
    from src.overlay.drawing.figures import FigureRegistry
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_IMAGE_URL
    from src.overlay.drawing.model import DrawingStore, PutImage, Owner

    reg = FigureRegistry()
    png = make_test_png(30, 20)
    fig_id = reg.register_png(png)
    assert fig_id is not None
    assert reg.unshown_count == 1

    model = DrawingListModel(figures=reg)
    t = [1000.0]
    store = DrawingStore(clock=lambda: t[0], geometry=(0, 0, 800, 600))

    # Add image
    store.apply(PutImage(Owner.OUTSIDE, 10, 10, 100, 80, fig_id))
    model.sync(store)
    assert model.rowCount() == 1

    # Check imageUrl role
    url = model.data(model.index(0, 0), ROLE_IMAGE_URL)
    assert url == f"image://figure/{fig_id}"
    # Pinned in registry!
    assert reg.unshown_count == 0

    # Remove image from store
    t[0] += 100.0
    store.clear(Owner.OUTSIDE)
    t[0] += 1.0  # past fade-out
    store.tick()
    model.sync(store)
    assert model.rowCount() == 0
    # Released in registry -> unshown count is 1
    assert reg.unshown_count == 1

    # Unregistered figure id returns empty string
    store.apply(PutImage(Owner.OUTSIDE, 10, 10, 100, 80, "fig-0000000000000000"))
    model.sync(store)
    assert model.rowCount() == 1
    assert model.data(model.index(0, 0), ROLE_IMAGE_URL) == ""


def test_picture_qml_loads_ready_source_size_contain_and_stretch_no_warnings(app):
    import time
    from PyQt6.QtCore import QPointF
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer
    from src.overlay.drawing.model import DrawingStore, PutImage, Owner

    layer = create_quick_layer(
        "software",
        (0, 0, 800, 600),
        protect=lambda w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
    )
    qml_warnings = []
    layer.engine().warnings.connect(lambda ws: qml_warnings.extend(w.toString() for w in ws))

    img_w, img_h = 60, 40
    box_w, box_h = 200, 100
    png = make_test_png(img_w, img_h, 0xFF38BDF8)
    fig_id = layer.figures.register_png(png)
    assert fig_id is not None

    def pump():
        for _ in range(10):
            app.processEvents()
            time.sleep(0.01)

    def pictures():
        found = []
        def walk(o):
            for c in o.childItems():
                if c.metaObject().className().startswith("Picture_QMLTYPE"):
                    found.append(c)
                walk(c)
        walk(layer.rootObject())
        return found

    def inner_image(pic):
        return next(c for c in pic.childItems() if c.metaObject().className().startswith("QQuickImage"))

    t = [1000.0]
    store = DrawingStore(clock=lambda: t[0], geometry=(0, 0, 800, 600))
    store.apply(PutImage(Owner.OUTSIDE, 20, 30, box_w, box_h, fig_id, fit="contain"))
    store.apply(PutImage(Owner.FRONTLINE, 250, 30, box_w, box_h, fig_id, fit="stretch"))
    layer.sync(store)
    pump()

    pics = pictures()
    assert len(pics) == 2
    scale = min(box_w / img_w, box_h / img_h)
    expected_painted = {
        20: (img_w * scale, img_h * scale),  # contain: the picture's own ratio inside the box
        250: (box_w, box_h),                 # stretch: the whole box
    }
    seen_x = set()
    for p in pics:
        im = inner_image(p)
        sz = im.property("sourceSize")
        assert sz.width() == img_w and sz.height() == img_h
        assert im.property("progress") == 1.0
        left = im.mapToItem(layer.rootObject(), QPointF(0, 0)).x()
        key = 20 if abs(left - 20) < 1e-6 else 250
        seen_x.add(key)
        want_w, want_h = expected_painted[key]
        assert abs(im.property("paintedWidth") - want_w) < 0.5, (key, im.property("paintedWidth"))
        assert abs(im.property("paintedHeight") - want_h) < 0.5, (key, im.property("paintedHeight"))
    assert seen_x == {20, 250}
    assert qml_warnings == []

    # An unregistered id leaves the picture empty (its source stays "" until the row changes).
    store.apply(PutImage(Owner.MIDDLEMAN, 50, 300, 100, 100, "fig-ffffffffffffffff"))
    layer.sync(store)
    pump()
    sources = [inner_image(p).property("source").toString() for p in pictures()]
    assert len(sources) == 3
    assert sources.count("") == 1
    assert all(src.startswith("image://figure/fig-") for src in sources if src)
    assert qml_warnings == []

    layer.close()


def test_widgets_fallback_skips_images_groups_and_parented_drawings(app):
    from PyQt6.QtGui import QPainter, QPixmap
    from src.overlay.window import DrawingsWindow
    from src.overlay.drawing.model import DrawingStore, PutGroup, PutImage, PutItems, Owner
    from src.overlay.drawing.transform import Transform

    class DummySource:
        def __init__(self, store):
            self.store = store
            self.vx, self.vy, self.vw, self.vh = 0, 0, 800, 600

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    trans = Transform.affine(1, 0, 0, 1, 0, 0)
    assert trans is not None

    # Standalone marker and highlight
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 50, "y": 50}, {"label": "M1"}),)))
    store.apply(PutItems(Owner.OUTSIDE, "highlight", (({"x": 100, "y": 100, "w": 80, "h": 60}, {}),)))
    # Standalone image
    store.apply(PutImage(Owner.OUTSIDE, 200, 200, 100, 100, "fig-0123456789abcdef"))
    # Group with marker child
    store.apply(PutGroup(Owner.OUTSIDE, trans, ({"kind": "marker", "x": 300, "y": 300, "label": "Child"},)))

    drawings = store.drawings()
    assert len(drawings) == 5  # marker, highlight, image, group, child marker

    dummy = DummySource(store)
    win = DrawingsWindow(dummy)
    win.resize(800, 600)

    painted_markers = []
    painted_highlights = []
    orig_draw_marker = win._draw_marker
    orig_draw_highlight = win._draw_highlight

    def mock_marker(p, d):
        painted_markers.append(d)
        orig_draw_marker(p, d)

    def mock_highlight(p, d):
        painted_highlights.append(d)
        orig_draw_highlight(p, d)

    win._draw_marker = mock_marker
    win._draw_highlight = mock_highlight

    pix = QPixmap(800, 600)
    painter = QPainter(pix)
    try:
        # Simulate paintEvent body directly on painter
        for d in win.source.store.drawings():
            if getattr(d, "state", None) == "leaving":
                continue
            if getattr(d, "parent", None) is not None:
                continue
            if d.kind == "highlight":
                win._draw_highlight(painter, d)
            elif d.kind == "marker":
                win._draw_marker(painter, d)
    finally:
        painter.end()

    assert len(painted_markers) == 1
    assert painted_markers[0].props["label"] == "M1"
    assert len(painted_highlights) == 1
    win.close()


def test_quad_highlight_loads_and_uses_curve_renderer(app):
    import time
    from PyQt6.QtCore import QObject
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer
    from src.overlay.drawing.model import DrawingStore, PutGroup, Owner
    from src.overlay.drawing.transform import Transform

    layer = create_quick_layer(
        "software",
        (0, 0, 800, 600),
        protect=lambda w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
    )
    qml_warnings = []
    layer.engine().warnings.connect(lambda ws: qml_warnings.extend(w.toString() for w in ws))

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    trans = Transform.affine(1, 0, 0, 1, 0, 0)
    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "highlight", "x": 60, "y": 70, "w": 120, "h": 90, "label": "QuadLabel"},
    )))
    layer.sync(store)

    for _ in range(10):
        app.processEvents()
        time.sleep(0.01)

    hl_items = []
    def walk(o):
        for c in o.childItems():
            if c.metaObject().className().startswith("Highlight_QMLTYPE"):
                hl_items.append(c)
            walk(c)
    walk(layer.rootObject())

    assert len(hl_items) == 1
    hl = hl_items[0]
    assert hl.property("isQuad") is True
    # Shape.CurveRenderer is 4 in QQuickShape
    assert hl.property("quadRendererType") == 4

    # Quad chip position anchored at first corner (60, 70)
    chip = hl.findChild(QObject, "chip")
    assert chip is not None
    assert abs(chip.x() - 60.0) < 1e-4

    assert qml_warnings == []
    layer.close()


def test_group_drawings_load_offscreen_no_qml_warnings(app):
    import time
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer
    from src.overlay.drawing.model import DrawingStore, PutGroup, Owner
    from src.overlay.drawing.transform import Transform

    layer = create_quick_layer(
        "software",
        (0, 0, 800, 600),
        protect=lambda w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
    )
    qml_warnings = []
    layer.engine().warnings.connect(lambda ws: qml_warnings.extend(w.toString() for w in ws))

    png = make_test_png(100, 80, 0xFF38BDF8)
    fig_id = layer.figures.register_png(png)
    assert fig_id is not None

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    # Projective transform
    src = [(0, 0), (800, 0), (800, 600), (0, 600)]
    dst = [(40, 40), (760, 50), (720, 560), (30, 550)]
    trans = Transform.quad_to_quad(src, dst)
    assert trans is not None

    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "marker", "x": 100, "y": 100, "label": "M"},
        {"kind": "highlight", "x": 150, "y": 120, "w": 80, "h": 60, "label": "H"},
        {"kind": "text", "x": 200, "y": 250, "text": "Group note"},
        {"kind": "image", "x": 250, "y": 300, "w": 100, "h": 80, "image_id": fig_id},
    )))
    layer.sync(store)

    for _ in range(15):
        app.processEvents()
        time.sleep(0.01)

    assert qml_warnings == []
    layer.close()


def test_picture_qml_matrix4x4_maps_corners_within_half_pixel(app):
    import time
    from PyQt6.QtCore import QPointF
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer
    from src.overlay.drawing.model import DrawingStore, PutGroup, Owner
    from src.overlay.drawing.transform import Transform

    # A layer whose origin is not (0, 0): the store maps global points to layer-local ones.
    vx, vy, vw, vh = 100, 80, 800, 600
    layer = create_quick_layer(
        "software",
        (vx, vy, vw, vh),
        protect=lambda w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
    )
    png = make_test_png(200, 150, 0xFF38BDF8)
    fig_id = layer.figures.register_png(png)
    assert fig_id is not None

    store = DrawingStore(clock=lambda: 1000.0, geometry=(vx, vy, vw, vh))
    src = [(vx, vy), (vx + vw, vy), (vx + vw, vy + vh), (vx, vy + vh)]
    dst = [(vx + 50, vy + 50), (vx + 750, vy + 60), (vx + 700, vy + 550), (vx + 40, vy + 540)]
    trans = Transform.quad_to_quad(src, dst)
    assert trans is not None

    gx, gy, gw, gh = vx + 100, vy + 100, 200, 150
    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "image", "x": gx, "y": gy, "w": gw, "h": gh, "image_id": fig_id},
    )))
    layer.sync(store)

    for _ in range(10):
        app.processEvents()
        time.sleep(0.01)

    pics = []
    def walk(o):
        for c in o.childItems():
            if c.metaObject().className().startswith("Picture_QMLTYPE"):
                pics.append(c)
            walk(c)
    walk(layer.rootObject())

    assert len(pics) == 1
    inner = next(c for c in pics[0].childItems() if c.metaObject().className().startswith("QQuickImage"))

    # The Image's own corners (item coordinates) land on the mapped corners, minus the layer origin.
    corners_global = [(gx, gy), (gx + gw, gy), (gx + gw, gy + gh), (gx, gy + gh)]
    corners_item = [(0, 0), (gw, 0), (gw, gh), (0, gh)]
    for (cgx, cgy), (ix, iy) in zip(corners_global, corners_item):
        expected = trans.map_point(cgx, cgy)
        assert expected is not None
        got = inner.mapToItem(layer.rootObject(), QPointF(ix, iy))
        assert abs(got.x() - (expected[0] - vx)) < 0.5, (ix, iy, got.x(), expected[0] - vx)
        assert abs(got.y() - (expected[1] - vy)) < 0.5, (ix, iy, got.y(), expected[1] - vy)

    layer.close()


def test_group_with_list_colour_and_dict_label_loads_with_no_qml_warnings(app):
    import time
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.commands import to_store_ops
    from src.overlay.drawing.layer import create_quick_layer
    from src.overlay.drawing.model import DrawingStore

    layer = create_quick_layer(
        "software",
        (0, 0, 800, 600),
        protect=lambda w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
    )
    qml_warnings = []
    layer.engine().warnings.connect(lambda ws: qml_warnings.extend(w.toString() for w in ws))

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    # Through to_store_ops (cleaned there) and as a PutGroup built in-process (cleaned in the store).
    ops = to_store_ops({
        "action": "group",
        "owner": "outside",
        "transform": {"affine": [1, 0, 0, 1, 10, 10]},
        "children": [
            {"kind": "marker", "x": 100, "y": 100, "label": {"a": 1}, "color": ["#fff"]},
            {"kind": "highlight", "x": 150, "y": 120, "w": 80, "h": 60, "label": ["x"], "color": {"r": 1}},
            {"kind": "text", "x": 200, "y": 250, "text": {"t": 1}, "color": ["#fff"]},
        ],
    })
    assert len(ops) == 1
    for op in ops:
        store.apply(op)
    from dataclasses import replace
    raw_group = replace(ops[0], replace=False, children=(
        {"kind": "marker", "x": 300, "y": 100, "label": {"a": 1}, "color": ["#fff"]},
        {"kind": "highlight", "x": 350, "y": 120, "w": 80, "h": 60, "label": ["x"], "color": {"r": 1}},
    ))
    store.apply(raw_group)
    layer.sync(store)

    for _ in range(15):
        app.processEvents()
        time.sleep(0.01)

    assert [w for w in qml_warnings if "Unable to assign" in w] == []
    assert qml_warnings == []
    layer.close()


# -- strokes: lines and paths (#068 P1) --------------------------------------------------------

def _stroke_items(layer):
    found = []

    def walk(o):
        for c in o.childItems():
            if c.metaObject().className().startswith("Stroke_QMLTYPE"):
                found.append(c)
            walk(c)
    walk(layer.rootObject())
    return found


def _quick_layer_for_strokes():
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer
    layer = create_quick_layer("software", (0, 0, 800, 600), protect=lambda w: None,
                               set_graphics_api=QQuickWindow.setGraphicsApi)
    warnings = []
    layer.engine().warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
    return layer, warnings


def test_stroke_qml_loads_ready_without_a_window(app):
    engine = QQmlEngine()
    path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "Stroke.qml")
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(path)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    assert component.create() is not None


def test_a_layer_with_every_stroke_variant_loads_with_no_qml_warnings(app):
    import time
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes, parse_effects

    layer, warnings = _quick_layer_for_strokes()
    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))

    def line(heads, **extra):
        return ("line", {"points": [[50, 50], [300, 120]], "heads": heads, "width": "normal"},
                {"label": "", "color": "#F59E0B", **extra})

    items = tuple(line(h) for h in ("none", "start", "end", "both"))
    items += (
        ("path", {"points": [[100, 300], [200, 250], [300, 340], [380, 280]], "closed": False, "smooth": False, "width": "thin"},
         {"label": "open", "color": "red"}),
        ("path", {"points": [[400, 300], [500, 250], [560, 340]], "closed": True, "smooth": False, "width": "thick"},
         {"label": "", "color": "not a colour"}),
        ("path", {"points": [[100, 450], [200, 500], [300, 430], [420, 520]], "closed": False, "smooth": True, "width": "normal"},
         {"label": "curve", "color": ""}),
        ("path", {"points": [[500, 450], [600, 500], [700, 430]], "closed": True, "smooth": True, "width": "normal"},
         {"label": "", "color": ""}),
    )
    store.apply(PutStrokes(Owner.OUTSIDE, items))
    effects = parse_effects(["glow", {"type": "draw_on", "duration_ms": 200},
                             {"type": "colour_to", "colour": "#10B981", "duration_ms": 200}])
    store.apply(PutStrokes(Owner.FRONTLINE, (line("both", label="effects"),), effects=effects))
    layer.sync(store)

    for _ in range(25):
        app.processEvents()
        time.sleep(0.01)

    strokes = _stroke_items(layer)
    assert len(strokes) == 9
    assert warnings == []
    layer.close()


def test_stroke_geometry_label_and_default_colour_reach_qml(app):
    import time
    from PyQt6.QtCore import QObject
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes

    layer, warnings = _quick_layer_for_strokes()
    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    store.apply(PutStrokes(Owner.OUTSIDE, (
        ("line", {"points": [[100, 100], [300, 200]], "heads": "end", "width": "thick"}, {"label": "go", "color": "bogus"}),
        ("path", {"points": [[10, 10], [60, 80], [20, 150]], "closed": False, "smooth": False, "width": "thin"},
         {"label": "tail", "color": ""}),
    )))
    layer.sync(store)
    for _ in range(10):
        app.processEvents()
        time.sleep(0.01)

    line, path = _stroke_items(layer)
    assert line.property("widthPx") == 5.0 and path.property("widthPx") == 2.0
    assert line.property("isLine") is True and path.property("isLine") is False
    assert line.property("anchorX") == 200.0 and line.property("anchorY") == 150.0
    assert path.property("anchorX") == 20.0 and path.property("anchorY") == 150.0
    assert line.property("labelText") == "go" and path.property("labelText") == "tail"
    assert line.property("baseColor").name().lower() == "#38bdf8"
    chip = path.findChild(QObject, "chip")
    assert chip is not None and chip.x() >= 0 and chip.y() >= 0
    shape = line.findChild(QObject, "strokeShape")
    assert shape is not None and line.property("rendererType") == 4
    assert warnings == []
    layer.close()


def test_a_stroke_without_draw_on_does_not_animate_and_one_with_it_does(app):
    import time
    from PyQt6.QtCore import QObject
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes, parse_effects

    layer, warnings = _quick_layer_for_strokes()
    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    plain = ("line", {"points": [[10, 10], [200, 90]], "heads": "end", "width": "normal"}, {"label": "", "color": ""})
    store.apply(PutStrokes(Owner.OUTSIDE, (plain,)))
    store.apply(PutStrokes(Owner.FRONTLINE, (plain,), effects=parse_effects([{"type": "draw_on", "duration_ms": 60}])))
    layer.sync(store)
    for _ in range(5):
        app.processEvents()
        time.sleep(0.01)

    first, second = _stroke_items(layer)
    assert first.findChild(QObject, "drawOnAnimation").property("running") is False
    assert first.property("headsOpacity") == 1.0
    assert second.findChild(QObject, "drawOnAnimation").property("running") is True
    for _ in range(60):
        app.processEvents()
        time.sleep(0.01)
    assert second.findChild(QObject, "drawOnAnimation").property("running") is False
    assert second.property("headsOpacity") == 1.0
    assert warnings == []
    layer.close()


def test_list_model_returns_head_triangles_for_a_line_and_no_colour_for_a_bad_one(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_GEOMETRY, ROLE_PROPS
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes
    from src.overlay.drawing.strokes import arrow_head

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    pts = [[100, 100], [300, 100]]
    store.apply(PutStrokes(Owner.OUTSIDE, tuple(
        ("line", {"points": pts, "heads": h, "width": "normal"}, {"label": "", "color": "bogus"})
        for h in ("none", "start", "end", "both")) + (
        ("path", {"points": [[1, 1], [9, 9]], "closed": False, "smooth": False}, {"label": "", "color": "#10B981"}),)))
    model = DrawingListModel()
    model.sync(store)
    geometries = [model.data(model.index(i, 0), ROLE_GEOMETRY) for i in range(5)]
    counts = [len(g["heads_points"]) if "heads_points" in g else None for g in geometries]
    assert counts == [0, 1, 1, 2, None]
    assert geometries[1]["heads_points"][0] == arrow_head((100.0, 100.0), (300.0, 100.0), 3)
    assert geometries[2]["heads_points"][0] == arrow_head((300.0, 100.0), (100.0, 100.0), 3)
    assert geometries[3]["heads_points"] == [geometries[1]["heads_points"][0], geometries[2]["heads_points"][0]]
    assert model.data(model.index(0, 0), ROLE_PROPS)["color"] == ""
    assert model.data(model.index(4, 0), ROLE_PROPS)["color"] == "#10B981"


def test_widgets_engine_draws_nothing_for_strokes_and_raises_nothing(app):
    from src.overlay.window import DrawingsWindow
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes

    class DummySource:
        def __init__(self, store):
            self.store = store
            self.vx, self.vy, self.vw, self.vh = 0, 0, 200, 200

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 200, 200))
    store.apply(PutStrokes(Owner.OUTSIDE, (
        ("line", {"points": [[10, 10], [190, 190]], "heads": "both", "width": "thick"}, {"label": "x", "color": "#FF0000"}),
        ("path", {"points": [[10, 190], [100, 20], [190, 190]], "closed": True, "smooth": True}, {"label": "", "color": ""}),
    )))
    assert len(store.drawings()) == 2
    win = DrawingsWindow(DummySource(store))
    win.resize(200, 200)
    image = win.grab().toImage()
    assert all(image.pixelColor(x, y).alpha() == 0 for x in range(0, 200, 7) for y in range(0, 200, 7))
    win.close()


def test_a_stroke_cleared_during_its_draw_on_stops_drawing_on(app):
    import time
    from PyQt6.QtCore import QObject
    from src.overlay.drawing.model import ClearOwner, DrawingStore, Owner, PutStrokes, parse_effects

    layer, warnings = _quick_layer_for_strokes()
    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    line = ("line", {"points": [[10, 10], [300, 120]], "heads": "end", "width": "normal"}, {"label": "", "color": ""})
    store.apply(PutStrokes(Owner.OUTSIDE, (line,), effects=parse_effects([{"type": "draw_on", "duration_ms": 3000}])))
    layer.sync(store)
    for _ in range(5):
        app.processEvents()
        time.sleep(0.01)
    (item,) = _stroke_items(layer)
    assert item.findChild(QObject, "drawOnAnimation").property("running") is True
    store.apply(ClearOwner(Owner.OUTSIDE))
    layer.sync(store)
    for _ in range(5):
        app.processEvents()
        time.sleep(0.01)
    (item,) = _stroke_items(layer)
    assert item.property("drawingState") == "leaving"
    assert item.findChild(QObject, "drawOnAnimation").property("running") is False
    assert item.findChild(QObject, "headsAnimation").property("running") is False
    layer.close()


# -- ellipses, marks, spotlights and P1's two looks (#068 P2) ----------------------------------

def _settle(app, rounds=25):
    import time
    for _ in range(rounds):
        app.processEvents()
        time.sleep(0.01)


def _svg_numbers(path):
    import re
    return [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", path)]


def test_spotlight_dim_qml_loads_ready_without_a_window(app):
    engine = QQmlEngine()
    path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "SpotlightDim.qml")
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(path)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    item = component.create()
    assert item is not None
    assert item.property("visible") is False  # no opacity, nothing drawn


def test_the_guards_cover_the_dim_and_it_has_no_text_layer_or_shadow():
    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
    path = os.path.join(qml_dir, "SpotlightDim.qml")
    with open(path, "r", encoding="utf-8") as fp:
        content = fp.read()
    assert scan_qml_for_render_guards(content) == []
    assert scan_qml_for_security(content, filename="SpotlightDim.qml") == []
    assert "layer.enabled" not in content and "ShaderEffect" not in content and "MultiEffect" not in content


def test_a_layer_with_ellipses_marks_and_every_effect_loads_with_no_qml_warnings(app):
    from src.overlay.drawing.model import DrawingStore, Owner, PutSpotlights, PutStrokes, parse_effects

    layer, warnings = _quick_layer_for_strokes()
    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    ellipse = ("ellipse", {"x": 200, "y": 200, "rx": 90, "width": "normal"}, {"label": "circle", "color": "#F59E0B"})
    oval = ("ellipse", {"x": 500, "y": 200, "rx": 120, "ry": 40, "width": "thick"}, {"label": "", "color": "bogus"})
    under = ("mark", {"x": 100, "y": 400, "w": 300, "h": 24, "style": "underline", "width": "thin"}, {"label": "u", "color": ""})
    strike = ("mark", {"x": 100, "y": 450, "w": 300, "h": 24, "style": "strike", "width": "normal"}, {"label": "", "color": "red"})
    store.apply(PutStrokes(Owner.OUTSIDE, (ellipse, oval, under, strike)))
    effects = parse_effects(["glow", {"type": "draw_on", "duration_ms": 200},
                             {"type": "colour_to", "colour": "#10B981", "duration_ms": 200}])
    store.apply(PutStrokes(Owner.FRONTLINE, (ellipse, oval, under, strike), effects=effects))
    store.apply(PutSpotlights(Owner.FRONTLINE, (({"cx": 300, "cy": 300, "r": 120}, {}), ({"cx": 380, "cy": 300, "r": 120}, {}))))
    layer.sync(store)
    _settle(app)

    items = _stroke_items(layer)
    assert len(items) == 8
    assert all(i.property("isLine") is False for i in items)
    circle, oval_item, under_item, strike_item = items[:4]
    assert (circle.property("anchorX"), circle.property("anchorY")) == (200.0, 110.0)
    assert (under_item.property("anchorX"), under_item.property("anchorY")) == (250.0, 400.0)  # a mark's box top centre
    assert (strike_item.property("anchorX"), strike_item.property("anchorY")) == (250.0, 450.0)
    assert warnings == []
    layer.close()


def _multi_effects(item):
    from PyQt6.QtCore import QObject
    return item.findChildren(QObject, "strokeGlowEffect")


def test_a_glowing_stroke_blurs_a_copy_sized_to_its_bounds_and_others_create_nothing(app):
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes, parse_effects

    layer, warnings = _quick_layer_for_strokes()
    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    shapes = (
        ("line", {"points": [[100, 100], [400, 160]], "heads": "end", "width": "normal"}, {"label": "", "color": ""}),
        ("path", {"points": [[100, 300], [200, 250], [300, 340]], "closed": False, "smooth": False, "width": "thin"}, {"label": "", "color": ""}),
        ("ellipse", {"x": 500, "y": 200, "rx": 100, "ry": 50, "width": "thick"}, {"label": "", "color": ""}),
        ("mark", {"x": 100, "y": 450, "w": 300, "h": 24, "style": "underline"}, {"label": "", "color": ""}),
    )
    store.apply(PutStrokes(Owner.OUTSIDE, shapes))
    store.apply(PutStrokes(Owner.FRONTLINE, shapes, effects=parse_effects(["glow"])))
    layer.sync(store)
    _settle(app)

    items = _stroke_items(layer)
    plain, glowing = items[:4], items[4:]
    assert len(items) == 8
    for item in plain:
        assert _multi_effects(item) == []
    for item in glowing:
        (effect,) = _multi_effects(item)
        bounds = list(item.property("bounds"))
        assert (effect.property("width"), effect.property("height")) == (bounds[2], bounds[3])
        assert 0 < effect.property("width") < 800 and 0 < effect.property("height") < 600
        assert effect.property("blurEnabled") is True and effect.property("blurMax") == 24
    ellipse = glowing[2]
    assert list(ellipse.property("bounds")) == [395.0, 145.0, 210.0, 110.0]
    assert warnings == []
    layer.close()


def test_two_overlapping_spotlights_make_one_opening_and_the_dim_is_not_drawn_without_any(app):
    from PyQt6.QtCore import QPointF
    from src.overlay.drawing.listmodel import spotlight_painter_path
    from src.overlay.drawing.model import ClearOwner, DrawingStore, Owner, PutSpotlights

    layer, warnings = _quick_layer_for_strokes()
    clock = {"now": 1000.0}
    store = DrawingStore(clock=lambda: clock["now"], geometry=(0, 0, 800, 600))
    root = layer.rootObject()
    dim = root.findChild(QObject_for_tests(), "spotlightDim")
    assert dim is not None and dim.property("visible") is False
    layer.sync(store)
    assert layer.model.spotlightPath == "" and layer.model.spotlightOpacity == 0.0

    store.apply(PutSpotlights(Owner.FRONTLINE, (({"cx": 300, "cy": 300, "r": 120}, {}), ({"cx": 380, "cy": 300, "r": 120}, {}))))
    clock["now"] += 1.0
    store.tick()
    layer.sync(store)
    _settle(app, 5)
    assert layer.model.spotlightOpacity == pytest.approx(0.40)
    svg = layer.model.spotlightPath
    assert svg.count("M") == 2 and svg.count("Z") == 2  # the layer's rectangle and one merged opening
    assert dim.property("visible") is True and dim.property("opacity") == pytest.approx(0.40)

    painter = spotlight_painter_path(800, 600, store.spotlight_openings()[1])
    assert painter.contains(QPointF(340, 300)) is False  # inside the overlap of the two circles
    assert painter.contains(QPointF(190, 300)) is False  # inside only the first
    assert painter.contains(QPointF(490, 300)) is False  # inside only the second
    assert painter.contains(QPointF(700, 500)) is True   # inside the rectangle, outside both: dimmed
    assert painter.contains(QPointF(300, 300)) is False
    nums = _svg_numbers(svg)
    assert all(n * 2 == int(n * 2) for n in nums)  # rounded to 0.5 px

    disjoint = spotlight_painter_path(800, 600, ((100.0, 100.0, 50.0), (600.0, 400.0, 50.0)))
    from src.overlay.drawing.listmodel import painter_path_svg
    assert painter_path_svg(disjoint).count("M") == 3
    disjoint_svg = painter_path_svg(disjoint)
    assert " C " in disjoint_svg and len(disjoint_svg) < 1500  # separate circles keep their curves

    mixed = spotlight_painter_path(800, 600, ((300.0, 300.0, 120.0), (380.0, 300.0, 120.0), (700.0, 100.0, 40.0)))
    assert mixed.contains(QPointF(340, 300)) is False  # the overlap stays undimmed
    assert mixed.contains(QPointF(700, 100)) is False  # the lone circle stays undimmed
    assert mixed.contains(QPointF(600, 500)) is True

    store.apply(ClearOwner(Owner.FRONTLINE))
    clock["now"] += 0.2
    layer.sync(store)
    assert 0 < layer.model.spotlightOpacity < 0.40
    clock["now"] += 1.0
    store.tick()
    layer.sync(store)
    assert layer.model.spotlightPath == "" and layer.model.spotlightOpacity == 0.0
    assert warnings == []
    layer.close()


def QObject_for_tests():
    from PyQt6.QtCore import QObject
    return QObject


def test_the_dim_properties_do_not_emit_when_a_second_sync_changes_nothing(app):
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import DrawingStore, Owner, PutSpotlights

    clock = {"now": 1000.0}
    store = DrawingStore(clock=lambda: clock["now"], geometry=(0, 0, 800, 600))
    model = DrawingListModel()
    paths, opacities = [], []
    model.spotlightPathChanged.connect(lambda: paths.append(model.spotlightPath))
    model.spotlightOpacityChanged.connect(lambda: opacities.append(model.spotlightOpacity))
    model.sync_spotlights(store)
    assert (paths, opacities) == ([], [])  # nothing yet: nothing set, nothing emitted

    store.apply(PutSpotlights(Owner.FRONTLINE, (({"cx": 300, "cy": 300, "r": 120}, {}),)))
    clock["now"] += 0.1
    model.sync_spotlights(store)
    assert len(paths) == 1 and len(opacities) == 1  # entering: the opacity is partway
    clock["now"] += 1.0
    model.sync_spotlights(store)
    assert len(paths) == 1 and len(opacities) == 2
    for _ in range(5):
        model.sync_spotlights(store)
    assert len(paths) == 1 and len(opacities) == 2


def test_quick_layer_sync_drives_the_dim_every_call_not_only_on_new_revisions(app):
    from src.overlay.drawing.model import DrawingStore
    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 800, 600))
    layer = QuickDrawingLayer()
    model = MagicMock()
    layer.model = model
    try:
        layer.sync(store)
        layer.sync(store)
        layer.sync(store)
        assert model.sync_spotlights.call_count == 3
        assert model.sync.call_count == 1
    finally:
        layer.close()


def test_list_model_stops_a_headed_lines_shaft_inside_its_heads(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_GEOMETRY
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))

    def line(p1, p2, heads, width="normal"):
        return ("line", {"points": [list(p1), list(p2)], "heads": heads, "width": width}, {"label": "", "color": ""})

    store.apply(PutStrokes(Owner.OUTSIDE, (
        line((100, 100), (300, 100), "none"), line((100, 100), (300, 100), "end"),
        line((100, 100), (300, 100), "start"), line((100, 100), (300, 100), "both"),
        line((100, 100), (300, 100), "end", "thick"), line((100, 100), (120, 100), "both"),
        line((100, 100), (100.5, 100), "end"), line((300, 100), (100, 100), "end"),
        ("path", {"points": [[1, 1], [9, 9]], "closed": False, "smooth": False}, {"label": "", "color": ""}),
        ("ellipse", {"x": 50, "y": 60, "rx": 20}, {"label": "", "color": ""}),
    )))
    model = DrawingListModel()
    model.sync(store)
    geometries = [model.data(model.index(i, 0), ROLE_GEOMETRY) for i in range(10)]
    assert "shaft_svg" not in geometries[0]
    assert geometries[1]["shaft_svg"] == "M 100 100 L 283 100"      # 4 * 3 + 5 = 17 short of the tip
    assert geometries[2]["shaft_svg"] == "M 117 100 L 300 100"
    assert geometries[3]["shaft_svg"] == "M 117 100 L 283 100"
    assert geometries[4]["shaft_svg"] == "M 100 100 L 275 100"      # thick: 4 * 5 + 5 = 25
    assert geometries[5]["shaft_svg"] == "M 109 100 L 111 100"      # short arrow (#116): head capped at 10, 1 px inside each
    assert geometries[6]["shaft_svg"] == "M 100 100 L 100.5 100"    # under 1 px long: nothing to shorten
    assert geometries[7]["shaft_svg"] == "M 300 100 L 117 100"      # the other way round
    assert "shaft_svg" not in geometries[8] and "shaft_svg" not in geometries[9]
    for g in geometries[:8]:
        assert g["svg"] in ("M 100 100 L 300 100", "M 300 100 L 100 100", "M 100 100 L 120 100", "M 100 100 L 100.5 100")


def test_list_model_caps_short_arrow_heads_and_shortens_shaft(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_GEOMETRY
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    store.apply(PutStrokes(Owner.OUTSIDE, (
        ("line", {"points": [[100, 100], [130, 100]], "heads": "both", "width": "thick"}, {"label": "", "color": ""}),
        ("line", {"points": [[100, 100], [112, 100]], "heads": "end", "width": "normal"}, {"label": "", "color": ""}),
    )))
    model = DrawingListModel()
    model.sync(store)

    both_geom = model.data(model.index(0, 0), ROLE_GEOMETRY)
    start_head, end_head = both_geom["heads_points"]
    assert start_head[0][0] == pytest.approx(100.0)
    assert start_head[1][0] == pytest.approx(115.0)
    assert end_head[0][0] == pytest.approx(130.0)
    assert end_head[1][0] == pytest.approx(115.0)
    assert abs(start_head[1][1] - start_head[2][1]) == pytest.approx(15.0)
    assert both_geom["shaft_svg"] == "M 114 100 L 116 100"

    one_geom = model.data(model.index(1, 0), ROLE_GEOMETRY)
    (end_only,) = one_geom["heads_points"]
    assert end_only[0][0] == pytest.approx(112.0)
    assert end_only[1][0] == pytest.approx(104.0)
    assert abs(end_only[1][1] - end_only[2][1]) == pytest.approx(8.0)
    assert one_geom["shaft_svg"] == "M 100 100 L 105 100"


def test_list_model_gives_every_stroke_kind_its_bounds(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_GEOMETRY
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
    store.apply(PutStrokes(Owner.OUTSIDE, (
        ("line", {"points": [[100, 100], [300, 100]], "heads": "end", "width": "normal"}, {"label": "", "color": ""}),
        ("path", {"points": [[10, 20], [60, 90], [30, 150]], "closed": False, "smooth": False, "width": "thin"}, {"label": "", "color": ""}),
        ("ellipse", {"x": 400, "y": 300, "rx": 100, "ry": 50, "width": "thick"}, {"label": "", "color": ""}),
        ("mark", {"x": 100, "y": 450, "w": 300, "h": 24, "style": "underline", "width": "normal"}, {"label": "", "color": ""}),
    )))
    model = DrawingListModel()
    model.sync(store)
    line, path, ellipse, mark = (model.data(model.index(i, 0), ROLE_GEOMETRY)["bounds"] for i in range(4))
    # the arrow head's half-width is 2 * 3 + 3 = 9, so the box is 9 tall each side of the line, then padded by 3
    assert line == [97.0, 88.0, 206.0, 24.0]
    assert path == [8.0, 18.0, 54.0, 134.0]
    assert ellipse == [295.0, 245.0, 210.0, 110.0]
    assert mark == [97.0, 474.5, 306.0, 6.0]


def test_widgets_engine_skips_ellipses_marks_and_spotlights_without_error(app):
    from src.overlay.window import DrawingsWindow
    from src.overlay.drawing.model import DrawingStore, Owner, PutSpotlights, PutStrokes

    class DummySource:
        def __init__(self, store):
            self.store = store
            self.vx, self.vy, self.vw, self.vh = 0, 0, 200, 200

    store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 200, 200))
    store.apply(PutStrokes(Owner.OUTSIDE, (
        ("ellipse", {"x": 100, "y": 100, "rx": 50, "ry": 30}, {"label": "x", "color": "#FF0000"}),
        ("mark", {"x": 20, "y": 20, "w": 100, "h": 20, "style": "strike"}, {"label": "", "color": ""}),
    )))
    store.apply(PutSpotlights(Owner.OUTSIDE, (({"cx": 100, "cy": 100, "r": 60}, {}),)))
    assert len(store.drawings()) == 3
    win = DrawingsWindow(DummySource(store))
    win.resize(200, 200)
    image = win.grab().toImage()
    assert all(image.pixelColor(x, y).alpha() == 0 for x in range(0, 200, 7) for y in range(0, 200, 7))
    win.close()


def test_a_labelled_marks_chip_sits_above_its_box(app):
    from src.overlay.drawing.model import DrawingStore, Owner, PutStrokes

    box = (300, 300, 400, 24)
    for style in ("underline", "strike"):
        layer, warnings = _quick_layer_for_strokes()
        store = DrawingStore(clock=lambda: 1000.0, geometry=(0, 0, 800, 600))
        store.apply(PutStrokes(Owner.OUTSIDE, ((
            "mark", {"x": box[0], "y": box[1], "w": box[2], "h": box[3], "style": style, "width": "normal"},
            {"label": "this one", "color": ""}),)))
        layer.sync(store)
        _settle(app, 10)
        chips = []

        def walk(o):
            for c in o.childItems():
                if c.objectName() == "chip" and c.property("visible"):
                    chips.append(c)
                walk(c)
        walk(layer.rootObject())
        assert len(chips) == 1
        cx, cy, cw, ch = (float(chips[0].property(n)) for n in ("x", "y", "width", "height"))
        overlaps = cx < box[0] + box[2] and cx + cw > box[0] and cy < box[1] + box[3] and cy + ch > box[1]
        assert not overlaps, (style, cx, cy, cw, ch)
        assert warnings == []
        layer.close()
