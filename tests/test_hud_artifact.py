"""
Unit and widget tests for middle-man artifact rows in the HUD reading panel
(`src/hud.py`, #063 MM11 step 3).

Fast tests using temporary in-memory thread and widgets: no CLI, no subprocesses,
no sleeps, no real app data or profiles.
Run: python -m pytest -q tests/test_hud_artifact.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QWidget

from src.config import HUD_CONFIG
from src.conversation import Exchange, Part, Thread
from src.hud import ArtifactRow, ExchangeView, HudWindow, ReadingPanel, ThumbnailLoader

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _make_artifact_part(
    artifact_id: str = "art-1",
    version: int = 1,
    title: str = "Investigation Plan",
    first_line: str = "# Investigation Plan for issue #42",
    path: str = "",
) -> Part:
    data = {
        "artifact": {
            "artifact_id": artifact_id,
            "version": version,
            "title": title,
            "first_line": first_line,
            "path": path,
        }
    }
    return Part(
        kind="artifact",
        agent="middleman",
        text=title,
        data=data,
    )


def test_artifact_row_widgets_and_labels(app, tmp_path):
    doc_path = tmp_path / "plan.md"
    doc_path.write_text("# Investigation Plan for issue #42\nDetails here.", encoding="utf-8")

    part = _make_artifact_part(path=str(doc_path))
    row = ArtifactRow("ex-1", part)

    assert row.title_label.text() == "Investigation Plan"
    assert row.doc_label.text() == "Document · v1"
    assert row.snippet_label.text() == "# Investigation Plan for issue #42"
    assert not row.snippet_label.isHidden()

    # Buttons visible when file exists
    assert not row.buttons_container.isHidden()
    assert row.file_missing_label.isHidden()
    assert row.open_button.text() == "Open"
    assert row.save_as_button.text() == "Save as"

    # Focus policy NoFocus
    assert row.open_button.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert row.save_as_button.focusPolicy() == Qt.FocusPolicy.NoFocus


def test_artifact_row_file_missing(app, tmp_path):
    # Non-existent file
    missing_path = tmp_path / "nonexistent.md"
    part = _make_artifact_part(path=str(missing_path))
    row = ArtifactRow("ex-1", part)

    assert row.buttons_container.isHidden()
    assert not row.file_missing_label.isHidden()
    assert row.file_missing_label.text() == "File missing"

    # Dynamic update when file is created/deleted
    real_file = tmp_path / "temp.md"
    real_file.write_text("Hello", encoding="utf-8")
    part_live = _make_artifact_part(path=str(real_file))
    row_live = ArtifactRow("ex-1", part_live)
    assert not row_live.buttons_container.isHidden()
    assert row_live.file_missing_label.isHidden()

    real_file.unlink()
    row_live.update_part(part_live)
    assert row_live.buttons_container.isHidden()
    assert not row_live.file_missing_label.isHidden()


def test_artifact_row_snippet_handling(app, tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    # Multi-line snippet trimmed to first line
    part_multi = _make_artifact_part(first_line="Line 1\nLine 2\nLine 3", path=str(doc))
    row_multi = ArtifactRow("ex-1", part_multi)
    assert row_multi.snippet_label.text() == "Line 1"
    assert not row_multi.snippet_label.isHidden()

    # Empty snippet hidden
    part_empty = _make_artifact_part(first_line="", path=str(doc))
    row_empty = ArtifactRow("ex-1", part_empty)
    assert row_empty.snippet_label.isHidden()


def test_artifact_row_focus_protection(app, tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    class MockWindow(QWidget):
        def __init__(self):
            super().__init__()
            self.control_pressed_count = 0

        def _on_control_button_pressed(self):
            self.control_pressed_count += 1

    win = MockWindow()
    part = _make_artifact_part(path=str(doc))
    row = ArtifactRow("ex-1", part, parent=win)

    row.open_button.pressed.emit()
    assert win.control_pressed_count == 1

    row.save_as_button.pressed.emit()
    assert win.control_pressed_count == 2


def test_artifact_row_emits_clicked_signals(app, tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    part = _make_artifact_part(artifact_id="art-xyz", version=3, title="My Spec", path=str(doc))
    row = ArtifactRow("ex-42", part)

    open_emits = []
    save_as_emits = []
    row.open_clicked.connect(lambda eid, aid, ver: open_emits.append((eid, aid, ver)))
    row.save_as_clicked.connect(lambda eid, aid, ver, t: save_as_emits.append((eid, aid, ver, t)))

    row.open_button.click()
    assert open_emits == [("ex-42", "art-xyz", 3)]
    assert save_as_emits == []

    row.save_as_button.click()
    assert save_as_emits == [("ex-42", "art-xyz", 3, "My Spec")]


def test_exchange_view_preserves_artifact_row_on_rebuild(app, tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    part = _make_artifact_part(artifact_id="art-preserve", version=1, path=str(doc))
    exchange = Exchange(
        exchange_id="ex-reb",
        target="middleman",
        prompt="Draft artifact",
        parts=[part],
    )

    view = ExchangeView(exchange, config=HUD_CONFIG)
    assert len(view.artifact_rows) == 1
    initial_row = view.artifact_rows[0]
    assert initial_row.part is part

    # Rebuild when another part is added (streaming reply)
    reply_part = Part(kind="reply", agent="middleman", text="Here is the explanation", partial=False)
    exchange.parts.append(reply_part)

    view.rebuild(exchange)
    assert len(view.artifact_rows) == 1
    # Row widget instance is preserved across rebuild
    assert view.artifact_rows[0] is initial_row


def test_signal_forwarding_from_row_through_view_and_reading_panel(app, tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    thread = Thread("middleman", run_async=False)
    panel = ReadingPanel(thread, config=HUD_CONFIG)

    open_events = []
    save_as_events = []
    panel.artifact_open_requested.connect(lambda eid, aid, ver: open_events.append((eid, aid, ver)))
    panel.artifact_save_as_requested.connect(
        lambda eid, aid, ver, t: save_as_events.append((eid, aid, ver, t))
    )

    part = _make_artifact_part(artifact_id="art-fwd", version=2, title="Forward Test", path=str(doc))
    exchange = Exchange(
        exchange_id="ex-fwd",
        target="middleman",
        prompt="Open artifact",
        parts=[part],
    )
    thread.exchanges.append(exchange)
    thread._by_id[exchange.exchange_id] = exchange

    view = panel._insert_view_at_end(exchange)
    row = view.artifact_rows[0]

    row.open_button.click()
    assert open_events == [("ex-fwd", "art-fwd", 2)]
    assert save_as_events == []

    row.save_as_button.click()
    assert save_as_events == [("ex-fwd", "art-fwd", 2, "Forward Test")]


def test_hud_window_artifact_open_minimizes_and_emits(app):
    class FakePool:
        def is_busy(self):
            return False

    pool = FakePool()
    thread = Thread("middleman", run_async=False)
    hud = HudWindow(pool, thread)
    try:
        opened = []
        hud.artifact_open_requested.connect(lambda e, a, v: opened.append((e, a, v)))

        with patch.object(hud, "minimize_hud") as mock_min:
            hud._handle_artifact_open("ex-op", "art-op", 1)
            mock_min.assert_called_once()
            assert opened == [("ex-op", "art-op", 1)]
    finally:
        hud.close()


def test_hud_window_artifact_save_as_minimizes_and_prompts_file_dialog(app):
    class FakePool:
        def is_busy(self):
            return False

    pool = FakePool()
    thread = Thread("middleman", run_async=False)
    hud = HudWindow(pool, thread)
    try:
        saved = []
        hud.artifact_save_as_requested.connect(lambda e, a, v, p: saved.append((e, a, v, p)))

        # Chosen path case
        with patch.object(hud, "minimize_hud") as mock_min, patch(
            "PyQt6.QtWidgets.QFileDialog.getSaveFileName",
            return_value=("C:/Export/doc-target.md", "Markdown Files (*.md)"),
        ) as mock_dlg:
            hud._handle_artifact_save_as("ex-sv", "art-sv", 2, "Project Roadmap")
            mock_min.assert_called_once()
            assert mock_dlg.called
            # The suggested filename argument should contain "project-roadmap.md"
            args, kwargs = mock_dlg.call_args
            assert args[1] == "Save Document"
            assert "project-roadmap.md" in args[2].lower()
            assert saved == [("ex-sv", "art-sv", 2, "C:/Export/doc-target.md")]

        # Cancelled case
        saved.clear()
        with patch.object(hud, "minimize_hud") as mock_min2, patch(
            "PyQt6.QtWidgets.QFileDialog.getSaveFileName",
            return_value=("", ""),
        ):
            hud._handle_artifact_save_as("ex-sv", "art-sv", 2, "Project Roadmap")
            mock_min2.assert_called_once()
            assert saved == []
    finally:
        hud.close()


def test_figure_row_widgets_labels_and_thumbnail_loading(app, tmp_path):
    """A figure row loads its .thumb.png off the Qt thread and shows thumbnail when ready (#063 MM12)."""
    png_path = tmp_path / "v1.png"
    thumb_path = tmp_path / "v1.thumb.png"

    img = QImage(320, 200, QImage.Format.Format_RGB32)
    img.fill(0x334455)
    img.save(str(png_path), "PNG")
    img.save(str(thumb_path), "PNG")

    part = _make_artifact_part(
        artifact_id="fig-101",
        version=1,
        title="Damped Harmonic Oscillator",
        first_line="Damped Harmonic Oscillator",
        path=str(png_path),
    )
    part.data["artifact"]["kind"] = "figure"

    row = ArtifactRow("ex-fig-1", part)

    # Initial state
    assert row.kind == "figure"
    assert row.doc_label.text() == "Figure · v1"
    assert row.title_label.text() == "Damped Harmonic Oscillator"
    assert row.snippet_label.isHidden()
    assert not row.placeholder_label.isHidden()
    assert row.thumb_label.isHidden()
    assert row.file_missing_label.isHidden()
    assert not row.buttons_container.isHidden()
    assert row.open_button.text() == "Open"
    assert row.save_as_button.text() == "Save as"
    assert row.open_button.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert row.save_as_button.focusPolicy() == Qt.FocusPolicy.NoFocus

    # Wait for the thumbnail loader thread
    if row._loader is not None:
        assert row._loader.wait(2000)
    app.processEvents()

    # Loaded state
    assert row.placeholder_label.isHidden()
    assert not row.thumb_label.isHidden()
    assert row.thumb_label.pixmap() is not None
    assert not row.thumb_label.pixmap().isNull()
    assert row.file_missing_label.isHidden()
    assert not row.buttons_container.isHidden()


def test_figure_row_file_missing_and_recovery(app, tmp_path):
    """A figure row with missing files shows 'File missing' and hides buttons (#063 MM12)."""
    missing_png = tmp_path / "missing_v1.png"

    part = _make_artifact_part(
        artifact_id="fig-missing",
        version=1,
        title="Missing Figure",
        path=str(missing_png),
    )
    part.data["artifact"]["kind"] = "figure"

    row = ArtifactRow("ex-fig-m", part)
    assert row.buttons_container.isHidden()
    assert not row.file_missing_label.isHidden()
    assert row.file_missing_label.text() == "File missing"
    assert row.thumb_label.isHidden()
    assert row.placeholder_label.isHidden()

    # Create file and update
    img = QImage(320, 200, QImage.Format.Format_RGB32)
    img.save(str(missing_png), "PNG")
    row.update_part(part)

    assert not row.buttons_container.isHidden()
    assert row.file_missing_label.isHidden()
    if row._loader is not None:
        assert row._loader.wait(2000)
    app.processEvents()
    assert not row.thumb_label.isHidden()

    # Delete file and update
    missing_png.unlink()
    row.update_part(part)
    assert row.buttons_container.isHidden()
    assert not row.file_missing_label.isHidden()
    assert row.thumb_label.isHidden()


def test_artifact_row_title_elision(app, tmp_path):
    """An artifact row with a long title does not widen its minimum size hint (#074)."""
    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    long_title = "A" * 150
    part_long = _make_artifact_part(title=long_title, path=str(doc))
    row_long = ArtifactRow("ex-long", part_long)

    part_short = _make_artifact_part(title="Short", path=str(doc))
    row_short = ArtifactRow("ex-short", part_short)

    # Minimum size hint width stays compact and bounded
    assert row_long.minimumSizeHint().width() <= 200
    assert row_short.minimumSizeHint().width() <= 200

    # Resize to narrow width elides the title text
    row_long.resize(150, 80)
    app.processEvents()
    text = row_long.title_label.text()
    assert "…" in text or len(text) < len(long_title)
    assert row_long.title_label.toolTip() == long_title


def test_hud_window_figure_save_as_suggests_png_and_filter(app):
    """Save as on a figure row suggests <slug>.png with 'PNG image' filter (#063 MM12)."""
    class FakePool:
        def is_busy(self):
            return False

    pool = FakePool()
    thread = Thread("middleman", run_async=False)
    hud = HudWindow(pool, thread)
    try:
        saved = []
        hud.artifact_save_as_requested.connect(lambda e, a, v, p: saved.append((e, a, v, p)))

        # Add exchange with figure part to thread
        fig_part = _make_artifact_part(
            artifact_id="fig-save-1",
            version=1,
            title="Loss Function Comparison",
            path="C:/Artifacts/run-1/v1.png",
        )
        fig_part.data["artifact"]["kind"] = "figure"
        ex = Exchange(exchange_id="ex-fig-sv", target="middleman", parts=[fig_part])
        thread.exchanges.append(ex)
        thread._by_id[ex.exchange_id] = ex

        with patch.object(hud, "minimize_hud") as mock_min, patch(
            "PyQt6.QtWidgets.QFileDialog.getSaveFileName",
            return_value=("C:/Export/loss-function-comparison.png", "PNG image (*.png)"),
        ) as mock_dlg:
            hud._handle_artifact_save_as("ex-fig-sv", "fig-save-1", 1, "Loss Function Comparison")
            mock_min.assert_called_once()
            assert mock_dlg.called
            args, kwargs = mock_dlg.call_args
            assert args[1] == "Save Figure"
            assert "loss-function-comparison.png" in args[2].lower()
            assert "PNG image" in args[3]
            assert saved == [("ex-fig-sv", "fig-save-1", 1, "C:/Export/loss-function-comparison.png")]
    finally:
        hud.close()


def test_thumbnail_loader_cancel_does_not_emit_failed(app):
    """A canceled ThumbnailLoader emits neither failed nor loaded (#063 MM12-REV-03)."""
    loader = ThumbnailLoader("nonexistent_test_path.png")
    loader.cancel()

    emitted_failed = []
    emitted_loaded = []
    loader.failed.connect(lambda p: emitted_failed.append(p))
    loader.loaded.connect(lambda p, img: emitted_loaded.append(p))

    loader.run()
    assert emitted_failed == []
    assert emitted_loaded == []


@pytest.mark.medium
def test_artifact_row_long_title_and_first_line_minimum_width(app, tmp_path):
    """AC #1 (#074): 120-char title + 200-char first line does not widen minimumSizeHint()."""
    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    long_title = "T" * 120
    long_first_line = "F" * 200
    part_long = _make_artifact_part(title=long_title, first_line=long_first_line, path=str(doc))
    row_long = ArtifactRow("ex-long", part_long)

    part_short = _make_artifact_part(title="Hi", first_line="Ok", path=str(doc))
    row_short = ArtifactRow("ex-short", part_short)

    assert row_long.minimumSizeHint().width() <= row_short.minimumSizeHint().width()

    row_long.resize(180, 90)
    app.processEvents()
    snip_text = row_long.snippet_label.text()
    assert "…" in snip_text or len(snip_text) < len(long_first_line)
    assert row_long.snippet_label.toolTip() == long_first_line


@pytest.mark.medium
@pytest.mark.parametrize("middleman_available", [False, True])
def test_hud_smallest_width_artifact_row_not_cut_off(app, tmp_path, middleman_available):
    """AC #2 (#074): On a summoned HUD at smallest width, document/figure ArtifactRows and reply parts stay within the panel."""
    class FakePool:
        def is_busy(self):
            return False

    class FakeTurns:
        pass

    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")
    fig = tmp_path / "fig.png"
    fig.write_bytes(b"")

    pool = FakePool()
    thread = Thread("middleman" if middleman_available else "frontline", run_async=False)
    hud = HudWindow(pool, thread, turns=FakeTurns() if middleman_available else None)
    try:
        min_w = hud._effective_min_width()
        hud.resize(min_w, 500)
        hud.summon(previous_hwnd=0)
        app.processEvents()

        assert hud.reading_panel.isVisible()
        vp_w = hud.reading_panel.viewport().width()
        assert vp_w >= 350
        assert hud.target_chip.isVisible() is middleman_available

        reply_part = Part(kind="reply", text="Here is the artifact summary. " + ("word " * 30))
        doc_part = _make_artifact_part(
            title="A" * 120,
            first_line="B" * 200,
            path=str(doc),
        )
        fig_part = _make_artifact_part(
            artifact_id="fig-min-1",
            title="F" * 120,
            path=str(fig),
        )
        fig_part.data["artifact"]["kind"] = "figure"
        ex = Exchange(
            exchange_id="ex-art-min",
            target="middleman" if middleman_available else "frontline",
            prompt="Show artifact",
            parts=[reply_part, doc_part, fig_part],
        )
        thread.exchanges.append(ex)
        thread._by_id[ex.exchange_id] = ex
        view = hud.reading_panel._insert_view_at_end(ex)
        app.processEvents()

        assert view.width() <= vp_w
        assert view.part_views[0].width() <= vp_w
        assert len(view.artifact_rows) == 2
        for row in view.artifact_rows:
            assert row.width() <= vp_w
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_smallest_width_artifact_title_visible(app, tmp_path):
    """Review N1 (#074): ArtifactRow.title_label gets the row's spare width and is visible on a summoned HUD."""
    class FakePool:
        def is_busy(self):
            return False

    doc = tmp_path / "doc.md"
    doc.write_text("ok", encoding="utf-8")

    hud = HudWindow(FakePool(), Thread("frontline", run_async=False))
    try:
        hud.resize(hud._effective_min_width(), 500)
        hud.summon(previous_hwnd=0)
        app.processEvents()

        part = _make_artifact_part(title="Quarterly Analysis Report", first_line="First line", path=str(doc))
        ex = Exchange(
            exchange_id="ex-art-title",
            target="frontline",
            prompt="Show artifact",
            parts=[part],
        )
        hud.thread.exchanges.append(ex)
        hud.thread._by_id[ex.exchange_id] = ex
        view = hud.reading_panel._insert_view_at_end(ex)
        app.processEvents()

        row = view.artifact_rows[0]
        assert row.title_label.width() > 0
        assert row.title_label.text() != ""
    finally:
        hud.close()


def test_artifact_row_uses_purple_tint_soft_and_neutral_border(app):
    """#136: ArtifactRow fill uses color.surface.tint-soft and keeps color.line.default border."""
    import src.theme as theme

    part = _make_artifact_part(title="Report", first_line="Summary")
    row = ArtifactRow("ex-tint", part)
    try:
        css = row.styleSheet()
        assert hasattr(theme, "COLOR_SURFACE_TINT_SOFT")
        assert theme.COLOR_SURFACE_TINT_SOFT == "rgba(30, 27, 46, 0.55)"
        assert f"background: {theme.COLOR_SURFACE_TINT_SOFT};" in css
        assert f"solid {theme.COLOR_LINE_DEFAULT};" in css
    finally:
        row.close()


