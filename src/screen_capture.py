"""
Hardware-accelerated desktop screenshot utility using mss and PIL.
Allows AI agents to observe the current desktop state.
"""

import base64
import io
import os
import time
from typing import Dict, Any, Optional
import mss
import win32gui
from PIL import Image

from src.capture_exclusion import CAPTURE_EXCLUSION
from src.pointing import ScreenCapture
from src.transcript import sweep_captures

def capture_screen(monitor_idx: int = 0, scale: float = 1.0) -> Dict[str, Any]:
    """
    Captures the specified monitor (0 = aggregate virtual screen, 1 = primary monitor).
    Returns metadata and base64-encoded PNG image.
    """
    with mss.mss() as sct:
        if monitor_idx < 0 or monitor_idx >= len(sct.monitors):
            monitor_idx = 0
            
        monitor = sct.monitors[monitor_idx]
        with CAPTURE_EXCLUSION.during_capture():
            sct_img = sct.grab(monitor)
        
        # Convert raw BGRA to PIL Image (RGB)
        img = Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
        
        if scale != 1.0 and 0.1 <= scale <= 2.0:
            new_w = int(img.width * scale)
            new_h = int(img.height * scale)
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            
        buffer = io.BytesIO()
        img.save(buffer, format="PNG", optimize=True)
        img_bytes = buffer.getvalue()
        
        encoded_b64 = base64.b64encode(img_bytes).decode("utf-8")
        
        return {
            "status": "ok",
            "width": img.width,
            "height": img.height,
            "monitor": monitor_idx,
            "format": "png",
            "image_base64": encoded_b64
        }

def capture_cursor_monitor_to_file(out_dir: str, max_dimension: int = 1280,
                                   jpeg_quality: int = 80, keep: int = 10,
                                   archive_dir: Optional[str] = None,
                                   stale_after_sec: float = 300.0) -> ScreenCapture:
    """
    Captures the monitor under the mouse cursor, downscales it and saves a JPEG.
    Used by the prompt bar at submit time so the model sees what the user was looking at.

    Captures are never deleted (user decision, backlog #032). With `archive_dir`, the ones this
    folder no longer needs are moved to the archive; without it nothing is rotated at all.
    """
    os.makedirs(out_dir, exist_ok=True)
    try:
        cursor_x, cursor_y = win32gui.GetCursorPos()
    except Exception as exc:  # noqa: BLE001 -- fall back to (0, 0) / primary monitor when cursor is unavailable
        from src.transcript import log_once

        log_once(f"screen_capture: GetCursorPos failed: {exc}")
        cursor_x, cursor_y = (0, 0)

    with mss.mss() as sct:
        # monitors[0] is the combined virtual screen; individual displays start at 1
        monitor = sct.monitors[1]
        for candidate in sct.monitors[1:]:
            if (candidate["left"] <= cursor_x < candidate["left"] + candidate["width"]
                    and candidate["top"] <= cursor_y < candidate["top"] + candidate["height"]):
                monitor = candidate
                break
        with CAPTURE_EXCLUSION.during_capture():
            sct_img = sct.grab(monitor)

    img = Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
    img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

    path = os.path.join(out_dir, f"screen-{int(time.time() * 1000)}.jpg")
    img.save(path, format="JPEG", quality=jpeg_quality)

    # Move what this folder no longer needs into the archive. sweep_captures leaves the newest
    # `keep` and anything younger than stale_after_sec alone, so a queued turn keeps its file.
    if archive_dir:
        sweep_captures(out_dir, archive_dir, keep=keep, stale_after_sec=stale_after_sec)

    return ScreenCapture(
        path=path,
        image_width=img.width,
        image_height=img.height,
        monitor_left=monitor["left"],
        monitor_top=monitor["top"],
        monitor_width=monitor["width"],
        monitor_height=monitor["height"],
    )
