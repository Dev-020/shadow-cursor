# Patterns

> Part of the [Shadow Cursor design system](../DESIGN_SYSTEM.md) (§8). Spec numbers (§7.n) are the files in `components/`.

| Pattern | Rule |
|---|---|
| Empty state | Centred `color.text.tertiary` line, one primary button (§7.2), no illustration. Today: C30, C86 (#118). |
| Loading | A placeholder line in `color.text.tertiary` ("Loading preview…") or the accent spinner; never a blank area. |
| Error | Text `color.status.alert.text` with the reason and the way out; a row or card on `color.status.alert.tint`. Colour never alone: the text says it failed. |
| Approval | A card with the request, one outlined primary (Approve) and one secondary (Reject); resolved cards dim (§7.9). |
| Status dot | 6px `radius.full` dot in a status base colour next to a word saying the state. |
