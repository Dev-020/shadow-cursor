# 7.8 List row

> Spec 7.8 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** one item in a list: an artifact, a kept-work entry, a step, a work-log line, a trusted folder.
2. **Anatomy:** padding `space.6` × `space.10`, radius `radius.md`, title `color.text.primary` `font.weight.strong`, meta `color.text.tertiary` `font.size.sm`; separator `color.line.subtle`.
3. **Variants:** step row with node (C83, C84: done `color.status.success.base`, active `color.accent.base` spinner, failed `color.status.alert.base`, queued `color.line.strong` ring); artifact row with thumbnail (C36, loading placeholder; `ArtifactRow` C36 uses fill `color.surface.tint-soft` and edge `color.line.default`).
4. **States:** hover `color.fill.hover`; selected `color.accent.tint`; failed row fill `color.status.alert.tint`; loading shows the placeholder text in `color.text.tertiary`.
5. **Copies today:** `ArtifactRow` (C36), `KeptWorkRow` (C73, #118), `StepRow` (C84, #118), `WorkLogEntry` (C75, #118), trust rows (C80), artifact list items (C62, #118).
