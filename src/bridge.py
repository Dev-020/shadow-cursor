"""
FastAPI Local HTTP Bridge for Shadow Cursor.
Listens on 127.0.0.1:32123 to receive commands from AI agents.

The overlay routes (/cursor, /highlight, ...) put a command on `cmd_queue` and return; they
require the `X-Shadow-Token` header (#041), compared with `secrets.compare_digest` against the
per-startup token written to `%LOCALAPPDATA%\\ShadowCursor\\bridge_token` (or `SC_BRIDGE_TOKEN`).
The orchestration routes (#038 O5a, decision 4) return real results:

- `GET /orch/tools`: the caller's tools (name, description, input schema);
- `POST /orch/call` with `{"tool", "args", "request_id"}`.

Both read `Authorization: Bearer <agent token>` and answer 503 when no `ToolService` is attached
("orchestration isn't running"), 401 for a missing or unknown token, 403 for a tool outside the
caller's role, 404 for an unknown tool and 422 for invalid arguments (with the field). A call
runs on the ToolService's executor; the route waits `min(spec.timeout_sec + 5,
tool_call_hard_cap_sec)` and answers 504 `{"error": "timed out", "request_id"}` past it (the call
may still finish, and its request id then replays its result). Otherwise 200 `{"ok": true,
"result": {...}}` -- a refusal is a result, not an HTTP error.

The middle-man's routes (#063 MM5a, decision 15) mirror them for its own tool service and tokens:
`GET /mm/tools` and `POST /mm/call` (503 with no `MiddlemanToolService`; see `_add_middleman_routes`).
"""

import logging
import os
import queue
import secrets
import subprocess
import tempfile
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Annotated, Any, Callable, Dict, List, Literal, Mapping, Optional, Tuple, Union
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError
import math

from fastapi import FastAPI, BackgroundTasks, Body, Header, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import uvicorn

import src
from src.config import BRIDGE_TOKEN_ENV, BRIDGE_TOKEN_HEADER, MAX_EFFECTS, VISUAL_CONFIG, bridge_token_path
from src.overlay.drawing.commands import put_owned
from src.overlay.drawing.model import Owner
from src.screen_capture import capture_screen
from src.theme import COLOR_AGENT_BLUE, COLOR_DRAWING_POINTER
from src.bounds import Rect, clamp_point, clamp_region, monitor_rects_or_empty
from src.win32_window import get_monitor_rects, get_virtual_screen_geometry

def _reject_bool_and_str(value: Any) -> Any:
    """Refuse booleans and strings where an integer is expected; whole-number floats still coerce."""
    if isinstance(value, bool):
        raise ValueError("must be an integer, not a boolean")
    if isinstance(value, str):
        raise PydanticCustomError("int_parsing", "Input should be a valid integer, not a string")
    return value


_StrictIntLike = BeforeValidator(_reject_bool_and_str)
Int32 = Annotated[int, _StrictIntLike, Field(ge=-2**31, le=2**31 - 1)]
PositiveInt32 = Annotated[int, _StrictIntLike, Field(gt=0, le=2**31 - 1)]

class _Payload(BaseModel):
    """Base of every payload model (#081 A1b, plan D14): NaN and the infinities are a 422, and a
    `null` means the same as leaving the field out (the default applies; a required field sent as
    `null` is a 422)."""
    model_config = ConfigDict(allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value is not None}
        return data


def _check_finite(val: Any) -> None:
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError("non-finite numbers are not allowed")
    if isinstance(val, dict):
        for v in val.values():
            _check_finite(v)
    elif isinstance(val, (list, tuple)):
        for v in val:
            _check_finite(v)


def _validate_effects_list(v: Any) -> Any:
    if v is not None:
        _check_finite(v)
    return v


def _without_none(command: Dict[str, Any]) -> Dict[str, Any]:
    """`command` without the keys whose value is None, at the top level and inside each marker and
    region (a field with no default, like `/cursor_state`'s `elapsed`, is None when omitted)."""
    cleaned = {key: value for key, value in command.items() if value is not None}
    for key in ("markers", "regions", "shapes"):
        if isinstance(cleaned.get(key), list):
            cleaned[key] = [{k: v for k, v in item.items() if v is not None} for item in cleaned[key]]
    if isinstance(cleaned.get("effects"), list):
        cleaned["effects"] = [
            {k: v for k, v in item.items() if v is not None} if isinstance(item, dict) else item
            for item in cleaned["effects"]
        ]
    return cleaned


