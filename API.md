# Shadow Cursor — Bridge API Reference

The Shadow Cursor bridge listens on `http://127.0.0.1:32123` by default. It provides a lightweight, JSON-based REST interface compatible with the OpenClicky standard.

---

## Authentication

Every bridge route except the session-scoped `/orch/*` and `/mm/*` endpoints requires the `X-Shadow-Token` HTTP header.

* **Token creation:** On every startup, Shadow Cursor generates a fresh 32-byte URL-safe random token and writes it to `%LOCALAPPDATA%\ShadowCursor\bridge_token` with an owner-only ACL.
* **Client resolution order:** Clients (`src/mcp_server.py`, `clients/python_client.py`, `clients/test_curl.sh`) read `SC_BRIDGE_TOKEN` from the environment first, then fall back to `%LOCALAPPDATA%\ShadowCursor\bridge_token`.
* **Missing or invalid token:** Returns `HTTP 401` (`{"ok": false, "error": "missing or invalid bridge token"}`) without queuing any overlay command or capturing the screen.
* **Session routes (`/orch/*`, `/mm/*`):** Do **not** require `X-Shadow-Token` because they already enforce their own per-session `Authorization: Bearer <token>` secrets.

---

## Endpoints

### 1. `POST /cursor`
Dispatches the Shadow Cursor on an animated flight to point at a specific coordinate on the screen.

**Request Body:**
```json
{
  "x": 850,
  "y": 420,
  "label": "Click to submit form",
  "screen": 0,
  "duration": 3.0,
  "color": "#3B82F6"
}
```

* `x` *(int, required)*: Global horizontal screen coordinate.
* `y` *(int, required)*: Global vertical screen coordinate.
* `label` *(string, optional)*: Text shown inside the speech bubble on arrival.
* `screen` *(int, default 0)*: Monitor index (0 = primary).
* `duration` *(float, default 3.0)*: Seconds to hold the pointer on the target before returning to shadow mode.
* `color` *(string, default "#3B82F6")*: Hex color of the pointer and bubble accent.

**Response:**
```json
{
  "status": "ok",
  "action": "cursor_dispatched",
  "target": { "x": 850, "y": 420 },
  "adjusted": false
}
```

**Monitor bounds (all coordinate endpoints):** coordinates are checked against the real monitor rectangles, not just the virtual-screen bounding box. A point outside every monitor (including the gap under a shorter monitor) is moved to the nearest visible point; `adjusted` is `true` and the response adds `requested` and `note`. `/cursors` and `/highlight` return `adjusted` as a list of `{index, requested, placed}` for the items that moved. Highlight regions fully covered by monitors are kept (even across monitors), partly off-screen regions are trimmed to the monitor they overlap most, and fully off-screen regions are moved onto the nearest monitor.

**Rate limit:** the overlay applies at most about 3 visual updates per second after a short burst; extra commands are coalesced to the latest state rather than queued.

---

### 2. `POST /cursors`
Renders multiple persistent secondary pointers or highlights (for tours or step-by-step guidance).

**Request Body:**
```json
{
  "markers": [
    { "x": 150, "y": 200, "label": "Step 1: Settings", "color": "#10B981" },
    { "x": 600, "y": 450, "label": "Step 2: API Keys", "color": "#F59E0B" }
  ],
  "clear_existing": true,
  "duration": 15.0
}
```
`duration` is optional: seconds before the markers disappear. Omit it to keep them until `/clear`.

**Response:**
```json
{
  "status": "ok",
  "action": "markers_placed",
  "count": 2
}
```

---

### 3. `POST /caption`
Displays a status or subtitle banner across the bottom or top of the screen (e.g. while an agent is thinking or searching).

**Request Body:**
```json
{
  "text": "Antigravity is refactoring database_schema.py...",
  "duration": 4.0
}
```

**Response:**
```json
{
  "status": "ok",
  "caption": "Antigravity is refactoring database_schema.py..."
}
```

---

### 4. `POST /screenshot`
Captures the current desktop surface and returns metadata and a Base64-encoded PNG image for multi-modal agent vision models.

**Request Body (Optional):**
```json
{
  "screen": 0,
  "scale": 1.0
}
```

**Response:**
```json
{
  "status": "ok",
  "width": 1920,
  "height": 1080,
  "format": "png",
  "image_base64": "iVBORw0KGgoAAAANSUhEUgAA..."
}
```

---

### 5. `POST /highlight`
Draws labelled boxes around larger areas (panels, dialogs, sections). Coordinates are global screen pixels of the top-left corner plus width and height.

