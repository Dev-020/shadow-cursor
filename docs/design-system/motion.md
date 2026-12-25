# Motion

> Part of the [Shadow Cursor design system](../DESIGN_SYSTEM.md) (§6). Values: [`docs/tokens.json`](../tokens.json). `§` numbers refer to `DESIGN_SYSTEM.md`.

| What moves | Tokens | Where |
|---|---|---|
| Hover and press feedback | `motion.duration.instant` | buttons, rows |
| Small reveals (a chip, a tooltip) | `motion.duration.quick`, `motion.easing.enter` | HUD, capsule |
| Drawings appear and leave | `motion.duration.fade-in`, `motion.duration.fade-out`, `motion.easing.standard` | `effects/Fade.qml` |
| Stroke draw-on, colour change | `motion.duration.draw-on` | `effects/DrawOn.qml`, `effects/ColourTo.qml` |
| Pulse | `motion.duration.pulse` | `effects/Pulse.qml` |
| Pointer flight, capsule leash | `ANIMATION_CONFIG` and `CAPSULE_CONFIG` physics (springs, not durations) | `src/animation.py`, `src/capsule_physics.py` |

**Reduced motion.** When Windows' "Show animations in Windows" is off (`SPI_GETCLIENTAREAANIMATION`), fades
become instant, pulses stop and the pointer jumps instead of flying. **The code does not do this yet** (no file at
`96b04ba` reads the setting): finding A3 in §9.
