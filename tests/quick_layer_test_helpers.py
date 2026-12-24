"""
Unit tests for the Qt Quick drawings layer and drawing engine selection (#081 A2a S1, decision 8).
Qt-free engine selection, QML loading through QQmlComponent without a window,
and QuickDrawingLayer configuration with fake set_graphics_api.
Never runs process-wide QQuickWindow.setGraphicsApi or QSurfaceFormat.setDefaultFormat.
"""

import gc
import os
import re
import sys
import time

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuick import QQuickWindow
from PyQt6.QtWidgets import QApplication

from src.overlay.drawing.layer import create_quick_layer

HERE = os.path.dirname(os.path.abspath(__file__))
QML_DIR = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml")
DRAWING_LAYER_QML = os.path.join(QML_DIR, "DrawingLayer.qml")
OPAQUE_SQUARE_QML = os.path.join(HERE, "qml", "OpaqueSquare.qml")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _safe_unwrap(obj) -> int | None:
    try:
        if sip.isdeleted(obj):
            return None
        return sip.unwrapinstance(obj)
    except RuntimeError:
        return None


def _live_qml_engines() -> list[QQmlEngine]:
    engines: list[QQmlEngine] = []
    for obj in gc.get_objects():
        try:
            if isinstance(obj, QQmlEngine) and not sip.isdeleted(obj):
                engines.append(obj)
        except Exception:
            pass
    return engines


@pytest.fixture(autouse=True)
def _cleanup_qt_quick_objects(app):
    """Close, destroy, and deferred-delete every QWindow/QWidget/QQmlEngine created by a test (#102)."""
    qt_app = QApplication.instance()
    gui_app = QGuiApplication.instance()
    start_widgets = {
        ptr for w in (qt_app.topLevelWidgets() if isinstance(qt_app, QApplication) else ())
        if (ptr := _safe_unwrap(w)) is not None
    }
    start_windows = {
        ptr for win in (gui_app.topLevelWindows() if isinstance(gui_app, QGuiApplication) else ())
        if (ptr := _safe_unwrap(win)) is not None
    }
    start_engines = {
        ptr for eng in _live_qml_engines()
        if (ptr := _safe_unwrap(eng)) is not None
    }
    yield

    def _close_new_objects() -> None:
        cur_qt = QApplication.instance()
        cur_gui = QGuiApplication.instance()
        widget_handles: set[int] = set()
        if isinstance(cur_qt, QApplication):
            for w in list(cur_qt.topLevelWidgets()):
                try:
                    h = w.windowHandle()
                    if h is not None:
                        ptr = _safe_unwrap(h)
                        if ptr is not None:
                            widget_handles.add(ptr)
                except RuntimeError:
                    pass
        if isinstance(cur_gui, QGuiApplication):
            for win in list(cur_gui.topLevelWindows()):
                ptr = _safe_unwrap(win)
                if ptr is not None and ptr not in start_windows and ptr not in widget_handles:
                    try:
                        win.close()
                        win.destroy()
                        win.deleteLater()
                    except RuntimeError:
                        pass
        if isinstance(cur_qt, QApplication):
            for w in list(cur_qt.topLevelWidgets()):
                ptr = _safe_unwrap(w)
                if ptr is not None and ptr not in start_widgets:
                    try:
                        w.close()
                        w.deleteLater()
                    except RuntimeError:
                        pass

    _close_new_objects()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    app.processEvents()
    gc.collect()
    _close_new_objects()
    for eng in _live_qml_engines():
        ptr = _safe_unwrap(eng)
        if ptr is not None and ptr not in start_engines:
            try:
                eng.clearComponentCache()
                eng.deleteLater()
            except RuntimeError:
                pass
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    app.processEvents()




def _qml_block(content: str, start: int) -> str:
    """The text of the brace block whose opening brace ends just before `start`."""
    depth = 1
    i = start
    while i < len(content) and depth > 0:
        if content[i] == "{":
            depth += 1
        elif content[i] == "}":
            depth -= 1
        i += 1
    return content[start : i - 1]


