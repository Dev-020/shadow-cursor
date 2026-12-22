# 7.6 Text input and prompt box

> Spec 7.6 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** where the user types: the HUD prompt box (C46, C47), the capsule (C55, C56), chat (C28) and settings fields (C80, C81).
2. **Anatomy:** fill `color.surface.deep` at 0.85 (chat) or the glass itself (prompt boxes); border `component.input.border`; radius `radius.md` (prompt boxes `radius.lg`); text `color.text.primary` `font.size.xl`; placeholder `color.text.muted`.
3. **States:** focus border `component.input.border-focus` plus the painted ring (`paint_prompt_frame`, shared by HUD and capsule, S12); disabled per the common states.
4. **Accessibility:** the placeholder (`color.text.muted`, 3.5:1) is below 4.5:1 (finding A4); an input shown only by its border needs a 3:1 edge (finding A5).
