---
type: component-list
audit-id: 2026-11-16-96b04ba
commit: 96b04ba
record: "the audit record (not published)"
date: 2026-12-18
design-system: { path: "docs/DESIGN_SYSTEM.md", last-reviewed: 2026-11-16 }   # behind: docs/DESIGN_SYSTEM.md (last reviewed 2026-12-18) is newer
data: docs/components.json
built-by: "tools/design_system/build_components.py"
---

# Shadow Cursor components

Built from audit 2026-11-16-96b04ba at commit 96b04ba. To check freshness:
`git diff --name-only 96b04ba..HEAD`

**How to use this.** Find the component in the index below before making a new one. Its full entry (code path,
purpose, what uses it with the line, variants, states, props, named parts, raw-value ids) is in
[`docs/components.json`](components.json):
- one entry: `jq '.entries[] | select(.id == "C50")' docs/components.json`, or by name: `select(.name | test("HUD"; "i"))`;
- without jq: `grep -n '"id": "C50"' docs/components.json`, then read from that line.

The spec says how it should look ([`design-system/components/`](design-system/components/), linked in the Spec
column); the tokens are in [`tokens.json`](tokens.json).

**Status `null (behind)`:** docs/DESIGN_SYSTEM.md (last reviewed 2026-12-18) is newer than the lens
(2026-11-16), so no component has current judged statuses. **Generated:** this index and `components.json` are rebuilt from the audit record and
`tools/design_system/names.yaml`; only the Planned block below is kept by hand. **Raw values** stay in the
audit record (`lens-ui.md`, `raw-values`); entries list their `V` ids.

## Index

