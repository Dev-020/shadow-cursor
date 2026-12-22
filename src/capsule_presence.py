"""
Capsule presence state machine (#114 P3).
Pure Python (no Qt imports) so all state transitions and timings are tested without a display.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from src.config import CAPSULE_CONFIG, CapsuleConfig

STATE_GONE = "gone"
STATE_SHOWN = "shown"
STATE_HELD = "held"
STATE_FADING = "fading"

STATES: tuple[str, ...] = (
    STATE_GONE,
    STATE_SHOWN,
    STATE_HELD,
    STATE_FADING,
)

_TIME_EPSILON = 1e-9


class CapsulePresence:
    """
    Pure state machine driving the capsule's presence (`gone`, `shown`, `held`, `fading`)
    from focus, hotkey summon/dismiss, and an injected clock.
    """

    def __init__(
        self,
        config: CapsuleConfig = CAPSULE_CONFIG,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._clock = clock
        self._state: str = STATE_GONE
        self._has_focus: bool = False
        self._hold_started_at: Optional[float] = None
        self._fade_started_at: Optional[float] = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def has_focus(self) -> bool:
        return self._has_focus

    @property
    def alpha(self) -> float:
        if self._state in (STATE_SHOWN, STATE_HELD):
            return 1.0
        if self._state == STATE_FADING:
            duration = max(0.0, float(self.config.fade_duration_ms) / 1000.0)
            if duration <= 0.0:
                return 0.0
            if self._fade_started_at is None:
                return 1.0
            elapsed = max(0.0, self._clock() - self._fade_started_at)
            val = 1.0 - (elapsed / duration)
            return max(0.0, min(1.0, val))
        return 0.0

    def summon(self) -> bool:
        """any state -> held, no focus, the hold counted from now."""
        self._state = STATE_HELD
        self._has_focus = False
        self._hold_started_at = self._clock()
        self._fade_started_at = None
        return True

    def restart_hold(self) -> bool:
        """If in held, restarts the hold countdown from now; returns True. Otherwise returns False."""
        if self._state == STATE_HELD:
            self._hold_started_at = self._clock()
            self._fade_started_at = None
            return True
        return False

    def focus_in(self) -> bool:
        """held, fading or shown -> shown with focus, countdowns cleared; gone -> no change."""
        if self._state in (STATE_HELD, STATE_FADING, STATE_SHOWN):
            changed = (
                self._state != STATE_SHOWN
                or not self._has_focus
                or self._hold_started_at is not None
                or self._fade_started_at is not None
            )
            self._state = STATE_SHOWN
            self._has_focus = True
            self._hold_started_at = None
            self._fade_started_at = None
            return changed
        return False

    def focus_out(self) -> bool:
        """shown -> held, the hold counted from now; otherwise only has_focus = False."""
        if self._state == STATE_SHOWN:
            self._state = STATE_HELD
            self._has_focus = False
            self._hold_started_at = self._clock()
            self._fade_started_at = None
            return True
        if self._has_focus:
            self._has_focus = False
            return True
        return False

    def tick(self) -> bool:
        """held and hold elapsed -> fading (fade counted from now); fading and fade elapsed -> gone."""
        if self._state == STATE_HELD:
            hold_sec = float(self.config.hold_after_focus_sec)
            elapsed = self._clock() - (self._hold_started_at if self._hold_started_at is not None else self._clock())
            if hold_sec <= 0.0 or elapsed >= hold_sec - _TIME_EPSILON:
                self._state = STATE_FADING
                self._fade_started_at = self._clock()
                self._hold_started_at = None
                return True
            return False

        if self._state == STATE_FADING:
            fade_sec = float(self.config.fade_duration_ms) / 1000.0
            elapsed = self._clock() - (self._fade_started_at if self._fade_started_at is not None else self._clock())
            if fade_sec <= 0.0 or elapsed >= fade_sec - _TIME_EPSILON:
                self._state = STATE_GONE
                self._has_focus = False
                self._fade_started_at = None
                self._hold_started_at = None
                return True
            return True

        return False

    def dismiss(self) -> bool:
        """any state -> gone, no focus, countdowns cleared."""
        changed = (
            self._state != STATE_GONE
            or self._has_focus
            or self._hold_started_at is not None
            or self._fade_started_at is not None
        )
        self._state = STATE_GONE
        self._has_focus = False
        self._hold_started_at = None
        self._fade_started_at = None
        return changed

    def needs_tick(self) -> bool:
        """True only in held or fading."""
        return self._state in (STATE_HELD, STATE_FADING)

    def tick_interval_ms(self) -> int:
        """presence_tick_ms in held, 16 in fading, 0 otherwise."""
        if self._state == STATE_HELD:
            return int(self.config.presence_tick_ms)
        if self._state == STATE_FADING:
            return 16
        return 0
