# 7.7 Scroll bar

> Spec 7.7 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

1. **Purpose:** the vertical scroll bar of every scrolling view (C105).
2. **Anatomy:** width `component.scrollbar.width`, no track, handle `component.scrollbar.handle`, radius `radius.xs`, no arrows.
3. **States:** hover handle `component.scrollbar.handle-hover`.
4. **Copies today, all one spec:** `hud.py:1584`, `prompt_bar.py:228`, `chat_widget.py:1471`, `inspector_views.py:616` and `:1092`, `settings_widget.py:934`, `task_widget.py:579`. One generated stylesheet replaces them.