def _finite_json(value: Any) -> Any:
    """`value` with every NaN or infinity turned into its name as text, so it can be sent as JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_json(item) for item in value]
    return value


def _outside_lifetime(duration: Optional[float]) -> float:
    """A bridge drawing's lifetime: the caller's if positive, else the 30 s outside default (D12)."""
    if duration is None or duration <= 0:
        return VISUAL_CONFIG.outside_default_lifetime_sec
    return duration


class CursorPayload(_Payload):
    x: Int32 = Field(..., description="Target X coordinate")
    y: Int32 = Field(..., description="Target Y coordinate")
    label: Optional[str] = Field(None, description="Text for the speech bubble")
    screen: Optional[Int32] = Field(0, description="Screen index")
    duration: Optional[float] = Field(3.0, description="Dwell hold duration in seconds")
    color: Optional[str] = Field(COLOR_AGENT_BLUE.upper(), description="Hex color for pointer/accent")

class MarkerItem(_Payload):
    x: Int32
    y: Int32
    label: Optional[str] = ""
    color: Optional[str] = COLOR_DRAWING_POINTER.upper()

class MultiCursorPayload(_Payload):
    markers: List[MarkerItem]
    clear_existing: Optional[bool] = True
    duration: Optional[float] = Field(None, description="Seconds before the markers disappear; without a positive duration they go after 30 seconds")
    effects: Optional[List[Union[str, Dict[str, Any]]]] = Field(None, max_length=MAX_EFFECTS)

    @field_validator("effects")
    @classmethod
    def _validate_effects(cls, v):
        return _validate_effects_list(v)

class HighlightRegionItem(_Payload):
    x: Int32
    y: Int32
    w: Int32
    h: Int32
    label: Optional[str] = ""
    color: Optional[str] = None

class HighlightPayload(_Payload):
    regions: List[HighlightRegionItem]
    clear_existing: Optional[bool] = True
    duration: Optional[float] = Field(8.0, description="Seconds before the highlights disappear (default 8); without a positive duration they go after 30 seconds")
    effects: Optional[List[Union[str, Dict[str, Any]]]] = Field(None, max_length=MAX_EFFECTS)

    @field_validator("effects")
    @classmethod
    def _validate_effects(cls, v):
        return _validate_effects_list(v)

class MarkerShape(_Payload):
    kind: Literal["marker"]
    x: Int32
    y: Int32
    label: Optional[str] = ""
    color: Optional[str] = COLOR_DRAWING_POINTER.upper()


class HighlightShape(_Payload):
    kind: Literal["highlight"]
    x: Int32
    y: Int32
    w: PositiveInt32
    h: PositiveInt32
    label: Optional[str] = ""
    color: Optional[str] = None


class NoteShape(_Payload):
    kind: Literal["note"]
    x: Int32
    y: Int32
    text: str = Field(..., max_length=2000)
    color: Optional[str] = None
    style: Literal["auto", "outline", "plate"] = "auto"


Point = Tuple[Int32, Int32]
StrokeWidth = Literal["thin", "normal", "thick"]
Heads = Literal["none", "start", "end", "both"]


class LineShape(_Payload):
    """A line between two points, with a head at neither, either or both ends (#068 P1)."""
    model_config = ConfigDict(allow_inf_nan=False, populate_by_name=True)
    kind: Literal["line"]
    from_: Point = Field(..., alias="from")
    to: Point
    heads: Optional[Heads] = None
    width: StrokeWidth = "normal"
    label: Optional[str] = ""
    color: Optional[str] = None

    @model_validator(mode="after")
    def _distinct_ends(self):
        if self.from_ == self.to:
            raise ValueError("a line needs two distinct ends: 'from' and 'to' are the same point")
        return self


class ArrowShape(LineShape):
    """A line whose heads default to "end"."""
    kind: Literal["arrow"]  # type: ignore[assignment]


class PathShape(_Payload):
    """2 to `max_points_per_path` points: a polyline, a polygon when closed (or ending where it started), a curve when smooth."""
    kind: Literal["path"]
    points: List[Point] = Field(..., min_length=2, max_length=VISUAL_CONFIG.max_points_per_path)
    closed: bool = False
    smooth: bool = False
    width: StrokeWidth = "normal"
    label: Optional[str] = ""
    color: Optional[str] = None

    @model_validator(mode="after")
    def _distinct_points(self):
        if len({tuple(p) for p in self.points}) < 2:
            raise ValueError("a path needs at least two distinct points")
        return self


Radius = Annotated[int, _StrictIntLike, Field(gt=0, le=4000)]


class EllipseShape(_Payload):
    """An ellipse (a circle when `ry` is left out) around the centre `x`, `y` (#068 P2)."""
    kind: Literal["ellipse"]
    x: Int32
    y: Int32
    rx: Radius
    ry: Optional[Radius] = None
    width: StrokeWidth = "normal"
    label: Optional[str] = ""
    color: Optional[str] = None


class MarkShape(_Payload):
    """An underline or strike-through on the box `x`, `y`, `w`, `h` (#068 P2)."""
    kind: Literal["mark"]
    x: Int32
    y: Int32
    w: PositiveInt32
    h: PositiveInt32
    style: Literal["underline", "strike"] = "underline"
    width: StrokeWidth = "normal"
    label: Optional[str] = ""
    color: Optional[str] = None


class SpotlightShape(_Payload):
    """Dims the screen except a circle: the centre `x`, `y` with a radius `r` (16 to 4000), or a box
    `x`, `y`, `w`, `h` it circles (#068 P2)."""
    kind: Literal["spotlight"]
    x: Int32
    y: Int32
    r: Optional[Annotated[int, _StrictIntLike, Field(ge=16, le=4000)]] = None
    w: Optional[PositiveInt32] = None
    h: Optional[PositiveInt32] = None

    @model_validator(mode="after")
    def _radius_or_box(self):
        if self.r is None and (self.w is None or self.h is None):
            raise ValueError("a spotlight needs 'r', or both 'w' and 'h'")
        return self


Shape = Annotated[Union[MarkerShape, HighlightShape, NoteShape, LineShape, ArrowShape, PathShape,
                        EllipseShape, MarkShape, SpotlightShape],
                  Field(discriminator="kind")]


class ShapesPayload(_Payload):
    shapes: List[Shape] = Field(..., max_length=VISUAL_CONFIG.max_items_per_command)
    clear_existing: Optional[bool] = True
    duration: Optional[float] = Field(None, description="Seconds before the drawings disappear; without a positive duration they go after 30 seconds")
    effects: Optional[List[Union[str, Dict[str, Any]]]] = Field(None, max_length=MAX_EFFECTS)

    @field_validator("effects")
    @classmethod
    def _validate_effects(cls, v):
        return _validate_effects_list(v)


def _clamp_stroke(shape: Union[LineShape, PathShape], item: Dict[str, Any], monitors: List[Rect]):
    """Clamps every point of a line or path onto the monitors, writing them into `item` as lists.
    Returns (moved, requested, placed) for the `adjusted` entry."""
    if isinstance(shape, PathShape):
        requested_points = [list(p) for p in shape.points]
        placed_points = []
        moved = False
        for x, y in shape.points:
            cx, cy, did_move = clamp_point(x, y, monitors)
            placed_points.append([cx, cy])
            moved = moved or did_move
        item["points"] = placed_points
        return moved, {"points": requested_points}, {"points": placed_points}
    sx, sy, moved_start = clamp_point(shape.from_[0], shape.from_[1], monitors)
    ex, ey, moved_end = clamp_point(shape.to[0], shape.to[1], monitors)
    item["from"], item["to"] = [sx, sy], [ex, ey]
    return (moved_start or moved_end,
            {"from": list(shape.from_), "to": list(shape.to)},
            {"from": [sx, sy], "to": [ex, ey]})


class CaptionPayload(_Payload):
    text: str
    duration: Optional[float] = 4.0
    effects: Optional[List[Union[str, Dict[str, Any]]]] = Field(None, max_length=MAX_EFFECTS)

    @field_validator("effects")
    @classmethod
    def _validate_effects(cls, v):
        return _validate_effects_list(v)

class CursorStatePayload(_Payload):
    state: str = Field(..., description="Visual pointer state: idle, thinking, run_active, approval_waiting")
    elapsed: Optional[float] = Field(None, description="Elapsed seconds for thinking spinner")
    badge_text: Optional[str] = Field("Approval waiting", description="Text on approval waiting badge")

class ScreenshotPayload(_Payload):
    screen: Optional[Int32] = 0
    scale: Optional[float] = 1.0

_log = logging.getLogger(__name__)


def _bearer(authorization: Optional[str]) -> Optional[str]:
    """The token of an `Authorization: Bearer <token>` header, or None."""
    if not authorization or not isinstance(authorization, str):
        return None
    scheme, _, token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _error(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": message, **extra})


_UNSET_TOKEN = object()

try:
    import pywintypes
    _BRIDGE_TOKEN_ERRORS: Tuple[type[BaseException], ...] = (
        subprocess.CalledProcessError,
        OSError,
        pywintypes.error,
    )
except ImportError:
    _BRIDGE_TOKEN_ERRORS = (subprocess.CalledProcessError, OSError)


_SESSION_EXEMPT_PATHS = frozenset({"/orch/tools", "/orch/call", "/mm/tools", "/mm/call"})


def _current_user_sid() -> str:
    """Returns the current process user's Windows SID string (e.g. `S-1-5-21-...`)."""
    import win32api
    import win32security

    tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(tok, win32security.TokenUser)
        return win32security.ConvertSidToStringSid(sid)
    finally:
        win32api.CloseHandle(tok)


def _icacls_exe() -> str:
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "icacls.exe")


def _set_owner_only_acl(path: str) -> None:
    """Restricts `path` so only the current user can read or write it (#041)."""
    if os.name == "nt":
        sid = _current_user_sid()
        subprocess.run(
            [_icacls_exe(), path, "/inheritance:r", "/grant:r", f"*{sid}:F"],
            check=True,
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        os.chmod(path, 0o600)


def write_bridge_token(token: Optional[str] = None, path: Optional[str] = None) -> str:
    """Generates (or writes) the bridge token to `path` (default `%LOCALAPPDATA%\\ShadowCursor\\bridge_token`)
    with owner-only permissions, and returns the token. Never logs the token."""
    value = token if token is not None else secrets.token_urlsafe(32)
    if not isinstance(value, str) or not value:
        raise ValueError("bridge token must be a non-empty string")
    target = path or bridge_token_path()
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="bridge_token.", suffix=".tmp", dir=folder)
    try:
        os.close(fd)
        _set_owner_only_acl(tmp)
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(value + "\n")
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return value


def init_bridge_token() -> str:
    """Creates a fresh startup bridge token and writes it with owner-only ACL.

    Never exports `SC_BRIDGE_TOKEN` into `os.environ` (child processes must not inherit it).
    If writing the protected file fails, keeps the token in memory only, writes no unprotected
    file, and logs one warning so the app still starts (#041)."""
    token = secrets.token_urlsafe(32)
    try:
        write_bridge_token(token=token)
    except _BRIDGE_TOKEN_ERRORS as exc:
        detail = (getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or str(exc)).strip()
        logging.getLogger(__name__).warning(
            "Could not write protected bridge token file (%s); keeping token in memory only "
            "(external clients refused until next clean start).",
            detail,
        )
    return token


def read_bridge_token(
    environ: Optional[Mapping[str, str]] = None,
    path: Optional[str] = None,
) -> Optional[str]:
    """Reads the bridge token from `SC_BRIDGE_TOKEN`, falling back to the token file."""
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


def create_bridge_app(
    cmd_queue: queue.Queue,
    monitor_source: Callable[[], List[Rect]] = get_monitor_rects,
    tools: Any = None,
    middleman_tools: Any = None,
    bridge_token: Any = _UNSET_TOKEN,
) -> FastAPI:
    """monitor_source returns monitor rectangles; coordinates outside every monitor are clamped (backlog #014).
    `tools` is the orchestration `ToolService` (#038 O5a), or None while orchestration isn't running.
    `middleman_tools` is the middle-man's `MiddlemanToolService` (#063 MM5a), or None without one.
    `bridge_token` is the shared secret required in `X-Shadow-Token` for all non-session routes;
    omitting it generates a random token (so auth is on by default), and `None` disables the check
    only for direct unit tests."""
    if bridge_token is _UNSET_TOKEN:
        expected_token: Optional[str] = secrets.token_urlsafe(32)
    elif bridge_token is None:
        expected_token = None
    else:
        if not isinstance(bridge_token, str) or not bridge_token:
            raise ValueError("bridge_token must be a non-empty string or None")
        expected_token = bridge_token

    app = FastAPI(title="Shadow Cursor Bridge", version=src.__version__)
    app.state.bridge_token = expected_token

    @app.middleware("http")
    async def require_bridge_token(request: Request, call_next):
        if expected_token is not None:
            if request.url.path not in _SESSION_EXEMPT_PATHS:
                provided = request.headers.get(BRIDGE_TOKEN_HEADER)
                if not provided or not secrets.compare_digest(
                    provided.encode("utf-8"), expected_token.encode("utf-8")
                ):
                    return _error(401, "missing or invalid bridge token")
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    def validation_failed(_request, exc: RequestValidationError):
        # FastAPI's own handler echoes the offending input back, and a NaN or an infinity (which
        # the payload models now reject) cannot be sent as JSON: the 422 itself would be a 500.
        return JSONResponse(status_code=422, content={"detail": _finite_json(jsonable_encoder(exc.errors()))})

    _add_orchestration_routes(app, tools)
    _add_middleman_routes(app, middleman_tools)

    @app.get("/status")
    def get_status():
        vx, vy, vw, vh = get_virtual_screen_geometry()
        return {
            "status": "online",
            "mode": "ready",
            "virtual_screen": {
                "x": vx, "y": vy, "width": vw, "height": vh
            },
            "version": src.__version__
        }

    @app.post("/cursor")
    def post_cursor(payload: CursorPayload):
        x, y, adjusted = clamp_point(payload.x, payload.y, monitor_rects_or_empty(monitor_source))
        cmd = {
            "action": "cursor",
            "x": x,
            "y": y,
            "label": payload.label or "",
            "screen": payload.screen,
            "duration": payload.duration,
            "color": payload.color
        }
        put_owned(cmd_queue, Owner.OUTSIDE, _without_none(cmd))
        response = {"status": "ok", "action": "cursor_dispatched", "target": {"x": x, "y": y}, "adjusted": adjusted}
        if adjusted:
            response["requested"] = {"x": payload.x, "y": payload.y}
            response["note"] = "Target was outside every monitor and was moved to the nearest visible point."
        return response

    @app.post("/cursors")
    def post_cursors(payload: MultiCursorPayload):
        monitors = monitor_rects_or_empty(monitor_source)
        markers, adjusted = [], []
        for index, marker in enumerate(payload.markers):
            item = marker.model_dump()
            item["x"], item["y"], moved = clamp_point(marker.x, marker.y, monitors)
            if moved:
                adjusted.append({"index": index, "requested": {"x": marker.x, "y": marker.y}, "placed": {"x": item["x"], "y": item["y"]}})
            markers.append(item)
        cmd = {
            "action": "cursors",
            "markers": markers,
            "clear_existing": payload.clear_existing,
            "duration": _outside_lifetime(payload.duration),
            "effects": payload.effects,
        }
        put_owned(cmd_queue, Owner.OUTSIDE, _without_none(cmd))
        return {"status": "ok", "action": "markers_placed", "count": len(payload.markers), "adjusted": adjusted}

    @app.post("/highlight")
    def post_highlight(payload: HighlightPayload):
        monitors = monitor_rects_or_empty(monitor_source)
        regions, adjusted = [], []
        for index, region in enumerate(payload.regions):
            item = region.model_dump()
            item["x"], item["y"], item["w"], item["h"], moved = clamp_region(region.x, region.y, region.w, region.h, monitors)
            if moved:
                adjusted.append({"index": index,
                                 "requested": {"x": region.x, "y": region.y, "w": region.w, "h": region.h},
                                 "placed": {"x": item["x"], "y": item["y"], "w": item["w"], "h": item["h"]}})
            regions.append(item)
        cmd = {
            "action": "highlight",
            "regions": regions,
            "clear_existing": payload.clear_existing,
            "duration": _outside_lifetime(payload.duration),
            "effects": payload.effects,
        }
        put_owned(cmd_queue, Owner.OUTSIDE, _without_none(cmd))
        return {"status": "ok", "action": "highlights_placed", "count": len(payload.regions), "adjusted": adjusted}

    @app.post("/shapes")
    def post_shapes(payload: ShapesPayload):
        monitors = monitor_rects_or_empty(monitor_source)
        shapes, adjusted = [], []
        for index, shape in enumerate(payload.shapes):
            item = shape.model_dump()
            if isinstance(shape, HighlightShape):
                item["x"], item["y"], item["w"], item["h"], moved = clamp_region(shape.x, shape.y, shape.w, shape.h, monitors)
                placed = {"x": item["x"], "y": item["y"], "w": item["w"], "h": item["h"]}
                requested = {"x": shape.x, "y": shape.y, "w": shape.w, "h": shape.h}
            elif isinstance(shape, (LineShape, PathShape)):
                item = shape.model_dump(by_alias=True)
                moved, requested, placed = _clamp_stroke(shape, item, monitors)
            elif isinstance(shape, MarkShape) or (isinstance(shape, SpotlightShape) and shape.r is None):
                item["x"], item["y"], item["w"], item["h"], moved = clamp_region(shape.x, shape.y, shape.w, shape.h, monitors)
                placed = {"x": item["x"], "y": item["y"], "w": item["w"], "h": item["h"]}
                requested = {"x": shape.x, "y": shape.y, "w": shape.w, "h": shape.h}
            else:
                item["x"], item["y"], moved = clamp_point(shape.x, shape.y, monitors)
                placed = {"x": item["x"], "y": item["y"]}
                requested = {"x": shape.x, "y": shape.y}
            if moved:
                adjusted.append({"index": index, "requested": requested, "placed": placed})
            shapes.append(item)
        cmd = {
            "action": "shapes",
            "shapes": shapes,
            "clear_existing": payload.clear_existing,
            "duration": _outside_lifetime(payload.duration),
            "effects": payload.effects,
        }
        put_owned(cmd_queue, Owner.OUTSIDE, _without_none(cmd))
        return {"status": "ok", "action": "shapes_placed", "count": len(payload.shapes), "adjusted": adjusted}

    @app.post("/caption")
    def post_caption(payload: CaptionPayload):
        cmd = {
            "action": "caption",
            "text": payload.text,
            "duration": _outside_lifetime(payload.duration),
            "effects": payload.effects,
        }
        put_owned(cmd_queue, Owner.OUTSIDE, _without_none(cmd))
        return {"status": "ok", "caption": payload.text}

    @app.post("/clear")
    def post_clear():
        put_owned(cmd_queue, Owner.OUTSIDE, {"action": "clear"})
        return {"status": "ok", "action": "cleared"}

    @app.post("/state")
    @app.post("/cursor_state")
    def post_cursor_state(payload: CursorStatePayload):
        cmd = {
            "action": "cursor_state",
            "state": payload.state,
            "elapsed": payload.elapsed,
            "badge_text": payload.badge_text,
        }
        put_owned(cmd_queue, Owner.OUTSIDE, _without_none(cmd))
        return {"status": "ok", "action": "state_updated", "state": payload.state}

    @app.post("/screenshot")
    def post_screenshot(payload: Optional[ScreenshotPayload] = None):
        screen_idx = payload.screen if payload else 0
        scale = payload.scale if payload else 1.0
        return capture_screen(monitor_idx=screen_idx, scale=scale)

    return app

def _add_orchestration_routes(app: FastAPI, tools: Any) -> None:
    """The /orch/* routes (#038 O5a, decision 4). No O5a tool is Qt-bound: nothing here goes
    through `cmd_queue`. Without a ToolService (the frontline) nothing of orchestration is
    imported, and both routes answer 503."""
    if tools is not None:
        from src.orchestration.mcp_tools import ToolError  # Qt-free
    else:
        class ToolError(Exception):  # never raised: no ToolService, no call
            status = 500

            def body(self):
                return {"ok": False, "error": str(self)}

    @app.get("/orch/tools")
    def orch_tools(authorization: Optional[str] = Header(None)):
        if tools is None:
            return _error(503, "orchestration isn't running")
        token = _bearer(authorization)
        if token is None:
            return _error(401, "missing agent token (Authorization: Bearer <token>)")
        future = tools.submit(tools.tools_for, token)
        try:
            specs = future.result(timeout=tools.wait_sec(None))
        except ToolError as e:
            return JSONResponse(status_code=e.status, content=e.body())
        except FutureTimeout:
            return _error(504, "timed out")
        return {
            "ok": True,
            "tools": [
                {"name": s.name, "description": s.description, "inputSchema": s.input_schema}
                for s in specs
            ],
        }

    @app.post("/orch/call")
    def orch_call(body: Dict[str, Any] = Body(...), authorization: Optional[str] = Header(None)):
        if tools is None:
            return _error(503, "orchestration isn't running")
        token = _bearer(authorization)
        if token is None:
            return _error(401, "missing agent token (Authorization: Bearer <token>)")
        tool = body.get("tool")
        if not isinstance(tool, str) or not tool:
            return _error(422, "the body needs a tool name", field="tool")
        args = body.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _error(422, "args must be a JSON object", field="args")
        request_id = body.get("request_id")
        if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
            return _error(422, "request_id must be a non-empty string", field="request_id")
        # #038 O5a fix step F (N2): the id the call runs under, resolved once -- the body's, else
        # the one in args (ToolService.call takes either) -- so a 504 names the id to retry with.
        effective_id = request_id
        if effective_id is None and isinstance(args.get("request_id"), str) and args["request_id"].strip():
            effective_id = args["request_id"]
        future, wait = tools.start_call(token, tool, args, request_id)
        try:
            result = future.result(timeout=wait)
        except ToolError as e:
            return JSONResponse(status_code=e.status, content=e.body())
        except FutureTimeout:
            return _error(504, "timed out", request_id=effective_id)
        except Exception as e:  # noqa: BLE001 -- a handler bug: logged, never a token in the text
            _log.exception("bridge: /orch/call %s raised", tool)
            return _error(500, f"the {tool} tool failed: {type(e).__name__}")
        return {"ok": True, "result": result}


def _add_middleman_routes(app: FastAPI, service: Any) -> None:
    """The /mm/* routes (#063 MM5a, decision 15), a mirror of /orch/* for the middle-man's own tool
    service: its own tokens, its own catalogue, no state shared with orchestration. Without a service
    nothing of the middle-man is imported and both routes answer 503. `body.request_id` is accepted and
    ignored (decision 7). Statuses: 503 no service; 401 a missing, unknown or closed token (also after
    shutdown); 404 an unknown tool; 403 a tool the caller's engine doesn't have; 422 invalid arguments
    (with the field); 504 past the wait; 500 a handler that raised (the tool name and the exception's
    type only); 200 `{"ok": true, "result": {...}}` otherwise, a refusal being a result."""
    if service is not None:
        from src.middleman.service import ToolError  # Qt-free, no orchestration
    else:
        class ToolError(Exception):  # never raised: no service, no call
            status = 500

            def body(self):
                return {"ok": False, "error": str(self)}

    @app.get("/mm/tools")
    def mm_tools(authorization: Optional[str] = Header(None)):
        if service is None:
            return _error(503, "the middle-man's tools aren't running")
        token = _bearer(authorization)
        if token is None:
            return _error(401, "missing token (Authorization: Bearer <token>)")
        future = service.submit(service.tools_for, token)
        try:
            specs = future.result(timeout=service.wait_sec(None))
        except ToolError as e:
            return JSONResponse(status_code=e.status, content=e.body())
        except FutureTimeout:
            return _error(504, "timed out")
        return {
            "ok": True,
            "tools": [
                {"name": s.name, "description": s.description, "inputSchema": s.input_schema}
                for s in specs
            ],
        }

    @app.post("/mm/call")
    def mm_call(body: Dict[str, Any] = Body(...), authorization: Optional[str] = Header(None)):
        if service is None:
            return _error(503, "the middle-man's tools aren't running")
        token = _bearer(authorization)
        if token is None:
            return _error(401, "missing token (Authorization: Bearer <token>)")
        tool = body.get("tool")
        if not isinstance(tool, str) or not tool:
            return _error(422, "the body needs a tool name", field="tool")
        args = body.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _error(422, "args must be a JSON object", field="args")
        future, wait = service.start_call(token, tool, args)  # body.request_id: accepted, ignored
        try:
            result = future.result(timeout=wait)
        except ToolError as e:
            return JSONResponse(status_code=e.status, content=e.body())
        except FutureTimeout:
            return _error(504, "timed out")
        except Exception as e:  # noqa: BLE001 -- a handler bug: logged, never a token in the text
            _log.exception("bridge: /mm/call %s raised", tool)
            return _error(500, f"the {tool} tool failed: {type(e).__name__}")
        return {"ok": True, "result": result}


def run_bridge_server(
    cmd_queue: queue.Queue, host: str = "127.0.0.1", port: int = 32123, tools: Any = None, middleman_tools: Any = None,
    bridge_token: Optional[str] = None,
):
    if bridge_token is None:
        bridge_token = init_bridge_token()
    app = create_bridge_app(cmd_queue, tools=tools, middleman_tools=middleman_tools, bridge_token=bridge_token)
    # Run uvicorn without access logs to keep terminal quiet; ws="none" avoids websockets.legacy warnings
    uvicorn.run(app, host=host, port=port, log_level="warning", ws="none")