def scan_qml_for_security(content: str, filename: str = "") -> list[str]:
    errors = []
    forbidden = [
        "StyledText",
        "RichText",
        "MarkdownText",
        "XMLHttpRequest",
        "http://",
        "https://",
    ]
    for tok in forbidden:
        if tok in content:
            errors.append(f"Forbidden token {tok!r} found")

    # Guard against literal URLs in QML ("image://", "file://", "qrc://", etc.)
    literal_url_patterns = [
        r'["\']image://',
        r'["\']file://',
        r'["\']qrc://',
        r'["\']http://',
        r'["\']https://',
    ]
    for pat in literal_url_patterns:
        if re.search(pat, content):
            errors.append(f"Forbidden literal URL pattern {pat!r} found")

    is_note_text = filename.endswith("NoteText.qml") or filename == "NoteText.qml"
    is_picture = filename.endswith("Picture.qml") or filename == "Picture.qml"
    for m in re.finditer(r"\b(\w*Image)\s*\{", content):
        tag = m.group(1)
        if tag != "Image":
            errors.append(f"Forbidden token {tag!r} found")
            continue
        if not (is_note_text or is_picture):
            errors.append("Forbidden token 'Image' found")
            continue
        block = _qml_block(content, m.end())
        if not re.search(r"asynchronous\s*:\s*false", block):
            errors.append("Image block missing asynchronous: false")
        if is_note_text and not re.search(r"source\s*:.*modelData\.url", block):
            errors.append("Image block source not bound to modelData.url")
        if is_picture and not re.search(r"source\s*:.*imageUrl", block):
            errors.append("Image block source not bound to imageUrl")

    for m in re.finditer(r"\bText\s*\{", content):
        block = _qml_block(content, m.end())
        if not re.search(r"textFormat\s*:\s*Text\.PlainText", block):
            errors.append("Text block missing textFormat: Text.PlainText")
    return errors


def scan_qml_for_render_guards(content: str) -> list[str]:
    errors = []
    if "layer.samples" in content:
        errors.append("layer.samples found in QML")
    if "shadowEnabled" in content:
        errors.append("shadowEnabled found in QML")
    return errors


def make_test_png(w=40, h=30, color=0xFF00FF00) -> bytes:
    from PyQt6.QtGui import QImage
    from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(color)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(ba)


# -- loading QML and reading the loaded items -------------------------------------------------

def drawing_qml_files() -> list[str]:
    """Every .qml file of the drawings layer; fails if fewer than the known 11 are found."""
    all_qml = [os.path.join(root, f) for root, _, files in os.walk(QML_DIR) for f in files if f.endswith(".qml")]
    assert len(all_qml) >= 11, f"expected at least 11 QML files, found {all_qml}"
    return all_qml


def load_qml(engine: QQmlEngine, *path_parts: str) -> QQmlComponent:
    """A component for a file of the drawings layer (path relative to QML_DIR, or absolute), asserted Ready."""
    path = os.path.join(QML_DIR, *path_parts)
    component = QQmlComponent(engine, QUrl.fromLocalFile(os.path.abspath(path)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    return component


def layer_items(root) -> list:
    """The loaded item of each Loader delegate under a DrawingLayer root."""
    return [ch.property("item") for ch in root.childItems() if ch.property("item") is not None]


def qml_items(root, class_prefix: str) -> list:
    """Every descendant of `root` whose QML class name starts with `class_prefix`, in tree order."""
    found = []

    def walk(o):
        for c in o.childItems():
            if c.metaObject().className().startswith(class_prefix):
                found.append(c)
            walk(c)

    walk(root)
    return found


def settle(app, rounds: int = 25) -> None:
    """Runs the event loop for about `rounds` * 10 ms, so timers, animations and loads progress."""
    for _ in range(rounds):
        app.processEvents()
        time.sleep(0.01)


def software_layer(geometry=(0, 0, 800, 600)):
    """A software-rendered quick layer that is never protected, and the list its QML warnings go into."""
    layer = create_quick_layer("software", geometry, protect=lambda w: None,
                               set_graphics_api=QQuickWindow.setGraphicsApi)
    warnings = []
    layer.engine().warnings.connect(lambda ws: warnings.extend(w.toString() for w in ws))
    return layer, warnings
