"""
Unit tests for the Qt Quick drawings layer, engine selection, and listmodel (#081 A2a S1).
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

# -- engine.py tests ---------------------------------------------------------------------------

def test_choose_drawing_engine_accepts_valid_values():
    assert choose_drawing_engine("quick", (0, 0, 1920, 1080)) == "quick"
    assert choose_drawing_engine("QUICK", (0, 0, 1920, 1080)) == "quick"
    assert choose_drawing_engine(" quick ", (0, 0, 1920, 1080)) == "quick"
    assert choose_drawing_engine("software", (0, 0, 1920, 1080)) == "software"
    assert choose_drawing_engine(" SOFTWARE ", (0, 0, 1920, 1080)) == "software"
    assert choose_drawing_engine("widgets", (0, 0, 1920, 1080)) == "widgets"
    assert choose_drawing_engine(" WIDGETS ", (0, 0, 1920, 1080)) == "widgets"


def test_choose_drawing_engine_falls_back_on_unknown_or_empty_values():
    logs = []
    assert choose_drawing_engine("unknown", (0, 0, 1920, 1080), log=logs.append) == "widgets"
    assert len(logs) == 1 and "unknown" in logs[0]

    logs.clear()
    assert choose_drawing_engine("", (0, 0, 1920, 1080), log=logs.append) == "widgets"
    assert len(logs) == 1 and "''" in logs[0]

    logs.clear()
    assert choose_drawing_engine("   ", (0, 0, 1920, 1080), log=logs.append) == "widgets"
    assert len(logs) == 1 and "'   '" in logs[0]

    logs.clear()
    assert choose_drawing_engine(None, (0, 0, 1920, 1080), log=logs.append) == "widgets"
    assert len(logs) == 1 and "None" in logs[0]


def test_choose_drawing_engine_enforces_d3d11_texture_limit():
    logs = []
    # Width edge: 16,384 passes, 16,385 falls back to widgets
    assert choose_drawing_engine("quick", (0, 0, D3D11_MAX_TEXTURE, 1080), log=logs.append) == "quick"
    assert logs == []

    assert choose_drawing_engine("quick", (0, 0, D3D11_MAX_TEXTURE + 1, 1080), log=logs.append) == "widgets"
    assert len(logs) == 1 and str(D3D11_MAX_TEXTURE + 1) in logs[0]

    logs.clear()
    # Height edge: 16,384 passes, 16,385 falls back to widgets
    assert choose_drawing_engine("quick", (0, 0, 1920, D3D11_MAX_TEXTURE), log=logs.append) == "quick"
    assert logs == []

    assert choose_drawing_engine("quick", (0, 0, 1920, D3D11_MAX_TEXTURE + 1), log=logs.append) == "widgets"
    assert len(logs) == 1 and str(D3D11_MAX_TEXTURE + 1) in logs[0]

    logs.clear()
    # Software engine also respects texture limit
    assert choose_drawing_engine("software", (0, 0, D3D11_MAX_TEXTURE + 1, 1080), log=logs.append) == "widgets"
    assert len(logs) == 1 and str(D3D11_MAX_TEXTURE + 1) in logs[0]

    logs.clear()
    # Widgets engine is unaffected by texture limit
    assert choose_drawing_engine("widgets", (0, 0, D3D11_MAX_TEXTURE + 1, D3D11_MAX_TEXTURE + 1), log=logs.append) == "widgets"
    assert logs == []


def test_choose_drawing_engine_swallows_raising_log():
    def raising_log(msg):
        raise OSError("stdout closed")

    assert choose_drawing_engine("unknown", (0, 0, 1920, 1080), log=raising_log) == "widgets"
    assert choose_drawing_engine("quick", (0, 0, D3D11_MAX_TEXTURE + 1, 1080), log=raising_log) == "widgets"


# -- QML load tests (without window) -----------------------------------------------------------

def test_drawing_layer_qml_loads_ready_without_a_window(app):
    from src.overlay.drawing.listmodel import DrawingListModel
    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    model = DrawingListModel()
    root = component.createWithInitialProperties({
        "drawingModel": model,
        "fontFamily": "Segoe UI",
        "viewWidth": 1920.0,
    })
    assert root is not None


@pytest.mark.parametrize("kind_qml", ["Marker.qml", "Highlight.qml", "Caption.qml", "TextNote.qml", "NoteText.qml", "SpotlightDim.qml"])
def test_each_drawing_kind_qml_loads_ready_without_a_window(app, kind_qml):
    engine = QQmlEngine()
    path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", kind_qml)
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(path)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    root = component.create()
    assert root is not None


def test_drawing_layer_repeater_renders_all_kinds(app):
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import DrawingStore, PutItems, AddCaption, Owner

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    store.apply(PutItems(Owner.FRONTLINE, "marker", (({"x": 100, "y": 200}, {"label": "m1", "color": "#10B981"}),)))
    store.apply(PutItems(Owner.FRONTLINE, "highlight", (({"x": 50, "y": 60, "w": 200, "h": 100}, {"label": "hl1", "color": "#38BDF8"}),)))
    store.apply(AddCaption(Owner.ORCHESTRATOR, "caption text", 5.0))

    model = DrawingListModel()
    model.sync(store)

    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    root = component.createWithInitialProperties({
        "drawingModel": model,
        "fontFamily": "Segoe UI",
        "viewWidth": 1920.0,
    })
    assert root is not None
    app.processEvents()

    items = [c.property("item") for c in root.childItems() if c.property("item") is not None]
    assert len(items) == 3, f"expected 3 loaded items, got {len(items)}"

    marker = [item for item in items if item.property("markerX") is not None][0]
    highlight = [item for item in items if item.property("boxW") is not None][0]
    caption = [item for item in items if item.property("captionText") is not None][0]

    assert marker.property("markerX") == 100.0
    assert marker.property("markerY") == 200.0
    assert marker.property("labelText") == "m1"

    assert highlight.property("boxX") == 50.0
    assert highlight.property("boxY") == 60.0
    assert highlight.property("boxW") == 200.0
    assert highlight.property("boxH") == 100.0
    assert highlight.property("labelText") == "hl1"

    assert caption.property("captionText") == "caption text"
    assert caption.property("slot") == 0
    assert caption.property("y") == 24.0


def test_caption_qml_border_color_matches_primary_color(app):
    from PyQt6.QtGui import QColor
    from PyQt6.QtQml import QQmlProperty
    from src.config import VISUAL_CONFIG
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import DrawingStore, AddCaption, Owner

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    store.apply(AddCaption(Owner.ORCHESTRATOR, "caption border test", 5.0))

    model = DrawingListModel()
    model.sync(store)

    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    root = component.createWithInitialProperties({
        "drawingModel": model,
        "fontFamily": "Segoe UI",
        "viewWidth": 1920.0,
        "primaryColor": VISUAL_CONFIG.primary_color,
    })
    assert root is not None
    app.processEvents()

    loaders = [c for c in root.childItems() if c.property("item") is not None]  # the dim is a child too
    caption_item = loaders[0].property("item")
    plate = max(caption_item.childItems(), key=lambda r: QQmlProperty(r, "border.width").read())
    border_color = QColor(QQmlProperty(plate, "border.color").read()).name().lower()
    expected_color = QColor(VISUAL_CONFIG.primary_color).name().lower()
    assert border_color == expected_color





def test_qml_plain_text_guard_and_negative_controls():
    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
    all_qml = []
    for root, _, files in os.walk(qml_dir):
        for f in files:
            if f.endswith(".qml"):
                all_qml.append(os.path.join(root, f))
    assert len(all_qml) >= 11, f"expected at least 11 QML files, found {all_qml}"

    for path in all_qml:
        with open(path, "r", encoding="utf-8") as fp:
            content = fp.read()
        errs = scan_qml_for_security(content, filename=os.path.basename(path))
        assert errs == [], f"{os.path.relpath(path, qml_dir)} failed security scan: {errs}"

    # Negative control 1: Text without textFormat: Text.PlainText
    nc1_errs = scan_qml_for_security("Item { Text { text: 'bad' } }")
    assert any("Text block missing textFormat" in e for e in nc1_errs), f"negative control 1 did not catch missing plain text: {nc1_errs}"

    # Negative control 2: RichText token
    nc2_errs = scan_qml_for_security("Item { textFormat: Text.RichText }")
    assert any("RichText" in e for e in nc2_errs), f"negative control 2 did not catch RichText: {nc2_errs}"

    # Negative control 3: XMLHttpRequest token
    nc3_errs = scan_qml_for_security("Item { function fetch() { var xhr = new XMLHttpRequest(); } }")
    assert any("XMLHttpRequest" in e for e in nc3_errs)

    # Negative control 4: Image outside NoteText.qml
    nc4_errs = scan_qml_for_security("Item { Image { source: modelData.url; asynchronous: false } }", filename="Highlight.qml")
    assert any("Image" in e for e in nc4_errs)

    # Negative control 5: Image in NoteText.qml without asynchronous: false
    nc5_errs = scan_qml_for_security("Item { Image { source: modelData.url; asynchronous: true } }", filename="NoteText.qml")
    assert any("asynchronous: false" in e for e in nc5_errs)

    # Negative control 6: Image in NoteText.qml with literal URL
    nc6_errs = scan_qml_for_security('Item { Image { source: "image://math/abc"; asynchronous: false } }', filename="NoteText.qml")
    assert any("Forbidden literal URL" in e or "not bound to modelData.url" in e for e in nc6_errs)

    # Negative control 7: BorderImage rejected outside and inside NoteText.qml
    nc7_errs = scan_qml_for_security('Item { BorderImage { source: "x" } }', filename="Highlight.qml")
    assert any("BorderImage" in e for e in nc7_errs)
    nc7b_errs = scan_qml_for_security('Item { BorderImage { source: "x" } }', filename="NoteText.qml")
    assert any("BorderImage" in e for e in nc7b_errs)

    # Negative control 8: AnimatedImage rejected outside and inside NoteText.qml
    nc8_errs = scan_qml_for_security('Item { AnimatedImage { source: modelData.url } }', filename="Highlight.qml")
    assert any("AnimatedImage" in e for e in nc8_errs)
    nc8b_errs = scan_qml_for_security('Item { AnimatedImage { source: modelData.url } }', filename="NoteText.qml")
    assert any("AnimatedImage" in e for e in nc8b_errs)

    # Negative control 9: Image in Picture.qml without asynchronous: false
    nc9_errs = scan_qml_for_security("Item { Image { source: model.imageUrl; asynchronous: true } }", filename="Picture.qml")
    assert any("asynchronous: false" in e for e in nc9_errs)

    # Negative control 10: Image in Picture.qml with literal URL
    nc10_errs = scan_qml_for_security('Item { Image { source: "image://figure/fig-123"; asynchronous: false } }', filename="Picture.qml")
    assert any("Forbidden literal URL" in e or "not bound to imageUrl" in e for e in nc10_errs)

    # Negative control 11: Image in Picture.qml with source not bound to imageUrl
    nc11_errs = scan_qml_for_security('Item { Image { source: otherProp; asynchronous: false } }', filename="Picture.qml")
    assert any("not bound to imageUrl" in e for e in nc11_errs)




def test_qml_no_layer_samples_and_no_multieffect_shadow_guard():
    qml_dir = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
    all_qml = []
    for root, _, files in os.walk(qml_dir):
        for f in files:
            if f.endswith(".qml"):
                all_qml.append(os.path.join(root, f))
    assert len(all_qml) >= 11

    for path in all_qml:
        with open(path, "r", encoding="utf-8") as fp:
            content = fp.read()
        errs = scan_qml_for_render_guards(content)
        assert errs == [], f"{os.path.relpath(path, qml_dir)} failed render guards: {errs}"

    # Negative controls
    assert scan_qml_for_render_guards("Item { layer.samples: 4 }") != []
    assert scan_qml_for_render_guards("MultiEffect { shadowEnabled: true }") != []



def test_opaque_square_qml_loads_ready_without_a_window(app):
    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(OPAQUE_SQUARE_QML)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    root = component.create()
    assert root is not None
    assert root.property("squareX") == 100
    assert root.property("squareY") == 100


def test_broken_qml_gives_error_status(app):
    engine = QQmlEngine()
    component = QQmlComponent(engine)
    component.setData(b"this is broken qml syntax", engine.baseUrl())
    assert component.status() == QQmlComponent.Status.Error


# -- create_quick_layer & QuickDrawingLayer tests ----------------------------------------------

def test_create_quick_layer_calls_set_graphics_api_software_before_view_construction(app, monkeypatch):
    call_order = []
    fake_set_graphics_api = lambda api: call_order.append(("set_graphics_api", api))

    real_init = QuickDrawingLayer.__init__
    def recording_init(self, *args, **kwargs):
        call_order.append(("QuickDrawingLayer.__init__",))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(QuickDrawingLayer, "__init__", recording_init)

    layer = create_quick_layer(
        "software",
        (0, 0, 800, 600),
        protect=lambda w: None,
        set_graphics_api=fake_set_graphics_api,
    )
    try:
        assert call_order == [
            ("set_graphics_api", QSGRendererInterface.GraphicsApi.Software),
            ("QuickDrawingLayer.__init__",),
        ]
    finally:
        layer.close()


def test_create_quick_layer_does_not_call_set_graphics_api_for_quick(app):
    called = []
    fake_set_graphics_api = lambda api: called.append(api)

    layer = create_quick_layer(
        "quick",
        (0, 0, 800, 600),
        protect=lambda w: None,
        set_graphics_api=fake_set_graphics_api,
    )
    try:
        assert called == []
    finally:
        layer.close()


def test_create_quick_layer_configures_view(app):
    layer = create_quick_layer(
        "quick",
        (10, 20, 800, 600),
        protect=lambda w: None,
        set_graphics_api=lambda api: None,
    )
    try:
        assert layer.format().alphaBufferSize() == 8
        assert layer.format().samples() == 0
        assert layer.color().alpha() == 0  # transparent
        assert is_click_through(layer)
        assert layer.resizeMode() == QQuickView.ResizeMode.SizeRootObjectToView
        g = layer.geometry()
        assert (g.x(), g.y(), g.width(), g.height()) == (10, 20, 800, 600)
    finally:
        layer.close()


def test_create_quick_layer_with_missing_or_broken_source_raises_quick_layer_error(app, tmp_path):
    with pytest.raises(QuickLayerError) as exc_missing:
        create_quick_layer(
            "quick",
            (0, 0, 100, 100),
            protect=lambda w: None,
            set_graphics_api=lambda api: None,
            source=str(tmp_path / "missing_file.qml"),
        )
    assert "Failed to load QML" in str(exc_missing.value)

    broken_file = tmp_path / "broken.qml"
    broken_file.write_text("invalid qml syntax :::")
    with pytest.raises(QuickLayerError) as exc_broken:
        create_quick_layer(
            "quick",
            (0, 0, 100, 100),
            protect=lambda w: None,
            set_graphics_api=lambda api: None,
            source=str(broken_file),
        )
    assert "Failed to load QML" in str(exc_broken.value)


def test_quick_drawing_layer_sync_drives_model(app):
    from src.overlay.drawing.model import DrawingStore, PutItems, Owner
    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    layer = QuickDrawingLayer()
    model = MagicMock()
    layer.model = model
    try:
        # Before any drawings, revision is 0
        layer.sync(store)
        assert model.sync.call_count == 1
        model.sync.reset_mock()

        # Calling sync again without revision change does not call model.sync
        layer.sync(store)
        assert model.sync.call_count == 0

        # force_full=True drives model.sync even if revision unchanged
        layer.sync(store, force_full=True)
        assert model.sync.call_count == 1
        model.sync.reset_mock()

        # Store revision bump drives model.sync
        store.apply(PutItems(Owner.ORCHESTRATOR, "marker", (({"x": 100, "y": 200}, {"label": "m1"}),)))
        layer.sync(store)
        assert model.sync.call_count == 1
    finally:
        layer.close()


def test_quick_drawing_layer_scenegraph_error_emits_failed_signal(app):
    layer = QuickDrawingLayer()
    failed_messages = []
    layer.failed.connect(failed_messages.append)
    try:
        layer._on_scene_graph_error(None, "d3d device removed")
        assert failed_messages == ["d3d device removed"]
    finally:
        layer.close()


def test_quick_drawing_layer_show_event_calls_protect_and_does_not_raise_on_error(app):
    protected = []
    def failing_protect(w):
        protected.append(w)
        raise RuntimeError("simulated win32 error")

    logs = []
    layer = QuickDrawingLayer(protect=failing_protect, log=logs.append)
    try:
        layer.showEvent(QShowEvent())
        assert protected == [layer]
        assert len(logs) == 1 and "simulated win32 error" in logs[0]
    finally:
        layer.close()


# -- OverlayWindow integration tests (fake factory, decision 8) --------------------------------

class RecordingStack(WindowStack):
    def __init__(self):
        self.plans = []
        self.restacks = 0
        super().__init__(lambda plan: self.plans.append(plan))

    def restack(self):
        self.restacks += 1
        return super().restack()


class FakeQuickLayer(QWindow):
    failed = pyqtSignal(str)

    def __init__(self, win_id: int = 99999):
        super().__init__()
        self._win_id = win_id
        self._visible = False
        self._delete_later_called = False
        self._closed = False
        self.sync_calls = []

    def setVisible(self, visible: bool):
        self._visible = bool(visible)

    def isVisible(self) -> bool:
        return self._visible

    def deleteLater(self):
        self._delete_later_called = True
        super().deleteLater()

    def close(self):
        self._closed = True
        self._visible = False
        return True

    def sync(self, *args, **kwargs):
        self.sync_calls.append((args, kwargs))


def make_overlay(drawing_engine="quick", factory=None, monkeypatch=None):
    stack = RecordingStack()
    if monkeypatch:
        monkeypatch.setattr("src.overlay.window.protect_layer_handle", lambda w: None)
        monkeypatch.setattr("src.overlay.window.apply_stacking", lambda plan: None)
        monkeypatch.setattr("src.overlay.window.reassert_topmost", lambda *a, **k: None)
    overlay = OverlayWindow(
        queue.Queue(),
        stack=stack,
        drawing_engine=drawing_engine,
        quick_layer_factory=factory,
    )
    overlay.timer.stop()
    widgets = overlay.drawings
    widgets._vis_state = False
    def widgets_set_visible(v):
        widgets._vis_state = bool(v)
    widgets.setVisible = widgets_set_visible
    widgets.isVisible = lambda: widgets._vis_state
    return overlay, stack


def test_quick_layer_scenegraph_error_signal_triggers_overlay_fallback(app, monkeypatch):
    """Pins that QuickDrawingLayer connects sceneGraphError in __init__ (F3)."""
    monkeypatch.setattr("src.overlay.window.protect_layer_handle", lambda w: None)
    monkeypatch.setattr("src.overlay.window.apply_stacking", lambda plan: None)
    monkeypatch.setattr("src.overlay.window.reassert_topmost", lambda *a, **k: None)

    layer = QuickDrawingLayer(protect=lambda w: None, log=lambda s: None)
    layer.setVisible = lambda v: None  # never show a native window

    stack = RecordingStack()
    overlay = OverlayWindow(
        queue.Queue(),
        stack=stack,
        drawing_engine="quick",
        quick_layer_factory=lambda e, g, protect: layer,
    )
    overlay.timer.stop()
    try:
        overlay._mirror_layers(True)
        assert overlay.drawings is layer

        layer.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "context lost")
        for _ in range(5):
            app.processEvents()

        assert isinstance(overlay.drawings, DrawingsWindow)
        assert overlay.drawing_engine == "widgets"
    finally:
        overlay.close()


def test_overlay_window_creates_quick_layer_on_first_show_and_not_before(app, monkeypatch):
    fake = FakeQuickLayer()
    calls = []
    factory = lambda engine, geom, protect: calls.append((engine, geom, protect)) or fake

    overlay, stack = make_overlay("quick", factory, monkeypatch)
    try:
        # Before show: factory not called, drawings is the default widgets DrawingsWindow
        assert len(calls) == 0
        assert isinstance(overlay.drawings, DrawingsWindow)
        assert overlay._widgets_drawings is None

        # First show: factory called once, drawings replaced with fake, widgets hidden
        overlay._mirror_layers(True)
        assert len(calls) == 1
        assert overlay.drawings is fake
        assert overlay._widgets_drawings is not None
        assert not overlay._widgets_drawings.isVisible()

        # Subsequent show cycles do not recreate the layer
        overlay._mirror_layers(False)
        overlay._mirror_layers(True)
        assert len(calls) == 1
    finally:
        overlay.close()


def test_overlay_window_restacks_on_quick_layer_creation(app, monkeypatch):
    fake = FakeQuickLayer()
    overlay, stack = make_overlay("quick", lambda *a, **k: fake, monkeypatch)
    restack_calls = []
    monkeypatch.setattr(overlay.stack, "restack", lambda: restack_calls.append(True))
    try:
        overlay._mirror_layers(True)
        assert len(restack_calls) > 0
        (drawings_id, is_vis) = overlay.stack._sources["drawings"]()
        assert drawings_id == int(fake.winId())
    finally:
        overlay.close()


def test_overlay_window_factory_exception_falls_back_to_widgets_safely(app, capsys, monkeypatch):
    def failing_factory(*a, **k):
        raise RuntimeError("GPU creation failed")

    overlay, stack = make_overlay("quick", failing_factory, monkeypatch)
    try:
        overlay._mirror_layers(True)  # Must not raise
        assert isinstance(overlay.drawings, DrawingsWindow)
        assert overlay.drawing_engine == "widgets"
        captured = capsys.readouterr()
        assert "GPU creation failed" in captured.out
    finally:
        overlay.close()


def test_overlay_window_runtime_failure_falls_back_to_widgets(app, monkeypatch):
    fake = FakeQuickLayer()
    overlay, stack = make_overlay("quick", lambda *a, **k: fake, monkeypatch)
    restack_calls = []
    monkeypatch.setattr(overlay.stack, "restack", lambda: restack_calls.append(True))
    try:
        overlay._mirror_layers(True)
        assert overlay.drawings is fake
        assert fake.isVisible()

        restack_calls.clear()
        fake.failed.emit("DXGI swapchain error")
        QApplication.processEvents()

        assert isinstance(overlay.drawings, DrawingsWindow)
        assert overlay.drawing_engine == "widgets"
        assert not fake.isVisible()
        assert fake._delete_later_called is True
        assert len(restack_calls) > 0
        assert overlay.drawings.isVisible() == overlay.isVisible()
    finally:
        overlay.close()


def test_overlay_window_runtime_failure_shows_widgets_if_overlay_is_visible(app, monkeypatch):
    fake = FakeQuickLayer()
    overlay, stack = make_overlay("quick", lambda *a, **k: fake, monkeypatch)
    monkeypatch.setattr(overlay, "isVisible", lambda: True)
    try:
        overlay._mirror_layers(True)
        fake.failed.emit("crash")
        QApplication.processEvents()
        assert overlay.drawings.isVisible() is True
    finally:
        overlay.close()


def test_overlay_window_second_failed_signal_does_nothing(app, monkeypatch):
    fake = FakeQuickLayer()
    overlay, stack = make_overlay("quick", lambda *a, **k: fake, monkeypatch)
    try:
        overlay._mirror_layers(True)
        fake.failed.emit("first failure")
        QApplication.processEvents()
        assert overlay.drawing_engine == "widgets"
        first_drawings = overlay.drawings

        # Second failure should do nothing
        fake.failed.emit("second failure")
        QApplication.processEvents()
        assert overlay.drawings is first_drawings
    finally:
        overlay.close()


def test_overlay_window_close_event_after_fallback_does_not_touch_deleted_fake(app, monkeypatch):
    fake = FakeQuickLayer()
    overlay, stack = make_overlay("quick", lambda *a, **k: fake, monkeypatch)
    try:
        overlay._mirror_layers(True)
        fake.failed.emit("device lost")
        QApplication.processEvents()
        assert fake._delete_later_called is True
        fake._closed = False

        overlay.closeEvent(QCloseEvent())
        assert fake._closed is False  # Fake layer close() was not called
    finally:
        overlay.close()


def test_overlay_window_widgets_engine_never_calls_factory(app, monkeypatch):
    factory_called = []
    overlay, stack = make_overlay(
        "widgets",
        lambda *a, **k: factory_called.append(True),
        monkeypatch,
    )
    try:
        overlay._mirror_layers(True)
        assert factory_called == []
        assert isinstance(overlay.drawings, DrawingsWindow)
    finally:
        overlay.close()


# -- DrawingListModel and configuration tests --------------------------------------------------

def test_drawing_list_model_roles_and_data(app):
    from src.overlay.drawing.listmodel import (
        DrawingListModel,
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
    )
    from src.overlay.drawing.model import DrawingStore, PutItems, AddCaption, Owner

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    store.apply(PutItems(Owner.FRONTLINE, "marker", (({"x": 100, "y": 200}, {"label": "m1", "color": "#10B981"}),)))
    store.apply(AddCaption(Owner.ORCHESTRATOR, "test caption", 5.0))

    model = DrawingListModel()
    roles = model.roleNames()
    assert roles[ROLE_DRAWING_ID] == b"drawingId"
    assert roles[ROLE_KIND] == b"kind"
    assert roles[ROLE_OWNER] == b"owner"
    assert roles[ROLE_GEOMETRY] == b"geometry"
    assert roles[ROLE_PROPS] == b"props"
    assert roles[ROLE_Z] == b"z"
    assert roles[ROLE_DRAWING_STATE] == b"drawingState"
    assert roles[ROLE_SLOT] == b"slot"
    assert roles[ROLE_EFFECTS] == b"effects"
    assert roles[ROLE_ANIMATE] == b"animate"

    model.sync(store)
    assert model.rowCount() == 2

    # Row 0: marker (in paint order: markers/highlights before captions)
    idx0 = model.index(0, 0)
    assert model.data(idx0, ROLE_KIND) == "marker"
    assert model.data(idx0, ROLE_OWNER) == "frontline"
    assert model.data(idx0, ROLE_GEOMETRY) == {"x": 100.0, "y": 200.0}
    assert model.data(idx0, ROLE_PROPS) == {"label": "m1", "color": "#10B981"}
    assert model.data(idx0, ROLE_SLOT) == -1
    assert model.data(idx0, ROLE_DRAWING_STATE) == "entering"
    assert model.data(idx0, ROLE_EFFECTS) == [{"type": "fade", "in_ms": 200, "out_ms": 400}]
    assert model.data(idx0, ROLE_ANIMATE) is False

    # Row 1: caption
    idx1 = model.index(1, 0)
    assert model.data(idx1, ROLE_KIND) == "caption"
    assert model.data(idx1, ROLE_OWNER) == "orchestrator"
    assert model.data(idx1, ROLE_PROPS) == {"text": "test caption"}
    assert model.data(idx1, ROLE_SLOT) == 0
    assert model.data(idx1, ROLE_EFFECTS) == [{"type": "fade", "in_ms": 200, "out_ms": 400}]
    assert model.data(idx1, ROLE_ANIMATE) is False


def test_drawing_list_model_data_changed_covers_effects_and_animate(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_EFFECTS, ROLE_ANIMATE
    from src.overlay.drawing.model import DrawingStore, PutItems, Owner, parse_effects

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    # Pulse effect
    pulse_eff = parse_effects(["pulse"])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 10, "y": 10}, {}),), effects=pulse_eff))

    model = DrawingListModel()
    model.sync(store)
    assert model.data(model.index(0, 0), ROLE_ANIMATE) is True

    data_changed = []
    model.dataChanged.connect(lambda top, bottom, roles: data_changed.append(roles))

    # Add 8 more pulsing markers so the first marker's animate becomes False (animating cap = 8)
    for i in range(8):
        store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": i, "y": i}, {}),), replace=False, effects=pulse_eff))

    model.sync(store)
    # The first row had its animate flipped to False; dataChanged must cover ROLE_ANIMATE and ROLE_EFFECTS
    assert any(ROLE_ANIMATE in roles and ROLE_EFFECTS in roles for roles in data_changed)
    assert model.data(model.index(0, 0), ROLE_ANIMATE) is False


@pytest.mark.parametrize("effect_qml", [
    "Fade.qml",
    "Pulse.qml",
    "Glow.qml",
    "DrawOn.qml",
    "ColourTo.qml",
])
def test_each_effect_qml_loads_ready_without_a_window(app, effect_qml):
    engine = QQmlEngine()
    path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "effects", effect_qml)
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(path)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    obj = component.create()
    assert obj is not None


def test_pulse_qml_animation_properties_without_a_window(app):
    from PyQt6.QtCore import QObject
    engine = QQmlEngine()
    path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "effects", "Pulse.qml")
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(path)))
    assert component.status() == QQmlComponent.Status.Ready
    obj = component.create()
    anim = obj.findChild(QObject, "pulseAnim")
    assert anim is not None
    assert anim.property("alwaysRunToEnd") is True
    assert anim.property("loops") == -1  # Animation.Infinite


def test_draw_on_qml_shape_renderer_type_without_a_window(app):
    engine = QQmlEngine()
    path = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "effects", "DrawOn.qml")
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(path)))
    assert component.status() == QQmlComponent.Status.Ready
    obj = component.create()
    assert obj is not None
    assert obj.property("usesCurveRenderer") is True


def test_drawing_layer_repeater_renders_all_kinds_with_all_effects(app):
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import DrawingStore, PutItems, AddCaption, Owner, parse_effects

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    all_effs = parse_effects([
        "pulse",
        {"type": "glow", "radius": 15},
        {"type": "draw_on", "duration_ms": 300},
        {"type": "colour_to", "colour": "#ff00ff"},
    ])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 100, "y": 200}, {"label": "m1"}),), effects=all_effs))
    store.apply(PutItems(Owner.OUTSIDE, "highlight", (({"x": 50, "y": 60, "w": 200, "h": 100}, {"label": "hl1"}),), effects=all_effs))
    store.apply(AddCaption(Owner.OUTSIDE, "caption with colour", 5.0, effects=all_effs))

    model = DrawingListModel()
    model.sync(store)

    engine = QQmlEngine()
    warnings = []
    engine.warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    root = component.createWithInitialProperties({"drawingModel": model})
    assert root is not None
    app.processEvents()

    # R6: assert number of delegates equals model rows and no QML warning logged
    delegates = [ch for ch in root.childItems() if ch.property("item") is not None]
    assert len(delegates) == model.rowCount() == 3
    assert warnings == []


def test_pulse_scales_about_marker_point_and_highlight_centre_within_half_pixel(app):
    """#081 A3 fix (R2): pulse scales about marker point and box centre within 0.5px."""
    from PyQt6.QtCore import QPointF
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import DrawingStore, PutItems, Owner, parse_effects

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    eff = parse_effects([{"type": "pulse", "amount": 0.2}])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 1000, "y": 500}, {"label": "m"}),), effects=eff))
    store.apply(PutItems(Owner.OUTSIDE, "highlight", (({"x": 800, "y": 400, "w": 200, "h": 100}, {"label": "h"}),), effects=eff))

    model = DrawingListModel()
    model.sync(store)

    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    root = component.createWithInitialProperties({"drawingModel": model, "viewWidth": 1920.0})
    app.processEvents()

    items = [ch.property("item") for ch in root.childItems() if ch.property("item") is not None]
    assert len(items) == 2
    mk = [it for it in items if it.property("markerX") is not None][0]
    hl = [it for it in items if it.property("boxX") is not None][0]

    # Test at scale = 1.0 and scale = 1.2 (1 + amount)
    for scale in (1.0, 1.2):
        mk.setScale(scale)
        pt_m = mk.mapToItem(root, QPointF(1000.0, 500.0))
        assert abs(pt_m.x() - 1000.0) <= 0.5
        assert abs(pt_m.y() - 500.0) <= 0.5
        from_m = mk.mapFromItem(root, QPointF(1000.0, 500.0))
        assert abs(from_m.x() - 1000.0) <= 0.5
        assert abs(from_m.y() - 500.0) <= 0.5

        hl.setScale(scale)
        pt_h = hl.mapToItem(root, QPointF(900.0, 450.0))
        assert abs(pt_h.x() - 900.0) <= 0.5
        assert abs(pt_h.y() - 450.0) <= 0.5
        from_h = hl.mapFromItem(root, QPointF(900.0, 450.0))
        assert abs(from_h.x() - 900.0) <= 0.5
        assert abs(from_h.y() - 450.0) <= 0.5


