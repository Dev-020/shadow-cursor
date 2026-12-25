# 7.2 Primary button

> Spec 7.2 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** the one main action in a view: Send, Approve once, Start a run.
2. **When to use:** once per view. Other actions use the secondary button; icon-only actions use the icon button.
3. **Anatomy:** border `component.button.primary.border` (`border.width.hairline`), transparent fill, label `component.button.primary.text` in `font.size.md` `font.weight.strong`, radius `radius.md`, padding `space.6` × `space.12` (S11: outlined, not filled).
4. **Variants:** compact (padding `space.4` × `space.10`, `font.size.sm`).
5. **States:** hover fill `component.button.primary.hover-fill`; pressed `component.button.primary.pressed-fill`, border `color.accent.pressed`; common focus and disabled.
6. **Copies today:** `ApprovalCard` (C25, `chat_widget.py:1305`), `ChatComposer` send (C29, `:1606`), `EmptyOrchestrationView` (C30, `:1754`), `ChatWidget` (C31, `:1947`), `EmptyStepView` (C86, `task_widget.py:518`), all filled and #118; `ElevationCard` approve (C35, `hud.py`), outlined since #136 step A.
7. **Accessibility:** label `color.accent.strong` on glass is 10.6:1.
