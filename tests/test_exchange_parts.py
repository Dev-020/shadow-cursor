"""Tests for src/exchange_parts.py (#114 P4 Step S1)."""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from src.conversation import Exchange, Part
from src.exchange_parts import (
    SURFACE_LABELS,
    CameraMark,
    ExchangeHeader,
    format_duration,
    format_exchange_time,
    format_part_header,
    format_running_status,
    format_surface_chip,
    make_part_meta_label,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.mark.medium
def test_exchange_header_set_exchange(app):
    """ExchangeHeader.set_exchange shows the chip 'Capsule · claude', the time, the title; the camera mark only with has_screenshot."""
    header = ExchangeHeader()
    try:
        ex_with_shot = Exchange(
            exchange_id="ex-1",
            surface="capsule",
            engine="claude",
            prompt="Hello from user",
            submitted_at=1730000000.0,
            has_screenshot=True,
        )
        header.set_exchange(ex_with_shot)
        assert header.surface_chip.text() == "Capsule · claude"
        assert header.time_label.text() == format_exchange_time(1730000000.0)
        assert header.prompt_label.text() == "Hello from user"
        assert not header.camera_mark.isHidden()
        assert header.camera_mark.text() == "📷"

        ex_no_shot = Exchange(
            exchange_id="ex-2",
            surface="capsule",
            engine="claude",
            prompt="Second prompt",
            submitted_at=1730000100.0,
            has_screenshot=False,
        )
        header.set_exchange(ex_no_shot)
        assert header.surface_chip.text() == "Capsule · claude"
        assert header.time_label.text() == format_exchange_time(1730000100.0)
        assert header.prompt_label.text() == "Second prompt"
        assert header.camera_mark.isHidden()
    finally:
        header.close()


@pytest.mark.medium
def test_exchange_header_selectable_title(app):
    """selectable_title=False leaves the title without TextSelectableByMouse; the default keeps it."""
    h_default = ExchangeHeader()
    h_non_selectable = ExchangeHeader(selectable_title=False)
    try:
        flags_default = h_default.prompt_label.textInteractionFlags()
        flags_non_selectable = h_non_selectable.prompt_label.textInteractionFlags()

        assert bool(flags_default & Qt.TextInteractionFlag.TextSelectableByMouse) is True
        assert bool(flags_non_selectable & Qt.TextInteractionFlag.TextSelectableByMouse) is False
    finally:
        h_default.close()
        h_non_selectable.close()


def test_exchange_parts_no_hud_or_prompt_bar_imports():
    """src/exchange_parts.py imports neither src.hud nor src.prompt_bar (a check over the file's text)."""
    module_path = os.path.join(os.path.dirname(__file__), "..", "src", "exchange_parts.py")
    with open(module_path, "r", encoding="utf-8") as f:
        content = f.read()

    assert "src.hud" not in content
    assert "src.prompt_bar" not in content
    assert "from src import hud" not in content
    assert "from src import prompt_bar" not in content
    assert "import src.hud" not in content
    assert "import src.prompt_bar" not in content


def test_hud_reexports_match_exchange_parts():
    """from src.hud import format_duration, format_part_header, format_running_status, format_exchange_time, format_surface_chip, CameraMark still works and gives the same objects."""
    import src.hud as hud
    import src.exchange_parts as ep

    assert hud.format_duration is ep.format_duration
    assert hud.format_part_header is ep.format_part_header
    assert hud.format_running_status is ep.format_running_status
    assert hud.format_exchange_time is ep.format_exchange_time
    assert hud.format_surface_chip is ep.format_surface_chip
    assert hud.CameraMark is ep.CameraMark
    assert hud.ExchangeHeader is ep.ExchangeHeader
    assert hud.make_part_meta_label is ep.make_part_meta_label
    assert hud.SURFACE_LABELS is ep.SURFACE_LABELS


@pytest.mark.medium
def test_make_part_meta_label(app):
    """make_part_meta_label returns an ExchangePartHeader QLabel without text."""
    lbl = make_part_meta_label()
    try:
        assert lbl.objectName() == "ExchangePartHeader"
        assert lbl.text() == ""
        assert bool(lbl.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse) is True
    finally:
        lbl.close()
