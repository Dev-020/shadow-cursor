# Contrast pairs

> Part of the [Shadow Cursor design system](../DESIGN_SYSTEM.md) (§9). The tables are generated from [`docs/tokens.json`](../tokens.json) and `tools/design_system/contrast_pairs.yaml` by `tools/design_system/refresh_tables.py`: edit those, not the tables. To add a pair, add it to `contrast_pairs.yaml`. Translucent tokens are measured composited over each ground; `color.surface.glass` over `color.ground` at `opacity.glass`. Every pair that fails has a finding in §9.

<!-- generated:contrast (tools/design_system/refresh_tables.py; don't edit by hand) -->
| Foreground | on `color.ground` | on `color.surface.glass` | on `color.surface.base` | Needs | Pass |
|---|---|---|---|---|---|
| `color.text.strong` | 16.18:1 | 14.66:1 | 13.97:1 | 4.5:1 | yes |
| `color.text.primary` | 14.54:1 | 13.17:1 | 12.55:1 | 4.5:1 | yes |
| `color.text.secondary` | 7.62:1 | 7.13:1 | 6.89:1 | 4.5:1 | yes |
| `color.text.tertiary` | 5.19:1 | 4.96:1 | 4.84:1 | 4.5:1 | yes |
| `color.text.muted` | 3.58:1 | 3.49:1 | 3.42:1 | 4.5:1 | **no** |
| `color.accent.strong` | 11.73:1 | 10.62:1 | 10.12:1 | 4.5:1 | yes |
| `color.accent.base` | 5.45:1 | 4.94:1 | 4.71:1 | 3.0:1 | yes |
| `color.status.success.text` | 8.53:1 | 7.73:1 | 7.36:1 | 4.5:1 | yes |
| `color.status.alert.text` | 8.77:1 | 7.94:1 | 7.57:1 | 4.5:1 | yes |
| `color.status.alert.base` | 6.15:1 | 5.57:1 | 5.3:1 | 3.0:1 | yes |
| `color.status.warning.text` | 10.55:1 | 9.55:1 | 9.1:1 | 4.5:1 | yes |
| `color.focus.ring` | 5.45:1 | 4.94:1 | 4.71:1 | 3.0:1 | yes |
| `color.line.default` | 1.54:1 | 1.58:1 | 1.58:1 | 3.0:1 | **no** |
| `color.line.strong` | 2.3:1 | 2.3:1 | 2.28:1 | 3.0:1 | **no** |

| Foreground | Background | Ratio | Needs | Pass |
|---|---|---|---|---|
| disabled text (`color.text.primary` × `opacity.disabled`) | `color.surface.glass` | 3.79:1 | exempt | yes |
| `color.text.primary` | `color.accent.tint` on glass | 10.39:1 | 4.5:1 | yes |
| `color.drawing.text` | `color.drawing.plate` | 17.06:1 | 4.5:1 | yes |
<!-- /generated:contrast -->
