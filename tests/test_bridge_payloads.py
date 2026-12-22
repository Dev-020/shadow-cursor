"""
The bridge's payloads (#081 A1b S2, plan D14 and D12): non-finite numbers are a 422, `null` means
"left out", every route stamps its owner, and a bridge drawing with no lifetime lasts 30 seconds.
TestClient on `create_bridge_app` with a plain queue; nothing listens on a port.
"""

import json
import queue

import pytest
from fastapi.testclient import TestClient

import src.bridge as bridge_module
from src.bridge import create_bridge_app

MONITORS = [(0, 0, 1920, 1080)]
JSON = {"content-type": "application/json"}


@pytest.fixture
def rig():
    commands = queue.Queue()
    token = "test-bridge-token"
    app = create_bridge_app(commands, monitor_source=lambda: MONITORS, bridge_token=token)
    client = TestClient(app, headers={"X-Shadow-Token": token})
    return client, commands


def post_raw(client, path, raw):
    """A body sent as the exact text, so NaN and Infinity reach the server as a caller would send them."""
    return client.post(path, content=raw, headers=JSON)


def drain(commands):
    sent = []
    while not commands.empty():
        sent.append(commands.get_nowait())
    return sent


def has_none(value):
    if value is None:
        return True
    if isinstance(value, dict):
        return any(has_none(v) for v in value.values())
    if isinstance(value, list):
        return any(has_none(v) for v in value)
    return False


# -- /cursor -----------------------------------------------------------------------------------

def test_cursor_with_null_duration_and_color_gets_the_defaults_and_no_none(rig):
    client, commands = rig
    response = post_raw(client, "/cursor", '{"x": 10, "y": 20, "duration": null, "color": null, "label": null, "screen": null}')
    assert response.status_code == 200
    (sent,) = drain(commands)
    assert sent == {"action": "cursor", "x": 10, "y": 20, "label": "", "screen": 0, "duration": 3.0,
                    "color": "#3B82F6", "owner": "outside"}
    assert not has_none(sent)


@pytest.mark.parametrize("field", ["duration", "x", "y"])
@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_cursor_with_a_non_finite_number_is_a_422_and_nothing_is_queued(rig, field, bad):
    client, commands = rig
    body = {"x": "1", "y": "2", "duration": "3"}
    body[field] = bad
    raw = "{" + ", ".join(f'"{k}": {v}' for k, v in body.items()) + "}"
    assert post_raw(client, "/cursor", raw).status_code == 422
    assert commands.empty()


def test_cursor_with_a_required_field_sent_as_null_is_a_422(rig):
    client, commands = rig
    assert post_raw(client, "/cursor", '{"x": null, "y": 2}').status_code == 422
    assert commands.empty()


# -- /caption ----------------------------------------------------------------------------------

def test_caption_with_null_duration_keeps_its_four_second_default(rig):
    client, commands = rig
    assert post_raw(client, "/caption", '{"text": "hi", "duration": null}').status_code == 200
    (sent,) = drain(commands)
    assert sent == {"action": "caption", "text": "hi", "duration": 4.0, "owner": "outside"}


@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_caption_with_a_non_finite_duration_is_a_422(rig, bad):
    client, commands = rig
    assert post_raw(client, "/caption", '{"text": "hi", "duration": %s}' % bad).status_code == 422
    assert commands.empty()


def test_caption_with_null_text_is_a_422(rig):
    client, commands = rig
    assert post_raw(client, "/caption", '{"text": null}').status_code == 422
    assert commands.empty()


@pytest.mark.parametrize("duration, expected", [(0, 30.0), (0.0, 30.0), (-5, 30.0), (2.5, 2.5), (60, 60.0)])
def test_caption_duration_of_zero_or_less_is_thirty_seconds(rig, duration, expected):
    client, commands = rig
    assert client.post("/caption", json={"text": "hi", "duration": duration}).status_code == 200
    assert drain(commands)[0]["duration"] == expected


def test_caption_omitted_duration_stays_four(rig):
    client, commands = rig
    client.post("/caption", json={"text": "hi"})
    assert drain(commands)[0]["duration"] == 4.0


# -- /cursor_state -----------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_cursor_state_with_a_non_finite_elapsed_is_a_422(rig, bad):
    client, commands = rig
    for route in ("/cursor_state", "/state"):
        assert post_raw(client, route, '{"state": "thinking", "elapsed": %s}' % bad).status_code == 422
    assert commands.empty()


def test_cursor_state_without_elapsed_queues_no_elapsed_key(rig):
    client, commands = rig
    assert client.post("/cursor_state", json={"state": "thinking"}).status_code == 200
    (sent,) = drain(commands)
    assert sent == {"action": "cursor_state", "state": "thinking", "badge_text": "Approval waiting",
                    "owner": "outside"}
    assert "elapsed" not in sent


def test_cursor_state_with_null_elapsed_and_badge_is_the_same_as_leaving_them_out(rig):
    client, commands = rig
    assert post_raw(client, "/state", '{"state": "idle", "elapsed": null, "badge_text": null}').status_code == 200
    (sent,) = drain(commands)
    assert sent == {"action": "cursor_state", "state": "idle", "badge_text": "Approval waiting", "owner": "outside"}


def test_cursor_state_with_a_finite_elapsed_is_kept(rig):
    client, commands = rig
    client.post("/cursor_state", json={"state": "thinking", "elapsed": 2.5})
    assert drain(commands)[0]["elapsed"] == 2.5


# -- /cursors ----------------------------------------------------------------------------------

def test_cursors_items_with_null_fields_get_the_defaults(rig):
    client, commands = rig
    response = post_raw(client, "/cursors", '{"markers": [{"x": 5, "y": 6, "label": null, "color": null}], '
                                            '"clear_existing": null, "duration": null}')
    assert response.status_code == 200
    (sent,) = drain(commands)
    assert sent["markers"] == [{"x": 5, "y": 6, "label": "", "color": "#10B981"}]
    assert sent["clear_existing"] is True
    assert not has_none(sent)


