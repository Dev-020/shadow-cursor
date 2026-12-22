"""
HUD presence state machine and `hud.json` persistence (#062 phase H3).

Pure Python (no Qt imports) so all state transitions, timings, and file persistence are
tested without a display.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from src.config import HUD_CONFIG, HudConfig

STATE_IN_USE = "in_use"
STATE_CLEARING = "clearing"
STATE_ROLLED_UP = "rolled_up"
STATE_DORMANT = "dormant"
STATE_MINIMIZED = "minimized"

STATES: tuple[str, ...] = (
    STATE_IN_USE,
    STATE_CLEARING,
    STATE_ROLLED_UP,
    STATE_DORMANT,
    STATE_MINIMIZED,
)

_TIME_EPSILON = 1e-9
_MIN_NONZERO_BAR_ALPHA = 1e-3


def log(msg: str) -> None:
    print(f"[Shadow Cursor] {msg}", flush=True)


def _nonzero_alpha(value: float, fallback: float) -> float:
    val = float(value)
    if val <= 0.0:
        val = float(fallback) if float(fallback) > 0.0 else _MIN_NONZERO_BAR_ALPHA
    return max(_MIN_NONZERO_BAR_ALPHA, min(1.0, val))


def _clamped_alpha(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class PresenceView:
    """Target visual outputs for a HUD presence state."""

    state: str
    rolled_down: bool
    panel_alpha: float
    bar_alpha: float
    outline_alpha: float
    controls_visible: bool
    unread: bool = False


class HudPresence:
    """
    Pure state machine driving the HUD's presence (`in_use`, `clearing`, `rolled_up`,
    `dormant`, `minimized`) from focus, pointer hover, answer arrival, minimize/restore,
    and an injected clock.
    """

    def __init__(
        self,
        config: HudConfig = HUD_CONFIG,
        *,
        clock: Callable[[], float] = time.monotonic,
        keep_shown: bool = False,
    ) -> None:
        self.config = config
        self._clock = clock
        self._keep_shown: bool = bool(keep_shown)
        self._state: str = STATE_DORMANT
        self._has_focus: bool = False
        self._has_pointer: bool = False
        self._unread: bool = False
        self._hover_started_at: Optional[float] = None
        self._countdown_remaining: Optional[float] = None
        self._countdown_started_at: Optional[float] = None
        self._answer_hold_until: Optional[float] = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def has_focus(self) -> bool:
        return self._has_focus

    @property
    def has_pointer(self) -> bool:
        return self._has_pointer

    @property
    def keep_shown(self) -> bool:
        return self._keep_shown

    @property
    def unread(self) -> bool:
        return self._unread if self._state == STATE_MINIMIZED else False

    @property
    def view(self) -> PresenceView:
        bar_alpha = _nonzero_alpha(self.config.bar_alpha, 0.95)
        panel_alpha = _clamped_alpha(self.config.panel_alpha)
        dormant_hit = _nonzero_alpha(self.config.dormant_hit_alpha, 0.03)
        dormant_outline = _clamped_alpha(self.config.dormant_outline_alpha)

        if self._state == STATE_IN_USE:
            return PresenceView(
                state=STATE_IN_USE,
                rolled_down=True,
                panel_alpha=panel_alpha,
                bar_alpha=bar_alpha,
                outline_alpha=1.0,
                controls_visible=True,
                unread=False,
            )
        if self._state == STATE_CLEARING:
            return PresenceView(
                state=STATE_CLEARING,
                rolled_down=True,
                panel_alpha=0.0,
                bar_alpha=bar_alpha,
                outline_alpha=1.0,
                controls_visible=True,
                unread=False,
            )
        if self._state == STATE_ROLLED_UP:
            return PresenceView(
                state=STATE_ROLLED_UP,
                rolled_down=False,
                panel_alpha=0.0,
                bar_alpha=bar_alpha,
                outline_alpha=1.0,
                controls_visible=True,
                unread=False,
            )
        if self._state == STATE_DORMANT:
            return PresenceView(
                state=STATE_DORMANT,
                rolled_down=False,
                panel_alpha=0.0,
                bar_alpha=dormant_hit,
                outline_alpha=dormant_outline,
                controls_visible=False,
                unread=False,
            )
        return PresenceView(
            state=STATE_MINIMIZED,
            rolled_down=False,
            panel_alpha=0.0,
            bar_alpha=0.0,
            outline_alpha=0.0,
            controls_visible=False,
            unread=bool(self._unread),
        )

    def needs_tick(self) -> bool:
        """True only while a decay countdown, answer hold, or hover wake is pending."""
        if self._state == STATE_MINIMIZED:
            return False
        if self._keep_shown:
            return bool(
                self._has_pointer
                and self._hover_started_at is not None
                and self._state in (STATE_DORMANT, STATE_CLEARING, STATE_ROLLED_UP)
            )
        if self._state == STATE_DORMANT:
            return self._has_pointer and self._hover_started_at is not None
        if self._state in (STATE_CLEARING, STATE_ROLLED_UP):
            if self._has_pointer:
                return self._hover_started_at is not None
            return self._countdown_started_at is not None and self._countdown_remaining is not None
        if self._state == STATE_IN_USE:
            if self._has_focus or self._has_pointer:
                return False
            return (
                self._answer_hold_until is not None
                or (self._countdown_started_at is not None and self._countdown_remaining is not None)
            )
        return False

    # ---- internal state transitions --------------------------------------

    def _clear_timers(self) -> None:
        self._hover_started_at = None
        self._countdown_remaining = None
        self._countdown_started_at = None
        self._answer_hold_until = None

    def _begin_decay_from_in_use(self, now: float) -> None:
        clear_after = float(self.config.clear_after_sec)
        if clear_after <= 0.0:
            self._enter_clearing(now)
        else:
            self._state = STATE_IN_USE
            self._countdown_remaining = clear_after
            self._countdown_started_at = now

    def _enter_clearing(self, now: float) -> None:
        self._state = STATE_CLEARING
        self._hover_started_at = None
        self._answer_hold_until = None
        self._countdown_remaining = max(0.0, float(self.config.roll_up_after_sec))
        self._countdown_started_at = None if self._has_pointer else now

    def _enter_rolled_up(self, now: float) -> None:
        self._state = STATE_ROLLED_UP
        self._hover_started_at = None
        self._answer_hold_until = None
        self._countdown_remaining = max(0.0, float(self.config.fade_after_sec))
        self._countdown_started_at = None if self._has_pointer else now

    def _enter_dormant(self) -> None:
        self._state = STATE_DORMANT
        self._clear_timers()

    # ---- inputs ----------------------------------------------------------

    def set_keep_shown_flag(self, on: bool) -> None:
        """Sets the keep-shown flag without changing state or timers (#111)."""
        self._keep_shown = bool(on)

    def set_keep_shown(self, on: bool) -> bool:
        """Turns keep-shown mode on or off. Returns whether the visual view changed."""
        on_bool = bool(on)
        if on_bool == self._keep_shown:
            return False
        before = self.view
        self._keep_shown = on_bool
        now = float(self._clock())
        if self._keep_shown:
            self._hover_started_at = None
            self._countdown_remaining = None
            self._countdown_started_at = None
            if self._state in (STATE_CLEARING, STATE_ROLLED_UP, STATE_DORMANT):
                self._state = STATE_IN_USE
        else:
            if not self._has_focus and not self._has_pointer and self._state == STATE_IN_USE:
                if self._answer_hold_until is not None and now + _TIME_EPSILON < self._answer_hold_until:
                    pass
                else:
                    self._answer_hold_until = None
                    self._begin_decay_from_in_use(now)
        return self.view != before

    def reset(self) -> bool:
        """Resets the presence machine to `dormant` with no focus, pointer, unread, or timers."""
        before = self.view
        self._state = STATE_DORMANT
        self._has_focus = False
        self._has_pointer = False
        self._unread = False
        self._clear_timers()
        return self.view != before

    def focus_in(self) -> bool:
        before = self.view
        if self._state == STATE_MINIMIZED:
            return False
        self._has_focus = True
        self._state = STATE_IN_USE
        self._clear_timers()
        return self.view != before

    def focus_out(self) -> bool:
        before = self.view
        if self._state == STATE_MINIMIZED or not self._has_focus:
            self._has_focus = False
            return False
        now = float(self._clock())
        self._has_focus = False
        if not self._has_pointer and self._state == STATE_IN_USE:
            if self._keep_shown:
                pass
            elif self._answer_hold_until is not None and now + _TIME_EPSILON < self._answer_hold_until:
                pass
            else:
                self._answer_hold_until = None
                self._begin_decay_from_in_use(now)
        return self.view != before

    def pointer_enter(self) -> bool:
        before = self.view
        if self._state == STATE_MINIMIZED or self._has_pointer:
            return False
        now = float(self._clock())
        self._has_pointer = True
        if self._state == STATE_IN_USE:
            self._hover_started_at = None
            self._countdown_remaining = None
            self._countdown_started_at = None
        elif self._state in (STATE_CLEARING, STATE_ROLLED_UP):
            if self._countdown_started_at is not None and self._countdown_remaining is not None:
                elapsed = max(0.0, now - self._countdown_started_at)
                self._countdown_remaining = max(0.0, self._countdown_remaining - elapsed)
            self._countdown_started_at = None
            self._hover_started_at = now
        elif self._state == STATE_DORMANT:
            self._hover_started_at = now
        return self.view != before

    def pointer_leave(self) -> bool:
        before = self.view
        if not self._has_pointer:
            return False
        now = float(self._clock())
        self._has_pointer = False
        self._hover_started_at = None
        if self._state == STATE_MINIMIZED:
            return False
        if self._state == STATE_IN_USE:
            if not self._has_focus:
                if self._keep_shown:
                    pass
                elif self._answer_hold_until is not None:
                    if now + _TIME_EPSILON >= self._answer_hold_until:
                        self._answer_hold_until = None
                        self._enter_clearing(now)
                else:
                    self._begin_decay_from_in_use(now)
        elif self._state in (STATE_CLEARING, STATE_ROLLED_UP):
            if not self._keep_shown:
                if self._countdown_remaining is not None:
                    self._countdown_started_at = now
        return self.view != before

    def answer_arrived(self) -> bool:
        before = self.view
        now = float(self._clock())
        if self._state == STATE_MINIMIZED:
            self._unread = True
            return self.view != before
        self._state = STATE_IN_USE
        self._hover_started_at = None
        self._countdown_remaining = None
        self._countdown_started_at = None
        self._answer_hold_until = now + max(0.0, float(self.config.answer_hold_sec))
        return self.view != before

    def minimize(self) -> bool:
        before = self.view
        if self._state != STATE_MINIMIZED:
            self._unread = False
        self._state = STATE_MINIMIZED
        self._has_focus = False
        self._has_pointer = False
        self._clear_timers()
        return self.view != before

    def restore(self) -> bool:
        before = self.view
        self._state = STATE_IN_USE
        self._unread = False
        self._has_focus = True
        self._clear_timers()
        return self.view != before

    def tick(self) -> bool:
        before = self.view
        if self._state == STATE_MINIMIZED:
            return False
        now = float(self._clock())

        if self._has_pointer:
            if self._state in (STATE_DORMANT, STATE_ROLLED_UP, STATE_CLEARING):
                if self._hover_started_at is not None:
                    elapsed = now - self._hover_started_at
                    if elapsed + _TIME_EPSILON >= float(self.config.wake_hover_sec):
                        self._state = STATE_IN_USE
                        self._clear_timers()
            elif self._state == STATE_IN_USE and self._answer_hold_until is not None:
                if now + _TIME_EPSILON >= self._answer_hold_until:
                    self._answer_hold_until = None
            return self.view != before

        if self._has_focus:
            return False

        if self._keep_shown:
            return self.view != before

        if self._state == STATE_IN_USE:
            if self._answer_hold_until is not None:
                if now + _TIME_EPSILON >= self._answer_hold_until:
                    self._answer_hold_until = None
                    self._enter_clearing(now)
                return self.view != before

        if self._countdown_started_at is not None and self._countdown_remaining is not None:
            elapsed = max(0.0, now - self._countdown_started_at)
            if elapsed + _TIME_EPSILON >= self._countdown_remaining:
                if self._state == STATE_IN_USE:
                    self._enter_clearing(now)
                elif self._state == STATE_CLEARING:
                    self._enter_rolled_up(now)
                elif self._state == STATE_ROLLED_UP:
                    self._enter_dormant()

        return self.view != before


# ---------------------------------------------------------------------------
# hud.json persistence
# ---------------------------------------------------------------------------


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_optional_strict_int(value: Any) -> bool:
    return value is None or _is_strict_int(value)


@dataclass
class HudState:
    """Persisted HUD pin state, pinned position, and size stored in `hud.json`."""

    pinned: bool = False
    x: Optional[int] = None
    y: Optional[int] = None
    width: Optional[int] = None
    panel_height: Optional[int] = None
    version: int = 1
    keep_shown: bool = False

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "pinned": self.pinned,
            "keep_shown": self.keep_shown,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "panel_height": self.panel_height,
        }


