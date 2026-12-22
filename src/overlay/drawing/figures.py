"""
Thread-safe figure registry and QQuickImageProvider for overlay figures (#081 A4b Decision 6).
Serves in-process pictures (for #083 figures) to Qt Quick drawings via image://figure/<id>.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from PyQt6.QtCore import QSize
from PyQt6.QtGui import QImage
from PyQt6.QtQuick import QQuickImageProvider

logger = logging.getLogger(__name__)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class FigureRegistry:
    """
    Thread-safe registry of in-process images (#081 A4b Decision 6).
    Enforces total byte cap, max dimension cap, and max unshown image cap.
    """

    def __init__(
        self,
        max_bytes: int = 64 * 1024 * 1024,
        max_dimension: int = 4096,
        max_unshown: int = 8,
    ):
        self.max_bytes = max(1, int(max_bytes))
        self.max_dimension = max(1, int(max_dimension))
        self.max_unshown = max(0, int(max_unshown))

        self._lock = threading.Lock()
        self._images: Dict[str, QImage] = {}
        self._image_bytes: Dict[str, int] = {}
        self._total_bytes: int = 0
        self._unshown: List[str] = []  # Oldest first, newest last
        self._pins: Dict[str, Set[str]] = {}  # fig_id -> set of owner_ids
        self._owners: Dict[str, Set[str]] = {}  # owner_id -> set of fig_ids
        self._logged_cap = False

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def unshown_count(self) -> int:
        with self._lock:
            return len(self._unshown)

    @property
    def pinned_count(self) -> int:
        with self._lock:
            return len(self._pins)

    def register_png(self, data: bytes) -> Optional[str]:
        """
        Registers a PNG from bytes. Verifies PNG signature, decodes, converts to ARGB32 premultiplied.
        Rejects if null or larger than max_dimension on either side.
        Returns fig-<first 16 hex of SHA-256(pixels + size)>, or None on error or cap exceeded.
        """
        if not isinstance(data, (bytes, bytearray)) or not data.startswith(PNG_SIGNATURE):
            return None

        img = QImage.fromData(data, "PNG")
        if img.isNull():
            return None

        return self.register_image(img)

    def register_image(self, img: QImage) -> Optional[str]:
        """
        Registers a QImage. Converts to Format_ARGB32_Premultiplied.
        Rejects if null or larger than max_dimension on either side.
        Returns fig-<first 16 hex of SHA-256(pixels + size)>, or None on error or cap exceeded.
        """
        if img is None or img.isNull():
            return None

        w, h = img.width(), img.height()
        if w < 1 or h < 1 or w > self.max_dimension or h > self.max_dimension:
            return None

        if img.format() != QImage.Format.Format_ARGB32_Premultiplied:
            img = img.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
            if img.isNull():
                return None

        ptr = img.constBits()
        ptr.setsize(img.sizeInBytes())
        pixel_bytes = bytes(ptr)
        digest = hashlib.sha256(f"{w}x{h}".encode("ascii") + b":" + pixel_bytes).hexdigest()
        fig_id = f"fig-{digest[:16]}"

        img_bytes = max(1, int(img.sizeInBytes()))
        if img_bytes > self.max_bytes:
            with self._lock:
                if not self._logged_cap:
                    self._logged_cap = True
                    logger.warning("figure registry byte cap %d exceeded by single image of %d bytes", self.max_bytes, img_bytes)
            return None

        with self._lock:
            if fig_id in self._images:
                # If unshown, move to newest
                if fig_id in self._unshown:
                    self._unshown.remove(fig_id)
                    self._unshown.append(fig_id)
                return fig_id

            while self._total_bytes + img_bytes > self.max_bytes:
                if not self._unshown:
                    if not self._logged_cap:
                        self._logged_cap = True
                        logger.warning("figure registry byte cap %d exceeded", self.max_bytes)
                    return None
                oldest_id = self._unshown.pop(0)
                self._drop_image_locked(oldest_id)

            self._images[fig_id] = img.copy()
            self._image_bytes[fig_id] = img_bytes
            self._total_bytes += img_bytes
            self._unshown.append(fig_id)

            while len(self._unshown) > self.max_unshown:
                oldest_id = self._unshown.pop(0)
                self._drop_image_locked(oldest_id)

            return fig_id

    def _drop_image_locked(self, fig_id: str) -> None:
        b = self._image_bytes.pop(fig_id, 0)
        self._total_bytes = max(0, self._total_bytes - b)
        self._images.pop(fig_id, None)
        self._pins.pop(fig_id, None)

    def pin(self, owner_id: str, fig_id: str) -> None:
        """Pins an image for a drawing row. Removes it from unshown list."""
        if not owner_id or not fig_id:
            return
        with self._lock:
            if fig_id not in self._images:
                return
            self._pins.setdefault(fig_id, set()).add(owner_id)
            self._owners.setdefault(owner_id, set()).add(fig_id)
            if fig_id in self._unshown:
                self._unshown.remove(fig_id)

    def release(self, owner_id: str) -> None:
        """Releases all image pins held by owner_id. An image with no pins becomes unshown."""
        if not owner_id:
            return
        with self._lock:
            fig_ids = self._owners.pop(owner_id, set())
            for fig_id in fig_ids:
                pins = self._pins.get(fig_id)
                if pins is not None:
                    pins.discard(owner_id)
                    if not pins:
                        self._pins.pop(fig_id, None)
                        if fig_id in self._images and fig_id not in self._unshown:
                            self._unshown.append(fig_id)
                            while len(self._unshown) > self.max_unshown:
                                oldest_id = self._unshown.pop(0)
                                self._drop_image_locked(oldest_id)

    def get(self, fig_id: str) -> Optional[QImage]:
        """Returns the QImage for fig_id, or None if not registered."""
        if not fig_id:
            return None
        with self._lock:
            return self._images.get(fig_id)


class FigureImageProvider(QQuickImageProvider):
    """
    QQuickImageProvider serving images from FigureRegistry at image://figure/<id>.
    Kept referenced on the layer view so it survives GC.
    """

    def __init__(self, registry: FigureRegistry):
        super().__init__(QQuickImageProvider.ImageType.Image)
        self._registry = registry

    def requestImage(self, id_str: str, *args: Any) -> Tuple[QImage, QSize]:
        clean_id = id_str.strip("/?#") if id_str else ""
        try:
            img = self._registry.get(clean_id)
            if img is not None and not img.isNull():
                return img, QSize(img.width(), img.height())
        except Exception:
            logger.exception("FigureImageProvider error requesting image %s", clean_id)

        fallback = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
        fallback.fill(0)
        return fallback, QSize(1, 1)
