"""
Tests for pointer visual states (#043):
- idle: 24px chevron with Nocturne dark fill and neutral border
- thinking: 30px rotating arc spinner with elapsed time
- run_active: steady 14px accent glow bloom
- approval_waiting: coral bloom and breathing badge
"""

import os
import queue
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import QPointF, QRectF
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtWidgets import QApplication

from src.config import ANIMATION_CONFIG, NOCTURNE_PALETTE
from src.overlay.window import OverlayWindow
from src.repaint import OverlaySnapshot, cursor_moved, cursor_layer_changed, cursor_rect, badge_rect, dirty_rects
from src.bridge import create_bridge_app
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def overlay(app):
    window = OverlayWindow(queue.Queue())
    window.timer.stop()
    yield window
    window.close()


def send(overlay, *commands):
    for command in commands:
        overlay.command_queue.put(command)
    overlay._process_commands()


@pytest.mark.medium
def test_pointer_state_defaults_to_idle(overlay):
    assert overlay.cursor_state == "idle"
    assert overlay.spinner_angle == 0.0
    assert overlay.turn_started_at is None


@pytest.mark.medium
def test_pointer_state_command_transitions(overlay):
    # Transition to thinking
    send(overlay, {"action": "cursor_state", "state": "thinking", "elapsed": 3.0})
    assert overlay.cursor_state == "thinking"
    assert overlay.turn_started_at is not None
    assert int(time.time() - overlay.turn_started_at) >= 2

    # Transition to run_active
    send(overlay, {"action": "cursor_state", "state": "run_active"})
    assert overlay.cursor_state == "run_active"

    # Transition to approval_waiting with custom badge text
    send(overlay, {"action": "cursor_state", "state": "approval_waiting", "badge_text": "Confirm tool execution"})
    assert overlay.cursor_state == "approval_waiting"
    assert overlay.approval_badge_text == "Confirm tool execution"

    # An agent's clear resets the flight of that owner, not the visual state (D3, D15)
    send(overlay, {"action": "clear"})
    assert overlay.cursor_state == "approval_waiting"
    assert overlay.approval_badge_text == "Confirm tool execution"


@pytest.mark.medium
def test_thinking_spinner_advances_on_tick(overlay):
    send(overlay, {"action": "cursor_state", "state": "thinking"})
    initial_angle = overlay.spinner_angle
    overlay._animation_tick()
    assert overlay.spinner_angle == (initial_angle + 6.0) % 360.0


@pytest.mark.medium
def test_approval_waiting_advances_breathe_phase(overlay):
    send(overlay, {"action": "cursor_state", "state": "approval_waiting"})
    initial_phase = overlay.breathe_phase
    overlay._animation_tick()
    assert overlay.breathe_phase > initial_phase


def test_dirty_rects_detects_pointer_state_and_badge():
    base = dict(
        cursor_x=500.0,
        cursor_y=400.0,
        cursor_angle=-135.0,
        cursor_scale=1.0,
        cursor_color="#2b2741",
        mode="idle_shadow",
        label="",
        label_size=(0.0, 0.0),
        geometry=(1920, 1200),
        cursor_state="idle",
        spinner_angle=0.0,
        elapsed_sec=0,
        breathe_phase=0.0,
    )
    idle_snap = OverlaySnapshot(**base)

    # 1. State change forces full repaint (returns None)
    thinking_snap = OverlaySnapshot(**{**base, "cursor_state": "thinking"})
    assert cursor_layer_changed(idle_snap, thinking_snap) is True
    assert dirty_rects(idle_snap, thinking_snap, 24.0) is None

    # 2. Spinner angle rotation triggers dirty rects around cursor
    snap_t1 = OverlaySnapshot(**{**base, "cursor_state": "thinking", "spinner_angle": 10.0})
    snap_t2 = OverlaySnapshot(**{**base, "cursor_state": "thinking", "spinner_angle": 16.0})
    assert cursor_moved(snap_t1, snap_t2) is True
    rects = dirty_rects(snap_t1, snap_t2, 24.0)
    assert rects is not None and len(rects) == 2

    # 3. Approval waiting includes badge rect
    snap_appr = OverlaySnapshot(**{**base, "cursor_state": "approval_waiting", "breathe_phase": 0.5})
    snap_appr2 = OverlaySnapshot(**{**base, "cursor_state": "approval_waiting", "breathe_phase": 0.6})
    brect = badge_rect(snap_appr)
    assert brect is not None
    assert brect[0] >= 500.0 + 18.0 - ANIMATION_CONFIG.repaint_rect_padding
    rects_appr = dirty_rects(snap_appr, snap_appr2, 24.0)
    assert rects_appr is not None and len(rects_appr) == 4  # 2 cursor + 2 badge


@pytest.mark.medium
def test_drawing_all_states_renders_without_error(overlay):
    img = QImage(300, 300, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    painter = QPainter(img)
    try:
        # Idle
        overlay.cursor_state = "idle"
        overlay._draw_cursor(painter, 150.0, 150.0, -135.0, 1.0)

        # Thinking
        overlay.cursor_state = "thinking"
        overlay.turn_started_at = time.time() - 2.0
        overlay.spinner_angle = 45.0
        overlay._draw_cursor(painter, 150.0, 150.0, -135.0, 1.0)

        # Run Active
        overlay.cursor_state = "run_active"
        overlay._draw_cursor(painter, 150.0, 150.0, -135.0, 1.0)

        # Approval Waiting
        overlay.cursor_state = "approval_waiting"
        overlay.approval_badge_text = "Action required"
        overlay.breathe_phase = 1.0
        overlay._draw_cursor(painter, 150.0, 150.0, -135.0, 1.0)

        # Speech bubble
        overlay._draw_bubble(painter, 150.0, 150.0, "Testing speech bubble with tail")
    finally:
        painter.end()


@pytest.mark.medium
def test_bridge_state_endpoint():
    q = queue.Queue()
    token = "test-bridge-token"
    app = create_bridge_app(q, bridge_token=token)
    client = TestClient(app, headers={"X-Shadow-Token": token})

    res = client.post("/state", json={"state": "thinking", "elapsed": 1.5})
    assert res.status_code == 200
    assert not q.empty()
    cmd = q.get()
    assert cmd["action"] == "cursor_state"
    assert cmd["state"] == "thinking"
    assert cmd["elapsed"] == 1.5
