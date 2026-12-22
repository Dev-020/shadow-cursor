"""
The overlay's window layering, as data (backlog #029).

Shadow Cursor puts several windows in the Windows topmost band, and the order between them
is a feature, not an accident:

    prompt bar  (front, while the user is typing)
    shadow cursor and its speech bubble
    response card
    HUD and its reading panel
    highlights, markers and the caption banner   (back)

Whichever topmost window was raised last wins, so the order has to be reasserted — by the
overlay's ~2 s watchdog, and immediately whenever the card or the bar appears.

Two measured Win32 facts drive the shape of `stacking_plan` (evidence:
internal notes §8):

1. `SetWindowPos`'s `hWndInsertAfter` names the window the positioned window is placed
   **behind**. So the chain starts at the layer that should end up on top, and each later
   layer is inserted after the one in front of it.
2. Inserting after a **non-topmost** window silently clears `WS_EX_TOPMOST`. A hidden or
   unregistered layer is therefore skipped entirely and never used as an anchor; only the
   frontmost visible layer uses `HWND_TOPMOST`.

There is deliberately no "skip the restack when the plan has not changed" shortcut: a foreign
window raising itself to `HWND_TOPMOST` changes the Z-order without changing our plan, which
is exactly the case the watchdog exists for.

Pure functions and plain tuples: no Qt, no Windows calls, testable without a display. The
caller injects how a plan is applied (`WindowStack(apply=...)`).
"""

from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# win32con.HWND_TOPMOST. Spelled out so this module imports on any platform.
HWND_TOPMOST = -1

# Front to back. The single source of truth for the wanted stacking order (#029, user 2026-09-18;
# #062 H2 adds "hud" under the shadow cursor and the card, and over the drawings).
LAYER_ORDER = ("bar", "cursor", "card", "hud", "drawings")

# (hwnd, insert_after) pairs, in the order they must be applied.
Plan = List[Tuple[int, int]]


@dataclass(frozen=True)
class Layer:
    """One window in the stack: its layer name, its native handle, and whether it is on screen."""
    name: str
    hwnd: int
    visible: bool = True

    @property
    def stackable(self) -> bool:
        """A layer only takes part when it exists and is on screen (fact 2 in the module docstring)."""
        return bool(self.hwnd) and self.visible


def stacking_plan(layers: Iterable[Layer]) -> Plan:
    """
    The ordered `SetWindowPos` arguments that put `layers` in `LAYER_ORDER`, front to back.

    The first stackable layer goes to `HWND_TOPMOST`; every later one is inserted after the
    previous stackable layer, which places it directly behind that window. Layers that are
    hidden, handle-less or absent are skipped and never used as an anchor.
    """
    by_name: Dict[str, Layer] = {}
    for layer in layers:
        if layer.name not in LAYER_ORDER:
            raise ValueError(f"unknown layer {layer.name!r}; expected one of {LAYER_ORDER}")
        by_name[layer.name] = layer

    plan: Plan = []
    anchor = HWND_TOPMOST
    for name in LAYER_ORDER:
        layer = by_name.get(name)
        if layer is None or not layer.stackable:
            continue
        plan.append((layer.hwnd, anchor))
        anchor = layer.hwnd
    return plan


def plan_layer_names(layers: Iterable[Layer]) -> List[str]:
    """The names taking part in the plan, front to back. For readable test failures and logs."""
    return [layer.name for layer in _in_order(layers) if layer.stackable]


def _in_order(layers: Iterable[Layer]) -> List[Layer]:
    by_name = {layer.name: layer for layer in layers}
    return [by_name[name] for name in LAYER_ORDER if name in by_name]


class WindowStack:
    """
    Holds the layer windows and reasserts their order.

    Windows register a source callable rather than a handle, so nothing forces a native handle
    to exist before it is needed and visibility is read at restack time:

        stack.register("cursor", lambda: (int(self.winId()), self.isVisible()))

    `apply` receives the plan; `src.win32_window.apply_stacking` is the real one, and tests pass
    a recorder. Keeping it injected is what keeps this module free of Qt and Windows.
    """

    def __init__(self, apply: Callable[[Plan], None]):
        self._apply = apply
        self._sources: Dict[str, Callable[[], Tuple[int, bool]]] = {}
        self.last_plan: Plan = []

    def register(self, name: str, source: Callable[[], Tuple[int, bool]]) -> None:
        if name not in LAYER_ORDER:
            raise ValueError(f"unknown layer {name!r}; expected one of {LAYER_ORDER}")
        self._sources[name] = source

    def layers(self) -> List[Layer]:
        """Current handle and visibility of every registered layer, in `LAYER_ORDER`."""
        found = []
        for name in LAYER_ORDER:
            source = self._sources.get(name)
            if source is None:
                continue
            try:
                hwnd, visible = source()
            except Exception as exc:  # noqa: BLE001 -- a window closed between registration and restack must not break the tick
                from src.transcript import log_once

                log_once(f"zorder: layer {name} source failed: {exc}")
                continue
            found.append(Layer(name, int(hwnd or 0), bool(visible)))
        return found

    def restack(self) -> Plan:
        """
        Reasserts the wanted order. Always applies: see the module docstring on why an
        unchanged plan is not a reason to skip.
        """
        plan = stacking_plan(self.layers())
        if plan:
            self._apply(plan)
        self.last_plan = plan
        return plan
