"""
Shadow Cursor MCP (Model Context Protocol) Server.
Provides native stdio-based tool execution for Claude Code, Antigravity, OpenClaw, and Hermes Agent.
Translates MCP JSON-RPC 2.0 protocol calls to the local Shadow Cursor REST bridge (http://127.0.0.1:32123).

Orchestration mode (#038 O5a, decision 5): when `SC_AGENT_TOKEN` is set in the environment (the
app writes it into each agent session's MCP config), this server serves that agent's
orchestration tools instead of the overlay tools:

- `tools/list` returns the tools of `SC_AGENT_ROLE` on `SC_AGENT_ENGINE` from
  `src/orchestration/tool_specs.py` (for listing only: the bridge enforces), and no overlay tools.
  Without an engine, only the tools every engine has (#038 O5b: `run_command` is AGY's);
- `tools/call` POSTs `{"tool", "args", "request_id"}` to `/orch/call` with `Authorization: Bearer
  <token>`. The request id is the call's `request_id` argument if the model passed one, else a
  fresh `uuid4().hex`. The HTTP timeout is the spec's `timeout_sec + 10` (at most 160 s, under
  AGY's 180 s MCP limit). A connection error is retried with the same request id for up to 10 s,
  then answered with an error that names the request id and says to retry with it;
- 401, 403, 404, 422, 503 and 504 become `isError` results carrying the bridge's message; a 200
  becomes the result as indented JSON text;
- `SC_BRIDGE_URL` overrides the bridge's base URL.

Middle-man mode (#063 MM5a, decision 17): with `SC_AGENT_ROLE=middleman` it lists the tools of
`SC_AGENT_ENGINE` from `src/middleman/tools.py` (standard library only; nothing from
`src/orchestration/` is imported) and posts `{"tool", "args"}` to `/mm/call`, with the same retry on a
refused connection and the same HTTP timeout rule as an orchestration call. The call carries no
`request_id`: the middle-man's tools only read, so there is nothing to replay (the route would ignore
one). 401, 403, 404, 422, 503 and 504 become `isError` results carrying the bridge's message (a 504
says it timed out, with no request id to retry with); a 200 is the result as compact JSON text (the form the
file tools count their 30,000-character cap on), and a
refusal (`{"refused": "..."}`) is such a result, which the model reads.

Without `SC_AGENT_TOKEN` it behaves exactly as before. The token is never logged.
"""

import ipaddress
import sys
import os
import json
import time
import uuid
import socket
import urllib.parse
import urllib.request
import urllib.error
from typing import Callable, Dict, Any, List, Optional, Tuple

# The script runs with its own folder on sys.path, not the repository root. src.config is standard
# library only, so this loads no Qt and nothing of orchestration.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
import src  # noqa: E402
from src.config import (  # noqa: E402
    BRIDGE_TOKEN_ENV,
    BRIDGE_TOKEN_HEADER,
    MAX_EFFECTS,
    VISUAL_CONFIG,
    bridge_token_path,
)

# Ensure standard IO uses UTF-8 without buffer corruption on Windows
if sys.platform == "win32":
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        # Non-TextIOWrapper streams (e.g., in tests) lack reconfigure(); keep default encoding.
        pass

BRIDGE_BASE_URL = "http://127.0.0.1:32123"

def log(msg: str):
    """Logs to stderr so it doesn't pollute the stdio JSON-RPC pipe."""
    sys.stderr.write(f"[shadow-cursor-mcp] {msg}\n")
    sys.stderr.flush()

def read_bridge_token(environ: Optional[Dict[str, str]] = None, path: Optional[str] = None) -> Optional[str]:
    """Reads the bridge token from `SC_BRIDGE_TOKEN`, falling back to `%LOCALAPPDATA%\\ShadowCursor\\bridge_token`."""
    env = os.environ if environ is None else environ
    env_token = (env.get(BRIDGE_TOKEN_ENV) or "").strip()
    if env_token:
        return env_token
    target = path or bridge_token_path()
    try:
        with open(target, "r", encoding="utf-8") as f:
            file_token = f.read().strip()
    except OSError:
        # Missing or unreadable token file means no file token is available.
        return None
    return file_token or None


