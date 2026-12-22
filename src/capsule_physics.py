"""
Spring-Leash with Deadzone Physics Engine for Ambient Shadow Capsule (#043).

Pure Python functions for calculating cursor-tethered capsule anchors,
screen boundary clamping, edge flipping, and deadzone stillness.
"""

import math
from dataclasses import dataclass
from typing import Tuple, Optional

from src.animation import spring_follow
from src.config import CAPSULE_CONFIG, CapsuleConfig

@dataclass
class CapsuleLeashState:
    """Tracks position and movement state of the leash-tethered capsule."""
    current_x: float = 0.0
    current_y: float = 0.0
    target_x: float = 0.0
    target_y: float = 0.0
    is_moving: bool = False
    last_typing_time: float = 0.0
    flipped_x: bool = False
    flipped_y: bool = False


def distance_to_capsule(
    cursor_x: float,
    cursor_y: float,
    capsule_x: float,
    capsule_y: float,
    width: float,
    height: float,
) -> float:
    """
    Computes Euclidean distance from cursor point to capsule rectangle.
    Returns 0.0 if cursor is inside or touching the capsule.
    """
    dx = max(capsule_x - cursor_x, 0.0, cursor_x - (capsule_x + width))
    dy = max(capsule_y - cursor_y, 0.0, cursor_y - (capsule_y + height))
    return math.hypot(dx, dy)


def compute_summon_anchor(
    cursor_x: int,
    cursor_y: int,
    screen_rect: Tuple[int, int, int, int],
    config: CapsuleConfig = CAPSULE_CONFIG,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> Tuple[int, int]:
    """
    Computes initial placement of capsule when summoned at cursor.
    Offset slightly so it does not obscure the cursor tip, clamped to screen.
    """
    sx, sy, sw, sh = screen_rect
    cw = int(width if width is not None else config.width)
    ch = int(height if height is not None else config.height)
    ox, oy = config.offset_x, config.offset_y

    tx = cursor_x + ox
    ty = cursor_y - oy - ch

    # If overflowing right or top, flip
    if tx + cw > sx + sw - 20:
        tx = cursor_x - ox - cw
    if ty < sy + 20:
        ty = cursor_y + oy

    # Clamping
    tx = max(sx + 10, min(tx, sx + sw - cw - 10))
    ty = max(sy + 10, min(ty, sy + sh - ch - 10))
    return int(tx), int(ty)


def compute_target_anchor(
    cursor_x: int,
    cursor_y: int,
    screen_rect: Tuple[int, int, int, int],
    config: CapsuleConfig = CAPSULE_CONFIG,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> Tuple[int, int, bool, bool]:
    """Legacy helper for initial anchor computation with flip flags."""
    sx, sy, sw, sh = screen_rect
    cw = int(width if width is not None else config.width)
    ch = int(height if height is not None else config.height)
    ox, oy = config.offset_x, config.offset_y
    flipped_x = (cursor_x + ox + cw > sx + sw - 20)
    flipped_y = (cursor_y - oy - ch < sy + 20)
    tx, ty = compute_summon_anchor(cursor_x, cursor_y, screen_rect, config, width=cw, height=ch)
    return tx, ty, flipped_x, flipped_y


def update_leash_position(
    state: CapsuleLeashState,
    cursor_x: int,
    cursor_y: int,
    screen_rect: Tuple[int, int, int, int],
    current_time: float,
    config: CapsuleConfig = CAPSULE_CONFIG,
    width: Optional[float] = None,
    height: Optional[float] = None,
) -> Tuple[int, int]:
    """
    Updates capsule position based on cursor distance and shadow-cursor spring damping.

    Core Rules:
    1. If actively typing, motion is 100% frozen.
    2. If cursor is within range (config.deadzone_radius) of the capsule in ANY direction:
       Capsule is stationary (is_moving = False) - user can click anywhere without it dodging.
    3. If cursor is outside of range:
       Reuses the shadow cursor's spring_follow damping with a C1 continuous smoothstep
       acceleration ramp past the deadzone boundary. Eliminates jumps, teleporting,
       or artificial velocity snapping so motion accelerates and decelerates with silky
       smooth spring physics.
    4. Screen margins clamp capsule strictly within visible bounds.
    """
    # Active typing pause: completely freeze motion
    if (current_time - state.last_typing_time) < config.typing_pause_sec:
        state.is_moving = False
        return int(round(state.current_x)), int(round(state.current_y))

    cw = float(width if width is not None else config.width)
    ch = float(height if height is not None else config.height)
    dist = distance_to_capsule(float(cursor_x), float(cursor_y), state.current_x, state.current_y, cw, ch)
    leash_range = config.deadzone_radius

    # If cursor is within range, stay completely still
    if dist <= leash_range:
        state.is_moving = False
        state.target_x = state.current_x
        state.target_y = state.current_y
        return int(round(state.current_x)), int(round(state.current_y))

    # Cursor is outside range: calculate continuous chase target
    # Find nearest point on capsule to cursor
    nx = min(max(float(cursor_x), state.current_x), state.current_x + cw)
    ny = min(max(float(cursor_y), state.current_y), state.current_y + ch)

    vx = float(cursor_x) - nx
    vy = float(cursor_y) - ny
    d = math.hypot(vx, vy)

    if d > 0:
        ux = vx / d
        uy = vy / d
    else:
        ux, uy = 0.0, 0.0

    # Gap beyond deadzone boundary
    gap = d - leash_range

    # Smooth acceleration ramp over the first 16px past the deadzone boundary
    # Cubic smoothstep (3*t^2 - 2*t^3) guarantees C1 continuous acceleration and deceleration
    ramp = min(1.0, gap / 16.0)
    smoothed_ramp = ramp * ramp * (3.0 - 2.0 * ramp)
    excess = gap * smoothed_ramp

    target_x = state.current_x + ux * excess
    target_y = state.current_y + uy * excess

    # Boundary clamp target
    sx, sy, sw, sh = screen_rect
    target_x = max(float(sx + 10), min(target_x, float(sx + sw - cw - 10)))
    target_y = max(float(sy + 10), min(target_y, float(sy + sh - ch - 10)))

    state.target_x = target_x
    state.target_y = target_y

    # Exact spring_follow reuse from shadow cursor
    damping = config.spring_stiffness
    next_x, next_y = spring_follow(
        (state.current_x, state.current_y),
        (target_x, target_y),
        damping
    )

    # Boundary clamp position
    next_x = max(float(sx + 10), min(next_x, float(sx + sw - cw - 10)))
    next_y = max(float(sy + 10), min(next_y, float(sy + sh - ch - 10)))

    state.current_x = next_x
    state.current_y = next_y
    state.is_moving = True

    return int(round(state.current_x)), int(round(state.current_y))
