"""
Formula images and image provider for Qt Quick drawings (#081 A4a Decision 6).
GUI thread only. Manages pinned QImage instances for text notes and captions.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Optional, Set, Tuple

from PyQt6.QtCore import QObject, QSize, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QImage
from PyQt6.QtQuick import QQuickImageProvider

from src.math_render import make_cache_key
from src.transcript import log_once

logger = logging.getLogger(__name__)


def compute_key_hash(key: Any) -> str:
    """Return the 64-hex lowercase SHA-256 hash of repr(key)."""
    return hashlib.sha256(repr(key).encode("utf-8")).hexdigest()


def text_px_to_font_pt(px: float) -> float:
    """Return the point size that makes MathRenderer render at `px` pixels (px * 72 / 96)."""
    return float(px) * 72.0 / 96.0


class MathImages(QObject):
    """
    Holds pinned formula images for on-screen text notes and captions.
    Connects to the MathRenderer and unpins when owners release their drawings.
    """
    ready = pyqtSignal(object)  # Emits set(owner_ids) when new images are pinned

    def __init__(self, renderer: Optional[Any] = None, *, max_pinned_bytes: int = 32 * 1024 * 1024):
        super().__init__()
        self._renderer = renderer
        self.max_pinned_bytes = max_pinned_bytes
        self._pinned: Dict[str, QImage] = {}
        self._pinned_bytes: int = 0
        self._owners: Dict[str, Set[str]] = {}  # owner_id -> set(key_hash)
        # key -> (source, display, font_px, colour, dpr, key_hash, set(owner_ids))
        self._pending: Dict[Tuple, list] = {}
        self._logged_limit = False

        if self._renderer is not None and hasattr(self._renderer, "rendered"):
            try:
                self._renderer.rendered.connect(self._on_rendered)
            except (AttributeError, RuntimeError):
                # Best-effort signal wiring; a stub or torn-down renderer may reject connect.
                pass

    @property
    def pinned_bytes(self) -> int:
        return self._pinned_bytes

    def get_pinned(self, key_hash: str) -> Optional[QImage]:
        """Return the pinned QImage for key_hash, or None if not pinned."""
        return self._pinned.get(key_hash)

    def get_image_by_url(self, url: str) -> Optional[QImage]:
        """Return the pinned QImage for an image://math/<hash> URL, or None."""
        if not url or not url.startswith("image://math/"):
            return None
        key_hash = url[len("image://math/"):]
        return self._pinned.get(key_hash)

    def _pin_image(self, key_hash: str, img: QImage, owner_ids) -> bool:
        """Copy `img` into the pinned cache for `owner_ids`; return False when over budget."""
        img_bytes = max(1, int(img.sizeInBytes()))
        if self._pinned_bytes + img_bytes > self.max_pinned_bytes:
            if not self._logged_limit:
                self._logged_limit = True
                logger.warning("pinned math cache bytes exceeded limit %d", self.max_pinned_bytes)
            return False
        self._pinned[key_hash] = img.copy()
        self._pinned_bytes += img_bytes
        for oid in owner_ids:
            self._owners.setdefault(oid, set()).add(key_hash)
        return True

    def request(
        self,
        owner_id: str,
        source: str,
        display: bool,
        font_px: float,
        colour: str,
        dpr: float,
    ) -> Optional[str]:
        """
        Request a formula image.
        If pinned, records the owner and returns its URL.
        Else asks renderer; on hit pins and returns URL; on miss remembers request and returns None.
        """
        if self._renderer is None:
            return None

        key = make_cache_key(source, display, font_px, colour, dpr)
        key_hash = compute_key_hash(key)

        # 1. Already pinned
        if key_hash in self._pinned:
            self._owners.setdefault(owner_id, set()).add(key_hash)
            return f"image://math/{key_hash}"

        # 2. Check if known failed
        if hasattr(self._renderer, "is_failed") and self._renderer.is_failed(key):
            return None

        # 3. Request from renderer
        img = None
        try:
            img = self._renderer.request(source, display, font_px, colour, dpr)
        except Exception as exc:
            logger.warning("Renderer request raised: %s", exc)
            return None

        if img is not None and not img.isNull():
            if not self._pin_image(key_hash, img, (owner_id,)):
                return None
            return f"image://math/{key_hash}"

        # 4. Miss: remember pending request
        if hasattr(self._renderer, "is_failed") and self._renderer.is_failed(key):
            return None

        if key in self._pending:
            self._pending[key][6].add(owner_id)
        else:
            self._pending[key] = [source, display, font_px, colour, dpr, key_hash, {owner_id}]
        return None

    @pyqtSlot(object)
    def _on_rendered(self, key: object) -> None:
        """Called when renderer finishes rendering a key."""
        if not isinstance(key, tuple):
            return
        data = self._pending.pop(key, None)
        if data is None:
            return

        source, display, font_px, colour, dpr, key_hash, owner_ids = data
        if hasattr(self._renderer, "is_failed") and self._renderer.is_failed(key):
            return

        img = None
        if hasattr(self._renderer, "get"):
            try:
                img = self._renderer.get(key)
            except Exception as e:
                log_once(f"overlay.mathimages: renderer.get failed ({type(e).__name__})")
                img = None
        if img is None and hasattr(self._renderer, "request"):
            try:
                img = self._renderer.request(source, display, font_px, colour, dpr)
            except Exception as e:
                log_once(f"overlay.mathimages: renderer.request failed ({type(e).__name__})")
                img = None

        if img is not None and not img.isNull():
            if not self._pin_image(key_hash, img, owner_ids):
                return
            self.ready.emit(set(owner_ids))
        else:
            if not (hasattr(self._renderer, "is_failed") and self._renderer.is_failed(key)):
                self._pending[key] = data

    def release(self, owner_id: str) -> None:
        """Unpins that owner's keys; drops any key no longer needed by any owner."""
        keys = self._owners.pop(owner_id, set())
        for key_hash in keys:
            still_used = any(key_hash in s for s in self._owners.values())
            if not still_used:
                img = self._pinned.pop(key_hash, None)
                if img is not None:
                    self._pinned_bytes -= max(1, int(img.sizeInBytes()))

        # Also clean up pending requests
        for key, data in list(self._pending.items()):
            data[6].discard(owner_id)
            if not data[6]:
                self._pending.pop(key, None)


