# 👤 Shadow Cursor

> **Autonomous AI Cursor Overlay & Agent Guidance System for Windows**  
> A transparent, non-activating, click-through desktop overlay that allows AI agents (Antigravity, Claude Code, Hermes, OpenClaw) to guide, point, and highlight on-screen elements without stealing focus or interrupting your work.

> **Disclaimer: built with AI.** Most of the code in this project was not written by hand. It was built using Google's Gemini and Anthropic's Claude models, with me directing the work and making the decisions.

---

## 🌟 What is Shadow Cursor?

Traditional desktop overlays either steal window focus, block mouse clicks, or get minimized when you work inside fullscreen applications. 

**Shadow Cursor** solves this by establishing a zero-friction visual bridge between your desktop and your local AI coding agents:
1. **Idle "Shadow" Mode:** While you work, the AI's pointer glides smoothly behind your real mouse cursor like a discreet shadow.
2. **Action "Flight" Mode:** When an AI agent needs to point something out, highlight a button, or guide your attention, the pointer detaches and sweeps across your screen along a smooth quadratic Bézier curve ($B(t)$ swoop), lands on the target coordinate, reveals an interactive label bubble, and returns back to your cursor.
3. **100% Click-Through:** Mouse clicks and keypresses pass straight through to whatever game, IDE, or browser is active. Focus is never stolen.
4. **Agent Decoupled:** Driven by a local HTTP bridge (`http://127.0.0.1:32123`) matching the OpenClicky standard. Any agent runtime can command the overlay via simple JSON payloads.
5. **A built-in assistant:** A prompt capsule by your cursor for quick pointing questions, and a HUD with a reading panel for a longer back-and-forth next to the thing on screen, with Markdown and math. In the HUD you talk to the **middle-man**, an explainer that can look at your screen, point, read your project's files, write documents and draw figures, and, with the orchestrator on, propose work for it.
6. **Full Shadow:** A dashboard (`Alt + F2`) for your artifacts, the work log and settings. It can also run an Orchestrator Agent that plans coding work and runs worker agents in their own git worktrees, under guardrails fixed in code; the orchestrator is off unless you turn it on.

