# Design System — Shadow Cursor

> **Follows:** `convention/design-system` 0.1.0, split into a short core and topic files (§10, 2026-11-16).
> The token file is the single reference the UI is checked against; anything that disagrees with it is a
> finding. Started from the existing code and the Nocturne export, through the UI audit
> the audit record (not published) (#134).

**Read this file first, then only what the task needs:**

| For | Read |
|---|---|
| A token's value or role | [`docs/tokens.json`](tokens.json): `jq '.color.text' docs/tokens.json`, or grep the name. Values live only there. |
| How a component should look | its spec in [`design-system/components/`](design-system/components/) (index in §7) |
| Where a component is in the code, what uses it, its states | [`docs/components.json`](components.json), by its `C` id; the short index is [`docs/COMPONENTS.md`](COMPONENTS.md) |
| Empty, loading, error, approval, status dot | [`design-system/patterns.md`](design-system/patterns.md) |
| The words for tiers, verbs, HUD presence states, conversation parts | [`design-system/words.md`](design-system/words.md) |
| Why a value or rule is what it is | [`design-system/decisions.md`](design-system/decisions.md) |
| Every text and background pair's contrast | [`design-system/contrast.md`](design-system/contrast.md) (generated) |

## 1. Header

| Field | Value |
|---|---|
| Owner | Dev (repository owner): approves every change to the tokens and this document |
| Source of truth | `docs/tokens.json` for values; this document and `docs/design-system/` for roles, rules and component specs |
| Token file | `docs/tokens.json` (DTCG 2025.10) |
| Platforms | desktop (PyQt6 6.10: Qt Widgets stylesheets, `QPainter`, Qt Quick QML for the drawings layer) |
| Started from | existing code (§3.2 of the convention) and a design tool export (§3.3): Nocturne, Claude Design, in the design export (not published) |
| Status | in use |
| Code cited at | `96b04ba` (the audit commit: every `path:line` in these files is a line at that commit) |
| Tools | `tools/design_system/`: `refresh_tables.py` after a change to tokens, specs or contrast pairs (rewrites only the `generated:` blocks), `check_ds.py` before committing; `build_components.py`, `check_components.py` for the list |
| Last reviewed | 2026-12-18 |

**Platform names.** Token `color.text.muted` is written `COLOR_TEXT_MUTED` in Python (the generated
`src/theme.py`) and `Theme.colorTextMuted` in QML (the generated `src/overlay/drawing/qml/Theme.qml`), both from `build_theme.py`.
Dots and hyphens become underscores in Python and camel case in QML. #136 moves the code onto them:
the HUD, the capsule and the shared text view have moved; the dashboard (left for #118), inspector, task,
settings, drawings and tray have not.

**Nocturne** (the design export (not published): a token sheet and an app mockup) is a reference, not a second source of
truth. Where it and the code disagreed, the owner decided on 2026-11-15 (rows S1–S13 and C1–C5 in
internal notes, cited as "S1" and so on).

## 2. Principles

1. **Quieter than the user's app.** Shadow Cursor sits on top of someone else's work. Surfaces are dark
   glass, chroma stays low, and nothing flashes. Wins over discoverability, except when the user must act
   (an approval waiting, an alert).
2. **One accent, used as a line.** The lavender accent marks focus, selection and the one primary action in a
   view, as a border, a tint or a mark, never as a filled block (S11). Status colours are not accents. Wins over
   decoration.
3. **Hierarchy from tone and size, not new colours.** Text steps down the text-white ladder (§3) and the type
   scale. A new grey or hue needs a token first. Wins over a one-off value that "looks right here".
4. **Drawings must read over anything.** What an agent draws on the screen sits over any app, light or dark,
   so the drawing palette chooses visibility over harmony with Nocturne (S8). Wins over principle 1, for the
   drawings layer only.
5. **Painted, not animated by stylesheet.** Fades and motion are painted from plain numbers in a paint event
   (Key Rule 6); tokens are plain numbers so they can be. Wins over a shorter implementation.
6. **Dense on purpose.** Compact type (10–13px for most text), whole-pixel spacing and weight 600 for labels
   (S2) keep panels small over the desktop. Wins over roominess.
7. **Reuse before you build.** Find the component in `docs/COMPONENTS.md` and its spec before writing a new
   one; the specs point at the code that already does it.

## 3. Tokens: core

The values, and each token's role (its `$description`), are in `docs/tokens.json`. This section gives the rules
and the names.

**Tiers.** Primitives (`neutral.*`, `lavender.*`, `paper.*`, `ink.*`, `status.*`, `drawing.*`, `agent.*`) hold
raw values. Semantic tokens (`color.*` and the other categories) name a purpose. A few component tokens
(`component.button.*`, `component.input.*`, `component.scrollbar.*`) cover the specs that need them. **UI code
uses semantic or component tokens only.**

**The text-white and accent ladders (S6).** The windows draw over the user's desktop, so tints stay
translucent instead of turning into opaque ramp steps. Each translucent colour takes one of seven strengths:
0.06, 0.10, 0.16, 0.28, 0.42, 0.55, 0.70 (primitives `paper.a06`…`paper.a70` and `lavender.a06`…`lavender.a70`).
Values that were near a step, such as 0.431 (110/255), merge into it (the value mapping, §10).

**Choosing text colour** (A4): body text `color.text.primary`; supporting text `color.text.secondary`; meta lines
and small readable text `color.text.tertiary`; `color.text.muted` only for placeholders and large text.

**Two exceptions to the accent and Nocturne ramps:**
- **Drawing colours** (`color.drawing.*`, S8): a slate and sky set picked to stay visible over any app
  (`config.py:227`: "Crisp bright border for contrast across dark & light apps").
- **Agent colour words** (`agent.*`, S10): what an agent means by "red" or "blue" in a tag (`src/tag_grammar.py`).
  Data, read by the code as `color.agent.*`; not restyled here.

**Semantic and component token names** (generated from `docs/tokens.json`):

<!-- generated:token-names (tools/design_system/refresh_tables.py; don't edit by hand) -->
| Family | Names |
|---|---|
| `color.*` | ground, scrim, shadow, selection |
| `color.surface.*` | base, glass, deep, tint, tint-soft |
| `color.text.*` | strong, primary, secondary, tertiary, muted, on-light, quiet |
| `color.line.*` | subtle, default, strong, solid |
| `color.fill.*` | hover, pressed, track |
| `color.icon.*` | default |
| `color.accent.*` | base, strong, pressed, soft, wash, tint, tint-strong, line-strong, line, line-mid |
| `color.focus.*` | ring |
| `color.status.success.*` | base, text, tint, line |
| `color.status.alert.*` | base, text, tint, tint-strong, line |
| `color.status.warning.*` | base, text, tint, line, pill |
| `color.pointer.*` | fill, edge |
| `color.drawing.*` | plate, caption-plate, label-plate, text, muted, highlight, pointer, bubble-border |
| `color.agent.*` | red, orange, yellow, green, blue, purple, pink, white, gray |
| `font.family.*` | ui, code |
| `font.weight.*` | regular, medium, strong |
| `font.size.*` | 2xs, xs, sm, md, lg, xl, 2xl, 3xl, 4xl, 5xl, 6xl |
| `space.*` | 2, 4, 6, 8, 10, 12, 16, 20, 24 |
| `radius.*` | xs, sm, md, lg, full |
| `border.width.*` | hairline, focus |
| `opacity.*` | disabled, glass, bubble, plate, drawing-fill, marker-fill, note-border, shadow-soft, shadow-pill, badge-border, scrim |
| `shadow.*` | sm, md, lg |
| `motion.duration.*` | instant, quick, fade-in, fade-out, draw-on, pulse |
| `motion.easing.*` | standard, enter, linear |
| `component.button.primary.*` | border, text, hover-fill, pressed-fill |
| `component.input.*` | border, border-focus |
| `component.scrollbar.*` | handle, handle-hover, width |
<!-- /generated:token-names -->

**Type, spacing, radius.** Font family Segoe UI stays (S1), at weight 600 for labels and titles (S2). Sizes are
in pixels, the mockup's own values; the code's point sizes were those pixel sizes converted (S3: 7.5pt = 10px,
9pt = 12px). Spacing is in whole pixels, because Qt layouts take integers (S4). Radii follow Nocturne's 4, 8 and
14px, plus 2px for bars and full for dots (S5).

## 4. Tokens: other

Border width, opacity, shadow and motion tokens are named in §3. No breakpoints: the windows have fixed or
user-dragged sizes. **Shadows** are Nocturne's three levels; Qt Widgets have no box shadow, so they are painted
(an edge line plus a soft dark ring), never a `QGraphicsDropShadowEffect` in the HUD (Key Rule 6).
**Z-order** is the overlay's window stack (Key Rule 4), not a token.

## 5. Themes

One theme, dark. Nocturne's light-ground notes (accent-600 for pressed on a light ground) don't apply. More
themes or personalities would override semantic tokens only (warehouse ticket on storage levels, §10).

## 6. Motion

| What moves | Tokens | Where |
|---|---|---|
| Hover and press feedback | `motion.duration.instant` | buttons, rows |
| Small reveals (a chip, a tooltip) | `motion.duration.quick`, `motion.easing.enter` | HUD, capsule |
| Drawings appear and leave | `motion.duration.fade-in`, `motion.duration.fade-out`, `motion.easing.standard` | `effects/Fade.qml` |
| Stroke draw-on, colour change | `motion.duration.draw-on` | `effects/DrawOn.qml`, `effects/ColourTo.qml` |
| Pulse | `motion.duration.pulse` | `effects/Pulse.qml` |
| Pointer flight, capsule leash | `ANIMATION_CONFIG` and `CAPSULE_CONFIG` physics (springs, not durations) | `src/animation.py`, `src/capsule_physics.py` |

**Reduced motion.** When Windows' "Show animations in Windows" is off (`SPI_GETCLIENTAREAANIMATION`), fades
become instant, pulses stop and the pointer jumps instead of flying. **The code does not do this yet** (no file at
`96b04ba` reads the setting): finding A3 in §9.

## 7. Components

One spec per kind of component, each in its own file. Where the audit found several copies of one thing (seven
scroll bars, two `ElidingLabel`s), they share one spec, and the spec lists the copies. `C<n>` ids are the
component list's (`docs/components.json`). **#118** marks parts the Full Shadow overhaul replaces: their specs
set the target for #118's new build, and the old code is not migrated. Parts not yet moved (§1)
still write raw values; `docs/components.json` statuses read
`null (behind)` until the next UI audit.

**Common states**, which every interactive component has unless its spec says otherwise:

| State | Change |
|---|---|
| default | its spec's tokens |
| hover | neutral controls add `color.fill.hover`; accent controls go to `color.accent.tint`; icons to `color.text.primary` |
| pressed | `color.fill.pressed`, or `color.accent.tint-strong` on accent controls |
| focus (keyboard) | border `color.focus.ring`, `border.width.focus`; painted controls add the 2px ring (S12); the ring is the full accent (A2) |
| disabled | every colour of the control at `opacity.disabled` (45%) of its normal alpha (S13); no hover |
| selected / checked | fill `color.accent.tint`, text `color.text.primary` |

**Specs:**

<!-- generated:spec-index (tools/design_system/refresh_tables.py; don't edit by hand) -->
| Spec | File | Components |
|---|---|---|
| 7.1 | [Glass surface (window body)](design-system/components/glass-surface.md) | C1, C39, C50, C54, C60 |
| 7.2 | [Primary button](design-system/components/primary-button.md) | C25, C29, C30, C31, C35, C86 |
| 7.3 | [Secondary and ghost buttons](design-system/components/secondary-button.md) | C36, C80, C81, C85 |
| 7.4 | [Icon button (painted)](design-system/components/icon-button.md) | C41, C42, C43, C44, C48, C49, C58, C59 |
| 7.5 | [Chip and badge](design-system/components/chip-and-badge.md) | C1, C40, C57 |
| 7.6 | [Text input and prompt box](design-system/components/text-input.md) | C28, C46, C47, C55, C56, C80, C81 |
| 7.7 | [Scroll bar](design-system/components/scroll-bar.md) | — |
| 7.8 | [List row](design-system/components/list-row.md) | C36, C62, C73, C75, C80, C83, C84 |
| 7.9 | [Card](design-system/components/card.md) | C25, C35, C63, C64, C65, C66, C72 |
| 7.10 | [Message and exchange parts](design-system/components/message-and-exchange.md) | C21, C22, C23, C24, C32, C33, C34, C37, C52, C53 |
| 7.11 | [Header bar](design-system/components/header-bar.md) | C50, C65, C68, C69, C70, C90 |
| 7.12 | [Settings controls](design-system/components/settings-controls.md) | C80, C81 |
| 7.13 | [Pointer and run pill](design-system/components/pointer-and-run-pill.md) | C1, C18 |
| 7.14 | [Drawings](design-system/components/drawings.md) | C2–C19 |
| 7.15 | [Full Shadow stage (#118)](design-system/components/full-shadow-stage.md) | C71 |
| 7.16 | [Tray icon](design-system/components/tray-icon.md) | C88, C98, C103 |
| 7.17 | [Qt widgets used directly](design-system/components/qt-widgets-used-directly.md) | C91–C104 |
<!-- /generated:spec-index -->

## 8. Patterns

[`design-system/patterns.md`](design-system/patterns.md): empty state, loading, error, approval, status dot.
[`design-system/words.md`](design-system/words.md): the shared words (tiers, HUD presence states, conversation
words, verbs).

## 9. Accessibility

Minimum: WCAG 2.2 AA (text 4.5:1, large text 3:1; UI parts and focus rings 3:1; focus always
visible; reduced motion respected; colour never the only signal). Every recorded token pair and its ratio is in
[`design-system/contrast.md`](design-system/contrast.md), generated from the tokens; the pairs below 3:1 or 4.5:1
are the findings here.

**Findings** (recorded here, triaged into the backlog by #134 Phase 7):

| Id | What | Pass needs | Proposal |
|---|---|---|---|
| A1 | Controls without pressed, focus or disabled looks | focus always visible | **fixed for the HUD and capsule** (#136 step A), icon buttons and the target chip included. Left: the chat approval card and text edit (C25, C28, with #118) and the task view's controls (C85, C86) |
| A2 | The S12 focus ring at accent 0.55 was 2.4–2.5:1 against the grounds | 3:1 | **decided 2026-11-16:** `color.focus.ring` is the full accent `color.accent.base` (4.7–5.5:1), as Nocturne's own ring is; the code's 0.5–0.6 focus borders move to it in the migration |
| A3 | Reduced motion isn't honoured | §6 | read `SPI_GETCLIENTAREAANIMATION` and switch to instant fades |
| A4 | `color.text.muted` (0.42) is 3.4–3.6:1 | 4.5:1 for small text | **decided 2026-11-16:** `color.text.muted` only for placeholders and large text; small text that must be read uses `color.text.tertiary` (0.55, 4.8–5.2:1). The migration picks per use (the value mapping notes each 0.42 use) |
| A5 | `color.line.default` and `color.line.strong` are 1.5–2.3:1 | 3:1 where the edge alone shows the control | fine for cards and dividers; inputs and check boxes shown only by their edge need `color.line.solid` or a fill |

**Keyboard.** The overlay, the pointer, the pill and the drawings never take focus (Key Rules 1 and 2). The
HUD, the capsule and the Full Shadow stage take it on a click or the hotkey (Key Rule 5) and must give every
control in them a visible focus state (A1).

## 10. Changes and decision log

Changes to the source of truth are approved by the owner. Retired tokens and components are marked
`deprecated` with their replacement, and removed only when nothing uses it.

The log of every change, with why and who approved it, is [`design-system/decisions.md`](design-system/decisions.md).

**Exceptions to token use** (the convention's §9 "listed exceptions"): the tray menu's native colours (spec 7.16);
matplotlib figures (`src/middleman/figure_render.py`, out of scope).

**Value mapping.** The table of every old value → token (the convention's §3.2 step 4), with its uses, is in the
audit record: the audit record (not published). The token
migration follows it; once the code uses tokens it is history.
