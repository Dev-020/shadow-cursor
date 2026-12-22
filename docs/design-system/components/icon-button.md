# 7.4 Icon button (painted)

> Spec 7.4 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** a header or composer action shown as a glyph: keep shown, pin, minimise, close, send, camera, engine.
2. **Anatomy:** 22–26px square hit area, glyph painted with `QPainter` at a 1.4–2px pen in `color.icon.default`; no border; radius `radius.md` for the hover fill.
3. **Variants:** toggle (pin, keep shown, camera): on = glyph `color.accent.strong`.
4. **States:** hover glyph `color.text.primary` plus `color.fill.hover`; pressed, focus and disabled per the common states (in the code since #136 step A).
5. **Copies today:** `HudKeepShownButton` (C41), `HudPinButton` (C42), `HudMinimizeButton` (C43), `HudCloseButton` (C44), `HudSendButton` (C49), `HudCameraButton` (C48), `SendButton` (C58), `CameraToggleButton` (C59). The camera glyph is still drawn by two copies of one painter (`exchange_parts.py`, `prompt_bar.py`; #161).
6. **Accessibility:** a glyph that carries meaning needs 3:1: `color.icon.default` on glass is above 9:1.