**Request Body:**
```json
{
  "regions": [
    { "x": 0, "y": 900, "w": 450, "h": 270, "label": "Start menu", "color": "#38BDF8" }
  ],
  "clear_existing": true,
  "duration": 8.0
}
```
`label` and `color` are optional. `duration` defaults to 8 seconds; `0` keeps the boxes until `/clear`.

**Response:**
```json
{
  "status": "ok",
  "action": "highlights_placed",
  "count": 1
}
```

---

### 6. `POST /shapes`
Draws markers, highlights, notes, lines, arrows, paths, ellipses, marks and spotlights in one call. Each shape names its `kind`. Coordinates are global screen pixels.

**Request Body:**
```json
{
  "shapes": [
    { "kind": "marker", "x": 640, "y": 360, "label": "Save" },
    { "kind": "highlight", "x": 0, "y": 900, "w": 450, "h": 270, "label": "Start menu" },
    { "kind": "note", "x": 900, "y": 200, "text": "Click here first", "style": "plate" },
    { "kind": "arrow", "from": [900, 240], "to": [660, 370], "label": "this one" },
    { "kind": "path", "points": [[100, 100], [200, 160], [300, 100]], "smooth": true, "width": "thick" },
    { "kind": "ellipse", "x": 500, "y": 300, "rx": 80, "ry": 40, "label": "here" },
    { "kind": "mark", "x": 100, "y": 200, "w": 300, "h": 24, "style": "underline" },
    { "kind": "spotlight", "x": 700, "y": 500, "r": 120 }
  ],
  "clear_existing": true,
  "duration": 20.0,
  "effects": ["fade", "pulse"]
}
```
- **Fields per kind:** a marker has `x`, `y`, and optional `label` and `color`. A highlight adds `w` and `h`. A note has `text` (up to 2,000 characters), and optional `color` and `style` (`auto`, `outline` or `plate`).
- **Strokes:** a `line` has `from` and `to` (each `[x, y]`) and optional `heads` (`none`, `start`, `end` or `both`; default `none`). An `arrow` is a line whose `heads` default to `end`. A `path` has `points` (2 to 64 of `[x, y]`), and optional `closed` (a polygon) and `smooth` (a curve through the points). All three take optional `width` (`thin`, `normal` or `thick`; default `normal`), `label` and `color`. Every point is moved back onto a screen if it is off one. `pulse` has no effect on strokes; `fade`, `glow`, `draw_on` and `colour_to` do.
- **Ellipses and marks:** an `ellipse` is drawn around the centre `x`, `y` with `rx` and optional `ry` (1 to 4000; a circle when `ry` is left out; under 4 is drawn as 4). A `mark` is an underline (the default) or a strike-through (`"style": "strike"`) on the box `x`, `y`, `w`, `h`: the line runs from the box's left to its right edge, just under it or through its middle. Both take `width`, `label` and `color`, and `fade`, `glow`, `draw_on` and `colour_to` like strokes; `pulse` has no effect.
- **Spotlights:** a `spotlight` dims the screen to 40 % except a circle: give a centre `x`, `y` with a radius `r` (16 to 4000), or a box `x`, `y`, `w`, `h` and the circle is drawn around it. It takes no label or color, and only `fade` of the effects. Spotlights from every caller share one dim, so overlapping circles merge; at most 8 show at once, and a ninth pushes the oldest (from any caller) out.
- **Limits:** at most 50 shapes and 8 effects per call. A bad shape fails the whole call with a 422 that names its index.
- **`clear_existing`** (default true) removes what you drew before, first.
- **`duration`:** without a positive duration, the shapes go after 30 seconds.

**Response:**
```json
{
  "status": "ok",
  "action": "shapes_placed",
  "count": 3,
  "adjusted": []
}
```
`adjusted` lists each shape that was moved back onto a screen, with its `index`, `requested` and `placed` coordinates (for a line or arrow `from` and `to`, for a path `points`, for an ellipse, a mark or a spotlight its `x`, `y` and, for a mark or a spotlight with a box, `w`, `h`).

---

### 7. `POST /clear`
Instantly dismisses all active speech bubbles, multi-markers, highlights, and captions, returning the cursor to idle shadow follower mode.

**Response:**
```json
{
  "status": "ok",
  "action": "cleared"
}
```

---

### 8. `GET /status`
Returns overlay health, screen bounds, and current mode.

**Response:**
```json
{
  "status": "online",
  "mode": "idle_shadow",
  "virtual_screen": {
    "x": 0,
    "y": 0,
    "width": 1920,
    "height": 1080
  },
  "version": "0.2.2"
}
```
