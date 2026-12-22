"""
Tests for the HUD reading panel and `HudWindow` (`src/hud.py`, #062 phase H2).

Covers:
- rendering a thread's exchanges, prompt metadata (surface chip, engine, camera mark, HH:MM time),
  and part labels (`part_label` + duration), error styling, and tags-only `note` lines;
- in-place view updates on `exchange_updated`;
- scroll anchoring on `older_loaded`, top-of-scroll triggering `load_older()`, and `load_latest()`
  running on first `showEvent` rather than at construction;
- view removal on `trimmed`;
- the 1 s status timer ticking running exchanges and stopping when nothing is running;
- selectable text in prompts and `MathTextView` part bodies (with LaTeX-preserving copy);
- cost measurement for rendering a 30-exchange page of plain text;
- `HudWindow` send, Esc, passive hover/mouse-move, `exclude_from_screen_capture`, `"hud"` layer on
  `WindowStack`, `summon` monitor placement via `hud_rect`, `previous_window_on_activate`,
  end-to-end HUD vs. capsule answer routing (with no `ResponseCard` on HUD turns), and Alt+F1
  hand-off anchored under the HUD.
"""

from __future__ import annotations

import logging
import queue
import sys
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QObject, QPointF, QRect, Qt, pyqtSignal
from PyQt6.QtGui import QEnterEvent, QKeyEvent, QMouseEvent, QShowEvent, QTextCursor
from PyQt6.QtWidgets import QApplication

import src.hud as hud_module
import src.prompt_bar as prompt_bar_module
from src import conversation_store
from src.cli_session import EnginePool, TurnContext
from src.config import ENGINE_CONFIG, HISTORY_CONFIG, HUD_CONFIG, NOCTURNE_PALETTE
from src.conversation import Conversations, Exchange, Part, Thread
from src.hud import (
    WA_INACTIVE,
    WM_ACTIVATE,
    ExchangeView,
    HudCloseButton,
    HudWindow,
    ReadingPanel,
    previous_window_on_activate,
)
from src.overlay_geometry import hud_rect
from src.pointing import ScreenCapture
from src.prompt_bar import PromptBarWindow
from src.transcript import TranscriptRecorder
from src.zorder import WindowStack

LOGGER = logging.getLogger(__name__)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _ctx(
    exchange_id: str,
    prompt: str,
    *,
    surface: str = "capsule",
    with_capture: bool = False,
    submitted_at: float = 1700000000.0,
) -> SimpleNamespace:
    capture = (
        ScreenCapture(
            path="C:/tmp/fake.jpg",
            monitor_left=0,
            monitor_top=0,
            monitor_width=1920,
            monitor_height=1080,
            image_width=1280,
            image_height=720,
        )
        if with_capture
        else None
    )
    return SimpleNamespace(
        exchange_id=exchange_id,
        prompt=prompt,
        surface=surface,
        capture=capture,
        submitted_at=submitted_at,
    )


def _store_exchange(
    exchange_id: str,
    seq_base: int,
    prompt_text: str,
    reply_text: str,
    *,
    surface: str = "hud",
    engine: str = "claude",
) -> conversation_store.Exchange:
    shown_on = "panel" if surface == "hud" else "card"
    prompt_entry = conversation_store.Entry(
        seq=seq_base,
        session_id="s-1",
        exchange_id=exchange_id,
        kind="prompt",
        agent="frontline",
        text=prompt_text,
        surface=surface,
        ts="2026-09-29T10:15:00+00:00",
    )
    reply_entry = conversation_store.Entry(
        seq=seq_base + 1,
        session_id="s-1",
        exchange_id=exchange_id,
        kind="reply",
        agent="frontline",
        text=reply_text,
        form="short",
        shown_on=shown_on,
        duration_sec=1.4,
        ts="2026-09-29T10:15:02+00:00",
        data={"engine": engine, "outcome": "answered"},
    )
    return conversation_store.Exchange(
        exchange_id=exchange_id,
        session_id="s-1",
        prompt=prompt_entry,
        entries=[reply_entry],
    )


@pytest.mark.medium
def test_panel_renders_thread_exchanges_metadata_and_part_labels(app):
    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        ts = datetime(2026, 9, 29, 14, 35).timestamp()
        c1 = _ctx("ex-1", "Where is the settings button?", surface="capsule", with_capture=True, submitted_at=ts)
        thread.add_prompt(c1, "claude")
        thread.add_reply(c1, "Top right gear icon.", shown_on="card", duration_sec=1.25)

        c2 = _ctx("ex-2", "Explain the error.", surface="hud", with_capture=False, submitted_at=ts)
        thread.add_prompt(c2, "agy")
        thread.add_error(c2, "Engine timed out after 180s.", "error")

        c3 = _ctx("ex-3", "Point at save.", surface="capsule", with_capture=True, submitted_at=ts)
        thread.add_prompt(c3, "claude")
        thread.add_reply(c3, "", shown_on="card", note='point (420, 180) "Save"', duration_sec=0.8)

        views = panel.ordered_views()
        assert [v.exchange_id for v in views] == ["ex-1", "ex-2", "ex-3"]

        # Exchange 1: capsule + screenshot + reply shown on card
        v1 = panel.view_for("ex-1")
        assert v1 is not None
        assert v1.prompt_label.text() == "Where is the settings button?"
        assert v1.prompt_label.textFormat() == Qt.TextFormat.PlainText
        assert v1.prompt_label.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
        assert v1.surface_chip.text() == "Capsule · claude"
        assert not v1.camera_mark.isHidden()
        assert v1.camera_mark.text() == "📷"
        assert v1.time_label.text() == "14:35"
        assert len(v1.part_views) == 1
        pv1 = v1.part_views[0]
        assert pv1.header_label.text() == "Short · Frontline · shown on card · 1s"
        assert pv1.body_view.text() == "Top right gear icon."
        assert not pv1.body_view.isHidden()
        assert pv1.note_label.isHidden()

        # Exchange 2: HUD + no screenshot + error in alert colour
        v2 = panel.view_for("ex-2")
        assert v2 is not None
        assert v2.surface_chip.text() == "HUD · agy"
        assert v2.camera_mark.isHidden()
        assert len(v2.part_views) == 1
        pv2 = v2.part_views[0]
        assert pv2.header_label.text() == "Error · Frontline"
        assert pv2.body_view.text() == "Engine timed out after 180s."
        assert pv2.body_view._text_color.lower() == NOCTURNE_PALETTE.alert.lower()

        # Exchange 3: tags-only reply shows note as a muted line
        v3 = panel.view_for("ex-3")
        assert v3 is not None
        assert len(v3.part_views) == 1
        pv3 = v3.part_views[0]
        assert pv3.header_label.text() == "Short · Frontline · shown on card · <1s"
        assert pv3.body_view.isHidden()
        assert not pv3.note_label.isHidden()
        assert pv3.note_label.text() == 'point (420, 180) "Save"'
    finally:
        panel.close()


@pytest.mark.medium
def test_exchange_updated_rebuilds_one_view_in_place(app):
    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        c1 = _ctx("ex-a", "First question")
        c2 = _ctx("ex-b", "Second question")
        thread.add_prompt(c1, "claude")
        thread.add_prompt(c2, "claude")

        view_a_before = panel.view_for("ex-a")
        view_b_before = panel.view_for("ex-b")
        assert view_a_before is not None and view_b_before is not None
        assert view_a_before.status_label.text() == "Queued"

        thread.mark_started(c1)
        assert panel.view_for("ex-a") is view_a_before
        assert panel.ordered_views() == [view_a_before, view_b_before]
        assert "Thinking..." in view_a_before.status_label.text()

        thread.set_status("claude", "Inspecting window...")
        assert panel.view_for("ex-a") is view_a_before
        assert "Inspecting window..." in view_a_before.status_label.text()

        thread.add_reply(c1, "Done inspecting.", shown_on="panel", duration_sec=2.1)
        assert panel.view_for("ex-a") is view_a_before
        assert panel.view_for("ex-b") is view_b_before
        assert view_a_before.status_label.isHidden()
        assert len(view_a_before.part_views) == 1
        assert view_a_before.part_views[0].header_label.text() == "Short · Frontline · shown in panel · 2s"
        assert view_a_before.part_views[0].body_view.text() == "Done inspecting."
    finally:
        panel.close()


@pytest.mark.medium
def test_older_loaded_inserts_at_top_and_keeps_scroll_anchored(app):
    pages = [
        [
            _store_exchange("ex-3", 30, "Prompt 3", "Reply 3"),
            _store_exchange("ex-4", 40, "Prompt 4", "Reply 4"),
        ],
        [
            _store_exchange("ex-1", 10, "Prompt 1", "Reply 1"),
            _store_exchange("ex-2", 20, "Prompt 2", "Reply 2"),
        ],
    ]
    calls: list[int | None] = []

    def reader(before_seq: int | None, limit: int):
        calls.append(before_seq)
        if before_seq is None:
            return pages[0]
        return pages[1]

    thread = Thread("frontline", reader=reader, page_size=2, run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(HUD_CONFIG.width, 120)
    try:
        # load_latest() does not run at construction
        assert calls == []

        # First showEvent triggers load_latest()
        panel.showEvent(QShowEvent())
        assert calls == [None]
        assert [v.exchange_id for v in panel.ordered_views()] == ["ex-3", "ex-4"]

        vbar = panel.verticalScrollBar()
        vbar.setRange(0, 500)
        panel._adjusting_scroll = True
        vbar.setValue(120)
        panel._adjusting_scroll = False

        height_before = panel._measured_feed_height()
        val_before = vbar.value()
        assert val_before == 120

        # Load older exchanges directly and verify scroll anchor
        thread.load_older()
        assert calls == [None, 30]
        assert [v.exchange_id for v in panel.ordered_views()] == ["ex-1", "ex-2", "ex-3", "ex-4"]

        height_after = panel._measured_feed_height()
        added_height = height_after - height_before
        assert added_height > 0
        assert vbar.value() == val_before + added_height
    finally:
        panel.close()


@pytest.mark.medium
def test_scrolling_to_top_calls_load_older_while_has_older_holds(app):
    load_older_calls: list[int | None] = []

    def reader(before_seq: int | None, limit: int):
        load_older_calls.append(before_seq)
        if before_seq is None:
            return [
                _store_exchange("ex-10", 100, "Prompt 10", "Reply 10"),
                _store_exchange("ex-11", 110, "Prompt 11", "Reply 11"),
            ]
        return [_store_exchange("ex-9", 90, "Prompt 9", "Reply 9")]  # < page_size -> has_older False

    thread = Thread("frontline", reader=reader, page_size=2, run_async=False)
    panel = ReadingPanel(thread)
    try:
        panel.showEvent(QShowEvent())
        assert load_older_calls == [None]
        assert thread.has_older is True

        vbar = panel.verticalScrollBar()
        vbar.setRange(0, 300)
        panel._adjusting_scroll = True
        vbar.setValue(80)
        panel._adjusting_scroll = False

        # Reaching the top triggers load_older()
        vbar.setValue(0)
        assert load_older_calls == [None, 100]
        assert thread.has_older is False

        # Scrolling to 0 again when has_older is False does not trigger another load
        panel._adjusting_scroll = True
        vbar.setValue(50)
        panel._adjusting_scroll = False
        vbar.setValue(0)
        assert load_older_calls == [None, 100]
    finally:
        panel.close()


@pytest.mark.medium
def test_trimmed_removes_views_from_panel(app):
    thread = Thread("frontline", max_in_memory=2, run_async=False)
    panel = ReadingPanel(thread)
    try:
        for idx in (1, 2, 3):
            c = _ctx(f"ex-{idx}", f"Prompt {idx}")
            thread.add_prompt(c, "claude")
            thread.add_reply(c, f"Reply {idx}", shown_on="panel")

        assert [v.exchange_id for v in panel.ordered_views()] == ["ex-2", "ex-3"]
        assert panel.view_for("ex-1") is None
        assert set(panel.views.keys()) == {"ex-2", "ex-3"}
    finally:
        panel.close()


@pytest.mark.medium
def test_running_line_ticks_and_timer_stops_when_nothing_is_running(app, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr("src.conversation.time.time", lambda: clock["now"])
    monkeypatch.setattr("src.hud.time.time", lambda: clock["now"])

    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        c1 = _ctx("ex-run", "Run a check", submitted_at=1000.0)
        thread.add_prompt(c1, "claude")

        view = panel.view_for("ex-run")
        assert view is not None
        assert view.status_label.text() == "Queued"
        assert not view.status_label.isHidden()
        assert not panel.status_timer.isActive()

        # Mark started -> status line shows Thinking... · 0s and 1s timer is active
        thread.mark_started(c1)
        assert panel.status_timer.isActive()
        assert panel.status_timer.interval() == 1000
        assert view.status_label.text() == "Thinking... · 0s"

        # Advance clock and fire the panel's 1s timer tick
        clock["now"] = 1004.2
        panel._on_status_tick()
        assert view.status_label.text() == "Thinking... · 4s"
        assert panel.status_timer.isActive()

        # Engine status change updates text while keeping elapsed seconds
        thread.set_status("claude", "Reading screen...")
        assert view.status_label.text() == "Reading screen... · 4s"

        # Finishing the exchange hides the status line and stops the timer
        thread.add_reply(c1, "All good.", shown_on="panel", duration_sec=4.2)
        assert view.status_label.isHidden()
        assert not panel.status_timer.isActive()
    finally:
        panel.close()


@pytest.mark.medium
def test_part_text_is_selectable_and_copy_preserves_latex(app):
    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        c = _ctx("ex-math", "What is the circle equation?")
        thread.add_prompt(c, "claude")
        thread.add_reply(
            c,
            "The circle equation is $x^2 + y^2 = r^2$ in the plane.",
            shown_on="panel",
            duration_sec=1.0,
        )

        view = panel.view_for("ex-math")
        assert view is not None
        assert len(view.part_views) == 1
        body = view.part_views[0].body_view

        flags = body.textInteractionFlags()
        assert flags & Qt.TextInteractionFlag.TextSelectableByMouse
        assert flags & Qt.TextInteractionFlag.TextSelectableByKeyboard

        cursor = body.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        body.setTextCursor(cursor)
        mime = body.createMimeDataFromSelection()
        assert "$x^2 + y^2 = r^2$" in mime.text()
    finally:
        panel.close()


@pytest.mark.medium
def test_new_exchange_or_update_scrolls_to_bottom_only_when_already_at_bottom(app):
    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(HUD_CONFIG.width, 100)
    try:
        for idx in range(1, 5):
            c = _ctx(f"ex-{idx}", f"Prompt {idx}")
            thread.add_prompt(c, "claude")
            thread.add_reply(c, f"Reply line {idx}\n\nMore detail on line {idx}.", shown_on="panel")

        vbar = panel.verticalScrollBar()
        assert vbar.maximum() > 0
        assert panel.is_at_bottom()

        # Move scroll bar away from the bottom (user is reading mid-thread)
        panel._adjusting_scroll = True
        vbar.setValue(25)
        panel._adjusting_scroll = False
        assert not panel.is_at_bottom()

        # Appending and updating while not at bottom must leave scroll value at 25
        c5 = _ctx("ex-5", "Prompt 5")
        thread.add_prompt(c5, "claude")
        assert vbar.value() == 25
        thread.add_reply(c5, "Reply 5", shown_on="panel")
        assert vbar.value() == 25

        # Returning to the bottom re-enables auto-scroll on the next exchange
        panel.scroll_to_bottom()
        assert panel.is_at_bottom()
        c6 = _ctx("ex-6", "Prompt 6")
        thread.add_prompt(c6, "claude")
        thread.add_reply(c6, "Reply 6\n\nExtra line", shown_on="panel")
        assert panel.is_at_bottom()
        assert vbar.value() == vbar.maximum()
    finally:
        panel.close()


@pytest.mark.medium
def test_cost_of_rendering_30_exchange_page_of_plain_text(app):
    page = [
        _store_exchange(
            f"ex-cost-{i:02d}",
            i * 10,
            f"Question {i}: Where should I click to configure profile #{i}?",
            (
                f"Answer {i}: Open the settings drawer on the left, select **Profile {i}**, "
                f"and click the `Apply` button in the lower-right corner of the dialog."
            ),
        )
        for i in range(1, 31)
    ]

    thread = Thread(
        "frontline",
        reader=lambda before_seq, limit: page,
        page_size=30,
        run_async=False,
    )
    panel = ReadingPanel(thread)
    try:
        t0 = time.perf_counter()
        panel.showEvent(QShowEvent())
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        LOGGER.info("30-exchange plain-text page render time: %.2f ms", elapsed_ms)
        print(f"\n[cost] 30-exchange plain-text page render time: {elapsed_ms:.2f} ms")
        assert len(panel.ordered_views()) == 30
    finally:
        panel.close()


@pytest.mark.medium
def test_logged_cost_of_width_and_alpha_steps_30_exchanges(app):
    from PyQt6.QtWidgets import QVBoxLayout, QWidget

    page = [
        _store_exchange(
            f"ex-cost-step-{i:02d}",
            i * 10,
            f"Question {i}: Where should I click to configure profile #{i}?",
            (
                f"Answer {i}: Open the settings drawer on the left, select **Profile {i}**, "
                f"and click the `Apply` button in the lower-right corner of the dialog."
            ),
        )
        for i in range(1, 31)
    ]

    thread = Thread(
        "frontline",
        reader=lambda before_seq, limit: page,
        page_size=30,
        run_async=False,
    )
    host = QWidget()
    host._keep = thread
    lay = QVBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)
    panel = ReadingPanel(thread, host)
    lay.addWidget(panel)
    host.resize(700, 380)
    host.show()
    for _ in range(5):
        app.processEvents()

    try:
        steps = 10
        t0 = time.perf_counter()
        for k in range(steps):
            host.resize(699 - k, 380)
            app.processEvents()
        width_step_ms = (time.perf_counter() - t0) * 1000.0 / steps

        t0 = time.perf_counter()
        for k in range(steps):
            panel.set_background_alpha(0.05 * k)
            app.processEvents()
        alpha_step_ms = (time.perf_counter() - t0) * 1000.0 / steps

        LOGGER.info(
            "30-exchange page step times: width %.2f ms, alpha %.2f ms",
            width_step_ms,
            alpha_step_ms,
        )
        print(
            f"\n[cost] 30-exchange page: width step {width_step_ms:.2f} ms, "
            f"alpha step {alpha_step_ms:.2f} ms"
        )
    finally:
        host.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# Part 2: HudWindow tests (#062 phase H2)
# ---------------------------------------------------------------------------


class _FakeEnginePool:
    """Lightweight engine pool double for unit-testing HudWindow in isolation."""

    def __init__(self, active_engine_key: str = "claude") -> None:
        self.active_engine_key = active_engine_key
        self.sent_contexts: list[TurnContext] = []
        self.cancelled: int = 0

    def send_prompt(self, context: TurnContext) -> None:
        self.sent_contexts.append(context)

    def toggle_engine(self) -> str:
        order = ["claude", "agy", "hermes"]
        idx = (order.index(self.active_engine_key) + 1) % len(order)
        self.active_engine_key = order[idx]
        return self.active_engine_key

    def cancel_active(self) -> None:
        self.cancelled += 1

    def is_busy(self) -> bool:
        return False


class _FakeScreen:
    """Fake QScreen exposing availableGeometry() -> QRect."""

    def __init__(self, x: int, y: int, w: int, h: int) -> None:
        self._rect = QRect(x, y, w, h)

    def availableGeometry(self) -> QRect:  # noqa: N802
        return self._rect

    def geometry(self) -> QRect:
        return self._rect


@pytest.fixture
def fake_win32(monkeypatch, tmp_path):
    """Fakes all Win32 calls so no real OS window is focused, captured, or restacked."""
    state = {
        "foreground": 0xBEEF,
        "set_foreground_calls": [],
        "excluded_hwnds": [],
        "cursor_pos": (-500, -500),
        "set_window_pos_calls": [],
        "capture_seq": 0,
    }

    def _get_fg() -> int:
        return state["foreground"]

    def _set_fg(hwnd: int) -> None:
        state["set_foreground_calls"].append(int(hwnd))
        state["foreground"] = int(hwnd)

    def _get_cursor() -> tuple[int, int]:
        return state["cursor_pos"]

    def _exclude(hwnd: int) -> bool:
        state["excluded_hwnds"].append(int(hwnd))
        return True

    def _set_window_pos(hwnd, insert_after, x, y, cx, cy, flags) -> None:
        state["set_window_pos_calls"].append((int(hwnd), int(insert_after), int(flags)))

    monkeypatch.setattr(hud_module.win32gui, "GetForegroundWindow", _get_fg)
    monkeypatch.setattr(hud_module.win32gui, "SetForegroundWindow", _set_fg)
    monkeypatch.setattr(hud_module.win32gui, "GetCursorPos", _get_cursor)
    monkeypatch.setattr(hud_module, "exclude_from_screen_capture", _exclude)

    monkeypatch.setattr(prompt_bar_module.win32gui, "GetForegroundWindow", _get_fg)
    monkeypatch.setattr(prompt_bar_module.win32gui, "SetForegroundWindow", _set_fg)
    monkeypatch.setattr(prompt_bar_module.win32gui, "GetCursorPos", _get_cursor)
    monkeypatch.setattr(prompt_bar_module, "exclude_from_screen_capture", _exclude)
    monkeypatch.setattr(
        prompt_bar_module,
        "HISTORY_CONFIG",
        replace(
            HISTORY_CONFIG,
            transcripts_dir=str(tmp_path / "transcripts"),
            archive_dir=str(tmp_path / "archive"),
        ),
    )
    monkeypatch.setattr(HUD_CONFIG, "state_path", str(tmp_path / "hud.json"))

    monkeypatch.setattr(hud_module.win32gui, "SetWindowPos", _set_window_pos)
    monkeypatch.setattr(
        "src.win32_window.apply_stacking",
        lambda plan: state["set_window_pos_calls"].extend(plan),
    )

    def _make_capture(*_args, **_kwargs) -> ScreenCapture:
        state["capture_seq"] += 1
        cap_file = tmp_path / f"hud-cap-{state['capture_seq']}.jpg"
        cap_file.write_bytes(b"jpeg-bytes")
        return ScreenCapture(str(cap_file), 1280, 720, 0, 0, 1920, 1080)

    monkeypatch.setattr(hud_module, "capture_for_engine", _make_capture)
    monkeypatch.setattr(
        prompt_bar_module,
        "capture_cursor_monitor_to_file",
        _make_capture,
    )
    return state


@pytest.mark.medium
def test_hud_send_keeps_hud_visible_adds_hud_exchange_and_restores_focus(app, fake_win32, monkeypatch):
    # #119: ignore real desktop/sibling windows during WM_ACTIVATE so previous_hwnd stays on the fake foreground.
    orig_prev = hud_module.previous_window_on_activate
    monkeypatch.setattr(
        hud_module,
        "previous_window_on_activate",
        lambda wparam, lparam, own_hwnds, current: orig_prev(
            wparam, lparam if int(lparam or 0) == 0xCAFE else 0, own_hwnds, current
        ),
    )
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        hud.summon(previous_hwnd=0xCAFE)
        assert hud.isVisible()
        assert hud.previous_hwnd == 0xCAFE

        hud.input_box.setText("Explain this panel")
        assert hud.submit() is True

        # HUD stays visible and clears input
        assert hud.isVisible()
        assert hud.input_box.text() == ""

        # Thread gets a "hud" surface exchange
        assert len(thread.exchanges) == 1
        ex = thread.exchanges[0]
        assert ex.surface == "hud"
        assert ex.prompt == "Explain this panel"
        assert ex.engine == "claude"

        # EnginePool.send_prompt called with surface="hud" and matching exchange_id
        assert len(pool.sent_contexts) == 1
        sent = pool.sent_contexts[0]
        assert sent.surface == "hud"
        assert sent.prompt == "Explain this panel"
        assert sent.exchange_id == ex.exchange_id

        # Focus restored to previous_hwnd
        assert fake_win32["set_foreground_calls"] == [0xCAFE]
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_escape_restores_focus_and_keeps_hud_visible(app, fake_win32):
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        hud.summon(text="draft text", previous_hwnd=0x1234)
        assert hud.isVisible()

        esc_event = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_Escape,
            Qt.KeyboardModifier.NoModifier,
        )
        hud.input_box.keyPressEvent(esc_event)

        assert hud.isVisible()
        assert hud.input_box.text() == "draft text"
        assert fake_win32["set_foreground_calls"] == [0x1234]
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_hover_and_mouse_moves_never_call_activate_window(app, fake_win32, monkeypatch):
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        hud.summon(previous_hwnd=0x2222)
        activate_calls = {"count": 0}
        monkeypatch.setattr(
            hud,
            "activateWindow",
            lambda: activate_calls.__setitem__("count", activate_calls["count"] + 1),
        )

        enter_ev = QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(10.0, 10.0))
        hud.enterEvent(enter_ev)

        move_ev = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(25.0, 25.0),
            QPointF(25.0, 25.0),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        hud.mouseMoveEvent(move_ev)

        assert activate_calls["count"] == 0
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_calls_exclude_from_screen_capture_on_show(app, fake_win32):
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        fake_win32["excluded_hwnds"].clear()
        hud.show()
        assert int(hud.winId()) in fake_win32["excluded_hwnds"]
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_layer_is_registered_on_window_stack_and_in_plan_while_visible(app, fake_win32):
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    stack = WindowStack(apply=lambda plan: None)
    stack.register("drawings", lambda: (101, True))
    stack.register("cursor", lambda: (103, True))
    hud = HudWindow(pool, thread, stack=stack, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        hud_hwnd = int(hud.winId())
        # Hidden before summon -> not in plan
        assert hud_hwnd not in [h for h, _after in stack.restack()]

        hud.summon(previous_hwnd=0x3333)
        assert hud.isVisible()
        plan_handles = [h for h, _after in stack.restack()]
        assert hud_hwnd in plan_handles
        # Order is bar, cursor, card, hud, drawings -> cursor precedes hud, hud precedes drawings
        assert plan_handles.index(103) < plan_handles.index(hud_hwnd) < plan_handles.index(101)
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_summon_places_on_monitor_under_cursor_and_keeps_position_thereafter(
    app, fake_win32
):
    screens = [
        _FakeScreen(0, 0, 1920, 1080),
        _FakeScreen(1920, 0, 2560, 1440),
    ]
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=screens)
    try:
        # First summon with cursor on monitor 2 -> centered at top_fraction on monitor 2
        fake_win32["cursor_pos"] = (2500, 500)
        hud.summon(previous_hwnd=0x4444)
        mon2 = (1920, 0, 2560, 1440)
        total_h = HUD_CONFIG.bar_height + HUD_CONFIG.panel_height
        cx = mon2[0] + (mon2[2] - HUD_CONFIG.width) // 2
        cy = mon2[1] + int(mon2[3] * HUD_CONFIG.top_fraction)
        expected = hud_rect(
            (cx, cy, HUD_CONFIG.width, total_h),
            mon2,
            HUD_CONFIG.monitor_margin,
        )
        assert (hud.x(), hud.y(), hud.width(), hud.height()) == expected

        # User/window moves slightly on monitor 2; second summon keeps that position
        hud.move(2100, 260)
        hud.summon(text="new prompt")
        assert (hud.x(), hud.y()) == (2100, 260)
        assert hud.input_box.text() == "new prompt"

        # Empty text on re-summon keeps existing draft
        hud.summon(text="")
        assert hud.input_box.text() == "new prompt"
    finally:
        hud.close()


def test_previous_window_on_activate_cases():
    own = {100, 200, 300}
    # Foreign window activation updates previous_hwnd
    assert previous_window_on_activate(1, 0x9999, own, 0x1111) == 0x9999
    # Own window activation preserves current
    assert previous_window_on_activate(1, 200, own, 0x1111) == 0x1111
    # Null lParam preserves current
    assert previous_window_on_activate(1, 0, own, 0x1111) == 0x1111
    # Deactivation (WA_INACTIVE = 0) preserves current even with foreign lParam
    assert previous_window_on_activate(WA_INACTIVE, 0x9999, own, 0x1111) == 0x1111
    # High word set with WA_INACTIVE in low word still counts as deactivation
    assert previous_window_on_activate(0x00010000 | WA_INACTIVE, 0x9999, own, 0x1111) == 0x1111