def test_plain_marker_and_highlight_have_no_optional_effects_and_requested_exist(app):
    """#081 A3 fix (R3): plain drawings have no optional effects; requested effects exist."""
    from PyQt6.QtCore import QObject
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import DrawingStore, PutItems, Owner, parse_effects

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    # Plain marker and plain highlight (fade only)
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 100, "y": 100}, {"label": ""}),)))
    store.apply(PutItems(Owner.OUTSIDE, "highlight", (({"x": 100, "y": 100, "w": 200, "h": 100}, {"label": ""}),)))

    model = DrawingListModel()
    model.sync(store)

    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    root = component.createWithInitialProperties({"drawingModel": model, "viewWidth": 1920.0})
    app.processEvents()

    items = [ch.property("item") for ch in root.childItems() if ch.property("item") is not None]
    assert len(items) == 2
    for it in items:
        # Look up by objectName: no Glow, DrawOn, ColourTo or Pulse item
        assert it.findChild(QObject, "glowEffect") is None
        assert it.findChild(QObject, "pulseEffect") is None
        assert it.findChild(QObject, "pulseAnim") is None
        assert it.findChild(QObject, "drawOnEffect") is None
        assert it.findChild(QObject, "drawOnShape") is None
        assert it.findChild(QObject, "colourToEffect") is None

    # Wait for fade-in (120ms default) to end (allow up to 1.0s under load/cleanup)
    import time
    end = time.time() + 1.0
    while time.time() < end:
        app.processEvents()
        if not any(
            o.property("running")
            for it in items
            for o in it.findChildren(QObject)
            if "Animation" in o.metaObject().className()
        ):
            break
        time.sleep(0.01)

    # Verify no running animation once fade-in ends
    for it in items:
        for o in it.findChildren(QObject):
            if "Animation" in o.metaObject().className():
                assert not o.property("running"), f"{o.objectName()} still running"

    # Now verify with each effect requested, its item exists
    store_eff = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    all_eff = parse_effects(["pulse", "glow", "draw_on", {"type": "colour_to", "colour": "#ff00ff"}])
    store_eff.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 100, "y": 100}, {}),), effects=all_eff))
    store_eff.apply(PutItems(Owner.OUTSIDE, "highlight", (({"x": 100, "y": 100, "w": 200, "h": 100}, {}),), effects=all_eff))

    model_eff = DrawingListModel()
    model_eff.sync(store_eff)

    engine_eff = QQmlEngine()
    component_eff = QQmlComponent(engine_eff, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    root_eff = component_eff.createWithInitialProperties({"drawingModel": model_eff, "viewWidth": 1920.0})
    app.processEvents()

    items_eff = [ch.property("item") for ch in root_eff.childItems() if ch.property("item") is not None]
    assert len(items_eff) == 2
    for it in items_eff:
        assert it.findChild(QObject, "glowEffect") is not None
        assert it.findChild(QObject, "pulseEffect") is not None
        assert it.findChild(QObject, "drawOnShape") is not None
        assert it.findChild(QObject, "colourToEffect") is not None


def test_drawing_list_model_effects_role_validates_colours(app):
    """#081 A3 fix (R4): DrawingListModel effects role validates colours."""
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_EFFECTS
    from src.overlay.drawing.model import DrawingStore, PutItems, Owner, parse_effects

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    # 1. Invalid glow colour -> replaced by drawing's own colour (#38BDF8)
    # 2. Invalid colour_to colour -> omitted from role
    eff_bad = parse_effects([
        {"type": "glow", "colour": "notacolour"},
        {"type": "colour_to", "colour": "#zz"},
    ])
    store.apply(PutItems(Owner.OUTSIDE, "highlight", (({"x": 10, "y": 10, "w": 50, "h": 50}, {"color": "#38BDF8"}),), effects=eff_bad))

    # 3. Valid colours -> pass unchanged (name, #rgb, #rrggbb, #aarrggbb)
    eff_good = parse_effects([
        {"type": "glow", "colour": "#f00"},
        {"type": "colour_to", "colour": "#80ff00ff"},
    ])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 20, "y": 20}, {"color": "#10B981"}),), effects=eff_good))

    model = DrawingListModel()
    model.sync(store)

    # Check row 0 (highlight with bad colours)
    hl_effs = model.data(model.index(0, 0), ROLE_EFFECTS)
    glow_eff = [e for e in hl_effs if e["type"] == "glow"]
    assert len(glow_eff) == 1
    assert "colour" not in glow_eff[0]  # invalid glow colour dropped from role
    colour_to_eff = [e for e in hl_effs if e["type"] == "colour_to"]
    assert colour_to_eff == []  # invalid colour_to omitted

    # Check row 1 (marker with valid colours)
    mk_effs = model.data(model.index(1, 0), ROLE_EFFECTS)
    glow_good = [e for e in mk_effs if e["type"] == "glow"][0]
    assert glow_good["colour"] == "#f00"
    col_good = [e for e in mk_effs if e["type"] == "colour_to"][0]
    assert col_good["colour"] == "#80ff00ff"

    # 4. Glow without given colour -> no colour key in ROLE_EFFECTS
    eff_no_col = parse_effects([{"type": "glow", "radius": 12}])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 30, "y": 30}, {}),), replace=False, effects=eff_no_col))
    model.sync(store)
    mk_no_col_effs = model.data(model.index(2, 0), ROLE_EFFECTS)
    glow_no_col = [e for e in mk_no_col_effs if e["type"] == "glow"][0]
    assert "colour" not in glow_no_col


