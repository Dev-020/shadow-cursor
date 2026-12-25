"""
#038 O7 step R3 (internal notes decisions 20, 21 and 23): the live run outside the
dashboard -- rate-capped tray toasts, and the AmbientRunPill the overlay paints.

- Toasts go through a fake tray (a real `showMessage` would put a notification on the desktop);
  the limiter's clock is driven by hand.
- The pill is driven through its own inputs and the overlay's repaint step; no window is shown,
  the overlay's 60 FPS timer is stopped, and the notice's 10 s run on an injected clock.
- The RunWatcher is ticked by hand over a fake snapshot, never by its timer.

Run: python -m pytest tests/test_run_pill_and_toasts.py
"""

import os
import queue
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import QObject, QRect, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

import src.main as main_module
from src.config import NOCTURNE_PALETTE, VISUAL_CONFIG
from src.orchestration.toasts import Toast, ToastLimiter
from src.overlay.ambient_pill import AmbientRunPill, PILL_BADGE_DIAMETER, PILL_BADGE_GAP, PILL_HEIGHT, PILL_PAD_X
from src.overlay.window import OverlayWindow
from src.run_watcher import RunWatcher
from src.theme import COLOR_POINTER_FILL, COLOR_STATUS_ALERT_BASE
from src.tray import TOAST_DURATION_MS, TrayHandle, TrayToasts, show_toast


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def notice(text="Worker w-1 needs a look", urgency="attention", run_id="run-0021", rowid=1):
    return SimpleNamespace(rowid=rowid, run_id=run_id, notification_id=f"n-{rowid}", urgency=urgency, text=text)


def summary(run_id="run-0021", working=2, done=3, total=5, unread=0, notifications=(), cursor=0):
    return SimpleNamespace(
        run_id=run_id, workers_by_state={"working": working, "closed": 1} if run_id else {},
        tasks_done=done, tasks_total=total, unread_attention=unread,
        notifications=tuple(notifications), cursor=cursor, past_deadline=False,
    )


# ---------------------------------------------------------------------------
# Tray toasts (decision 20)
# ---------------------------------------------------------------------------


class FakeTray:
    def __init__(self, supports=True, raises=None):
        self.messages = []
        self.supports = supports
        self.raises = raises

    def supportsMessages(self):
        return self.supports

    def showMessage(self, title, text, icon, msecs):
        if self.raises:
            raise self.raises
        self.messages.append((title, text, icon, msecs))

    def isVisible(self):
        return True


def fake_handle(**kwargs):
    return TrayHandle(tray=FakeTray(**kwargs), menu=None, quit_action=None, icon=None)


def make_toasts(handle, clock):
    logs = []
    return TrayToasts(handle, ToastLimiter(60.0, clock=clock), log=logs.append), logs


@pytest.mark.medium
def test_the_first_notice_toasts_at_once_with_the_run_in_the_title():
    clock, handle = Clock(), fake_handle()
    toasts, _ = make_toasts(handle, clock)
    toasts.on_notification(notice("Run run-0021 is done: all three exports fixed"))
    assert handle.tray.messages == [(
        "Shadow Cursor · run-0021", "Run run-0021 is done: all three exports fixed",
        QSystemTrayIcon.MessageIcon.Information, TOAST_DURATION_MS,
    )]
    assert toasts.shown_count == 1


@pytest.mark.medium
def test_urgent_uses_the_warning_icon_and_info_never_toasts():
    clock, handle = Clock(), fake_handle()
    toasts, _ = make_toasts(handle, clock)
    toasts.on_notification(notice("just so you know", urgency="info"))
    assert handle.tray.messages == []
    toasts.on_notification(notice("Run run-0021 failed", urgency="urgent"))
    assert [m[2] for m in handle.tray.messages] == [QSystemTrayIcon.MessageIcon.Warning]


@pytest.mark.medium
def test_one_toast_a_minute_the_rest_coalesced_into_the_next():
    clock, handle = Clock(), fake_handle()
    toasts, _ = make_toasts(handle, clock)
    toasts.on_notification(notice("first", rowid=1))
    clock.now += 5
    toasts.on_notification(notice("second", rowid=2))
    toasts.on_notification(notice("third", urgency="urgent", rowid=3))
    clock.now += 20
    toasts.on_notification(notice("fourth", rowid=4))
    toasts.on_tick()
    assert len(handle.tray.messages) == 1  # held: the minute isn't up

    clock.now += 35  # 60 s after the first toast
    toasts.on_tick()
    assert len(handle.tray.messages) == 2
    title, text, icon, _ = handle.tray.messages[-1]
    assert title == "Shadow Cursor · run-0021"
    assert text == "3 more notices from run-0021\nfourth"
    assert icon == QSystemTrayIcon.MessageIcon.Warning  # one of the held ones was urgent
    toasts.on_tick()
    assert len(handle.tray.messages) == 2 and toasts.limiter.held == 0


