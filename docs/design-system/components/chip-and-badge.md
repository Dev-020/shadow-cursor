# 7.5 Chip and badge

> Spec 7.5 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** a small label for a state or a target: the HUD target chip, the model badge, the unread count, tags.
2. **Anatomy:** radius `radius.sm` (count discs `radius.full`), padding `space.2` × `space.8`, `font.size.xs` `font.weight.strong`; fill `color.accent.tint` or a status tint, text the matching `*.text` token.
3. **Variants:** target chip middle-man / frontline (C40); model badge (C57, painted engine glyph); unread disc (C1, 18px); tool and status tags.
4. **States:** clickable chips take the common states. The target chip never takes focus (it has no focus look in use) and its hover and press fills follow who answers.