@pytest.mark.parametrize("item", [
    '{"x": NaN, "y": 6}', '{"x": 5, "y": Infinity}', '{"x": 5, "y": -Infinity, "label": "a"}',
])
def test_cursors_items_with_non_finite_numbers_are_a_422(rig, item):
    client, commands = rig
    assert post_raw(client, "/cursors", '{"markers": [%s]}' % item).status_code == 422
    assert commands.empty()


def test_cursors_with_a_non_finite_duration_is_a_422(rig):
    client, commands = rig
    assert post_raw(client, "/cursors", '{"markers": [{"x": 1, "y": 1}], "duration": Infinity}').status_code == 422
    assert post_raw(client, "/cursors", '{"markers": [{"x": 1, "y": 1}], "duration": NaN}').status_code == 422
    assert commands.empty()


def test_cursors_with_a_null_item_field_that_is_required_is_a_422(rig):
    client, commands = rig
    assert post_raw(client, "/cursors", '{"markers": [{"x": null, "y": 6}]}').status_code == 422
    assert post_raw(client, "/cursors", '{"markers": null}').status_code == 422
    assert commands.empty()


@pytest.mark.parametrize("duration", [None, 0, -1, 0.0])
def test_cursors_without_a_positive_duration_get_thirty_seconds(rig, duration):
    client, commands = rig
    body = {"markers": [{"x": 1, "y": 1}]}
    if duration is not None:
        body["duration"] = duration
    assert client.post("/cursors", json=body).status_code == 200
    assert drain(commands)[0]["duration"] == 30.0


def test_cursors_omitted_duration_is_thirty_seconds_and_null_is_the_same(rig):
    client, commands = rig
    client.post("/cursors", json={"markers": [{"x": 1, "y": 1}]})
    post_raw(client, "/cursors", '{"markers": [{"x": 1, "y": 1}], "duration": null}')
    assert [c["duration"] for c in drain(commands)] == [30.0, 30.0]


def test_cursors_keep_a_positive_duration(rig):
    client, commands = rig
    client.post("/cursors", json={"markers": [{"x": 1, "y": 1}], "duration": 12.5})
    assert drain(commands)[0]["duration"] == 12.5


def test_the_thirty_seconds_come_from_the_config(rig, monkeypatch):
    client, commands = rig
    monkeypatch.setattr(bridge_module.VISUAL_CONFIG, "outside_default_lifetime_sec", 45.0)
    client.post("/cursors", json={"markers": [{"x": 1, "y": 1}]})
    assert drain(commands)[0]["duration"] == 45.0


# -- /highlight --------------------------------------------------------------------------------

def test_highlight_items_with_null_fields_get_the_defaults_and_no_none(rig):
    client, commands = rig
    response = post_raw(client, "/highlight", '{"regions": [{"x": 1, "y": 2, "w": 30, "h": 40, "label": null, "color": null}], '
                                              '"duration": null}')
    assert response.status_code == 200
    (sent,) = drain(commands)
    assert sent["regions"] == [{"x": 1, "y": 2, "w": 30, "h": 40, "label": ""}]
    assert sent["duration"] == 8.0
    assert not has_none(sent)


@pytest.mark.parametrize("item", [
    '{"x": 1, "y": 2, "w": NaN, "h": 4}', '{"x": Infinity, "y": 2, "w": 3, "h": 4}',
    '{"x": 1, "y": 2, "w": 3, "h": -Infinity}',
])
def test_highlight_items_with_non_finite_numbers_are_a_422(rig, item):
    client, commands = rig
    assert post_raw(client, "/highlight", '{"regions": [%s]}' % item).status_code == 422
    assert commands.empty()


def test_highlight_with_a_non_finite_duration_is_a_422(rig):
    client, commands = rig
    for bad in ("Infinity", "-Infinity", "NaN"):
        raw = '{"regions": [{"x": 1, "y": 2, "w": 3, "h": 4}], "duration": %s}' % bad
        assert post_raw(client, "/highlight", raw).status_code == 422
    assert commands.empty()


@pytest.mark.parametrize("duration", [0, 0.0, -3])
def test_highlight_duration_of_zero_or_less_is_thirty_seconds(rig, duration):
    client, commands = rig
    client.post("/highlight", json={"regions": [{"x": 1, "y": 2, "w": 3, "h": 4}], "duration": duration})
    assert drain(commands)[0]["duration"] == 30.0


def test_highlight_omitted_duration_stays_eight(rig):
    client, commands = rig
    client.post("/highlight", json={"regions": [{"x": 1, "y": 2, "w": 3, "h": 4}]})
    assert drain(commands)[0]["duration"] == 8.0


# -- /screenshot -------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_screenshot_with_a_non_finite_scale_is_a_422_and_captures_nothing(rig, monkeypatch, bad):
    client, _ = rig
    calls = []
    monkeypatch.setattr(bridge_module, "capture_screen", lambda **kw: calls.append(kw) or {})
    assert post_raw(client, "/screenshot", '{"scale": %s}' % bad).status_code == 422
    assert calls == []


def test_screenshot_with_null_fields_uses_the_defaults(rig, monkeypatch):
    client, _ = rig
    calls = []
    monkeypatch.setattr(bridge_module, "capture_screen", lambda **kw: calls.append(kw) or {"ok": True})
    assert post_raw(client, "/screenshot", '{"screen": null, "scale": null}').status_code == 200
    assert calls == [{"monitor_idx": 0, "scale": 1.0}]


# -- the owner ---------------------------------------------------------------------------------

ROUTES = [
    ("/cursor", {"x": 1, "y": 2}),
    ("/cursors", {"markers": [{"x": 1, "y": 2}]}),
    ("/highlight", {"regions": [{"x": 1, "y": 2, "w": 3, "h": 4}]}),
    ("/shapes", {"shapes": [{"kind": "marker", "x": 1, "y": 2}]}),
    ("/caption", {"text": "hi"}),
    ("/clear", {}),
    ("/cursor_state", {"state": "thinking"}),
    ("/state", {"state": "idle"}),
]


