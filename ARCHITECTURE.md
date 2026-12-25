# Shadow Cursor — Technical Architecture Specification

## 1. Executive Summary

**Shadow Cursor** is an autonomous desktop overlay designed for multi-agent human-in-the-loop workflows. It provides AI agents with a physical, visual embodiment on the user's screen (a shadow cursor that trails the user, swoops to point out UI elements, highlights regions, and renders contextual speech bubbles) while adhering to three non-negotiable Windows constraints:
1. **Never steal focus:** Active applications (editors, games, command prompts) retain 100% keyboard and window focus.
2. **Never intercept clicks:** In normal mode, every mouse click passes seamlessly through to underlying windows.
3. **Persist across fullscreen environments:** Renders continuously over maximized, borderless fullscreen, and FSO-enabled applications.

---

## 1.1 Component map

Which file does what. Moved here from `HANDOFF.md` § 3 when #089 retired that file (2026-11-12); the sections below give the detail.

| Component | Where | What it does |
|---|---|---|
| **App Entrypoint** | [`src/main.py`](src/main.py) | Sets Per-Monitor DPI v2, spawns bridge daemon thread, runs Qt event loop, wires global hotkeys. |
| **Win32 Overlay Styles** | [`src/win32_window.py`](src/win32_window.py) | Applies `WS_EX_TOPMOST`, `WS_EX_TRANSPARENT`, `WS_EX_NOACTIVATE`, `WS_EX_LAYERED`, `WS_EX_TOOLWINDOW` via `pywin32` / `ctypes`. |
| **Canvas & 60 FPS Loop** | [`src/overlay/`](src/overlay/window.py) | PyQt6 transparent window covering entire virtual screen; renders cursor, speech bubble, markers, highlight boxes and caption; markers/highlights/captions expire. The package (#081 A1a): `window.py` (the windows and the 60 FPS loop), `pointer.py` (the Shadow Cursor's state and state machine), `protection.py` (focus, click-through and capture flags), `ambient_pill.py` (the run pill). |
| **Drawing Layer** | [`src/overlay/drawing/`](src/overlay/drawing) | #081, #068. What the agents draw on screen. Qt-free: `commands.py` (every overlay command gets its producer's owner), `model.py` (the drawing store: ids, lifetimes, caps, paint order), `strokes.py`, `segments.py` (text and math) and `transform.py`. Qt Quick: `layer.py` with the files in `qml/`, `listmodel.py`, `figures.py` and `mathimages.py`; `engine.py` picks Qt Quick or the widgets fallback. |
| **Screen Geometry** | [`src/screen_rects.py`](src/screen_rects.py), [`src/overlay_geometry.py`](src/overlay_geometry.py) | Monitor rectangle lookups shared by the HUD and the prompt capsule (#142); the overlay's rectangle and `hud_rect`, which keeps the HUD from ever containing a monitor. |
| **Bézier Physics** | [`src/animation.py`](src/animation.py) | Evaluates quadratic curve $B(t)$, apex scaling ($1.35\times$), tangent angle rotation $\theta = \operatorname{atan2}(v_y, v_x)$, and spring follow. |
| **Full Shadow Canvas & Stage** | [`src/dashboard.py`](src/dashboard.py) | Fullscreen virtual desktop stage with `CanvasScrim`, `DashboardTopBar` telemetry, `WidgetTray` summoner, and idle/active stage state toggle. |
| **Settings** | [`src/settings_widget.py`](src/settings_widget.py), [`src/settings_editor.py`](src/settings_editor.py), [`src/settings_store.py`](src/settings_store.py) | #056, #067. The Settings widget in Full Shadow, with the Target & trust page (trusted repositories and the current target folder). The editor is Qt-free and holds every rule: validation, when a change applies, locked settings. The store reads and writes `settings.json` with the standard library only, so `src/main.py` applies it before `src.config` is imported. |
| **Artifacts Widget** | [`src/artifacts_widget.py`](src/artifacts_widget.py) | #063 MM13. A Full Shadow widget, summoned from the shelf: every document and figure by day, newest first; a preview (a figure's picture, or the document rendered, up to 50,000 characters); version stepping; Open (Full Shadow steps back first) and Save as. It only reads. Loads run on worker threads and come back through Qt signals. |
| **Universal Base Widget Chassis** | [`src/base_widget.py`](src/base_widget.py) | Nocturne modular card chassis with draggable `WidgetHeader`, `GripHandle`, 8-direction `ResizeHandle`, elevation, boundary clamping, and collapse toggle. |
| **Inspector Panel & Multi-View** | [`src/task_widget.py`](src/task_widget.py), [`src/inspector_views.py`](src/inspector_views.py) | Multi-view stack: Steps timeline, `SwarmView` worker grid with kill actions, `WorkLogView` decision stream with category filtering, and `VisionView` perception canvas. |
| **Agent Chat & Supervision** | [`src/chat_widget.py`](src/chat_widget.py) | Multi-agent chat panel: `TranscriptFeed`, in-thread `ApprovalCard` (tri-state actions & in-place resolution), `EmptyOrchestrationView` direct launcher, and `RosterShelf` with OpenClaw & green/red status. |
| **HTTP Bridge** | [`src/bridge.py`](src/bridge.py) | FastAPI server on `127.0.0.1:32123` with `/cursor`, `/cursors`, `/highlight`, `/caption`, `/clear`, `/screenshot`, `/status`; `/orch/*` for orchestration agents and `/mm/tools`, `/mm/call` for the middle-man, each with a per-session token. |
| **Screen Capture** | [`src/screen_capture.py`](src/screen_capture.py) | Fast multi-monitor capture using `mss` and `PIL` with base64 export for vision models; `capture_cursor_monitor_to_file` for the prompt bar. |
| **Prompt Bar Engines** | [`src/cli_session.py`](src/cli_session.py) | Resident `claude` (`claude-sonnet-5-5`, medium effort, no tools), `agy` (`gemini-helium-medium`), optional `hermes`, and `pi` (`gemma4:31b` via RPC, `--no-tools`, Ollama endpoint, and a key from `SHADOW_CURSOR_PI_OLLAMA_API_KEY` or the `SHADOW_CURSOR_OLLAMA_KEY_SCRIPT` script) sessions sharing one base modelled on an earlier bot project: warm start, FIFO queue, progress signals, timeout restart. AGY runs without `--dangerously-skip-permissions` and logs `PERMISSION DENIED`. `TurnContext` carries the prompt, the capture, the surface (`capsule` or `hud`) and the exchange id. |
| **Engine Profiles** | [`src/engine_profiles.py`](src/engine_profiles.py) | Each engine runs in its own profile under `%LOCALAPPDATA%\ShadowCursor\engines` (agy: home + temp, only grant = read the screenshot folder, no MCP, AI credits on; Claude: own `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, no plugins or skills). Nothing from the user's own agy/Claude setup loads. Claude needs a one-time `python -m src.engine_profiles login claude`. The middle-man gets its own profiles (`prepare_middleman_*_profile`): read-only grants from its `ReadAccess`, and the app's MCP server in the `middleman` role. |
| **Pointing Protocol** | [`src/pointing.py`](src/pointing.py) | Reply-tag parsing (`[POINT]`, `[MARKER]`, `[HIGHLIGHT]`, `[CAPTION]`, `[CLEAR]`, `[ELEVATE]` behind its flag, `[DEEPER]` while the middle-man is on, and the middle-man's `[CARD]`), screenshot→desktop coordinate mapping, Claude/AGY/Hermes/Pi turn messages, including the no-screenshot form. Clicky-style: the app takes the screenshot, the model answers with a sentence + tags. Claude and Pi coordinates are screenshot pixels; AGY's are a 0–1000 grid (#033). |
| **Prompt Bar** | [`src/prompt_bar.py`](src/prompt_bar.py), [`src/hotkey.py`](src/hotkey.py) | `Ctrl + Alt + Space` opens the prompt capsule by the cursor; a double tap turns it into the HUD. The input wraps and grows to 4 lines away from the cursor (`Enter` a new line); drag either edge to set the width (320–900 px, saved in `capsule.json`, fitted to the monitor at summon) (#114 P2). Unfocused, it holds 3 s and fades away, the draft kept; the hotkey brings it back (`src/capsule_presence.py`, #114 P3). `Ctrl + Space` submit, `Tab` engine switch as in the HUD (Claude default), `Ctrl + Shift + S` screenshot toggle, `Alt + F1` hand-off to the orchestrator, `Shift + Esc` cancel (also a global key, registered only while a prompt or middle-man message is queued or running: `GlobalCancelHotkey`); response card with live progress, Markdown and math, fading after 15 s; a capsule turn's card reads like the reading panel (`src/exchange_parts.py`, chip, time, title, meta line) and follows the capsule's width, at least 420 px (#114 P4). |
| **HUD & Reading Panel** | [`src/hud.py`](src/hud.py), [`src/hud_presence.py`](src/hud_presence.py), [`src/resize_outline.py`](src/resize_outline.py) | #062. One frameless topmost window: a prompt bar with a reading panel below that shows the conversation (selectable text, Markdown, math, older days on scroll). It stays up after a send and gives focus back. A Qt-free state machine drives in use → clearing → rolled up → dormant → minimized; drag, resize, pin (`hud.json`), minimize with an unread dot. Never takes focus on hover; never contains a monitor. Since #063: a target chip (Middle-man or Frontline), streamed answers (`StreamingBody`), tool lines, elevation cards (Approve / Decline) and artifact rows (Open / Save as). |
| **Conversation Store & Model** | [`src/conversation_store.py`](src/conversation_store.py), [`src/conversation.py`](src/conversation.py) | #062. Every agent's turns in the `sessions` and `entries` tables of `orchestration.sqlite` (schema 7 since #063 MM11, which added `artifacts`), written once per turn by a background writer; the old daily transcript files were imported once. In memory: `Thread`s of `Exchange`s made of labelled `Part`s, paged from the store. |
| **Middle-man Agent** | [`src/middleman/`](src/middleman) | #063, #070. The HUD's default target: a patient explainer between the frontline and the orchestrator, on Claude (`claude-opus-5-5`, high effort), AGY (`gemini-helium-medium`) or Pi (`gemma4:31b` on Ollama, #070 Phase B; one adapter per engine in `engine_adapters.py`, a confined pi command line checked at start). `MiddlemanSession` (one resident CLI, no shell; Claude has only Read, Glob and Grep), `MiddlemanHost`, and `MiddlemanTurns` (the Qt-side controller); `access.py` (read roots, deny rules, `.shadowcursorignore`); `MiddlemanToolService` with the app's tools: `look`, `propose_elevation`, `create_artifact`, `update_artifact`, `list_artifacts`, `read_artifact`, `create_figure`, `update_figure`, on AGY and Pi `list_files` and `search_files`, and on Pi `read_file`. Instructions in `instructions.py`; `python -m src.middleman.smoke` runs one live turn. Plan: internal notes. |
| **Documents & Figures** | [`src/middleman/artifacts.py`](src/middleman/artifacts.py), [`figures.py`](src/middleman/figures.py), [`figure_render.py`](src/middleman/figure_render.py) | #063 MM11–MM12. The middle-man's artifacts in `%LOCALAPPDATA%\ShadowCursor\artifacts`, indexed in the ledger's `artifacts` table, with versions. Documents are Markdown with math. Figures are a declarative JSON spec, checked by `check_spec`, with expressions computed by an `ast`-walking evaluator (arithmetic and named maths functions only), drawn by matplotlib in a separate process with a 20 s limit. Open shows them in QuickLook (`ql`; documents through an escaped preview copy), falling back to the default app. |
| **Math Rendering** | [`src/math_render.py`](src/math_render.py), `MathTextView` in [`src/chat_widget.py`](src/chat_widget.py) | #061. LaTeX rendered off the Qt thread with `ziamath` into cached images; `MathTextView` shows Markdown with math in the response card, Chat and the HUD, and copies the LaTeX source. |
| **Orchestration Engine** | [`src/orchestration/`](src/orchestration) | #038. An Orchestrator Agent drives a run through tools; workers run in their own git worktrees; a SQLite ledger is the only writer of run state; the command allowlist and folder boundaries are fixed in code (`policy.py`). The dashboard follows the live run. Plan: internal notes. |
| **System Tray** | [`src/tray.py`](src/tray.py) | System tray icon with context menu: toggle Full Shadow (`Alt + F2`), summon prompt bar (`Ctrl + Alt + Space`), and Quit (`#040`). |
| **MCP Server** | [`src/mcp_server.py`](src/mcp_server.py) | stdio JSON-RPC 2.0 server over the bridge: `point`, `place_markers`, `highlight`, `caption`, `screenshot`, `clear`, `status`. Started for an orchestration agent or the middle-man, it serves that role's tools instead (`SC_AGENT_ROLE`). Setup: [`docs/MCP_GUIDE.md`](docs/MCP_GUIDE.md). |
| **Configuration** | [`src/config.py`](src/config.py) | Engine models/effort/timeouts, screenshot size, damping, flight duration, colors, fonts, card and guidance durations, bridge port, dashboard geometry, the capsule and HUD settings (`HudConfig`: sizes, timings, opacities, the `hud.json` path), history paths, and the orchestration models and budgets. |
| **Agent Client SDK** | [`clients/python_client.py`](clients/python_client.py) | Python client for the bridge: `point()`, `set_markers()`, `highlight()`, `caption()`, `clear()`, `screenshot()`. Needs `requests`. |
| **Test Suite** | [`tests/`](tests) | pytest, run with no display and no real CLI: reply tags, overlay commands, repaint decisions, the response card, the conversation store and model, the HUD and its presence machine, math, the screenshot archive, the MCP server, the dashboard and its widgets, the orchestration engine, and the Claude, AGY and Pi sessions against fake CLIs. `tests/conftest.py` points `LOCALAPPDATA` at a temporary folder (the project's rule 7). Focus protection and click-through: `tests/test_window_protection.py` and `tests/test_desktop_protection.py`. How to run it: `AGENTS.md` § Working rules. Static guards: `tools/check_import_cycles.py` (no new import cycle) and `tests/test_style_literals.py` (no new hard-coded style value, #139). |
| **Bridge Smoke Test** | [`clients/test_curl.sh`](clients/test_curl.sh) | Manual curl calls against a running app. |

---

## 2. Windows Win32 Overlay Mechanics

### Extended Window Styles

To create a window spanning the entire virtual desktop that ignores input and remains layered, the native Win32 window handle (`HWND`) is configured with the following bitmask:

```cpp
DWORD exStyle = WS_EX_TOPMOST     | // 0x00000008: Always above regular windows
                WS_EX_TRANSPARENT | // 0x00000020: Clicks pass through (hit-test transparent)
                WS_EX_LAYERED     | // 0x00080000: Per-pixel alpha transparency
                WS_EX_NOACTIVATE  | // 0x08000000: Never takes foreground focus
                WS_EX_TOOLWINDOW;   // 0x00000080: Hidden from Alt+Tab and taskbar

DWORD style = WS_POPUP;             // 0x80000000: Borderless, chrome-free
```

### Focus & Click-Through Layers

No window procedure is subclassed: `WM_MOUSEACTIVATE` and `WM_NCHITTEST` are not intercepted. Focus and click-through come from window styles, applied at two levels:

1. **Qt flags** (`apply_layer_protection` in `src/overlay/protection.py`, applied by `OverlayWindow` and `DrawingsWindow` in `src/overlay/window.py`): `FramelessWindowHint | WindowStaysOnTopHint | Tool | WindowDoesNotAcceptFocus`, with `WA_TranslucentBackground`, `WA_TransparentForMouseEvents` and `WA_ShowWithoutActivating`. The Qt Quick drawings layer (#081 A2a, `src/overlay/drawing/layer.py`, chosen by `VisualConfig.drawing_engine` / `SHADOW_CURSOR_DRAWING_ENGINE`, **default `quick` since A2b**) is a `QWindow`: `apply_window_protection` gives it the same window flags plus `WindowTransparentForInput`, and Qt itself sets its layered, transparent, no-activate, tool-window and topmost styles; it falls back to the widgets `DrawingsWindow` if it fails. Both layers draw from one store (`src/overlay/drawing/model.py`, Qt-free): markers, highlights and stacked captions with an owner each (frontline, middle-man, outside), lifetimes and caps; an agent's clear removes only its own drawings, and the tray's Clear drawings removes all.

2. **Win32 extended styles** (`configure_overlay_window` in `src/win32_window.py`): the bitmask above is OR-ed into `GWL_EXSTYLE` on `showEvent`. `WS_EX_TRANSPARENT` + `WS_EX_LAYERED` make the window hit-test transparent, so clicks reach the window underneath; `WS_EX_NOACTIVATE` keeps it from taking focus.

3. **Capture exclusion, only during Shadow Cursor's own screenshot (#031):** every Shadow Cursor window (the overlay, the prompt capsule, the response card, the HUD and its minimized icon, and the dashboard) registers with the capture guard, `CAPTURE_EXCLUSION` in `src/capture_exclusion.py`, through `exclude_from_screen_capture` on show. The windows stay capturable by default, so the Snipping Tool, recording and screen sharing show them. Both `mss` grabs in `src/screen_capture.py`, which every capture path uses (the prompt bar, the HUD, the middle-man's `look`, the bridge's `/screenshot`), run inside `CAPTURE_EXCLUSION.during_capture()`. That sets `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` on every window for the length of the grab (~34 ms), so the model sees the user's screen rather than Shadow Cursor. Overlapping captures from any thread share one exclusion through a counter. The tray's **Hide from screen capture** keeps the windows excluded for the session, and **Always hide from screen capture at startup** (`capture.json`, `CaptureConfig`) turns that on at launch. Probe: internal notes.

4. **`SetWindowPos` Flags:**
   Whenever the overlay is repositioned or its Z-order reasserted, `SWP_NOACTIVATE` (0x0010) is mandatory:
   ```python
   win32gui.SetWindowPos(
       hwnd, 
       win32con.HWND_TOPMOST, 
       x, y, w, h, 
       win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW
   )
   ```

---

## 3. The Fullscreen Matrix

| Mode | Compositor Pipeline | Overlay Behavior |
| :--- | :--- | :--- |
| **Windowed** | Desktop Window Manager (DWM) | Fully functional. |
| **Borderless Fullscreen** | DWM composites all top-level windows | Fully functional. Overlays sit on top. |
| **Windows 10/11 FSO (iFlip)** | Independent Flip via DWM fallback | Fully functional. DWM composites overlay over the game buffer. |
| **Exclusive Fullscreen (FSE)** | Application directly controls front buffer / scanout | External desktop windows are clipped or game minimizes. Requires in-process graphics hooking (`IDXGISwapChain::Present`). |

### Resolving "Topmost Battles"
Certain applications (games, video players) set themselves as `HWND_TOPMOST` upon receiving focus. When two windows share the `HWND_TOPMOST` tier, the one most recently brought to the top wins.
Shadow Cursor polls rather than hooking: the 60 FPS animation tick in `OverlayWindow` calls `reassert_topmost()` every 120 ticks (~2 seconds), which silently runs `SetWindowPos(..., HWND_TOPMOST, ..., SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE)`. A `SetWinEventHook` on `EVENT_SYSTEM_FOREGROUND` (0x0003) would react immediately instead of within ~2 s, but is not implemented.

---

## 4. Multi-Monitor Coordinate Space

Windows utilizes a global virtual screen coordinate space:
* **`SM_XVIRTUALSCREEN` / `SM_YVIRTUALSCREEN`:** Top-left coordinate of the aggregate bounding box (can be negative if secondary monitors sit to the left or above the primary monitor).
* **`SM_CXVIRTUALSCREEN` / `SM_CYVIRTUALSCREEN`:** Total width and height covering all monitors.

Unlike macOS (which flips coordinates bottom-up), Windows coordinates are natively **top-left origin $(0, 0)$**. Target coordinates emitted by AI vision models map directly to physical screen pixels:
$$X_{\text{local}} = X_{\text{global}} - \text{VirtualX}$$
$$Y_{\text{local}} = Y_{\text{global}} - \text{VirtualY}$$

---

## 5. Bézier Flight & Shadow Physics

### Idle Shadow Follower
When no agent commands are active, the Shadow Cursor tracks the user's cursor position $\mathbf{M} = (x_m, y_m)$ using a damped spring easing model:
$$\mathbf{P}_{t+1} = \mathbf{P}_t + (\mathbf{M} + \mathbf{Offset} - \mathbf{P}_t) \times \lambda$$
where $\lambda$ = `shadow_damping` (0.18) and $\mathbf{Offset}$ = (24, 24) px (`AnimationConfig` in `src/config.py`) yield a smooth trailing "shadow" effect.

### Flight Swoop Arc
When dispatched to a target $\mathbf{P}_2$ by an agent, the cursor follows a quadratic Bézier arc:
$$\mathbf{B}(t) = (1-t)^2 \mathbf{P}_0 + 2(1-t)t \mathbf{P}_1 + t^2 \mathbf{P}_2, \quad t \in [0, 1]$$

* $\mathbf{P}_0$: Departure coordinate (current shadow position).
* $\mathbf{P}_2$: Target destination.
* $\mathbf{P}_1$: Arc apex control point, calculated as:
  $$\mathbf{P}_1 = \frac{\mathbf{P}_0 + \mathbf{P}_2}{2} + \begin{pmatrix} 0 \\ -h \end{pmatrix}$$
  where $h = \min(140, \|\mathbf{P}_2 - \mathbf{P}_0\| \times 0.35)$ (140 = `apex_arc_height`) lifts the trajectory upwards into a swoop.
* **Apex Scaling:** At $t = 0.5$, the cursor scales up to $1.35\times$ (`apex_scale`) to create physical depth.
* **Rotation Angle:** The pointer rotates to face the tangent velocity vector:
  $$\mathbf{v}(t) = \mathbf{B}'(t) = 2(1-t)(\mathbf{P}_1 - \mathbf{P}_0) + 2t(\mathbf{P}_2 - \mathbf{P}_1)$$
  $$\theta = \operatorname{atan2}(v_y, v_x)$$

---

## 5.1 The Drawings Layer (#081)

What agents draw on screen lives in `src/overlay/drawing/` (plan: internal notes).

* **One store, Python owns time (D4).** `DrawingStore` (`model.py`, Qt-free, injected clock) holds every drawing as a frozen `Drawing` (id, kind, owner, geometry, props, z, lifetime, effects, state, parent). States: `entering` → `shown` → `leaving` → removed after the fade-out. Commands from the queue become store operations through `commands.to_store_ops` (total: bad input gives no operation, never an exception).
* **Owners (D2, D16).** `put_owned` stamps each command: the prompt bar `frontline`, the middle-man `middleman`, the bridge and MCP `outside`. A clear removes only its owner's drawings; the tray's **Clear drawings** removes all. Each owner has one cap (50 live drawings, fading ones included; over it the oldest go at once, never what the current command made); there is no separate total. Captions stack (newest on top, at most 3 across owners). Outside drawings without a positive duration last 30 s.
* **Kinds.** `marker`, `highlight` (a rectangle, or a quad inside a group), `caption` (the band at the top, one line), `text` (a note at a point: outline when short, a plate when long or with a formula; `$…$` drawn by the shared `MathRenderer` as pinned images served as `image://math/<hash>`), `image` (pixels only from the app's own code through the thread-safe `FigureRegistry` in `figures.py`, ids `fig-<16 hex>`, served as `image://figure/<id>`; never a path or URL), `group` (children under one affine or projective `Transform`, `transform.py`, in `QTransform`'s convention; the store maps children's points so outlines stay even; an image child gets a `Matrix4x4`; text stays upright), and the strokes (#068 P1) `line` (two points, a head at neither, either or both ends; `arrow` on the routes is a line with a head at the end) and `path` (2–64 points, `closed` or ending where it started for a polygon, the repeated point dropped; `smooth` for a centripetal Catmull-Rom curve), each with a width (`thin`, `normal`, `thick`: 2, 3, 5 px). `strokes.py` (Qt-free) builds a stroke's SVG path and arrowheads; `qml/Stroke.qml` draws them. A headed line's shaft stops a pixel inside its heads (`shaft_svg`, from the list model). P2 adds `ellipse` (a centre and two radii; a circle when equal) and `mark` (an underline or strike-through on a box, its label above the box's top centre), stored with an SVG path and drawn by `Stroke.qml` too, and `spotlight` (a centre and radius, or a box it circles). Every owner's spotlights cut holes in **one** dim item (`qml/SpotlightDim.qml`, 40 %, under every drawing; at most 8 screen-wide, the oldest leaves): `DrawingStore.spotlight_openings()` gives the dim's presence and each circle's radius from the fade timing (arriving plus leaving, capped at 1, so a move holds the dim), and the list model unites overlapping circles into one odd-even `QPainterPath` (separate circles stay curves), rebuilt only while a spotlight enters or leaves. No shader (`qsb` isn't installed with PyQt6). Strokes, ellipses and marks paint above highlights and images, under markers and notes; spotlights under everything; none are group children yet (#083).
* **Effects** (A3): every drawing fades (200 / 400 ms); markers and highlights can pulse (at most 8 at once, screen-wide), glow, draw on and change colour; strokes, ellipses and marks glow (a `MultiEffect` blur sized to the stroke's bounds, created only with glow), draw on along their length (the heads appear at the end) and change colour; spotlights only fade. Today only the bridge's optional `effects` list asks for them; agents can't yet (#082).
* **Engines (D9).** `VisualConfig.drawing_engine` / `SHADOW_CURSOR_DRAWING_ENGINE`: `quick` (default: a `QQuickView`, `layer.py`, with `listmodel.py` feeding `qml/DrawingLayer.qml`), `software` (the same on Qt's software renderer) or `widgets` (the old `DrawingsWindow`: markers, highlights and captions only, no effects). A Qt Quick failure at start or a scene-graph error switches to `widgets` for the session. The Qt Quick window keeps every overlay rule: `WindowTransparentForInput`, `WS_EX_NOACTIVATE`, the layer order, #031's capture guard. No multisampling; `Shape.CurveRenderer` for curves; all text `Text.PlainText`; an idle layer draws no frames.
* **Development hook.** `SHADOW_CURSOR_DEV_SCRIPT=<file.py>` makes `main.py` run that file's `run(api)` on a daemon thread after the overlay is shown (`api.put`, `register_png`, `register_image`, `clear`); live gate 3 used internal notes. Without the variable nothing loads.

## 6. HTTP Bridge Protocol (OpenClicky Standard)

The overlay acts as a pure renderer, decoupled from agent brains. Communication is mediated by an embedded HTTP server running on `127.0.0.1:32123`. Every overlay route and `/screenshot` needs the per-start `X-Shadow-Token` (#041), checked before routing; only `/orch/tools`, `/orch/call`, `/mm/tools` and `/mm/call` are exempt and keep their own per-session `Authorization: Bearer` token. The token is never put in a child process's environment:

```mermaid
sequenceDiagram
    participant Agent as AI Agent (Antigravity/Claude)
    participant Bridge as Local Bridge (FastAPI :32123)
    participant UI as Overlay Window (PyQt6 60fps)

    Agent->>Bridge: POST /screenshot
    Bridge-->>Agent: { "image_base64": "...", "width": 1920, "height": 1080 }
    Note over Agent: Vision model locates button at (740, 310)
    Agent->>Bridge: POST /cursor {"x": 740, "y": 310, "label": "Save Button"}
    Bridge->>UI: Enqueue FlightEvent(740, 310, "Save Button")
    UI->>UI: Animate Bezier swoop to (740, 310)
    UI->>UI: Reveal speech bubble, hold 3s
    UI->>UI: Return to shadow-follow mode
```

---

## 7. Prompt Bar & Reply-Tag Protocol

The prompt bar is the built-in agent loop. It runs in the same process as the overlay and feeds it through the same command queue as the HTTP bridge.

```mermaid
sequenceDiagram
    participant User
    participant Bar as Prompt Bar (src/prompt_bar.py)
    participant Engine as Resident CLI (src/cli_session.py)
    participant UI as Overlay Window

    User->>Bar: Ctrl+Alt+Space, type, Ctrl+Space
    Bar->>Bar: Hide bar, restore focus, screenshot monitor under mouse (≤1280 px JPEG)
    Bar->>Engine: TurnContext(prompt, capture)
    Engine-->>Bar: "Click Save. [POINT:612,88:Save]"
    Bar->>Bar: parse_reply_tags + screenshot→desktop mapping (src/pointing.py)
    Bar->>UI: queue clear / highlight / cursors / caption / cursor commands
    Bar->>User: Response card shows the sentence, fades after 15 s
```

* **Engines.** `BaseCliSession` keeps one resident CLI process warm, runs one turn at a time with a FIFO queue, drains stderr, restarts a wedged process after `turn_timeout_sec`, and supports cancel (`Shift + Esc`). A process that exits before it is ready is started at most twice; then the pending prompts fail with the CLI's own message. `EnginePool` holds the engines; Claude is active at launch. A turn is a `TurnContext`: the prompt, the capture (or `None`), the surface that sent it (`capsule` or `hud`) and an `exchange_id` that the conversation thread and the store share.
  * **Claude:** `claude -p` in stream-json mode, `claude-sonnet-5-5`, `--effort medium`, no tools and no MCP, pointing rules as `--system-prompt`. The screenshot is sent inline as a base64 image block. The session is recycled every `claude_turns_per_session` (10) turns.
  * **AGY:** `agy.exe` in stream-json mode, `gemini-helium-medium`, without `--dangerously-skip-permissions`. The screenshot path and the rules travel in every turn message; the model opens the file with `view_file`. Denied tools are logged as `PERMISSION DENIED`; a turn that only hit a denial ends with an error naming the tool.
* **Engine profiles** (`src/engine_profiles.py`, #017). Before every spawn, each engine's profile under `%LOCALAPPDATA%\ShadowCursor\engines` is rewritten and the CLI starts against it, so the user's own agy/Claude grants, MCP servers, hooks, `CLAUDE.md` and plugins never load. agy gets `USERPROFILE`/`HOME` and `TEMP`/`TMP` in its profile and a single grant, `read_file(<screenshot folder>)`. Every AGY profile also sets `"agentMode": ""` (AGY's Default mode): without it, agy 1.5.7 and later start in Auto mode, which reads, writes and runs commands outside the grants (#171, internal notes; re-run its probe after an agy update). Claude gets its own `CLAUDE_CONFIG_DIR` plus `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` (it would otherwise read `.claude/CLAUDE.md` from the parent folders of its working folder, which include the user's home) and runs with `--setting-sources project,local --disable-slash-commands`; it is signed in once with `python -m src.engine_profiles login claude`. Profiles stay apart from the working folders, so agy can read screenshots but not its own config. Evidence: internal notes.
* **Reply tags.** Only a trailing block of tags counts: `[POINT:x,y:label]`, `[MARKER:x,y:label]`, `[HIGHLIGHT:x,y,w,h:label]`, `[CAPTION:text]`, `[CLEAR]`, or `[POINT:none]`, plus `[NOTE at=x,y text="…"]` (#082), `[ARROW from=x,y to=x,y label="…"]` and `[PATH points=x,y;x,y;… label="…"]` (#068) with optional `color=` and `for=`. The grammar is one registry, `src/tag_grammar.py`: tags are `[NAME key=value key="text"]` (`\"` for a quote), today's tags are also read in that named form, and the rules each engine is taught are generated from it. A reply's drawings become `shapes` commands (`build_overlay_commands`), one per lifetime, with its strokes in a command of their own that draws on by default; only the first clears the reply's earlier drawings. Claude's coordinates are screenshot pixels. AGY's are 0-1000 across each axis of the screenshot, Gemini's native grounding grid, which it fell back to even when asked for pixels (#033, internal notes). `coordinate_grid_for()` picks the scale per engine, and both are mapped to global desktop coordinates using the captured monitor's geometry. Pins, highlights and captions expire after `guidance_duration_sec` (15 s).
  * **Hermes (optional):** a one-shot `hermes` call per turn, resumed by session id, with the screenshot passed as `--image`. Its model comes from `SHADOW_CURSOR_HERMES_MODEL`.
* **Why tags, not MCP tool calls:** one model call instead of several, lower cost, and correct coordinate scaling. Measurements: internal notes.
* **Two surfaces, one conversation.** The **capsule** (`Ctrl + Alt + Space`) opens by the cursor, hides on send, and shows the answer on the response card. A **double tap** of the hotkey within 0.6 s turns the capsule into the **HUD** (§9), which stays up; its answers show in the reading panel only, never on the card. Both write to the same frontline thread (§10).
* **The screenshot toggle.** `Ctrl + Shift + S` or the camera button turns the capture off for one prompt, on either surface. No capture is taken at all, the engine is told there is no screenshot and to end with `[POINT:none]`, and coordinate tags are ignored. The toggle returns to its default after each send (`screenshot_default`: on for the capsule and for the frontline in the HUD).
* **The hand-off.** `Alt + F1` sends the typed prompt and a fresh capture to the orchestrator (§11) instead of the frontline. `[ELEVATE]` lets the frontline ask for that itself; it is read only when `OrchestrationConfig.allow_model_elevation` is on, which it isn't by default.
* **`[DEEPER]` (#063 MM9).** While the middle-man is on, the frontline's rules gain one line: when a longer explanation would clearly help, it still answers in a sentence or two and ends with `[DEEPER]`. The question and the short answer then go to the middle-man (§12), whose full answer appears in the HUD; the card says so. `SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER=0` makes the card offer it instead of sending it.
* **Markdown and math (#061).** `MathTextView` (`src/chat_widget.py`) renders answers as Markdown with LaTeX in the response card, Chat and the HUD. `src/math_render.py` renders each formula off the Qt thread with `ziamath` into a cached image; long inline formulas split at relations to fit the width; copying a selection gives back the LaTeX source.

---

## 8. Full Shadow Dashboard Mode & Multi-Widget Canvas

With the orchestrator off (the default, § 11), Full Shadow shows the Artifacts widget in Chat's place, the Work log and Settings; the chat, the Steps, Swarm and Vision tabs and the run controls below are only there with it on.

Implemented across Phases #044–#048, Full Shadow Dashboard mode provides a structured, multi-window supervisory workspace for long-running autonomous missions while maintaining strict Windows focus and click-through invariants.

```
+-----------------------------------------------------------------------------------+
| TopBar: ✦ Full Shadow | Task: Diagnose Build | Step 2/5 | Widgets: [● Insp] [● Chat] |
+-----------------------------------------------------------------------------------+
|  CanvasScrim (rgba(18, 20, 32, 0.70)) over Virtual Desktop                        |
|                                                                                   |
|  +---------------------------+   +---------------------------------------------+  |
|  | InspectorWidget (520px)   |   | ChatWidget (~800px)                         |  |
|  | [Steps] [Swarm] [Log] [Vis|   | Header: [#all-agents] [run · thread]        |  |
|  | - - - - - - - - - - - - - |   | Roster: [● You] [● AGY] [● Claude] [● Claw] |  |
|  | Dynamic StepTree / Rails  |   | TranscriptFeed: MessageBubbles & ToolCalls  |  |
|  | Swarm Cards / Kill Action |   | In-Thread ApprovalCards (Approve/Deny)      |  |
|  | Filterable WorkLogView    |   | ChatComposer / EmptyOrchestrationView       |  |
|  | Vision Perception Canvas  |   |                                             |  |
|  +---------------------------+   +---------------------------------------------+  |
+-----------------------------------------------------------------------------------+
```

1. **Dual-Tier Visual Paradigms**:
   * **Ambient Shadow (Default)**: the click-through, non-activating overlay (shadow pointer, drawings, pill), plus the prompt capsule (`Ctrl + Alt + Space`), the response card, and the HUD with its reading panel (double tap, §9).
   * **Full Shadow (`Alt + F2`)**: Interactive modal workspace on `DashboardCanvas`. Dims the desktop with `CanvasScrim` (`rgba(18, 20, 32, 0.70)`), hosts draggable/resizable modular widgets, and restores active application foreground focus (`previous_hwnd`) on dismissal (`Esc` or `Alt + F2`).
2. **Universal Modular Chassis (`BaseDashboardWidget`)**:
   * Inherited by all dashboard panels (`InspectorWidget`, `ChatWidget`, `SampleMetricWidget`).
   * Includes 6-dot vector `GripHandle`, draggable `WidgetHeader` with boundary clamping, 8-direction `ResizeHandle` enforcing `card_min_width` / `card_min_height`, z-order `elevate()`, and collapse toggle.
3. **Inspector Panel (`InspectorWidget`, `src/inspector_views.py`)**:
   * Multi-view stack with smooth tab switching:
     * **Steps**: Vertical tree timeline with vector state nodes (green checkmark, rotating lavender spinner, queued ring, coral approval alert, skipped double-chevron) and action bar (`Tick step`, `Skip`, `+ Add step`).
     * **SwarmView**: Grid of active subagents (`Web Researcher`, `Editor Scout`, `Shell Inspector`, `Patch Author`) with live telemetry, token meters, and interactive kill buttons (`×`).
     * **WorkLogView**: Orchestrator decision and tool execution event stream with category filter pills (`All`, `Thinking`, `Plan`, `Tools`).
     * **VisionView**: Desktop perception viewport with coordinate grid, bounding box overlays, target crosshairs, and clamping indicators.
4. **Agent Chat Panel (`ChatWidget`, `src/chat_widget.py`)**:
   * Integrates `TranscriptFeed`, `ToolCallout` terminal blocks, `ChatComposer`, and `RosterShelf` (presence indicators for You, AGY, Claude, Hermes, and OpenClaw).
   * **In-Thread Approvals**: `ApprovalCard` presents destructive command callouts with tri-state buttons (`Approve once`, `Always for shell`, `Deny`) and resolves in-place to confirmation banners.
   * **Empty / Idle State**: `EmptyOrchestrationView` displays a 66px sparkle hero, shortcuts reminders, and a Direct Task Launcher with segmented AGY / Claude engine picker.
5. **Artifacts (`ArtifactsWidget`, `src/artifacts_widget.py`, #063 MM13)**:
   * Starts hidden; the shelf's **Artifacts** pill summons it at the right edge. Every middle-man document and figure, newest first under day headers; selecting one shows a preview (a figure's PNG scaled to fit; a document in a `MathTextView`, up to its first 50,000 characters) and its versions (`‹ v2 of 3 ›`).
   * **Open** dismisses Full Shadow first (it is full-screen and topmost, so QuickLook would open behind it), then opens the version shown through `open_version` (§12). **Save as** copies the version shown where the user picks.
   * It only reads. It refreshes each time Full Shadow opens. Loads run on worker threads and come back through Qt signals.
6. **Screen Capture Exclusion**: `OverlayWindow` and `DashboardCanvas` register with the capture guard (§ invariant 3, #031). They are excluded from Shadow Cursor's own screenshots, so vision captures inspect only the underlying desktop and user applications, and otherwise stay visible to the user's capture tools unless the tray's **Hide from screen capture** is on.

---

## 9. The HUD & Reading Panel (#062)

The HUD is the place to read a back-and-forth with an agent next to the thing on screen. It is one frameless, translucent, topmost `Tool` window (`HudWindow`, `src/hud.py`): a prompt bar on top and the `ReadingPanel` below it.

```
+--------------------------------------------------------------+
| [Middle-man]                         (eye) (pin) (–) (×)      |  <- top strip: who answers, window controls
| +----------------------------------------------------------+ |
| | Ask the middle-man… (Ctrl+Space to send)                 | |  <- prompt box: wraps, 1 to 4 lines, then scrolls
| | [Claude Sonnet  High]                  (camera) | (send) | |  <- toolbar row
| +----------------------------------------------------------+ |  the bar: 108 px for one line, +19 px a line (#097)
+--------------------------------------------------------------+
|  [Capsule · claude] [camera]                          14:02   |
|  Where is the Format Painter?                                 |  <- one exchange card
|  Short · Frontline · shown on card · 3.2s                     |
|  It's on the Home tab, in the Clipboard group.                |
|                                                               |
|  [HUD · claude]                                       14:05   |
|  And how do I keep it on?                                     |
|  Short · Frontline · shown in panel · 2.8s                    |
|  Double-click the brush…                                      |
+--------------------------------------------------------------+
```

* **Summon and focus.** A double tap of `Ctrl + Alt + Space` hands the capsule's text to `HudWindow.summon()`. The HUD remembers the window the user was in (`previous_hwnd`, kept current through `WM_ACTIVATE`), and gives focus back to it after a send, on `Esc`, on minimize and on close. **Hover, waking and an arriving answer never call `activateWindow`.** Only a click or the hotkey gives the HUD focus.
* **Placement.** Every placement, drag and resize goes through `hud_rect()` (`src/overlay_geometry.py`), which keeps the HUD inside the monitor's margin box. So it can never contain a monitor, and Windows never counts it as a full-screen app.
* **Layering.** `LAYER_ORDER = ("bar", "cursor", "card", "hud", "drawings")` (`src/zorder.py`): the HUD sits under the shadow cursor and the card, and over the drawings.
* **The reading panel.** One `ExchangeView` per exchange of a `Thread` (§10): the prompt with its surface chip, a camera mark when a screenshot went with it and the time; then each visible part under its label, in a selectable `MathTextView`. A running exchange shows a live status line. It loads the latest 30 exchanges on first show and older ones when scrolled to the top, keeping the reader's place.
* **Presence** (`src/hud_presence.py`, Qt-free, with an injected clock). `HudPresence` turns focus, pointer, tick, answer, minimize and restore inputs into a `PresenceView`:

  | State | When | Panel | Bar |
  |---|---|---|---|
  | `in_use` | focus, or the pointer resting on the HUD for 0.5 s | rolled down, background at 0.92 | solid |
  | `clearing` | focus and pointer both gone | rolled down; background and border fade out, only the cards stay | solid, rounded into a capsule |
  | `rolled_up` | 4 s later | rolled up | solid |
  | `dormant` | 2 s later | rolled up | a 3 % fill and a faint outline |
  | `minimized` | the minimize button | hidden | a 44 px icon, with a dot when an answer is unread |

  An answer to a HUD prompt wakes the panel without focus and holds it for 6 s. The dormant bar keeps a painted fill of about 3 % alpha, never 0: a layered window passes the mouse through fully transparent pixels, so a clear bar could not be woken.
* **The pointer watch.** Qt sends no enter or leave event when the cursor crosses fully transparent pixels. So while a countdown runs or the pointer is believed inside, each tick compares the real cursor position with the HUD's frame (`_sync_pointer`). A closing or hidden HUD never acquires the pointer.
* **The bar (#097).** A top strip (the target, then keep shown, pin, minimize and close) above a prompt box (`HudPromptBox`) holding a `QPlainTextEdit` input (`HudPromptEdit`) and a toolbar row (`HudEngineButton`, `HudCameraButton`, `HudSendButton`). Ctrl + Space sends, Enter types a new line, Tab cycles the engine, Up and Down move the caret; the capsule's keys are unchanged and both go through `handle_prompt_shortcut` (`src/prompt_bar.py`). The bar's height is computed, not measured: `live_bar_height()` = `bar_height` (108) + (lines − 1) × `input_line_step` (19), lines from a `QTextLayout` at the wrap width, capped at `max_input_lines` (4); `dormant` uses 108. `_relayout_for_bar_change` keeps the top edge fixed and shrinks the panel, moving the HUD up only to keep 160 px of panel, and never writes the saved position.
* **Window controls.** Drag by the top strip's empty space (the prompt box starts no drag); resize from the panel's sides, bottom and bottom corners (a drag that changes the width moves only an outline, `src/resize_outline.py`, and the HUD is resized once on release, #157); keep shown (#096: the presence decays no further while it's on); pin; minimize; close. `hud.json` under `%LOCALAPPDATA%\ShadowCursor` holds keep-shown, the pin, the pinned position and the size. It is plain JSON, never `QSettings`, which writes the registry.
* **Painting rules.** The bar fill, the panel fill, the outlines and the fades are painted from three numbers (`bar_alpha`, `panel_alpha`, `outline_alpha`) that a `QVariantAnimation` moves. No `QGraphicsEffect`, no `setWindowOpacity`, and **no `setStyleSheet` after construction**: a style sheet set on the panel re-polishes every widget in it, which cost about 90 ms per fade frame before the fix. `ReadingPanel` paints its fill and border in its own paint event.
* **Text layout cost.** `MathTextView.heightForWidth` answers from a per-document cache of width → height and never leaves the document at a candidate width. Math bodies in the HUD rebuild once, 120 ms after a resize settles (`defer_math_rebuild_ms`); plain text re-wraps live. A panel that builds only the visible exchanges was considered and not built; see backlog #066.

---

## 10. The Conversation Store & Model (#062)

* **One store for every agent** (`src/conversation_store.py`, Qt-free). Two tables in the existing `%LOCALAPPDATA%\ShadowCursor\orchestration.sqlite` (ledger schema 6, now 7: #063 MM11 added the `artifacts` table, §12):
  * `sessions`: one row per agent session, with its role (`frontline`, `middleman`, …), engine, model, an optional run, the previous session it continues, and `legacy` for imported days;
  * `entries`: one row per prompt, reply or error, grouped by `exchange_id`, with the kind, the form (`short`/`long`), the surface (`capsule`/`hud`), where it was shown (`card`/`panel`), the agent, the text, the screenshot path, the tags and the timings.
* **Writes.** `ConversationStore` is a background writer: `record_turn` enqueues one write when a turn ends, so a busy database never stalls the Qt thread. A reply's `shown_on` follows its surface: `capsule` → `card`, `hud` → `panel`. Nothing is written when `HistoryConfig.record_transcript` is off.
* **Reads.** `exchanges(role=…, before_seq=…, limit=…)` pages a role's exchanges, oldest first. `list_sessions` lists the store's sessions alongside the orchestration runs' orchestrators and workers. SQLite connections are per thread; a reader thread closes its own.
* **The one-time import.** Each existing `transcripts\<date>.jsonl` day became a `legacy` frontline session (`conversation_imports` marks what was imported). The daily files are left in place and no longer written. The Work Log reads the store.
* **The in-memory model** (`src/conversation.py`, `QObject`s and signals, no widgets):
  * `Exchange`: one prompt and its reply `Part`s, with a state (`queued`, `running`, `answered`, `error`, `cancelled`) and a live status line that exists only in memory;
  * `Part`: a `reply` or `error`, and since #063 a `thought`, `tool`, `notice` or `artifact` part of the middle-man's, labelled by `part_label`, for example "Short · Frontline · shown on card" or "Long · Middle-man". A short reply is hidden when a long one exists. An elevation card is a `notice` carrying `data.elevation`;
  * `Thread`: the exchanges for one target, at most 200 in memory, with `load_latest` and `load_older` reading the store on a short-lived thread and deduplicating by `exchange_id`;
  * `Conversations`: threads keyed by target (`"frontline"` today). A bare `Conversations()` is in-memory only; `main.py` passes the real store.
* **Screenshots** are never deleted: a turn's capture moves to `archive\screenshots\<date>\` when the turn ends (`src/transcript.py`).

---

## 11. The Orchestration Engine (#038), in brief

The full design is in internal notes. The shape:

* **An Orchestrator Agent drives each run.** The frontline hands it a request (`Alt + F1`); it plans tasks through `planner.py`, spawns workers, reads their reports, and decides what merges. `RunHost` (`src/orchestration/orchestrator.py`) starts, feeds, resumes and shuts down its resident session; there is one live run per repository.
* **Workers** (`worker.py`) each run one task set in their own git worktree and branch (`worktree.py`), and finish through a checked close operation that syncs, verifies and merges the recorded tip.
* **The scheduler** (`scheduler.py`) is mechanics, not decisions: spawn, stop, deliver messages, enforce the budgets (at most 3 workers at once; per run, 5 spawns and one hour; 200 turns per worker), and reconcile after a crash.
* **Off by default (#169).** `OrchestrationConfig.enabled` comes from `SHADOW_CURSOR_ORCHESTRATOR_ENABLED` and applies at the next start. Off means not started and not offered, not "not imported": `main.py`, the capsule's hand-off, the dashboard, the settings pages and the middle-man's host and tools each check it, and unfinished runs stay in the ledger untouched. The ledger, the shared Claude login and the Target page's helpers stay in use (#170).
* **The ledger** (`ledger.py`) is the only writer of run state: runs, tasks, workers, events, messages, mail, notifications and approvals, in the same `orchestration.sqlite`.
* **Agents act through tools.** Each agent's own MCP server calls the bridge's `/orch/*` endpoints with a per-session identity token; `ToolService` (`mcp_tools.py`) carries the call to the scheduler, the planner or the ledger.
* **Guardrails are fixed in code.** `policy.check_command` is the shell allowlist and folder boundary for every agent, enforced by a fail-closed `PreToolUse` hook for Claude and by the `run_command` tool for AGY. Command approvals are denied by construction; the bypass audit is backlog #058.
* **Models.** Orchestrator: `claude-opus-5-5` or `gemini-4-neon-high`. Workers: `claude-sonnet-5-5` or `gemini-helium-medium`. Claude agents share one login, `python -m src.engine_profiles login agents`.
* **The UI follows the run.** `RunWatcher` (`src/run_watcher.py`) is the app's one poll of the live run; the dashboard's Chat rooms, Swarm cards, run controls, toasts and the ambient pill read from it.

---

## 12. The Middle-man Agent (#063)

The plan is internal notes. The middle-man is the third agent, between the frontline (quick pointing answers, §7) and the orchestrator (work in a repository, §11): a patient explainer for questions that need more than a sentence. It is the HUD's default target; the HUD's target chip switches to the frontline.

* **The session** (`src/middleman/session.py`). One resident CLI per app run, on Claude (`claude-opus-5-5`, high effort) or AGY (`gemini-helium-medium`); the HUD's model badge switches it while idle. It shares the worker's engine code but has no run and never writes the ledger. **It has no shell:** on Claude its only built-in tools are Read, Glob and Grep, and `_start_check` refuses any other `--tools`; on AGY it has read grants only. It stops after 30 idle minutes and starts again on the next prompt.
* **What it may read** (`src/middleman/access.py`). Read roots: `SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS`, else the orchestration target repo. A root is refused if it is a drive root, the home folder or above it, or inside `%LOCALAPPDATA%\ShadowCursor`. Deny rules come from a built-in list and each root's `.shadowcursorignore` (a subset of `.gitignore`), turned into concrete paths for the engines and checked again by the app's own file tools. Everything fails closed.
* **The host and the controller.** `MiddlemanHost` (`host.py`) owns the session, its listener and the tool service, off the Qt thread. `MiddlemanTurns` (`turns.py`) is the Qt-side controller: it queues prompts from the HUD, streams text into the exchange (`StreamingBody`, §9), shows tool lines, holds back a trailing tag block while streaming, and records every part in the store (§10). One timeline holds both agents' exchanges.
* **The app's tools** (`tools.py`, `service.py`). Each session gets the app's MCP server in the `middleman` role with a per-session token; calls go through the bridge's `/mm/call` to `MiddlemanToolService`:
  * `look`: a fresh screenshot of the user's screen (an image block on Claude, a file path on AGY). `SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA=1` allows it only with the camera on;
  * `propose_elevation`: proposes work for the orchestrator (below);
  * `create_artifact`, `update_artifact`, `list_artifacts`, `read_artifact`: documents;
  * `create_figure`, `update_figure`: figures. `read_artifact` on a figure returns its spec and the rendered PNG: as an image on Claude and Pi, and on AGY as a copy named `figure-<session>.png` in the capture folder, one at a time, which the model opens with `view_file`. The artifacts folder stays outside the read roots;
  * on AGY, `list_files` and `search_files` (`files.py`), because AGY doesn't use its own.
* **Pointing.** The middle-man ends an answer with the same tags as the frontline, against the latest screenshot of the question (the last `look`, else the one sent with it), plus `[CARD:…]` for a one-line takeaway shown on the response card.
* **Elevation (MM10).** With the orchestrator off the tool isn't offered. `propose_elevation(goal, notes, artifacts?)` never starts anything. The HUD shows an `ElevationCard` with the goal, the notes, the target repo and what goes along (recent exchanges up to a budget, the latest screenshot, chosen artifacts). Only the user's **Approve** hands it to the orchestrator through `RunHost`; Decline drops it, and a card from an earlier app run is expired. `RunHost.elevation_target` refuses a target that isn't a git repository before a card is shown. The outcome is told to the middle-man at its next turn.
* **Documents (MM11)** (`artifacts.py`). Markdown with math, at most 200,000 characters and 50 versions each, saved as `v<N>.md` under `%LOCALAPPDATA%\ShadowCursor\artifacts` and indexed in the ledger's `artifacts` table (migration 7). The agent never chooses a path. **Open** builds a preview copy for QuickLook (`build_preview`: backslashes in math doubled, dollars outside math escaped, `<` and `![` escaped outside fenced code, because QuickLook's Markdown viewer renders raw HTML) and runs `SHADOW_CURSOR_QUICKLOOK_COMMAND` (default `ql`); without it, the source opens in the default app. Known gaps: backlog #066 item 14.
* **Figures (MM12)** (`figures.py`, `figure_render.py`). The agent sends a declarative JSON spec: function curves, point and line series, bars, shaded regions, marked points, annotations, axes and labels with math. `check_spec` checks every field and cap. Expressions are parsed with `ast` and computed by the app's own walker over numpy arrays: arithmetic (`^` is a power), `x`, `pi`, `e`, `tau` and named maths functions, nothing else. The drawing runs as `python -m src.middleman.figure_render` in its own process (started in the repository's folder, the spec on stdin, a private `MPLCONFIGDIR`, the Agg canvas, TeX off), with a 20 s limit, and writes `v<N>.png`, a 320 px thumbnail and the spec.
* **Where they show.** In the HUD, an `ArtifactRow` under the exchange that made it (title, kind and version, a first line or a thumbnail, **Open** and **Save as**; the HUD minimizes first on Open). In Full Shadow, the Artifacts widget (§8). Both go through `open_version` and `save_version` in `artifacts.py`.
* **Instructions** (`instructions.py`): the system prompt (role, Markdown and math, screenshots and `look`, files, documents, figures, elevation, pointing tags), AGY's first-turn lines, and the `[DEEPER]` hand-off text. The user reviews the whole wording in MM14.
* **Not yet:** memory across sessions (backlog #071), reading PDFs (#075), seeing its own figures (#076), an artifact viewer of the app's own (#077).
