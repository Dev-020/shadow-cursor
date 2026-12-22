"""
Monitor bounds checks (src/bounds.py) and the bridge's use of them (backlog #014).
Layout fixture: a 1920x1080 monitor to the LEFT of the primary (negative x) and a taller
2560x1440 primary, so the area under the left monitor (y 1080-1440) is shown by no monitor.
Run: python -m pytest tests/test_bounds.py
"""

import os
import queue
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from src.bounds import clamp_point, clamp_region, monitor_rects_or_empty
from src.bridge import create_bridge_app
import pytest

LEFT = (-1920, 0, 0, 1080)
PRIMARY = (0, 0, 2560, 1440)
MONITORS = [LEFT, PRIMARY]


def test_points_on_a_monitor_are_unchanged_including_negative_x():
    assert clamp_point(-500, 300, MONITORS) == (-500, 300, False)
    assert clamp_point(2559, 1439, MONITORS) == (2559, 1439, False)


def test_point_in_the_gap_under_the_shorter_monitor_moves_to_nearest_visible_point():
    # 100 px left of the primary vs 220 px below the left monitor: primary is nearer
    assert clamp_point(-100, 1300, MONITORS) == (0, 1300, True)
    # far left under the left monitor: its bottom edge is nearer
    assert clamp_point(-1800, 1100, MONITORS) == (-1800, 1079, True)


def test_points_beyond_the_virtual_screen_are_clamped():
    assert clamp_point(5000, -40, MONITORS) == (2559, 0, True)
    assert clamp_point(-3000, 500, MONITORS) == (-1920, 500, True)


def test_region_spanning_both_monitors_is_kept():
    assert clamp_region(-200, 100, 400, 300, MONITORS) == (-200, 100, 400, 300, False)


def test_region_hanging_into_the_gap_is_trimmed_to_its_main_monitor():
    # Mostly on the left monitor, bottom part in the gap below it
    assert clamp_region(-1000, 900, 300, 400, MONITORS) == (-1000, 900, 300, 180, True)


def test_region_entirely_off_screen_is_moved_onto_the_nearest_monitor():
    x, y, w, h, adjusted = clamp_region(3000, 200, 200, 100, MONITORS)
    assert adjusted and (w, h) == (200, 100)
    assert PRIMARY[0] <= x and x + w <= PRIMARY[2] and PRIMARY[1] <= y and y + h <= PRIMARY[3]


def test_no_monitor_information_skips_checks():
    assert clamp_point(99999, 99999, []) == (99999, 99999, False)
    assert monitor_rects_or_empty(lambda: (_ for _ in ()).throw(OSError("no display"))) == []


def make_client():
    commands = queue.Queue()
    token = "test-bridge-token"
    app = create_bridge_app(commands, monitor_source=lambda: MONITORS, bridge_token=token)
    return TestClient(app, headers={"X-Shadow-Token": token}), commands


@pytest.mark.medium
def test_bridge_cursor_reports_adjustment_and_queues_clamped_point():
    client, commands = make_client()
    body = client.post("/cursor", json={"x": -100, "y": 1300, "label": "gap"}).json()
    assert body["adjusted"] is True
    assert body["requested"] == {"x": -100, "y": 1300} and body["target"] == {"x": 0, "y": 1300}
    queued = commands.get_nowait()
    assert (queued["x"], queued["y"]) == (0, 1300)


@pytest.mark.medium
def test_bridge_in_bounds_commands_are_unchanged():
    client, commands = make_client()
    body = client.post("/cursor", json={"x": -500, "y": 300}).json()
    assert body == {"status": "ok", "action": "cursor_dispatched", "target": {"x": -500, "y": 300}, "adjusted": False}
    body = client.post("/cursors", json={"markers": [{"x": 10, "y": 10, "label": "a"}]}).json()
    assert body["adjusted"] == [] and body["count"] == 1
    commands.get_nowait()
    assert commands.get_nowait()["markers"][0] == {"x": 10, "y": 10, "label": "a", "color": "#10B981"}


@pytest.mark.medium
def test_bridge_markers_and_highlights_report_which_items_moved():
    client, commands = make_client()
    body = client.post("/cursors", json={"markers": [{"x": 10, "y": 10}, {"x": 9000, "y": 10}]}).json()
    assert body["adjusted"] == [{"index": 1, "requested": {"x": 9000, "y": 10}, "placed": {"x": 2559, "y": 10}}]
    body = client.post("/highlight", json={"regions": [{"x": -1000, "y": 900, "w": 300, "h": 400, "label": "box"}]}).json()
    assert body["adjusted"][0]["placed"] == {"x": -1000, "y": 900, "w": 300, "h": 180}
    commands.get_nowait()
    region = commands.get_nowait()["regions"][0]
    assert (region["x"], region["y"], region["w"], region["h"]) == (-1000, 900, 300, 180)