@pytest.mark.parametrize("path, body", ROUTES)
def test_every_route_stamps_outside(rig, path, body):
    client, commands = rig
    assert client.post(path, json=body).status_code == 200
    (sent,) = drain(commands)
    assert sent["owner"] == "outside"


@pytest.mark.parametrize("path, body", ROUTES)
@pytest.mark.parametrize("claim", ["frontline", "middleman", "orchestrator", "user", None, 5])
def test_a_payload_cannot_claim_another_owner(rig, path, body, claim):
    client, commands = rig
    assert client.post(path, json=dict(body, owner=claim)).status_code == 200
    (sent,) = drain(commands)
    assert sent["owner"] == "outside"


def test_the_responses_are_unchanged(rig):
    client, commands = rig
    assert client.post("/cursor", json={"x": 10, "y": 20}).json() == {
        "status": "ok", "action": "cursor_dispatched", "target": {"x": 10, "y": 20}, "adjusted": False}
    assert client.post("/caption", json={"text": "hi"}).json() == {"status": "ok", "caption": "hi"}
    assert client.post("/clear").json() == {"status": "ok", "action": "cleared"}
    assert client.post("/cursor_state", json={"state": "idle"}).json() == {
        "status": "ok", "action": "state_updated", "state": "idle"}
    body = client.post("/cursors", json={"markers": [{"x": 1, "y": 1}]}).json()
    assert body == {"status": "ok", "action": "markers_placed", "count": 1, "adjusted": []}
    body = client.post("/highlight", json={"regions": [{"x": 1, "y": 1, "w": 2, "h": 2}]}).json()
    assert body == {"status": "ok", "action": "highlights_placed", "count": 1, "adjusted": []}


def test_a_non_finite_422_is_a_real_json_answer_naming_the_field(rig):
    client, _ = rig
    response = post_raw(client, "/caption", '{"text": "hi", "duration": Infinity}')
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", "duration"] and error["input"] == "inf"


def test_an_ordinary_422_keeps_fastapis_shape(rig):
    client, _ = rig
    response = client.post("/cursor", json={"x": "left", "y": 2})
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", "x"] and error["input"] == "left" and error["type"] == "int_parsing"


def test_the_queued_command_is_json_clean(rig):
    client, commands = rig
    client.post("/cursors", json={"markers": [{"x": 1, "y": 2}], "duration": 5})
    json.dumps(drain(commands)[0], allow_nan=False)


# -- integer 32-bit bounds ---------------------------------------------------------------------

INT32_OVERFLOW_CASES = [
    ("/cursor", {"x": 2**31, "y": 0}),
    ("/cursor", {"x": -2**31 - 1, "y": 0}),
    ("/cursor", {"x": 0, "y": 2**31}),
    ("/cursor", {"x": 0, "y": -2**31 - 1}),
    ("/cursor", {"x": 0, "y": 0, "screen": 2**31}),
    ("/cursor", {"x": 0, "y": 0, "screen": -2**31 - 1}),
    ("/cursors", {"markers": [{"x": 2**31, "y": 0}]}),
    ("/cursors", {"markers": [{"x": -2**31 - 1, "y": 0}]}),
    ("/cursors", {"markers": [{"x": 0, "y": 2**31}]}),
    ("/cursors", {"markers": [{"x": 0, "y": -2**31 - 1}]}),
    ("/highlight", {"regions": [{"x": 2**31, "y": 0, "w": 1, "h": 1}]}),
    ("/highlight", {"regions": [{"x": -2**31 - 1, "y": 0, "w": 1, "h": 1}]}),
    ("/highlight", {"regions": [{"x": 0, "y": 2**31, "w": 1, "h": 1}]}),
    ("/highlight", {"regions": [{"x": 0, "y": -2**31 - 1, "w": 1, "h": 1}]}),
    ("/highlight", {"regions": [{"x": 0, "y": 0, "w": 2**31, "h": 1}]}),
    ("/highlight", {"regions": [{"x": 0, "y": 0, "w": -2**31 - 1, "h": 1}]}),
    ("/highlight", {"regions": [{"x": 0, "y": 0, "w": 1, "h": 2**31}]}),
    ("/highlight", {"regions": [{"x": 0, "y": 0, "w": 1, "h": -2**31 - 1}]}),
    ("/screenshot", {"screen": 2**31}),
    ("/screenshot", {"screen": -2**31 - 1}),
]


@pytest.mark.parametrize("path, body", INT32_OVERFLOW_CASES)
def test_integer_fields_out_of_32_bit_bounds_are_422_and_queue_nothing(rig, path, body):
    client, commands = rig
    assert client.post(path, json=body).status_code == 422
    assert commands.empty()


INT32_EDGE_CASES = [
    ("/cursor", {"x": 2**31 - 1, "y": -2**31, "screen": 2**31 - 1}),
    ("/cursor", {"x": -2**31, "y": 2**31 - 1, "screen": -2**31}),
    ("/cursors", {"markers": [{"x": 2**31 - 1, "y": -2**31}]}),
    ("/cursors", {"markers": [{"x": -2**31, "y": 2**31 - 1}]}),
    ("/highlight", {"regions": [{"x": 2**31 - 1, "y": -2**31, "w": 2**31 - 1, "h": -2**31}]}),
    ("/highlight", {"regions": [{"x": -2**31, "y": 2**31 - 1, "w": -2**31, "h": 2**31 - 1}]}),
    ("/screenshot", {"screen": 2**31 - 1}),
    ("/screenshot", {"screen": -2**31}),
]


@pytest.mark.parametrize("path, body", INT32_EDGE_CASES)
def test_integer_fields_at_32_bit_edges_are_accepted(rig, monkeypatch, path, body):
    client, commands = rig
    monkeypatch.setattr(bridge_module, "capture_screen", lambda **kw: {"ok": True})
    assert client.post(path, json=body).status_code == 200


# -- effects field in bridge payloads (Decision 3) ---------------------------------------------