def test_no_tray_means_no_toast_and_no_error():
    clock = Clock()
    toasts, logs = make_toasts(None, clock)
    toasts.on_notification(notice())
    toasts.on_tick()
    assert toasts.shown_count == 0 and logs == []
    assert show_toast(None, Toast(title="t", text="x", urgency="attention", run_id="run-0021")) is False


def test_a_tray_that_cant_show_messages_or_fails_is_no_error():
    toast = Toast(title="t", text="x", urgency="attention", run_id="run-0021")
    assert show_toast(fake_handle(supports=False), toast) is False
    logs = []
    assert show_toast(fake_handle(raises=RuntimeError("Shell_NotifyIcon refused")), toast, logs.append) is False
    assert logs == ["Tray toast not shown: Shell_NotifyIcon refused"]


# ---------------------------------------------------------------------------
# The AmbientRunPill's content (decision 21)
# ---------------------------------------------------------------------------


def test_the_pill_is_hidden_with_no_live_run():
    pill = AmbientRunPill(clock=Clock())
    assert pill.content() == ()
    pill.on_live_summary(summary(run_id=None))
    assert not pill.visible and pill.content() == ()


def test_the_pill_shows_the_live_run_from_its_summary():
    pill = AmbientRunPill(clock=Clock())
    pill.on_live_summary(summary(working=2, done=3, total=5))
    assert pill.content() == ("● run-0021 · 2 working · 3/5 done", NOCTURNE_PALETTE.text_primary, 0)
    pill.on_live_summary(summary(working=1, done=4, total=5, unread=2))
    assert pill.content() == ("● run-0021 · 1 working · 4/5 done", NOCTURNE_PALETTE.text_primary, 2)


def test_the_pill_hides_while_the_dashboard_is_visible():
    pill = AmbientRunPill(clock=Clock())
    pill.on_live_summary(summary())
    pill.set_dashboard_visible(True)
    assert pill.content() == ()
    pill.set_dashboard_visible(False)
    assert pill.content()[0].startswith("● run-0021")


def test_a_notice_shows_for_ten_seconds_in_its_urgency_colour():
    clock = Clock()
    pill = AmbientRunPill(clock=clock)
    assert pill.notice_sec == VISUAL_CONFIG.pill_notice_sec == 10.0
    pill.on_live_summary(summary(unread=1))
    pill.on_notification(notice("Worker w-1 wants to change AGENTS.md"))
    assert pill.content() == ("Worker w-1 wants to change AGENTS.md", VISUAL_CONFIG.pill_attention_color, 1)
    clock.now += 9.9
    assert pill.content()[0] == "Worker w-1 wants to change AGENTS.md"
    clock.now += 0.1
    assert pill.content()[0] == "● run-0021 · 2 working · 3/5 done"

    pill.on_notification(notice("Run run-0021 failed", urgency="urgent"))
    assert pill.content()[:2] == ("Run run-0021 failed", VISUAL_CONFIG.pill_urgent_color)
    pill.on_notification(notice("fyi", urgency="info"))  # info never replaces it
    assert pill.content()[0] == "Run run-0021 failed"


def test_a_long_notice_is_one_line_cut_to_eighty_characters():
    pill = AmbientRunPill(clock=Clock())
    pill.on_live_summary(summary())
    pill.on_notification(notice("A" * 50 + "\n" + "B" * 50))
    text = pill.content()[0]
    assert len(text) == 80 and "\n" not in text and text.endswith("…")
    assert text.startswith("A" * 50 + " B")


# ---------------------------------------------------------------------------
# The pill in the overlay: position, painting, dirty rectangles (decision 21)
# ---------------------------------------------------------------------------


@pytest.fixture
def overlay(app):
    window = OverlayWindow(queue.Queue())
    window.timer.stop()  # frames are driven by hand; the window is never shown
    window.vx, window.vy = -1920, 0  # a second display on the left of the primary one
    window.primary_geometry = (0, 0, 2560, 1440)
    window.pill = AmbientRunPill(clock=Clock())
    window.topmost_tick = 1  # off the ~2 s full-repaint valve
    yield window
    window.close()


def record_updates(overlay, monkeypatch):
    calls = []
    monkeypatch.setattr(overlay, "update", lambda *args: calls.append(args[0] if args else None))
    return calls