def load_hud_state(path: str | os.PathLike[str]) -> HudState:
    """
    Loads `HudState` from `path`. Missing files, corrupt JSON, non-object JSON, or any field
    with a wrong type logs one line and returns the default `HudState()`. Never raises.
    """
    try:
        target = os.fspath(path)
        if not os.path.isfile(target):
            log(f"hud: state file not found at {target}; using defaults")
            return HudState()
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        log(f"hud: could not read state from {path}: {exc}")
        return HudState()

    if not isinstance(data, dict):
        log(f"hud: state in {path} is not a JSON object; using defaults")
        return HudState()

    version = data.get("version", 1)
    pinned = data.get("pinned", False)
    keep_shown = data.get("keep_shown", False)
    x = data.get("x", None)
    y = data.get("y", None)
    width = data.get("width", None)
    panel_height = data.get("panel_height", None)

    if not _is_strict_int(version):
        log(f"hud: invalid 'version' in {path}; using defaults")
        return HudState()
    if not isinstance(pinned, bool):
        log(f"hud: invalid 'pinned' in {path}; using defaults")
        return HudState()
    if not isinstance(keep_shown, bool):
        log(f"hud: invalid 'keep_shown' in {path}; using defaults")
        return HudState()
    if not _is_optional_strict_int(x):
        log(f"hud: invalid 'x' in {path}; using defaults")
        return HudState()
    if not _is_optional_strict_int(y):
        log(f"hud: invalid 'y' in {path}; using defaults")
        return HudState()
    if not _is_optional_strict_int(width):
        log(f"hud: invalid 'width' in {path}; using defaults")
        return HudState()
    if not _is_optional_strict_int(panel_height):
        log(f"hud: invalid 'panel_height' in {path}; using defaults")
        return HudState()

    return HudState(
        pinned=pinned,
        keep_shown=keep_shown,
        x=x,
        y=y,
        width=width,
        panel_height=panel_height,
        version=version,
    )


def save_hud_state(path: str | os.PathLike[str], state: HudState) -> bool:
    """
    Atomically writes `state` to `path` via a sibling temporary file and `os.replace`.
    Creates parent directories if needed. On any error, logs one line, cleans up any
    temporary file, and returns `False`. Never raises.
    """
    tmp_path: Optional[str] = None
    try:
        target = os.path.abspath(os.fspath(path))
        folder = os.path.dirname(target)
        if folder:
            os.makedirs(folder, exist_ok=True)
        payload = json.dumps(state.to_json_dict(), indent=2, ensure_ascii=False) + "\n"
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(target)}.",
            suffix=".tmp",
            dir=folder or None,
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
        os.replace(tmp_path, target)
        tmp_path = None
        return True
    except Exception as exc:
        if tmp_path is not None:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                # Best-effort temp file cleanup; the outer error is logged below.
                pass
        log(f"hud: could not save state to {path}: {exc}")
        return False
