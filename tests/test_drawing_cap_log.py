"""The per-command cap is compared and logged clamped to zero (#143 R2 S3)."""

import logging

import pytest

from src.overlay.drawing.model import DrawingLimits, DrawingStore, Owner, PutSpotlights, PutStrokes

LOGGER = "src.overlay.drawing.model"


def _store(limit: int) -> DrawingStore:
    return DrawingStore(
        geometry=(0, 0, 1920, 1080),
        clock=lambda: 100.0,
        limits=DrawingLimits(max_items_per_command=limit),
    )


@pytest.mark.parametrize("command", [PutStrokes, PutSpotlights])
def test_an_empty_command_under_a_negative_limit_logs_no_cap_hit(command, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _store(-1).apply(command(Owner.OUTSIDE, ()))

    assert [r.getMessage() for r in caplog.records] == []


def test_a_cut_command_under_a_negative_limit_logs_zero_kept(caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _store(-1).apply(PutSpotlights(Owner.OUTSIDE, (({"cx": 10, "cy": 10, "r": 5}, {}),)))

    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert messages[0].endswith("1 items, the first 0 kept")
