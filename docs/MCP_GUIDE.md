# Shadow Cursor — MCP Integration Guide

The Shadow Cursor Model Context Protocol (MCP) server provides native, prompt-free tool execution for local AI agents.

* **Server Script:** [`src/mcp_server.py`](../src/mcp_server.py)
* **Transport:** Standard I/O (stdio JSON-RPC 2.0)
* **Underlying Engine:** Shadow Cursor REST Bridge (`http://127.0.0.1:32123`)
* **Authentication:** On startup, Shadow Cursor writes a random bridge token to `%LOCALAPPDATA%\ShadowCursor\bridge_token` (owner-only ACL). `src/mcp_server.py` reads `SC_BRIDGE_TOKEN` first, then falls back to that file, and sends `X-Shadow-Token` on every overlay/bridge request. If writing the protected token file fails on startup, Shadow Cursor still starts with an in-memory token only and external clients are refused until the next clean start. (Isolated agent profiles use `/orch/*` and `/mm/*` with their own `Authorization: Bearer` session tokens and never receive `SC_BRIDGE_TOKEN`.)

---

## 1. Claude Code (Anthropic)

Add the Shadow Cursor MCP server to your Claude Code environment with a single terminal command:

```powershell
claude mcp add shadow-cursor python C:/path/to/shadow-cursor/src/mcp_server.py
```

### Manual Configuration
Alternatively, add it directly to your `claude.json` or `.mcp.json`:

```json
{
  "mcpServers": {
    "shadow-cursor": {
      "command": "python",
      "args": ["C:/path/to/shadow-cursor/src/mcp_server.py"]
    }
  }
}
```

Once added, Claude Code can automatically call:
* `point(x=..., y=..., label="Click here")`
* `caption(text="Searching code...")`
* `screenshot()`
* `clear()`

---

## 2. Antigravity (Google DeepMind)

In Antigravity, MCP servers can be configured in your app configuration directory (`~/.gemini/antigravity/mcp/shadow-cursor/`):

1. Create directory:
   `%USERPROFILE%/.gemini/antigravity/mcp/shadow-cursor/`
2. Add tool schemas or register in your agent configuration:
   ```json
   {
     "mcpServers": {
       "shadow-cursor": {
         "command": "python",
         "args": ["C:/path/to/shadow-cursor/src/mcp_server.py"]
       }
     }
   }
   ```

---

## 3. OpenClaw

OpenClaw can connect via either **MCP** or **Direct REST**:

### Option A: Via MCP (Recommended)
Add to OpenClaw's MCP config:

```json
{
  "mcpServers": {
    "shadow_cursor": {
      "command": "python",
      "args": ["C:/path/to/shadow-cursor/src/mcp_server.py"]
    }
  }
}
```

### Option B: Via Direct REST Bridge (OpenClicky Standard)
If using OpenClaw's autonomous computer-use vision loop, target the bridge URL directly:
```
http://127.0.0.1:32123
```
* Point action: `POST http://127.0.0.1:32123/cursor`
* Screen capture: `POST http://127.0.0.1:32123/screenshot`

---

## 4. Hermes Agent (Nous Research)

In Hermes Agent's tools or MCP configuration:

```json
{
  "tools": {
    "mcpServers": {
      "shadow-cursor": {
        "command": "python",
        "args": ["C:/path/to/shadow-cursor/src/mcp_server.py"]
      }
    }
  }
}
```

---

## Available Tools Reference

| Tool | Parameters | Description |
| :--- | :--- | :--- |
| `point` | `x: int`, `y: int`, `label: str`, `duration: float`, `color: str` | Dispatches the cursor along a Bézier curve to $(x, y)$, displays the label bubble, and holds before returning. |
| `place_markers` | `markers: list[dict]`, `clear_existing: bool`, `duration: float`, `effects: list` | Drops labelled circle pins across the screen for tours; pass `effects: ["pulse"]` to make them pulse. |
| `draw_shapes` | `shapes: list[dict]` (each with `kind`: `marker`, `highlight`, `note`, `line`, `arrow`, `path`, `ellipse`, `mark` or `spotlight`; markers, highlights and notes have `x`, `y`; highlights also `w`, `h`; notes also `text`; lines and arrows have `from` and `to` as `[x, y]` and optional `heads` (`none`, `start`, `end`, `both`); paths have `points` (2 to 64 of `[x, y]`) and optional `closed`, `smooth`; ellipses have `x`, `y` (the centre), `rx` and optional `ry` (a circle without it); marks have `x`, `y`, `w`, `h` and optional `style` (`underline` or `strike`); spotlights have `x`, `y` with `r` (16 to 4000), or a box `x`, `y`, `w`, `h` to circle, and dim the screen except that circle (up to 8 at once); strokes, ellipses and marks also take `width` (`thin`, `normal`, `thick`), `label`, `color`), `clear_existing: bool`, `duration: float`, `effects: list` | Draws markers, highlights, notes, lines, arrows, paths, ellipses, marks and spotlights in one call; `clear_existing` (default true) replaces what you drew before. |
| `highlight` | `regions: list[dict]` (`x`, `y`, `w`, `h`, `label`, `color`), `clear_existing: bool`, `duration: float` | Draws labelled boxes around larger areas such as panels or dialogs (default 8 s). |
| `caption` | `text: str`, `duration: float` | Displays a status/thinking banner ribbon across the top of the screen. |
| `screenshot` | `screen: int`, `scale: float` | Captures the desktop surface and returns metadata and the image for vision inspection. |
| `clear` | *(None)* | Clears all active speech bubbles, markers, highlights, and captions immediately. |
| `status` | *(None)* | Returns bridge health, active mode, and virtual screen resolution. |

---

## Testing the MCP Server Manually

You can test the MCP server anytime using the automated test suite:

```powershell
python tests/test_mcp.py
```
