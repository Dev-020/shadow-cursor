# 7.3 Secondary and ghost buttons

> Spec 7.3 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** every other text action: Cancel, Reject, Retry, row actions.
2. **Anatomy:** border `color.line.default`, label `color.text.secondary`, radius `radius.sm`; ghost has no border.
3. **States:** common states; hover label `color.text.primary`.
4. **Copies today:** `small_btn` in `inspector_views.py:291` and `:544` (one copy of the other, #118), `StepActionBar` (C85, #118), settings buttons (C80, C81), `ArtifactRow` actions (C36).