def test_marker_glow_geometry_centering_and_ring_wholly_inside(app):
    """#081 A3 fix (R5): marker glow item and ring copy are centred on marker point and ring is wholly inside."""
    from PyQt6.QtCore import QObject
    engine = QQmlEngine()
    glow_qml = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "effects", "Glow.qml")
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(glow_qml)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]

    marker_x, marker_y = 500.0, 300.0

    for radius in (2, 3, 12, 40):
        glow = component.create()
        glow.setProperty("drawingKind", "marker")
        glow.setProperty("markerX", marker_x)
        glow.setProperty("markerY", marker_y)
        glow.setProperty("glowRadius", float(radius))
        glow.setProperty("effectData", {"radius": radius, "colour": "#10B981"})
        app.processEvents()

        expected_size = 26.0 + 4.0 * radius
        assert abs(glow.width() - expected_size) < 1e-4
        assert abs(glow.height() - expected_size) < 1e-4

        # Center of glow item is on marker point
        glow_center_x = glow.x() + glow.width() / 2.0
        glow_center_y = glow.y() + glow.height() / 2.0
        assert abs(glow_center_x - marker_x) < 1e-4
        assert abs(glow_center_y - marker_y) < 1e-4

        # Ring copy inside outlineSource
        ring = glow.findChild(QObject, "markerRingCopy")
        assert ring is not None
        assert abs(ring.width() - 26.0) < 1e-4
        assert abs(ring.height() - 26.0) < 1e-4

        # Ring copy lies wholly inside the glow item (margin >= 0 on all sides)
        left = ring.x()
        top = ring.y()
        right = left + ring.width()
        bottom = top + ring.height()

        assert left >= 0.0 and top >= 0.0
        assert right <= glow.width() and bottom <= glow.height()
        # Ring copy margin is 2 * radius
        assert abs(left - (2.0 * radius)) < 1e-4
        assert abs(glow.width() - right - (2.0 * radius)) < 1e-4

        # Ring copy in overlay space is centred on marker point
        ring_center_x = glow.x() + ring.x() + ring.width() / 2.0
        ring_center_y = glow.y() + ring.y() + ring.height() / 2.0
        assert abs(ring_center_x - marker_x) < 1e-4
        assert abs(ring_center_y - marker_y) < 1e-4