def test_effects_field_accepted_on_routes(rig):
    client, commands = rig

    # /cursors with string and object effects
    res = client.post("/cursors", json={
        "markers": [{"x": 10, "y": 20}],
        "effects": ["pulse", {"type": "glow", "radius": 25}],
    })
    assert res.status_code == 200
    sent = drain(commands)[0]
    assert sent["effects"] == ["pulse", {"type": "glow", "radius": 25}]

    # /highlight with object effects
    res = client.post("/highlight", json={
        "regions": [{"x": 10, "y": 20, "w": 30, "h": 40}],
        "effects": [{"type": "draw_on", "duration_ms": 400}],
    })
    assert res.status_code == 200
    sent = drain(commands)[0]
    assert sent["effects"] == [{"type": "draw_on", "duration_ms": 400}]

    # /caption with effects
    res = client.post("/caption", json={
        "text": "test caption",
        "effects": ["colour_to"],
    })
    assert res.status_code == 200
    sent = drain(commands)[0]
    assert sent["effects"] == ["colour_to"]


def test_effects_omitted_means_no_effects_in_queued_dict(rig):
    client, commands = rig
    client.post("/cursors", json={"markers": [{"x": 10, "y": 20}]})
    sent = drain(commands)[0]
    assert "effects" not in sent

    client.post("/highlight", json={"regions": [{"x": 10, "y": 20, "w": 30, "h": 40}]})
    sent = drain(commands)[0]
    assert "effects" not in sent

    client.post("/caption", json={"text": "hello"})
    sent = drain(commands)[0]
    assert "effects" not in sent


def test_effects_more_than_eight_items_is_a_422(rig):
    client, commands = rig
    bad_effects = ["pulse"] * 9

    assert client.post("/cursors", json={"markers": [{"x": 1, "y": 2}], "effects": bad_effects}).status_code == 422
    assert client.post("/highlight", json={"regions": [{"x": 1, "y": 2, "w": 3, "h": 4}], "effects": bad_effects}).status_code == 422
    assert client.post("/caption", json={"text": "hi", "effects": bad_effects}).status_code == 422
    assert commands.empty()


@pytest.mark.parametrize("bad_val", ["NaN", "Infinity", "-Infinity"])
def test_effects_with_non_finite_float_is_a_422(rig, bad_val):
    client, commands = rig
    # Send NaN / Infinity inside an effect object
    raw = f'{{"text": "hi", "effects": [{{"type": "glow", "radius": {bad_val}}}]}}'
    assert post_raw(client, "/caption", raw).status_code == 422
    assert commands.empty()

    raw_cursors = f'{{"markers": [{{"x": 1, "y": 2}}], "effects": [{{"type": "pulse", "period_ms": {bad_val}}}]}}'
    assert post_raw(client, "/cursors", raw_cursors).status_code == 422
    assert commands.empty()


def test_effects_with_large_int_is_a_200(rig):
    client, commands = rig
    raw_cursors = f'{{"markers": [{{"x": 1, "y": 2}}], "effects": [{{"type": "pulse", "period_ms": 1{"0"*400}}}]}}'
    res = post_raw(client, "/cursors", raw_cursors)
    assert res.status_code == 200
    sent = drain(commands)[0]
    assert len(sent["markers"]) == 1
    assert sent["effects"][0]["period_ms"] == 10**400



# -- /shapes (#082 P1) -------------------------------------------------------------------------

import importlib.util
from pathlib import Path

from src import mcp_server
from src.command_limiter import coalesce_commands
from src.config import VISUAL_CONFIG

pytestmark = pytest.mark.medium

PICTURE = [
    {"kind": "marker", "x": 10, "y": 20, "label": "1. Open", "color": "#10B981"},
    {"kind": "highlight", "x": 5, "y": 6, "w": 300, "h": 200, "label": "Panel"},
    {"kind": "note", "x": 400, "y": 120, "text": "Here $a^2$", "style": "plate"},
]


def test_shapes_each_kind_is_queued_stamped_outside_with_the_defaults(rig):
    client, commands = rig
    response = client.post("/shapes", json={"shapes": PICTURE})
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "action": "shapes_placed", "count": 3, "adjusted": []}
    (sent,) = drain(commands)
    assert sent["owner"] == "outside" and sent["action"] == "shapes"
    assert sent["clear_existing"] is True
    assert sent["duration"] == 30.0
    assert "effects" not in sent
    marker, highlight, note = sent["shapes"]
    assert marker == {"kind": "marker", "x": 10, "y": 20, "label": "1. Open", "color": "#10B981"}
    assert highlight == {"kind": "highlight", "x": 5, "y": 6, "w": 300, "h": 200, "label": "Panel"}
    assert note == {"kind": "note", "x": 400, "y": 120, "text": "Here $a^2$", "style": "plate"}
    assert not has_none(sent)


def test_shapes_items_with_null_fields_get_the_defaults(rig):
    client, commands = rig
    body = {"shapes": [{"kind": "marker", "x": 1, "y": 2, "label": None, "color": None},
                       {"kind": "note", "x": 1, "y": 2, "text": "t", "color": None, "style": None}],
            "clear_existing": None, "duration": None}
    assert client.post("/shapes", json=body).status_code == 200
    (sent,) = drain(commands)
    assert sent["shapes"] == [{"kind": "marker", "x": 1, "y": 2, "label": "", "color": "#10B981"},
                              {"kind": "note", "x": 1, "y": 2, "text": "t", "style": "auto"}]
    assert sent["clear_existing"] is True and sent["duration"] == 30.0


@pytest.mark.parametrize("duration, expected", [(12.5, 12.5), (0, 30.0), (-3, 30.0)])
def test_shapes_duration(rig, duration, expected):
    client, commands = rig
    client.post("/shapes", json={"shapes": PICTURE, "duration": duration})
    assert drain(commands)[0]["duration"] == expected


def test_shapes_effects_and_clear_existing_pass_through(rig):
    client, commands = rig
    client.post("/shapes", json={"shapes": PICTURE, "effects": ["fade", {"kind": "pulse"}], "clear_existing": False})
    (sent,) = drain(commands)
    assert sent["effects"] == ["fade", {"kind": "pulse"}] and sent["clear_existing"] is False


