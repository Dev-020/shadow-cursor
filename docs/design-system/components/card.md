# 7.9 Card

> Spec 7.9 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** a self-contained block inside a feed or a canvas: an approval, an elevation request, a swarm, a sample metric.
2. **Anatomy:** fill `color.surface.base` (inside glass: `color.fill.hover`), edge `color.line.default`, radius `radius.lg`, padding `space.12`; title `font.size.xl` `font.weight.strong`.
3. **Variants:** approval / elevation (C25, C35: one primary and one secondary button; `ElevationCard` C35 uses fill `color.surface.tint` and edge `color.accent.line`); swarm (C72, #118); dashboard widget chassis (C66 with header C65, grip C63 and resize C64, #118).
4. **States:** resolved: content `color.text.tertiary`, buttons gone.