def test_drawing_list_model_diffs_and_never_resets(app):
    from src.overlay.drawing.listmodel import DrawingListModel, ROLE_SLOT
    from src.overlay.drawing.model import DrawingStore, PutItems, AddCaption, Owner

    current_time = [100.0]
    store = DrawingStore(clock=lambda: current_time[0], geometry=(0, 0, 1920, 1080))
    model = DrawingListModel()

    # Spies on reset signals
    reset_about_calls = []
    reset_calls = []
    model.modelAboutToBeReset.connect(lambda: reset_about_calls.append(True))
    model.modelReset.connect(lambda: reset_calls.append(True))

    rows_inserted = []
    rows_removed = []
    data_changed = []
    model.rowsInserted.connect(lambda parent, first, last: rows_inserted.append((first, last)))
    model.rowsRemoved.connect(lambda parent, first, last: rows_removed.append((first, last)))
    model.dataChanged.connect(lambda top_left, bottom_right, roles: data_changed.append((top_left.row(), bottom_right.row(), roles)))

    # 1. Insert 2 markers
    store.apply(PutItems(Owner.FRONTLINE, "marker", (
        ({"x": 10, "y": 20}, {"label": "A"}),
        ({"x": 30, "y": 40}, {"label": "B"}),
    )))
    model.sync(store)
    assert model.rowCount() == 2
    assert len(rows_inserted) == 2
    assert len(rows_removed) == 0

    # 2. Add 1st caption: slot 0
    store.apply(AddCaption(Owner.ORCHESTRATOR, "cap1", 10.0))
    model.sync(store)
    assert model.rowCount() == 3
    cap1_row = 2
    assert model.data(model.index(cap1_row, 0), ROLE_SLOT) == 0

    # 3. Add 2nd caption: cap2 is slot 0, cap1 becomes slot 1
    data_changed.clear()
    store.apply(AddCaption(Owner.ORCHESTRATOR, "cap2", 10.0))
    model.sync(store)
    assert model.rowCount() == 4
    # cap1 slot changed to 1, dataChanged emitted
    assert any(ROLE_SLOT in roles for _, _, roles in data_changed)

    # 4. Add 3rd caption: slots are 0, 1, 2
    store.apply(AddCaption(Owner.ORCHESTRATOR, "cap3", 10.0))
    model.sync(store)
    assert model.rowCount() == 5

    # 5. Add 4th caption: oldest caption (cap1) pushed out by store cap to leaving state
    rows_removed.clear()
    store.apply(AddCaption(Owner.ORCHESTRATOR, "cap4", 10.0))
    model.sync(store)
    # cap1 is leaving (keeps its last slot 2 and stays in drawings until tick removes it after fade out)
    assert model.rowCount() == 6  # 2 markers + 3 active captions + 1 leaving caption
    assert len(rows_removed) == 0
    current_time[0] += 0.40  # advance past fade_out_ms
    store.tick()
    model.sync(store)
    assert model.rowCount() == 5  # cap1 removed after fade out
    assert len(rows_removed) == 1

    # 6. Expiry via tick
    current_time[0] += 100.0  # past expiry
    store.tick()  # active captions enter leaving state
    current_time[0] += 0.40  # advance past fade_out_ms
    store.tick()  # leaving captions removed
    model.sync(store)
    assert model.rowCount() == 2  # all captions expired, only markers remain

    # 7. Remove remaining markers via clear
    store.clear(Owner.FRONTLINE)
    current_time[0] += 0.40  # advance past fade_out_ms
    store.tick()  # leaving markers removed
    model.sync(store)
    assert model.rowCount() == 0

    # Invariant: model was NEVER reset
    assert reset_about_calls == []
    assert reset_calls == []


