"""
The drawing engine choice for Shadow Cursor (#081 A2a, plan §4.3 and D2, D7, D9).
Pure and total: Qt-free, never raises, defaults to "widgets".
"""

import logging
from typing import Any, Callable, Optional, Sequence, Union

ENGINES = ("quick", "software", "widgets")
D3D11_MAX_TEXTURE = 16384

_log = logging.getLogger(__name__)


def _emit_log(log: Any, message: str) -> None:
    try:
        if log is not None:
            if hasattr(log, "warning") and callable(log.warning):
                log.warning(message)
            elif callable(log):
                log(message)
        else:
            _log.warning(message)
    except Exception:
        # This is the logger helper itself; failing to log must never raise.
        pass


def choose_drawing_engine(
    requested: Any,
    overlay_rect: Union[Sequence[Union[int, float]], Any],
    log: Optional[Union[Callable[[str], None], Any]] = None,
) -> str:
    """
    Selects the drawing engine to use.
    Trims and lower-cases requested engine string.
    An unknown value logs one line naming it and falls back to "widgets".
    "quick" or "software" with an overlay rectangle wider or taller than
    D3D11_MAX_TEXTURE (16,384 px) falls back to "widgets" with one log line.
    Pure and total (never raises).
    """
    try:
        if not isinstance(requested, str):
            req_str = str(requested) if requested is not None else ""
        else:
            req_str = requested
        req_norm = req_str.strip().lower()

        if req_norm not in ENGINES:
            _emit_log(log, f"unknown drawing engine {requested!r}; falling back to 'widgets'")
            return "widgets"

        if req_norm in ("quick", "software"):
            width, height = 0, 0
            if isinstance(overlay_rect, (tuple, list)):
                if len(overlay_rect) >= 4:
                    width = int(overlay_rect[2])
                    height = int(overlay_rect[3])
                elif len(overlay_rect) == 2:
                    width = int(overlay_rect[0])
                    height = int(overlay_rect[1])
            elif hasattr(overlay_rect, "width") and hasattr(overlay_rect, "height"):
                w_attr = overlay_rect.width
                h_attr = overlay_rect.height
                width = int(w_attr() if callable(w_attr) else w_attr)
                height = int(h_attr() if callable(h_attr) else h_attr)

            if width > D3D11_MAX_TEXTURE or height > D3D11_MAX_TEXTURE:
                _emit_log(
                    log,
                    f"overlay dimensions ({width}x{height}) exceed D3D11 texture limit ({D3D11_MAX_TEXTURE}); "
                    f"falling back to 'widgets'",
                )
                return "widgets"

        return req_norm
    except Exception as e:
        _emit_log(log, f"error selecting drawing engine: {e}; falling back to 'widgets'")
        return "widgets"