@pytest.mark.medium
def test_hud_turn_answer_reaches_thread_and_overlay_without_card_while_capsule_shows_card(
    app, tmp_path, monkeypatch, fake_win32
):
    from test_agy_session import FakeAgySession
    from test_claude_session import FakeClaudeSession

    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    engine_cfg = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path / "agy"),
        claude_workspace_dir=str(tmp_path / "claude"),
        profiles_dir=str(tmp_path / "engines"),
    )
    convs = Conversations(runs_root=tmp_path / "runs", run_async=False)
    thread = convs.timeline()

    pool = EnginePool()
    pool.engines["claude"] = FakeClaudeSession(pool.signals, engine_cfg)
    pool.engines["agy"] = FakeAgySession(pool.signals, engine_cfg)
    commands = queue.Queue()
    stack = WindowStack(apply=lambda plan: None)

    bar = PromptBarWindow(
        pool,
        commands,
        recorder=TranscriptRecorder(history),
        stack=stack,
        conversations=convs,
    )
    hud = HudWindow(
        pool,
        thread,
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(previous_hwnd=0x5555)
        hud.input_box.setText("point at the save button")
        assert hud.submit() is True

        # Wait for the fake CLI turn to finish
        deadline = time.time() + 10.0
        while time.time() < deadline:
            app.processEvents()
            if thread.exchanges and thread.exchanges[-1].state not in ("queued", "running"):
                break
            time.sleep(0.01)
        app.processEvents()

        assert len(thread.exchanges) == 1
        hud_ex = thread.exchanges[0]
        assert hud_ex.surface == "hud"
        assert hud_ex.state == "answered"
        assert hud_ex.parts and hud_ex.parts[-1].shown_on == "panel"

        # Overlay commands were still dispatched from the HUD turn
        dispatched = []
        while not commands.empty():
            dispatched.append(commands.get_nowait())
        assert any(cmd.get("action") == "cursor" for cmd in dispatched)

        # ResponseCard was NEVER shown for the HUD turn
        assert not bar.response_card.isVisible()

        # ReadingPanel rendered the HUD exchange and its answer part
        view = hud.reading_panel.view_for(hud_ex.exchange_id)
        assert view is not None
        assert len(view.part_views) == 1

        # Now submit a capsule turn -> ResponseCard IS shown
        bar.input_box.setText("point at the save button")
        bar.submit_prompt()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            app.processEvents()
            if len(thread.exchanges) >= 2 and thread.exchanges[-1].state not in (
                "queued",
                "running",
            ):
                break
            time.sleep(0.01)
        app.processEvents()

        cap_ex = thread.exchanges[-1]
        assert cap_ex.surface == "capsule"
        assert cap_ex.state == "answered"
        assert cap_ex.parts and cap_ex.parts[-1].shown_on == "card"
        assert bar.response_card.isVisible()
    finally:
        bar.response_card.hide()
        hud.close()
        bar.close()
        pool.shutdown()


@pytest.mark.medium
def test_hud_alt_f1_calls_hand_off_text_and_places_card_under_hud(
    app, tmp_path, monkeypatch, fake_win32
):
    convs = Conversations(runs_root=tmp_path / "runs", run_async=False)
    thread = convs.thread("frontline")
    pool = EnginePool()
    commands = queue.Queue()
    stack = WindowStack(apply=lambda plan: None)

    handed_off = []

    class _FakeRunHost:
        def hand_off(self, prompt: str, attachments=None):
            handed_off.append((prompt, list(attachments or [])))
            return {"run_id": "run-0001", "status": "queued"}

    bar = PromptBarWindow(
        pool,
        commands,
        run_host=_FakeRunHost(),
        stack=stack,
        conversations=convs,
    )
    hud = HudWindow(
        pool,
        thread,
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(previous_hwnd=0x6666)
        hud.setGeometry(300, 120, 680, 520)
        hud.input_box.setText("refactor the settings module")

        alt_f1 = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_F1,
            Qt.KeyboardModifier.AltModifier,
        )
        hud.input_box.keyPressEvent(alt_f1)

        # HUD input was cleared and HUD stayed visible
        assert hud.input_box.text() == ""
        assert hud.isVisible()

        # Wait briefly for background hand-off thread to invoke FakeRunHost.hand_off
        deadline = time.time() + 5.0
        while time.time() < deadline and not handed_off:
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()

        assert len(handed_off) == 1
        assert handed_off[0][0] == "refactor the settings module"

        # ResponseCard is placed centered horizontally beneath the HUD's geometry (y = 120 + 520 + 10)
        card = bar.response_card
        assert card.isVisible()
        expected_x = 300 + (680 - card.width()) // 2
        expected_y = 120 + 520 + 10
        assert card.pos().x() == expected_x
        assert card.pos().y() == expected_y
    finally:
        bar.response_card.hide()
        hud.close()
        bar.close()


@pytest.mark.medium
def test_double_tap_with_text_in_capsule_shows_hud_with_text_and_previous_hwnd_without_focus_change(
    app, monkeypatch, fake_win32
):
    clock = {"now": 1000.0}
    monkeypatch.setattr(prompt_bar_module.time, "time", lambda: clock["now"])
    fake_win32["foreground"] = 0x7777
    # #119: ignore real desktop/sibling windows during WM_ACTIVATE so previous_hwnd stays on the fake foreground.
    orig_prev = hud_module.previous_window_on_activate
    monkeypatch.setattr(
        hud_module,
        "previous_window_on_activate",
        lambda wparam, lparam, own_hwnds, current: orig_prev(
            wparam, lparam if int(lparam or 0) == 0x7777 else 0, own_hwnds, current
        ),
    )

    pool = EnginePool()
    stack = WindowStack(apply=lambda plan: None)
    convs = Conversations()
    bar = PromptBarWindow(pool, stack=stack, conversations=convs)
    hud = HudWindow(
        pool,
        convs.thread("frontline"),
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        # First tap opens capsule and records previous_hwnd
        bar.toggle_bar()
        assert bar.isVisible()
        assert not hud.isVisible()
        assert bar.previous_hwnd == 0x7777

        bar.input_box.setText("draft from capsule")
        fake_win32["set_foreground_calls"].clear()

        # Second tap within 0.6 s moves text to HUD, hides capsule without restoring focus, and passes previous_hwnd
        clock["now"] = 1000.25
        bar.toggle_bar()

        assert not bar.isVisible()
        assert bar.input_box.text() == ""
        assert bar.remembered_text == ""
        assert fake_win32["set_foreground_calls"] == []
        assert hud.isVisible()
        assert hud.input_box.text() == "draft from capsule"
        assert hud.previous_hwnd == 0x7777
    finally:
        hud.close()
        bar.close()


@pytest.mark.medium
def test_double_tap_while_hud_is_up_focuses_it(app, monkeypatch, fake_win32):
    clock = {"now": 2000.0}
    monkeypatch.setattr(prompt_bar_module.time, "time", lambda: clock["now"])
    fake_win32["foreground"] = 0x8888

    pool = EnginePool()
    stack = WindowStack(apply=lambda plan: None)
    convs = Conversations()
    bar = PromptBarWindow(pool, stack=stack, conversations=convs)
    hud = HudWindow(
        pool,
        convs.thread("frontline"),
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(text="existing hud text", previous_hwnd=0x8888)
        assert hud.isVisible()

        activated = {"count": 0, "focused": 0}
        real_activate = hud.activateWindow
        real_focus = hud.input_box.setFocus
        monkeypatch.setattr(
            hud,
            "activateWindow",
            lambda: (activated.__setitem__("count", activated["count"] + 1), real_activate()),
        )
        monkeypatch.setattr(
            hud.input_box,
            "setFocus",
            lambda *a, **kw: (activated.__setitem__("focused", activated["focused"] + 1), real_focus(*a, **kw)),
        )

        # Double tap with empty capsule focuses HUD and preserves its existing input
        bar.toggle_bar()
        clock["now"] = 2000.2
        bar.toggle_bar()

        assert not bar.isVisible()
        assert hud.isVisible()
        assert activated["count"] == 1
        assert activated["focused"] == 1
        assert hud.input_box.text() == "existing hud text"

        # Double tap with non-empty capsule text focuses HUD and replaces its input
        clock["now"] = 2010.0
        bar.toggle_bar()
        bar.input_box.setText("updated from capsule")
        clock["now"] = 2010.2
        bar.toggle_bar()

        assert not bar.isVisible()
        assert hud.isVisible()
        assert activated["count"] == 2
        assert activated["focused"] == 2
        assert hud.input_box.text() == "updated from capsule"
    finally:
        hud.close()
        bar.close()


@pytest.mark.medium
def test_single_tap_still_opens_and_closes_capsule(app, monkeypatch, fake_win32):
    clock = {"now": 3000.0}
    monkeypatch.setattr(prompt_bar_module.time, "time", lambda: clock["now"])
    fake_win32["foreground"] = 0x9999

    pool = EnginePool()
    stack = WindowStack(apply=lambda plan: None)
    convs = Conversations()
    bar = PromptBarWindow(pool, stack=stack, conversations=convs)
    hud = HudWindow(
        pool,
        convs.thread("frontline"),
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        # Single tap opens capsule
        bar.toggle_bar()
        bar._set_window_focus(True)
        assert bar.isVisible()
        assert not hud.isVisible()
        assert bar.previous_hwnd == 0x9999

        # Single tap after 0.6 s closes capsule and restores focus
        clock["now"] = 3001.0
        bar.toggle_bar()
        assert not bar.isVisible()
        assert not hud.isVisible()
        assert fake_win32["set_foreground_calls"] == [0x9999]
    finally:
        hud.close()
        bar.close()


@pytest.mark.medium
def test_bar_with_no_hud_ignores_double_tap(app, monkeypatch, fake_win32):
    clock = {"now": 4000.0}
    monkeypatch.setattr(prompt_bar_module.time, "time", lambda: clock["now"])
    fake_win32["foreground"] = 0xAAAA

    pool = EnginePool()
    stack = WindowStack(apply=lambda plan: None)
    bar = PromptBarWindow(pool, stack=stack)
    try:
        assert bar.hud is None
        bar.toggle_bar()
        assert bar.isVisible()
        bar.input_box.setText("stay in capsule")

        clock["now"] = 4000.2
        bar.toggle_bar()

        assert bar.isVisible()
        assert bar.input_box.text() == "stay in capsule"
        assert fake_win32["set_foreground_calls"] == []
    finally:
        bar.close()


@pytest.mark.medium
def test_standalone_hud_cycle_model_and_cancel_prompts_use_engine_pool_methods(
    app, fake_win32, monkeypatch
):
    pool = EnginePool()
    toggled = []
    cancelled = []
    monkeypatch.setattr(pool, "toggle_engine", lambda: (toggled.append(True), "agy")[1])
    monkeypatch.setattr(pool, "cancel_active", lambda: cancelled.append(True))

    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, prompt_bar=None, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        hud.cycle_model()
        assert len(toggled) == 1

        hud.cancel_prompts()
        assert len(cancelled) == 1
    finally:
        hud.close()
        pool.shutdown()


@pytest.mark.medium
def test_capsule_submit_while_hud_turn_running_keeps_card_hidden_until_capsule_starts(
    app, fake_win32, monkeypatch
):
    pool = EnginePool()
    monkeypatch.setattr(pool, "send_prompt", lambda ctx: None)
    monkeypatch.setattr(pool, "is_busy", lambda: True)

    convs = Conversations()
    bar = PromptBarWindow(pool, conversations=convs)
    hud = HudWindow(
        pool,
        convs.thread("frontline"),
        prompt_bar=bar,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud_ctx = TurnContext(prompt="hud question", surface="hud")
        bar.thread.add_prompt(hud_ctx, "claude")
        pool.signals.turn_started.emit("claude", hud_ctx)
        assert not bar.response_card.isVisible()

        bar.input_box.setText("queued capsule question")
        bar.submit_prompt()

        assert bar.turn_surface == "hud"
        assert not bar.response_card.isVisible()

        pool.signals.status_changed.emit("claude", "Still working on HUD turn...")
        assert not bar.response_card.isVisible()
    finally:
        bar.response_card.dismiss()
        hud.close()
        bar.close()
        pool.shutdown()


@pytest.mark.medium
def test_hud_turn_does_not_pollute_last_answer_or_strand_capsule_card(
    app, fake_win32, monkeypatch
):
    pool = EnginePool()
    monkeypatch.setattr(pool, "send_prompt", lambda ctx: None)

    convs = Conversations()
    bar = PromptBarWindow(pool, conversations=convs)
    hud = HudWindow(
        pool,
        convs.thread("frontline"),
        prompt_bar=bar,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud_ctx = TurnContext(prompt="hud prompt", surface="hud")
        bar.thread.add_prompt(hud_ctx, "claude")
        pool.signals.turn_started.emit("claude", hud_ctx)
        pool.signals.done_received.emit("claude", "HUD-only answer [POINT:none]", hud_ctx)
        assert bar.last_answer == ""

        cap_ctx = TurnContext(prompt="capsule prompt", surface="capsule")
        hud_ctx2 = TurnContext(prompt="queued hud prompt", surface="hud")
        bar.thread.add_prompt(cap_ctx, "claude")
        pool.signals.turn_started.emit("claude", cap_ctx)
        bar.thread.add_prompt(hud_ctx2, "claude")
        pool.signals.queue_changed.emit("claude", 1)

        pool.signals.done_received.emit("claude", "Capsule answer [POINT:none]", cap_ctx)
        assert bar.response_card.isVisible()

        pool.signals.turn_started.emit("claude", hud_ctx2)
        pool.signals.queue_changed.emit("claude", 0)

        assert bar.response_card.auto_hide_timer.isActive()
    finally:
        bar.response_card.dismiss()
        hud.close()
        bar.close()
        pool.shutdown()


@pytest.mark.medium
def test_hud_stays_on_placed_monitor_when_cursor_moves_to_another_monitor(app, fake_win32):
    screens = [
        _FakeScreen(0, 0, 1920, 1080),
        _FakeScreen(1920, 0, 2560, 1440),
    ]
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=screens)
    try:
        fake_win32["cursor_pos"] = (2500, 500)
        hud.summon(previous_hwnd=0x4444)
        pos_after_first = (hud.x(), hud.y())
        assert pos_after_first[0] >= 1920

        fake_win32["cursor_pos"] = (400, 300)
        hud.summon(text="follow up")
        assert (hud.x(), hud.y()) == pos_after_first
    finally:
        hud.close()


@pytest.mark.medium
def test_ctrl_shift_space_on_hud_window_does_not_submit(app, fake_win32):
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        hud.summon(text="do not send on ctrl+shift+space", previous_hwnd=0x1111)
        ev = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_Space,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        hud.keyPressEvent(ev)
        assert pool.sent_contexts == []
        assert hud.input_box.text() == "do not send on ctrl+shift+space"
    finally:
        hud.close()


@pytest.mark.medium
def test_summon_updates_previous_hwnd_while_visible_and_close_checks_focus(app, fake_win32, monkeypatch):
    # #119: ignore real desktop/sibling windows during WM_ACTIVATE so previous_hwnd stays on the fake foreground.
    orig_prev = hud_module.previous_window_on_activate
    monkeypatch.setattr(
        hud_module,
        "previous_window_on_activate",
        lambda wparam, lparam, own_hwnds, current: orig_prev(
            wparam,
            lparam if int(lparam or 0) == fake_win32["foreground"] else 0,
            own_hwnds,
            current,
        ),
    )
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, screens=[_FakeScreen(0, 0, 1920, 1080)])
    try:
        fake_win32["foreground"] = 0xAAAA
        hud.summon()
        assert hud.previous_hwnd == 0xAAAA

        hud.on_escape()
        assert fake_win32["set_foreground_calls"] == [0xAAAA]

        fake_win32["foreground"] = 0xBBBB
        hud.summon()
        assert hud.previous_hwnd == 0xBBBB

        fake_win32["set_foreground_calls"].clear()
        hud.on_escape()
        assert fake_win32["set_foreground_calls"] == [0xBBBB]

        fake_win32["foreground"] = 0xCCCC
        fake_win32["set_foreground_calls"].clear()
        hud.close_hud()
        assert fake_win32["set_foreground_calls"] == []
    finally:
        hud.close()


@pytest.mark.medium
def test_older_loaded_after_single_short_live_exchange_does_not_overshoot_max_range(app):
    page = [
        _store_exchange(f"ex-hist-{i}", i * 10, f"Historical question {i}", f"Historical answer {i}")
        for i in range(1, 11)
    ]
    thread = Thread(
        "frontline",
        reader=lambda before_seq, limit: page,
        page_size=30,
        run_async=False,
    )
    panel = ReadingPanel(thread)
    panel.resize(HUD_CONFIG.width, HUD_CONFIG.panel_height)
    try:
        live_ctx = TurnContext(prompt="Live capsule question", surface="capsule")
        thread.add_prompt(live_ctx, "claude")
        thread.add_reply(live_ctx, "Live capsule answer", shown_on="card", duration_sec=0.9)

        vbar = panel.verticalScrollBar()
        assert vbar.maximum() == 0

        panel.showEvent(QShowEvent())
        content_h = max(
            panel.feed_layout.totalSizeHint().height(),
            panel.feed_container.sizeHint().height(),
            panel._measured_feed_height(),
        )
        viewport_h = panel.viewport().height() or HUD_CONFIG.panel_height
        true_max = max(0, content_h - viewport_h)
        assert vbar.maximum() <= true_max
        assert vbar.value() == vbar.maximum()
    finally:
        panel.close()


@pytest.mark.medium
def test_hud_elevate_hands_off_and_places_card_under_hud(app, tmp_path, fake_win32):
    convs = Conversations(runs_root=tmp_path / "runs", run_async=False)
    thread = convs.thread("frontline")
    pool = EnginePool()
    handed_off = []

    class _FakeRunHost:
        def hand_off(self, prompt: str, attachments=None):
            handed_off.append((prompt, list(attachments or [])))
            return {"run_id": "run-0042", "started": True, "orchestrator": {}}

    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    bar = PromptBarWindow(
        pool,
        recorder=TranscriptRecorder(history),
        run_host=_FakeRunHost(),
        allow_model_elevation=True,
        conversations=convs,
    )
    hud = HudWindow(
        pool,
        thread,
        prompt_bar=bar,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(previous_hwnd=0x7777)
        hud.setGeometry(280, 140, 700, 434)

        cap_file = tmp_path / "elevate-cap.jpg"
        cap_file.write_bytes(b"jpeg")
        cap = ScreenCapture(str(cap_file), 1280, 720, 0, 0, 1920, 1080)
        ctx = TurnContext(prompt="refactor all modules", capture=cap, surface="hud")
        thread.add_prompt(ctx, "claude")
        bar._on_turn_started("claude", ctx)
        bar._on_engine_done("claude", "Needs multi-file changes. [ELEVATE]", ctx)

        deadline = time.time() + 5.0
        while time.time() < deadline and not handed_off:
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()

        assert len(handed_off) == 1
        assert handed_off[0][0] == "refactor all modules"
        card = bar.response_card
        assert card.isVisible()
        expected_x = 280 + (700 - card.width()) // 2
        expected_y = 140 + 434 + 10
        assert (card.pos().x(), card.pos().y()) == (expected_x, expected_y)
        assert "Needs multi-file changes." in card.body_text()
    finally:
        bar.response_card.dismiss()
        hud.close()
        bar.close()
        pool.shutdown()


# ---------------------------------------------------------------------------
# Part 3: Step 2 (H3) — HudWindow follows HudPresence
# ---------------------------------------------------------------------------


class _FakePresenceClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _step2_hud(
    tmp_path,
    *,
    roll_duration_ms: int = 0,
    fade_duration_ms: int = 0,
    screens=None,
):
    from src.config import HudConfig
    from src.hud_presence import HudPresence

    clock = _FakePresenceClock()
    cfg = HudConfig(
        roll_duration_ms=roll_duration_ms,
        fade_duration_ms=fade_duration_ms,
        state_path=str(tmp_path / "hud.json"),
    )
    presence = HudPresence(cfg, clock=clock)
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(
        pool,
        thread,
        config=cfg,
        presence=presence,
        state_path=tmp_path / "hud.json",
        screens=screens or [_FakeScreen(0, 0, 1920, 1080)],
    )
    return hud, presence, clock, thread, pool, cfg


@pytest.mark.medium
def test_hud_hover_wakes_and_leave_clears_rolls_up_and_fades_without_activate_window(
    app, tmp_path, fake_win32, monkeypatch
):
    from PyQt6.QtCore import QEvent
    from src.hud_presence import (
        STATE_CLEARING,
        STATE_DORMANT,
        STATE_IN_USE,
        STATE_ROLLED_UP,
    )

    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()

        activate_calls = {"count": 0}
        monkeypatch.setattr(
            hud,
            "activateWindow",
            lambda: activate_calls.__setitem__("count", activate_calls["count"] + 1),
        )
        fake_win32["set_foreground_calls"].clear()

        # Initial dormant state: rolled up, controls hidden, tick timer stopped
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()
        assert hud.model_badge.isHidden()
        assert hud.input_box.isHidden()
        assert hud.send_button.isHidden()
        assert hud.close_button.isHidden()
        assert not hud.presence_timer.isActive()

        # Pointer enters -> timer starts, still dormant before 0.5 s
        # (the faked cursor is really inside the frame: every tick checks it, the pointer watch)
        fake_win32["cursor_pos"] = (630, 257)
        enter_ev = QEnterEvent(QPointF(20.0, 20.0), QPointF(20.0, 20.0), QPointF(630.0, 257.0))
        hud.enterEvent(enter_ev)
        assert presence.state == STATE_DORMANT
        assert hud.presence_timer.isActive()

        clock.advance(0.4)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()

        # At 0.5 s of hover -> wakes to in_use, rolls down, shows panel & controls, no activation
        clock.advance(0.1)
        hud._on_presence_tick()
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is False
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert not hud.reading_panel.isHidden()
        assert not hud.model_badge.isHidden()
        assert not hud.input_box.isHidden()
        assert not hud.send_button.isHidden()
        assert not hud.close_button.isHidden()
        assert hud.bar_alpha == pytest.approx(cfg.bar_alpha)
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        assert hud.outline_alpha == pytest.approx(1.0)
        assert hud.reading_panel.background_alpha == pytest.approx(cfg.panel_alpha)
        # No countdown is pending, but the pointer is inside -> the timer keeps running as the
        # pointer watch (it polls the real cursor so a missed leave cannot hold the HUD awake)
        assert presence.needs_tick() is False
        assert presence.has_pointer is True
        assert hud.presence_timer.isActive()
        assert activate_calls["count"] == 0
        assert fake_win32["set_foreground_calls"] == []

        # Leave with faked cursor outside the window frame -> clearing at once
        fake_win32["cursor_pos"] = (50, 50)
        hud.leaveEvent(QEvent(QEvent.Type.Leave))
        assert presence.state == STATE_CLEARING
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert not hud.reading_panel.isHidden()
        assert hud.panel_alpha == pytest.approx(0.0)
        assert hud.reading_panel.background_alpha == pytest.approx(0.0)
        assert hud.bar_alpha == pytest.approx(cfg.bar_alpha)
        assert not hud.input_box.isHidden()
        assert hud.presence_timer.isActive()

        # After 4.0 s -> rolled_up: height is bar_height, reading_panel is hidden, controls visible
        clock.advance(4.0)
        hud._on_presence_tick()
        assert presence.state == STATE_ROLLED_UP
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()
        assert not hud.model_badge.isHidden()
        assert not hud.input_box.isHidden()
        assert not hud.send_button.isHidden()
        assert not hud.close_button.isHidden()
        assert hud.presence_timer.isActive()

        # After another 2.0 s -> dormant: controls hidden, faint bar & outline, timer stopped
        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()
        assert hud.model_badge.isHidden()
        assert hud.input_box.isHidden()
        assert hud.send_button.isHidden()
        assert hud.close_button.isHidden()
        assert hud.bar_alpha == pytest.approx(cfg.dormant_hit_alpha)
        assert hud.outline_alpha == pytest.approx(cfg.dormant_outline_alpha)
        assert not hud.presence_timer.isActive()
        assert activate_calls["count"] == 0
        assert fake_win32["set_foreground_calls"] == []
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_leave_with_faked_cursor_still_inside_changes_nothing(
    app, tmp_path, fake_win32
):
    from PyQt6.QtCore import QEvent
    from src.hud_presence import STATE_IN_USE

    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(600, 200)
        hud.show()

        # The faked cursor is really inside the frame while hovering (the tick checks it)
        fake_win32["cursor_pos"] = (620, 220)
        enter_ev = QEnterEvent(QPointF(20.0, 20.0), QPointF(20.0, 20.0), QPointF(620.0, 220.0))
        hud.enterEvent(enter_ev)
        clock.advance(0.5)
        hud._on_presence_tick()
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True

        # Cursor is inside hud.frameGeometry() (600..1300, 200..634) -> child-widget leave is ignored
        fake_win32["cursor_pos"] = (750, 230)
        hud.leaveEvent(QEvent(QEvent.Type.Leave))

        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert not hud.reading_panel.isHidden()
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        # Nothing changed: the timer is still the pointer watch (pointer inside, no countdown)
        assert presence.needs_tick() is False
        assert hud.presence_timer.isActive()

        # ... and a tick with the cursor still inside changes nothing either
        clock.advance(60.0)
        hud._on_presence_tick()
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
    finally:
        hud.close()


@pytest.mark.medium
def test_dormant_bar_grab_has_nonzero_hit_alpha_within_bounds(app, tmp_path, fake_win32):
    from src.hud_presence import STATE_DORMANT

    hud, presence, _clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()
        app.processEvents()

        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.input_box.isHidden()

        pixmap = hud.grab()
        image = pixmap.toImage()
        mid_x = hud.width() // 2
        mid_y = cfg.bar_height // 2
        alpha = _alpha_at(image, mid_x, mid_y)

        assert 1 <= alpha <= int(0.06 * 255), f"expected 1 <= alpha <= 15, got {alpha}"
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_answer_wakes_panel_without_focus_and_ignores_duplicate_capsule_or_cancelled(
    app, tmp_path, fake_win32, monkeypatch
):
    from src.hud_presence import STATE_CLEARING, STATE_DORMANT, STATE_IN_USE

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()

        activate_calls = {"count": 0}
        monkeypatch.setattr(
            hud,
            "activateWindow",
            lambda: activate_calls.__setitem__("count", activate_calls["count"] + 1),
        )
        fake_win32["set_foreground_calls"].clear()

        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()

        # 1. Capsule turn answer changes nothing on HUD presence
        cap_ctx = _ctx("ex-cap-1", "Capsule question", surface="capsule")
        thread.add_prompt(cap_ctx, "claude")
        thread.mark_started(cap_ctx)
        thread.add_reply(cap_ctx, "Capsule answer", shown_on="card", duration_sec=0.5)
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()

        # 2. Cancelled HUD turn changes nothing on HUD presence
        cancel_ctx = _ctx("ex-hud-cancel", "Cancelled HUD question", surface="hud")
        thread.add_prompt(cancel_ctx, "claude")
        thread.mark_started(cancel_ctx)
        thread.add_error(cancel_ctx, "Cancelled by user.", "cancelled")
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()

        # 3. Answered HUD turn wakes the panel without activateWindow or SetForegroundWindow
        hud_ctx = _ctx("ex-hud-ans", "HUD question", surface="hud")
        thread.add_prompt(hud_ctx, "claude")
        thread.mark_started(hud_ctx)
        assert presence.state == STATE_DORMANT

        thread.add_reply(hud_ctx, "HUD answer", shown_on="panel", duration_sec=1.1)
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is False
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert not hud.reading_panel.isHidden()
        assert not hud.input_box.isHidden()
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        assert hud.presence_timer.isActive()
        assert activate_calls["count"] == 0
        assert fake_win32["set_foreground_calls"] == []

        # Advance 4.0 s into the 6.0 s answer hold, then emit another exchange_updated for the same
        # answered exchange: it must NOT restart the 6.0 s hold (2.0 s remaining, not 6.0 s).
        clock.advance(4.0)
        hud._on_presence_tick()
        assert presence.state == STATE_IN_USE

        thread.exchange_updated.emit("ex-hud-ans")
        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_CLEARING

        # 4. Error HUD turn (non-cancelled) also wakes the panel from dormant
        clock.advance(4.0)
        hud._on_presence_tick()
        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT

        err_ctx = _ctx("ex-hud-err", "Failing HUD question", surface="hud")
        thread.add_prompt(err_ctx, "claude")
        thread.add_error(err_ctx, "CLI exited with status 1", "error")
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is False
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert not hud.reading_panel.isHidden()
        assert activate_calls["count"] == 0
        assert fake_win32["set_foreground_calls"] == []
    finally:
        hud.close()


@pytest.mark.medium
def test_summon_from_dormant_shows_rolled_down_full_opacity_focused_and_clamped(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    screen = _FakeScreen(0, 0, 1920, 1080)
    hud, presence, _clock, _thread, _pool, cfg = _step2_hud(
        tmp_path,
        roll_duration_ms=180,
        fade_duration_ms=220,
        screens=[screen],
    )
    try:
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert hud.reading_panel.isHidden()

        fake_win32["cursor_pos"] = (500, 400)
        hud.summon(previous_hwnd=0x4321)

        assert hud.isVisible()
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
        assert hud._has_focus is True
        assert not hud.reading_panel.isHidden()
        assert not hud.input_box.isHidden()
        assert hud.bar_alpha == pytest.approx(cfg.bar_alpha)
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        assert hud.outline_alpha == pytest.approx(1.0)
        assert hud.reading_panel.background_alpha == pytest.approx(cfg.panel_alpha)

        mon = (0, 0, 1920, 1080)
        total_h = cfg.bar_height + cfg.panel_height
        cx = (1920 - cfg.width) // 2
        cy = int(1080 * cfg.top_fraction)
        expected = hud_rect((cx, cy, cfg.width, total_h), mon, cfg.monitor_margin)
        assert (hud.x(), hud.y(), hud.width(), hud.height()) == expected
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_tick_timer_stopped_while_in_use_with_focus_and_while_dormant_without_pointer(
    app, tmp_path, fake_win32
):
    from PyQt6.QtCore import QEvent
    from src.hud_presence import STATE_CLEARING, STATE_DORMANT, STATE_IN_USE

    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        # Dormant with no pointer -> stopped
        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()

        # Summon -> in_use with focus -> stopped
        hud.summon(previous_hwnd=0x1111)
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
        assert not hud.presence_timer.isActive()

        # Escape -> focus_out -> clearing -> timer running
        hud.on_escape()
        assert presence.state == STATE_CLEARING
        assert hud.presence_timer.isActive()

        # Decay all the way to dormant -> timer stopped again
        clock.advance(4.0)
        hud._on_presence_tick()
        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()

        # Pointer enter in dormant -> timer starts; pointer leave -> timer stops
        enter_ev = QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(620.0, 250.0))
        hud.enterEvent(enter_ev)
        assert hud.presence_timer.isActive()

        fake_win32["cursor_pos"] = (10, 10)
        hud.leaveEvent(QEvent(QEvent.Type.Leave))
        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_roll_down_near_bottom_of_monitor_moves_window_up_via_hud_rect(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    screen = _FakeScreen(0, 0, 1920, 1080)
    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path, screens=[screen])
    try:
        # Position dormant bar near bottom of 1920x1080 monitor so full height (434) won't fit below
        hud.move(600, 950)
        hud.show()
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height

        # Hover wake rolls the panel down and clamps y up via hud_rect
        fake_win32["cursor_pos"] = (610, 960)
        enter_ev = QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(610.0, 960.0))
        hud.enterEvent(enter_ev)
        clock.advance(0.5)
        hud._on_presence_tick()

        assert presence.state == STATE_IN_USE
        expected = hud_rect(
            (600, 950, cfg.width, cfg.bar_height + cfg.panel_height),
            (0, 0, 1920, 1080),
            cfg.monitor_margin,
        )
        assert (hud.x(), hud.y(), hud.width(), hud.height()) == expected
        assert hud.y() == 1080 - cfg.monitor_margin - (cfg.bar_height + cfg.panel_height)
    finally:
        hud.close()


@pytest.mark.medium
def test_close_hud_stops_tick_timer_and_running_animations(app, tmp_path, fake_win32):
    from PyQt6.QtCore import QPropertyAnimation, QVariantAnimation

    hud, presence, _clock, _thread, _pool, _cfg = _step2_hud(
        tmp_path,
        roll_duration_ms=200,
        fade_duration_ms=200,
    )
    try:
        hud.summon(previous_hwnd=0x9999)
        assert hud.isVisible()

        # Trigger focus_out + roll_up animation so timer and animations are active
        hud.on_escape()
        assert hud.presence_timer.isActive()
        assert hud.fade_animation.state() == QVariantAnimation.State.Running

        hud.roll_animation.setDuration(200)
        hud.roll_animation.setStartValue(hud.height())
        hud.roll_animation.setEndValue(hud.config.bar_height)
        hud.roll_animation.start()
        assert hud.roll_animation.state() == QPropertyAnimation.State.Running

        hud.close_hud()
        assert not hud.isVisible()
        assert not hud.presence_timer.isActive()
        assert hud.fade_animation.state() == QVariantAnimation.State.Stopped
        assert hud.roll_animation.state() == QPropertyAnimation.State.Stopped
    finally:
        hud.close()


def test_hud_window_docstring_names_double_tap_ctrl_alt_space():
    doc = HudWindow.__doc__ or ""
    assert "Ctrl+Alt+Space" in doc
    assert "Ctrl+Shift+Space" not in doc


@pytest.mark.medium
def test_wm_activate_drives_focus_in_and_focus_out_on_presence(
    app, tmp_path, fake_win32
):
    import ctypes
    import ctypes.wintypes
    from src.hud_presence import STATE_CLEARING, STATE_DORMANT, STATE_IN_USE

    hud, presence, _clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()
        assert presence.state == STATE_DORMANT

        # WM_ACTIVATE active (wParam=1) wakes HUD to in_use with focus and updates previous_hwnd
        msg_active = ctypes.wintypes.MSG()
        msg_active.message = WM_ACTIVATE
        msg_active.wParam = 1
        msg_active.lParam = 0x7654
        hud.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg_active))

        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
        assert hud.previous_hwnd == 0x7654
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert not hud.reading_panel.isHidden()
        assert not hud.presence_timer.isActive()

        # WM_ACTIVATE inactive (wParam=WA_INACTIVE) transitions to clearing and starts tick timer
        msg_inactive = ctypes.wintypes.MSG()
        msg_inactive.message = WM_ACTIVATE
        msg_inactive.wParam = WA_INACTIVE
        msg_inactive.lParam = 0x7654
        hud.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg_inactive))

        assert presence.state == STATE_CLEARING
        assert presence.has_focus is False
        assert hud.panel_alpha == pytest.approx(0.0)
        assert hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_summon_from_minimized_restores_presence_and_clears_unread(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_IN_USE, STATE_MINIMIZED

    hud, presence, _clock, thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud._drive_presence(presence.minimize)
        assert presence.state == STATE_MINIMIZED

        # HUD answer while minimized sets unread
        ctx = _ctx("ex-min-1", "Question while minimized", surface="hud")
        thread.add_prompt(ctx, "claude")
        thread.add_reply(ctx, "Answer while minimized", shown_on="panel", duration_sec=0.5)
        assert presence.state == STATE_MINIMIZED
        assert presence.unread is True

        # Summon calls restore(), clears unread, and shows HUD rolled down at full opacity
        hud.summon(previous_hwnd=0xABCD)
        assert hud.isVisible()
        assert presence.state == STATE_IN_USE
        assert presence.unread is False
        assert presence.has_focus is True
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert not hud.reading_panel.isHidden()
        assert hud.bar_alpha == pytest.approx(cfg.bar_alpha)
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
    finally:
        hud.close()


# ---- Pointer watch: a stale pointer cannot hold the HUD awake ----------------
#
# Qt sends no leave event when the cursor exits a layered window through fully transparent
# pixels, so these tests move the faked cursor outside WITHOUT sending any Qt event.

_HUD_POS = (610, 237)  # frame is 610..1309 x 237..(237 + height - 1) at the default width
_CURSOR_INSIDE = (700, 260)  # on the top bar, so inside the frame rolled up or rolled down
_CURSOR_OUTSIDE = (50, 50)


def _enter_event_at(hud, cursor: tuple[int, int]) -> QEnterEvent:
    local = QPointF(float(cursor[0] - hud.x()), float(cursor[1] - hud.y()))
    return QEnterEvent(local, local, QPointF(float(cursor[0]), float(cursor[1])))


def _send_wm_activate(hud, wparam: int, lparam: int = 0x7654) -> None:
    import ctypes
    import ctypes.wintypes

    msg = ctypes.wintypes.MSG()
    msg.message = WM_ACTIVATE
    msg.wParam = wparam
    msg.lParam = lparam
    hud.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg))


