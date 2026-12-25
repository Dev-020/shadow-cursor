# 7.12 Settings controls

> Spec 7.12 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** check boxes, combo boxes and spin boxes on the settings pages (C80, C81; carries over to #118).
2. **Anatomy:** check box indicator 14px, radius `radius.xs`, border `color.line.strong`; checked fill `color.accent.base` with the tick SVG (`src/ui_assets/check.svg`); combo and spin boxes as text inputs (§7.6).
3. **States:** common states; locked (set by policy): disabled look plus a tooltip saying why. Today a locked checked box looks nearly as bright as an editable one (#067's noted nit), which `opacity.disabled` fixes.