**Where it comes from.** Shadow Cursor is inspired by Farza's [Clicky](https://github.com/farzaa/clicky) and Jason Kneen's [OpenClicky](https://github.com/jasonkneen/openclicky), which run only on macOS (AppKit, SwiftUI, ScreenCaptureKit). It brings the same idea to Windows:
- **The platform:** Win32, the Desktop Window Manager and PyQt6.
- **The agents:** they are decoupled from the renderer by the local HTTP bridge.

---

## 🏗️ Architectural Overview

```
                      ┌────────────────────────────────────────┐
                      │            Local AI Agents             │
                      │  (Antigravity, Claude, Hermes, Custom) │
                      └───────────────────┬────────────────────┘
                                          │  HTTP POST / JSON
                                          ▼
                      ┌────────────────────────────────────────┐
                      │    Shadow Cursor Bridge (FastAPI)      │
                      │           127.0.0.1:32123              │
                      │  • /cursor     • /cursors  • /caption  │
                      │  • /screenshot • /clear    • /highlight│
                      └───────────────────┬────────────────────┘
                                          │  Thread-safe Queue
                                          ▼
                      ┌────────────────────────────────────────┐
                      │   Windows DWM Transparent Canvas       │
                      │  (PyQt6 + Win32 Extended Window API)   │
                      │  • WS_EX_TOPMOST                       │
                      │  • WS_EX_TRANSPARENT (Click-Through)   │
                      │  • WS_EX_NOACTIVATE (Zero Focus Stolen)│
                      │  • WS_EX_LAYERED (Alpha Blending)      │
                      │  • 60 FPS Bézier Flight Animator       │
                      └────────────────────────────────────────┘
```

---

## 🖥️ Windows & Fullscreen Compatibility

* **Borderless Fullscreen & Desktop Apps (100% Supported):** Browsers (Chrome/Dia/Edge), VS Code, Windows Terminal, and borderless games allow the DWM compositor to render the Shadow Cursor directly on top while user input continues underneath.
* **Windows 10/11 Fullscreen Optimizations (FSO Supported):** Modern games running under Windows FSO (Independent Flip) support DWM overlays without resolution hitching.
* **Focus Protection:** The overlay is created with `WS_EX_NOACTIVATE` + `WS_EX_TRANSPARENT` (plus Qt's `WindowDoesNotAcceptFocus` and `WA_TransparentForMouseEvents`), and every Z-order reassert uses `SWP_NOACTIVATE`, so typing or clicking in active windows is never interrupted.
* **Visible to screen capture, except in its own screenshots (#031):** The overlay, the prompt capsule, the response card, the HUD and the dashboard show up in the Snipping Tool (`Win + Shift + S`), screen recording and screen sharing. They are hidden (`WDA_EXCLUDEFROMCAPTURE`) only for the ~34 ms of Shadow Cursor's own screenshot, so the model always sees your screen without Shadow Cursor on it. A stream may lose a frame at that moment.
* **Hide from screen capture:** right-click the tray icon. **Hide from screen capture** hides every Shadow Cursor window from all capture tools for this session (for example to stream without showing your prompts). **Always hide from screen capture at startup** turns it on at every launch; it is saved in `%LOCALAPPDATA%\ShadowCursor\capture.json`.

---

## 🚀 Quick Start

### 1. Requirements
* Windows 10/11 (64-bit)
* Python 3.10+
* Dependencies:
  ```bash
  pip install -r requirements.txt
  ```

### 2. Run the Overlay
```bash
python src/main.py
```
Press `Ctrl + C` in the same terminal to quit cleanly. Only one Shadow Cursor runs at a time: a second start says it's already running and exits.

### 2b. Start from the Start menu
Task Manager names a process after its executable, and `python src/main.py` runs as "Python". `tools/install_launcher.py` builds Shadow Cursor's own launcher, a copy of `pythonw.exe` named `ShadowCursor.exe` (description "Shadow Cursor", the tray glyph as its icon, Python's runtime DLLs beside it), and adds Start-menu shortcuts that run the app with it on your existing Python and packages. `python src/main.py` keeps working as before. Only one Shadow Cursor runs at a time: a second start says it's already running and exits.

```bash
# Build the launcher (under %LOCALAPPDATA%\ShadowCursor\launcher) and add the "Shadow Cursor" shortcut
python tools/install_launcher.py
```
Run it with `python`, from any folder. Quit Shadow Cursor first when you rebuild: the installer refuses while it runs, since a running `ShadowCursor.exe` can't be replaced. Run it from the base Python, not a venv; it refuses there too, as the launcher would miss the venv's packages.

**One shortcut per setup.** `--name` adds a shortcut called "Shadow Cursor (NAME)"; `--target-repo` is the repository the orchestrator works on and the middle-man may read (any existing folder; it needn't be a git repository, but orchestration runs are refused in one that isn't, and the middle-man can't read a drive root, your home folder, `C:\Projects` itself or `%LOCALAPPDATA%\ShadowCursor`); `--set NAME=VALUE` sets any `SHADOW_CURSOR_*` setting (upper-case names only), repeatable:
```bash
python tools/install_launcher.py --name Work --target-repo C:/Projects/Work
python tools/install_launcher.py --name Agy --set SHADOW_CURSOR_MIDDLEMAN_ENGINE=agy
```
The plain "Shadow Cursor" shortcut has no flags, so it targets this repository, like `python src/main.py` run from here. The same flags work on the command line: `python src/main.py --target-repo C:/Projects/Work --set SHADOW_CURSOR_MIDDLEMAN_ENGINE=agy`. A bad flag is refused with a message (a message box when started from a shortcut).

**Switching the target while the app runs.** In Full Shadow (`Alt + F2`), the **Settings** widget's **Target & trust** page switches the target, and the choice is kept across restarts in `settings.json`. A new folder starts read-only: the middle-man can read it, but hand-offs are refused until you trust it there. Each trusted folder keeps its own verify command, which runs in a worker's worktree before its work is merged; leave it blank for a folder with no tests, such as a vault. A change to it applies from the next close. A switch or a revoke that would stop a run asks first. A target set with `--target-repo` or `SHADOW_CURSOR_TARGET_REPO` is locked for that launch. The plain shortcut targets this repository only until you've picked a target. With the orchestrator off, the page only switches the folder the middle-man reads.

**Letting the middle-man read several folders.** The orchestrator works on one repository, but the middle-man can read more than one folder. `SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS` lists them, separated by `;`. This shortcut keeps the orchestrator on Work and lets the middle-man read Work and this repository:
```bash
python tools/install_launcher.py --name Multi --target-repo C:/Projects/Work --set "SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS=C:/Projects/Work;C:/Projects/Automation/shadow-cursor"
```
The list replaces the target repository for the middle-man, so include the target if it should stay readable. Keep the quotes: without them the shell ends the command at the `;`. The installer doesn't check these folders, and the same limits as the target apply, so one missing or refused folder stops the middle-man's session from starting. Each folder can have its own `.shadowcursorignore`.

**Which value wins:** a flag, then an environment variable, then a saved value in `%LOCALAPPDATA%\ShadowCursor\settings.json`, then `.env`, then the default. Put settings you want on every launch in `.env` (copy `.env.example`); a shortcut or the environment overrides it for that launch. Tests ignore `.env`.

**Every setting `--set` takes.** A shortcut carries only `--target-repo` and `--set`; `--demo` works on the command line only. Each name below starts with `SHADOW_CURSOR_`:

| Group | Settings |
|---|---|
| Target | `TARGET_REPO` |
| Orchestrator | `ORCHESTRATOR_ENABLED`, `ORCHESTRATOR_ENGINE`, `ORCHESTRATOR_CLAUDE_MODEL`, `ORCHESTRATOR_CLAUDE_EFFORT`, `ORCHESTRATOR_AGY_MODEL` |
| Workers | `WORKER_CLAUDE_MODEL`, `WORKER_CLAUDE_EFFORT`, `WORKER_AGY_MODEL` |
| Middle-man | `MIDDLEMAN_ENABLED`, `MIDDLEMAN_ENGINE`, `MIDDLEMAN_READ_ROOTS`, `MIDDLEMAN_AUTO_DEEPER`, `MIDDLEMAN_LOOK_REQUIRES_CAMERA` |
| Middle-man's models | `MIDDLEMAN_CLAUDE_MODEL`, `MIDDLEMAN_CLAUDE_EFFORT`, `MIDDLEMAN_AGY_MODEL`, `MIDDLEMAN_PI_MODEL`, `MIDDLEMAN_PI_THINKING` |
| Middle-man's folders | `MIDDLEMAN_ARTIFACTS_DIR`, `MIDDLEMAN_FIGURE_CACHE_DIR` |
| Hermes | `HERMES_BIN`, `HERMES_MODEL`, `HERMES_REASONING`, `HERMES_TURNS_PER_SESSION`, `HERMES_WORKSPACE` |
| Pi and Ollama | `PI_BIN`, `PI_MODEL`, `PI_EFFORT`, `PI_VISION_MODELS`, `PI_OLLAMA_ENDPOINT`, `PI_OLLAMA_API_KEY`, `OLLAMA_KEY_SCRIPT` |
| Interface and other | `RESPONSE_HOLD_SEC`, `DRAWING_ENGINE`, `QUICKLOOK_COMMAND`, `DEV_SCRIPT` (runs a Python file at startup) |

`--set` refuses `DESKTOP_TESTS`, `SKIP_DOTENV` and `INSTANCE_MUTEX`. It doesn't check that a name exists, so a misspelled setting is ignored without a message. A shortcut stores its flags as plain text, so keep `PI_OLLAMA_API_KEY` in `.env`.

**Ollama keys.** Pi and the Ollama web tools use your local Ollama unless you give them a way to reach Ollama Cloud: `PI_OLLAMA_API_KEY`, or `OLLAMA_KEY_SCRIPT`, the full path of a Node script that prints a key (run with `node`; no default). With a script set, the default endpoint is Ollama Cloud. When an Ollama call fails and neither is set, the error names these settings.

**No console.** The launcher has no console window, so stdout, stderr and the log go to `%LOCALAPPDATA%\ShadowCursor\logs\shadow-cursor.log` (the previous run's is kept as `shadow-cursor.log.1`). Quit from the tray icon; there is no `Ctrl + C`.

**After a Python upgrade** the launcher no longer matches. Started with `python src/main.py`, the app prints `The Start-menu launcher was built for another Python; run: python tools/install_launcher.py`; run that to rebuild it.

Other installer options:
```bash
python tools/install_launcher.py --list              # the shortcuts and their arguments
python tools/install_launcher.py --remove Work      # delete one shortcut ("--remove default": the plain one)
python tools/install_launcher.py --uninstall         # delete the launcher folder and the shortcut folder, nothing else
python tools/install_launcher.py --root /tmp/sc-test --shortcut-dir "/tmp/sc-test/Shadow Cursor"   # a dry run elsewhere
```
`--root` (default `%LOCALAPPDATA%\ShadowCursor`) and `--shortcut-dir` (default the Start menu's "Shadow Cursor" folder) move everything, for dry runs; for `--uninstall` the shortcut folder must be named "Shadow Cursor". The installer lists every file and shortcut it writes.

**Which process is which in Task Manager:** "Shadow Cursor" is the app. The "Python" entries are its helpers (the app's MCP server, the figure renderer and the command hook), which keep running on the base `python.exe`. `claude`, `agy` and `pi` are the engines.

### 3. Send a Command to the Shadow Cursor
Using `curl` or any agent script. Every command needs the token the app writes at startup to `%LOCALAPPDATA%\ShadowCursor\bridge_token` (readable only by you), sent as `X-Shadow-Token`; `clients/python_client.py`, `clients/test_curl.sh` and the MCP server read it themselves (or `SC_BRIDGE_TOKEN`, if set).

```bash
TOKEN=$(cat "$LOCALAPPDATA/ShadowCursor/bridge_token")

# Fly to (640, 420) and display a label bubble
curl -X POST http://127.0.0.1:32123/cursor \
  -H "X-Shadow-Token: $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"x": 640, "y": 420, "label": "Click this button", "duration": 3.0}'

# Display caption text
curl -X POST http://127.0.0.1:32123/caption \
  -H "X-Shadow-Token: $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text": "Analyzing your screen..."}'

# Capture desktop screenshot for AI reasoning
curl -X POST http://127.0.0.1:32123/screenshot -H "X-Shadow-Token: $TOKEN"
```

See [`API.md`](API.md) for every endpoint (`/cursor`, `/cursors`, `/highlight`, `/shapes`, `/caption`, `/clear`, `/screenshot`, `/status`).

### 4. Use the Prompt Capsule
Press **`Ctrl + Alt + Space`** to open the prompt capsule next to your cursor, type a question, and submit with **`Ctrl + Space`**.
* **`Tab`** switches engine (`↑` / `↓` move the caret): **Claude** (default, `claude-sonnet-5-5`, medium effort) or **AGY** (`gemini-helium-medium`). The `claude` and `agy.exe` CLIs must be installed and signed in; Claude needs a one-time `python -m src.engine_profiles login claude`. A local **Hermes** engine is optional.
* Shadow Cursor screenshots the monitor under your mouse, the model answers with a short sentence plus reply tags (`[POINT]`, `[MARKER]`, `[HIGHLIGHT]`, `[NOTE]`, `[ARROW]`, `[PATH]`, `[CAPTION]`, `[CLEAR]`), and the tags are drawn on screen. The answer shows on a response card by the cursor, with Markdown and math.
* **`Ctrl + Shift + S`**, or the camera button, sends the next prompt without a screenshot. It turns back on after each send.
* **`Alt + F1`** hands the prompt to the Orchestrator Agent instead, when it is on (see step 7); when it is off, a card says so.
* **`Shift + Esc`** cancels the running and queued prompts, from any app while one is queued or running (an orchestrator run is never stopped by it); **`Esc`** hides the capsule.

### 5. Use the HUD and Its Reading Panel
**Double tap `Ctrl + Alt + Space`** to turn the capsule into the HUD: a prompt bar with a reading panel below it. The prompt wraps and grows up to 4 lines; **`Ctrl + Space`** sends, **`Enter`** starts a new line, and **`Tab`** switches engine (`↑` / `↓` move the caret).
* **It stays up.** After you send, your typing goes back to the app you were in, and the answer appears in the panel. Capsule prompts show up in the same conversation, labelled "shown on card".
* **Keep it shown.** The eye button in the bar's top strip keeps the HUD fully shown while you work elsewhere, until you turn it off. It's remembered across restarts.
* **It gets out of the way.** When you stop using it, the panel's background clears, the panel rolls up, and the bar fades to a faint strip. Rest the mouse on it for half a second to bring it back; that never takes focus. An answer arriving brings it back too.
* **Read and copy.** Click into the panel to select text; `Ctrl + C` copies, with formulas as LaTeX. Scroll to the top to load older days.
* **Move it.** Drag by the bar's top strip, resize from the panel's edges, pin it to reopen in the same place after a restart, or minimize it to a small icon (a dot marks an unread answer).
* The capsule's other keys apply. **`Esc`** gives focus back to your app, and the HUD stays.

### 6. Ask the Middle-man
The HUD's target chip shows who answers: **Middle-man** (the default) or **Frontline** (the capsule's quick pointing agent). Click it to switch.
* **Longer answers.** The middle-man writes as much as the question needs, streamed into the panel, with Markdown and math. It runs on Claude (`claude-opus-5-5`, high effort) or AGY (`gemini-helium-medium`); `Tab` or a click on the engine label switches it while it's idle.
* **Your screen.** With the camera on, your screenshot goes with the question; it can also take a fresh one with `look`. It can point and mark things like the frontline, and put a one-line takeaway on the card by your cursor.
* **Your files.** It reads, lists and searches files in the target repository (or the folders in `SHADOW_CURSOR_MIDDLEMAN_READ_ROOTS`; see "One shortcut per setup" above), never elsewhere, and never runs commands. A `.shadowcursorignore` file in a folder's top level hides files from it (a subset of `.gitignore`).
* **Documents and figures.** Ask for notes, a derivation or a write-up, or for a graph of a function or data. Each appears as a row in the panel: **Open** shows it in QuickLook (`SHADOW_CURSOR_QUICKLOOK_COMMAND`, default `ql`; without it, your default app), and **Save as** copies it where you choose. Revisions become new versions. Figures are drawn by the app from a description, never from code the agent writes, and the middle-man can open one again and see it.
* **Handing work on.** With the orchestrator on, when you want real work done in a repository, it proposes it on a card. Nothing starts until you press **Approve**; **Decline** drops it.
* **From the capsule.** When a quick question deserves more, the frontline answers briefly and hands it to the middle-man, whose full answer appears in the HUD.
* `SHADOW_CURSOR_MIDDLEMAN_ENABLED=0` turns the middle-man off; the HUD then talks to the frontline.

### 7. Run Agents from Full Shadow
Press **`Alt + F2`** for the Full Shadow dashboard: your artifacts, the work log and settings.

The orchestrator is off by default. Turn it on in **Settings → Agents → Orchestrator** (or with `--set SHADOW_CURSOR_ORCHESTRATOR_ENABLED=1`) and restart. Full Shadow then also shows the orchestrator chat and its agents, and **`Alt + F1`** in the capsule or the HUD hands a request to it. With it on:
* The orchestrator plans the work, starts worker agents in their own git worktrees, and merges what passes its checks. Chat, the Swarm cards and the Work log follow the run live.
* What agents may run and where they may write is fixed in code (`src/orchestration/policy.py`), not left to the agents.
* Claude agents share one login: run `python -m src.engine_profiles login agents` once.
* The shelf's **Artifacts** pill lists every document and figure the middle-man has made, by day, with a preview, their versions, Open and Save as.

### 8. Connect an Agent over MCP
`src/mcp_server.py` exposes the overlay as MCP tools (`point`, `place_markers`, `highlight`, `draw_shapes`, `caption`, `screenshot`, `clear`, `status`). Setup for Claude Code, Antigravity, OpenClaw and Hermes: [`docs/MCP_GUIDE.md`](docs/MCP_GUIDE.md).

### 9. Run the Tests
```bash
python -m pytest -q
```
Tests use fake `agy`/`claude` processes (`tests/fake_*.py`), so no real CLI is needed. They never touch your data: `tests/conftest.py` points `LOCALAPPDATA` at a temporary folder. On Windows some HUD and prompt bar tests open short-lived windows.

The behavioural focus and click-through tests need a real desktop and are skipped by default:

```bash
SHADOW_CURSOR_DESKTOP_TESTS=1 python -m pytest -q
```

### 10. Where Your History Goes
Everything stays in plain files under `%LOCALAPPDATA%\ShadowCursor`, in your user profile:
* **Conversations:** every capsule and HUD turn is stored in `orchestration.sqlite` (the `sessions` and `entries` tables): the question, the answer, the tags, and the screenshot it was based on. The reading panel and the Work log read from it. Days recorded before 2026-09-29 were in `transcripts\<date>.jsonl`; they were imported once and the files were left in place.
* **Screenshots** are never deleted; they move to `archive\screenshots\<date>\`.
* **Orchestration runs:** the same database holds runs, tasks and messages; each run's files are under `runs\` and `worktrees\`.
* **The HUD's position and size:** `hud.json`.
* **The middle-man's documents and figures:** `artifacts\<date>\`, one folder per artifact with every version; the database indexes them. Its sessions' raw streams are under `middleman\streams\`.

These hold whatever was on your screen. Nothing is pruned automatically, and `HistoryConfig.record_transcript` in `src/config.py` turns the written record off.

---

## 📁 Repository Structure

```
shadow-cursor/
├── docs/
│   ├── design-system/      # Design system specs, patterns and the UI's shared words
│   ├── COMPONENTS.md       # Component list (data in components.json)
│   ├── DESIGN_SYSTEM.md    # Design system core (tokens in tokens.json)
│   └── MCP_GUIDE.md        # MCP server setup per agent runtime
├── clients/
│   ├── python_client.py    # Python client for the HTTP bridge
│   └── test_curl.sh        # Manual curl smoke test for the bridge
├── src/                    # (main modules shown)
│   ├── animation.py        # Bézier flight math & shadow easing
│   ├── artifacts_widget.py # Full Shadow's Artifacts widget
│   ├── bridge.py           # FastAPI local HTTP bridge
│   ├── chat_widget.py      # Dashboard Chat, and MathTextView (Markdown + math)
│   ├── settings_widget.py  # Full Shadow's Settings widget (Target & trust)
│   ├── cli_session.py      # Resident claude / agy / hermes / pi CLI sessions (queue, timeout, restart)
│   ├── command_limiter.py  # Token-bucket rate limit on overlay updates
│   ├── config.py           # Engine, bridge, animation, HUD, history & orchestration settings
│   ├── conversation.py     # In-memory conversation model: threads, exchanges, parts
│   ├── conversation_store.py  # Every agent's turns, in orchestration.sqlite
│   ├── dashboard.py        # Full Shadow canvas, top bar and widget tray
│   ├── engine_profiles.py  # Shadow Cursor's own CLI profiles and logins
│   ├── hotkey.py           # Global Ctrl+Alt+Space hotkey listener
│   ├── hud.py              # The HUD window and its reading panel
│   ├── hud_presence.py     # The HUD's in-use / dormant state machine, and hud.json
│   ├── inspector_views.py  # Inspector tabs: Steps, Swarm, Work log, Vision
│   ├── main.py             # Application launcher
│   ├── math_render.py      # LaTeX rendering off the Qt thread
│   ├── middleman/          # The middle-man: session, tools, access rules, documents, figures
│   ├── mcp_server.py       # stdio MCP server wrapping the bridge
│   ├── orchestration/      # The orchestration engine: ledger, planner, scheduler, workers, policy
│   ├── overlay/            # The transparent overlay: windows, pointer, protection flags, run pill
│   ├── overlay_geometry.py # Window rectangles that never contain a monitor
│   ├── pointing.py         # Reply-tag parsing & screenshot→desktop coordinate mapping
│   ├── prompt_bar.py       # The prompt capsule and the response card
│   ├── screen_capture.py   # Screen capture via mss/PIL
│   ├── transcript.py       # Turn records and the screenshot archive
│   ├── tray.py             # System tray icon
│   ├── win32_window.py     # Win32 extended window flags, topmost & capture exclusion
│   └── zorder.py           # The order of Shadow Cursor's own windows
├── tests/                  # pytest suite with fake agy/claude CLIs
├── API.md                  # REST Bridge API specification
├── ARCHITECTURE.md         # Deep technical specification
├── README.md               # Project documentation
└── requirements.txt
```

## License

Copyright (C) 2026 Dev-020.

Shadow Cursor is free software under the **GNU General Public License, version 3 only**
(`GPL-3.0-only`, see [`LICENSE`](LICENSE)). It uses PyQt6, which is also GPL v3.

## Notes

Numbers like `#162` in code comments and the changelog refer to the author's private work
tracker, which is not published.
