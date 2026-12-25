"""
The Qt Quick drawings layer (#081 A2a, plan §4.3 and decisions 4, 5).
Never imported at module top outside this package; OverlayWindow imports it lazily.
Never imports src.overlay.window (the protection function is passed in).
"""

import os
from typing import Any, Callable, Optional, Sequence, Union

from PyQt6.QtCore import Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QSurfaceFormat
from PyQt6.QtQuick import QQuickView, QSGRendererInterface

from src.overlay.protection import apply_window_protection


class QuickLayerError(RuntimeError):
    """Raised when the Qt Quick drawings layer fails to create or load its QML root."""


class QuickDrawingLayer(QQuickView):
    """
    A QQuickView drawings layer that preserves focus protection, click-through,
    and capture-guard registration (#081 A2a, decisions 4, 5).
    """
    failed = pyqtSignal(str)

    def __init__(
        self,
        protect: Optional[Callable[[Any], None]] = None,
        log: Optional[Callable[[str], None]] = None,
        model: Optional[Any] = None,
        parent=None,
    ):
        super().__init__(parent)
        self._protect = protect
        self._log = log
        self._last_error = ""
        self.model = model
        self._last_synced_revision = None
        self.sceneGraphError.connect(self._on_scene_graph_error)

    def _on_scene_graph_error(self, error: Any, message: str) -> None:
        """Records the sceneGraphError and emits failed(message); no other work in render loop callback."""
        self._last_error = message
        self.failed.emit(message)

    def _on_warnings(self, warnings: Sequence[Any]) -> None:
        """Binding errors and QML warnings sent to the log; status is unchanged."""
        for warning in warnings:
            msg = warning.toString() if hasattr(warning, "toString") else str(warning)
            if self._log:
                self._log(f"QML warning: {msg}")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            if self._protect is not None:
                self._protect(self)
        except Exception as e:
            if self._log:
                self._log(f"protect failed in showEvent: {e}")

    def set_overlay_geometry(self, rect: Sequence[Union[int, float]]) -> None:
        """Moves/resizes the layer and updates QML's viewWidth property (#178)."""
        vx, vy, vw, vh = rect
        self.setGeometry(int(vx), int(vy), int(vw), int(vh))
        root = self.rootObject()
        if root is not None:
            root.setProperty("viewWidth", float(vw))

    def sync(self, store=None, force_full: bool = False, *args, **kwargs) -> None:
        """Syncs the model from the store when revision changed or force_full (A2b Decision 7). The
        spotlight dim is synced on every call: it follows the clock, not only revisions (#068 P2)."""
        if store is not None and self.model is not None:
            self.model.sync_spotlights(store)
            if force_full or getattr(self, "_last_synced_revision", None) != store.revision:
                self.model.sync(store)
                self._last_synced_revision = store.revision


def create_quick_layer(
    engine: str,
    geometry: Sequence[Union[int, float]],
    protect: Callable[[Any], None],
    set_graphics_api: Callable[[Any], None],
    source: Optional[Union[str, QUrl]] = None,
    log: Optional[Callable[[str], None]] = None,
    math_images: Optional[Any] = None,
    figures: Optional[Any] = None,
) -> QuickDrawingLayer:
    """
    Creates and configures a QuickDrawingLayer per plan §4.3 and decision 4.
    """
    if log is None:
        log = print

    if engine == "software":
        set_graphics_api(QSGRendererInterface.GraphicsApi.Software)

    fmt = QSurfaceFormat()
    fmt.setAlphaBufferSize(8)
    fmt.setSamples(0)

    from src.config import VISUAL_CONFIG
    from src.overlay.drawing.model import DrawingLimits
    from src.overlay.drawing.listmodel import DrawingListModel
    from src.overlay.drawing.mathimages import MathImageProvider, create_math_images
    from src.overlay.drawing.figures import FigureRegistry, FigureImageProvider

    if math_images is None:
        math_images = create_math_images(max_pinned_bytes=VISUAL_CONFIG.max_pinned_math_bytes)

    if figures is None:
        figures = FigureRegistry(
            max_bytes=VISUAL_CONFIG.max_image_bytes,
            max_dimension=VISUAL_CONFIG.max_image_dimension,
            max_unshown=VISUAL_CONFIG.max_unshown_images,
        )

    view = QuickDrawingLayer(protect=protect, log=log)
    view.setFormat(fmt)
    view.setColor(QColor(Qt.GlobalColor.transparent))
    apply_window_protection(view)
    view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)

    vx, vy, vw, vh = geometry
    view.setGeometry(int(vx), int(vy), int(vw), int(vh))

    dpr = float(view.devicePixelRatio()) if view.devicePixelRatio() > 0 else 1.0
    limits = DrawingLimits.from_visual_config(VISUAL_CONFIG)
    model = DrawingListModel(math_images=math_images, figures=figures, dpr=dpr, limits=limits)
    view.model = model
    view.math_images = math_images
    view.figures = figures

    view.math_provider = MathImageProvider(math_images)
    view.engine().addImageProvider("math", view.math_provider)

    view.figure_provider = FigureImageProvider(figures)
    view.engine().addImageProvider("figure", view.figure_provider)
    view.engine().warnings.connect(view._on_warnings)

    view.setInitialProperties({
        "drawingModel": model,
        "fontFamily": VISUAL_CONFIG.bubble_font_family,
        "viewWidth": float(vw),
        "primaryColor": VISUAL_CONFIG.primary_color,
        "textNoteOutlineMaxChars": int(VISUAL_CONFIG.text_note_outline_max_chars),
        "textNoteMaxWidth": float(VISUAL_CONFIG.text_note_max_width),
        "textNoteFontPx": float(VISUAL_CONFIG.text_note_font_px),
        "textNoteColor": str(VISUAL_CONFIG.text_note_color),
        "captionFontPx": float(VISUAL_CONFIG.caption_font_px),
    })

    if source is None:
        source = os.path.join(os.path.dirname(__file__), "qml", "DrawingLayer.qml")

    if isinstance(source, QUrl):
        url = source
    elif isinstance(source, str):
        url = QUrl.fromLocalFile(os.path.abspath(source))
    else:
        url = QUrl(str(source))

    view.setSource(url)

    if view.status() == QQuickView.Status.Error or view.rootObject() is None:
        errs = "; ".join(e.toString() for e in view.errors()) or "root object is None"
        raise QuickLayerError(f"Failed to load QML source: {errs}")

    return view
