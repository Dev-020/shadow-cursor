"""#136 step E: the values moved onto the tokens are still the ones the app used before, written out."""
import pytest

from src import tag_grammar
from src.bridge import CursorPayload, MarkerItem, MarkerShape
from src.config import DashboardConfig, VisualConfig


@pytest.mark.parametrize("word, expected", [
    ("red", "#EF4444"), ("orange", "#F97316"), ("yellow", "#EAB308"), ("green", "#22C55E"),
    ("blue", "#3B82F6"), ("purple", "#A855F7"), ("pink", "#EC4899"), ("white", "#FFFFFF"),
    ("black", "#000000"), ("gray", "#6B7280"), ("grey", "#6B7280"),
])
def test_each_colour_word_keeps_its_value(word, expected):
    assert tag_grammar.NAMED_COLORS[word] == expected


@pytest.mark.parametrize("name, expected", [
    ("primary_color", "#1E293B"),
    ("primary_border", "#F8FAFC"),
    ("accent_color", "#94A3B8"),
    ("bubble_bg", "#1E293B"),
    ("bubble_text", "#F8FAFC"),
    ("bubble_border", "#475569"),
    ("highlight_color", "#38BDF8"),
    ("pill_attention_color", "#E8C170"),
    ("pill_urgent_color", "#DC7F74"),
    ("text_note_color", "#F8FAFC"),
])
def test_each_visual_config_colour_keeps_its_value(name, expected):
    assert getattr(VisualConfig(), name) == expected


def test_the_bridge_default_colours_keep_their_values():
    assert CursorPayload(x=0, y=0).color == "#3B82F6"
    assert MarkerItem(x=0, y=0).color == "#10B981"
    assert MarkerShape(kind="marker", x=0, y=0).color == "#10B981"


def test_the_unread_dashboard_colours_are_gone():
    for name in ("scrim_color", "card_border_color", "card_surface_color"):
        assert not hasattr(DashboardConfig(), name)