def test_create_quick_layer_passes_model_before_source_loads(app):
    layer = create_quick_layer(
        "quick",
        (0, 0, 1920, 1080),
        protect=lambda w: None,
        set_graphics_api=lambda api: None,
    )
    try:
        from src.overlay.drawing.listmodel import DrawingListModel
        assert isinstance(layer.model, DrawingListModel)
        root = layer.rootObject()
        assert root is not None
        assert root.property("drawingModel") is not None
        assert root.property("viewWidth") == 1920.0
    finally:
        layer.close()


def test_conftest_pins_visual_config_drawing_engine_to_widgets(app):
    from src.config import VisualConfig
    # VisualConfig class default is "quick"
    assert VisualConfig().drawing_engine == "quick"

    # Under pytest suite, conftest pins VISUAL_CONFIG.drawing_engine to "widgets"
    from src.config import VISUAL_CONFIG
    assert VISUAL_CONFIG.drawing_engine == "widgets"

    # OverlayWindow(queue) without drawing_engine arg gets "widgets"
    cmd_queue = queue.Queue()
    overlay = OverlayWindow(cmd_queue)
    overlay.timer.stop()
    try:
        assert overlay.drawing_engine == "widgets"
        assert isinstance(overlay.drawings, DrawingsWindow)
    finally:
        overlay.close()