def _hover_woken_hud(hud, presence, clock, fake_win32) -> None:
    """Shows `hud` at `_HUD_POS` and wakes it by hover: in_use, no focus, pointer inside."""
    from src.hud_presence import STATE_IN_USE

    hud.move(*_HUD_POS)
    hud.show()
    fake_win32["cursor_pos"] = _CURSOR_INSIDE
    hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
    clock.advance(0.5)
    hud._on_presence_tick()
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is False
    assert presence.has_pointer is True


@pytest.mark.medium
def test_stale_pointer_in_clearing_is_dropped_on_tick_and_decay_continues(
    app, tmp_path, fake_win32
):
    from PyQt6.QtCore import QEvent
    from src.hud_presence import (
        STATE_CLEARING,
        STATE_DORMANT,
        STATE_IN_USE,
        STATE_ROLLED_UP,
    )

    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        # clearing with no focus and no pointer (summoned, then Esc with the cursor elsewhere)
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        hud.on_escape()
        assert presence.state == STATE_CLEARING
        assert presence.has_focus is False
        assert presence.has_pointer is False
        assert hud.panel_alpha == pytest.approx(0.0)

        # 1. The cursor crosses a text glyph -> enter
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert presence.has_pointer is True

        # 2. It moves onto a transparent gap, still inside the frame -> the leave is ignored
        hud.leaveEvent(QEvent(QEvent.Type.Leave))
        assert presence.has_pointer is True
        assert presence.state == STATE_CLEARING
        assert hud.presence_timer.isActive()

        # 3. It leaves the frame through transparent pixels: Qt sends nothing
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE

        # 4. The tick at the hover-wake time drops the stale pointer instead of waking the HUD
        clock.advance(0.5)
        hud._on_presence_tick()
        assert presence.has_pointer is False
        assert presence.state != STATE_IN_USE
        assert presence.state == STATE_CLEARING
        assert hud.panel_alpha == pytest.approx(0.0)
        assert hud.presence_timer.isActive()

        # The decay then runs to the end
        clock.advance(4.0)
        hud._on_presence_tick()
        assert presence.state == STATE_ROLLED_UP
        assert hud.height() == cfg.bar_height
        assert hud.presence_timer.isActive()

        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_stale_pointer_in_hover_woken_in_use_starts_decay_on_next_tick(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_CLEARING, STATE_DORMANT, STATE_ROLLED_UP

    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        _hover_woken_hud(hud, presence, clock, fake_win32)
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        # Pointer watch: the timer keeps polling the real cursor while the pointer is inside
        assert presence.needs_tick() is False
        assert hud.presence_timer.isActive()

        # The cursor leaves through transparent pixels: no Qt event at all
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE

        # One tick -> the HUD leaves in_use and starts to decay
        hud._on_presence_tick()
        assert presence.has_pointer is False
        assert presence.state == STATE_CLEARING
        assert hud.panel_alpha == pytest.approx(0.0)
        assert hud.presence_timer.isActive()

        clock.advance(4.0)
        hud._on_presence_tick()
        assert presence.state == STATE_ROLLED_UP
        assert hud.presence_timer.isActive()

        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_focus_lost_via_wm_activate_with_stale_pointer_starts_decay(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_CLEARING, STATE_IN_USE

    hud, presence, _clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(*_HUD_POS)
        hud.show()

        # in_use with focus and the pointer inside
        _send_wm_activate(hud, 1)
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
        assert presence.has_pointer is True

        # The cursor leaves through transparent pixels (no Qt event), then another app is clicked
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        fake_win32["set_foreground_calls"].clear()
        _send_wm_activate(hud, WA_INACTIVE)

        assert presence.has_focus is False
        assert presence.has_pointer is False
        assert presence.state == STATE_CLEARING
        assert hud.panel_alpha == pytest.approx(0.0)
        assert hud.height() == cfg.bar_height + cfg.panel_height
        assert hud.presence_timer.isActive()
        assert fake_win32["set_foreground_calls"] == []
    finally:
        hud.close()


@pytest.mark.medium
def test_focus_lost_via_wm_activate_with_pointer_really_inside_stays_in_use(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_IN_USE

    hud, presence, _clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(*_HUD_POS)
        hud.show()
        _send_wm_activate(hud, 1)
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))

        # Focus goes elsewhere while the cursor still rests on the HUD -> it stays awake
        _send_wm_activate(hud, WA_INACTIVE)
        assert presence.has_focus is False
        assert presence.has_pointer is True
        assert presence.state == STATE_IN_USE
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        assert hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_real_hover_is_not_disturbed_by_the_pointer_watch(
    app, tmp_path, fake_win32, monkeypatch
):
    from src.hud_presence import STATE_IN_USE

    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        activate_calls = {"count": 0}
        monkeypatch.setattr(
            hud,
            "activateWindow",
            lambda: activate_calls.__setitem__("count", activate_calls["count"] + 1),
        )
        raise_calls = {"count": 0}
        monkeypatch.setattr(
            hud,
            "raise_",
            lambda: raise_calls.__setitem__("count", raise_calls["count"] + 1),
        )
        _hover_woken_hud(hud, presence, clock, fake_win32)
        fake_win32["set_foreground_calls"].clear()
        full_h = cfg.bar_height + cfg.panel_height

        # The cursor rests on the HUD for a long time: every tick sees it inside
        for _ in range(200):
            clock.advance(30.0)
            hud._on_presence_tick()
            assert presence.state == STATE_IN_USE
            assert presence.has_pointer is True

        assert hud.height() == full_h
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        assert hud.presence_timer.isActive()
        assert activate_calls["count"] == 0
        assert raise_calls["count"] == 0
        assert fake_win32["set_foreground_calls"] == []
    finally:
        hud.close()


@pytest.mark.medium
def test_tick_keeps_the_pointer_while_a_drag_or_resize_is_in_progress(
    app, tmp_path, fake_win32, monkeypatch
):
    from src.hud_presence import STATE_CLEARING, STATE_IN_USE

    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        _hover_woken_hud(hud, presence, clock, fake_win32)

        leave_calls = {"count": 0}
        real_pointer_leave = presence.pointer_leave

        def _counting_pointer_leave() -> bool:
            leave_calls["count"] += 1
            return real_pointer_leave()

        monkeypatch.setattr(presence, "pointer_leave", _counting_pointer_leave)

        # Dragging: the cursor can run ahead of the frame, the pointer must be kept
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud._dragging = True
        clock.advance(1.0)
        hud._on_presence_tick()
        assert leave_calls["count"] == 0
        assert presence.has_pointer is True
        assert presence.state == STATE_IN_USE
        assert hud.presence_timer.isActive()

        # Resizing: same rule
        hud._dragging = False
        hud._resize_edge = "bottom_right"
        clock.advance(1.0)
        hud._on_presence_tick()
        assert leave_calls["count"] == 0
        assert presence.has_pointer is True
        assert presence.state == STATE_IN_USE
        assert hud.presence_timer.isActive()

        # The interaction ends with the cursor still outside -> the next tick drops the pointer
        hud._resize_edge = None
        hud._on_presence_tick()
        assert leave_calls["count"] == 1
        assert presence.has_pointer is False
        assert presence.state == STATE_CLEARING
    finally:
        hud.close()


@pytest.mark.medium
def test_presence_timer_rules_with_the_pointer_watch(app, tmp_path, fake_win32):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE, STATE_MINIMIZED

    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        # Dormant, shown, no pointer -> stopped
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.move(*_HUD_POS)
        hud.show()
        assert presence.state == STATE_DORMANT
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()

        # In use with focus and no pointer -> stopped
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()

        # In use with focus and the pointer inside -> running (pointer watch)
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert presence.has_pointer is True
        assert presence.needs_tick() is False
        assert hud.presence_timer.isActive()

        # Hidden with the pointer still believed inside -> stopped; shown again -> running
        hud.hide()
        assert presence.has_pointer is True
        assert not hud.presence_timer.isActive()
        hud.show()
        assert hud.presence_timer.isActive()

        # Minimized -> the pointer is forgotten and the timer stays stopped, even on hover
        hud.minimize_hud()
        assert presence.state == STATE_MINIMIZED
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()
        fake_win32["cursor_pos"] = (hud.x() + 5, hud.y() + 5)
        hud.enterEvent(_enter_event_at(hud, fake_win32["cursor_pos"]))
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()

        # Restored with the pointer inside, then close_hud() -> hidden, dormant, stopped
        hud.restore_hud()
        hud.move(*_HUD_POS)
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert hud.presence_timer.isActive()
        hud.close_hud()
        assert not hud.isVisible()
        assert presence.state == STATE_DORMANT
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_cursor_enters_during_clearing_without_qt_enter_event_acquires_pointer_and_pauses_decay(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_CLEARING, STATE_IN_USE

    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(*_HUD_POS)
        hud.show()
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        hud.on_escape()
        assert presence.state == STATE_CLEARING
        assert presence.has_pointer is False
        assert hud.presence_timer.isActive()

        # Cursor moves inside without Qt enterEvent (e.g. over transparent panel gap)
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        assert hud._is_cursor_inside() is True

        # First tick syncs pointer: acquires pointer and pauses decay countdown
        clock.advance(0.1)
        hud._on_presence_tick()
        assert presence.has_pointer is True
        assert presence.state == STATE_CLEARING

        # Hovering for wake_hover_sec wakes HUD to STATE_IN_USE
        clock.advance(float(cfg.wake_hover_sec))
        hud._on_presence_tick()
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True
    finally:
        hud.close()


@pytest.mark.medium
def test_summon_under_cursor_acquires_pointer_and_does_not_decay_on_focus_loss(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        # Move cursor to a location where HUD will be positioned
        fake_win32["cursor_pos"] = (650, 260)
        hud.move(610, 237)
        assert presence.state == STATE_DORMANT
        assert presence.has_pointer is False

        # Summon HUD under cursor
        hud.summon(previous_hwnd=0x1111)
        app.processEvents()

        assert hud._is_cursor_inside() is True
        assert presence.has_focus is True
        assert presence.has_pointer is True

        # Focus is released via on_escape()
        hud.on_escape()

        # HUD does not decay because pointer is inside
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True
    finally:
        hud.close()


# ---- A closing or hidden HUD never acquires the pointer (#062 fix round, item 1) ----
#
# Windows sends WM_ACTIVATE(WA_INACTIVE) to a focused window in the middle of hide(), while
# isVisible() is still True. These tests deliver that message by hand, so they do not depend
# on the test window getting real OS focus.


def _deliver_inactive_before_hide(hud, monkeypatch) -> dict:
    """Makes `hud.hide()` deliver the inactive WM_ACTIVATE first, as Windows does on a real hide."""
    seen = {"count": 0, "visible": None, "has_pointer_after": None}
    real_hide = hud.hide

    def _hide_like_windows() -> None:
        seen["count"] += 1
        seen["visible"] = hud.isVisible()
        _send_wm_activate(hud, WA_INACTIVE)
        seen["has_pointer_after"] = hud.presence.has_pointer
        real_hide()

    monkeypatch.setattr(hud, "hide", _hide_like_windows)
    return seen


@pytest.mark.medium
def test_close_hud_forgets_the_pointer_when_windows_deactivates_during_the_hide(
    app, tmp_path, fake_win32, monkeypatch
):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, _clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert hud._is_cursor_inside() is True
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True
        assert hud.presence_timer.isActive()

        seen = _deliver_inactive_before_hide(hud, monkeypatch)
        hud.close_hud()

        # The message really arrived mid-close, while the window still counted as visible
        assert seen["count"] == 1
        assert seen["visible"] is True
        assert seen["has_pointer_after"] is False
        assert not hud.isVisible()
        assert presence.has_pointer is False
        assert presence.has_focus is False
        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_inactive_wm_activate_or_enter_after_close_hud_changes_nothing(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_DORMANT

    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert presence.has_pointer is True

        hud.close_hud()
        assert not hud.isVisible()
        assert presence.has_pointer is False
        assert presence.state == STATE_DORMANT
        view_after_close = presence.view

        # The cursor still rests where the HUD was: a late inactive message, a late Qt enter
        # event and a direct pointer check all leave the hidden HUD alone
        assert hud._is_cursor_inside() is True
        _send_wm_activate(hud, WA_INACTIVE)
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert hud._sync_pointer() is False
        clock.advance(10.0)

        assert presence.has_pointer is False
        assert presence.has_focus is False
        assert presence.state == STATE_DORMANT
        assert presence.view == view_after_close
        assert presence.needs_tick() is False
        assert not hud.isVisible()
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_plain_hide_and_close_never_acquire_the_pointer(app, tmp_path, fake_win32, monkeypatch):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, _clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        # A hidden HUD (never shown) under the cursor: no pointer from an enter or a check
        hud.move(*_HUD_POS)
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        assert not hud.isVisible()
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert hud._sync_pointer() is False
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()

        # close(): closeEvent resets presence, then Qt hides the window and Windows deactivates it
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is False
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.close()
        _send_wm_activate(hud, WA_INACTIVE)
        assert not hud.isVisible()
        assert presence.has_pointer is False
        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()

        # Shown again, the HUD acquires the pointer as before (the guard ends with the show)
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert hud.isVisible()
        assert presence.has_pointer is True
        assert hud.presence_timer.isActive()

        # A plain show() ends the guard as well: showEvent clears it, with no summon involved
        hud.close_hud()
        assert presence.has_pointer is False
        hud.show()
        assert hud.isVisible()
        assert hud._closing is False
        assert presence.state == STATE_DORMANT
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert presence.has_pointer is True
        assert hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_a_stale_pointer_can_still_be_dropped_while_the_hud_is_hidden(
    app, tmp_path, fake_win32
):
    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        _hover_woken_hud(hud, presence, clock, fake_win32)

        # Hidden with the pointer still believed inside, then the cursor moves away
        hud.hide()
        assert presence.has_pointer is True
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE

        # Dropping is always allowed; acquiring again while hidden is not
        assert hud._sync_pointer() is True
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        assert hud._sync_pointer() is False
        assert presence.has_pointer is False
    finally:
        hud.close()


_WM_SHOWWINDOW = 0x0018


def _inject_inactive_inside_real_hide(hud) -> dict:
    """
    Wraps `hud.nativeEvent` so that, once armed, the WM_SHOWWINDOW that Windows sends
    synchronously inside a real `hide()` is preceded by a WM_ACTIVATE(WA_INACTIVE), the message
    a focused window gets at that point. Records Qt's visibility flags at that moment. This is
    the real mid-hide state, and it does not depend on the test window having OS focus.
    """
    import ctypes
    import ctypes.wintypes

    seen = {"armed": False, "fired": 0, "states": [], "has_pointer_after": None}
    class_native_event = type(hud).nativeEvent

    def _native_event(event_type, message):
        if seen["armed"] and seen["fired"] == 0:
            try:
                code = int(ctypes.wintypes.MSG.from_address(int(message)).message)
            except Exception:
                code = 0
            if code == _WM_SHOWWINDOW:
                seen["fired"] += 1
                seen["states"].append((hud.isVisible(), hud.isHidden(), hud._closing))
                fake = ctypes.wintypes.MSG()
                fake.message = WM_ACTIVATE
                fake.wParam = WA_INACTIVE
                fake.lParam = 0x7654
                class_native_event(hud, b"windows_generic_MSG", ctypes.addressof(fake))
                seen["has_pointer_after"] = hud.presence.has_pointer
        return class_native_event(hud, event_type, message)

    hud.nativeEvent = _native_event
    return seen


@pytest.mark.medium
def test_plain_hide_does_not_acquire_the_pointer_in_the_real_mid_hide_state(
    app, tmp_path, fake_win32
):
    """
    A plain `hide()` (no `close_hud()`, so `_closing` is False): mid-hide `isVisible()` is still
    True, and only the `not isHidden()` check in `_can_acquire_pointer()` stops the inactive
    message from acquiring the pointer of a HUD that is going away.
    """
    hud, presence, _clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert presence.has_pointer is False
        fake_win32["cursor_pos"] = _CURSOR_INSIDE  # the cursor moved in, no Qt enter event yet
        assert hud._is_cursor_inside() is True

        seen = _inject_inactive_inside_real_hide(hud)
        seen["armed"] = True
        hud.hide()
        seen["armed"] = False

        # The message really arrived inside the hide: still visible, already hidden, not closing
        assert seen["fired"] == 1
        assert seen["states"] == [(True, True, False)]
        assert seen["has_pointer_after"] is False
        assert not hud.isVisible()
        assert presence.has_pointer is False
        assert not hud.presence_timer.isActive()
    finally:
        hud.__dict__.pop("nativeEvent", None)
        hud.close()


# ---- Close-state guards (#062 fix step: review nits N1 and N2) ----


@pytest.mark.medium
@pytest.mark.parametrize("reopen", ["summon", "restore_hud"])
def test_close_event_without_a_hide_does_not_leave_the_hud_closing(
    app, tmp_path, fake_win32, reopen
):
    """`_closing` is cleared by `showEvent`; a close that never hid the window sends none."""
    from PyQt6.QtGui import QCloseEvent
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is False

        # A closeEvent that is not followed by a hide: the window is still on screen
        hud.closeEvent(QCloseEvent())
        assert hud.isVisible()
        assert presence.state == STATE_DORMANT

        # `show()` on a visible window sends no showEvent; the summon (or the restore) under
        # the cursor acquires the pointer all the same
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.show()
        if reopen == "summon":
            hud.summon(previous_hwnd=0x1111)
        else:
            hud.restore_hud()
        hud.move(*_HUD_POS)
        assert hud.isVisible()
        assert hud._closing is False
        assert hud._is_cursor_inside() is True
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
        assert presence.has_pointer is True
        assert hud.presence_timer.isActive()

        # ... so losing focus with the cursor resting on the HUD does not start the decay
        hud.on_escape()
        clock.advance(30.0)
        hud._on_presence_tick()
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True
    finally:
        hud.close()


@pytest.mark.medium
def test_a_refused_close_event_does_not_leave_the_hud_closing(
    app, tmp_path, fake_win32, monkeypatch
):
    from PyQt6.QtGui import QCloseEvent
    from PyQt6.QtWidgets import QWidget

    hud, presence, _clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)

        # An accepted close keeps the guard until the next show, summon or restore
        accepted = QCloseEvent()
        hud.closeEvent(accepted)
        assert accepted.isAccepted()
        assert hud._closing is True
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert hud._closing is False

        # A refused one does not: nothing hides the window, so nothing would clear it
        refused = QCloseEvent()
        with monkeypatch.context() as patch:
            patch.setattr(QWidget, "closeEvent", lambda _self, event: event.ignore())
            hud.closeEvent(refused)
        assert not refused.isAccepted()
        assert hud.isVisible()
        assert hud._closing is False

        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert presence.has_pointer is True
        assert hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_active_wm_activate_does_not_wake_a_closed_hud(app, tmp_path, fake_win32):
    from PyQt6.QtGui import QCloseEvent
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, _clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        hud.enterEvent(_enter_event_at(hud, _CURSOR_INSIDE))
        assert presence.state == STATE_IN_USE
        assert presence.has_pointer is True

        hud.close_hud()
        assert not hud.isVisible()
        view_after_close = presence.view

        # A late activation message on the hidden HUD: no focus, no wake, no timer. The
        # previous-window bookkeeping still runs.
        _send_wm_activate(hud, 1, lparam=0x2468)
        assert presence.state == STATE_DORMANT
        assert presence.has_focus is False
        assert presence.has_pointer is False
        assert presence.view == view_after_close
        assert hud._has_focus is False
        assert hud.previous_hwnd == 0x2468
        assert not hud.isVisible()
        assert hud.height() == cfg.bar_height
        assert not hud.presence_timer.isActive()

        # The same message while the HUD is closing but not hidden yet
        hud.show()
        hud.closeEvent(QCloseEvent())
        assert hud.isVisible() and hud._closing is True
        _send_wm_activate(hud, 1)
        assert presence.state == STATE_DORMANT
        assert presence.has_focus is False
        assert hud._has_focus is False
        hud.hide()
        assert not hud.presence_timer.isActive()

        # A summon still gives focus: it does so itself, not through the message
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert hud.isVisible()
        assert hud._closing is False
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
        assert hud._has_focus is True
        assert presence.has_pointer is True
        assert hud.height() == cfg.bar_height + cfg.panel_height

        # ... and once shown again, an activation message wakes the HUD as before
        hud.on_escape()
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud._on_presence_tick()
        assert presence.has_focus is False
        _send_wm_activate(hud, 1)
        assert presence.state == STATE_IN_USE
        assert presence.has_focus is True
    finally:
        hud.close()



# ---------------------------------------------------------------------------
# Part 4: Step 3 (H3) — Drag, resize, pin and minimize
# ---------------------------------------------------------------------------


def _mouse_press(widget, x: float, y: float, button=Qt.MouseButton.LeftButton) -> QMouseEvent:
    gx = float(widget.x()) + float(x)
    gy = float(widget.y()) + float(y)
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(float(x), float(y)),
        QPointF(gx, gy),
        button,
        button,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mousePressEvent(ev)
    return ev


def _mouse_move_global(
    widget,
    gx: float,
    gy: float,
    buttons=Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    lx = float(gx) - float(widget.x())
    ly = float(gy) - float(widget.y())
    ev = QMouseEvent(
        QMouseEvent.Type.MouseMove,
        QPointF(lx, ly),
        QPointF(float(gx), float(gy)),
        Qt.MouseButton.NoButton,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mouseMoveEvent(ev)
    return ev


def _mouse_release_global(
    widget,
    gx: float,
    gy: float,
    button=Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    lx = float(gx) - float(widget.x())
    ly = float(gy) - float(widget.y())
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(lx, ly),
        QPointF(float(gx), float(gy)),
        button,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mouseReleaseEvent(ev)
    return ev


@pytest.mark.medium
def test_hud_drag_moves_clamps_ignores_controls_and_saves_only_when_pinned(
    app, tmp_path, fake_win32
):
    from src.hud_presence import load_hud_state

    state_file = tmp_path / "hud.json"
    hud, _presence, _clock, _thread, _pool, cfg = _step2_hud(
        tmp_path,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(previous_hwnd=0x1111)
        hud.move(400, 200)
        start_pos = (hud.x(), hud.y())

        # 1. Press on input_box or a button in the top bar does NOT start a drag
        hud.container.layout().activate()
        hud.top_bar.layout().activate()
        in_pt = hud.input_box.mapTo(hud, hud.input_box.rect().center())
        _mouse_press(hud, in_pt.x(), in_pt.y())
        assert hud._dragging is False
        _mouse_move_global(hud, hud.x() + in_pt.x() + 120, hud.y() + in_pt.y() + 80)
        assert (hud.x(), hud.y()) == start_pos

        close_pt = hud.close_button.mapTo(hud, hud.close_button.rect().center())
        _mouse_press(hud, close_pt.x(), close_pt.y())
        assert hud._dragging is False

        pin_pt = hud.pin_button.mapTo(hud, hud.pin_button.rect().center())
        _mouse_press(hud, pin_pt.x(), pin_pt.y())
        assert hud._dragging is False

        min_pt = hud.minimize_button.mapTo(hud, hud.minimize_button.rect().center())
        _mouse_press(hud, min_pt.x(), min_pt.y())
        assert hud._dragging is False

        # 2. Press on empty bar area (top margin y=3) while unpinned drags the window,
        # clamps with hud_rect on release, and does NOT save position to hud.json
        assert hud.pinned is False
        _mouse_press(hud, 200, 3)
        assert hud._dragging is True
        # Move far off top-left of monitor (-300, -150)
        _mouse_move_global(hud, -100, -147)
        assert (hud.x(), hud.y()) == (-300, -150)

        _mouse_release_global(hud, -100, -147)
        assert hud._dragging is False
        clamped = hud_rect(
            (-300, -150, hud.width(), hud.height()),
            (0, 0, 1920, 1080),
            cfg.monitor_margin,
        )
        assert (hud.x(), hud.y(), hud.width(), hud.height()) == clamped
        assert (hud.x(), hud.y()) == (cfg.monitor_margin, cfg.monitor_margin)
        assert not state_file.exists()

        # 3. Pin the HUD, then drag to a new position -> saves the clamped position to hud.json
        hud.set_pinned(True)
        assert hud.pinned is True
        assert hud.pin_button.isChecked() is True
        assert hud.pin_button.toolTip() == "Unpin"

        _mouse_press(hud, 200, 3)
        # Move to (520, 260) -> global (720, 263)
        _mouse_move_global(hud, 720, 263)
        _mouse_release_global(hud, 720, 263)
        assert (hud.x(), hud.y()) == (520, 260)

        saved = load_hud_state(state_file)
        assert saved.pinned is True
        assert (saved.x, saved.y) == (520, 260)
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_resize_from_bottom_right_clamps_min_and_max_saves_size_and_refuses_when_rolled_up(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_ROLLED_UP, load_hud_state

    state_file = tmp_path / "hud.json"
    hud, presence, clock, _thread, _pool, cfg = _step2_hud(
        tmp_path,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(previous_hwnd=0x2222)
        hud.move(300, 150)
        w0, h0 = hud.width(), hud.height()
        assert (w0, h0) == (cfg.width, cfg.bar_height + cfg.panel_height)

        # Hover over resize edges changes cursor shape without activating
        _mouse_move_global(hud, hud.x() + w0 - 2, hud.y() + h0 - 2, buttons=Qt.MouseButton.NoButton)
        assert hud.cursor().shape() == Qt.CursorShape.SizeFDiagCursor
        _mouse_move_global(hud, hud.x() + 2, hud.y() + h0 - 2, buttons=Qt.MouseButton.NoButton)
        assert hud.cursor().shape() == Qt.CursorShape.SizeBDiagCursor
        _mouse_move_global(hud, hud.x() + 2, hud.y() + cfg.bar_height + 40, buttons=Qt.MouseButton.NoButton)
        assert hud.cursor().shape() == Qt.CursorShape.SizeHorCursor
        _mouse_move_global(hud, hud.x() + w0 // 2, hud.y() + h0 - 2, buttons=Qt.MouseButton.NoButton)
        assert hud.cursor().shape() == Qt.CursorShape.SizeVerCursor

        # 1. Resize larger from bottom-right corner (+120 width, +90 height) while unpinned
        _mouse_press(hud, w0 - 2, h0 - 2)
        assert hud._resize_edge == "bottom_right"
        gx_start = hud.x() + w0 - 2
        gy_start = hud.y() + h0 - 2
        _mouse_move_global(hud, gx_start + 120, gy_start + 90)
        _mouse_release_global(hud, gx_start + 120, gy_start + 90)

        assert hud.width() == w0 + 120
        assert hud.height() == h0 + 90
        expected_panel_h = (h0 + 90) - cfg.bar_height
        assert hud._panel_height == expected_panel_h

        # Saved to hud.json even though unpinned (decision 9)
        saved = load_hud_state(state_file)
        assert saved.pinned is False
        assert saved.width == w0 + 120
        assert saved.panel_height == expected_panel_h

        # 2. Shrink past minimum -> stops at min_width by bar_height + min_panel_height
        w1, h1 = hud.width(), hud.height()
        _mouse_press(hud, w1 - 2, h1 - 2)
        _mouse_move_global(hud, hud.x() + 50, hud.y() + 50)
        _mouse_release_global(hud, hud.x() + 50, hud.y() + 50)

        assert hud.width() == cfg.min_width
        assert hud.height() == cfg.bar_height + cfg.min_panel_height
        assert hud._panel_height == cfg.min_panel_height
        saved_min = load_hud_state(state_file)
        assert saved_min.width == cfg.min_width
        assert saved_min.panel_height == cfg.min_panel_height

        # 3. Grow to a custom size (640 x (54 + 310)), then decay to rolled_up ->
        # resize is refused while rolled up, and rolling back down uses the new panel height (310)
        w2, h2 = hud.width(), hud.height()
        _mouse_press(hud, w2 - 2, h2 - 2)
        _mouse_move_global(
            hud,
            hud.x() + w2 - 2 + (640 - w2),
            hud.y() + h2 - 2 + ((cfg.bar_height + 310) - h2),
        )
        _mouse_release_global(
            hud,
            hud.x() + w2 - 2 + (640 - w2),
            hud.y() + h2 - 2 + ((cfg.bar_height + 310) - h2),
        )
        assert (hud.width(), hud.height()) == (640, cfg.bar_height + 310)

        # Roll up via focus_out + 4.0 s
        hud.on_escape()
        clock.advance(4.0)
        hud._on_presence_tick()
        assert presence.state == STATE_ROLLED_UP
        assert hud.height() == cfg.bar_height

        # Attempt to resize at bottom-right while rolled up -> refused
        _mouse_press(hud, hud.width() - 2, hud.height() - 2)
        assert hud._resize_edge is None
        _mouse_move_global(hud, hud.x() + hud.width() + 200, hud.y() + hud.height() + 200)
        _mouse_release_global(hud, hud.x() + hud.width() + 200, hud.y() + hud.height() + 200)
        assert hud.height() == cfg.bar_height

        # Waking rolls down to the resized panel height (bar_height + 310)
        hud.summon(previous_hwnd=0x2222)
        assert (hud.width(), hud.height()) == (640, cfg.bar_height + 310)
    finally:
        hud.close()


@pytest.mark.medium
def test_pin_persists_position_for_next_hud_window_and_unpin_forgets_position(
    app, tmp_path, fake_win32
):
    from src.config import HudConfig
    from src.hud_presence import load_hud_state

    state_file = tmp_path / "hud.json"
    screen = _FakeScreen(0, 0, 1920, 1080)
    cfg = HudConfig(roll_duration_ms=0, fade_duration_ms=0, state_path=str(state_file))
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)

    hud1 = HudWindow(pool, thread, config=cfg, state_path=state_file, screens=[screen])
    try:
        assert hud1.pin_button.toolTip() == "Pin position"
        hud1.summon(previous_hwnd=0x1111)
        # Place near right edge so clamping is exercised on next startup
        hud1.move(1400, 320)
        hud1.pin_button.click()
        assert hud1.pinned is True
        assert hud1.pin_button.toolTip() == "Unpin"

        persisted = load_hud_state(state_file)
        assert persisted.pinned is True
        assert (persisted.x, persisted.y) == (1400, 320)
    finally:
        hud1.close()

    # Second HudWindow over the same state_path: first summon places at saved position, clamped by hud_rect
    hud2 = HudWindow(pool, thread, config=cfg, state_path=state_file, screens=[screen])
    try:
        assert hud2.pinned is True
        assert hud2.pin_button.isChecked() is True
        assert hud2.pin_button.toolTip() == "Unpin"

        fake_win32["cursor_pos"] = (200, 200)
        hud2.summon(previous_hwnd=0x2222)
        expected_pinned = hud_rect(
            (1400, 320, cfg.width, cfg.bar_height + cfg.panel_height),
            (0, 0, 1920, 1080),
            cfg.monitor_margin,
        )
        assert (hud2.x(), hud2.y(), hud2.width(), hud2.height()) == expected_pinned

        # Now unpin -> forgets x and y in hud.json
        hud2.pin_button.click()
        assert hud2.pinned is False
        assert hud2.pin_button.toolTip() == "Pin position"
        unpinned_state = load_hud_state(state_file)
        assert unpinned_state.pinned is False
        assert unpinned_state.x is None and unpinned_state.y is None
    finally:
        hud2.close()

    # Third HudWindow over the same state_path: unpinned -> placed as in H2 (centered at top_fraction)
    hud3 = HudWindow(pool, thread, config=cfg, state_path=state_file, screens=[screen])
    try:
        assert hud3.pinned is False
        fake_win32["cursor_pos"] = (500, 500)
        hud3.summon(previous_hwnd=0x3333)
        cx = (1920 - cfg.width) // 2
        cy = int(1080 * cfg.top_fraction)
        expected_h2 = hud_rect(
            (cx, cy, cfg.width, cfg.bar_height + cfg.panel_height),
            (0, 0, 1920, 1080),
            cfg.monitor_margin,
        )
        assert (hud3.x(), hud3.y(), hud3.width(), hud3.height()) == expected_h2
    finally:
        hud3.close()


@pytest.mark.medium
def test_saved_pinned_position_on_missing_monitor_lands_on_monitor_under_cursor(
    app, tmp_path, fake_win32
):
    from src.config import HudConfig
    from src.hud_presence import HudState, save_hud_state

    state_file = tmp_path / "hud.json"
    # Saved position was on a third monitor at x=4200, y=300 that is now disconnected
    save_hud_state(
        state_file,
        HudState(pinned=True, x=4200, y=300, width=650, panel_height=340),
    )

    screens = [
        _FakeScreen(0, 0, 1920, 1080),
        _FakeScreen(1920, 0, 1920, 1080),
    ]
    cfg = HudConfig(roll_duration_ms=0, fade_duration_ms=0, state_path=str(state_file))
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(pool, thread, config=cfg, state_path=state_file, screens=screens)
    try:
        # Faked cursor is on monitor 2 (1920..3840)
        fake_win32["cursor_pos"] = (2600, 500)
        hud.summon(previous_hwnd=0x4444)

        assert hud.width() == 650
        assert hud.height() == cfg.bar_height + 340
        # Must land on monitor 2 (under the faked cursor), NOT monitor 1 (rects[0])
        assert 1920 <= hud.x() < 3840
        assert hud.x() + hud.width() <= 3840 - cfg.monitor_margin
        assert 0 <= hud.y() < 1080
    finally:
        hud.close()


@pytest.mark.medium
def test_corrupt_hud_json_at_startup_uses_defaults_and_hud_opens(
    app, tmp_path, fake_win32
):
    from src.config import HudConfig
    from src.hud_presence import HudState, save_hud_state

    state_file = tmp_path / "hud.json"
    state_file.write_text("{not valid json!!!", encoding="utf-8")

    cfg = HudConfig(roll_duration_ms=0, fade_duration_ms=0, state_path=str(state_file))
    pool = _FakeEnginePool("claude")
    thread = Thread("frontline", run_async=False)
    hud = HudWindow(
        pool,
        thread,
        config=cfg,
        state_path=state_file,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        assert hud.pinned is False
        assert hud._hud_width == cfg.width
        assert hud._panel_height == cfg.panel_height

        hud.summon(previous_hwnd=0x5555)
        assert hud.isVisible()
        assert (hud.width(), hud.height()) == (cfg.width, cfg.bar_height + cfg.panel_height)
    finally:
        hud.close()

    # Undersized width and panel_height in hud.json are clamped by min_width and min_panel_height at startup
    save_hud_state(state_file, HudState(pinned=False, width=100, panel_height=40))
    hud_small = HudWindow(
        pool,
        thread,
        config=cfg,
        state_path=state_file,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        assert hud_small._hud_width == cfg.min_width
        assert hud_small._panel_height == cfg.min_panel_height
        hud_small.summon(previous_hwnd=0x5556)
        assert (hud_small.width(), hud_small.height()) == (
            cfg.min_width,
            cfg.bar_height + cfg.min_panel_height,
        )
    finally:
        hud_small.close()


@pytest.mark.medium
def test_minimize_icon_unread_dot_click_restore_summon_restore_and_no_hover_activation(
    app, tmp_path, fake_win32, monkeypatch
):
    from src.hud_presence import STATE_IN_USE, STATE_MINIMIZED

    stack = WindowStack(apply=lambda plan: None)
    stack.register("drawings", lambda: (101, True))
    stack.register("cursor", lambda: (103, True))

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path)
    hud.stack = stack
    stack.register("hud", lambda: (int(hud.winId()), hud.isVisible()))
    try:
        hud.summon(previous_hwnd=0x6666)
        hud.setGeometry(340, 180, 660, 420)
        hud._panel_height = 420 - int(cfg.bar_height)
        old_geom = (hud.x(), hud.y(), hud.width(), hud.height())

        # Click minimize button -> window becomes icon_size square at top-left, bar & panel hidden
        hud.minimize_button.click()
        assert presence.state == STATE_MINIMIZED
        assert (hud.x(), hud.y(), hud.width(), hud.height()) == (
            340,
            180,
            cfg.icon_size,
            cfg.icon_size,
        )
        assert hud.top_bar.isHidden()
        assert hud.reading_panel.isHidden()
        assert hud.unread_dot_visible is False

        # The icon is the same window: WindowStack "hud" layer still reports it visible
        hud_hwnd = int(hud.winId())
        assert hud.isVisible()
        plan_handles = [h for h, _after in stack.restack()]
        assert hud_hwnd in plan_handles

        # Hovering over the minimized icon never activates it and never restores it
        activate_calls = {"count": 0}
        real_activate = hud.activateWindow
        monkeypatch.setattr(
            hud,
            "activateWindow",
            lambda: (
                activate_calls.__setitem__("count", activate_calls["count"] + 1),
                real_activate(),
            ),
        )
        fake_win32["set_foreground_calls"].clear()

        enter_ev = QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(350.0, 190.0))
        hud.enterEvent(enter_ev)
        _mouse_move_global(hud, 355, 195, buttons=Qt.MouseButton.NoButton)
        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_MINIMIZED
        assert (hud.width(), hud.height()) == (cfg.icon_size, cfg.icon_size)
        assert activate_calls["count"] == 0
        assert fake_win32["set_foreground_calls"] == []

        # Answer to a HUD turn sets the unread dot on the icon
        img_before = hud.grab().toImage()
        dot_px_before = _pixel_at(img_before, cfg.icon_size - 9, 9)

        ctx = _ctx("ex-min-dot", "HUD prompt while minimized", surface="hud")
        thread.add_prompt(ctx, "claude")
        thread.add_reply(ctx, "Minimized answer", shown_on="panel", duration_sec=0.7)
        assert presence.state == STATE_MINIMIZED
        assert presence.unread is True
        assert hud.unread_dot_visible is True

        img_after = hud.grab().toImage()
        dot_px_after = _pixel_at(img_after, cfg.icon_size - 9, 9)
        assert dot_px_after != dot_px_before

        # Clicking the minimized icon restores the HUD: old geometry rolled down, unread cleared, input focused
        _mouse_press(hud, cfg.icon_size // 2, cfg.icon_size // 2)
        _mouse_release_global(hud, hud.x() + cfg.icon_size // 2, hud.y() + cfg.icon_size // 2)
        assert presence.state == STATE_IN_USE
        assert presence.unread is False
        assert hud.unread_dot_visible is False
        assert not hud.top_bar.isHidden()
        assert not hud.reading_panel.isHidden()
        assert (hud.x(), hud.y(), hud.width(), hud.height()) == old_geom
        assert activate_calls["count"] >= 1
        assert hud._has_focus is True

        # Minimize again, then double-tap hotkey (summon) also restores the old geometry rolled down
        hud.minimize_button.click()
        assert presence.state == STATE_MINIMIZED
        assert (hud.width(), hud.height()) == (cfg.icon_size, cfg.icon_size)

        hud.summon(previous_hwnd=0x7777)
        assert presence.state == STATE_IN_USE
        assert not hud.top_bar.isHidden()
        assert not hud.reading_panel.isHidden()
        assert (hud.x(), hud.y(), hud.width(), hud.height()) == old_geom
    finally:
        hud.close()


@pytest.mark.medium
def test_pinned_and_unpinned_produce_identical_presence_view_sequences(
    app, tmp_path, fake_win32
):
    from PyQt6.QtCore import QEvent
    from src.hud_presence import STATE_IN_USE

    def run_sequence(pinned: bool) -> list[hud_module.PresenceView]:
        sub_dir = tmp_path / ("pinned" if pinned else "unpinned")
        sub_dir.mkdir(parents=True, exist_ok=True)
        hud, presence, clock, thread, _pool, _cfg = _step2_hud(sub_dir)
        recorded: list[hud_module.PresenceView] = []
        try:
            hud.set_pinned(pinned)
            recorded.append(presence.view)

            hud.summon(previous_hwnd=0x1234)
            recorded.append(presence.view)

            hud.on_escape()
            recorded.append(presence.view)

            clock.advance(4.0)
            hud._on_presence_tick()
            recorded.append(presence.view)

            clock.advance(2.0)
            hud._on_presence_tick()
            recorded.append(presence.view)

            # The faked cursor is really on the HUD while hovering (the tick checks it)
            fake_win32["cursor_pos"] = (hud.x() + 10, hud.y() + 10)
            enter_ev = QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(10.0, 10.0))
            hud.enterEvent(enter_ev)
            clock.advance(0.5)
            hud._on_presence_tick()
            assert presence.state == STATE_IN_USE
            recorded.append(presence.view)

            fake_win32["cursor_pos"] = (-500, -500)
            hud.leaveEvent(QEvent(QEvent.Type.Leave))
            recorded.append(presence.view)

            ctx = _ctx("ex-seq-1", "Sequence question", surface="hud")
            thread.add_prompt(ctx, "claude")
            thread.add_reply(ctx, "Sequence answer", shown_on="panel", duration_sec=0.4)
            recorded.append(presence.view)

            hud.minimize_hud()
            recorded.append(presence.view)

            ctx2 = _ctx("ex-seq-2", "Second question", surface="hud")
            thread.add_prompt(ctx2, "claude")
            thread.add_reply(ctx2, "Second answer", shown_on="panel", duration_sec=0.4)
            recorded.append(presence.view)

            hud.restore_hud()
            recorded.append(presence.view)
            return recorded
        finally:
            hud.close()

    views_pinned = run_sequence(True)
    views_unpinned = run_sequence(False)
    assert views_pinned == views_unpinned


@pytest.mark.medium
def test_hidden_hud_does_not_run_presence_timer_before_show_or_after_close_hud(
    app, tmp_path, fake_win32
):
    import ctypes
    import ctypes.wintypes
    from src.hud_presence import STATE_DORMANT

    hud, presence, _clock, thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        # 1. Answered HUD exchange while HUD is hidden before show() does not wake or start timer
        ctx1 = _ctx("ex-hidden-1", "Question while hidden", surface="hud")
        thread.add_prompt(ctx1, "claude")
        thread.add_reply(ctx1, "Answer while hidden", shown_on="panel", duration_sec=0.5)

        assert not hud.isVisible()
        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()

        # 2. Summon HUD, close_hud(), then receive WM_ACTIVATE(WA_INACTIVE) -> stays dormant & timer stopped
        hud.summon(previous_hwnd=0x1234)
        assert hud.isVisible()
        hud.close_hud()
        assert not hud.isVisible()
        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()

        msg_inactive = ctypes.wintypes.MSG()
        msg_inactive.message = WM_ACTIVATE
        msg_inactive.wParam = WA_INACTIVE
        msg_inactive.lParam = 0x1234
        hud.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg_inactive))

        assert presence.state == STATE_DORMANT
        assert not hud.presence_timer.isActive()
    finally:
        hud.close()


@pytest.mark.medium
def test_summon_and_minimize_restore_during_inflight_roll_down_animation_use_full_height(
    app, tmp_path, fake_win32
):
    from PyQt6.QtCore import QPropertyAnimation, QVariantAnimation
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, clock, thread, _pool, cfg = _step2_hud(
        tmp_path,
        roll_duration_ms=180,
        fade_duration_ms=220,
    )
    try:
        hud.summon(previous_hwnd=0x1111)
        full_h = cfg.bar_height + cfg.panel_height
        assert hud.height() == full_h

        # Decay to dormant and finish roll-up at bar_height
        hud.on_escape()
        clock.advance(4.0)
        hud._on_presence_tick()
        hud.roll_animation.stop()
        hud._set_roll_height(cfg.bar_height)
        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT
        assert hud.height() == cfg.bar_height

        # Hover wake starts roll_animation rolling down from bar_height to full_h
        # (the faked cursor is really on the HUD while hovering: the tick checks it)
        cursor_before_hover = fake_win32["cursor_pos"]
        fake_win32["cursor_pos"] = (hud.x() + 10, hud.y() + 10)
        enter_ev = QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(620.0, 250.0))
        hud.enterEvent(enter_ev)
        clock.advance(0.5)
        hud._on_presence_tick()
        assert presence.state == STATE_IN_USE
        assert hud.roll_animation.state() == QPropertyAnimation.State.Running
        # The cursor moves away again (no Qt leave event), as before this test faked the cursor
        fake_win32["cursor_pos"] = cursor_before_hover

        # Simulate mid-animation height (150 px) and summon() -> snaps to full_h (not 150)
        hud._set_roll_height(150)
        assert hud.height() == 150
        hud.summon(previous_hwnd=0x1111)
        assert hud.height() == full_h
        assert hud.roll_animation.state() == QPropertyAnimation.State.Stopped

        # Decay to rolled_up again, then wake via answer so roll_animation is running
        hud.on_escape()
        clock.advance(4.0)
        hud._on_presence_tick()
        hud.roll_animation.stop()
        hud._set_roll_height(cfg.bar_height)

        ctx = _ctx("ex-anim-min", "Question", surface="hud")
        thread.add_prompt(ctx, "claude")
        thread.add_reply(ctx, "Answer", shown_on="panel", duration_sec=0.5)
        assert hud.roll_animation.state() == QPropertyAnimation.State.Running
        hud._set_roll_height(150)

        # minimize_hud() + restore_hud() mid-roll-down preserves full_h and snaps alphas immediately
        hud.minimize_hud()
        hud.restore_hud()
        assert hud.height() == full_h
        assert hud.fade_animation.state() == QVariantAnimation.State.Stopped
        assert hud.bar_alpha == pytest.approx(cfg.bar_alpha)
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        assert hud.outline_alpha == pytest.approx(1.0)
    finally:
        hud.close()


@pytest.mark.medium
def test_resize_right_and_bottom_past_monitor_edge_anchors_top_left(
    app, tmp_path, fake_win32
):
    hud, _presence, _clock, _thread, _pool, cfg = _step2_hud(
        tmp_path,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(previous_hwnd=0x2222)
        hud.move(1200, 600)
        w0, h0 = hud.width(), hud.height()

        _mouse_press(hud, w0 - 2, h0 - 2)
        _mouse_move_global(hud, hud.x() + w0 - 2 + 500, hud.y() + h0 - 2 + 500)
        _mouse_release_global(hud, hud.x() + w0 - 2 + 500, hud.y() + h0 - 2 + 500)

        assert (hud.x(), hud.y()) == (1200, 600)
        assert hud.x() + hud.width() == 1920 - cfg.monitor_margin
        assert hud.y() + hud.height() == 1080 - cfg.monitor_margin
    finally:
        hud.close()


@pytest.mark.medium
def test_resize_on_panel_right_edge_via_child_widget_event_delivery(
    app, tmp_path, fake_win32
):
    from PyQt6.QtCore import QPoint

    hud, _presence, _clock, thread, _pool, cfg = _step2_hud(
        tmp_path,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        for i in range(15):
            ctx = _ctx(f"ex-child-r-{i}", f"Prompt {i}", surface="hud", submitted_at=1000.0 + i)
            thread.add_prompt(ctx, "claude")
            thread.add_reply(ctx, f"Reply line 1 for {i}\n\nReply line 2 for {i}", shown_on="panel")

        hud.summon(previous_hwnd=0x3333)
        hud.move(300, 150)
        app.processEvents()

        w0, h0 = hud.width(), hud.height()
        local_pt = QPoint(w0 - 2, cfg.bar_height + 50)
        global_pt = hud.mapToGlobal(local_pt)
        target = hud.childAt(local_pt) or hud
        target_local = target.mapFrom(hud, local_pt)

        press_ev = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            QPointF(target_local),
            QPointF(local_pt),
            QPointF(global_pt),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(target, press_ev)
        assert hud._resize_edge == "right"

        move_local = QPoint(w0 - 2 + 80, cfg.bar_height + 50)
        move_global = QPoint(global_pt.x() + 80, global_pt.y())
        move_target_local = target.mapFrom(hud, move_local)
        move_ev = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(move_target_local),
            QPointF(move_local),
            QPointF(move_global),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(target, move_ev)
        assert hud.width() == w0 + 80
        assert hud.height() == h0

        release_ev = QMouseEvent(
            QMouseEvent.Type.MouseButtonRelease,
            QPointF(move_target_local),
            QPointF(move_local),
            QPointF(move_global),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(target, release_ev)
        assert hud._resize_edge is None
        assert hud.width() == w0 + 80
    finally:
        hud.close()


# ---------------------------------------------------------------------------
# Part 5: Step 4 (H4) — Screenshot toggle on HudWindow
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_hud_camera_off_skips_capture_stores_none_hides_camera_mark_and_resets_toggle(
    app, tmp_path, monkeypatch, fake_win32
):
    from src import conversation_store as store
    from src.orchestration import ledger
    from test_agy_session import FakeAgySession
    from test_claude_session import FakeClaudeSession

    runs_root = tmp_path / "runs"
    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()

    config = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path / "agy"),
        claude_workspace_dir=str(tmp_path / "claude"),
        profiles_dir=str(tmp_path / "engines"),
    )
    pool = EnginePool()
    pool.engines["claude"] = FakeClaudeSession(pool.signals, config)
    pool.engines["agy"] = FakeAgySession(pool.signals, config)
    commands = queue.Queue()
    stack = WindowStack(apply=lambda plan: None)
    convs = Conversations(runs_root=runs_root, run_async=False)
    thread = convs.timeline()

    bar = PromptBarWindow(
        pool,
        commands,
        recorder=TranscriptRecorder(history, store=cs),
        stack=stack,
        conversations=convs,
    )
    hud = HudWindow(
        pool,
        thread,
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )

    capture_calls = {"count": 0}

    def _counted_capture(engine_key: str):
        capture_calls["count"] += 1
        return ScreenCapture(str(tmp_path / "unexpected.jpg"), 100, 100, 0, 0, 100, 100)

    monkeypatch.setattr(hud_module, "capture_for_engine", _counted_capture)
    monkeypatch.setattr(prompt_bar_module, "capture_for_engine", _counted_capture)

    sent_contexts = []
    real_send_prompt = pool.send_prompt

    def _spy_send_prompt(ctx: TurnContext):
        sent_contexts.append(ctx)
        return real_send_prompt(ctx)

    monkeypatch.setattr(pool, "send_prompt", _spy_send_prompt)

    emitted = []
    bar.turn_recorded.connect(emitted.append)

    try:
        hud.summon(previous_hwnd=0x5555)
        assert hud.camera_button.isChecked() is True
        assert hud.camera_button.toolTip() == "Screenshot on (Ctrl+Shift+S)"

        # Toggle off, close/hide HUD without sending, and re-summon -> stays off
        hud.toggle_screenshot()
        assert hud.camera_button.isChecked() is False
        assert hud.camera_button.toolTip() == "Screenshot off (Ctrl+Shift+S)"
        hud.close_hud()
        hud.summon(previous_hwnd=0x5555)
        assert hud.camera_button.isChecked() is False

        hud.input_box.setText("what is the capital of France")
        assert hud.submit() is True

        # Toggle resets to True right after submit
        assert hud.camera_button.isChecked() is True
        assert hud.camera_button.toolTip() == "Screenshot on (Ctrl+Shift+S)"

        deadline = time.time() + 15.0
        while time.time() < deadline:
            app.processEvents()
            if len(emitted) >= 1:
                break
            time.sleep(0.01)
        app.processEvents()
        assert len(emitted) == 1
        assert cs.flush() is True

        # capture_for_engine was not called; engine received capture=None and surface="hud"
        assert capture_calls["count"] == 0
        assert len(sent_contexts) == 1
        assert sent_contexts[0].capture is None
        assert sent_contexts[0].surface == "hud"

        # Thread exchange has has_screenshot is False
        assert len(thread.exchanges) == 1
        ex = thread.exchanges[0]
        assert ex.has_screenshot is False
        assert ex.surface == "hud"
        assert ex.state == "answered"

        # ConversationStore prompt entry has screenshot_path is None
        stored = store.exchanges(role="frontline", runs_root=runs_root)
        assert len(stored) == 1
        assert stored[0].prompt.screenshot_path is None

        # ReadingPanel's ExchangeView hides camera_mark when has_screenshot is False
        view = hud.reading_panel.view_for(ex.exchange_id)
        assert view is not None
        assert view.camera_mark.isHidden() is True
    finally:
        bar.response_card.hide()
        hud.close()
        bar.close()
        pool.shutdown()
        cs.stop()
        ledger.close_connections(runs_root)


@pytest.mark.medium
def test_hud_ctrl_shift_s_flips_camera_button_and_camera_button_hides_when_dormant(
    app, tmp_path, fake_win32
):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, _clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()

        # When dormant, camera_button is hidden along with other top_bar controls
        assert presence.state == STATE_DORMANT
        assert hud.camera_button.isHidden() is True

        # Summon wakes HUD -> camera_button is visible and checked by default
        hud.summon(previous_hwnd=0x1111)
        assert presence.state == STATE_IN_USE
        assert hud.camera_button.isHidden() is False
        assert hud.camera_button.isChecked() is True
        assert hud.camera_button.toolTip() == "Screenshot on (Ctrl+Shift+S)"

        # Ctrl+Shift+S on input_box flips camera_button off
        ev_toggle = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_S,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        hud.input_box.keyPressEvent(ev_toggle)
        assert hud.camera_button.isChecked() is False
        assert hud.camera_button.toolTip() == "Screenshot off (Ctrl+Shift+S)"

        # Ctrl+S, Shift+S, and Ctrl+Shift+Alt+S do not flip it
        for mods in (
            Qt.KeyboardModifier.ControlModifier,
            Qt.KeyboardModifier.ShiftModifier,
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.AltModifier,
        ):
            ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_S, mods)
            hud.input_box.keyPressEvent(ev)
            assert hud.camera_button.isChecked() is False
            hud.keyPressEvent(ev)
            assert hud.camera_button.isChecked() is False

        # Ctrl+Shift+S on HudWindow flips camera_button back on
        ev_toggle_win = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_S,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        hud.keyPressEvent(ev_toggle_win)
        assert hud.camera_button.isChecked() is True
        assert hud.camera_button.toolTip() == "Screenshot on (Ctrl+Shift+S)"

        # Pressing inside camera_button is recognized as a control (does not start a bar drag)
        cam_center = hud.camera_button.mapTo(hud, hud.camera_button.rect().center())
        assert hud._is_point_on_control(cam_center) is True
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_alt_f1_hand_off_with_camera_off_passes_none_captures_nothing_and_resets_toggle(
    app, tmp_path, monkeypatch, fake_win32
):
    convs = Conversations(runs_root=tmp_path / "runs", run_async=False)
    thread = convs.thread("frontline")
    pool = EnginePool()
    commands = queue.Queue()
    stack = WindowStack(apply=lambda plan: None)

    bar = PromptBarWindow(
        pool,
        commands,
        run_host=object(),
        stack=stack,
        conversations=convs,
    )
    hud = HudWindow(
        pool,
        thread,
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )

    capture_calls = {"count": 0}

    def _counted_capture(engine_key: str):
        capture_calls["count"] += 1
        return ScreenCapture(str(tmp_path / "unexpected.jpg"), 100, 100, 0, 0, 100, 100)

    monkeypatch.setattr(hud_module, "capture_for_engine", _counted_capture)
    monkeypatch.setattr(prompt_bar_module, "capture_for_engine", _counted_capture)

    started = []
    monkeypatch.setattr(
        bar,
        "_start_hand_off",
        lambda prompt, capture: started.append((prompt, capture)),
    )

    try:
        hud.summon(previous_hwnd=0x6666)
        hud.toggle_screenshot()
        assert hud.camera_button.isChecked() is False

        hud.input_box.setText("refactor the settings module without screenshot")
        alt_f1 = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_F1,
            Qt.KeyboardModifier.AltModifier,
        )
        hud.input_box.keyPressEvent(alt_f1)

        assert hud.input_box.text() == ""
        assert capture_calls["count"] == 0
        assert started == [("refactor the settings module without screenshot", None)]
        assert hud.camera_button.isChecked() is True
        assert hud.camera_button.toolTip() == "Screenshot on (Ctrl+Shift+S)"
    finally:
        bar.response_card.hide()
        hud.close()
        bar.close()
        pool.shutdown()


@pytest.mark.medium
def test_hud_alt_f1_hand_off_without_run_host_preserves_input_text_and_camera_toggle(
    app, tmp_path, fake_win32
):
    from src.prompt_bar import HANDOFF_UNAVAILABLE

    convs = Conversations(runs_root=tmp_path / "runs", run_async=False)
    thread = convs.thread("frontline")
    pool = EnginePool()
    commands = queue.Queue()
    stack = WindowStack(apply=lambda plan: None)

    bar = PromptBarWindow(
        pool,
        commands,
        run_host=None,
        stack=stack,
        conversations=convs,
    )
    hud = HudWindow(
        pool,
        thread,
        prompt_bar=bar,
        stack=stack,
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.summon(previous_hwnd=0x6666)
        hud.toggle_screenshot()
        assert hud.camera_button.isChecked() is False

        hud.input_box.setText("refactor the settings module")
        alt_f1 = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_F1,
            Qt.KeyboardModifier.AltModifier,
        )
        hud.input_box.keyPressEvent(alt_f1)

        assert bar.response_card.body_text() == HANDOFF_UNAVAILABLE
        assert hud.input_box.text() == "refactor the settings module"
        assert hud.camera_button.isChecked() is False
        assert hud.camera_button.toolTip() == "Screenshot off (Ctrl+Shift+S)"
    finally:
        bar.response_card.hide()
        hud.close()
        bar.close()
        pool.shutdown()


# ---------------------------------------------------------------------------
# Step 1 (#062): ReadingPanel background painted, never restyled
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_reading_panel_no_restyle_on_fade(app, monkeypatch):
    from src.chat_widget import MathTextView

    convs = Conversations()
    thread = convs.thread("frontline")
    for i in range(5):
        c = _ctx(f"ex{i}", f"Question {i} prompt text", surface="hud")
        thread.add_prompt(c, "claude")
        thread.mark_started(c)
        thread.add_reply(
            c,
            f"Answer {i} body text with some words to lay out",
            shown_on="panel",
            duration_sec=1.2,
        )

    panel = ReadingPanel(thread)
    panel.resize(700, 380)
    panel.show()
    for _ in range(10):
        app.processEvents()

    try:
        set_stylesheet_calls = []
        orig_set_style_sheet = panel.setStyleSheet

        def spy_set_style_sheet(ss):
            set_stylesheet_calls.append(ss)
            return orig_set_style_sheet(ss)

        panel.setStyleSheet = spy_set_style_sheet

        hfw_calls = []
        orig_hfw = MathTextView.heightForWidth

        def spy_hfw(self, w):
            hfw_calls.append(w)
            return orig_hfw(self, w)

        monkeypatch.setattr(MathTextView, "heightForWidth", spy_hfw)

        values = [0.05 * k for k in range(20)]
        for val in values:
            panel.set_background_alpha(val)
            app.processEvents()

        assert set_stylesheet_calls == [], (
            f"Expected 0 setStyleSheet calls, got {len(set_stylesheet_calls)}"
        )
        assert hfw_calls == [], f"Expected 0 heightForWidth calls, got {len(hfw_calls)}"
        assert panel.background_alpha == pytest.approx(values[-1])
    finally:
        panel.close()
        app.processEvents()


@pytest.mark.medium
def test_reading_panel_painted_fill_grab(app):
    from PyQt6.QtCore import QPoint

    convs = Conversations()
    thread = convs.thread("frontline")
    c1 = _ctx("ex1", "Question 1 prompt", surface="hud")
    thread.add_prompt(c1, "claude")
    thread.mark_started(c1)
    thread.add_reply(c1, "Answer 1 reply body", shown_on="panel", duration_sec=1.0)

    c2 = _ctx("ex2", "Question 2 prompt", surface="hud")
    thread.add_prompt(c2, "claude")
    thread.mark_started(c2)
    thread.add_reply(c2, "Answer 2 reply body", shown_on="panel", duration_sec=1.0)

    panel = ReadingPanel(thread)
    panel.set_background_alpha(0.92)
    panel.resize(700, 380)
    panel.show()
    for _ in range(5):
        app.processEvents()

    try:
        v1 = panel.view_for("ex1")
        v2 = panel.view_for("ex2")
        assert v1 is not None and v2 is not None
        v1_bottom = v1.mapTo(panel, QPoint(0, v1.height())).y()
        v2_top = v2.mapTo(panel, QPoint(0, 0)).y()
        gap_y = (v1_bottom + v2_top) // 2
        gap_x = panel.width() // 2

        pixmap_high = panel.grab()
        img_high = pixmap_high.toImage()
        col_high = _pixel_at(img_high, gap_x, gap_y)

        # At 0.92, alpha should be high (expected 32, 34, 48 at alpha ~235)
        assert col_high.alpha() >= int(0.85 * 255), (
            f"Expected high alpha at 0.92, got {col_high.alpha()}"
        )

        panel.set_background_alpha(0.0)
        app.processEvents()
        pixmap_zero = panel.grab()
        img_zero = pixmap_zero.toImage()
        col_zero = _pixel_at(img_zero, gap_x, gap_y)

        # At 0.0, alpha in the gap must be 0 (clear panel click-through in gaps)
        assert col_zero.alpha() == 0, f"Expected alpha 0 at 0.0, got {col_zero.alpha()}"
    finally:
        panel.close()
        app.processEvents()


@pytest.mark.medium
def test_reading_panel_repaints_without_qt_painter_warnings(app):
    """#062 fix round, item 2: repainting the panel opens no painter that fails."""
    from PyQt6.QtCore import QPoint, qInstallMessageHandler

    convs = Conversations()
    thread = convs.thread("frontline")
    for i in range(2):
        c = _ctx(f"ex{i}", f"Question {i} prompt", surface="hud")
        thread.add_prompt(c, "claude")
        thread.mark_started(c)
        thread.add_reply(c, f"Answer {i} reply body", shown_on="panel", duration_sec=1.0)

    panel = ReadingPanel(thread)
    panel.resize(700, 380)

    messages: list[str] = []
    previous_handler = qInstallMessageHandler(
        lambda _mode, _context, text: messages.append(str(text))
    )
    try:
        panel.show()
        for _ in range(5):
            app.processEvents()

        # Ten repaints at alphas above 0 (the panel itself and its viewport), then one grab()
        for k in range(10):
            panel.set_background_alpha(0.1 + 0.08 * k)
            panel.repaint()
            panel.viewport().repaint()
            app.processEvents()
        assert panel.background_alpha == pytest.approx(0.82)
        image = panel.grab().toImage()

        painter_messages = [m for m in messages if "QPainter" in m or "paintEngine" in m]
        assert painter_messages == [], f"Qt painter warnings while repainting: {painter_messages}"

        # ... and the fill really was painted: the gap between the two cards is filled
        v0 = panel.view_for("ex0")
        v1 = panel.view_for("ex1")
        assert v0 is not None and v1 is not None
        gap_y = (v0.mapTo(panel, QPoint(0, v0.height())).y() + v1.mapTo(panel, QPoint(0, 0)).y()) // 2
        gap_alpha = _alpha_at(image, panel.width() // 2, gap_y)
        assert gap_alpha >= int(0.75 * 255), f"expected the painted fill in the gap, got {gap_alpha}"
    finally:
        qInstallMessageHandler(previous_handler)
        panel.close()
        app.processEvents()


@pytest.mark.medium
def test_hud_window_fade_end_to_end_no_panel_restyle(app, tmp_path, fake_win32):
    hud, presence, clock, _thread, _pool, cfg = _step2_hud(
        tmp_path,
        fade_duration_ms=120,
    )
    try:
        hud.move(610, 237)
        hud.show()
        app.processEvents()

        panel_stylesheet_calls = []
        orig_set_style_sheet = hud.reading_panel.setStyleSheet

        def spy_set_style_sheet(ss):
            panel_stylesheet_calls.append(ss)
            return orig_set_style_sheet(ss)

        hud.reading_panel.setStyleSheet = spy_set_style_sheet

        # Target alphas for in_use
        target_bar = float(cfg.bar_alpha)
        target_panel = float(cfg.panel_alpha)
        target_outline = 1.0
        hud._fade_start_alphas = (hud.bar_alpha, hud.panel_alpha, hud.outline_alpha)
        hud._fade_target_alphas = (target_bar, target_panel, target_outline)

        # Drive _on_fade_value_changed through several values
        for t in (0.0, 0.25, 0.5, 0.75, 1.0):
            hud._on_fade_value_changed(t)
            app.processEvents()

        hud._on_fade_finished()
        app.processEvents()

        assert panel_stylesheet_calls == [], (
            f"Expected 0 setStyleSheet calls on reading_panel during fade, got {len(panel_stylesheet_calls)}"
        )
        assert hud.bar_alpha == pytest.approx(target_bar)
        assert hud.panel_alpha == pytest.approx(target_panel)
        assert hud.outline_alpha == pytest.approx(target_outline)
        assert hud.reading_panel.background_alpha == pytest.approx(target_panel)
    finally:
        hud.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# Step 2 (#062): MathTextView layout count during resize
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_reading_panel_layout_count_on_host_width_change(app, monkeypatch):
    """ReadingPanel with 10 exchanges in a shown host widget. Spy on _layout_height_for_width.
    One host width change plus processEvents costs at most 3 real layouts per MathTextView.
    A second processEvents with no change costs 0."""
    from PyQt6.QtWidgets import QWidget, QVBoxLayout
    from src.chat_widget import MathTextView

    convs = Conversations()
    thread = convs.thread("frontline")
    for i in range(10):
        c = _ctx(f"ex{i}", f"Question {i} prompt text", surface="hud")
        thread.add_prompt(c, "claude")
        thread.mark_started(c)
        thread.add_reply(
            c,
            f"Answer {i} body text with enough words to wrap nicely across lines when resized.",
            shown_on="panel",
            duration_sec=1.0,
        )

    host = QWidget()
    host._keep = convs
    lay = QVBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)
    panel = ReadingPanel(thread, host)
    lay.addWidget(panel)
    host.resize(700, 380)
    host.show()
    for _ in range(5):
        app.processEvents()

    try:
        math_views = [pv.body_view for ev in panel.ordered_views() for pv in ev.part_views]
        assert len(math_views) >= 10

        counts = {id(v): 0 for v in math_views}
        orig_layout = MathTextView._layout_height_for_width

        def spy_layout(self, w):
            if id(self) in counts:
                counts[id(self)] += 1
            return orig_layout(self, w)

        monkeypatch.setattr(MathTextView, "_layout_height_for_width", spy_layout)

        # One host width change plus processEvents
        host.resize(680, 380)
        app.processEvents()

        # Costs at most 3 real layouts per MathTextView
        for v in math_views:
            c = counts[id(v)]
            assert c <= 3, f"MathTextView exceeded layout budget: {c} > 3"

        # A second processEvents with no change costs 0
        counts_before = dict(counts)
        app.processEvents()
        for v in math_views:
            diff = counts[id(v)] - counts_before[id(v)]
            assert diff == 0, f"Second processEvents caused {diff} layouts!"
    finally:
        host.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# Step 3 (#062): HUD's PartView sets defer_math_rebuild_ms from HudConfig
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_hud_part_view_defer_math_rebuild_ms_from_config(app):
    """HUD's PartView has defer_math_rebuild_ms == 120 (from HudConfig); the response card's body has 0."""
    from src.config import HudConfig
    from src.conversation import Part
    from src.hud import PartView
    from src.prompt_bar import ResponseCard

    part = Part(kind="text", text=r"Formula $x = \frac{1}{2}$")
    pv = PartView(part)
    try:
        assert pv.body_view.defer_math_rebuild_ms == 120

        custom_cfg = HudConfig(math_rebuild_delay_ms=250)
        pv_custom = PartView(part, config=custom_cfg)
        try:
            assert pv_custom.body_view.defer_math_rebuild_ms == 250
        finally:
            pv_custom.close()
    finally:
        pv.close()

    card = ResponseCard()
    try:
        assert card.body_label.defer_math_rebuild_ms == 0
    finally:
        card.dismiss()
        card.close()

    convs = Conversations()
    thread = convs.thread("frontline")
    c = _ctx("ex_defer", "Math question", surface="hud")
    thread.add_prompt(c, "claude")
    thread.mark_started(c)
    thread.add_reply(c, r"Answer with $\sqrt{x}$", shown_on="panel")
    panel = ReadingPanel(thread)
    try:
        views = panel.ordered_views()
        assert len(views) >= 1
        for ev in views:
            for part_view in ev.part_views:
                assert part_view.body_view.defer_math_rebuild_ms == 120
    finally:
        panel.close()


@pytest.mark.medium
def test_part_view_and_exchange_view_default_to_the_shared_hud_config(app):
    """Without a config, both views use `HUD_CONFIG` itself, not a fresh `HudConfig()`."""
    from src.hud import PartView

    part = Part(kind="text", text="Plain body")
    pv = PartView(part)
    try:
        assert pv.config is HUD_CONFIG
        assert pv.body_view.defer_math_rebuild_ms == HUD_CONFIG.math_rebuild_delay_ms
    finally:
        pv.close()

    convs = Conversations()
    thread = convs.thread("frontline")
    c = _ctx("ex_cfg", "Question", surface="hud")
    thread.add_prompt(c, "claude")
    thread.mark_started(c)
    thread.add_reply(c, "Answer", shown_on="panel")
    ev = ExchangeView(thread.exchanges[0])
    try:
        assert ev.config is HUD_CONFIG
        assert all(part_view.config is HUD_CONFIG for part_view in ev.part_views)
    finally:
        ev.close()


# ---------------------------------------------------------------------------
# Fix round (#062), item 3: the panel's border fades with its background
# ---------------------------------------------------------------------------


def _add_hud_exchanges(thread, count: int, *, long_text: bool = False) -> None:
    for i in range(count):
        c = _ctx(f"ex-fade-{i}", f"Question {i} prompt", surface="hud")
        thread.add_prompt(c, "claude")
        thread.mark_started(c)
        body = f"Answer {i} reply body. " * (8 if long_text else 1)
        thread.add_reply(c, body, shown_on="panel", duration_sec=1.0)


def _logical_to_physical(image, x: int, y: int) -> tuple[int, int]:
    dpr = image.devicePixelRatio() or 1.0
    px = min(image.width() - 1, max(0, round(x * dpr)))
    py = min(image.height() - 1, max(0, round(y * dpr)))
    return px, py


def _pixel_at(image, x: int, y: int):
    px, py = _logical_to_physical(image, x, y)
    return image.pixelColor(px, py)


def _alpha_at(image, x: int, y: int) -> int:
    return _pixel_at(image, x, y).alpha()


def _grab_logical_rect(widget, x: int, y: int, w: int, h: int):
    image = widget.grab().toImage()
    dpr = image.devicePixelRatio() or 1.0
    return image.copy(round(x * dpr), round(y * dpr), round(w * dpr), round(h * dpr))


@pytest.mark.medium
def test_reading_panel_style_sheet_has_no_border_and_the_border_is_painted_and_fades(app):
    convs = Conversations()
    thread = convs.thread("frontline")
    _add_hud_exchanges(thread, 2)

    panel = ReadingPanel(thread)
    panel.resize(700, 380)
    panel.show()
    for _ in range(5):
        app.processEvents()
    try:
        # The style sheet keeps no border; the content sits where the old 1 px border put it
        panel_rule = panel.styleSheet().split("}")[0]
        assert "border: none" in panel_rule
        assert NOCTURNE_PALETTE.border not in panel_rule
        assert "solid" not in panel_rule
        assert panel.viewport().geometry().topLeft().x() == 1
        assert panel.viewport().geometry().topLeft().y() == 1

        mid_y = panel.height() // 2
        left_edge = (0, mid_y)
        bottom_edge = (panel.width() // 2, panel.height() - 1)
        right_edge = (panel.width() - 1, mid_y)
        top_edge = (panel.width() // 2, 0)
        edges = (left_edge, bottom_edge, right_edge, top_edge)

        full = panel.config.panel_alpha
        panel.set_background_alpha(full)
        assert panel.border_ratio == pytest.approx(1.0)
        full_image = panel.grab().toImage()
        full_alphas = [_alpha_at(full_image, *pt) for pt in edges]
        LOGGER.info("[panel border] edge alphas at %.2f: %s", full, full_alphas)
        # Half of the edge pixel is fill, plus the 16 % border line on top
        assert all(a >= 100 for a in full_alphas), full_alphas

        panel.set_background_alpha(full / 2.0)
        assert panel.border_ratio == pytest.approx(0.5)
        half_image = panel.grab().toImage()
        half_alphas = [_alpha_at(half_image, *pt) for pt in edges]
        LOGGER.info("[panel border] edge alphas at %.2f: %s", full / 2.0, half_alphas)
        for half_a, full_a in zip(half_alphas, full_alphas):
            assert 0 < half_a < full_a, (half_alphas, full_alphas)
        # The border's own fade, pinned by pixels (measured: 140 at 0.92 and 74 at 0.46). An
        # edge pixel is half fill with the border line over it: 0.16 over 0.46 at full, 0.08
        # over 0.23 at half. A border that kept its full alpha while the fill faded would give
        # 90 at half, which `0 < half < full` alone lets through.
        assert all(abs(a - 140) <= 4 for a in full_alphas), full_alphas
        assert all(abs(a - 74) <= 4 for a in half_alphas), half_alphas

        # At 0 the panel paints nothing at all: only the two cards have any alpha
        panel.set_background_alpha(0.0)
        assert panel.border_ratio == 0.0
        clear_image = panel.grab().toImage()
        assert [_alpha_at(clear_image, *pt) for pt in edges] == [0, 0, 0, 0]
        card_rects = [
            QRect(v.mapTo(panel, v.rect().topLeft()), v.size()) for v in panel.ordered_views()
        ]
        assert len(card_rects) == 2
        painted_outside_cards = [
            (x, y)
            for y in range(0, panel.height(), 3)
            for x in range(0, panel.width(), 3)
            if _alpha_at(clear_image, x, y) and not any(r.contains(x, y) for r in card_rects)
        ]
        assert painted_outside_cards == []
        for rect in card_rects:
            assert _alpha_at(clear_image, rect.center().x(), rect.top() + 4) >= 100
    finally:
        panel.close()
        app.processEvents()


@pytest.mark.medium
def test_reading_panel_border_ratio_is_zero_when_config_panel_alpha_is_zero(app):
    from src.config import HudConfig

    convs = Conversations()
    thread = convs.thread("frontline")
    panel = ReadingPanel(thread, config=HudConfig(panel_alpha=0.0))
    try:
        assert panel.background_alpha == 0.0
        assert panel.border_ratio == 0.0
        panel.set_background_alpha(0.5)
        assert panel.border_ratio == 0.0
    finally:
        panel.close()


@pytest.mark.medium
def test_reading_panel_fill_and_border_cover_the_strip_under_the_scroll_bar(app):
    """The fill is painted on the whole panel, not only on the viewport (as on `main`)."""
    convs = Conversations()
    thread = convs.thread("frontline")
    _add_hud_exchanges(thread, 12, long_text=True)

    panel = ReadingPanel(thread)
    panel.resize(700, 380)
    panel.show()
    for _ in range(5):
        app.processEvents()
    try:
        vbar = panel.verticalScrollBar()
        assert vbar.isVisible()
        viewport_right = panel.viewport().geometry().right()
        assert viewport_right < panel.width() - 3

        panel.set_background_alpha(panel.config.panel_alpha)
        image = panel.grab().toImage()
        mid_y = panel.height() // 2
        strip_alphas = [
            _alpha_at(image, x, y)
            for x in range(viewport_right + 1, panel.width() - 1)
            for y in (20, mid_y, panel.height() - 30)
        ]
        assert strip_alphas and min(strip_alphas) >= int(0.85 * 255), strip_alphas
        assert _alpha_at(image, panel.width() - 1, mid_y) >= 100

        panel.set_background_alpha(0.0)
        clear = panel.grab().toImage()
        assert _alpha_at(clear, 0, mid_y) == 0
        assert _alpha_at(clear, panel.width() - 1, mid_y) == 0
        assert _alpha_at(clear, panel.width() // 2, panel.height() - 1) == 0
    finally:
        panel.close()
        app.processEvents()


@pytest.mark.medium
def test_hud_panel_border_fades_with_background_and_bar_becomes_a_capsule(
    app, tmp_path, fake_win32
):
    from PyQt6.QtCore import QPoint, qInstallMessageHandler
    from src.hud_presence import STATE_CLEARING, STATE_IN_USE

    hud, presence, _clock, thread, _pool, cfg = _step2_hud(tmp_path)
    _add_hud_exchanges(thread, 2)
    messages: list[str] = []
    previous_handler = qInstallMessageHandler(
        lambda _mode, _context, text: messages.append(str(text))
    )
    try:
        # In use. The faked cursor rests on the HUD, so the state does not depend on whether
        # the test window keeps real OS focus.
        fake_win32["cursor_pos"] = _CURSOR_INSIDE
        hud.move(*_HUD_POS)
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        assert presence.state == STATE_IN_USE
        assert hud.panel_alpha == pytest.approx(cfg.panel_alpha)
        assert hud.panel_ratio == pytest.approx(1.0)
        assert hud.reading_panel.border_ratio == pytest.approx(1.0)

        w, h, bar_h = hud.width(), hud.height(), int(cfg.bar_height)
        assert h == bar_h + cfg.panel_height
        left_edge = (0, bar_h + (h - bar_h) // 2)  # the panel's left edge, halfway down
        bottom_edge = (w // 2, h - 1)
        bar_outline_bottom = (w // 2, bar_h - 1)
        bar_fill = (w // 2, bar_h - 4)
        bar_corner = [(0, bar_h - 2), (0, bar_h - 1)]  # far left, just above the bar's bottom
        card = hud.reading_panel.ordered_views()[-1]
        card_point = card.mapTo(hud, QPoint(card.width() // 2, 4))
        assert bar_h < card_point.y() < h and 0 < card_point.x() < w

        in_use = hud.grab().toImage()
        in_use_left = _alpha_at(in_use, *left_edge)
        in_use_bottom = _alpha_at(in_use, *bottom_edge)
        in_use_corner = [_alpha_at(in_use, *pt) for pt in bar_corner]
        LOGGER.info(
            "[hud border] in use: left=%s bottom=%s bar corner=%s",
            in_use_left,
            in_use_bottom,
            in_use_corner,
        )
        assert in_use_left >= 100
        assert in_use_bottom >= 100
        assert all(a >= 100 for a in in_use_corner), in_use_corner  # the bar's bottom is square
        assert _alpha_at(in_use, card_point.x(), card_point.y()) >= 100

        # Clearing: the panel's background AND its border are gone, the cards and the bar stay
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.on_escape()
        assert presence.state == STATE_CLEARING
        assert hud.height() == h and not hud.reading_panel.isHidden()  # still rolled down
        assert hud.panel_alpha == pytest.approx(0.0)
        assert hud.outline_alpha == pytest.approx(1.0)
        assert hud.panel_ratio == 0.0
        assert hud.reading_panel.border_ratio == 0.0

        clearing = hud.grab().toImage()
        clearing_left = _alpha_at(clearing, *left_edge)
        clearing_bottom = _alpha_at(clearing, *bottom_edge)
        clearing_corner = [_alpha_at(clearing, *pt) for pt in bar_corner]
        LOGGER.info(
            "[hud border] clearing: left=%s bottom=%s bar corner=%s card=%s",
            clearing_left,
            clearing_bottom,
            clearing_corner,
            _alpha_at(clearing, card_point.x(), card_point.y()),
        )
        assert clearing_left == 0
        assert clearing_bottom == 0
        assert _alpha_at(clearing, w - 1, left_edge[1]) == 0
        assert _alpha_at(clearing, card_point.x(), card_point.y()) >= 100
        # The bar keeps a complete outline: its bottom edge is drawn, lighter than its fill
        outline_px = _pixel_at(clearing, *bar_outline_bottom)
        fill_px = _pixel_at(clearing, *bar_fill)
        assert outline_px.alpha() > 0
        assert outline_px.red() > fill_px.red() + 40
        # ... and its bottom corners are rounded: it already has its rolled-up capsule shape
        assert clearing_corner == [0, 0]

        # Halfway through the fade the panel's edge is partly there
        hud._fade_start_alphas = (cfg.bar_alpha, cfg.panel_alpha, 1.0)
        hud._fade_target_alphas = (cfg.bar_alpha, 0.0, 1.0)
        hud._on_fade_value_changed(0.5)
        assert hud.panel_ratio == pytest.approx(0.5)
        assert hud.reading_panel.border_ratio == pytest.approx(0.5)
        half = hud.grab().toImage()
        half_left = _alpha_at(half, *left_edge)
        half_bottom = _alpha_at(half, *bottom_edge)
        LOGGER.info("[hud border] half fade: left=%s bottom=%s", half_left, half_bottom)
        assert clearing_left < half_left < in_use_left
        assert clearing_bottom < half_bottom < in_use_bottom
        # Pinned by pixels (measured: 177 in use, 104 at half): the window's outline under the
        # panel's edge, both at the panel ratio. With the panel's border left at full alpha
        # while its fill fades, the half-fade edge would be 116.
        assert abs(in_use_left - 177) <= 4 and abs(in_use_bottom - 177) <= 4
        assert abs(half_left - 104) <= 4 and abs(half_bottom - 104) <= 4

        # No paint path opened a painter that failed
        assert [m for m in messages if "QPainter" in m or "paintEngine" in m] == []
    finally:
        qInstallMessageHandler(previous_handler)
        hud.close()
        app.processEvents()


@pytest.mark.medium
def test_clearing_bar_is_the_same_picture_as_the_rolled_up_bar(app, tmp_path, fake_win32):
    """Decision 4: the bar already has its rolled-up shape while clearing, so the roll has no jump."""
    from src.hud_presence import STATE_CLEARING, STATE_ROLLED_UP

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path)
    _add_hud_exchanges(thread, 2)
    try:
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        hud.move(*_HUD_POS)
        hud.summon(previous_hwnd=0x1111)
        hud.move(*_HUD_POS)
        hud.on_escape()
        assert presence.state == STATE_CLEARING
        bar_h = int(cfg.bar_height)
        clearing_bar = _grab_logical_rect(hud, 0, 0, hud.width(), bar_h)

        clock.advance(float(cfg.roll_up_after_sec))
        hud._on_presence_tick()
        assert presence.state == STATE_ROLLED_UP
        assert hud.height() == bar_h
        rolled_up_bar = hud.grab().toImage()

        assert clearing_bar.size() == rolled_up_bar.size()
        differing = [
            (x, y)
            for y in range(bar_h)
            for x in list(range(0, 20)) + list(range(hud.width() - 20, hud.width())) + [hud.width() // 2]
            if _pixel_at(clearing_bar, x, y) != _pixel_at(rolled_up_bar, x, y)
        ]
        assert differing == []
    finally:
        hud.close()
        app.processEvents()


@pytest.mark.medium
def test_hud_grab_pixel_helpers_are_scale_aware_at_150_percent(app, tmp_path, fake_win32, monkeypatch):
    """#151: grab() pixel helpers map logical widget coordinates to physical pixels at 150% DPR."""
    from PyQt6.QtGui import QPixmap

    hud, _presence, _clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()
        app.processEvents()

        dpr = 1.5
        scaled = QPixmap(round(hud.width() * dpr), round(hud.height() * dpr))
        scaled.fill(Qt.GlobalColor.transparent)
        scaled.setDevicePixelRatio(dpr)
        hud.render(scaled)
        # Mocked because Windows display scale cannot be changed programmatically in tests;
        # verifies _pixel_at/_alpha_at/_grab_logical_rect handle a 1.5x devicePixelRatio grab.
        monkeypatch.setattr(hud, "grab", lambda: scaled)

        image = hud.grab().toImage()
        assert image.width() == round(hud.width() * dpr)
        assert image.height() == round(hud.height() * dpr)
        assert 1 <= _alpha_at(image, hud.width() // 2, cfg.bar_height // 2) <= int(0.06 * 255)
        assert _alpha_at(image, hud.width() - 1, cfg.bar_height // 2) >= 0

        cropped = _grab_logical_rect(hud, 0, 0, hud.width(), cfg.bar_height)
        assert cropped.width() == round(hud.width() * dpr)
        assert cropped.height() == round(cfg.bar_height * dpr)
    finally:
        hud.close()


@pytest.mark.medium
def test_panel_ratio_follows_the_panel_alpha_and_is_zero_without_a_configured_alpha(
    app, tmp_path, fake_win32
):
    from src.config import HudConfig
    from src.hud_presence import HudPresence

    hud, _presence, _clock, _thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        assert hud.panel_ratio == 0.0  # dormant
        hud._set_alphas(cfg.bar_alpha, cfg.panel_alpha, 1.0)
        assert hud.panel_ratio == pytest.approx(1.0)
        hud._set_alphas(cfg.bar_alpha, cfg.panel_alpha * 0.25, 1.0)
        assert hud.panel_ratio == pytest.approx(0.25)
        hud._set_alphas(cfg.bar_alpha, 1.0, 1.0)
        assert hud.panel_ratio == 1.0  # clamped
    finally:
        hud.close()

    zero_cfg = HudConfig(
        panel_alpha=0.0,
        roll_duration_ms=0,
        fade_duration_ms=0,
        state_path=str(tmp_path / "hud-zero.json"),
    )
    zero_hud = HudWindow(
        _FakeEnginePool("claude"),
        Thread("frontline", run_async=False),
        config=zero_cfg,
        presence=HudPresence(zero_cfg, clock=_FakePresenceClock()),
        state_path=tmp_path / "hud-zero.json",
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        zero_hud._set_alphas(zero_cfg.bar_alpha, 0.5, 1.0)
        assert zero_hud.panel_ratio == 0.0
    finally:
        zero_hud.close()


@pytest.mark.medium
def test_hud_built_on_timeline_thread_camera_and_answer_wake(app, tmp_path, fake_win32):
    """The HUD built on a timeline thread: camera default follows target (frontline: on),
    answer wake fires for HUD turn, and submit passes target=self.target."""
    from src.config import HudConfig
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE, HudPresence

    clock = _FakePresenceClock()
    cfg = HudConfig(
        roll_duration_ms=0,
        fade_duration_ms=0,
        state_path=str(tmp_path / "hud-timeline.json"),
    )
    presence = HudPresence(cfg, clock=clock)
    convs = Conversations(runs_root=tmp_path / "runs", run_async=False)
    timeline_thread = convs.timeline()
    pool = _FakeEnginePool("claude")

    hud = HudWindow(
        pool,
        timeline_thread,
        config=cfg,
        presence=presence,
        state_path=tmp_path / "hud-timeline.json",
        screens=[_FakeScreen(0, 0, 1920, 1080)],
    )
    try:
        hud.move(610, 237)
        hud.show()

        # 1. Target is frontline, camera default follows target (frontline -> checked / True)
        assert hud.target == "frontline"
        assert hud._screenshot_target() == "frontline"
        assert hud.camera_button.isChecked() is True

        # 2. Answer wake still fires for a HUD turn on the timeline thread
        assert presence.state == STATE_DORMANT
        assert hud.reading_panel.isHidden()

        hud_ctx = _ctx("ex-timeline-hud", "HUD timeline prompt", surface="hud")
        timeline_thread.add_prompt(hud_ctx, "claude", target="frontline")
        timeline_thread.mark_started(hud_ctx, target="frontline")
        timeline_thread.add_reply(hud_ctx, "Timeline reply", shown_on="panel", duration_sec=1.0)

        assert presence.state == STATE_IN_USE
        assert presence.has_focus is False
        assert not hud.reading_panel.isHidden()
        assert hud.height() == cfg.bar_height + cfg.panel_height

        # 3. Submitting via HUD passes target=self.target to add_prompt
        hud.input_box.setText("another prompt")
        assert hud.submit() is True
        ex = timeline_thread.get(pool.sent_contexts[-1].exchange_id)
        assert ex is not None
        assert ex.target == "frontline"
        assert ex.surface == "hud"
    finally:
        hud.close()








# ---------------------------------------------------------------------------
# #063 MM3 step 2: the target chip and routing to the middle-man
# ---------------------------------------------------------------------------


class _FakeTurns(QObject):
    """The middle-man's turn controller as the HUD sees it: the four reads, `state_changed`, and
    the three calls. Records every call; submitting adds nothing to the thread (the real
    controller does that)."""

    state_changed = pyqtSignal()

    def __init__(self, engine: str = "claude", busy: bool = False) -> None:
        super().__init__()
        self.engine = engine
        self.model = "claude-sonnet-5-5" if engine == "claude" else "gemini-3.8-flash-high"
        self.effort = "high" if engine == "claude" else None
        self.busy = busy
        self.submitted: list[tuple[str, object]] = []
        self.cancels = 0
        self.switches = 0

    def submit(self, prompt, capture=None) -> bool:
        self.submitted.append((prompt, capture))
        return True

    def cancel(self) -> bool:
        self.cancels += 1
        return True

    def switch_engine(self) -> bool:
        self.switches += 1
        engines = ("claude", "agy", "pi")
        idx = engines.index(self.engine) if self.engine in engines else 0
        self.engine = engines[(idx + 1) % len(engines)]
        if self.engine == "pi":
            self.model = "nemotron-3-ultra"
            self.effort = "medium"
        elif self.engine == "agy":
            self.model = "gemini-3.8-flash-high"
            self.effort = None
        else:
            self.model = "claude-sonnet-5-5"
            self.effort = "high"
        self.state_changed.emit()
        return True


def _target_hud(tmp_path, turns=None, *, enabled=True, thread=None, prompt_bar=None):
    from src.config import HudConfig, MIDDLEMAN_CONFIG
    from src.hud_presence import HudPresence

    clock = _FakePresenceClock()
    cfg = HudConfig(roll_duration_ms=0, fade_duration_ms=0, state_path=str(tmp_path / "hud.json"))
    presence = HudPresence(cfg, clock=clock)
    pool = _FakeEnginePool("claude")
    thread = thread if thread is not None else Thread("timeline", run_async=False)
    hud = HudWindow(
        pool,
        thread,
        config=cfg,
        presence=presence,
        state_path=tmp_path / "hud.json",
        screens=[_FakeScreen(0, 0, 1920, 1080)],
        prompt_bar=prompt_bar,
        turns=turns,
        middleman_config=replace(MIDDLEMAN_CONFIG, enabled=enabled),
    )
    return hud, pool, thread, presence, clock, cfg


def _key(hud_or_edit, key, mods=Qt.KeyboardModifier.NoModifier):
    hud_or_edit.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, key, mods))


@pytest.mark.medium
def test_without_a_controller_the_chip_is_hidden_and_the_hud_targets_the_frontline(app, tmp_path, fake_win32):
    hud, pool, thread, *_ = _target_hud(tmp_path)
    try:
        assert hud.target == "frontline" and hud.middleman_available is False and hud.turns is None
        hud.summon(previous_hwnd=0x1)  # the bar's controls show while the HUD is in use
        assert not hud.pin_button.isHidden() and hud.target_chip.isHidden()
        assert hud.camera_button.isChecked() is True
        assert "Click or press Tab to switch engine" in hud.model_badge.toolTip()
        assert "Claude" in hud.model_badge.toolTip()
        hud.set_target("middleman")  # nothing to switch to
        assert hud.target == "frontline"
        hud.input_box.setText("hello")
        assert hud.submit() is True
        assert len(pool.sent_contexts) == 1
    finally:
        hud.close()


@pytest.mark.medium
def test_with_the_middleman_turned_off_the_chip_is_hidden_and_the_target_is_the_frontline(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns, enabled=False)
    try:
        assert hud.target == "frontline"
        hud.summon(previous_hwnd=0x1)
        assert not hud.pin_button.isHidden() and hud.target_chip.isHidden()
        hud.set_target("middleman")
        assert hud.target == "frontline"
        hud.input_box.setText("hello")
        hud.submit()
        assert len(pool.sent_contexts) == 1 and turns.submitted == []
        _key(hud, Qt.Key.Key_Tab)
        assert turns.switches == 0 and pool.active_engine_key == "agy"
        _key(hud, Qt.Key.Key_Escape, Qt.KeyboardModifier.ShiftModifier)
        assert turns.cancels == 0 and pool.cancelled == 1
    finally:
        hud.close()


@pytest.mark.medium
def test_with_a_controller_the_hud_starts_on_the_middleman_with_its_chip_badge_and_camera_default(
    app, tmp_path, fake_win32
):
    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns)
    try:
        assert hud.target == "middleman" and hud.middleman_available is True
        hud.summon(previous_hwnd=0x1)  # the bar's controls show while the HUD is in use
        assert not hud.target_chip.isHidden() and hud.target_chip.text() == "Middle-man"
        assert hud.camera_button.isChecked() is False
        assert hud.model_badge.engine_key == "claude" and "Claude" in hud.model_badge.text()
        assert hud.model_badge.toolTip().startswith("Middle-man \u00b7 claude-sonnet-5-5 \u00b7 high")
        hud.show()
        hud.container.layout().activate()
        hud.top_bar.layout().activate()
        assert hud.target_chip.isVisible()
        # In Layout A2, target chip is in top strip above toolbar badge
        assert hud.target_chip.mapTo(hud, QPoint(0, 0)).y() < hud.model_badge.mapTo(hud, QPoint(0, 0)).y()
    finally:
        hud.close()


@pytest.mark.medium
def test_a_click_on_the_chip_switches_the_target_and_resets_the_camera_to_its_default(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns)
    try:
        hud.camera_button.setChecked(True)  # the user turned it on for the middle-man
        hud.target_chip.click()
        assert hud.target == "frontline" and hud.target_chip.text() == "Frontline"
        assert hud.camera_button.isChecked() is True  # the frontline's default
        pool.active_engine_key = "agy"
        hud._update_model_badge()
        assert hud.model_badge.engine_key == "agy" and "AGY" in hud.model_badge.text()
        assert "Click or press Tab to switch engine" in hud.model_badge.toolTip()
        assert "AGY" in hud.model_badge.toolTip()

        hud.camera_button.setChecked(False)
        hud.target_chip.click()
        assert hud.target == "middleman" and hud.target_chip.text() == "Middle-man"
        assert hud.camera_button.isChecked() is False  # the middle-man's default
        assert hud.model_badge.engine_key == "claude"
        # switching targets cancels nothing and sends nothing
        assert turns.cancels == 0 and pool.cancelled == 0 and turns.submitted == [] and pool.sent_contexts == []

        hud.camera_button.setChecked(True)
        hud.set_target("middleman")  # the same target: nothing changes, the toggle stays
        assert hud.camera_button.isChecked() is True
        hud.set_target("nonsense")
        assert hud.target == "middleman"
    finally:
        hud.close()


@pytest.mark.medium
def test_the_badge_follows_the_controller_on_state_changed(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns)
    try:
        turns.engine, turns.model, turns.effort = "agy", "gemini-3.8-flash-high", None
        turns.state_changed.emit()
        assert hud.model_badge.engine_key == "agy" and "AGY" in hud.model_badge.text()
        assert hud.model_badge.toolTip().startswith("Middle-man \u00b7 gemini-3.8-flash-high")
        assert "claude" not in hud.model_badge.toolTip()
        assert "can't be switched" not in hud.model_badge.toolTip()
        turns.busy = True
        turns.state_changed.emit()
        assert "can't be switched while the middle-man is answering" in hud.model_badge.toolTip()
        # the frontline target shows the pool's engine and ignores the controller
        hud.set_target("frontline")
        turns.engine = "claude"
        turns.state_changed.emit()
        assert hud.model_badge.engine_key == "claude" and (
            "Click or press Tab to switch engine" in hud.model_badge.toolTip()
            and "Claude" in hud.model_badge.toolTip()
        )
        pool.active_engine_key = "agy"
        turns.state_changed.emit()
        assert hud.model_badge.engine_key == "agy"
    finally:
        hud.close()


@pytest.mark.medium
def test_a_submit_goes_to_the_controller_for_the_middleman_and_to_the_pool_for_the_frontline_never_both(
    app, tmp_path, fake_win32, monkeypatch
):
    turns = _FakeTurns()
    hud, pool, thread, *_ = _target_hud(tmp_path, turns)
    seen = []
    shot = ScreenCapture("C:/tmp/mm.jpg", 10, 10, 0, 0, 10, 10)
    monkeypatch.setattr(hud_module, "capture_for_engine", lambda engine: (seen.append(engine), shot)[1])
    try:
        hud.summon(previous_hwnd=0xCAFE)

        # middle-man, camera off (its default): no capture
        hud.input_box.setText("explain this")
        assert hud.submit() is True
        assert turns.submitted == [("explain this", None)] and pool.sent_contexts == [] and seen == []
        assert thread.exchanges == []  # the controller puts the exchange on the timeline, not the HUD
        assert hud.input_box.text() == ""

        # middle-man, camera on: captured for the controller's engine, then the toggle resets
        hud.camera_button.setChecked(True)
        hud.input_box.setText("what is this")
        hud.submit()
        assert turns.submitted[-1] == ("what is this", shot) and seen == ["claude"]
        assert hud.camera_button.isChecked() is False
        turns.engine = "agy"
        hud.camera_button.setChecked(True)
        hud.input_box.setText("and this")
        hud.submit()
        assert seen == ["claude", "agy"]

        # frontline: today's path, and nothing reaches the controller
        count = len(turns.submitted)
        hud.set_target("frontline")
        assert hud.camera_button.isChecked() is True
        hud.input_box.setText("frontline question")
        assert hud.submit() is True
        assert len(turns.submitted) == count
        [sent] = pool.sent_contexts
        assert sent.prompt == "frontline question" and sent.surface == "hud" and sent.capture is shot
        [ex] = thread.exchanges
        assert ex.target == "frontline" and ex.exchange_id == sent.exchange_id
        assert hud.submit() is False  # an empty prompt goes nowhere
        assert len(turns.submitted) == count and len(pool.sent_contexts) == 1
    finally:
        hud.close()


@pytest.mark.medium
def test_a_middleman_submit_restores_focus_as_the_frontline_does(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns)
    try:
        hud.summon(previous_hwnd=0xCAFE)
        assert hud._has_focus is True
        hud.input_box.setText("explain")
        assert hud.submit() is True
        assert hud.isVisible() and hud.input_box.text() == ""
        assert fake_win32["set_foreground_calls"] == [0xCAFE]
        assert hud._has_focus is False

        hud.set_target("frontline")
        hud.summon(previous_hwnd=0xCAFE)
        fake_win32["set_foreground_calls"].clear()
        hud.input_box.setText("explain")
        hud.submit()
        assert fake_win32["set_foreground_calls"] == [0xCAFE] and hud._has_focus is False
    finally:
        hud.close()


@pytest.mark.medium
def test_shift_escape_cancels_the_current_targets_turns(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns)
    try:
        hud.summon(previous_hwnd=0x1)
        _key(hud.input_box, Qt.Key.Key_Escape, Qt.KeyboardModifier.ShiftModifier)
        _key(hud, Qt.Key.Key_Escape, Qt.KeyboardModifier.ShiftModifier)
        assert turns.cancels == 2 and pool.cancelled == 0

        hud.set_target("frontline")
        _key(hud.input_box, Qt.Key.Key_Escape, Qt.KeyboardModifier.ShiftModifier)
        assert turns.cancels == 2 and pool.cancelled == 1
        # a plain Esc returns focus, whatever the target
        _key(hud.input_box, Qt.Key.Key_Escape)
        assert turns.cancels == 2 and pool.cancelled == 1
    finally:
        hud.close()


@pytest.mark.medium
def test_the_engine_keys_and_the_badge_switch_the_current_targets_engine(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns)
    try:
        _key(hud.input_box, Qt.Key.Key_Tab)
        assert turns.switches == 1 and pool.active_engine_key == "claude"
        assert hud.model_badge.engine_key == "agy"
        _key(hud, Qt.Key.Key_Tab)
        assert turns.switches == 2 and pool.active_engine_key == "claude"
        assert hud.model_badge.engine_key == "pi"
        assert "Middle-man · nemotron-3-ultra · medium" in hud.model_badge.toolTip()
        _key(hud, Qt.Key.Key_Tab)
        assert turns.switches == 3 and pool.active_engine_key == "claude"
        assert hud.model_badge.engine_key == "claude"
        hud.model_badge.click()
        assert turns.switches == 4
        assert hud.model_badge.engine_key == "agy"

        # busy: nothing is switched, and the tooltip says why
        turns.busy = True
        turns.state_changed.emit()
        _key(hud.input_box, Qt.Key.Key_Tab)
        hud.model_badge.click()
        assert turns.switches == 4
        assert "can't be switched while the middle-man is answering" in hud.model_badge.toolTip()

        # the frontline's engine keys are today's (Tab and click switch it)
        hud.set_target("frontline")
        _key(hud.input_box, Qt.Key.Key_Tab)
        hud.model_badge.click()
        assert turns.switches == 4 and pool.active_engine_key == "hermes"  # claude -> agy -> hermes
        assert hud.model_badge.engine_key == "hermes"
    finally:
        hud.close()


@pytest.mark.medium
def test_alt_f1_hands_off_the_prompt_for_both_targets(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    handed = []
    bar = SimpleNamespace(
        set_hud=lambda hud: None,
        hand_off_text=lambda prompt, anchor, with_screenshot=False: (handed.append((prompt, with_screenshot)), True)[1],
    )
    hud, pool, *_ = _target_hud(tmp_path, turns, prompt_bar=bar)
    try:
        for target, camera_after in (("middleman", False), ("frontline", True)):
            hud.set_target(target)
            hud.camera_button.setChecked(True)
            hud.input_box.setText(f"deeper {target}")
            alt_f1 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_F1, Qt.KeyboardModifier.AltModifier)
            hud.input_box.keyPressEvent(alt_f1)
            assert handed[-1] == (f"deeper {target}", True)
            assert hud.camera_button.isChecked() is camera_after and hud.input_box.text() == ""
        assert turns.submitted == [] and pool.sent_contexts == []
    finally:
        hud.close()


@pytest.mark.medium
def test_the_answer_wake_fires_for_a_middleman_exchange_that_ends_answered_or_in_error(app, tmp_path, fake_win32):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    turns = _FakeTurns()
    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, turns)
    try:
        hud.move(610, 237)
        hud.show()
        assert presence.state == STATE_DORMANT and hud.reading_panel.isHidden()

        # what MiddlemanTurns does for an answer: the reply part, then the state
        ok = _ctx("mm-ok", "Explain eigenvalues", surface="hud")
        thread.add_prompt(ok, "claude", target="middleman")
        thread.mark_started(ok, target="middleman")
        assert presence.state == STATE_DORMANT
        thread.add_part("mm-ok", "reply", agent="middleman", text="A scalar.", form="long", shown_on="panel",
                        duration_sec=1.0)
        thread.set_state("mm-ok", "answered")
        assert presence.state == STATE_IN_USE and not hud.reading_panel.isHidden()
        assert presence.has_focus is False

        clock.advance(6.0)
        hud._on_presence_tick()
        clock.advance(4.0)
        hud._on_presence_tick()
        clock.advance(2.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT

        # an error ends the same way
        bad = _ctx("mm-bad", "Read a secret", surface="hud")
        thread.add_prompt(bad, "claude", target="middleman")
        thread.mark_started(bad, target="middleman")
        thread.add_error(bad, "The middle-man gave no answer.", "error")
        assert presence.state == STATE_IN_USE

        clock.advance(20.0)
        hud._on_presence_tick()
        hud._on_presence_tick()
        # a cancelled one doesn't wake it
        presence_state = presence.state
        gone = _ctx("mm-gone", "Never mind", surface="hud")
        thread.add_prompt(gone, "claude", target="middleman")
        thread.add_error(gone, "Cancelled.", "cancelled")
        assert presence.state == presence_state
    finally:
        hud.close()


@pytest.mark.medium
def test_the_chip_is_a_control_a_press_on_it_starts_no_drag_and_it_takes_no_focus(app, tmp_path, fake_win32):
    turns = _FakeTurns()
    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, turns)
    try:
        hud.summon(previous_hwnd=0x1111)
        hud.move(400, 200)
        start_pos = (hud.x(), hud.y())
        hud.container.layout().activate()
        hud.top_bar.layout().activate()

        assert hud.target_chip in hud._control_widgets()
        assert hud.target_chip.focusPolicy() == Qt.FocusPolicy.NoFocus
        chip_pt = hud.target_chip.mapTo(hud, hud.target_chip.rect().center())
        assert hud._is_point_on_control(chip_pt) is True
        _mouse_press(hud, chip_pt.x(), chip_pt.y())
        assert hud._dragging is False
        _mouse_move_global(hud, hud.x() + chip_pt.x() + 120, hud.y() + chip_pt.y() + 80)
        assert (hud.x(), hud.y()) == start_pos

        # its press goes to the control handler, like the pin and minimize buttons
        hud._has_focus = False
        hud.target_chip.pressed.emit()
        assert hud._has_focus is True
        assert fake_win32["set_foreground_calls"] == []  # a click on it activates nothing

        # a real click on it leaves the caret in the prompt box (a chip that took focus would end up
        # as the focus widget instead)
        from PyQt6.QtTest import QTest

        hud.input_box.setFocus()
        app.processEvents()
        assert hud.focusWidget() is hud.input_box
        QTest.mouseClick(hud.target_chip, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert hud.target == "frontline"  # the click did switch the target
        assert hud.focusWidget() is hud.input_box

        # hidden (no middle-man), it isn't a control and the bar's space is a drag handle
        plain, *_ = _target_hud(tmp_path)
        try:
            assert plain.target_chip not in [w for w in plain._control_widgets() if not w.isHidden()]
        finally:
            plain.close()
    finally:
        hud.close()


def _bar_spans(hud):
    hud.container.layout().activate()
    hud.top_bar.layout().activate()
    hud.top_strip.layout().activate()
    hud.prompt_box.layout().activate()
    hud.toolbar.layout().activate()
    strip_names = ("target_chip", "keep_shown_button", "pin_button", "minimize_button", "close_button")
    strip_spans = [
        (name, getattr(hud, name).x(), getattr(hud, name).x() + getattr(hud, name).width())
        for name in strip_names
        if hasattr(hud, name) and not getattr(hud, name).isHidden()
    ]
    toolbar_names = ("model_badge", "camera_button", "send_button")
    toolbar_spans = [
        (name, getattr(hud, name).x(), getattr(hud, name).x() + getattr(hud, name).width())
        for name in toolbar_names
        if hasattr(hud, name) and not getattr(hud, name).isHidden()
    ]
    return strip_spans, toolbar_spans


def _assert_bar_fits(hud):
    strip_spans, toolbar_spans = _bar_spans(hud)
    strip_overlaps = [(a[0], b[0]) for a, b in zip(strip_spans, strip_spans[1:]) if a[2] > b[1]]
    assert strip_overlaps == [], f"at width {hud.width()} top strip controls overlap: {strip_overlaps}"
    toolbar_overlaps = [(a[0], b[0]) for a, b in zip(toolbar_spans, toolbar_spans[1:]) if a[2] > b[1]]
    assert toolbar_overlaps == [], f"at width {hud.width()} toolbar controls overlap: {toolbar_overlaps}"
    assert hud.input_box.width() >= 340, f"prompt input is {hud.input_box.width()} px wide at width {hud.width()}"


@pytest.mark.medium
def test_with_the_chip_the_smallest_width_grows_so_the_bar_fits(app, tmp_path, fake_win32):
    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    plain, *_ = _target_hud(tmp_path / "plain")
    try:
        # Rule R8: Minimum width is min_width (420px) whether or not target is shown
        needed = hud._effective_min_width()
        assert needed == cfg.min_width == 420
        hud.summon(previous_hwnd=1)
        assert hud.width() >= needed and hud.minimumWidth() == needed
        hud.resize(int(cfg.min_width), hud.height())
        assert hud.width() == needed
        _assert_bar_fits(hud)

        # the resize drag stops at the same width
        hud.move(300, 200)
        hud._resize_edge = "right"
        hud._resize_start_rect = (hud.x(), hud.y(), hud.width(), hud.height())
        hud._apply_resize_delta(-2000, 0)
        hud._resize_edge = None
        assert hud.width() == needed and hud._hud_width == needed
        _assert_bar_fits(hud)

        # without the chip min_width is still 420px (Rule R8)
        assert plain._effective_min_width() == cfg.min_width == 420
        plain.summon(previous_hwnd=1)
        plain.resize(int(cfg.min_width), plain.height())
        assert plain.width() == cfg.min_width
        _assert_bar_fits(plain)
    finally:
        hud.close()
        plain.close()


@pytest.mark.medium
def test_a_width_saved_below_the_chips_minimum_is_raised_and_the_icon_still_minimizes(app, tmp_path, fake_win32):
    import json

    from src.config import HudConfig

    (tmp_path / "hud.json").write_text(json.dumps({"width": 300}), encoding="utf-8")
    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    try:
        needed = hud._effective_min_width()
        assert hud.width() == needed and hud._hud_width == needed  # the saved 300 is raised to 420
        hud.summon(previous_hwnd=1)
        assert hud.width() == needed
        _assert_bar_fits(hud)

        hud.minimize_hud()  # the icon is narrower than the bar: the floor is lifted while minimized
        assert (hud.width(), hud.height()) == (cfg.icon_size, cfg.icon_size)
        hud.summon(previous_hwnd=1)
        assert hud.width() == needed
        _assert_bar_fits(hud)
    finally:
        hud.close()

    # with no chip the saved width is used as it is
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "hud.json").write_text(json.dumps({"width": 420}), encoding="utf-8")
    plain, *_ = _target_hud(tmp_path / "plain")
    try:
        assert plain.width() == 420
    finally:
        plain.close()


@pytest.mark.medium
def test_the_answer_wake_fires_for_a_capsule_exchange_that_gains_a_middleman_answer(
    app, tmp_path, fake_win32
):
    """#063 MM9, decision 13: a [DEEPER] hand-off sends a capsule exchange answered -> running ->
    answered with the middle-man's part in it; that wakes the HUD. The frontline's own answer to a
    capsule question still doesn't."""
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()
        assert presence.state == STATE_DORMANT

        context = _ctx("ex-deeper-1", "Why is the square root of 2 irrational?", surface="capsule")
        thread.add_prompt(context, "claude")
        thread.mark_started(context)
        thread.add_reply(context, "Because no fraction squares to 2.", shown_on="card", duration_sec=0.5)
        assert presence.state == STATE_DORMANT  # the short answer on the card: no wake

        # what MiddlemanTurns.submit_deeper and its end do to the exchange
        thread.set_state("ex-deeper-1", "running", "Writing a longer answer…")
        assert presence.state == STATE_DORMANT
        thread.add_part("ex-deeper-1", "notice", agent="middleman", text="Couldn't read a file")
        assert presence.state == STATE_DORMANT  # still running
        thread.add_part("ex-deeper-1", "reply", agent="middleman", text="Suppose it were a/b...", form="long",
                        shown_on="panel", duration_sec=3.0)
        assert presence.state == STATE_DORMANT  # the state hasn't changed yet
        thread.set_state("ex-deeper-1", "answered")
        assert presence.state == STATE_IN_USE and presence.has_focus is False
        assert not hud.reading_panel.isHidden()
    finally:
        hud.close()


@pytest.mark.medium
def test_a_failed_hand_off_wakes_the_hud_too(app, tmp_path, fake_win32):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.move(610, 237)
        hud.show()
        context = _ctx("ex-deeper-2", "Prove it", surface="capsule")
        thread.add_prompt(context, "claude")
        thread.mark_started(context)
        thread.add_reply(context, "Short.", shown_on="card", duration_sec=0.5)
        thread.set_state("ex-deeper-2", "running", "Writing a longer answer…")
        thread.add_part("ex-deeper-2", "error", agent="middleman", text="The longer answer failed: boom",
                        shown_on="panel")
        thread.set_state("ex-deeper-2", "answered")
        assert presence.state == STATE_IN_USE
    finally:
        hud.close()


@pytest.mark.medium
def test_a_closed_hud_does_not_wake_for_a_hand_off(app, tmp_path, fake_win32):
    from src.hud_presence import STATE_DORMANT

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        assert not hud.isVisible()  # never shown, as after a close
        context = _ctx("ex-deeper-3", "Why?", surface="capsule")
        thread.add_prompt(context, "claude")
        thread.mark_started(context)
        thread.add_reply(context, "Short.", shown_on="card", duration_sec=0.5)
        thread.set_state("ex-deeper-3", "running", "Writing a longer answer…")
        thread.add_part("ex-deeper-3", "reply", agent="middleman", text="Long.", form="long", shown_on="panel")
        thread.set_state("ex-deeper-3", "answered")
        assert presence.state == STATE_DORMANT and not hud.isVisible()
    finally:
        hud.close()


# ---- #063 MM4 step 3: streaming answers, tool lines and the reader's place -----------------------------------
#
# The panel is shown with WA_DontShowOnScreen (real layout, nothing on the desktop). A formula's image comes
# from a stub renderer the test controls, so what is on screen never depends on a worker thread, and nothing
# sleeps: the only events processed are the ones a test asks for.

import collections  # noqa: E402

from PyQt6.QtCore import QPoint, pyqtSignal as _pyqtSignal  # noqa: E402
from PyQt6.QtGui import QImage, QTextCharFormat  # noqa: E402

import src.chat_widget as chat_widget_module  # noqa: E402
from src import stream_text  # noqa: E402
from src.chat_widget import PENDING_MATH_MARK, MathTextView  # noqa: E402
from src.hud import (  # noqa: E402
    PartView,
    StreamingBody,
    ToolLine,
    _block_map,
    format_tool_line,
    paragraph_gap,
)


class _StubRenderer(QObject):
    """Answers for the sources in `ready` (all of them with `all_ready`); `rendered` is emitted by the test."""

    rendered = _pyqtSignal(object)

    def __init__(self, *, all_ready: bool = False) -> None:
        super().__init__()
        self.all_ready = all_ready
        self.ready: set = set()

    def request(self, source, display, font=None, colour="#e9e9ed", dpr=1.0):
        if not (self.all_ready or source in self.ready):
            return None
        image = QImage(30, 14, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0xFF00AA00)
        image.vertical_alignment = QTextCharFormat.VerticalAlignment.AlignMiddle
        return image

    def is_failed(self, key):
        return False


@pytest.fixture
def stub(monkeypatch):
    renderer = _StubRenderer(all_ready=True)
    monkeypatch.setattr(chat_widget_module, "shared_math_renderer", lambda: renderer)
    return renderer


@pytest.fixture
def small_chunks(monkeypatch):
    """Chunks of 40 words, so a short test text has many of them."""
    monkeypatch.setattr(stream_text, "CHUNK_WORDS", 40)
    return 40


def _answer(words: int) -> str:
    from test_stream_text import _answer as build

    return build(words=words)


def _mm_exchange(thread, exchange_id="mm-1", prompt="Explain eigenvalues at length"):
    ctx = _ctx(exchange_id, prompt, surface="hud")
    thread.add_prompt(ctx, "claude", target="middleman")
    thread.mark_started(ctx, target="middleman")
    return ctx


def _stream_panel(app, *, height: int = 240):
    thread = Thread("timeline", run_async=False)
    panel = ReadingPanel(thread)
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    panel.resize(HUD_CONFIG.width, height)
    panel.show()
    return thread, panel


def _fill_above(thread, count: int = 3) -> None:
    for i in range(count):
        c = _ctx(f"fl-{i}", f"Earlier question {i}")
        thread.add_prompt(c, "claude")
        thread.add_reply(c, f"Earlier answer {i}.\n\nWith a second paragraph {i}.", shown_on="panel")


def _part_view(panel, exchange_id) -> PartView:
    return [pv for pv in panel.view_for(exchange_id).part_views if pv.part.kind == "reply"][0]


def _stream_to(app, thread, exchange_id, doc, ends):
    """Streams `doc` up to each of `ends`, letting the event loop lay the views out between updates, as it
    does 120 ms apart in the app (the panel reads the views' positions)."""
    for end in ends:
        thread.set_partial(exchange_id, "middleman", doc[:end])
        for _ in range(4):  # a layout request takes a few turns to reach the outermost scroll area
            app.processEvents()


def _top_block(panel, pv, scroll_value: int):
    """The text block at the top of the panel's view: (key, its top relative to the view's top)."""
    top = scroll_value
    if pv.is_streaming:
        origin = panel._feed_y(pv.streaming_body)
        blocks = pv.streaming_body.block_map()
    else:
        origin = panel._feed_y(pv.body_view)
        blocks = _block_map([pv.body_view], pv.body_view.y())
    for key, y0, y1 in blocks:
        if origin + y1 > top:
            return key, origin + y0 - top
    raise AssertionError("no block at the top of the view")


def _position_of(panel, pv, key: str, occurrence: int = 0):
    origin = panel._feed_y(pv.body_view)
    matches = [y0 for k, y0, _y1 in _block_map([pv.body_view], pv.body_view.y()) if k == key]
    return origin + matches[occurrence]


# ---- the tool line --------------------------------------------------------------------------------


def test_the_tool_line_names_the_tools_in_order_of_first_use_with_repeats_counted():
    assert format_tool_line("middleman", ["Read"]) == "Middle-man used Read"
    assert format_tool_line("middleman", ["Read", "Grep"]) == "Middle-man used Read, Grep"
    assert format_tool_line("middleman", ["Read", "Grep", "Read", "Read"]) == "Middle-man used Read \u00d73, Grep"
    assert format_tool_line("middleman", ["Grep", "Read", "Grep"]) == "Middle-man used Grep \u00d72, Read"
    assert format_tool_line("frontline", ["Read"]) == "Frontline used Read"
    assert format_tool_line("someone", ["", "  "]) == "Someone used tool \u00d72"


@pytest.mark.medium
def test_consecutive_tool_parts_of_one_agent_are_one_muted_line_with_no_body_view(app):
    thread = Thread("timeline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        ctx = _mm_exchange(thread)
        for name in ("Read", "Grep", "Read", "Read"):
            thread.add_part(ctx.exchange_id, "tool", agent="middleman", text=name)
        view = panel.view_for(ctx.exchange_id)
        [line] = view.item_views
        assert isinstance(line, ToolLine) and view.part_views == []
        assert line.text() == "Middle-man used Read \u00d73, Grep" and line.names == ["Read", "Grep", "Read", "Read"]
        assert line.findChildren(MathTextView) == [] and not hasattr(line, "body_view")
        from src.theme import COLOR_TEXT_SECONDARY
        assert COLOR_TEXT_SECONDARY in line.styleSheet()  # spec 7.10: tool lines use color.text.secondary
        assert view.findChildren(MathTextView) == []  # no body view for any of it

        # one more tool of the same agent changes the same line in place
        thread.add_part(ctx.exchange_id, "tool", agent="middleman", text="Glob")
        assert view.item_views == [line] and line.text() == "Middle-man used Read \u00d73, Grep, Glob"
    finally:
        panel.close()


@pytest.mark.medium
def test_a_run_of_tool_parts_is_broken_by_another_part_or_another_agent(app):
    thread = Thread("timeline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        ctx = _mm_exchange(thread)
        for kind, agent, text in (
            ("tool", "middleman", "Read"), ("tool", "middleman", "Grep"), ("notice", "middleman", "Couldn't read C:/x"),
            ("tool", "middleman", "Read"), ("tool", "frontline", "Point"), ("tool", "frontline", "Point"),
        ):
            thread.add_part(ctx.exchange_id, kind, agent=agent, text=text)
        view = panel.view_for(ctx.exchange_id)
        assert [type(w).__name__ for w in view.item_views] == ["ToolLine", "PartView", "ToolLine", "ToolLine"]
        assert [w.text() for w in view.item_views if isinstance(w, ToolLine)] == [
            "Middle-man used Read, Grep", "Middle-man used Read", "Frontline used Point \u00d72"]
        # the notice is drawn as it always was: a part with a header and a body view
        notice = view.part_views[0]
        assert notice.header_label.text() == "Notice \u00b7 Middle-man"
        assert notice.body_view.text() == "Couldn't read C:/x" and not notice.body_view.isHidden()
        assert len(view.findChildren(MathTextView)) == 1
    finally:
        panel.close()


@pytest.mark.medium
def test_a_tool_part_after_a_finished_reply_is_a_new_line_below_it_and_leaves_no_stale_widget(app):
    thread = Thread("timeline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        ctx = _mm_exchange(thread)
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text="The answer.", form="long", shown_on="panel")
        view = panel.view_for(ctx.exchange_id)
        assert [type(w).__name__ for w in view.item_views] == ["PartView"]
        # a tool part added after a finished reply is a new item below it
        thread.add_part(ctx.exchange_id, "tool", agent="middleman", text="Read")
        assert [type(w).__name__ for w in view.item_views] == ["PartView", "ToolLine"]
        assert view.part_views == [view.item_views[0]]
        assert view.parts_layout.count() == 2
    finally:
        panel.close()


@pytest.mark.medium
def test_a_frontline_exchange_is_built_as_before(app):
    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    try:
        ctx = _ctx("fl-1", "Where is the save button?")
        thread.add_prompt(ctx, "claude")
        thread.add_reply(ctx, "Top left, the floppy disk icon.", shown_on="card", duration_sec=1.0)
        view = panel.view_for("fl-1")
        assert view.item_views == view.part_views and len(view.part_views) == 1
        pv = view.part_views[0]
        assert pv.streaming_body is None and not pv.is_streaming and not pv.body_view.isHidden()
        assert pv.body_view.pending_mark is False and pv.body_view.text() == "Top left, the floppy disk icon."
        assert pv.findChildren(StreamingBody) == [] and pv.layout().count() == 3  # header, body, note
    finally:
        panel.close()


# ---- the streaming column --------------------------------------------------------------------------


@pytest.mark.medium
def test_a_partial_reply_is_sealed_views_plus_one_live_view_and_an_update_sets_only_the_live_one(
        app, stub, small_chunks):
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        doc = _answer(500)
        pv = None
        sealed_sources: list = []
        for end in range(150, len(doc) + 150, 150):
            text = doc[:end]
            thread.set_partial(ctx.exchange_id, "middleman", text)
            pv = _part_view(panel, ctx.exchange_id)
            body = pv.streaming_body
            assert pv.is_streaming and pv.body_view.isHidden() and body is not None
            # the part's normal body view is hidden and empty while the column draws the reply
            assert pv.body_view.markdown_source == ""
            now = [v.markdown_source for v in body.sealed_views]
            assert now[:len(sealed_sources)] == sealed_sources  # a sealed view never gets new text
            sealed_sources = now
            sealed, live = stream_text.split_chunks(text)
            assert [c.rstrip() for c in sealed] == now
            assert body.live_view.markdown_source == live.rstrip()
        assert len(sealed_sources) >= 5
        body = pv.streaming_body
        assert body.views == [*body.sealed_views, body.live_view] and body.layout().count() == len(body.views)
        assert all(isinstance(v, MathTextView) and v.pending_mark for v in body.views)
        assert body.layout().spacing() == paragraph_gap(body.live_view.font())
    finally:
        panel.close()


@pytest.mark.medium
def test_a_sealed_views_document_is_built_once_the_live_view_holds_one_chunk_and_an_update_builds_one_view(
        app, stub, small_chunks, monkeypatch):
    builds: collections.Counter = collections.Counter()
    original = MathTextView._rebuild_document

    def counting(self, width=0.0):
        if self.markdown_source:
            builds[id(self)] += 1
        return original(self, width)

    monkeypatch.setattr(MathTextView, "_rebuild_document", counting)
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        doc = _answer(600)
        sealed_at_seal: dict = {}
        updates = 0
        for end in range(40, len(doc) + 40, 40):
            text = doc[:end]
            before_total = sum(builds.values())
            pv = None
            thread.set_partial(ctx.exchange_id, "middleman", text)
            pv = _part_view(panel, ctx.exchange_id)
            body = pv.streaming_body
            sealed_now = len(body.sealed_views)
            built = sum(builds.values()) - before_total
            # one view is rebuilt per update; the update that seals a chunk may also build the next live view
            newly = sealed_now - len(sealed_at_seal)
            assert built <= 1 + newly, f"{built} views rebuilt by one update (sealed {newly})"
            for view in body.sealed_views:
                sealed_at_seal.setdefault(id(view), builds[id(view)])
            # the live view never holds more than one chunk and the tail
            assert stream_text.split_chunks(body.live_view.markdown_source)[0] == []
            updates += 1
        body = _part_view(panel, ctx.exchange_id).streaming_body
        assert updates > 50 and len(body.sealed_views) >= 8
        # across the whole stream no sealed view was built again after it was sealed
        assert all(builds[id(view)] == sealed_at_seal[id(view)] for view in body.sealed_views)
        # a sealed view's document was built at most twice: while it was the live view's tail, then once
        # more only if the chunk's final text differed from what the live view last showed
        assert max(builds[id(view)] for view in body.sealed_views) <= max(
            sealed_at_seal[id(view)] for view in body.sealed_views)
    finally:
        panel.close()


@pytest.mark.medium
def test_an_update_that_adds_only_blank_space_or_nothing_new_rebuilds_nothing(app, stub, small_chunks, monkeypatch):
    builds: list = []
    original = MathTextView._rebuild_document
    monkeypatch.setattr(MathTextView, "_rebuild_document",
                        lambda self, width=0.0: (builds.append(self.markdown_source) if self.markdown_source else None,
                                                 original(self, width))[1])
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        thread.set_partial(ctx.exchange_id, "middleman", "A first paragraph of text.")
        thread.set_partial(ctx.exchange_id, "middleman", "A first paragraph of text.")  # the view learns its width
        count = len(builds)
        thread.set_partial(ctx.exchange_id, "middleman", "A first paragraph of text.")  # nothing new
        thread.set_partial(ctx.exchange_id, "middleman", "A first paragraph of text.\n")  # only a line break
        assert len(builds) == count
        thread.set_partial(ctx.exchange_id, "middleman", "A first paragraph of text. More.")
        assert len(builds) == count + 1
    finally:
        panel.close()


@pytest.mark.medium
def test_a_panel_opened_in_the_middle_of_a_stream_draws_the_column_from_the_text_so_far(app, stub, small_chunks):
    thread = Thread("timeline", run_async=False)
    ctx = _mm_exchange(thread)
    doc = _answer(300)
    thread.set_partial(ctx.exchange_id, "middleman", doc[:2500])
    panel = ReadingPanel(thread)
    try:
        pv = _part_view(panel, ctx.exchange_id)
        assert pv.is_streaming and pv.body_view.markdown_source == ""
        sealed, live = stream_text.split_chunks(doc[:2500])
        assert [v.markdown_source for v in pv.streaming_body.sealed_views] == [c.rstrip() for c in sealed]
        assert pv.streaming_body.live_view.markdown_source == live.rstrip()
    finally:
        panel.close()


@pytest.mark.medium
def test_a_text_that_does_not_continue_the_sealed_chunks_starts_the_column_over(app, stub, small_chunks):
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        doc = _answer(300)
        thread.set_partial(ctx.exchange_id, "middleman", doc[:3000])
        body = _part_view(panel, ctx.exchange_id).streaming_body
        assert len(body.sealed_views) >= 2
        thread.set_partial(ctx.exchange_id, "middleman", "Something else entirely.")
        assert body.sealed_views == [] and body.live_view.markdown_source == "Something else entirely."
        assert body.layout().count() == 1
    finally:
        panel.close()


@pytest.mark.medium
def test_the_streaming_column_reads_like_one_document(app, stub, small_chunks):
    """The views are spaced by one paragraph gap, so the column is as tall as the same text drawn as one
    document: here exactly equal; the one case that differs is a table, whose margin a document drops."""
    from PyQt6.QtWidgets import QVBoxLayout, QWidget

    doc = _answer(450)
    width = 420
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    one = MathTextView("", host)
    column = StreamingBody(host, font=one.font(), text_color="#e9e9ed")
    layout.addWidget(one)
    layout.addWidget(column)
    host.resize(width, 5000)
    one.set_markdown(doc)
    column.set_text(doc)
    for view in [one, *column.views]:
        view._rebuild_document(float(width))
    visible = [v for v in column.views if not v.isHidden()]
    assert len(visible) >= 5
    column_height = sum(v.heightForWidth(width) for v in visible) + column.layout().spacing() * (len(visible) - 1)
    one_height = one.heightForWidth(width)
    print(f"\n[column] {len(visible)} views: {column_height} px; one document: {one_height} px")
    assert abs(column_height - one_height) <= 6 * 2  # a table's margin is the only difference; this text has two
    host.close()


# ---- a formula in a streaming view ------------------------------------------------------------------


@pytest.mark.medium
def test_a_formula_that_is_not_ready_is_a_mark_in_a_streaming_view_and_each_view_redraws_for_its_own(
        app, monkeypatch, small_chunks):
    renderer = _StubRenderer()
    monkeypatch.setattr(chat_widget_module, "shared_math_renderer", lambda: renderer)
    builds: collections.Counter = collections.Counter()
    original = MathTextView._rebuild_document
    monkeypatch.setattr(MathTextView, "_rebuild_document",
                        lambda self, width=0.0: (builds.update([id(self)]) if self.markdown_source else None,
                                                 original(self, width))[1])
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        filler = " ".join(["word"] * 60)
        text = f"First paragraph with $a_1$ inside. {filler}\n\nSecond paragraph with $b_2$ inside."
        thread.set_partial(ctx.exchange_id, "middleman", text)
        body = _part_view(panel, ctx.exchange_id).streaming_body
        assert len(body.sealed_views) == 1
        first, live = body.sealed_views[0], body.live_view
        for view, source in ((first, "a_1"), (live, "b_2")):
            plain = view.document().toPlainText()
            assert PENDING_MATH_MARK in plain and source not in plain and "$" not in plain
        assert first.pending_mark and live.pending_mark

        before = (builds[id(first)], builds[id(live)])
        renderer.ready.add("b_2")
        for key in list(live._pending_keys):
            renderer.rendered.emit(key)
        assert (builds[id(first)], builds[id(live)]) == (before[0], before[1] + 1)  # only the live view
        assert PENDING_MATH_MARK not in live.document().toPlainText() and "<img" in live.document().toHtml()
        assert PENDING_MATH_MARK in first.document().toPlainText()

        renderer.ready.add("a_1")
        for key in list(first._pending_keys):
            renderer.rendered.emit(key)
        assert (builds[id(first)], builds[id(live)]) == (before[0] + 1, before[1] + 1)  # now the sealed one
        assert "<img" in first.document().toHtml() and PENDING_MATH_MARK not in first.document().toPlainText()
    finally:
        panel.close()


# ---- the swap to one document ------------------------------------------------------------------------


@pytest.mark.medium
def test_the_final_part_is_one_document_in_the_normal_body_view_and_the_column_is_gone(app, stub, small_chunks):
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        doc = _answer(300)
        for end in range(300, len(doc), 700):
            thread.set_partial(ctx.exchange_id, "middleman", doc[:end])
        pv = _part_view(panel, ctx.exchange_id)
        column = pv.streaming_body
        assert column is not None and len(column.sealed_views) >= 3
        old_views = list(column.views)

        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=doc, form="long", shown_on="panel",
                        duration_sec=2.0)
        assert pv.streaming_body is None and not pv.is_streaming
        assert pv.findChildren(StreamingBody) == []
        assert pv.layout().count() == 3  # header, the body view, the note: no column, no stale sealed views
        assert not pv.body_view.isHidden() and pv.body_view.markdown_source == doc
        assert pv.header_label.text() == "Long \u00b7 Middle-man \u00b7 shown in panel \u00b7 2s"
        assert [v for v in pv.findChildren(MathTextView) if not v.isHidden()] == [pv.body_view]
        assert column.parent() is None and column.isHidden()  # the column, with every view in it, left the part
        assert all(view.parent() is column for view in old_views)

        # one document, selectable from start to end, LaTeX kept on copy
        cursor = pv.body_view.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        pv.body_view.setTextCursor(cursor)
        copied = pv.body_view.createMimeDataFromSelection().text()
        assert "## Part 1" not in copied  # a heading's marks aren't text; its words are
        assert "Part 1:" in copied and "$a_{0}$" in copied and "\\frac{a}{b}" in copied
        assert copied.index("Part 1:") < copied.index("$a_{0}$")
        assert copied.rstrip().endswith(doc.rstrip().split()[-1])  # from the first word to the last
        flags = pv.body_view.textInteractionFlags()
        assert flags & Qt.TextInteractionFlag.TextSelectableByMouse and flags & Qt.TextInteractionFlag.TextSelectableByKeyboard

        # and a later update of the exchange leaves it alone
        thread.set_state(ctx.exchange_id, "answered")
        assert pv.streaming_body is None and pv.body_view.markdown_source == doc
    finally:
        panel.close()


@pytest.mark.medium
def test_the_swap_draws_the_document_once_at_the_columns_width(app, stub, small_chunks, monkeypatch):
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        doc = _answer(300)
        thread.set_partial(ctx.exchange_id, "middleman", doc[:4000])
        pv = _part_view(panel, ctx.exchange_id)
        sources: list = []
        original = MathTextView._rebuild_document
        monkeypatch.setattr(MathTextView, "_rebuild_document",
                            lambda self, width=0.0: (sources.append((self.markdown_source, width)) if self.markdown_source
                                                     else None, original(self, width))[1])
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=doc, form="long", shown_on="panel")
        drawn = [(s, w) for s, w in sources if s == doc]
        assert len(drawn) == 1 and drawn[0][1] > 0  # one draw of the whole text, at a real width
        assert pv.body_view.pending_mark is True
    finally:
        panel.close()


@pytest.mark.medium
def test_the_swap_uses_pending_mark_for_unrendered_formulas_while_non_streamed_keeps_false(
        app, monkeypatch, small_chunks):
    renderer = _StubRenderer()
    monkeypatch.setattr(chat_widget_module, "shared_math_renderer", lambda: renderer)
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread, "mm-swap-pending")
        streamed = "First part of the answer with $a_1$ here."
        renderer.ready.add("a_1")
        thread.set_partial(ctx.exchange_id, "middleman", streamed)
        app.processEvents()
        pv = _part_view(panel, ctx.exchange_id)
        assert pv.is_streaming

        # Swap to finished reply with a formula closed at the very end
        final = streamed + "\n\nConclusion follows from $b_2 + c_3$."
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=final, form="long", shown_on="panel")
        app.processEvents()

        assert not pv.is_streaming and pv.streaming_body is None
        assert pv.body_view.pending_mark is True
        plain = pv.body_view.document().toPlainText()
        assert "b_2" not in plain and "$b_2 + c_3$" not in plain
        assert PENDING_MATH_MARK in plain

        # Non-streamed exchange keeps pending_mark=False and shows source when formula image not ready
        ctx2 = _ctx("fl-direct", "Quick question")
        thread.add_prompt(ctx2, "claude")
        thread.add_reply(ctx2, "Direct answer with $d_4$.", shown_on="panel")
        app.processEvents()
        pv2 = panel.view_for("fl-direct").part_views[0]
        assert pv2.body_view.pending_mark is False
        plain2 = pv2.body_view.document().toPlainText()
        assert "$d_4$" in plain2

        # When the renderer finishes the swapped formula, it turns into an image
        renderer.ready.add("b_2 + c_3")
        for key in list(pv.body_view._pending_keys):
            renderer.rendered.emit(key)
        app.processEvents()
        plain_after = pv.body_view.document().toPlainText()
        assert PENDING_MATH_MARK not in plain_after and "b_2" not in plain_after
        assert "<img" in pv.body_view.document().toHtml()
    finally:
        panel.close()


@pytest.mark.medium
def test_at_the_bottom_the_panel_follows_the_stream_and_stays_at_the_bottom_across_the_swap(app, stub, small_chunks):
    thread, panel = _stream_panel(app)
    try:
        _fill_above(thread)
        ctx = _mm_exchange(thread)
        doc = _answer(400)
        for end in range(200, len(doc), 600):
            thread.set_partial(ctx.exchange_id, "middleman", doc[:end])
            assert panel.is_at_bottom(), f"stopped following at {end}"
        bar = panel.verticalScrollBar()
        assert bar.maximum() > 0 and bar.value() == bar.maximum()
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=doc, form="long", shown_on="panel")
        thread.set_state(ctx.exchange_id, "answered")
        assert panel.is_at_bottom() and bar.value() == bar.maximum()
    finally:
        panel.close()


@pytest.mark.medium
def test_scrolled_up_the_view_stays_put_while_the_answer_grows(app, stub, small_chunks):
    thread, panel = _stream_panel(app, height=160)
    try:
        _fill_above(thread)
        ctx = _mm_exchange(thread)
        doc = _answer(900)
        _stream_to(app, thread, ctx.exchange_id, doc, [3000])
        bar = panel.verticalScrollBar()
        body = _part_view(panel, ctx.exchange_id).streaming_body
        panel._adjusting_scroll = True
        bar.setValue(panel._feed_y(body) + body.height() // 2)
        panel._adjusting_scroll = False
        value = bar.value()
        assert not panel.is_at_bottom()
        key, rel = _top_block(panel, _part_view(panel, ctx.exchange_id), value)
        for end in range(3200, len(doc), 600):
            _stream_to(app, thread, ctx.exchange_id, doc, [end])
            assert bar.value() == value and not panel.is_at_bottom()
        assert _top_block(panel, _part_view(panel, ctx.exchange_id), value) == (key, rel)
    finally:
        panel.close()


@pytest.mark.medium
@pytest.mark.parametrize("fraction", [0.25, 0.5, 0.8])
def test_the_swap_keeps_the_top_of_the_view_at_any_place_in_the_answer(app, stub, small_chunks, fraction):
    thread, panel = _stream_panel(app, height=160)
    try:
        _fill_above(thread)
        ctx = _mm_exchange(thread)
        doc = _answer(900)
        _stream_to(app, thread, ctx.exchange_id, doc, [*range(300, len(doc), 700), len(doc)])
        pv = _part_view(panel, ctx.exchange_id)
        bar = panel.verticalScrollBar()
        top = panel._feed_y(pv.streaming_body) + int(pv.streaming_body.height() * fraction)
        panel._adjusting_scroll = True
        bar.setValue(top)
        panel._adjusting_scroll = False
        key, rel = _top_block(panel, pv, bar.value())
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=doc, form="long", shown_on="panel")
        assert pv.streaming_body is None and not panel.is_at_bottom()
        after_key, after_rel = _top_block(panel, pv, bar.value())
        assert after_key == key and abs(after_rel - rel) <= 3, (rel, after_rel)
    finally:
        panel.close()


@pytest.mark.medium
def test_a_reader_below_the_streaming_exchange_keeps_their_place_while_it_grows_and_swaps(app, stub, small_chunks):
    """A [DEEPER] hand-off writes into an exchange that has later exchanges below it."""
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread, "mm-up")
        doc = _answer(450)
        _stream_to(app, thread, ctx.exchange_id, doc, [2000])
        _fill_above(thread, 8)  # eight exchanges below it
        for _ in range(4):
            app.processEvents()
        later = panel.view_for("fl-2")
        bar = panel.verticalScrollBar()
        panel._adjusting_scroll = True
        bar.setValue(panel._feed_y(later))
        panel._adjusting_scroll = False

        def place() -> int:
            return panel._feed_y(later) - bar.value()

        assert place() == 0
        for end in range(2400, len(doc), 700):
            _stream_to(app, thread, ctx.exchange_id, doc, [end])
            assert abs(place()) <= 1, end
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=doc, form="long", shown_on="panel")
        assert abs(place()) <= 4  # the swap moved everything below by the column's tiny height difference
    finally:
        panel.close()


@pytest.mark.medium
def test_the_panel_follows_late_growth_until_the_reader_scrolls_away(app):
    thread, panel = _stream_panel(app, height=120)
    try:
        _fill_above(thread, 4)
        bar = panel.verticalScrollBar()
        assert panel.is_at_bottom() and bar.maximum() > 0
        # content grows by itself (a formula's image arriving): a reader at the bottom stays there
        grown = bar.maximum() + 40
        bar.setRange(0, grown)
        assert bar.value() == grown and panel.is_at_bottom()
        # the reader scrolls up: late growth no longer moves them
        bar.setValue(10)
        bar.setRange(0, grown + 40)
        assert bar.value() == 10
        # and back to the bottom: following again
        bar.setValue(bar.maximum())
        bar.setRange(0, bar.maximum() + 25)
        assert panel.is_at_bottom()
    finally:
        panel.close()


# ---- the answer wake ---------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_whole_stream_wakes_nothing_and_the_completion_wakes_once(app, tmp_path, fake_win32, stub, small_chunks):
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE

    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    wakes: list = []
    original = presence.answer_arrived
    presence.answer_arrived = lambda *a, **k: (wakes.append(1), original(*a, **k))[1]
    try:
        hud.move(610, 237)
        hud.show()
        assert presence.state == STATE_DORMANT
        ctx = _mm_exchange(thread)
        thread.add_part(ctx.exchange_id, "tool", agent="middleman", text="Read")
        doc = _answer(300)
        for end in range(100, len(doc), 100):
            thread.set_partial(ctx.exchange_id, "middleman", doc[:end])
            thread.set_status("claude", "Writing\u2026", target="middleman")
        assert wakes == [] and presence.state == STATE_DORMANT and hud.reading_panel.isHidden()
        assert thread.get(ctx.exchange_id).state == "running"

        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=doc, form="long", shown_on="panel",
                        duration_sec=1.0)
        assert wakes == [] and presence.state == STATE_DORMANT  # the part alone isn't the end: the state is
        thread.set_state(ctx.exchange_id, "answered")
        assert wakes == [1] and presence.state == STATE_IN_USE and not hud.reading_panel.isHidden()
        thread.exchange_updated.emit(ctx.exchange_id)  # more updates of the finished exchange wake nothing
        assert wakes == [1]
    finally:
        hud.close()


@pytest.mark.medium
def test_the_unread_mark_is_set_once_when_the_answer_completes_not_during_the_stream(
        app, tmp_path, fake_win32, stub, small_chunks):
    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    wakes: list = []
    original = presence.answer_arrived
    presence.answer_arrived = lambda *a, **k: (wakes.append(1), original(*a, **k))[1]
    try:
        hud.move(610, 237)
        hud.show()
        hud.minimize_hud()
        assert hud.unread_dot_visible is False
        ctx = _mm_exchange(thread)
        doc = _answer(300)
        for end in range(100, len(doc), 100):
            thread.set_partial(ctx.exchange_id, "middleman", doc[:end])
            assert hud.unread_dot_visible is False
        assert wakes == []
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=doc, form="long", shown_on="panel")
        thread.set_state(ctx.exchange_id, "answered")
        assert hud.unread_dot_visible is True and wakes == [1]
        thread.exchange_updated.emit(ctx.exchange_id)
        assert wakes == [1]
    finally:
        hud.close()


@pytest.mark.medium
def test_a_sealed_view_redraws_for_a_width_change_and_nothing_else(app, stub, small_chunks, monkeypatch):
    builds: collections.Counter = collections.Counter()
    original = MathTextView._rebuild_document
    monkeypatch.setattr(MathTextView, "_rebuild_document",
                        lambda self, width=0.0: (builds.update([id(self)]) if self.markdown_source else None,
                                                 original(self, width))[1])
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread)
        doc = _answer(300)
        _stream_to(app, thread, ctx.exchange_id, doc, [3500])
        body = _part_view(panel, ctx.exchange_id).streaming_body
        math_views = [v for v in body.sealed_views if v._has_math]
        assert math_views
        for view in body.sealed_views:
            view.flush_deferred_rebuild()
        sources = [v.markdown_source for v in body.sealed_views]
        before = {id(v): builds[id(v)] for v in body.sealed_views}
        _stream_to(app, thread, ctx.exchange_id, doc, [3600, 3700])  # more text: no sealed view is touched
        for view in body.sealed_views:
            view.flush_deferred_rebuild()
        assert {key: builds[key] for key in before} == before

        view = math_views[0]
        view.resize(view.width() - 60, view.height())  # a width change: the view with formulas draws again
        view.flush_deferred_rebuild()
        assert builds[id(view)] == before[id(view)] + 1
        assert [v.markdown_source for v in body.sealed_views] == sources  # its text never changed
    finally:
        panel.close()


# ---- MM4 Finding Group 1 (S1, S2, S4) -----------------------------------------------------------------


@pytest.mark.medium
def test_notice_or_tool_mid_stream_preserves_sealed_views_and_streaming_part(app, stub, small_chunks):
    """S1: A notice or tool line inserted mid-stream reconciles by identity, keeping the streaming
    PartView and all sealed chunk views intact rather than rebuilding from scratch (#063 MM4)."""
    thread, panel = _stream_panel(app)
    try:
        ctx = _mm_exchange(thread, "mm-mid")
        doc = _answer(300)
        _stream_to(app, thread, ctx.exchange_id, doc, [3500])
        pv = _part_view(panel, ctx.exchange_id)
        assert pv.is_streaming
        sealed_before = list(pv.streaming_body.sealed_views)
        assert len(sealed_before) >= 3

        # Add a notice mid-stream
        thread.add_part(ctx.exchange_id, "notice", agent="middleman", text="Reading context...")
        for _ in range(4):
            app.processEvents()

        pv_after_notice = _part_view(panel, ctx.exchange_id)
        assert pv_after_notice is pv
        assert list(pv_after_notice.streaming_body.sealed_views[:len(sealed_before)]) == sealed_before

        # Add a tool part mid-stream
        thread.add_part(ctx.exchange_id, "tool", agent="middleman", text="Read x1")
        for _ in range(4):
            app.processEvents()

        pv_after_tool = _part_view(panel, ctx.exchange_id)
        assert pv_after_tool is pv
        assert list(pv_after_tool.streaming_body.sealed_views[:len(sealed_before)]) == sealed_before
    finally:
        panel.close()


@pytest.mark.medium
def test_first_partial_of_middleman_answer_keeps_reader_below_in_place(app, stub, small_chunks):
    """S2: The first partial of an answer keeps a reader reading a later exchange below it anchored
    in place without moving on screen (#063 MM4)."""
    thread, panel = _stream_panel(app)
    try:
        c = _mm_exchange(thread, "mm-first")
        thread.add_part(c.exchange_id, "tool", agent="middleman", text="Read")
        _fill_above(thread, 8)
        for _ in range(4):
            app.processEvents()
        later = panel.view_for("fl-2")
        bar = panel.verticalScrollBar()
        panel._adjusting_scroll = True
        bar.setValue(panel._feed_y(later))
        panel._adjusting_scroll = False
        panel._follow_bottom = False
        assert not panel.is_at_bottom()
        before = panel._feed_y(later) - bar.value()

        thread.set_partial(c.exchange_id, "middleman", _answer(300)[:80])
        for _ in range(4):
            app.processEvents()
        after = panel._feed_y(later) - bar.value()
        assert abs(after - before) <= 2, f"exchange below moved by {after - before} px"
    finally:
        panel.close()


@pytest.mark.medium
def test_first_partial_of_handoff_keeps_reader_below_in_place(app, stub, small_chunks):
    """S2: The first partial of a [DEEPER] hand-off keeps a reader reading a later exchange below it
    anchored in place without moving on screen (#063 MM4)."""
    thread, panel = _stream_panel(app)
    try:
        c = _ctx("fl-deeper", "Why is sqrt 2 irrational?", surface="capsule")
        thread.add_prompt(c, "claude")
        thread.add_reply(c, "Because no fraction squares to 2. Want the proof?", shown_on="card")
        thread.set_state(c.exchange_id, "running", "Writing a longer answer…")
        _fill_above(thread, 8)
        for _ in range(4):
            app.processEvents()
        later = panel.view_for("fl-2")
        bar = panel.verticalScrollBar()
        panel._adjusting_scroll = True
        bar.setValue(panel._feed_y(later))
        panel._adjusting_scroll = False
        panel._follow_bottom = False
        assert not panel.is_at_bottom()
        before = panel._feed_y(later) - bar.value()

        thread.set_partial(c.exchange_id, "middleman", _answer(300)[:80])
        for _ in range(4):
            app.processEvents()
        after = panel._feed_y(later) - bar.value()
        assert abs(after - before) <= 2, f"exchange below moved by {after - before} px"
    finally:
        panel.close()


@pytest.mark.medium
def test_streaming_update_keep_width_skips_full_feed_measurement(app, stub, small_chunks, monkeypatch):
    """S4: Streaming exchange updates size the feed incrementally and avoid calling
    _measured_feed_height across loaded exchanges (#063 MM4)."""
    thread, panel = _stream_panel(app)
    try:
        _fill_above(thread, 10)
        c = _mm_exchange(thread, "mm-scale")
        doc = _answer(300)
        _stream_to(app, thread, c.exchange_id, doc, [200])

        measured_count = 0
        original_measured = panel._measured_feed_height

        def counting_measured():
            nonlocal measured_count
            measured_count += 1
            return original_measured()

        monkeypatch.setattr(panel, "_measured_feed_height", counting_measured)
        thread.set_partial(c.exchange_id, "middleman", doc[:400])
        assert measured_count == 0, "keep_width update called _measured_feed_height"
    finally:
        panel.close()

@pytest.mark.medium
def test_hud_controls_have_no_focus(app, tmp_path, fake_win32):
    """R1: Every HUD control sets NoFocus explicitly so clicks never steal caret focus."""
    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    try:
        assert hud.model_badge.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert hud.send_button.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert hud.camera_button.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert hud.target_chip.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert hud.pin_button.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert hud.keep_shown_button.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert hud.minimize_button.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert hud.close_button.focusPolicy() == Qt.FocusPolicy.NoFocus
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_prompt_placeholder_follows_target(app, tmp_path, fake_win32):
    """R6, Decision 10: Placeholder follows target between middle-man and frontline."""
    # When middleman is available, starts on middleman
    hud, pool, *_ = _target_hud(tmp_path, _FakeTurns())
    try:
        assert hud.target == "middleman"
        assert hud.input_box.placeholderText() == "Ask the Middleman for anything"

        hud.set_target("frontline")
        assert hud.target == "frontline"
        assert hud.input_box.placeholderText() == "Ask the Frontline anything"

        hud.set_target("middleman")
        assert hud.input_box.placeholderText() == "Ask the Middleman for anything"
    finally:
        hud.close()

    # When middleman is not available, starts on frontline
    plain_hud, *_ = _target_hud(tmp_path / "plain", enabled=False)
    try:
        assert plain_hud.target == "frontline"
        assert plain_hud.input_box.placeholderText() == "Ask the Frontline anything"
    finally:
        plain_hud.close()


@pytest.mark.medium
def test_hud_placeholder_repaint_on_set_target(app, tmp_path, fake_win32):
    """F2 (B4): changing target on a shown empty HUD repaints the viewport, and repeat text is a no-op."""
    hud, pool, *_ = _target_hud(tmp_path, _FakeTurns())
    try:
        hud.show()
        hud.input_box.setPlainText("")
        app.processEvents()

        updates = []
        orig_update = hud.input_box.viewport().update
        hud.input_box.viewport().update = lambda: (updates.append(1), orig_update())

        hud.set_target("frontline")
        assert len(updates) >= 1
        assert hud.input_box.placeholderText() == "Ask the Frontline anything"

        count_before = len(updates)
        hud.input_box.setPlaceholderText("Ask the Frontline anything")
        assert len(updates) == count_before
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_prompt_key_handling_with_qtest(app, tmp_path, fake_win32):
    """R1, Decision 3: Real Qt delivery via QTest.keyClick on HudPromptEdit."""
    from PyQt6.QtTest import QTest

    turns = _FakeTurns()
    hud, pool, *_ = _target_hud(tmp_path, turns)
    try:
        hud.summon(previous_hwnd=0x4321)
        hud.input_box.setFocus()
        app.processEvents()

        # 1. Up on line 1 and Down on last line do not cycle engine and do not bubble
        hud.input_box.setText("line 1\nline 2")
        hud.input_box.setCursorPosition(0)  # cursor on line 1
        assert turns.switches == 0
        QTest.keyClick(hud.input_box, Qt.Key.Key_Up)
        app.processEvents()
        assert turns.switches == 0  # Did not cycle engine!

        hud.input_box.setCursorPosition(len(hud.input_box.text()))  # cursor on last line
        QTest.keyClick(hud.input_box, Qt.Key.Key_Down)
        app.processEvents()
        assert turns.switches == 0  # Did not cycle engine!

        # 2. Tab cycles engine and does not insert \t
        hud.input_box.setText("prompt text")
        QTest.keyClick(hud.input_box, Qt.Key.Key_Tab)
        app.processEvents()
        assert turns.switches == 1  # Engine cycled!
        assert hud.input_box.text() == "prompt text"  # No \t inserted!

        # 3. Backtab is swallowed without changing focus
        QTest.keyClick(hud.input_box, Qt.Key.Key_Backtab)
        app.processEvents()
        assert hud.focusWidget() is hud.input_box
        assert hud.input_box.text() == "prompt text"

        # 4. Enter inserts a newline \n
        hud.input_box.clear()
        hud.input_box.setText("first")
        hud.input_box.setCursorPosition(len("first"))
        QTest.keyClick(hud.input_box, Qt.Key.Key_Return)
        assert hud.input_box.text() == "first\n"

        # 5. Multi-line text survives submit, but whitespace-only is not sent
        # Whitespace-only:
        hud.input_box.setText("\n   \n\t  \n")
        assert hud.submit() is False
        assert len(turns.submitted) == 0

        # Multi-line text:
        hud.input_box.setText("first line\nsecond line")
        assert hud.submit() is True
        assert len(turns.submitted) == 1
        assert turns.submitted[0][0] == "first line\nsecond line"
        assert hud.input_box.text() == ""

        # 6. Esc returns focus (#090)
        hud.summon(previous_hwnd=0x9999)
        fake_win32["set_foreground_calls"].clear()
        QTest.keyClick(hud.input_box, Qt.Key.Key_Escape)
        app.processEvents()
        assert 0x9999 in fake_win32["set_foreground_calls"]

        # 7. Shift + Esc cancels
        assert turns.cancels == 0
        QTest.keyClick(hud.input_box, Qt.Key.Key_Escape, Qt.KeyboardModifier.ShiftModifier)
        app.processEvents()
        assert turns.cancels == 1

        # 8. Alt + F1 hands off
        handed = []
        bar = SimpleNamespace(
            set_hud=lambda h: None,
            hand_off_text=lambda prompt, anchor, with_screenshot=False: (handed.append((prompt, with_screenshot)), True)[1],
        )
        hud.prompt_bar = bar
        hud.camera_button.setChecked(True)
        hud.input_box.setText("handoff request")
        QTest.keyClick(hud.input_box, Qt.Key.Key_F1, Qt.KeyboardModifier.AltModifier)
        app.processEvents()
        assert handed == [("handoff request", True)]
        assert hud.input_box.text() == ""

        # 9. Ctrl + Shift + S toggles screenshot
        cam_before = hud.camera_button.isChecked()
        QTest.keyClick(
            hud.input_box,
            Qt.Key.Key_S,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        app.processEvents()
        assert hud.camera_button.isChecked() is not cam_before
    finally:
        hud.close()


@pytest.mark.medium
def test_hud_backtab_keeps_focus_on_input_when_hud_inactive(app, tmp_path, fake_win32):
    """#117 AC #1: Shift+Tab leaves focus on hud.input_box with text unchanged even when HUD is inactive."""
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QWidget

    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    other = QWidget()
    try:
        hud.summon(previous_hwnd=1)
        hud.show()
        hud.input_box.setText("prompt text")
        hud.input_box.setFocus()
        app.processEvents()
        assert hud.focusWidget() is hud.input_box

        # Deactivate the HUD by activating another top-level window the test owns.
        other.resize(120, 80)
        other.show()
        other.activateWindow()
        QTest.qWaitForWindowActive(other, 50)
        app.processEvents()
        assert not hud.isActiveWindow(), "the HUD must be inactive for this test (#117 AC #1)"

        QTest.keyClick(hud.input_box, Qt.Key.Key_Backtab)
        app.processEvents()
        assert hud.focusWidget() is hud.input_box
        assert hud.input_box.text() == "prompt text"
    finally:
        other.close()
        hud.close()



# ---- Step S2b: Layout A2 Bar Tests (#096, #097) -----------------------------


def test_engine_label_helper():
    """Rule R9 & Decision 9: engine_label returns friendly name and optional effort."""
    from src.hud import engine_label

    # Claude variants
    assert engine_label("claude", model="claude-3-5-sonnet", effort="high") == ("Claude Sonnet", "High")
    assert engine_label("claude", model="claude-opus-4", effort=None) == ("Claude Opus", None)
    assert engine_label("claude", model="claude-haiku-3.5", effort=None) == ("Claude Haiku", None)
    assert engine_label("claude-3-7-sonnet", effort="medium") == ("Claude Sonnet", "Medium")
    # Claude with default effort
    name, eff = engine_label("claude")
    assert name in ("Claude Sonnet", "Claude Opus", "Claude")

    # AGY variants (gemini-3.8-flash-high -> AGY Flash, High)
    assert engine_label("agy", model="gemini-3.8-flash-high") == ("AGY Flash", "High")
    assert engine_label("agy", model="gemini-3.8-pro-low") == ("AGY Pro", "Low")
    assert engine_label("agy", model="gemini-3.8-flash", effort="medium") == ("AGY Flash", "Medium")
    assert engine_label("gemini-3.8-flash-high") == ("AGY Flash", "High")

    # Hermes Nemotron
    assert engine_label("hermes", effort=None) == ("Hermes Nemotron", None)
    assert engine_label("hermes", effort="low") == ("Hermes Nemotron", "Low")

    # Pi
    name_pi, eff_pi = engine_label("pi")
    assert "Pi" in name_pi

    # Unknown engine IDs returned raw, never raises
    assert engine_label("custom-engine-99") == ("custom-engine-99", None)
    assert engine_label("") == ("", None)
    assert engine_label(None) == ("", None)


@pytest.mark.medium
def test_layout_a2_prompt_input_at_least_340px_at_420px_hud_width(app, tmp_path, fake_win32):
    """Rule R8: Prompt input is at least 340 px wide at 420 px HUD width with and without target shown."""
    # With target chip
    hud_with_chip, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    try:
        hud_with_chip.summon(previous_hwnd=1)
        hud_with_chip.resize(420, hud_with_chip.height())
        hud_with_chip.show()
        app.processEvents()
        _assert_bar_fits(hud_with_chip)
        assert hud_with_chip.input_box.width() >= 340
    finally:
        hud_with_chip.close()

    # Without target chip
    hud_no_chip, *_ = _target_hud(tmp_path / "plain")
    try:
        hud_no_chip.summon(previous_hwnd=1)
        hud_no_chip.resize(420, hud_no_chip.height())
        hud_no_chip.show()
        app.processEvents()
        _assert_bar_fits(hud_no_chip)
        assert hud_no_chip.input_box.width() >= 340
    finally:
        hud_no_chip.close()


@pytest.mark.medium
def test_layout_a2_click_on_controls_leaves_caret_in_input(app, tmp_path, fake_win32):
    """Rule R6: Clicking on any bar control leaves caret / focus in prompt input."""
    from PyQt6.QtTest import QTest

    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    try:
        hud.summon(previous_hwnd=1)
        hud.show()
        app.processEvents()
        hud.input_box.setFocus()
        assert hud.focusWidget() is hud.input_box

        for ctrl in (
            hud.target_chip,
            hud.keep_shown_button,
            hud.pin_button,
            hud.model_badge,
            hud.camera_button,
        ):
            if not ctrl.isHidden():
                QTest.mouseClick(ctrl, Qt.MouseButton.LeftButton)
                app.processEvents()
                assert hud.focusWidget() is hud.input_box, f"Focus lost after clicking {ctrl.objectName()}"
    finally:
        hud.close()


@pytest.mark.medium
def test_layout_a2_send_button_state(app, tmp_path, fake_win32):
    """Decision 10: Send button muted when empty, active lavender with arrow when text is entered."""
    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    try:
        hud.summon(previous_hwnd=1)
        assert hud.send_button.has_content is False

        hud.input_box.setText("Hello world")
        assert hud.send_button.has_content is True

        hud.input_box.setText("   \n  \t ")
        assert hud.send_button.has_content is False

        hud.input_box.setText("Real prompt")
        assert hud.send_button.has_content is True

        hud.input_box.clear()
        assert hud.send_button.has_content is False
    finally:
        hud.close()


@pytest.mark.medium
def test_layout_a2_keep_shown_behavior(app, tmp_path, fake_win32):
    """Decision 6, Rule R5 & Decision 8: Keep-shown window level behavior."""
    import json
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE, STATE_MINIMIZED

    state_file = tmp_path / "hud.json"
    state_file.write_text(json.dumps({"keep_shown": True}), encoding="utf-8")

    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    try:
        # 1. Restart with keep_shown: true checks button and presence stays dormant until summon
        assert hud.keep_shown is True
        assert hud.keep_shown_button.isChecked() is True
        assert presence.state == STATE_DORMANT

        # 2. Summon moves to in_use
        hud.summon(previous_hwnd=1)
        assert presence.state == STATE_IN_USE

        # 3. Simulate WM_ACTIVATE inactive / focus lost -> stays in_use
        presence.focus_out()
        presence.pointer_leave()
        presence.tick()
        assert presence.state == STATE_IN_USE

        # 4. Toggling keep-shown never activates window and saves hud.json
        hud.toggle_keep_shown()
        assert hud.keep_shown is False
        assert hud.keep_shown_button.isChecked() is False
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved.get("keep_shown") is False

        hud.set_keep_shown(True)
        assert hud.keep_shown is True
        assert hud.keep_shown_button.isChecked() is True
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved.get("keep_shown") is True

        # 5. Minimize -> restore keeps keep-shown state
        hud.minimize_hud()
        assert presence.state == STATE_MINIMIZED
        assert hud.keep_shown is True

        # 6. An answer while minimized sets unread dot
        assert presence.unread is False
        _add_hud_exchanges(thread, 1)
        ex = thread.exchanges[-1]
        ex.state = "answered"
        hud._on_thread_exchange_updated(ex.exchange_id)
        assert presence.unread is True
        assert hud.unread_dot_visible is True

        hud.restore_hud()
        assert presence.state == STATE_IN_USE
        assert hud.keep_shown is True
    finally:
        hud.close()


@pytest.mark.medium
def test_layout_a2_prompt_box_drag_and_fading(app, tmp_path, fake_win32):
    """Rule R6: Prompt box prevents drag from padding/toolbar; hidden in dormant; fades with _bar_alpha."""
    from PyQt6.QtCore import QPoint
    from src.hud_presence import STATE_DORMANT

    hud, pool, thread, presence, clock, cfg = _target_hud(tmp_path, _FakeTurns())
    try:
        hud.summon(previous_hwnd=1)
        hud.show()
        app.processEvents()

        # Point inside prompt_box padding or toolbar space is on control -> no drag
        box_center = hud.prompt_box.mapTo(hud, QPoint(hud.prompt_box.width() // 2, hud.prompt_box.height() // 2))
        assert hud._is_point_on_control(box_center) is True

        toolbar_center = hud.toolbar.mapTo(hud, QPoint(hud.toolbar.width() // 2, hud.toolbar.height() // 2))
        assert hud._is_point_on_control(toolbar_center) is True

        # Point on top bar background (e.g. margin at top left) is not on control -> can drag
        top_left_bar = QPoint(2, 2)
        assert hud._is_point_on_control(top_left_bar) is False

        # In dormant, prompt_box is hidden
        hud._drive_presence(presence.reset)
        assert presence.state == STATE_DORMANT
        assert hud.prompt_box.isHidden() is True
    finally:
        hud.close()


# ---- Step S3: Dynamic Bar Height (1 to 4 lines, #097) -----------------------


@pytest.mark.medium
def test_dynamic_bar_growth_1_to_4_lines_and_scroll_past(app, tmp_path, fake_win32):
    """Rule R3: Input and bar grow from 1 to 4 lines with 19 px step, then scroll past 4 lines."""
    hud, presence, clock, thread, pool, cfg = _step2_hud(tmp_path)
    try:
        hud.summon(previous_hwnd=1)
        hud.show()
        app.processEvents()

        # 1 line
        assert hud._input_line_count() == 1
        assert hud.live_bar_height() == 108
        assert hud.input_box.height() == 20
        assert hud.top_bar.height() == 108

        # 2 lines
        hud.input_box.setText("Line 1\nLine 2")
        app.processEvents()
        assert hud._input_line_count() == 2
        assert hud.live_bar_height() == 127
        assert hud.input_box.height() == 39
        assert hud.top_bar.height() == 127
        assert hud.height() == 127 + 380

        # 3 lines
        hud.input_box.setText("Line 1\nLine 2\nLine 3")
        app.processEvents()
        assert hud._input_line_count() == 3
        assert hud.live_bar_height() == 146
        assert hud.input_box.height() == 58
        assert hud.top_bar.height() == 146
        assert hud.height() == 146 + 380

        # 4 lines
        hud.input_box.setText("Line 1\nLine 2\nLine 3\nLine 4")
        app.processEvents()
        assert hud._input_line_count() == 4
        assert hud.live_bar_height() == 165
        assert hud.input_box.height() == 77
        assert hud.top_bar.height() == 165
        assert hud.height() == 165 + 380

        # Past 4 lines: capped at 4 lines (165 px bar, 77 px input) and scrolls
        hud.input_box.setText("L1\nL2\nL3\nL4\nL5\nL6\nL7\nL8")
        app.processEvents()
        assert hud._input_line_count() == 8
        assert hud.live_bar_height() == 165
        assert hud.input_box.height() == 77
        assert hud.top_bar.height() == 165
        assert hud.height() == 165 + 380

        # Moving caret to end scrolls viewport without error
        cursor = hud.input_box.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        hud.input_box.setTextCursor(cursor)
        hud.input_box.ensureCursorVisible()
        assert hud.input_box.verticalScrollBar().value() > 0
    finally:
        hud.close()


@pytest.mark.medium
def test_dynamic_bar_growth_near_bottom_of_monitor_shrinks_panel_and_moves_up_at_160px(app, tmp_path, fake_win32):
    """Rule R4 & Q-R4: Panel shrinks to fit; if panel would fall under 160 px, HUD moves up just enough to keep 160 px."""
    hud, presence, clock, thread, pool, cfg = _step2_hud(tmp_path)
    try:
        hud._screens = [_FakeScreen(0, 0, 1920, 1080)]
        hud.summon(previous_hwnd=1)
        # Place at y = 800 on 1080 monitor (bottom margin = 8 -> box bottom = 1072)
        hud.move(300, 800)
        hud.input_box.setText("Short line")
        app.processEvents()
        hud._relayout_for_bar_change()
        # live_bar = 108. Available = 1072 - 800 = 272. Available panel = 272 - 108 = 164 >= 160.
        assert hud.y() == 800
        assert hud.height() == 108 + 164

        # Now text grows to 4 lines (live_bar = 165).
        # Available panel at y=800 would be 272 - 165 = 107 < 160.
        # So HUD moves up to new_y = 1072 - (165 + 160) = 747.
        hud.input_box.setText("L1\nL2\nL3\nL4")
        app.processEvents()
        assert hud.live_bar_height() == 165
        assert hud.y() == 747
        assert hud.height() == 165 + 160
        # Rule R4: NEVER write self.hud_state.x or self.hud_state.y when moving up
        assert hud.hud_state.y is None or hud.hud_state.y != 747
    finally:
        hud.close()


@pytest.mark.medium
def test_dynamic_bar_growth_during_running_roll_animation_retargets_end_value(app, tmp_path, fake_win32):
    """Rule R4: Growth during running roll animation retargets setEndValue."""
    from PyQt6.QtCore import QPropertyAnimation
    from src.hud_presence import STATE_IN_USE, STATE_ROLLED_UP

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path, roll_duration_ms=500)
    try:
        hud.summon(previous_hwnd=1)
        hud.on_escape()
        clock.advance(float(cfg.roll_up_after_sec))
        hud._on_presence_tick()
        assert presence.state == STATE_ROLLED_UP

        # Start roll down animation
        presence._state = STATE_IN_USE
        hud.reading_panel.setVisible(True)
        hud.roll_animation.setDuration(500)
        hud.roll_animation.setStartValue(108)
        hud.roll_animation.setEndValue(108 + 380)
        hud.roll_animation.start()
        assert hud.roll_animation.state() == QPropertyAnimation.State.Running

        # Text grows to 3 lines mid-animation -> retargets to 146 + 380
        hud.input_box.setText("L1\nL2\nL3")
        app.processEvents()
        assert hud.roll_animation.state() == QPropertyAnimation.State.Running
        assert hud.roll_animation.endValue() == 146 + 380
        hud.roll_animation.stop()
    finally:
        hud.close()


@pytest.mark.medium
def test_dynamic_bar_minimized_hud_ignores_growth(app, tmp_path, fake_win32):
    """Rule R4: Minimized HUD remains 44 px and ignores bar growth."""
    from src.hud_presence import STATE_MINIMIZED

    hud, presence, clock, thread, pool, cfg = _step2_hud(tmp_path)
    try:
        hud.summon(previous_hwnd=1)
        hud.minimize_hud()
        assert presence.state == STATE_MINIMIZED
        assert (hud.width(), hud.height()) == (cfg.icon_size, cfg.icon_size)

        hud.input_box.setText("Line 1\nLine 2\nLine 3\nLine 4")
        app.processEvents()
        assert (hud.width(), hud.height()) == (cfg.icon_size, cfg.icon_size)
    finally:
        hud.close()


@pytest.mark.medium
def test_dynamic_bar_horizontal_resize_leaves_panel_height_unchanged_bottom_resize_updates_panel_height(
    app, tmp_path, fake_win32
):
    """Rule R4, CSF3, CN7: Left/right resize leaves panel_height unchanged; bottom-edge resize updates panel_height."""
    hud, presence, clock, thread, pool, cfg = _step2_hud(tmp_path)
    try:
        hud.summon(previous_hwnd=1)
        assert hud._panel_height == 380
        hud.move(100, 100)

        # Right-edge resize drag (+50 px width)
        hud._resize_edge = "right"
        hud._resize_start_rect = (100, 100, hud.width(), hud.height())
        hud._resize_start_local = hud.rect().topRight()
        hud._resize_start_global = hud.mapToGlobal(hud.rect().topRight())
        hud._apply_resize_delta(50, 0)
        hud._resize_edge = None
        assert hud._panel_height == 380

        # Bottom-edge resize drag (+40 px height)
        hud._resize_edge = "bottom"
        hud._resize_start_rect = (100, 100, hud.width(), hud.height())
        hud._resize_start_local = hud.rect().bottomLeft()
        hud._resize_start_global = hud.mapToGlobal(hud.rect().bottomLeft())
        hud._apply_resize_delta(0, 40)
        hud._resize_edge = None
        assert hud._panel_height == 380 + 40
    finally:
        hud.close()


@pytest.mark.medium
def test_dynamic_bar_rolled_up_with_4_lines_draft_shrinks_in_dormant_and_restores_in_use(app, tmp_path, fake_win32):
    """Rule R3 & Q-R5: Rolled up with 4 lines draft shrinks to 108 px in dormant, restores in use."""
    from src.hud_presence import STATE_DORMANT, STATE_IN_USE, STATE_ROLLED_UP

    hud, presence, clock, thread, _pool, cfg = _step2_hud(tmp_path)
    try:
        hud.summon(previous_hwnd=1)
        hud.input_box.setText("L1\nL2\nL3\nL4")
        app.processEvents()
        assert hud.live_bar_height() == 165

        hud.on_escape()
        clock.advance(float(cfg.roll_up_after_sec))
        hud._on_presence_tick()
        assert presence.state == STATE_ROLLED_UP
        assert hud.height() == 165

        # Decay to dormant -> shrinks to 108 px immediately
        clock.advance(float(cfg.fade_after_sec) + 1.0)
        hud._on_presence_tick()
        assert presence.state == STATE_DORMANT
        assert hud.height() == 108

        # Restore to in_use -> restores live bar height 165 px and input height 77 px
        hud.summon(previous_hwnd=1)
        assert presence.state == STATE_IN_USE
        assert hud.live_bar_height() == 165
        assert hud.top_bar.height() == 165
        assert hud.input_box.height() == 77
    finally:
        hud.close()


@pytest.mark.medium
def test_dynamic_bar_first_summon_with_3_line_text_gets_3_line_height(app, tmp_path, fake_win32):
    """Rule R5: First summon(text) of a never-shown HUD with 3-line text gets 3-line height."""
    hud, presence, clock, thread, pool, cfg = _step2_hud(tmp_path)
    try:
        assert hud._placed is False
        hud.summon(text="Line 1\nLine 2\nLine 3", previous_hwnd=1)
        assert hud.top_bar.height() == 146
        assert hud.input_box.height() == 58
        assert hud.height() == 146 + 380
    finally:
        hud.close()


@pytest.mark.medium
def test_narrowing_panel_at_bottom_stays_at_bottom(app):
    """#066 item 1: Narrowing the reading panel while at the bottom keeps it at the bottom."""
    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(680, 320)
    panel.show()
    try:
        for i in range(10):
            c = _ctx(f"narrow-bot-{i}", f"Question {i}: " + ("word " * 25))
            thread.add_prompt(c, "claude")
            thread.add_reply(c, f"Answer {i}: " + ("long sentence with words " * 12), shown_on="hud")
        for _ in range(4):
            app.processEvents()
        panel.scroll_to_bottom()
        app.processEvents()
        assert panel.is_at_bottom()

        panel.resize(420, 320)
        for _ in range(4):
            app.processEvents()
        assert panel.is_at_bottom()
    finally:
        panel.close()


@pytest.mark.medium
def test_narrowing_panel_in_middle_keeps_top_exchange(app):
    """#066 item 1: Narrowing the reading panel while in the middle keeps the top exchange in place."""
    thread = Thread("frontline", run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(680, 320)
    panel.show()
    try:
        for i in range(12):
            c = _ctx(f"narrow-mid-{i}", f"Question {i}: " + ("word " * 25))
            thread.add_prompt(c, "claude")
            thread.add_reply(c, f"Answer {i}: " + ("long sentence with words " * 12), shown_on="hud")
        for _ in range(4):
            app.processEvents()

        target_view = panel.view_for("narrow-mid-5")
        bar = panel.verticalScrollBar()
        panel._adjusting_scroll = True
        bar.setValue(panel._feed_y(target_view))
        panel._adjusting_scroll = False
        panel._follow_bottom = False
        app.processEvents()
        assert not panel.is_at_bottom()

        panel.resize(420, 320)
        for _ in range(4):
            app.processEvents()
        drift = abs(panel._feed_y(target_view) - bar.value())
        assert drift <= 4, f"top exchange drifted by {drift} px on narrow"
    finally:
        panel.close()


@pytest.mark.medium
def test_trimming_oldest_exchange_at_bottom_stays_at_bottom(app):
    """#066 item 10: Trimming the oldest exchange keeps a reader at the bottom at the bottom."""
    thread = Thread("frontline", max_in_memory=10, run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(520, 320)
    panel.show()
    try:
        for i in range(10):
            c = _ctx(f"trim-bot-{i}", f"Prompt {i}")
            thread.add_prompt(c, "claude")
            thread.add_reply(c, f"Reply {i}: " + ("detail " * 20), shown_on="hud")
        for _ in range(4):
            app.processEvents()
        panel.scroll_to_bottom()
        app.processEvents()
        assert panel.is_at_bottom()

        c_new = _ctx("trim-bot-10", "Prompt 10")
        thread.add_prompt(c_new, "claude")
        thread.add_reply(c_new, "Reply 10: " + ("detail " * 20), shown_on="hud")
        for _ in range(4):
            app.processEvents()
        assert panel.is_at_bottom()
    finally:
        panel.close()


@pytest.mark.medium
def test_trimming_oldest_exchange_in_middle_keeps_top_exchange(app):
    """#066 item 10: Trimming the oldest exchange keeps the same exchange at the top of the view."""
    thread = Thread("frontline", max_in_memory=10, run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(520, 320)
    panel.show()
    try:
        for i in range(10):
            c = _ctx(f"trim-mid-{i}", f"Prompt {i}")
            thread.add_prompt(c, "claude")
            thread.add_reply(c, f"Reply {i}: " + ("detail " * 20), shown_on="hud")
        for _ in range(4):
            app.processEvents()

        target_view = panel.view_for("trim-mid-5")
        bar = panel.verticalScrollBar()
        panel._adjusting_scroll = True
        bar.setValue(panel._feed_y(target_view))
        panel._adjusting_scroll = False
        panel._follow_bottom = False
        app.processEvents()
        assert not panel.is_at_bottom()

        c_new = _ctx("trim-mid-10", "Prompt 10")
        thread.add_prompt(c_new, "claude")
        for _ in range(4):
            app.processEvents()
        drift = abs(panel._feed_y(target_view) - bar.value())
        assert drift <= 4, f"top exchange drifted by {drift} px on trim"
    finally:
        panel.close()


@pytest.mark.medium
def test_older_loaded_keeps_anchor_with_wrapped_prompts(app):
    """#122: Loading an older page with wrapped prompts keeps the reader's place after layout settles."""
    long_prompt = (
        "Please read this long prompt that wraps across several lines of the reading panel, "
        "because a title's height is what the reader's place depends on. "
    ) * 3
    thread = Thread("frontline", run_async=False)
    for i in range(10, 22):
        ex = Exchange(
            exchange_id=f"ex-{i}",
            target="frontline",
            engine="claude",
            prompt=long_prompt if i % 2 else "Short prompt",
            surface="capsule",
            submitted_at=1700000000.0 + i,
            state="answered",
            parts=[Part(kind="reply", agent="frontline", form="short", shown_on="card", text=f"Reply {i}")],
            first_seq=i * 10,
        )
        thread.exchanges.append(ex)
        thread._by_id[ex.exchange_id] = ex

    panel = ReadingPanel(thread)
    panel.resize(HUD_CONFIG.width, 300)
    panel._initial_load_done = True
    panel.show()
    try:
        for _ in range(4):
            app.processEvents()
        anchor = panel.ordered_views()[6]
        bar = panel.verticalScrollBar()
        panel._follow_bottom = False
        panel._adjusting_scroll = True
        bar.setValue(panel._feed_y(anchor) + 40)
        panel._adjusting_scroll = False
        for _ in range(4):
            app.processEvents()
        before = bar.value() - panel._feed_y(anchor)

        older = [
            Exchange(
                exchange_id=f"ex-{i}",
                target="frontline",
                engine="claude",
                prompt=long_prompt if i % 3 else "Short prompt",
                surface="capsule",
                submitted_at=1700000000.0 + i,
                state="answered",
                parts=[Part(kind="reply", agent="frontline", form="short", shown_on="card", text=f"Reply {i}")],
                first_seq=i * 10,
            )
            for i in range(1, 7)
        ]
        thread.exchanges[:0] = older
        for ex in older:
            thread._by_id[ex.exchange_id] = ex
        thread.older_loaded.emit([ex.exchange_id for ex in older])
        at_once = bar.value() - panel._feed_y(anchor)
        for _ in range(10):
            app.processEvents()
        settled = bar.value() - panel._feed_y(anchor)

        assert abs(at_once - before) <= 4, f"older_loaded at_once drifted: {at_once} vs {before}"
        assert abs(settled - before) <= 4, f"older_loaded settled drifted: {settled} vs {before}"
    finally:
        panel.close()


@pytest.mark.medium
def test_collapsed_short_reply_row_above_long_reply(app):
    """#066 item 8: A short reply with a long one shows as a collapsed 'Short · Frontline' row above it;
    click expands, second click collapses, without taking focus."""
    from PyQt6.QtTest import QTest

    thread = Thread("middleman", run_async=False)
    short_part = Part(kind="reply", agent="frontline", form="short", shown_on="card", text="Quick summary.")
    long_part = Part(kind="reply", agent="middleman", form="long", shown_on="panel", text="Detailed analysis.")
    ex = Exchange(
        exchange_id="ex-short-long",
        target="middleman",
        engine="claude",
        prompt="Explain this",
        parts=[short_part, long_part],
        state="answered",
    )
    thread.exchanges.append(ex)
    thread._by_id[ex.exchange_id] = ex

    panel = ReadingPanel(thread)
    panel.resize(520, 360)
    panel.show()
    try:
        app.processEvents()
        view = panel.view_for("ex-short-long")
        assert len(view.collapsed_rows) == 1
        row = view.collapsed_rows[0]
        assert view.item_views.index(row) < view.item_views.index(view.part_views[-1])
        assert row.header_label.text() == "Short · Frontline"
        assert row.collapsed is True
        assert row.body_view.isHidden()
        assert row.toggle_button.focusPolicy() == Qt.FocusPolicy.NoFocus

        QTest.mouseClick(row.toggle_button, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert row.collapsed is False
        assert not row.body_view.isHidden()
        assert "Quick summary." in row.body_view.toPlainText()

        QTest.mouseClick(row.toggle_button, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert row.collapsed is True
        assert row.body_view.isHidden()
    finally:
        panel.close()


@pytest.mark.medium
def test_input_line_count_matches_shown_input_at_two_widths(app, tmp_path, fake_win32):
    """#111 item 2: _input_line_count() derives wrap width from layout margins and matches the
    shown input_box document's line count at two widths (and after a margin change)."""
    hud, presence, clock, thread, pool, cfg = _step2_hud(tmp_path)
    try:
        hud.summon(previous_hwnd=1)
        prompt = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda"
        hud.input_box.setPlainText(prompt)

        def _shown_lines() -> int:
            doc = hud.input_box.document()
            total = 0
            block = doc.begin()
            while block.isValid():
                lay = block.layout()
                total += lay.lineCount() if lay is not None else 1
                block = block.next()
            return max(1, total)

        for width in (420, 680):
            hud.resize(width, hud.height())
            app.processEvents()
            assert hud._input_line_count() == _shown_lines(), f"mismatch at width {width}"

        # Changing prompt_box horizontal margins should still match _input_line_count()
        hud.resize(420, hud.height())
        hud.prompt_box.layout().setContentsMargins(100, 8, 100, 6)
        app.processEvents()
        assert hud._input_line_count() == _shown_lines(), "mismatch after margin change"
    finally:
        hud.close()


@pytest.mark.medium
def test_older_loaded_at_scroll_top_keeps_anchor_without_drift(app):
    """#122 / B2: Loading older exchanges when vbar.value() == 0 preserves the top exchange's place."""
    thread = Thread("frontline", run_async=False)
    for i in range(10, 22):
        ex = Exchange(
            exchange_id=f"ex-{i}",
            target="frontline",
            prompt=f"Prompt {i} " + ("word " * 14),
            parts=[Part(kind="reply", text=f"Reply {i} " + ("sentence " * 22))],
        )
        thread.exchanges.append(ex)
        thread._by_id[ex.exchange_id] = ex
    panel = ReadingPanel(thread)
    try:
        panel.resize(520, 300)
        panel._initial_load_done = True
        panel.show()
        for _ in range(4):
            app.processEvents()
        vbar = panel.verticalScrollBar()
        anchor_v = panel.view_for("ex-10")
        panel._adjusting_scroll = True
        vbar.setValue(0)
        panel._adjusting_scroll = False
        panel._follow_bottom = False
        for _ in range(4):
            app.processEvents()
        before_off = vbar.value() - panel._feed_y(anchor_v)

        older = [
            Exchange(
                exchange_id=f"ex-{i}",
                target="frontline",
                prompt=f"Older {i} " + ("word " * 14),
                parts=[Part(kind="reply", text=f"Older reply {i} " + ("sentence " * 22))],
            )
            for i in range(1, 7)
        ]
        thread.exchanges[:0] = older
        for ex in older:
            thread._by_id[ex.exchange_id] = ex
        thread.older_loaded.emit([ex.exchange_id for ex in older])
        for _ in range(12):
            app.processEvents()
        settled_off = vbar.value() - panel._feed_y(anchor_v)
        assert abs(settled_off - before_off) <= 2
    finally:
        panel.close()


@pytest.mark.medium
def test_older_loaded_while_narrowing_keeps_resize_anchor(app):
    """#122 / B2: An older-page load arriving while narrowing reuses and settles the resize anchor."""
    thread = Thread("frontline", run_async=False)
    for i in range(10, 22):
        ex = Exchange(
            exchange_id=f"ex-{i}",
            target="frontline",
            prompt=f"Prompt {i} " + ("word " * 14),
            parts=[Part(kind="reply", text=f"Reply {i} " + ("sentence " * 22))],
        )
        thread.exchanges.append(ex)
        thread._by_id[ex.exchange_id] = ex
    panel = ReadingPanel(thread)
    try:
        panel.resize(680, 300)
        panel._initial_load_done = True
        panel.show()
        for _ in range(4):
            app.processEvents()
        vbar = panel.verticalScrollBar()
        anchor_v = panel.view_for("ex-15")
        panel._adjusting_scroll = True
        vbar.setValue(panel._feed_y(anchor_v) + 30)
        panel._adjusting_scroll = False
        panel._follow_bottom = False
        for _ in range(4):
            app.processEvents()

        panel.resize(420, 300)
        older = [
            Exchange(
                exchange_id=f"ex-{i}",
                target="frontline",
                prompt=f"Older {i} " + ("word " * 14),
                parts=[Part(kind="reply", text=f"Older reply {i} " + ("sentence " * 22))],
            )
            for i in range(1, 7)
        ]
        thread.exchanges[:0] = older
        for ex in older:
            thread._by_id[ex.exchange_id] = ex
        thread.older_loaded.emit([ex.exchange_id for ex in older])
        for _ in range(12):
            app.processEvents()
        actual_off = vbar.value() - panel._feed_y(anchor_v)
        assert abs(actual_off - 30) <= 2
    finally:
        panel.close()


@pytest.mark.medium
def test_reading_panel_wraps_long_code_blocks(app):
    """#125: Fenced code blocks with long lines wrap inside the reading panel without clipping."""
    thread = Thread("frontline", run_async=False)
    long_line = "x" * 240
    ex = Exchange(
        exchange_id="ex-code-wrap",
        target="frontline",
        engine="claude",
        prompt="Show a long code block",
        surface="hud",
        submitted_at=1700000000.0,
        state="answered",
        parts=[
            Part(
                kind="reply",
                agent="frontline",
                form="short",
                shown_on="panel",
                text=f"Here is code:\n\n```python\nvalue = '{long_line}'\n```\n",
            )
        ],
    )
    thread.exchanges.append(ex)
    thread._by_id[ex.exchange_id] = ex

    panel = ReadingPanel(thread)
    panel.resize(420, 320)
    panel.show()
    try:
        for _ in range(4):
            app.processEvents()
        view = panel.view_for("ex-code-wrap")
        body_view = view.part_views[0].body_view
        doc = body_view.document()
        vw = max(1, body_view.viewport().width())
        assert doc.size().width() <= vw + 2
        block = doc.begin()
        while block.isValid():
            assert not block.blockFormat().nonBreakableLines()
            block = block.next()
    finally:
        panel.close()


@pytest.mark.medium
def test_collapsed_reply_row_styled_as_secondary_button(app):
    """#156: CollapsedReplyRow toggle is styled as a secondary button with border and radius."""
    from src.hud import CollapsedReplyRow
    from src.theme import COLOR_LINE_DEFAULT, RADIUS_SM

    part = Part(kind="reply", agent="frontline", form="short", shown_on="card", text="Short body.")
    row = CollapsedReplyRow(part)
    assert not row.toggle_button.isFlat()
    sheet = row.toggle_button.styleSheet()
    assert COLOR_LINE_DEFAULT in sheet
    assert f"border-radius: {RADIUS_SM}px" in sheet


def test_enable_code_wrapping_no_reference_cycle_and_streams(app):
    """#125 / #161 N2: MathTextView wraps code blocks at the root with no reference cycle."""
    import gc
    import weakref
    from PyQt6.QtGui import QFont
    from src.chat_widget import MathTextView
    from src.hud import StreamingBody

    gc.collect()
    gc.disable()
    try:
        view = MathTextView("```python\nval = '" + "x" * 240 + "'\n```")
        ref = weakref.ref(view)
        view.set_text_width(360.0)
        assert view.document().size().width() <= 362.0
        del view
        assert ref() is None
    finally:
        gc.enable()
        gc.collect()

    sb = StreamingBody(font=QFont("Segoe UI", 10), text_color="#e9e9ed")
    sb.resize(380, 200)
    try:
        long_tok = "x" * 240
        sb.set_text(f"Code:\n\n```python\nval = '{long_tok}'")
        for v in sb.views:
            v.set_text_width(360.0)
        app.processEvents()
        for v in sb.views:
            doc = v.document()
            assert doc.size().width() <= 362.0
            b = doc.begin()
            while b.isValid():
                assert not b.blockFormat().nonBreakableLines()
                b = b.next()
    finally:
        sb.close()


def test_hud_reply_views_paragraph_and_list_margins(app):
    """#160: HUD PartView, StreamingBody, and CollapsedReplyRow preserve 6px paragraph/list margins."""
    from PyQt6.QtGui import QFontInfo
    from src.hud import CollapsedReplyRow, PartView, paragraph_gap
    from src.theme import FONT_SIZE_XL

    md = "Paragraph one.\n\nParagraph two.\n\n- Item one\n- Item two"

    def _block_margins(doc):
        out = []
        block = doc.begin()
        while block.isValid():
            if block.text().strip():
                bf = block.blockFormat()
                out.append((block.text().strip(), bf.topMargin(), bf.bottomMargin()))
            block = block.next()
        return out

    part = Part(kind="reply", agent="frontline", form="full", shown_on="hud", text=md)
    pv = PartView(part)
    try:
        assert QFontInfo(pv.body_view.font()).pixelSize() == FONT_SIZE_XL
        margins = _block_margins(pv.body_view.document())
        assert len(margins) == 4
        for text, top, bottom in margins:
            assert top == 6.0, f"PartView {text!r} topMargin={top}"
            assert bottom == 6.0, f"PartView {text!r} bottomMargin={bottom}"
    finally:
        pv.close()

    streaming_part = Part(
        kind="reply", agent="frontline", form="full", shown_on="hud", text=md, partial=True
    )
    spv = PartView(streaming_part)
    try:
        assert spv.streaming_body is not None
        assert paragraph_gap(spv.streaming_body.live_view.font()) == 6
        assert spv.streaming_body.layout().spacing() == 6
    finally:
        spv.close()

    short_part = Part(kind="reply", agent="frontline", form="short", shown_on="card", text=md)
    row = CollapsedReplyRow(short_part)
    try:
        assert QFontInfo(row.body_view.font()).pixelSize() == FONT_SIZE_XL
        margins = _block_margins(row.body_view.document())
        assert len(margins) == 4
        for text, top, bottom in margins:
            assert top == 6.0, f"CollapsedReplyRow {text!r} topMargin={top}"
            assert bottom == 6.0, f"CollapsedReplyRow {text!r} bottomMargin={bottom}"
    finally:
        row.close()



