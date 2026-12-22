"""
Unit tests for the Qt Quick drawings layer and drawing engine selection (#081 A2a S1, decision 8).
Qt-free engine selection, QML loading through QQmlComponent without a window,
and QuickDrawingLayer configuration with fake set_graphics_api.
Never runs process-wide QQuickWindow.setGraphicsApi or QSurfaceFormat.setDefaultFormat.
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

HERE = os.path.dirname(os.path.abspath(__file__))
DRAWING_LAYER_QML = os.path.join(HERE, "..", "src", "overlay", "drawing", "qml", "DrawingLayer.qml")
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




def scan_qml_for_security(content: str, filename: str = "") -> list[str]:
    import re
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
        start = m.end()
        depth = 1
        i = start
        while i < len(content) and depth > 0:
            if content[i] == "{":
                depth += 1
            elif content[i] == "}":
                depth -= 1
            i += 1
        block = content[start : i - 1]
        if not re.search(r"asynchronous\s*:\s*false", block):
            errors.append("Image block missing asynchronous: false")
        if is_note_text and not re.search(r"source\s*:.*modelData\.url", block):
            errors.append("Image block source not bound to modelData.url")
        if is_picture and not re.search(r"source\s*:.*imageUrl", block):
            errors.append("Image block source not bound to imageUrl")

    for m in re.finditer(r"\bText\s*\{", content):
        start = m.end()
        depth = 1
        i = start
        while i < len(content) and depth > 0:
            if content[i] == "{":
                depth += 1
            elif content[i] == "}":
                depth -= 1
            i += 1
        block = content[start : i - 1]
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