def test_glow_follows_colour_to_or_keeps_own_colour(app):
    """#081 A4a S0: glow without colour follows colour_to; glow with own colour keeps it."""
    import time
    from PyQt6.QtCore import QObject
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.model import DrawingStore, PutItems, Owner, parse_effects

    store = DrawingStore(clock=lambda: 100.0, geometry=(0, 0, 1920, 1080))
    # 1. Highlight with glow (no colour) + colour_to to amber (#E8C170)
    eff_hl = parse_effects([
        {"type": "glow", "radius": 12},
        {"type": "colour_to", "colour": "#E8C170", "duration_ms": 40},
    ])
    store.apply(PutItems(Owner.OUTSIDE, "highlight", (({"x": 100, "y": 100, "w": 200, "h": 100}, {"color": "#38BDF8"}),), effects=eff_hl))

    # 2. Marker with glow (own colour #00FF00) + colour_to to amber (#E8C170)
    eff_mk = parse_effects([
        {"type": "glow", "radius": 12, "colour": "#00FF00"},
        {"type": "colour_to", "colour": "#E8C170", "duration_ms": 40},
    ])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 500, "y": 500}, {"color": "#10B981"}),), replace=False, effects=eff_mk))

    model = DrawingListModel()
    model.sync(store)

    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(DRAWING_LAYER_QML)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    root = component.createWithInitialProperties({"drawingModel": model, "viewWidth": 1920.0})
    app.processEvents()

    items = [ch.property("item") for ch in root.childItems() if ch.property("item") is not None]
    assert len(items) == 2
    hl_item = [it for it in items if it.property("boxX") is not None][0]
    mk_item = [it for it in items if it.property("markerX") is not None][0]

    hl_glow = hl_item.findChild(QObject, "glowEffect")
    mk_glow = mk_item.findChild(QObject, "glowEffect")
    assert hl_glow is not None and mk_glow is not None

    # Wait for colour_to animation (40ms) to finish
    end = time.time() + 0.20
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)

    # Highlight glow had no colour: follows highlight outline colour (#E8C170)
    assert hl_glow.property("glowColor").name().lower() == "#e8c170"

    # Marker glow had own colour (#00FF00): keeps #00ff00 even though marker outline is now #e8c170
    assert mk_glow.property("glowColor").name().lower() == "#00ff00"
    assert mk_item.property("markerColor").name().lower() == "#e8c170"