class MathImageProvider(QQuickImageProvider):
    """
    QQuickImageProvider serving pinned formula images synchronously under image://math/<hash>.
    Unknown ids or exceptions return a 1x1 transparent image and never raise.
    """

    def __init__(self, math_images: MathImages):
        super().__init__(QQuickImageProvider.ImageType.Image)
        self._math_images = math_images
        if math_images is not None:
            try:
                math_images._provider = self
            except Exception as e:
                log_once(f"overlay.mathimages: provider back-reference failed ({type(e).__name__})")

    def requestImage(self, id_str: str, *args: Any) -> Tuple[QImage, QSize]:
        try:
            clean_id = id_str.strip("/?#") if id_str else ""
            img = self._math_images.get_pinned(clean_id)
            if img is not None and not img.isNull():
                return img, QSize(img.width(), img.height())
        except Exception as e:
            log_once(f"overlay.mathimages: requestImage failed ({type(e).__name__})")
        fallback = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
        fallback.fill(0)
        return fallback, QSize(1, 1)


# GUI thread only (read and set in create_math_images during layer setup).
_logged_renderer_failure = False


def create_math_images(
    renderer: Optional[Any] = None,
    *,
    max_pinned_bytes: int = 32 * 1024 * 1024,
) -> MathImages:
    """Create MathImages, resolving to shared_math_renderer() if renderer is None."""
    global _logged_renderer_failure
    if renderer is None:
        try:
            from src.math_render import shared_math_renderer
            renderer = shared_math_renderer()
        except Exception as exc:
            if not _logged_renderer_failure:
                _logged_renderer_failure = True
                logger.warning("shared_math_renderer could not be created: %s", exc)
            renderer = None
    return MathImages(renderer, max_pinned_bytes=max_pinned_bytes)