def _is_loopback_url(url: str) -> bool:
    """Returns True only when `url` is an http/https URL targeting a loopback host."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bridge_request(endpoint: str, method: str = "GET", payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Sends an HTTP request to the running Shadow Cursor REST bridge."""
    base_url = (os.environ.get("SC_BRIDGE_URL") or "").strip() or BRIDGE_BASE_URL
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: Dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    token = read_bridge_token()
    if token:
        if _is_loopback_url(base_url):
            headers[BRIDGE_TOKEN_HEADER] = token
        else:
            log("Refusing to send bridge token to non-loopback SC_BRIDGE_URL.")
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)
    except urllib.error.HTTPError as e:
        log(f"Bridge HTTP error on {endpoint}: {e.code}")
        if e.code == 401:
            message = (
                f"Shadow Cursor bridge authentication failed (HTTP 401 on {endpoint}). "
                f"Check {BRIDGE_TOKEN_ENV} or the bridge_token file."
            )
        else:
            message = f"Shadow Cursor bridge returned HTTP {e.code} on {endpoint}."
        return {
            "status": "error",
            "http_status": e.code,
            "message": message,
        }
    except urllib.error.URLError as e:
        log(f"Bridge connection error on {endpoint}: {e}")
        return {
            "status": "error",
            "message": f"Could not connect to Shadow Cursor bridge at {base_url}. Is 'python src/main.py' running? Error: {str(e)}"
        }

