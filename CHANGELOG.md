# Changelog

All notable changes to Shadow Cursor are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While in `0.x`, minor versions (`0.Y.0`) cover new features or changed behaviour,
and patch versions (`0.Y.Z`) cover fixes.

## [Unreleased]

## [0.3.1] - 2026-12-26

### Fixed

- The Shadow Cursor, pointing and drawings stay in the right place when screens are added, removed or changed while the app runs. What was drawn on screen is cleared at that moment.

## [0.3.0] - 2026-12-25

### Added

- The middle-man can now see the figures it draws: opening a figure gives it the picture as well as its description.

### Changed

- The orchestrator is now off by default, and nothing on screen offers it: Full Shadow shows your artifacts, the work log and settings, `Alt + F1` says it is turned off, and the middle-man no longer proposes handing work over. Saved runs and work not yet merged are kept on disk. To turn it back on, use Settings → Agents → Orchestrator and restart.
- The default AGY models are now `gemini-helium-medium` for the front line, the middle-man and workers, and `gemini-4-neon-high` for the orchestrator, because AGY no longer offers the old ones. A model you chose yourself is not changed.

## [0.2.3] - 2026-12-25

### Security

- With newer versions of the AGY CLI, AGY agents could read, create and edit files outside the folders they were given, and run commands without asking. Shadow Cursor now starts every AGY session in the AGY mode that refuses this. Claude agents were not affected by that change in AGY.

### Fixed

- A caption you ask for is now shown even when the answer names it. It is left out only when it says the whole answer again.

## [0.2.2] - 2026-12-24

### Fixed

- Changing the HUD's width no longer freezes the app while you drag. An outline follows the mouse, and the HUD takes the new width once, when you let go; with a long thread there can be one short pause then.

## [0.2.1] - 2026-12-22

### Changed

- The Ollama key script is no longer looked for at a fixed path. Set `SHADOW_CURSOR_OLLAMA_KEY_SCRIPT` to its full path; there is no default. Without it or an API key, Pi and the Ollama web tools use the local Ollama, and a failed call names the setting.

### Fixed

- A fresh install of the development requirements has everything the tests need, and the tests pass inside a virtual environment.

## [0.2.0] - 2026-12-19

### Changed

- Scripts and tools that draw on the screen or take screenshots through the local bridge must now send the password the app writes at each start; the bundled clients do this themselves.
- Drawings, the pointer, its speech bubble and the run pill use the new theme: corners, fills and shadows changed slightly.
- The settings screens use the new theme: buttons, boxes and the scroll bar show hover, pressed, focus and disabled looks, and some colours and corners changed.
- The prompt capsule, answer card and HUD use the new theme: buttons show hover, pressed, focus and disabled looks, and some colours and corners changed.

### Fixed

- A CLI that fails as it starts (a wrong model name, no login) now shows its own error and stops after two tries, instead of restarting for ever.
- `Shift+Esc` now cancels a queued or running prompt or middle-man message from any app. It never stops an orchestrator run.
- The run pill shows "99+" in full.
- Long code lines in HUD answers wrap, long titles stop at three lines, and long prompts are no longer cut off in the capsule.
- Long code lines also wrap in the capsule's answer card.
- The bundled agent tools only send the bridge password to this computer, and say plainly when it is rejected.
- The app uses much less memory while idle (about 150 MB instead of 510 MB).

## [0.1.0] - 2026-12-12

### Added

- **Overlay & drawings:**
  - Click-through, focus-protected transparent overlay across all monitors with a smooth Bézier pointer and topmost watchdog for fullscreen apps.
  - Qt Quick drawing layer supporting markers, box and spotlight highlights, captions, lines, arrows, freehand paths, ellipses, underlines, and strikethroughs.
  - Screen-capture exclusion so Shadow Cursor windows stay invisible in screenshots taken for AI agents.
- **Prompt capsule & HUD:**
  - Floating prompt capsule (`Ctrl+Alt+Space`) with response card, LaTeX math rendering, and automatic focus restoration.
  - Expandable HUD reading panel with conversation history, artifact viewer, and sandboxed matplotlib figure rendering.
  - Transcript and screenshot archive for prompt-bar sessions.
- **Middle-man & engines:**
  - Read-only middle-man agent with workspace file search, web search and fetch, screen inspection, artifact/figure creation, and elevation proposals (`Alt+F1` hand-off).
  - Resident CLI engine support for Claude Code, Antigravity, Hermes, and Pi/Ollama using isolated profiles.
- **Full Shadow dashboard & orchestration:**
  - Full Shadow dashboard (`Alt+F2`) with stage canvas, task workflow, inspector tabs, and settings editor.
  - Autonomous multi-agent orchestrator with trusted-folder management and a command policy that gates risky commands.
- **Bridge, MCP & client:**
  - Local HTTP bridge (`127.0.0.1:32123`) with coordinate clamping, `/status` version reporting, and orchestration/middle-man tool routes.
  - Stdio MCP server for external agent runtimes and a Python client library.
- **Launcher, settings & tray:**
  - Native Windows launcher executable, single-instance guard, and persistent settings file with launch-flag overrides.
  - System tray icon with version display, Full Shadow toggle, clear drawings, screen-capture toggles, toast notifications, and clean `Ctrl+C` / Quit shutdown.