def test_shapes_an_empty_list_is_accepted_and_queued(rig):
    client, commands = rig
    assert client.post("/shapes", json={"shapes": []}).status_code == 200
    assert drain(commands)[0]["shapes"] == []


def error_locations(response):
    return [tuple(e["loc"]) for e in response.json()["detail"]]


@pytest.mark.parametrize("bad_item", [
    {"kind": "marker", "x": "left", "y": 2},
    {"kind": "marker", "x": 1},
    {"kind": "highlight", "x": 1, "y": 2, "w": 0, "h": 5},
    {"kind": "highlight", "x": 1, "y": 2, "w": 5, "h": -1},
    {"kind": "highlight", "x": 1, "y": 2},
    {"kind": "note", "x": 1, "y": 2},
    {"kind": "note", "x": 1, "y": 2, "text": "x" * 2001},
    {"kind": "note", "x": 1, "y": 2, "text": "t", "style": "fancy"},
    {"kind": "arrow", "x": 1, "y": 2},
    {"x": 1, "y": 2},
    {"kind": "marker", "x": 2 ** 31, "y": 2},
])
def test_shapes_a_bad_item_is_a_422_naming_its_index_and_queues_nothing(rig, bad_item):
    client, commands = rig
    good = {"kind": "marker", "x": 1, "y": 1}
    response = client.post("/shapes", json={"shapes": [good, good, bad_item]})
    assert response.status_code == 422
    assert all(loc[:3] == ("body", "shapes", 2) for loc in error_locations(response))
    assert drain(commands) == []


def test_shapes_over_the_item_cap_is_a_422(rig):
    client, commands = rig
    cap = VISUAL_CONFIG.max_items_per_command
    item = {"kind": "marker", "x": 1, "y": 1}
    assert client.post("/shapes", json={"shapes": [item] * cap}).status_code == 200
    drain(commands)
    response = client.post("/shapes", json={"shapes": [item] * (cap + 1)})
    assert response.status_code == 422 and ("body", "shapes") in error_locations(response)
    assert drain(commands) == []


def test_shapes_not_a_list_or_missing_is_a_422(rig):
    client, commands = rig
    assert client.post("/shapes", json={"shapes": "x"}).status_code == 422
    assert client.post("/shapes", json={}).status_code == 422
    assert drain(commands) == []


@pytest.mark.parametrize("raw", [
    '{"shapes": [{"kind": "marker", "x": NaN, "y": 1}]}',
    '{"shapes": [{"kind": "marker", "x": 1, "y": 1}], "duration": Infinity}',
    '{"shapes": [{"kind": "note", "x": 1, "y": 1, "text": "t"}], "effects": [{"kind": "pulse", "amount": NaN}]}',
])
def test_shapes_non_finite_numbers_are_a_422(rig, raw):
    client, commands = rig
    assert post_raw(client, "/shapes", raw).status_code == 422
    assert drain(commands) == []


def test_shapes_points_outside_every_monitor_are_clamped_with_adjusted(rig):
    client, commands = rig
    body = {"shapes": [
        {"kind": "marker", "x": 5000, "y": -40},
        {"kind": "marker", "x": 10, "y": 10},
        {"kind": "highlight", "x": 3000, "y": 100, "w": 50, "h": 50},
        {"kind": "note", "x": -999, "y": 5000, "text": "off"},
    ]}
    response = client.post("/shapes", json=body)
    assert response.status_code == 200
    adjusted = response.json()["adjusted"]
    assert [a["index"] for a in adjusted] == [0, 2, 3]
    assert adjusted[0]["requested"] == {"x": 5000, "y": -40}
    assert adjusted[1]["requested"] == {"x": 3000, "y": 100, "w": 50, "h": 50}
    (sent,) = drain(commands)
    for shape, entry in zip((sent["shapes"][0], sent["shapes"][2], sent["shapes"][3]), adjusted):
        for key, value in entry["placed"].items():
            assert shape[key] == value
    for shape in sent["shapes"]:
        assert 0 <= shape["x"] <= 1920 and 0 <= shape["y"] <= 1080
    assert sent["shapes"][1] == {"kind": "marker", "x": 10, "y": 10, "label": "", "color": "#10B981"}


def test_shapes_a_payload_cannot_claim_another_owner(rig):
    client, commands = rig
    client.post("/shapes", json={"shapes": PICTURE, "owner": "middleman"})
    assert drain(commands)[0]["owner"] == "outside"


