# 7.1 Glass surface (window body)

> Spec 7.1 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** the body of every Shadow Cursor window over the desktop.
2. **When to use:** HUD (C50), capsule (C60), response card (C54), reading panel (C39), speech bubble and run pill (C1). Not for the Full Shadow stage, which is `color.ground`.
3. **Anatomy:** fill `color.surface.glass` at `opacity.glass` (bubbles `opacity.bubble`); edge `color.line.default` at `border.width.hairline`; radius `radius.lg`; shadow `shadow.md`, painted.
4. **Variants:** pill (radius `radius.full`, height 28px, C1); card (C54).
5. **States:** focused window: edge `color.accent.line` (HUD and capsule only, Key Rule 5).
6. **Behaviour:** fades are painted (Key Rule 6). Never contains a whole monitor (Key Rule 5).
7. **Accessibility:** text on glass passes from `color.text.tertiary` up (§9).
