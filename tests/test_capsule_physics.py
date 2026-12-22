"""
Tests for Spring-Leash with Deadzone Physics Engine (#043).
"""

import pytest
from src.capsule_physics import (
    CapsuleLeashState,
    compute_target_anchor,
    distance_to_capsule,
    update_leash_position,
)
from src.config import CapsuleConfig


@pytest.fixture
def screen_rect():
    # 1920x1080 screen at (0, 0)
    return (0, 0, 1920, 1080)


@pytest.fixture
def config():
    return CapsuleConfig(
        width=420,
        height=44,
        offset_x=18,
        offset_y=18,
        deadzone_radius=30.0,
        spring_stiffness=0.18,
        typing_pause_sec=0.4,
    )


def test_distance_to_capsule():
    # Capsule at (100, 100) with width 420, height 44 -> x in [100, 520], y in [100, 144]
    # Inside
    assert distance_to_capsule(200, 120, 100, 100, 420, 44) == 0.0
    # Left by 30px
    assert distance_to_capsule(70, 120, 100, 100, 420, 44) == 30.0
    # Right by 40px
    assert distance_to_capsule(560, 120, 100, 100, 420, 44) == 40.0
    # Top by 25px
    assert distance_to_capsule(200, 75, 100, 100, 420, 44) == 25.0
    # Bottom by 50px
    assert distance_to_capsule(200, 194, 100, 100, 420, 44) == 50.0


def test_compute_target_anchor_mid_screen(screen_rect, config):
    # Cursor at (500, 500)
    tx, ty, flipped_x, flipped_y = compute_target_anchor(500, 500, screen_rect, config)
    # Default is up and right:
    # tx = 500 + 18 = 518
    # ty = 500 - 18 - 44 = 438
    assert tx == 518
    assert ty == 438
    assert not flipped_x
    assert not flipped_y


def test_compute_target_anchor_right_edge_flip(screen_rect, config):
    # Cursor near right edge: x = 1800
    tx, ty, flipped_x, flipped_y = compute_target_anchor(1800, 500, screen_rect, config)
    # 1800 + 18 + 420 = 2238 > 1900 -> flips to left:
    # tx = 1800 - 18 - 420 = 1362
    assert flipped_x is True
    assert tx == 1362
    assert ty == 438
    assert not flipped_y


def test_compute_target_anchor_top_edge_flip(screen_rect, config):
    # Cursor near top edge: y = 20
    tx, ty, flipped_x, flipped_y = compute_target_anchor(500, 20, screen_rect, config)
    # 20 - 18 - 44 = -42 < 20 -> flips to below:
    # ty = 20 + 18 = 38
    assert flipped_y is True
    assert ty == 38
    assert not flipped_x


def test_deadzone_freezes_movement_from_all_directions(screen_rect, config):
    # Place capsule at (500, 400)
    state = CapsuleLeashState(current_x=500.0, current_y=400.0)

    # 1. Cursor to the LEFT within range (e.g. 20px left of capsule -> x=480, y=420)
    pos = update_leash_position(state, 480, 420, screen_rect, current_time=1.0, config=config)
    assert pos == (500, 400)
    assert state.is_moving is False

    # 2. Cursor to the RIGHT within range (e.g. 20px right of capsule -> x=500+420+20=940, y=420)
    pos = update_leash_position(state, 940, 420, screen_rect, current_time=1.0, config=config)
    assert pos == (500, 400)
    assert state.is_moving is False

    # 3. Cursor ABOVE within range (e.g. 15px above -> x=600, y=385)
    pos = update_leash_position(state, 600, 385, screen_rect, current_time=1.0, config=config)
    assert pos == (500, 400)
    assert state.is_moving is False

    # 4. Cursor BELOW within range (e.g. 15px below -> x=600, y=400+44+15=459)
    pos = update_leash_position(state, 600, 459, screen_rect, current_time=1.0, config=config)
    assert pos == (500, 400)
    assert state.is_moving is False


def test_leash_chases_in_direction_of_cursor_pull(screen_rect, config):
    # Test chasing right
    state_r = CapsuleLeashState(current_x=500.0, current_y=400.0)
    pos_r = update_leash_position(state_r, 1200, 420, screen_rect, current_time=1.0, config=config)
    assert state_r.is_moving is True
    assert pos_r[0] > 500.0

    # Test chasing left
    state_l = CapsuleLeashState(current_x=500.0, current_y=400.0)
    pos_l = update_leash_position(state_l, 100, 420, screen_rect, current_time=1.0, config=config)
    assert state_l.is_moving is True
    assert pos_l[0] < 500.0

    # Test chasing down
    state_d = CapsuleLeashState(current_x=500.0, current_y=400.0)
    pos_d = update_leash_position(state_d, 600, 900, screen_rect, current_time=1.0, config=config)
    assert state_d.is_moving is True
    assert pos_d[1] > 400.0

    # Test chasing up
    state_u = CapsuleLeashState(current_x=500.0, current_y=400.0)
    pos_u = update_leash_position(state_u, 600, 100, screen_rect, current_time=1.0, config=config)
    assert state_u.is_moving is True
    assert pos_u[1] < 400.0


def test_active_typing_pauses_movement(screen_rect, config):
    state = CapsuleLeashState(current_x=500.0, current_y=400.0, last_typing_time=10.0)

    # Even with a huge cursor movement, if typing occurred 0.1s ago (< 0.4s), motion is frozen
    new_pos = update_leash_position(state, 1200, 900, screen_rect, current_time=10.1, config=config)

    assert new_pos == (500, 400)
    assert state.is_moving is False


def test_update_leash_position_custom_dimensions(screen_rect, config):
    # Test with custom dimensions e.g. ResponseCard width=420, height=120
    state = CapsuleLeashState(current_x=500.0, current_y=400.0)

    # Cursor 20px below bottom edge: y = 400 + 120 + 20 = 540 -> within 30px deadzone!
    pos = update_leash_position(state, 600, 540, screen_rect, current_time=1.0, config=config, width=420, height=120)
    assert pos == (500, 400)
    assert state.is_moving is False

    # Cursor 50px below bottom edge: y = 400 + 120 + 50 = 570 -> outside 30px deadzone!
    pos_outside = update_leash_position(state, 600, 570, screen_rect, current_time=1.0, config=config, width=420, height=120)
    assert state.is_moving is True
    assert pos_outside[1] > 400.0