def _load_client_module():
    path = Path(__file__).resolve().parent.parent / "clients" / "python_client.py"
    spec = importlib.util.spec_from_file_location("shadow_cursor_python_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_one_picture_queues_the_same_command_by_route_mcp_tool_and_client(rig, monkeypatch):
    client, commands = rig
    kwargs = {"clear_existing": False, "duration": 12.5, "effects": ["fade", "pulse"]}

    client.post("/shapes", json={"shapes": PICTURE, **kwargs})
    via_route = drain(commands)

    def fake_bridge(endpoint, method="GET", payload=None):
        return client.post("/" + endpoint.lstrip("/"), json=payload).json()

    monkeypatch.setattr(mcp_server, "bridge_request", fake_bridge)
    content = mcp_server.handle_tool_call("draw_shapes", {"shapes": PICTURE, **kwargs})
    assert '"shapes_placed"' in content[0]["text"]
    via_mcp = drain(commands)

    sdk = _load_client_module()

    class _Reply:
        def __init__(self, response):
            self._response = response

        def raise_for_status(self):
            assert self._response.status_code == 200

        def json(self):
            return self._response.json()

    def fake_post(url, json=None, headers=None, timeout=None):
        assert url.endswith("/shapes")
        return _Reply(client.post("/shapes", json=json))

    monkeypatch.setattr(sdk.requests, "post", fake_post)
    assert sdk.ShadowCursor().shapes(PICTURE, **kwargs)["action"] == "shapes_placed"
    via_client = drain(commands)

    assert len(via_route) == len(via_mcp) == len(via_client) == 1
    assert via_route == via_mcp == via_client
    assert via_route[0]["owner"] == "outside"


def test_a_flood_of_shapes_ends_on_the_latest_state(rig):
    client, commands = rig
    for index in range(50):
        body = {"shapes": [{"kind": "marker", "x": index, "y": 1, "label": f"flood{index}"}]}
        assert client.post("/shapes", json=body).status_code == 200
    batch = drain(commands)
    assert len(batch) == 50
    coalesced = coalesce_commands(batch)
    assert len(coalesced) == 1
    assert coalesced[0]["shapes"][0]["label"] == "flood49"


# ---- strokes: line, arrow, path (#068 P1) -------------------------------------------------------------

STROKES = [
    {"kind": "line", "from": [10, 20], "to": [300, 400]},
    {"kind": "arrow", "from": [30, 40], "to": [500, 600], "width": "thick", "label": "go", "color": "#F59E0B"},
    {"kind": "line", "from": [1, 1], "to": [9, 9], "heads": "both", "width": "thin"},
    {"kind": "path", "points": [[0, 0], [100, 50], [200, 0]], "closed": True, "smooth": True, "label": "loop"},
]


def test_shapes_each_stroke_kind_is_queued_with_the_defaults(rig):
    client, commands = rig
    response = client.post("/shapes", json={"shapes": STROKES})
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "action": "shapes_placed", "count": 4, "adjusted": []}
    (sent,) = drain(commands)
    assert sent["owner"] == "outside" and sent["action"] == "shapes"
    line, arrow, both, path = sent["shapes"]
    assert line == {"kind": "line", "from": [10, 20], "to": [300, 400], "width": "normal", "label": ""}
    assert arrow == {"kind": "arrow", "from": [30, 40], "to": [500, 600], "width": "thick", "label": "go", "color": "#F59E0B"}
    assert both["heads"] == "both" and both["width"] == "thin"
    assert path == {"kind": "path", "points": [[0, 0], [100, 50], [200, 0]], "closed": True, "smooth": True,
                    "width": "normal", "label": "loop"}
    assert not has_none(sent)


def test_shapes_queued_strokes_become_one_put_strokes(rig):
    from src.overlay.drawing.commands import to_store_ops
    from src.overlay.drawing.model import PutStrokes
    client, commands = rig
    client.post("/shapes", json={"shapes": STROKES})
    (sent,) = drain(commands)
    strokes = [op for op in to_store_ops(sent) if isinstance(op, PutStrokes)]
    assert len(strokes) == 1 and len(strokes[0].items) == 4
    assert [item[1].get("heads") for item in strokes[0].items[:3]] == ["none", "end", "both"]


def test_shapes_every_stroke_point_is_clamped_and_reported_in_adjusted(rig):
    client, commands = rig
    body = {"shapes": [
        {"kind": "marker", "x": 5, "y": 5},
        {"kind": "arrow", "from": [-500, 10], "to": [100, 9000]},
        {"kind": "line", "from": [10, 10], "to": [20, 20]},
        {"kind": "path", "points": [[10, 10], [5000, 20], [30, -40]]},
    ]}
    response = client.post("/shapes", json=body)
    assert response.status_code == 200
    adjusted = response.json()["adjusted"]
    assert [a["index"] for a in adjusted] == [1, 3]
    assert adjusted[0]["requested"] == {"from": [-500, 10], "to": [100, 9000]}
    assert adjusted[0]["placed"] == {"from": [0, 10], "to": [100, 1079]}
    assert adjusted[1]["requested"] == {"points": [[10, 10], [5000, 20], [30, -40]]}
    assert adjusted[1]["placed"] == {"points": [[10, 10], [1919, 20], [30, 0]]}
    (sent,) = drain(commands)
    assert sent["shapes"][1]["from"] == [0, 10] and sent["shapes"][1]["to"] == [100, 1079]
    assert sent["shapes"][2]["from"] == [10, 10]
    assert sent["shapes"][3]["points"] == [[10, 10], [1919, 20], [30, 0]]


def test_shapes_a_path_of_64_points_is_accepted_and_65_is_a_422(rig):
    client, commands = rig
    cap = VISUAL_CONFIG.max_points_per_path

    def path(n):
        return {"kind": "path", "points": [[i, i] for i in range(n)]}

    assert client.post("/shapes", json={"shapes": [path(cap)]}).status_code == 200
    assert len(drain(commands)[0]["shapes"][0]["points"]) == cap
    response = client.post("/shapes", json={"shapes": [path(cap + 1)]})
    assert response.status_code == 422 and ("body", "shapes", 0, "path", "points") in error_locations(response)
    assert client.post("/shapes", json={"shapes": [path(1)]}).status_code == 422
    assert drain(commands) == []


@pytest.mark.parametrize("bad_item", [
    {"kind": "line", "from": [5, 5], "to": [5, 5]},
    {"kind": "arrow", "from": [5, 5], "to": [5, 5]},
    {"kind": "path", "points": [[5, 5], [5, 5], [5, 5]]},
])
def test_shapes_a_stroke_that_can_never_be_drawn_is_a_422_saying_distinct(rig, bad_item):
    client, commands = rig
    response = client.post("/shapes", json={"shapes": [bad_item]})
    assert response.status_code == 422 and "distinct" in response.text
    assert drain(commands) == []


def test_shapes_a_path_ending_where_it_started_is_accepted(rig):
    client, commands = rig
    for points in ([[1, 1], [9, 9], [1, 1]], [[1, 1], [9, 1], [9, 9], [1, 1]]):
        assert client.post("/shapes", json={"shapes": [{"kind": "path", "points": points}]}).status_code == 200
    assert len(drain(commands)) == 2


