# 7.16 Tray icon

> Spec 7.16 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** the system-tray glyph and its menu (C88, C98, C103).
2. **Anatomy:** glyph painted by `draw_tray_pixmap` (`tray.py:119-123`) as the pointer's shape in `color.drawing.caption-plate` with a `color.drawing.text` edge (read as `VisualConfig.primary_color` and `primary_border`, which take those tokens), on a transparent ground; the menu is the native `QMenu`, unstyled, so Windows' own menu colours apply. Exception to token use: listed in §10.