| Id | Name | Also called | Kind | Path | Status | Spec |
|---|---|---|---|---|---|---|
| C71 | Dashboard canvas | Dashboard Canvas, Full Shadow | screen | `src/dashboard.py` | null (behind) | [7.15](design-system/components/full-shadow-stage.md) |
| C4 | DrawingLayer | — | screen | `src/overlay/drawing/qml/DrawingLayer.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C19 | DrawingsWindow | — | screen | `src/overlay/window.py` | null (behind) | [7.14](design-system/components/drawings.md) |
| C50 | HUD window | HUD | screen | `src/hud.py` | null (behind) | [7.1](design-system/components/glass-surface.md), [7.11](design-system/components/header-bar.md) |
| C20 | OverlayWindow | — | screen | `src/overlay/window.py` | null (behind) | — |
| C60 | Prompt bar window | PromptCapsule, capsule | screen | `src/prompt_bar.py` | null (behind) | [7.1](design-system/components/glass-surface.md) |
| C2 | QuickDrawingLayer | — | screen | `src/overlay/drawing/layer.py` | null (behind) | [7.14](design-system/components/drawings.md) |
| C54 | Response card | ResponseBubble, response card | screen | `src/prompt_bar.py` | null (behind) | [7.1](design-system/components/glass-surface.md) |
| C31 | Agent chat panel | ChatWidget, Agent Chat & Transcript | composite | `src/chat_widget.py` | null (behind) | [7.2](design-system/components/primary-button.md) |
| C62 | Artifacts widget | ArtifactsWidget | composite | `src/artifacts_widget.py` | null (behind) | [7.8](design-system/components/list-row.md) |
| C66 | Base dashboard widget | BaseDashboardWidget, WidgetCard | composite | `src/base_widget.py` | null (behind) | [7.9](design-system/components/card.md) |
| C3 | Caption | — | composite | `src/overlay/drawing/qml/Caption.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C29 | Chat composer | ChatComposer | composite | `src/chat_widget.py` | null (behind) | [7.2](design-system/components/primary-button.md) |
| C70 | Dashboard top bar | DashboardTopBar | composite | `src/dashboard.py` | null (behind) | [7.11](design-system/components/header-bar.md) |
| C35 | Elevation proposal card | ElevationCard | composite | `src/hud.py` | null (behind) | [7.9](design-system/components/card.md), [7.2](design-system/components/primary-button.md) |
| C30 | Empty orchestration view | EmptyOrchestrationView | composite | `src/chat_widget.py` | null (behind) | [7.2](design-system/components/primary-button.md) |
| C86 | Empty step view | EmptyStepView | composite | `src/task_widget.py` | null (behind) | [7.2](design-system/components/primary-button.md) |
| C53 | Exchange header | ExchangeHeader | composite | `src/exchange_parts.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C34 | Exchange part view | PartView | composite | `src/hud.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C6 | Highlight | — | composite | `src/overlay/drawing/qml/Highlight.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C36 | HUD artifact row | ArtifactRow | composite | `src/hud.py` | null (behind) | [7.8](design-system/components/list-row.md), [7.3](design-system/components/secondary-button.md) |
| C37 | HUD exchange view | ExchangeCard | composite | `src/hud.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C39 | HUD reading panel | ReadingPanel | composite | `src/hud.py` | null (behind) | [7.1](design-system/components/glass-surface.md) |
| C25 | In-thread approval card | ApprovalCard | composite | `src/chat_widget.py` | null (behind) | [7.9](design-system/components/card.md), [7.2](design-system/components/primary-button.md) |
| C90 | Inspector status ticker | StatusTicker | composite | `src/task_widget.py` | null (behind) | [7.11](design-system/components/header-bar.md) |
| C89 | Inspector step timeline | StepTree | composite | `src/task_widget.py` | null (behind) | — |
| C87 | Inspector widget | InspectorWidget, TaskWorkflowWidget, Task Workflow | composite | `src/task_widget.py` | null (behind) | — |
| C73 | Kept work row | — | composite | `src/inspector_views.py` | null (behind) | [7.8](design-system/components/list-row.md) |
| C7 | Marker | — | composite | `src/overlay/drawing/qml/Marker.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C24 | Message bubble | MessageBubble | composite | `src/chat_widget.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C26 | Roster shelf | RosterShelf | composite | `src/chat_widget.py` | null (behind) | — |
| C67 | Sample metric widget | — | composite | `src/base_widget.py` | null (behind) | — |
| C81 | Settings page | — | composite | `src/settings_widget.py` | null (behind) | [7.3](design-system/components/secondary-button.md), [7.12](design-system/components/settings-controls.md), [7.6](design-system/components/text-input.md) |
| C82 | Settings widget | SettingsWidget | composite | `src/settings_widget.py` | null (behind) | — |
| C85 | Step action bar | StepActionBar | composite | `src/task_widget.py` | null (behind) | [7.3](design-system/components/secondary-button.md) |
| C84 | Step row | StepRow | composite | `src/task_widget.py` | null (behind) | [7.8](design-system/components/list-row.md) |
| C33 | Streaming markdown body | StreamingBody | composite | `src/hud.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C11 | Stroke | — | composite | `src/overlay/drawing/qml/Stroke.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C72 | Swarm card | SwarmCard | composite | `src/inspector_views.py` | null (behind) | [7.9](design-system/components/card.md) |
| C74 | Swarm view | SwarmView | composite | `src/inspector_views.py` | null (behind) | — |
| C80 | Target & trust page | TargetTrustPage, Target & trust | composite | `src/settings_widget.py` | null (behind) | [7.8](design-system/components/list-row.md), [7.3](design-system/components/secondary-button.md), [7.12](design-system/components/settings-controls.md), [7.6](design-system/components/text-input.md) |
| C12 | TextNote | — | composite | `src/overlay/drawing/qml/TextNote.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C27 | Transcript feed | TranscriptFeed | composite | `src/chat_widget.py` | null (behind) | — |
| C78 | Vision view | VisionView | composite | `src/inspector_views.py` | null (behind) | — |
| C65 | Widget header | WidgetHeader | composite | `src/base_widget.py` | null (behind) | [7.9](design-system/components/card.md), [7.11](design-system/components/header-bar.md) |
| C69 | Widget tray | WidgetTray | composite | `src/dashboard.py` | null (behind) | [7.11](design-system/components/header-bar.md) |
| C75 | Work log entry | WorkLogEntry | composite | `src/inspector_views.py` | null (behind) | [7.8](design-system/components/list-row.md) |
| C76 | Work log view | WorkLogView | composite | `src/inspector_views.py` | null (behind) | — |
| C22 | Agent avatar | AgentAvatar | primitive | `src/chat_widget.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C1 | AmbientRunPill | AmbientRunPill, run pill | primitive | `src/overlay/ambient_pill.py` | null (behind) | [7.5](design-system/components/chip-and-badge.md), [7.1](design-system/components/glass-surface.md), [7.13](design-system/components/pointer-and-run-pill.md) |
| C51 | Camera mark | CameraMark | primitive | `src/exchange_parts.py` | null (behind) | — |
| C59 | Camera toggle button | CameraToggle | primitive | `src/prompt_bar.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C28 | Chat text edit | ChatTextEdit | primitive | `src/chat_widget.py` | null (behind) | [7.6](design-system/components/text-input.md) |
| C13 | ColourTo | — | primitive | `src/overlay/drawing/qml/effects/ColourTo.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C14 | DrawOn | — | primitive | `src/overlay/drawing/qml/effects/DrawOn.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C61 | Eliding label | — | primitive | `src/artifacts_widget.py` | null (behind) | — |
| C79 | Eliding label | — | primitive | `src/settings_widget.py` | null (behind) | — |
| C15 | Fade | — | primitive | `src/overlay/drawing/qml/effects/Fade.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C16 | Glow | — | primitive | `src/overlay/drawing/qml/effects/Glow.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C63 | Grip handle | GripHandle | primitive | `src/base_widget.py` | null (behind) | [7.9](design-system/components/card.md) |
| C5 | Group | — | primitive | `src/overlay/drawing/qml/Group.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C48 | HUD camera button | CameraToggle | primitive | `src/hud.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C44 | HUD close button | — | primitive | `src/hud.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C45 | HUD engine button | EngineLabel | primitive | `src/hud.py` | null (behind) | — |
| C38 | HUD feed container | — | primitive | `src/hud.py` | null (behind) | — |
| C41 | HUD keep-shown button | KeepShownButton | primitive | `src/hud.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C43 | HUD minimize button | MinimizeButton | primitive | `src/hud.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C42 | HUD pin button | PinButton | primitive | `src/hud.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C46 | HUD prompt box | PromptBox | primitive | `src/hud.py` | null (behind) | [7.6](design-system/components/text-input.md) |
| C47 | HUD prompt edit | HudPromptEdit | primitive | `src/hud.py` | null (behind) | [7.6](design-system/components/text-input.md) |
| C49 | HUD send button | SendPill | primitive | `src/hud.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C40 | HUD target chip | TargetChip | primitive | `src/hud.py` | null (behind) | [7.5](design-system/components/chip-and-badge.md) |
| C32 | HUD tool line | ToolLine | primitive | `src/hud.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C21 | Markdown and math text view | PartBody | primitive | `src/chat_widget.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C57 | Model badge button | ModelBadge | primitive | `src/prompt_bar.py` | null (behind) | [7.5](design-system/components/chip-and-badge.md) |
| C8 | NoteText | — | primitive | `src/overlay/drawing/qml/NoteText.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C52 | Part meta label | PartLabel | primitive | `src/exchange_parts.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C9 | Picture | — | primitive | `src/overlay/drawing/qml/Picture.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C18 | Pointer | ShadowPointer, pointer | primitive | `src/overlay/pointer.py` | null (behind) | [7.13](design-system/components/pointer-and-run-pill.md) |
| C55 | Prompt bar container | — | primitive | `src/prompt_bar.py` | null (behind) | [7.6](design-system/components/text-input.md) |
| C56 | Prompt text edit | — | primitive | `src/prompt_bar.py` | null (behind) | [7.6](design-system/components/text-input.md) |
| C17 | Pulse | — | primitive | `src/overlay/drawing/qml/effects/Pulse.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C91 | QCheckBox (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C92 | QComboBox (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C93 | QDoubleSpinBox (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C94 | QFrame (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C95 | QLabel (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C96 | QLineEdit (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C97 | QListWidget (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C98 | QMenu (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md), [7.16](design-system/components/tray-icon.md) |
| C99 | QProgressBar (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C100 | QPushButton (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C101 | QScrollArea (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C102 | QStackedWidget (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C103 | QSystemTrayIcon (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md), [7.16](design-system/components/tray-icon.md) |
| C104 | QWidget (used directly) | — | primitive | — | null (behind) | [7.17](design-system/components/qt-widgets-used-directly.md) |
| C64 | Resize handle | ResizeGrip | primitive | `src/base_widget.py` | null (behind) | [7.9](design-system/components/card.md) |
| C58 | Send button | SendPill | primitive | `src/prompt_bar.py` | null (behind) | [7.4](design-system/components/icon-button.md) |
| C10 | SpotlightDim | — | primitive | `src/overlay/drawing/qml/SpotlightDim.qml` | null (behind) | [7.14](design-system/components/drawings.md) |
| C83 | Step node | StepNode | primitive | `src/task_widget.py` | null (behind) | [7.8](design-system/components/list-row.md) |
| C23 | Tool callout | ToolCallout | primitive | `src/chat_widget.py` | null (behind) | [7.10](design-system/components/message-and-exchange.md) |
| C88 | Tray glyph | — | primitive | `src/tray.py` | null (behind) | [7.16](design-system/components/tray-icon.md) |
| C77 | Vision canvas | VisionCanvas | primitive | `src/inspector_views.py` | null (behind) | — |
| C68 | Widget pill button | WidgetPillButton | primitive | `src/dashboard.py` | null (behind) | [7.11](design-system/components/header-bar.md) |
| C105 | Scroll bar | — | primitive | — | specified | [7.7](design-system/components/scroll-bar.md) |

## Planned

Kept by hand: add or edit entries in this block (the build carries it over and adds a `specified` entry for any
spec with no component). Fields: `id` (next free `C<n>`), `name`, `kind`, `purpose`, `spec`, `status`, `note`.

<!-- planned:start -->
```yaml
- id: C105
  name: Scroll bar
  kind: primitive
  purpose: the vertical scroll bar of every scrolling view.
  spec: docs/design-system/components/scroll-bar.md
  status: specified
  note: built today only as copies inside other components (the spec lists them); no component of its own yet
```
<!-- planned:end -->

## Removed

None: this is the first list.

## Not shown

The audit's gaps (details in `components.json` → `gaps`):

- **G1** src/overlay/ambient_pill.py
- **G2** src/capsule_physics.py, src/capsule_presence.py, src/hud_presence.py, src/repaint.py, src/pointing.py, src/command_limiter.py, src/middleman/turns.py, src/settings_editor.py
- **G3** runtime-built styles (51 entries)
- **G4** agent-supplied colours: src/mcp_server.py:115,135,177,330 and the bridge commands
- **G5** core renders relations
- **G6** core outside things for Qt
- **G7** duplicates field
- **G8** renders (internal notes/)
- **G9** src/middleman/figure_render.py, src/middleman/figures.py PALETTE
- **G10** fonts
- **G11** src/mcp_server.py
- **G12** src/middleman/figures.py
- **G13** src/overlay/drawing/qml/Group.qml
- **G14** src/overlay/drawing/qml/Picture.qml
- **G15** src/overlay/drawing/qml/TextNote.qml
- **G16** docs/design-system/components/card.md (resolved)
- **G17** docs/design-system/components/message-and-exchange.md (streaming)
- **G18** docs/design-system/components/pointer-and-run-pill.md (idle / thinking / run active / approval waiting)
- **G19** docs/design-system/components/settings-controls.md (locked)
- **G20** C18 (src/overlay/pointer.py:Pointer) painted by src/overlay/window.py:855-990
- Old name `TabStrip`: no code by that name at 96b04ba.
