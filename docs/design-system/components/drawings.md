# 7.14 Drawings

> Spec 7.14 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** what an agent draws on the screen: markers, highlights, strokes, captions, text notes, pictures, the spotlight dim (C2–C17; fallback painter C19).
2. **Anatomy:** colours from `color.drawing.*` or the agent's colour word (`agent.*`); label chips `color.drawing.label-plate`, radius `radius.sm`, `font.size.md` `font.weight.strong`, text `color.drawing.text` (today written four times: Highlight, Marker, Stroke and the widget fallback, one spec); text notes and captions on `color.drawing.plate` / `color.drawing.caption-plate`, text 15–16px (`VisualConfig`).
3. **Motion:** `effects/Fade.qml`, `DrawOn.qml`, `ColourTo.qml`, `Pulse.qml`, `Glow.qml` take the motion tokens (§6).
4. **Behaviour:** the layer is click-through (`WindowTransparentForInput`, Key Rule 2) and never in a screen grab (Key Rule 5).
