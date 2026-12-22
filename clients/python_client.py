"""
Python Client SDK for Shadow Cursor.
Allows local AI agents (Antigravity, Claude, Hermes, OpenClaw) to command the overlay.
"""

import os
from typing import Optional, List, Dict, Any
import requests

BRIDGE_TOKEN_ENV = "SC_BRIDGE_TOKEN"
BRIDGE_TOKEN_HEADER = "X-Shadow-Token"


def read_bridge_token() -> Optional[str]:
    """Reads the bridge token from `SC_BRIDGE_TOKEN`, falling back to `%LOCALAPPDATA%\\ShadowCursor\\bridge_token`."""
    env_token = (os.environ.get(BRIDGE_TOKEN_ENV) or "").strip()
    if env_token:
        return env_token
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    token_path = os.path.join(base, "ShadowCursor", "bridge_token")
    try:
        with open(token_path, "r", encoding="utf-8") as f:
            file_token = f.read().strip()
    except OSError:
        return None
    return file_token or None


class ShadowCursor:
    def __init__(self, base_url: str = "http://127.0.0.1:32123", token: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _headers(self) -> Dict[str, str]:
        token = self.token if self.token is not None else read_bridge_token()
        return {BRIDGE_TOKEN_HEADER: token} if token else {}

    def point(self, x: int, y: int, label: Optional[str] = None, duration: float = 3.0, color: str = "#3B82F6") -> Dict[str, Any]:
        """Directs the shadow cursor to fly to (x, y) and show an optional label."""
        url = f"{self.base_url}/cursor"
        payload = {
            "x": x,
            "y": y,
            "label": label,
            "duration": duration,
            "color": color
        }
        resp = requests.post(url, json=payload, headers=self._headers(), timeout=5)
        resp.raise_for_status()
        return resp.json()

    def set_markers(self, markers: List[Dict[str, Any]], clear_existing: bool = True, duration: Optional[float] = None) -> Dict[str, Any]:
        """Places multiple pin markers across the screen. They stay until cleared unless duration (seconds) is given."""
        url = f"{self.base_url}/cursors"
        payload = {
            "markers": markers,
            "clear_existing": clear_existing,
            "duration": duration
        }
        resp = requests.post(url, json=payload, headers=self._headers(), timeout=5)
        resp.raise_for_status()
        return resp.json()

    def shapes(self, shapes: List[Dict[str, Any]], clear_existing: bool = True, duration: Optional[float] = None,
               effects: Optional[List[Any]] = None) -> Dict[str, Any]:
        """Draws markers, highlights, notes, lines, arrows, paths, ellipses, marks and spotlights in one
        call. Each shape has a kind ("marker", "highlight", "note", "line", "arrow", "path", "ellipse",
        "mark" or "spotlight"). Markers, highlights and notes have x, y;
        highlights also w and h; notes also text (optional color and style). Lines and arrows have
        "from": [x, y] and "to": [x, y], optional "heads" ("none", "start", "end" or "both"; an arrow
        defaults to "end", a line to "none"); paths have "points": [[x, y], ...] (2 to 64), optional
        "closed" and "smooth". Ellipses have x, y (the centre), "rx" and optional "ry" (a circle when
        left out); marks have x, y, w, h (a box), optional "style" ("underline" or "strike"); a
        spotlight dims the screen except a circle: x, y with "r" (16 to 4000), or a box x, y, w, h it
        circles (up to 8 at once, no label or color). Lines, arrows, paths, ellipses and marks also
        take "width" ("thin", "normal", "thick"), label and color. They go after 30 seconds unless duration (seconds) is given; effects is e.g.
        ["fade", "glow"] (pulse is ignored on lines, paths, ellipses and marks; spotlights only fade)."""
        url = f"{self.base_url}/shapes"
        payload = {
            "shapes": shapes,
            "clear_existing": clear_existing,
            "duration": duration,
            "effects": effects
        }
        resp = requests.post(url, json=payload, headers=self._headers(), timeout=5)
        resp.raise_for_status()
        return resp.json()

    def highlight(self, regions: List[Dict[str, Any]], clear_existing: bool = True, duration: float = 8.0) -> Dict[str, Any]:
        """Draws labelled boxes around areas. Each region: x, y, w, h, optional label and color. duration 0 keeps them until cleared."""
        url = f"{self.base_url}/highlight"
        payload = {
            "regions": regions,
            "clear_existing": clear_existing,
            "duration": duration
        }
        resp = requests.post(url, json=payload, headers=self._headers(), timeout=5)
        resp.raise_for_status()
        return resp.json()

    def caption(self, text: str, duration: float = 4.0) -> Dict[str, Any]:
        """Displays a status banner at the top of the screen."""
        url = f"{self.base_url}/caption"
        payload = {
            "text": text,
            "duration": duration
        }
        resp = requests.post(url, json=payload, headers=self._headers(), timeout=5)
        resp.raise_for_status()
        return resp.json()

    def clear(self) -> Dict[str, Any]:
        """Clears all markers, highlights and captions and returns cursor to idle shadow mode."""
        url = f"{self.base_url}/clear"
        resp = requests.post(url, headers=self._headers(), timeout=5)
        resp.raise_for_status()
        return resp.json()

    def screenshot(self, screen: int = 0, scale: float = 1.0) -> Dict[str, Any]:
        """Captures screen and returns metadata + base64 image string."""
        url = f"{self.base_url}/screenshot"
        payload = {
            "screen": screen,
            "scale": scale
        }
        resp = requests.post(url, json=payload, headers=self._headers(), timeout=10)
        resp.raise_for_status()
        return resp.json()

if __name__ == "__main__":
    # Example usage test
    client = ShadowCursor()
    print("Testing caption...")
    client.caption("Shadow Cursor connected to AI agent!")
    print("Testing point swoop...")
    client.point(x=500, y=300, label="Agent pointing here!", duration=2.5)