@pytest.mark.medium
def test_the_pill_sits_at_the_top_centre_of_the_primary_screen(overlay):
    overlay.pill.on_live_summary(summary())
    snap = overlay._snapshot()
    x, y, w, h = snap.pill_box
    assert x + w / 2 == pytest.approx(1920 + 1280)  # primary's centre, in overlay coordinates
    assert y == VISUAL_CONFIG.pill_top_margin == 12
    assert h == PILL_HEIGHT


@pytest.mark.medium
def test_the_pill_dirties_only_its_own_rectangle_and_only_when_it_changes(overlay, monkeypatch):
    calls = record_updates(overlay, monkeypatch)
    overlay._repaint_what_changed()  # first frame: the whole window, as always
    assert calls == [None]

    calls.clear()
    for _ in range(5):  # no run: nothing to repaint, however often the watcher reports
        overlay.pill.on_live_summary(summary(run_id=None))
        overlay._repaint_what_changed()
    assert calls == []

    overlay.pill.on_live_summary(summary())
    overlay._repaint_what_changed()
    box = overlay._last_painted.pill_box
    assert len(calls) == 1 and isinstance(calls[0], QRect)
    assert calls[0].contains(QRect(int(box[0]), int(box[1]), int(box[2]), int(box[3])))
    assert calls[0].width() < overlay.vw / 4  # the pill's rectangle, never the whole window

    calls.clear()
    for _ in range(5):  # the same summary every tick: an unchanged pill adds no repaint
        overlay.pill.on_live_summary(summary())
        overlay._repaint_what_changed()
    assert calls == []

    overlay.pill.on_live_summary(summary(done=4))
    overlay._repaint_what_changed()
    assert len(calls) == 2 and all(isinstance(c, QRect) for c in calls)  # old and new rectangle

    calls.clear()
    overlay.pill.set_dashboard_visible(True)  # hidden: its old rectangle is erased
    overlay._repaint_what_changed()
    assert len(calls) == 1 and isinstance(calls[0], QRect)
    assert overlay._last_painted.pill == () and overlay._last_painted.pill_box is None


@pytest.mark.medium
def test_the_notice_expiring_repaints_the_pill_once(overlay, monkeypatch):
    clock = overlay.pill._clock
    overlay.pill.on_live_summary(summary())
    overlay._repaint_what_changed()
    calls = record_updates(overlay, monkeypatch)
    overlay.pill.on_notification(notice("Worker w-1 needs a look"))
    overlay._repaint_what_changed()
    assert calls and all(isinstance(c, QRect) for c in calls)
    calls.clear()
    clock.now += 5
    overlay._repaint_what_changed()
    assert calls == []
    clock.now += 5
    overlay._repaint_what_changed()
    assert calls and all(isinstance(c, QRect) for c in calls)
    assert overlay._last_painted.pill[0].startswith("● run-0021")


