# 7.17 Qt widgets used directly

> Spec 7.17 of the [Shadow Cursor design system](../../DESIGN_SYSTEM.md). Values: [`docs/tokens.json`](../../tokens.json). Component entries (code path, uses, states): [`docs/components.json`](../../components.json), by the `C` ids below. `§` numbers refer to `DESIGN_SYSTEM.md`; the common states are its §7.

The audit found 14 Qt classes built straight from Qt (C91–C104: labels, frames, scroll areas, list widgets,
menus and others). Each takes its look from the spec of the component it stands in for (a `QLabel` used as meta
text is §7.10's meta text). A directly used widget with no spec of its own is a gap the component list records.