# Tool definitions conforming to MCP JSON Schema specification
TOOLS_LIST = [
    {
        "name": "point",
        "description": "Dispatches the shadow cursor to fly along a Bézier arc to (x, y) on the screen, display a speech bubble label, and hold before returning to idle mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {
                    "type": "integer",
                    "description": "Global screen horizontal coordinate (pixels from left of virtual screen)."
                },
                "y": {
                    "type": "integer",
                    "description": "Global screen vertical coordinate (pixels from top of virtual screen)."
                },
                "label": {
                    "type": "string",
                    "description": "Optional message shown in the speech bubble when the cursor arrives."
                },
                "duration": {
                    "type": "number",
                    "description": "Seconds to hold the pointer on the target before returning to shadow mode (default: 3.0)."
                },
                "color": {
                    "type": "string",
                    "description": "Optional hex color for the pointer and bubble outline (e.g. '#10B981')."
                }
            },
            "required": ["x", "y"]
        }
    },
    {
        "name": "place_markers",
        "description": "Places labelled circle pins across the screen for step-by-step guidance or workflow tours. Pass effects: [\"pulse\"] to make them pulse.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "markers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "x": {"type": "integer", "description": "Global X coordinate"},
                            "y": {"type": "integer", "description": "Global Y coordinate"},
                            "label": {"type": "string", "description": "Label text next to the pin"},
                            "color": {"type": "string", "description": "Hex color code (e.g. '#10B981')"}
                        },
                        "required": ["x", "y"]
                    },
                    "description": "List of marker coordinates and labels to display."
                },
                "clear_existing": {
                    "type": "boolean",
                    "description": "Whether to clear existing markers before placing new ones (default: true)."
                },
                "duration": {
                    "type": "number",
                    "description": "Seconds before the markers disappear. Without a positive duration they go after 30 seconds."
                },
                "effects": {
                    "type": "array",
                    "maxItems": MAX_EFFECTS,
                    "items": {"anyOf": [{"type": "string"}, {"type": "object", "properties": {"kind": {"type": "string"}}, "required": ["kind"]}]},
                    "description": "Optional visual effects such as [\"fade\", \"pulse\"]: strings, or objects like {\"kind\": \"pulse\", ...}."
                }
            },
            "required": ["markers"]
        }
    },
    {
        "name": "draw_shapes",
        "description": "Draws a list of markers, highlights, notes, lines, arrows, paths, ellipses, marks and spotlights in one call (kinds: marker, highlight, note, line, arrow, path, ellipse, mark, spotlight); a line joins two points and an arrow is a line with a head at its end; a path joins 2 to 64 points (closed, or ending where you started, makes a polygon; smooth a curve); an ellipse is drawn around a centre (a circle when ry is left out); a mark underlines or strikes through a box; a spotlight dims the screen except a circle around a point or a box (up to 8 at once); clear_existing (default true) replaces what you drew before, and duration is how many seconds they stay.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "shapes": {
                    "type": "array",
                    "maxItems": VISUAL_CONFIG.max_items_per_command,
                    "items": {
                        "oneOf": [
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "marker"},
                                    "x": {"type": "integer", "description": "Global X coordinate"},
                                    "y": {"type": "integer", "description": "Global Y coordinate"},
                                    "label": {"type": "string", "description": "Label text next to the pin"},
                                    "color": {"type": "string", "description": "Hex color code (e.g. '#10B981')"}
                                },
                                "required": ["kind", "x", "y"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "highlight"},
                                    "x": {"type": "integer", "description": "Global X of the top-left corner"},
                                    "y": {"type": "integer", "description": "Global Y of the top-left corner"},
                                    "w": {"type": "integer", "minimum": 1, "description": "Width in pixels"},
                                    "h": {"type": "integer", "minimum": 1, "description": "Height in pixels"},
                                    "label": {"type": "string", "description": "Label for the box"},
                                    "color": {"type": "string", "description": "Hex color code"}
                                },
                                "required": ["kind", "x", "y", "w", "h"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "note"},
                                    "x": {"type": "integer", "description": "Global X of the note"},
                                    "y": {"type": "integer", "description": "Global Y of the note"},
                                    "text": {"type": "string", "maxLength": 2000, "description": "Note text; $...$ draws a formula"},
                                    "color": {"type": "string", "description": "Hex color code"},
                                    "style": {"type": "string", "enum": ["auto", "outline", "plate"], "description": "Text backing (default: auto)"}
                                },
                                "required": ["kind", "x", "y", "text"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "line"},
                                    "from": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "Global [x, y] of the start"},
                                    "to": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "Global [x, y] of the end"},
                                    "heads": {"type": "string", "enum": ["none", "start", "end", "both"], "description": "Arrow heads (default: none)"},
                                    "width": {"type": "string", "enum": ["thin", "normal", "thick"], "description": "Stroke width (default: normal)"},
                                    "label": {"type": "string", "description": "Label at the middle of the line"},
                                    "color": {"type": "string", "description": "Color name or hex code"}
                                },
                                "required": ["kind", "from", "to"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "arrow"},
                                    "from": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "Global [x, y] of the tail"},
                                    "to": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": "Global [x, y] of the tip"},
                                    "heads": {"type": "string", "enum": ["none", "start", "end", "both"], "description": "Arrow heads (default: end)"},
                                    "width": {"type": "string", "enum": ["thin", "normal", "thick"], "description": "Stroke width (default: normal)"},
                                    "label": {"type": "string", "description": "Label at the middle of the arrow"},
                                    "color": {"type": "string", "description": "Color name or hex code"}
                                },
                                "required": ["kind", "from", "to"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "path"},
                                    "points": {
                                        "type": "array",
                                        "minItems": 2,
                                        "maxItems": VISUAL_CONFIG.max_points_per_path,
                                        "items": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                                        "description": "Global [x, y] points in order"
                                    },
                                    "closed": {"type": "boolean", "description": "Join the last point to the first, a polygon; a path that ends where it started is closed too (default: false)"},
                                    "smooth": {"type": "boolean", "description": "Draw a smooth curve through the points (default: false)"},
                                    "width": {"type": "string", "enum": ["thin", "normal", "thick"], "description": "Stroke width (default: normal)"},
                                    "label": {"type": "string", "description": "Label at the last point"},
                                    "color": {"type": "string", "description": "Color name or hex code"}
                                },
                                "required": ["kind", "points"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "ellipse"},
                                    "x": {"type": "integer", "description": "Global X of the centre"},
                                    "y": {"type": "integer", "description": "Global Y of the centre"},
                                    "rx": {"type": "integer", "minimum": 1, "maximum": 4000, "description": "Horizontal radius in pixels (at least 4 is drawn)"},
                                    "ry": {"type": "integer", "minimum": 1, "maximum": 4000, "description": "Vertical radius in pixels (default: rx, a circle)"},
                                    "width": {"type": "string", "enum": ["thin", "normal", "thick"], "description": "Stroke width (default: normal)"},
                                    "label": {"type": "string", "description": "Label above the ellipse"},
                                    "color": {"type": "string", "description": "Color name or hex code"}
                                },
                                "required": ["kind", "x", "y", "rx"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "mark"},
                                    "x": {"type": "integer", "description": "Global X of the top-left corner of the box"},
                                    "y": {"type": "integer", "description": "Global Y of the top-left corner of the box"},
                                    "w": {"type": "integer", "minimum": 1, "description": "Width of the box in pixels"},
                                    "h": {"type": "integer", "minimum": 1, "description": "Height of the box in pixels"},
                                    "style": {"type": "string", "enum": ["underline", "strike"], "description": "A line under the box or through its middle (default: underline)"},
                                    "width": {"type": "string", "enum": ["thin", "normal", "thick"], "description": "Stroke width (default: normal)"},
                                    "label": {"type": "string", "description": "Label at the left end of the line"},
                                    "color": {"type": "string", "description": "Color name or hex code"}
                                },
                                "required": ["kind", "x", "y", "w", "h"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"const": "spotlight"},
                                    "x": {"type": "integer", "description": "Global X of the centre (with r) or of the top-left corner of the box (with w and h)"},
                                    "y": {"type": "integer", "description": "Global Y of the centre (with r) or of the top-left corner of the box (with w and h)"},
                                    "r": {"type": "integer", "minimum": 16, "maximum": 4000, "description": "Radius of the lit circle; give r, or w and h"},
                                    "w": {"type": "integer", "minimum": 1, "description": "Width of a box to circle (with h, instead of r)"},
                                    "h": {"type": "integer", "minimum": 1, "description": "Height of a box to circle (with w, instead of r)"}
                                },
                                "required": ["kind", "x", "y"]
                            }
                        ]
                    },
                    "description": "The drawings, each with a kind."
                },
                "clear_existing": {
                    "type": "boolean",
                    "description": "Whether to remove what you drew before first (default: true)."
                },
                "duration": {
                    "type": "number",
                    "description": "Seconds before the drawings disappear. Without a positive duration they go after 30 seconds."
                },
                "effects": {
                    "type": "array",
                    "maxItems": MAX_EFFECTS,
                    "items": {"anyOf": [{"type": "string"}, {"type": "object", "properties": {"kind": {"type": "string"}}, "required": ["kind"]}]},
                    "description": "Optional visual effects such as [\"fade\", \"pulse\"]: strings, or objects like {\"kind\": \"pulse\", ...}."
                }
            },
            "required": ["shapes"]
        }
    },
    {
        "name": "highlight",
        "description": "Draws labelled boxes around larger screen areas such as panels, dialogs or sections.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "regions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "x": {"type": "integer", "description": "Global X of the top-left corner"},
                            "y": {"type": "integer", "description": "Global Y of the top-left corner"},
                            "w": {"type": "integer", "description": "Width in pixels"},
                            "h": {"type": "integer", "description": "Height in pixels"},
                            "label": {"type": "string", "description": "Short label shown above the box"},
                            "color": {"type": "string", "description": "Optional hex color (e.g. '#38BDF8')"}
                        },
                        "required": ["x", "y", "w", "h"]
                    },
                    "description": "Areas to highlight."
                },
                "clear_existing": {
                    "type": "boolean",
                    "description": "Whether to remove existing highlights first (default: true)."
                },
                "duration": {
                    "type": "number",
                    "description": "Seconds before the highlights disappear (default: 8). Without a positive duration they go after 30 seconds."
                }
            },
            "required": ["regions"]
        }
    },
    {
        "name": "caption",
        "description": "Displays a centered status banner ribbon at the top of the user's screen (e.g., displaying your thoughts or search progress).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Message to display in the banner."
                },
                "duration": {
                    "type": "number",
                    "description": "Duration in seconds to show the banner (default: 4.0)."
                }
            },
            "required": ["text"]
        }
    },
    {
        "name": "screenshot",
        "description": "Captures the current desktop surface and returns metadata and the image so vision models can inspect screen elements.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "screen": {
                    "type": "integer",
                    "description": "Monitor index (0 = primary monitor)."
                },
                "scale": {
                    "type": "number",
                    "description": "Downscale factor between 0.1 and 1.0 (default: 1.0)."
                }
            }
        }
    },
    {
        "name": "clear",
        "description": "Removes the markers, highlights and captions this caller drew and stops the pointer's flight if this caller started it; does not change the pointer's thinking or approval state.",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "status",
        "description": "Checks the Shadow Cursor overlay status, virtual screen geometry, and active mode.",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    }
]