@pytest.mark.parametrize("bad_item", [
    {"kind": "line", "from": [1, 2], "to": [3, 4], "heads": "sideways"},
    {"kind": "arrow", "from": [1, 2], "to": [3, 4], "width": "huge"},
    {"kind": "path", "points": [[1, 2], [3, 4]], "width": "huge"},
    {"kind": "line", "from": [1, 2]},
    {"kind": "line", "to": [1, 2]},
    {"kind": "line", "from": [1], "to": [3, 4]},
    {"kind": "line", "from": [1, 2, 3], "to": [3, 4]},
    {"kind": "line", "from": ["a", 2], "to": [3, 4]},
    {"kind": "line", "from": [2 ** 31, 2], "to": [3, 4]},
    {"kind": "path", "points": "abc"},
    {"kind": "path", "points": [[1, 2], [3]]},
    {"kind": "path"},
])
def test_shapes_a_bad_stroke_is_a_422_naming_its_index(rig, bad_item):
    client, commands = rig
    good = {"kind": "marker", "x": 1, "y": 1}
    response = client.post("/shapes", json={"shapes": [good, bad_item]})
    assert response.status_code == 422
    assert all(loc[:3] == ("body", "shapes", 1) for loc in error_locations(response))
    assert drain(commands) == []


def test_shapes_stroke_non_finite_numbers_are_a_422(rig):
    client, commands = rig
    raw = '{"shapes": [{"kind": "line", "from": [NaN, 1], "to": [2, 2]}]}'
    assert post_raw(client, "/shapes", raw).status_code == 422
    assert drain(commands) == []


# -- ellipse, mark and spotlight (#068 P2) -----------------------------------------------------

NEW_KINDS = [
    {"kind": "ellipse", "x": 500, "y": 300, "rx": 80},
    {"kind": "ellipse", "x": 500, "y": 300, "rx": 80, "ry": 40, "width": "thick", "label": "here", "color": "#F59E0B"},
    {"kind": "mark", "x": 100, "y": 200, "w": 300, "h": 24},
    {"kind": "mark", "x": 100, "y": 200, "w": 300, "h": 24, "style": "strike", "width": "thin", "label": "no"},
    {"kind": "spotlight", "x": 700, "y": 500, "r": 120},
    {"kind": "spotlight", "x": 100, "y": 200, "w": 300, "h": 80},
]


def test_shapes_each_new_kind_is_queued_with_the_defaults(rig):
    client, commands = rig
    response = client.post("/shapes", json={"shapes": NEW_KINDS})
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "action": "shapes_placed", "count": 6, "adjusted": []}
    (sent,) = drain(commands)
    assert sent["owner"] == "outside" and sent["action"] == "shapes"
    circle, oval, underline, strike, round_spot, box_spot = sent["shapes"]
    assert circle == {"kind": "ellipse", "x": 500, "y": 300, "rx": 80, "width": "normal", "label": ""}
    assert oval == {"kind": "ellipse", "x": 500, "y": 300, "rx": 80, "ry": 40, "width": "thick", "label": "here", "color": "#F59E0B"}
    assert underline == {"kind": "mark", "x": 100, "y": 200, "w": 300, "h": 24, "style": "underline", "width": "normal", "label": ""}
    assert strike["style"] == "strike" and strike["width"] == "thin" and strike["label"] == "no"
    assert round_spot == {"kind": "spotlight", "x": 700, "y": 500, "r": 120}
    assert box_spot == {"kind": "spotlight", "x": 100, "y": 200, "w": 300, "h": 80}
    assert not has_none(sent)


def test_shapes_the_new_kinds_become_store_operations(rig):
    from src.overlay.drawing.commands import to_store_ops
    from src.overlay.drawing.model import PutSpotlights, PutStrokes
    client, commands = rig
    client.post("/shapes", json={"shapes": NEW_KINDS})
    (sent,) = drain(commands)
    ops = to_store_ops(sent)
    (strokes,) = [op for op in ops if isinstance(op, PutStrokes)]
    (spots,) = [op for op in ops if isinstance(op, PutSpotlights)]
    assert [item[0] for item in strokes.items] == ["ellipse", "ellipse", "mark", "mark"]
    assert [g for g, _ in spots.items][0] == {"cx": 700.0, "cy": 500.0, "r": 120.0}
    assert [g for g, _ in spots.items][1]["cx"] == 250.0 and spots.items[1][0]["cy"] == 240.0


def test_shapes_new_kind_positions_are_clamped_and_reported_in_adjusted(rig):
    client, commands = rig
    body = {"shapes": [
        {"kind": "ellipse", "x": 5000, "y": -40, "rx": 30},
        {"kind": "ellipse", "x": 10, "y": 10, "rx": 30},
        {"kind": "mark", "x": 3000, "y": 100, "w": 50, "h": 20},
        {"kind": "spotlight", "x": -999, "y": 5000, "r": 50},
        {"kind": "spotlight", "x": 3000, "y": 100, "w": 50, "h": 50},
        {"kind": "spotlight", "x": 10, "y": 10, "r": 50},
    ]}
    response = client.post("/shapes", json=body)
    assert response.status_code == 200
    adjusted = response.json()["adjusted"]
    assert [a["index"] for a in adjusted] == [0, 2, 3, 4]
    assert adjusted[0]["requested"] == {"x": 5000, "y": -40}
    assert adjusted[1]["requested"] == {"x": 3000, "y": 100, "w": 50, "h": 20}
    assert set(adjusted[1]["placed"]) == {"x", "y", "w", "h"}
    assert adjusted[2]["requested"] == {"x": -999, "y": 5000}
    assert set(adjusted[3]["requested"]) == {"x", "y", "w", "h"}
    (sent,) = drain(commands)
    for index, entry in zip((0, 2, 3, 4), adjusted):
        for key, value in entry["placed"].items():
            assert sent["shapes"][index][key] == value
    assert sent["shapes"][3]["r"] == 50 and sent["shapes"][1] == {
        "kind": "ellipse", "x": 10, "y": 10, "rx": 30, "width": "normal", "label": ""}


