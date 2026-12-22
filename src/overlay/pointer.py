"""
The Shadow Cursor's state and state machine (#081 A1a), moved off `OverlayWindow` with no change
in behaviour so a second pointer (#060) and a queue of flights (#036) can build on it.

`Pointer` holds the position, angle, scale and colour, the mode (`idle_shadow`, `flying`,
`dwelling`, `returning`), the flight, the label and dwell, and the #043 visual state
(`cursor_state`, spinner, breathe phase, badge text, `turn_started_at`). It paints nothing and
reads no clock and no mouse: the caller passes `now` (the overlay keeps `time.time`, plan D4) and
`mouse_local` (the mouse in overlay-local coordinates plus the shadow offset).

`OverlayWindow` owns one and delegates through read-write properties, so everything that read or
wrote `overlay.cursor_x` and friends keeps working.
"""

import math
from typing import Any, Optional, Tuple

from PyQt6.QtGui import QColor

from src.animation import BezierFlight, ease_in_out_cubic, spring_follow
from src.config import ANIMATION_CONFIG
from src.theme import COLOR_POINTER_FILL


def _resting_color() -> QColor:
    return QColor(COLOR_POINTER_FILL)


class Pointer:
    def __init__(self, pointer_id: str = "shadow"):
        # Who this pointer is (#060 will add a second one) and who may move it (D3: None for now).
        self.id = pointer_id
        self.owner: Optional[str] = None
        # Which owner sent the current flight (D15). Nothing sets it yet (A2b does).
        self.flight_owner: Optional[str] = None

        # Position is relative to the virtual screen: (global_x - vx, global_y - vy)
        self.cursor_x = 100.0
        self.cursor_y = 100.0
        self.cursor_angle = ANIMATION_CONFIG.idle_cursor_angle
        self.cursor_scale = 1.0
        self.cursor_color = _resting_color()

        # Visual state (#043): "idle", "thinking", "run_active", "approval_waiting"
        self.cursor_state = "idle"
        self.spinner_angle = 0.0
        self.turn_started_at: Optional[float] = None
        self.approval_badge_text = "Approval waiting"
        self.breathe_phase = 0.0

        # Mode: "idle_shadow", "flying", "dwelling", "returning"
        self.mode = "idle_shadow"

        # Flight state
        self.active_flight: Optional[BezierFlight] = None
        self.flight_start_time = 0.0
        self.flight_duration = ANIMATION_CONFIG.flight_duration_sec
        self.current_label = ""
        self.dwell_start_time = 0.0
        self.dwell_duration = ANIMATION_CONFIG.default_dwell_sec

    # -- commands --------------------------------------------------------------------------

    def start_flight(self, target_x: float, target_y: float, label: str, dwell_sec: float,
                     color_hex: str, now: float, owner: Optional[Any] = None):
        """Initiates a Bézier swoop toward the target element."""
        p0 = (self.cursor_x, self.cursor_y)
        p2 = (target_x, target_y)
        self.active_flight = BezierFlight(p0, p2, apex_lift=ANIMATION_CONFIG.apex_arc_height)
        self.flight_start_time = now
        self.flight_duration = ANIMATION_CONFIG.flight_duration_sec
        self.current_label = label
        self.dwell_duration = dwell_sec
        self.cursor_color = QColor(color_hex)
        self.flight_owner = owner
        self.mode = "flying"

    def set_state(self, state: str, elapsed: Optional[float] = None,
                  badge_text: Optional[str] = None, *, now: float):
        """Transitions the pointer visual state: idle, thinking, run_active, approval_waiting (#043)."""
        self.cursor_state = state
        if elapsed is not None:
            self.turn_started_at = now - float(elapsed)
        elif self.cursor_state in ("thinking", "run_active"):
            if self.turn_started_at is None:
                self.turn_started_at = now
        else:
            self.turn_started_at = None
        if badge_text:
            self.approval_badge_text = str(badge_text)

    def reset(self):
        """What the `clear` command does to the cursor: back to following the mouse, visual state
        idle, label, colour and angle reset. (A2b replaces the old `clear` with `reset_flight`.)"""
        self.mode = "idle_shadow"
        self.cursor_state = "idle"
        self.turn_started_at = None
        self.current_label = ""
        self.cursor_color = _resting_color()
        self.cursor_angle = ANIMATION_CONFIG.idle_cursor_angle
        self.flight_owner = None

    def reset_flight(self, owner: Optional[str] = None):
        """Back to following the mouse; label, colour and angle reset; the visual state
        (`cursor_state`, `turn_started_at`, the badge) untouched. When a flight owner is recorded
        (D15), only that owner's reset does anything."""
        if self.flight_owner is not None and owner != self.flight_owner:
            return
        self.mode = "idle_shadow"
        self.current_label = ""
        self.cursor_color = _resting_color()
        self.cursor_angle = ANIMATION_CONFIG.idle_cursor_angle
        self.flight_owner = None

    # -- the 60 FPS state machine ----------------------------------------------------------

    def tick(self, now: float, mouse_local: Tuple[float, float]):
        """Advances one frame. `mouse_local` is the real mouse in overlay-local coordinates plus
        the shadow offset: where the shadow wants to be."""
        target_lx, target_ly = mouse_local

        if self.mode == "idle_shadow":
            # Follow the real mouse cursor with spring damping
            self.cursor_x, self.cursor_y = spring_follow(
                (self.cursor_x, self.cursor_y),
                (target_lx, target_ly),
                ANIMATION_CONFIG.shadow_damping
            )
            self.cursor_angle = ANIMATION_CONFIG.idle_cursor_angle  # Resting tilt (North-West)
            self.cursor_scale = 1.0

        elif self.mode == "flying":
            elapsed = now - self.flight_start_time
            progress = min(1.0, elapsed / self.flight_duration)
            eased_t = ease_in_out_cubic(progress)

            if self.active_flight:
                self.cursor_x, self.cursor_y = self.active_flight.evaluate(eased_t)
                self.cursor_angle = self.active_flight.tangent_angle(eased_t)
                self.cursor_scale = self.active_flight.scale_factor(eased_t, ANIMATION_CONFIG.apex_scale)

            if progress >= 1.0:
                self.mode = "dwelling"
                self.dwell_start_time = now
                self.cursor_angle = ANIMATION_CONFIG.idle_cursor_angle
                self.cursor_scale = 1.0

        elif self.mode == "dwelling":
            # Hold position and display label bubble
            dwell_elapsed = now - self.dwell_start_time
            if dwell_elapsed >= self.dwell_duration:
                # Return flight to mouse shadow
                p0 = (self.cursor_x, self.cursor_y)
                p2 = (target_lx, target_ly)
                self.active_flight = BezierFlight(p0, p2, apex_lift=ANIMATION_CONFIG.apex_arc_height)
                self.flight_start_time = now
                self.flight_duration = ANIMATION_CONFIG.flight_duration_sec * 0.8
                self.mode = "returning"

        elif self.mode == "returning":
            elapsed = now - self.flight_start_time
            progress = min(1.0, elapsed / self.flight_duration)
            eased_t = ease_in_out_cubic(progress)

            if self.active_flight:
                self.cursor_x, self.cursor_y = self.active_flight.evaluate(eased_t)
                self.cursor_angle = self.active_flight.tangent_angle(eased_t)
                self.cursor_scale = self.active_flight.scale_factor(eased_t, ANIMATION_CONFIG.apex_scale)

            if progress >= 1.0:
                self.mode = "idle_shadow"
                self.current_label = ""
                self.cursor_color = _resting_color()
                self.cursor_angle = ANIMATION_CONFIG.idle_cursor_angle

        # Animate pointer visual states (#043)
        if self.cursor_state == "thinking":
            self.spinner_angle = (self.spinner_angle + 6.0) % 360.0
        elif self.cursor_state == "approval_waiting":
            self.breathe_phase = (self.breathe_phase + 0.08) % (2.0 * math.pi)