def handle_tool_call(name: str, arguments: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Executes a tool call against the Shadow Cursor REST bridge and returns MCP content."""
    if name == "point":
        payload = {
            "x": arguments.get("x", 0),
            "y": arguments.get("y", 0),
            "label": arguments.get("label", ""),
            "duration": float(arguments.get("duration", 3.0)),
        }
        if "color" in arguments:
            payload["color"] = arguments["color"]
        res = bridge_request("cursor", method="POST", payload=payload)
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    elif name == "place_markers":
        payload = {
            "markers": arguments.get("markers", []),
            "clear_existing": arguments.get("clear_existing", True)
        }
        if "duration" in arguments:
            payload["duration"] = float(arguments["duration"])
        if arguments.get("effects") is not None:
            payload["effects"] = arguments["effects"]
        res = bridge_request("cursors", method="POST", payload=payload)
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    elif name == "draw_shapes":
        payload = {
            "shapes": arguments.get("shapes", []),
            "clear_existing": arguments.get("clear_existing", True),
        }
        if "duration" in arguments:
            payload["duration"] = float(arguments["duration"])
        if arguments.get("effects") is not None:
            payload["effects"] = arguments["effects"]
        res = bridge_request("shapes", method="POST", payload=payload)
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    elif name == "highlight":
        payload = {
            "regions": arguments.get("regions", []),
            "clear_existing": arguments.get("clear_existing", True),
            "duration": float(arguments.get("duration", 8.0))
        }
        res = bridge_request("highlight", method="POST", payload=payload)
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    elif name == "caption":
        payload = {
            "text": arguments.get("text", ""),
            "duration": float(arguments.get("duration", 4.0))
        }
        res = bridge_request("caption", method="POST", payload=payload)
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    elif name == "screenshot":
        payload = {
            "screen": arguments.get("screen", 0),
            "scale": float(arguments.get("scale", 1.0))
        }
        res = bridge_request("screenshot", method="POST", payload=payload)
        if res.get("status") == "ok" and "image_base64" in res:
            content = [
                {
                    "type": "text",
                    "text": f"Captured desktop surface: {res.get('width')}x{res.get('height')} px (format: {res.get('format', 'png')})"
                },
                {
                    "type": "image",
                    "data": res["image_base64"],
                    "mimeType": "image/png"
                }
            ]
            return content
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    elif name == "clear":
        res = bridge_request("clear", method="POST")
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    elif name == "status":
        res = bridge_request("status", method="GET")
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    else:
        return [{"type": "text", "text": f"Error: Unknown tool '{name}'"}]

# ---- orchestration mode (#038 O5a) ----------------------------------------------------------

ORCH_CONNECT_RETRY_SEC = 10.0
ORCH_RETRY_INTERVAL_SEC = 0.5
ORCH_HTTP_TIMEOUT_CAP_SEC = 160.0
ORCH_DEFAULT_TIMEOUT_SEC = 30.0


def _tool_specs():
    """src/orchestration/tool_specs.py (standard library only). When this file runs as a script
    its own folder is on sys.path, not the repository root, so the root is added first."""
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    if root not in sys.path:
        sys.path.insert(0, root)
    from src.orchestration import tool_specs
    return tool_specs


def orchestration_env(environ=None) -> Optional[Dict[str, str]]:
    """`{"token", "role", "bridge_url", "engine"}` when SC_AGENT_TOKEN is set, else None (the
    frontline). `engine` is SC_AGENT_ENGINE, or None."""
    environ = os.environ if environ is None else environ
    token = (environ.get("SC_AGENT_TOKEN") or "").strip()
    if not token:
        return None
    return {
        "token": token,
        "role": (environ.get("SC_AGENT_ROLE") or "").strip(),
        "bridge_url": (environ.get("SC_BRIDGE_URL") or "").strip() or BRIDGE_BASE_URL,
        "engine": (environ.get("SC_AGENT_ENGINE") or "").strip() or None,
    }


def orch_tools_list(role: str, engine: Optional[str] = None) -> List[Dict[str, Any]]:
    """The MCP tool list for an agent role on an engine; [] for an unknown role."""
    return _tool_specs().mcp_tool_list(role, engine)


# ---- middle-man mode (#063 MM5a, decision 17) -------------------------------------------------

MIDDLEMAN_ROLE = "middleman"


def _middleman_tools():
    """src/middleman/tools.py (standard library only; the repository root is put on sys.path first,
    as `_tool_specs` does). Imports nothing of orchestration."""
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    if root not in sys.path:
        sys.path.insert(0, root)
    from src.middleman import tools
    return tools


class OrchConnectionError(Exception):
    """The bridge couldn't be reached (refused, reset, unresolvable): the call is retried."""


class OrchTimeout(Exception):
    """The bridge took longer than the call's HTTP timeout: the call may still be running, so it
    is not retried here."""


def urllib_post(url: str, body: Dict[str, Any], headers: Dict[str, str], timeout: float) -> Tuple[int, Dict[str, Any]]:
    """POSTs JSON; returns `(status, parsed body)` for any HTTP answer. Raises OrchConnectionError
    when the bridge can't be reached and OrchTimeout when it doesn't answer in time."""
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers=dict(headers, **{"Content-Type": "application/json"}), method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (socket.timeout, TimeoutError) as e:
        raise OrchTimeout(str(e)) from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise OrchTimeout(str(e.reason)) from None
        raise OrchConnectionError(str(e.reason)) from None
    except (ConnectionError, OSError) as e:
        raise OrchConnectionError(str(e)) from None
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        parsed = {"error": raw.decode("utf-8", errors="replace")[:500]}
    if not isinstance(parsed, dict):
        parsed = {"error": str(parsed)[:500]}
    return status, parsed


def _text(text: str, is_error: bool) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _post_with_retry(
    url: str,
    body: Dict[str, Any],
    headers: Dict[str, str],
    timeout: float,
    *,
    post: Callable[..., Tuple[int, Dict[str, Any]]],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    retry_sec: float,
    name: str,
    log_prefix: str,
    timeout_message: str,
    unreachable_message: str,
) -> Tuple[Optional[Tuple[int, Dict[str, Any]]], Optional[Dict[str, Any]]]:
    """POSTs to the bridge, retrying connection errors until `retry_sec` elapses.
    Returns `((status, reply), None)` on HTTP response or `(None, mcp_error_result)` on failure."""
    deadline = clock() + retry_sec
    while True:
        try:
            return post(url, body, headers, timeout), None
        except OrchTimeout:
            return None, _text(timeout_message, True)
        except OrchConnectionError as e:
            if clock() >= deadline:
                log(f"{log_prefix}: {name} couldn't reach the bridge: {e}")
                return None, _text(unreachable_message, True)
            sleep(ORCH_RETRY_INTERVAL_SEC)


def orch_call(
    name: str,
    arguments: Optional[Dict[str, Any]],
    *,
    token: str,
    bridge_url: str,
    post: Callable[..., Tuple[int, Dict[str, Any]]] = urllib_post,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    retry_sec: float = ORCH_CONNECT_RETRY_SEC,
) -> Dict[str, Any]:
    """One orchestration `tools/call`: returns the MCP result (`content`, `isError`)."""
    args = dict(arguments or {})
    request_id = args.pop("request_id", None)
    if not isinstance(request_id, str) or not request_id.strip():
        request_id = uuid.uuid4().hex
    spec = _tool_specs().get_spec(name)
    base = float(spec.timeout_sec) if spec is not None else ORCH_DEFAULT_TIMEOUT_SEC
    timeout = min(base + 10.0, ORCH_HTTP_TIMEOUT_CAP_SEC)
    url = f"{bridge_url.rstrip('/')}/orch/call"
    body = {"tool": name, "args": args, "request_id": request_id}
    headers = {"Authorization": f"Bearer {token}"}

    response, err = _post_with_retry(
        url,
        body,
        headers,
        timeout,
        post=post,
        sleep=sleep,
        clock=clock,
        retry_sec=retry_sec,
        name=name,
        log_prefix="orchestration",
        timeout_message=(
            f"The Shadow Cursor app didn't answer {name} within {timeout:g} s; the call may "
            f"still complete. Retry with request_id {request_id!r} to get its result without "
            "doing it twice."
        ),
        unreachable_message=(
            f"Couldn't reach the Shadow Cursor app for {name} (request_id {request_id!r}). "
            f"Retry the call with request_id {request_id!r}: if it was already carried out, "
            "you get its result without doing it twice."
        ),
    )
    if err is not None:
        return err
    assert response is not None
    status, reply = response

    if status == 200 and reply.get("ok"):
        return _text(json.dumps(reply.get("result", {}), indent=2, ensure_ascii=False), False)
    message = reply.get("error") or reply.get("detail") or f"HTTP {status}"
    if not isinstance(message, str):
        message = json.dumps(message, ensure_ascii=False)
    details = []
    if reply.get("field"):
        details.append(f"field: {reply['field']}")
    if reply.get("role"):
        details.append(f"role: {reply['role']}")
    if status == 504:
        details.append(f"request_id: {request_id}; retry with it to get the result without doing it twice")
    suffix = f" ({'; '.join(details)})" if details else ""
    return _text(f"{name} failed with HTTP {status}: {message}{suffix}", True)


def mm_call(
    name: str,
    arguments: Optional[Dict[str, Any]],
    *,
    token: str,
    bridge_url: str,
    post: Callable[..., Tuple[int, Dict[str, Any]]] = urllib_post,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    retry_sec: float = ORCH_CONNECT_RETRY_SEC,
) -> Dict[str, Any]:
    """One middle-man `tools/call` to `/mm/call`: returns the MCP result (`content`, `isError`)."""
    args = dict(arguments or {})
    spec = _middleman_tools().get_spec(name)
    base = float(spec.timeout_sec) if spec is not None else ORCH_DEFAULT_TIMEOUT_SEC
    timeout = min(base + 10.0, ORCH_HTTP_TIMEOUT_CAP_SEC)
    url = f"{bridge_url.rstrip('/')}/mm/call"
    body = {"tool": name, "args": args}
    headers = {"Authorization": f"Bearer {token}"}

    response, err = _post_with_retry(
        url,
        body,
        headers,
        timeout,
        post=post,
        sleep=sleep,
        clock=clock,
        retry_sec=retry_sec,
        name=name,
        log_prefix="middleman",
        timeout_message=f"The Shadow Cursor app didn't answer {name} within {timeout:g} s. The call timed out.",
        unreachable_message=f"Couldn't reach the Shadow Cursor app for {name}. Try the call again.",
    )
    if err is not None:
        return err
    assert response is not None
    status, reply = response

    if status == 200 and reply.get("ok"):
        res = reply.get("result", {})
        if isinstance(res, dict) and "image_base64" in res:
            if name == "read_artifact" or res.get("kind") == "figure":
                meta_and_spec = {
                    k: v for k, v in res.items()
                    if k not in ("image_base64", "mime_type")
                }
                title = res.get("title") or res.get("artifact_id") or "figure"
                version = res.get("version")
                ver_part = f" v{version}" if version is not None else ""
                caption = f"Rendered figure '{title}'{ver_part}."
                return {
                    "content": [
                        {
                            "type": "image",
                            "data": res["image_base64"],
                            "mimeType": res.get("mime_type", "image/png"),
                        },
                        {
                            "type": "text",
                            "text": f"{caption}\n{json.dumps(meta_and_spec, ensure_ascii=False)}",
                        },
                    ],
                    "isError": False,
                }
            return {
                "content": [
                    {
                        "type": "image",
                        "data": res["image_base64"],
                        "mimeType": res.get("mime_type", "image/jpeg"),
                    },
                    {
                        "type": "text",
                        "text": f"Screenshot of the monitor under the mouse, {res.get('width')}×{res.get('height')} pixels. Point with pixel coordinates in this image.",
                    },
                ],
                "isError": False,
            }
        if isinstance(res, dict) and name == "look" and "path" in res:
            return _text(f"Screenshot saved. Open it with view_file: {res['path']}", False)
        # Compact, not indented: `src/middleman/files.py` counts RESULT_MAX_CHARS on this form (the default
        # separators), so what the model receives is at most the cap. Only this role: the orchestration
        # and overlay modes keep the indented form byte for byte.
        return _text(json.dumps(res, ensure_ascii=False), False)
    message = reply.get("error") or reply.get("detail") or f"HTTP {status}"
    if not isinstance(message, str):
        message = json.dumps(message, ensure_ascii=False)
    suffix = f" (field: {reply['field']})" if reply.get("field") else ""
    if status == 504:
        return _text(f"{name} timed out in the Shadow Cursor app.", True)
    return _text(f"{name} failed with HTTP {status}: {message}{suffix}", True)


def list_tools(orch: Optional[Dict[str, str]]) -> List[Dict[str, Any]]:
    """`tools/list`: the overlay tools, or in orchestration mode the agent role's tools only."""
    if orch is None:
        return TOOLS_LIST
    if orch["role"] == MIDDLEMAN_ROLE:
        return _middleman_tools().mcp_tool_list(orch.get("engine"))
    return orch_tools_list(orch["role"], orch.get("engine"))


def call_tool(orch: Optional[Dict[str, str]], name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """`tools/call`: the MCP result (`content`, `isError`)."""
    if orch is None:
        return {"content": handle_tool_call(name, arguments), "isError": False}
    if orch["role"] == MIDDLEMAN_ROLE:
        return mm_call(name, arguments, token=orch["token"], bridge_url=orch["bridge_url"])
    return orch_call(name, arguments, token=orch["token"], bridge_url=orch["bridge_url"])


def send_response(response: Dict[str, Any]):
    """Serializes and sends a JSON-RPC response over stdout."""
    raw = json.dumps(response, ensure_ascii=False)
    sys.stdout.write(raw + "\n")
    sys.stdout.flush()

def main():
    orch = orchestration_env()
    if orch is None:
        log("Shadow Cursor MCP Server started on stdio.")
    else:
        log(f"Shadow Cursor MCP Server started on stdio (orchestration tools, role {orch['role'] or 'none'}).")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            log(f"Invalid JSON received: {line[:100]}... Error: {e}")
            send_response({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"}
            })
            continue

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {})

        # 1. initialize
        if method == "initialize":
            send_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {
                        "tools": {}
                    },
                    "serverInfo": {
                        "name": "shadow-cursor",
                        "version": src.__version__
                    }
                }
            })

        # 2. notifications/initialized
        elif method == "notifications/initialized":
            log("Client initialized connection.")

        # 3. ping
        elif method == "ping":
            send_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {}
            })

        # 4. tools/list
        elif method == "tools/list":
            send_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": list_tools(orch)
                }
            })

        # 5. tools/call
        elif method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments", {})
            try:
                send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": call_tool(orch, tool_name, tool_args)
                })
            except Exception as e:
                log(f"Error handling tool '{tool_name}': {e}")
                send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Tool execution failed: {str(e)}"}],
                        "isError": True
                    }
                })

        # Unknown method
        else:
            if req_id is not None:
                send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": f"Method '{method}' not found"
                    }
                })

if __name__ == "__main__":
    main()
