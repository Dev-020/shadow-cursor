# 7.13 Pointer and run pill

> Spec 7.13 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** the agent's cursor on the overlay, and the pill that shows a live run.
2. **Anatomy:** pointer (C18, painted in `overlay/window.py`) body `color.pointer.fill`, edge `color.pointer.edge` at 1.5px; a `[POINT]` from an agent may carry its own colour (`color.drawing.pointer` by default); speech bubble on glass at `opacity.bubble`; pill (C1) glass, text `color.text.primary`, notice text `color.status.alert.text` (urgent) or `color.status.warning.text` (attention), unread disc `color.accent.base`.
3. **States:** idle; thinking (arc `color.accent.base` at 2.5px, elapsed seconds in `color.accent.strong`); run active (edge `color.accent.strong`, 14px `color.accent.base` glow); approval waiting (edge `color.status.alert.text`, badge `color.status.alert.base`, `window.py:974-1014`).
4. **Behaviour:** click-through always (Key Rule 2); never takes focus (Key Rule 1).