@pytest.mark.medium
def test_the_pill_paints_inside_its_box(overlay):
    overlay.pill.on_live_summary(summary(unread=3))
    pill = overlay.pill.content()
    box = (10.0, 10.0, 260.0, PILL_HEIGHT)
    image = QImage(300, 60, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    overlay._draw_pill(painter, box, pill)
    painter.end()
    assert image.pixelColor(140, 24).alpha() > 0  # inside the pill
    assert image.pixelColor(290, 55).alpha() == 0  # outside it, past its shadow


@pytest.mark.medium
def test_the_pill_unread_99_plus_fits_inside_its_coral_shape(overlay):
    import math
    from PyQt6.QtGui import QFontMetrics

    coral = QColor(COLOR_STATUS_ALERT_BASE)
    glyph_col = QColor(COLOR_POINTER_FILL)

    def _is_coral(px: QColor) -> bool:
        return (
            px.alpha() > 200
            and abs(px.red() - coral.red()) <= 8
            and abs(px.green() - coral.green()) <= 8
            and abs(px.blue() - coral.blue()) <= 8
        )

    def _render_state(state_name: str, unread: int):
        overlay.pill = AmbientRunPill(clock=Clock())
        overlay.pill.on_live_summary(summary(unread=unread))
        if state_name == "attention":
            overlay.pill.on_notification(notice("Worker w-1 wants a look", urgency="attention"))
        elif state_name == "urgent":
            overlay.pill.on_notification(notice("Run failed", urgency="urgent"))
        pill = overlay.pill.content()
        box = overlay._pill_box(pill)
        w = int(math.ceil(box[2])) + 28
        h = int(PILL_HEIGHT) + 28
        draw_box = (14.0, 14.0, box[2], box[3])
        image = QImage(w, h, QImage.Format.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        overlay._draw_pill(painter, draw_box, pill)
        painter.end()
        return pill, draw_box, image

    # 1- and 2-digit counts keep the exact 18 px disc and pill width formula.
    for unread in (1, 9, 99):
        pill, draw_box, image = _render_state("summary", unread)
        expected_w = (
            overlay._pill_metrics.horizontalAdvance(pill[0])
            + PILL_PAD_X * 2
            + PILL_BADGE_GAP
            + PILL_BADGE_DIAMETER
        )
        assert draw_box[2] == pytest.approx(expected_w)
        d = PILL_BADGE_DIAMETER
        disc_cx = int(round(draw_box[0] + draw_box[2] - PILL_PAD_X - d / 2.0))
        disc_cy = int(round(draw_box[1] + draw_box[3] / 2.0))
        assert _is_coral(image.pixelColor(disc_cx, disc_cy - 6))

    # For 99+ across every pill state, the entire label fits inside the coral shape
    # with coral margin around both horizontal ends on the text's top, middle and bottom rows.
    badge_fm = QFontMetrics(overlay._pill_badge_font)
    tight_br = badge_fm.tightBoundingRect("99+")
    tight_w = tight_br.width()
    adv_w = badge_fm.horizontalAdvance("99+")
    for state_name in ("summary", "attention", "urgent"):
        for unread in (100, 150):
            pill, draw_box, image = _render_state(state_name, unread)
            bx, by, bw, bh = draw_box
            mid_y = int(round(by + bh / 2.0))
            badge_zone_left = int(bx + bw - PILL_PAD_X - max(adv_w, tight_w) - 20)
            badge_zone_right = int(math.ceil(bx + bw - 2))
            # Check coral span above and below the glyphs (where text never covers the coral).
            coral_xs = [
                px for px in range(max(0, badge_zone_left), min(image.width(), badge_zone_right))
                if any(_is_coral(image.pixelColor(px, mid_y + dy)) for dy in (-6, -5, 5, 6))
            ]
            assert coral_xs, f"{state_name} unread={unread}: coral badge not found"
            coral_left, coral_right = min(coral_xs), max(coral_xs)
            coral_span = coral_right - coral_left + 1
            assert coral_span >= tight_w + 2, (
                f"{state_name} unread={unread}: coral shape width {coral_span}px < '99+' tight width {tight_w}px + 2"
            )
            assert coral_span >= adv_w, (
                f"{state_name} unread={unread}: coral shape width {coral_span}px < '99+' advance {adv_w}px"
            )
            # Every rendered glyph-coloured pixel in the badge band lies inside [coral_left, coral_right].
            for py in range(mid_y - 4, mid_y + 5):
                for px in list(range(max(0, coral_left - 6), coral_left)) + list(range(coral_right + 1, min(image.width(), coral_right + 7))):
                    c = image.pixelColor(px, py)
                    is_glyph_leak = (
                        abs(c.red() - glyph_col.red()) <= 10
                        and abs(c.green() - glyph_col.green()) <= 10
                        and abs(c.blue() - glyph_col.blue()) <= 10
                    )
                    assert not is_glyph_leak, (
                        f"{state_name} unread={unread}: '99+' glyph pixel leaks outside coral shape at ({px},{py}) rgb=({c.red()},{c.green()},{c.blue()})"
                    )


# ---------------------------------------------------------------------------
# The RunWatcher drives the pill and the toasts (decision 23's wiring)
# ---------------------------------------------------------------------------


class FakeDashboard(QObject):
    visibility_changed = pyqtSignal(bool)


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_the_watcher_feeds_the_pill_and_the_toasts(overlay):
    snaps = [summary(notifications=[notice("Run run-0021 needs a look", rowid=5)], cursor=5)]
    watcher = RunWatcher(cursor=4, snapshot_fn=lambda **kwargs: snaps[-1])
    dashboard, handle, clock = FakeDashboard(), fake_handle(), Clock()
    toasts, _ = make_toasts(handle, clock)
    try:
        assert main_module.connect_run_watcher(watcher, overlay=overlay, dashboard=dashboard, toasts=toasts)
        assert watcher.is_running()
        watcher.tick()
        assert overlay.pill.content()[0] == "Run run-0021 needs a look"
        assert [m[1] for m in handle.tray.messages] == ["Run run-0021 needs a look"]

        dashboard.visibility_changed.emit(True)
        assert overlay.pill.content() == ()
        dashboard.visibility_changed.emit(False)
        snaps.append(summary(run_id=None, cursor=5))
        watcher.tick()
        assert overlay.pill.content() == ()  # the run ended: hidden
    finally:
        watcher.stop()
