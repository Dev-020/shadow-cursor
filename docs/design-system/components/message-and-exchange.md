# 7.10 Message and exchange parts

> Spec 7.10 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** one turn of a conversation: the prompt, the answer's parts, tool lines, artifacts.
2. **Anatomy:** HUD and capsule exchanges (C37 `ExchangeView`, C34 `PartView`, C53 `ExchangeHeader`, C52 part meta label, C33 streaming body, C32 tool line); chat bubbles (C24, C22 avatar, C23 tool callout, #118). Body `color.text.primary` `font.size.xl`; meta `color.text.tertiary` `font.size.xs`; tool lines `font.family.code` `font.size.sm` in `color.text.secondary`.
3. **Markdown:** headings `font.weight.strong`; inline code and code blocks `font.family.code` on `color.surface.deep` with `radius.sm`, wrapping or scrolling inside the panel (today long code lines wrap in every `MathTextView`, since #136 step B; code blocks have no background yet); links `color.accent.strong` (today `color.accent.base`); math rendered as images in `color.text.primary` (C21).
4. **States:** streaming: a trailing `color.accent.base` mark; pending math: placeholder.
