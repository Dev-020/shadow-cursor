# Decision log

> Part of the [Shadow Cursor design system](../DESIGN_SYSTEM.md) (§10). Every change to the tokens or the rules, approved by the owner. `S1`–`S13` and `C1`–`C5` are the 2026-11-15 conflict-table rows (internal notes); `A1`–`A5` are the accessibility findings in §9.

| Date | Change | Why | Approved |
|---|---|---|---|
| 2026-11-15 | First version: 181 tokens in `docs/tokens.json` | Started from the code (audit `2026-11-14-96b04ba`) and the Nocturne export; #134 Phase 4 | owner, conflict table |
| 2026-11-15 | S1: font family Segoe UI, not Inter | owner's choice; no font bundle | owner |
| 2026-11-15 | S2: label and title weight 600, against Nocturne's "not past 500" | owner's choice; principle 6 | owner |
| 2026-11-15 | S3: sizes in px; S4: whole-pixel spacing; S5: radii 2 / 4 / 8 / 14 / full | the mockup's sizes; Qt layouts take integers; Nocturne's radius scale | owner |
| 2026-11-15 | S6: translucent tints on a seven-step ladder | the windows draw over the desktop; about 45 strengths in the code collapse to 7 | owner |
| 2026-11-15 | S7: no pure white; `#ffffff` → `color.text.strong` (`#f3f5fe`) | Nocturne's rule; no record of why white was used | owner |
| 2026-11-15 | S8: separate drawing palette; S10: agent colour words kept as data | drawings sit over any app; agent words are content | owner |
| 2026-11-15 | S9: status colours from the mockup, plus a new warning (`#fbbf24`); brighter one-offs merge | Nocturne's set; Nocturne had no warning | owner |
| 2026-11-15 | S11: primary buttons outlined, not filled | Nocturne and its mockup; no record of choosing the fill | owner |
| 2026-11-15 | S12: focus as an accent border plus a painted ring; S13: disabled as colours at 45% | Qt stylesheets have no outline offset or widget opacity | owner |
| 2026-11-15 | C1–C5: single colours to their nearest token (`#7b6cc4` → accent.pressed, `#b2a6ee` → accent.soft, greys → neutral steps); `#f8fafc` stays a drawing colour | owner | owner |
| 2026-11-15 | Text selection uses `color.selection` (accent tint), not the HUD's sky blue (`hud.py:2955`) | Nocturne's `::selection`; one use, no record | #134 (by the owner's rule for accidents) |
| 2026-11-15 | Weight `bold` (700, 16 uses) merges into 600 | one label weight (S2) | #134 (accident rule) |
| 2026-11-16 | A2: `color.focus.ring` is the full accent, not accent at 0.55 | 0.55 was 2.4:1, below the 3:1 a focus ring needs; Nocturne's ring is solid | owner |
| 2026-11-16 | A4: `color.text.muted` for placeholders and large text only; small readable text uses `color.text.tertiary` | muted is 3.5:1, below 4.5:1 for small text | owner |
| 2026-11-16 | New `color.accent.line-mid` (accent at 0.55) for hover and active borders and the scroll bar handle on hover | after A2 those 0.5 uses are not focus and must not jump to the full accent | #134 |
| 2026-11-16 | The value mapping moved to the audit record (the audit record (not published)) | the convention's §3.2 asks to keep it, not where; only the migration reads it | owner |
| 2026-11-16 | Approved; status `in use` | owner read the document after the split | owner |
| 2026-11-16 | Shared words added (tiers, HUD presence states, conversation words, verbs) | moved from the retired `UI_NOMENCLATURE.md` (#134 Phase 5); its component names moved to the component list | #134 (a move, no rule changed) |
| 2026-11-16 | **Split:** this core file plus `docs/design-system/` (one file per spec, patterns, words, contrast, this log); no token value tables (values only in `docs/tokens.json`); the contrast pairs in a generated file instead of §9 | agents read only what a task needs; the old single file was 40 KB, half tables that repeated `tokens.json`. | owner |
| 2026-11-16 | **The files in `docs/` are the source.** `docs/tokens.json` is edited directly (no longer generated); the prose is edited in place; only the `generated:` blocks are rewritten, by `tools/design_system/refresh_tables.py`. The tools moved from `internal notes/` to `tools/design_system/` | a generated source of truth was backwards, and edits to the docs would have been overwritten from a hidden copy | owner |
| 2026-12-18 | New `ink.tint-a70` / `ink.tint-a55` (`#1e1b2e`) and `color.surface.tint` (0.70) / `color.surface.tint-soft` (0.55); `ElevationCard` (C35) border uses `color.accent.line` | these two cards keep their purple tint | owner |
| 2026-12-19 | New `color.status.alert.tint-strong` (`{status.coral-a28}`) | destructive confirm button (`confirm_bar_btn` in Target & trust) keeps its strong coral-tinted fill on the S6 ladder instead of dropping to `tint` (`0.10`) | #136 step C |
| 2026-12-19 | New `opacity.plate` (`0.92`), `opacity.drawing-fill` (`0.16`), `opacity.marker-fill` (`0.28`), `opacity.note-border` (`0.42`), `opacity.shadow-soft` (`0.28`), `opacity.shadow-pill` (`0.42`), `opacity.badge-border` (`0.7`) | overlay drawing plates, highlight/marker fills, note border, drop shadows, run pill fill, and approval badge border take tokens on the S6 ladder (and `0.92` beside `glass`/`bubble`) with no bare opacity literals in `src/overlay/` | #136 step D |
| 2026-12-19 | **The overlay keeps today's look where the specs differ:** the run pill's unread badge stays coral (`color.status.alert.base`, not `color.accent.base`); its fill stays `color.surface.deep` at `opacity.plate` (not glass); its notice text stays `VisualConfig`'s gold and coral (not `color.status.warning.text` / `alert.text`); highlight and stroke label text stays in the drawing's own colour (not `color.drawing.text`). Later steps don't change these to match specs 7.13 and 7.14 | the owner saw step D and chose today's look for all four | owner |
| 2026-12-19 | New `color.status.warning.pill` (primitive `status.gold`, `#e8c170`) | the run pill's attention notice keeps today's gold; `color.status.warning.base` (`#fbbf24`) is a different colour | owner |
| 2026-12-19 | New `color.drawing.bubble-border` and `color.agent.*` (red, orange, yellow, green, blue, purple, pink, white, gray) | semantic names for values already held by primitives (`drawing.slate-600`, `agent.*`), so code reads no primitive; the agent words are no longer an exception to token use | #136 step E |
| 2026-12-24 | Follows `convention/design-system` 0.2.0, which covers the 2026-11-16 split and its contrast file; token values repeated in the text give way to token names; the header gains a platform limits row; the component list follows `convention/ui-component-list` 0.2.0; §6 Motion moves to `design-system/motion.md` to keep the core under 16,000 characters | the new versions of both conventions | owner |