@pytest.mark.parametrize("bad_item", [
    {"kind": "spotlight", "x": 1, "y": 2},
    {"kind": "spotlight", "x": 1, "y": 2, "w": 10},
    {"kind": "spotlight", "x": 1, "y": 2, "h": 10},
    {"kind": "spotlight", "x": 1, "y": 2, "r": 0},
    {"kind": "spotlight", "x": 1, "y": 2, "r": 15},
    {"kind": "spotlight", "x": 1, "y": 2, "r": 4001},
    {"kind": "spotlight", "x": 1, "y": 2, "w": 0, "h": 5},
    {"kind": "ellipse", "x": 1, "y": 2},
    {"kind": "ellipse", "x": 1, "y": 2, "rx": 0},
    {"kind": "ellipse", "x": 1, "y": 2, "rx": -5},
    {"kind": "ellipse", "x": 1, "y": 2, "rx": 4001},
    {"kind": "ellipse", "x": 1, "y": 2, "rx": 10, "ry": 0},
    {"kind": "ellipse", "x": 1, "y": 2, "rx": 10, "ry": 4001},
    {"kind": "ellipse", "x": 1, "y": 2, "rx": 10, "width": "huge"},
    {"kind": "mark", "x": 1, "y": 2, "w": 10, "h": 5, "style": "wavy"},
    {"kind": "mark", "x": 1, "y": 2, "w": 0, "h": 5},
    {"kind": "mark", "x": 1, "y": 2, "w": 10},
    {"kind": "mark", "x": 1, "y": 2, "w": 10, "h": 5, "width": "huge"},
])
def test_shapes_a_bad_new_kind_is_a_422_naming_its_index(rig, bad_item):
    client, commands = rig
    good = {"kind": "marker", "x": 1, "y": 1}
    response = client.post("/shapes", json={"shapes": [good, bad_item]})
    assert response.status_code == 422
    assert all(loc[:3] == ("body", "shapes", 1) for loc in error_locations(response))
    assert drain(commands) == []


def test_shapes_a_spotlight_without_radius_or_box_says_so(rig):
    client, commands = rig
    response = client.post("/shapes", json={"shapes": [{"kind": "spotlight", "x": 1, "y": 2}]})
    assert response.status_code == 422 and "'r', or both 'w' and 'h'" in response.text
    assert drain(commands) == []


def test_shapes_new_kind_non_finite_numbers_are_a_422(rig):
    client, commands = rig
    for raw in ('{"shapes": [{"kind": "ellipse", "x": 1, "y": 2, "rx": NaN}]}',
                '{"shapes": [{"kind": "spotlight", "x": 1, "y": 2, "r": Infinity}]}'):
        assert post_raw(client, "/shapes", raw).status_code == 422
    assert drain(commands) == []


def test_cursor_refuses_bool_and_string_ints_allows_whole_float(rig):
    client, commands = rig
    for bad in (
        {"x": True, "y": 10},
        {"x": 10, "y": False},
        {"x": "5", "y": 10},
        {"x": "5.0", "y": 10},
        {"x": 10, "y": 20, "screen": "0"},
    ):
        assert client.post("/cursor", json=bad).status_code == 422
    assert drain(commands) == []
    assert client.post("/cursor", json={"x": 10.0, "y": 20.0, "screen": 0.0}).status_code == 200


def test_cursors_refuses_bool_and_string_ints_allows_whole_float(rig):
    client, commands = rig
    for bad in (
        {"markers": [{"x": True, "y": 10}]},
        {"markers": [{"x": 10, "y": "5"}]},
        {"markers": [{"x": 10, "y": "5.0"}]},
    ):
        assert client.post("/cursors", json=bad).status_code == 422
    assert drain(commands) == []
    assert client.post("/cursors", json={"markers": [{"x": 10.0, "y": 20.0}]}).status_code == 200


def test_highlight_refuses_bool_and_string_ints_allows_whole_float(rig):
    client, commands = rig
    for bad in (
        {"regions": [{"x": 1, "y": 2, "w": True, "h": 10}]},
        {"regions": [{"x": "1", "y": 2, "w": 10, "h": 10}]},
        {"regions": [{"x": "1.0", "y": 2, "w": 10, "h": 10}]},
        {"regions": [{"x": 1, "y": 2, "w": 10, "h": False}]},
    ):
        assert client.post("/highlight", json=bad).status_code == 422
    assert drain(commands) == []
    assert client.post("/highlight", json={"regions": [{"x": 1.0, "y": 2.0, "w": 10.0, "h": 10.0}]}).status_code == 200


def test_shapes_refuses_bool_and_string_ints_allows_whole_float(rig):
    client, commands = rig
    for bad_shape in (
        {"kind": "marker", "x": True, "y": 2},
        {"kind": "note", "x": 1, "y": "2"},
        {"kind": "note", "x": "5.0", "y": 2},
        {"kind": "ellipse", "x": 1, "y": 2, "rx": True},
        {"kind": "spotlight", "x": 1, "y": 2, "r": "20"},
        {"kind": "spotlight", "x": 1, "y": 2, "r": "20.0"},
        {"kind": "mark", "x": 1, "y": 2, "w": "10", "h": 10},
        {"kind": "line", "from": ["5.0", 2], "to": [10, 20]},
        {"kind": "path", "points": [[1, 2], [10, "20.0"]]},
    ):
        assert client.post("/shapes", json={"shapes": [bad_shape]}).status_code == 422
    assert drain(commands) == []
    assert client.post("/shapes", json={"shapes": [{"kind": "spotlight", "x": 1.0, "y": 2.0, "r": 20.0}]}).status_code == 200


def test_screenshot_refuses_bool_and_string_ints_allows_whole_float(rig, monkeypatch):
    client, _ = rig
    calls = []
    monkeypatch.setattr(bridge_module, "capture_screen", lambda **kw: calls.append(kw) or {"ok": True})
    for bad in ({"screen": True}, {"screen": "0"}, {"screen": "0.0"}):
        assert client.post("/screenshot", json=bad).status_code == 422
    assert calls == []
    assert client.post("/screenshot", json={"screen": 0.0}).status_code == 200
    assert calls == [{"monitor_idx": 0, "scale": 1.0}]


def test_status_and_app_report_package_version(monkeypatch):
    import src
    monkeypatch.setattr(src, "__version__", "9.9.9")
    token = "test-bridge-token"
    app = create_bridge_app(queue.Queue(), monitor_source=lambda: MONITORS, bridge_token=token)
    assert app.version == "9.9.9"
    response = TestClient(app, headers={"X-Shadow-Token": token}).get("/status")
    assert response.status_code == 200
    assert response.json()["version"] == "9.9.9"