def test_all_drawing_kinds_and_effects_load_with_no_qml_warnings(app):
    """Every QML drawing kind and effect loads through the real layer with zero QML warnings (#136 step D)."""
    from quick_layer_test_helpers import make_test_png
    from src.overlay.drawing.model import (
        AddCaption,
        AddText,
        DrawingStore,
        Owner,
        PutGroup,
        PutImage,
        PutItems,
        PutSpotlights,
        PutStrokes,
        parse_effects,
    )
    from src.overlay.drawing.transform import Transform
    from src.theme import (
        COLOR_DRAWING_HIGHLIGHT,
        COLOR_DRAWING_POINTER,
        COLOR_DRAWING_TEXT,
        COLOR_SHADOW,
        FONT_FAMILY_UI,
        MOTION_DURATION_DRAW_ON,
        MOTION_DURATION_FADE_IN,
        MOTION_DURATION_FADE_OUT,
        MOTION_DURATION_PULSE,
    )

    warnings = []

    def _log(msg):
        if "QML warning:" in str(msg):
            warnings.append(str(msg))

    view = create_quick_layer(
        "software",
        (0, 0, 800, 600),
        protect=lambda _w: None,
        set_graphics_api=QQuickWindow.setGraphicsApi,
        log=_log,
    )
    view.engine().warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
    try:
        fig_id = view.figures.register_png(make_test_png(32, 32, 0xFF1478DC))
        assert fig_id is not None

        now = 100.0
        store = DrawingStore(clock=lambda: now, geometry=(0, 0, 800, 600))
        all_eff = parse_effects(["fade", "pulse", "glow", "draw_on", {"type": "colour_to", "colour": "#ff00ff"}])
        store.apply(PutItems(Owner.FRONTLINE, "marker", (({"x": 100, "y": 100}, {"label": "m1"}),), effects=all_eff))
        store.apply(PutItems(Owner.FRONTLINE, "highlight", (({"x": 150, "y": 150, "w": 120, "h": 80}, {"label": "h1"}),), effects=all_eff))
        store.apply(AddText(Owner.FRONTLINE, 50, 260, "Short outline", style="outline", effects=parse_effects(["fade"])))
        store.apply(AddText(Owner.FRONTLINE, 50, 320, "Plate note", style="plate", effects=parse_effects(["fade"])))
        store.apply(AddCaption(Owner.FRONTLINE, "Caption text", effects=parse_effects(["fade", {"type": "colour_to", "colour": "#ff00ff"}])))
        store.apply(PutImage(Owner.FRONTLINE, 320, 100, 64, 64, fig_id, effects=parse_effects(["fade"])))
        store.apply(PutStrokes(Owner.FRONTLINE, (
            ("line", {"points": [[10, 10], [100, 40]], "heads": "end", "width": "normal"}, {"label": "ln"}),
            ("path", {"points": [[10, 80], [60, 110], [120, 80]], "closed": False, "smooth": True, "width": "normal"}, {"label": "pt"}),
            ("ellipse", {"x": 450, "y": 200, "rx": 40, "ry": 25, "width": "normal"}, {"label": "el"}),
            ("mark", {"x": 450, "y": 260, "w": 80, "h": 20, "style": "underline", "width": "normal"}, {"label": "mk"}),
        ), effects=parse_effects(["fade", "glow", "draw_on", {"type": "colour_to", "colour": "#ff00ff"}])))
        store.apply(PutSpotlights(Owner.FRONTLINE, (({"cx": 400, "cy": 300, "r": 120}, {}),), effects=parse_effects(["fade"])))
        tr = Transform.affine(1.0, 0.0, 0.0, 1.0, 20.0, 20.0)
        store.apply(PutGroup(Owner.FRONTLINE, tr, (
            {"kind": "highlight", "x": 500, "y": 80, "w": 100, "h": 60, "label": "q1"},
            {"kind": "marker", "x": 520, "y": 180, "label": "gm"},
        ), effects=parse_effects(["fade"])))

        now = 101.0
        store.tick()
        view.sync(store, force_full=True)
        for _ in range(10):
            app.processEvents()

        root = view.rootObject()
        assert root is not None
        assert root.property("fontFamily") == FONT_FAMILY_UI[0]
        assert root.property("textNoteColor").name().lower() == COLOR_DRAWING_TEXT.lower()

        items = [ch.property("item") for ch in root.childItems() if ch.property("item") is not None]
        # marker, highlight, 2x text, caption, image, 4x strokes, group + 2 group children = 13 rows
        assert len(items) == len(store.drawings()) - 1  # spotlight has no delegate row

        dim = root.findChild(QObject, "spotlightDim")
        assert dim is not None and dim.property("spotlightOpacity") > 0

        # Check standalone QML files and effects/ resolve Theme singleton cleanly with zero warnings.
        qml_dir = os.path.join(os.path.dirname(layer_module.__file__), "qml")
        checks = {
            os.path.join(qml_dir, "NoteText.qml"): ("fontFamily", FONT_FAMILY_UI[0]),
            os.path.join(qml_dir, "SpotlightDim.qml"): ("objectName", "spotlightDim"),
            os.path.join(qml_dir, "effects", "ColourTo.qml"): ("duration_ms", MOTION_DURATION_DRAW_ON),
            os.path.join(qml_dir, "effects", "DrawOn.qml"): ("duration_ms", MOTION_DURATION_DRAW_ON),
            os.path.join(qml_dir, "effects", "Fade.qml"): ("in_ms", MOTION_DURATION_FADE_IN),
            os.path.join(qml_dir, "effects", "Pulse.qml"): ("period_ms", MOTION_DURATION_PULSE),
            os.path.join(qml_dir, "effects", "Glow.qml"): ("drawingColor", COLOR_DRAWING_HIGHLIGHT),
        }
        created = []
        for path, (prop, expected) in checks.items():
            comp = QQmlComponent(view.engine(), QUrl.fromLocalFile(os.path.abspath(path)))
            assert comp.status() == QQmlComponent.Status.Ready, f"{path}: {[e.toString() for e in comp.errors()]}"
            obj = comp.create()
            assert obj is not None, f"{path}: create() returned None"
            created.append((comp, obj))
            val = obj.property(prop)
            if hasattr(val, "name"):
                assert val.name().lower() == str(expected).lower(), f"{path}.{prop}: {val.name()} != {expected}"
            else:
                assert val == expected, f"{path}.{prop}: {val!r} != {expected!r}"
        # Spot-check additional Theme-backed defaults on standalone components.
        fade_obj = created[4][1]
        assert fade_obj.property("out_ms") == MOTION_DURATION_FADE_OUT
        colour_obj = created[2][1]
        assert colour_obj.property("fromColor").name().lower() == COLOR_DRAWING_POINTER.lower()
        # Exercise Glow.qml's marker-colour default branch (Marker.qml overrides drawingColor).
        glow_obj = created[6][1]
        glow_obj.setProperty("drawingKind", "marker")
        assert glow_obj.property("drawingColor").name().lower() == COLOR_DRAWING_POINTER.lower()
        assert glow_obj.property("glowColor").name().lower() == COLOR_DRAWING_POINTER.lower()
        assert COLOR_SHADOW == "#000000"

        for _comp, obj in created:
            obj.deleteLater()
        app.processEvents()

        assert warnings == [], f"QML warnings emitted:\n" + "\n".join(warnings)
    finally:
        view.close()
        view.deleteLater()
        app.processEvents()



