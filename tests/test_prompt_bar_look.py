"""Targeted tests for prompt bar and HUD icon styling, colours, and palette parsing (#114 P1)."""
# QT_QPA_PLATFORM: offscreen-safe (measured 2026-12-23, 16/16 passed; #151).
import os
import re
import pytest
from PyQt6.QtCore import QPoint, Qt, QEvent, QRectF
from PyQt6.QtGui import QColor, QImage, QRegion, QFocusEvent, QPainter, QBrush
from PyQt6.QtWidgets import QApplication, QWidget

from src.config import NOCTURNE_PALETTE
import time
from src.cli_session import TurnContext
from src.conversation import Exchange
from src.hud import (
    HudCameraButton,
    HudCloseButton,
    HudEngineButton,
    HudKeepShownButton,
    HudMinimizeButton,
    HudPinButton,
    HudPromptBox,
    HudSendButton,
    format_duration,
    format_running_status,
    hud_placeholder,
)
from src.prompt_bar import (
    CAPSULE_PLACEHOLDER,
    ENGINE_GLYPHS,
    ICON_HOVER,
    ICON_ON,
    ICON_REST,
    UNKNOWN_ENGINE_GLYPH,
    CameraToggleButton,
    ModelBadgeButton,
    PromptBarContainer,
    SendButton,
    icon_colour,
    paint_prompt_frame,
    palette_qcolor,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _measure_button(widget: QWidget):
    """Render widget into ARGB32 transparent image and extract pixel metrics."""
    size = widget.size()
    w, h = size.width(), size.height()
    image = QImage(size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    widget.render(image, QPoint(), QRegion(), QWidget.RenderFlag(0))
    image = image.convertToFormat(QImage.Format.Format_ARGB32)

    outer_ring_count = 0
    outer_max_alpha = 0
    outer_pixel = 0
    max_alpha = -1
    most_opaque_pixel = 0

    for y in range(h):
        for x in range(w):
            p = image.pixel(x, y)
            a = (p >> 24) & 0xFF
            is_outer = (x < 2 or x >= w - 2 or y < 2 or y >= h - 2)
            if is_outer and a > 0:
                outer_ring_count += 1
                if a > outer_max_alpha:
                    outer_max_alpha = a
                    outer_pixel = p
            if a > max_alpha:
                max_alpha = a
                most_opaque_pixel = p

    r = (most_opaque_pixel >> 16) & 0xFF
    g = (most_opaque_pixel >> 8) & 0xFF
    b = most_opaque_pixel & 0xFF
    outer_rgb = (
        (outer_pixel >> 16) & 0xFF,
        (outer_pixel >> 8) & 0xFF,
        outer_pixel & 0xFF,
    )
    return {
        "max_alpha": max_alpha,
        "rgb": (r, g, b),
        "outer_ring_count": outer_ring_count,
        "outer_max_alpha": outer_max_alpha,
        "outer_rgb": outer_rgb,
    }


def _assert_channel_close(actual_rgb, expected_rgb, tolerance=3):
    for i in range(3):
        assert abs(actual_rgb[i] - expected_rgb[i]) <= tolerance, (
            f"RGB channel {i} mismatch: got {actual_rgb}, expected {expected_rgb} (tol={tolerance})"
        )


@pytest.mark.medium
def test_icon_buttons_no_outer_ring_and_correct_rgb(qapp, monkeypatch):
    """Every icon button in both bars has no outer ring at rest/on, paints Spec 7.4 hover fill on hover, matches ICON_* RGB within +-3, and rest glyph is not black."""
    buttons_to_test = [
        # (name, factory, has_on_state, on_setter)
        ("Capsule SendButton", lambda: SendButton(), True, lambda b, on: b.set_active(on)),
        ("Capsule CameraToggleButton", lambda: CameraToggleButton(checked=False), True, lambda b, on: b.setChecked(on)),
        ("HUD HudSendButton", lambda: HudSendButton(), True, lambda b, on: b.set_active(on)),
        ("HUD HudCameraButton", lambda: HudCameraButton(checked=False), True, lambda b, on: b.setChecked(on)),
        ("HUD HudKeepShownButton", lambda: HudKeepShownButton(), True, lambda b, on: b.setChecked(on)),
        ("HUD HudPinButton", lambda: HudPinButton(), True, lambda b, on: b.setChecked(on)),
        ("HUD HudMinimizeButton", lambda: HudMinimizeButton(), False, None),
        ("HUD HudCloseButton", lambda: HudCloseButton(), False, None),
    ]

    for name, factory, has_on, on_setter in buttons_to_test:
        # 1. Rest state
        btn_rest = factory()
        if has_on and on_setter:
            on_setter(btn_rest, False)
        m_rest = _measure_button(btn_rest)
        assert m_rest["outer_ring_count"] == 0, f"{name} (rest) has pixels in outer ring: {m_rest['outer_ring_count']}"
        assert m_rest["max_alpha"] > 0, f"{name} (rest) has 0 alpha"
        assert m_rest["rgb"] != (0, 0, 0), f"{name} (rest) painted as black! Regression detected."
        _assert_channel_close(m_rest["rgb"], ICON_REST[:3])

        # 2. Hover state (spec 7.4: hover draws color.fill.hover rounded rect + ICON_HOVER glyph)
        btn_hover = factory()
        if has_on and on_setter:
            on_setter(btn_hover, False)
        monkeypatch.setattr(btn_hover, "underMouse", lambda: True)
        m_hover = _measure_button(btn_hover)
        assert m_hover["outer_ring_count"] > 0, f"{name} (hover) should paint spec 7.4 hover fill"
        assert 0 < m_hover["outer_max_alpha"] <= 20, (
            f"{name} (hover) outer ring alpha {m_hover['outer_max_alpha']} out of Spec 7.4 range (0..20]"
        )
        _assert_channel_close(m_hover["outer_rgb"], (233, 233, 237), tolerance=16)
        assert m_hover["max_alpha"] > 0
        _assert_channel_close(m_hover["rgb"], ICON_HOVER[:3])

        # 3. On state (where applicable)
        if has_on and on_setter:
            btn_on = factory()
            on_setter(btn_on, True)
            m_on = _measure_button(btn_on)
            assert m_on["outer_ring_count"] == 0, f"{name} (on) has pixels in outer ring"
            assert m_on["max_alpha"] > 0
            _assert_channel_close(m_on["rgb"], ICON_ON[:3])


@pytest.mark.medium
def test_bars_match_glyph_rgb_per_state(qapp, monkeypatch):
    """The same state gives the same glyph RGB in both bars (within +-3 per channel)."""
    # SendButton vs HudSendButton
    for on in (False, True):
        c_btn = SendButton()
        c_btn.set_active(on)
        h_btn = HudSendButton()
        h_btn.set_active(on)
        m_c = _measure_button(c_btn)
        m_h = _measure_button(h_btn)
        _assert_channel_close(m_c["rgb"], m_h["rgb"], tolerance=3)

    # Hover SendButtons
    c_btn = SendButton()
    monkeypatch.setattr(c_btn, "underMouse", lambda: True)
    h_btn = HudSendButton()
    monkeypatch.setattr(h_btn, "underMouse", lambda: True)
    _assert_channel_close(_measure_button(c_btn)["rgb"], _measure_button(h_btn)["rgb"], tolerance=3)

    # CameraToggleButton vs HudCameraButton
    for checked in (False, True):
        c_cam = CameraToggleButton(checked=checked)
        h_cam = HudCameraButton(checked=checked)
        m_c = _measure_button(c_cam)
        m_h = _measure_button(h_cam)
        _assert_channel_close(m_c["rgb"], m_h["rgb"], tolerance=3)

    # Hover CameraButtons
    c_cam = CameraToggleButton(checked=False)
    monkeypatch.setattr(c_cam, "underMouse", lambda: True)
    h_cam = HudCameraButton(checked=False)
    monkeypatch.setattr(h_cam, "underMouse", lambda: True)
    _assert_channel_close(_measure_button(c_cam)["rgb"], _measure_button(h_cam)["rgb"], tolerance=3)


@pytest.mark.medium
def test_compact_model_badge(qapp, monkeypatch):
    """Compact ModelBadgeButton matches ICON_ON at rest, ICON_HOVER with Spec 7.4 hover fill on hover, and glyph mapping."""
    for eng in ("claude", "agy", "hermes", "pi"):
        # Rest
        btn_rest = ModelBadgeButton()
        btn_rest.set_engine(eng, is_compact=True)
        m_rest = _measure_button(btn_rest)
        assert m_rest["outer_ring_count"] == 0, f"ModelBadgeButton ({eng}) has outer ring pixels at rest"
        _assert_channel_close(m_rest["rgb"], ICON_ON[:3])

        # Hover (spec 7.4: hover draws color.fill.hover rounded rect + ICON_HOVER glyph)
        btn_hover = ModelBadgeButton()
        btn_hover.set_engine(eng, is_compact=True)
        monkeypatch.setattr(btn_hover, "underMouse", lambda: True)
        m_hover = _measure_button(btn_hover)
        assert m_hover["outer_ring_count"] > 0, f"ModelBadgeButton ({eng}) should paint spec 7.4 hover fill"
        assert 0 < m_hover["outer_max_alpha"] <= 20, (
            f"ModelBadgeButton ({eng}) hover outer ring alpha {m_hover['outer_max_alpha']} out of range"
        )
        _assert_channel_close(m_hover["outer_rgb"], (233, 233, 237), tolerance=16)
        _assert_channel_close(m_hover["rgb"], ICON_HOVER[:3])

        # ENGINE_GLYPHS matches what HudEngineButton shows
        hud_engine = HudEngineButton()
        hud_engine.set_engine(eng)
        expected_glyph = ENGINE_GLYPHS[eng]
        assert hud_engine._glyph == expected_glyph

    # Unknown engine key
    hud_unknown = HudEngineButton()
    hud_unknown.set_engine("custom-engine")
    assert hud_unknown._glyph == UNKNOWN_ENGINE_GLYPH


def test_icon_colour_priority_and_alpha():
    """icon_colour: hover beats on, on beats rest, alpha scales and clamps."""
    # Priority
    assert icon_colour(hovered=True, on=True) == QColor(*ICON_HOVER)
    assert icon_colour(hovered=True, on=False) == QColor(*ICON_HOVER)
    assert icon_colour(hovered=False, on=True) == QColor(*ICON_ON)
    assert icon_colour(hovered=False, on=False) == QColor(*ICON_REST)

    # Alpha scaling
    c_half = icon_colour(hovered=False, on=False, alpha=0.5)
    assert c_half.alpha() == round(ICON_REST[3] * 0.5)
    assert (c_half.red(), c_half.green(), c_half.blue()) == ICON_REST[:3]

    # Alpha clamping
    c_neg = icon_colour(hovered=False, on=False, alpha=-0.5)
    assert c_neg.alpha() == 0
    c_over = icon_colour(hovered=False, on=False, alpha=1.5)
    assert c_over.alpha() == ICON_REST[3]


def test_palette_qcolor():
    """palette_qcolor parses rgba(), hex formats, and raises ValueError on invalid input."""
    # 7 palette rgba fields
    rgba_fields = [
        ("surface", NOCTURNE_PALETTE.surface),
        ("surface_bubble", NOCTURNE_PALETTE.surface_bubble),
        ("surface_dark", NOCTURNE_PALETTE.surface_dark),
        ("border", NOCTURNE_PALETTE.border),
        ("border_focused", NOCTURNE_PALETTE.border_focused),
        ("accent_glow", NOCTURNE_PALETTE.accent_glow),
        ("text_muted", NOCTURNE_PALETTE.text_muted),
    ]

    for name, val in rgba_fields:
        c = palette_qcolor(val)
        assert c.isValid(), f"Palette field {name} ({val}) produced invalid QColor"
        # Extract float alpha from val
        m = re.search(r"rgba\(\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*([0-9.]+)\s*\)", val)
        assert m is not None, f"Could not match rgba pattern for {val}"
        expected_alpha = round(float(m.group(1)) * 255)
        assert c.alpha() == expected_alpha, f"Alpha mismatch for {name}: {c.alpha()} vs {expected_alpha}"

    # Valid hex
    assert palette_qcolor("#f3f5fe") == QColor("#f3f5fe")
    assert palette_qcolor("#80d2cefd") == QColor("#80d2cefd")

    # Invalid values
    with pytest.raises(ValueError):
        palette_qcolor("rgba(1,2)")
    with pytest.raises(ValueError):
        palette_qcolor("nonsense")
    with pytest.raises(ValueError):
        palette_qcolor("rgba(300, 0, 0, 0.5)")


def test_no_qcolor_with_rgba_fields_in_source():
    """Neither src/hud.py nor src/prompt_bar.py contains QColor(NOCTURNE_PALETTE.<rgba_field>)."""
    worktree_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    rgba_fields = ["surface", "surface_bubble", "surface_dark", "border", "border_focused", "accent_glow", "text_muted"]

    for subpath in ("src/hud.py", "src/prompt_bar.py"):
        full_path = os.path.join(worktree_root, subpath)
        with open(full_path, "r", encoding="utf-8") as f:
            code = f.read()
        for field in rgba_fields:
            pattern = f"QColor(NOCTURNE_PALETTE.{field}"
            assert pattern not in code, f"{subpath} contains forbidden pattern: {pattern}"


@pytest.mark.medium
def test_paint_prompt_frame(qapp):
    """paint_prompt_frame renders lavender border + glow when focused, muted when unfocused, nothing at alpha=0."""
    def _render_frame(focused, alpha=1.0):
        img = QImage(100, 40, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_prompt_frame(p, 100, 40, 12.0, focused=focused, alpha=alpha)
        p.end()
        return img.convertToFormat(QImage.Format.Format_ARGB32)

    # alpha=0 paints nothing
    img_zero = _render_frame(False, alpha=0.0)
    has_any = any((img_zero.pixel(x, y) >> 24) & 0xFF > 0 for y in range(40) for x in range(100))
    assert not has_any, "paint_prompt_frame with alpha=0 painted pixels"

    # focused: lavender border at (0, 20) and glow ring at (1, 20)
    img_foc = _render_frame(True)
    p_border = img_foc.pixel(0, 20)
    p_glow = img_foc.pixel(1, 20)
    p_inside = img_foc.pixel(10, 20)
    assert ((p_inside >> 24) & 0xFF) == 0, "paint_prompt_frame drew unexpected fill"
    # Border matches lavender (145, 132, 217)
    _assert_channel_close(
        ((p_border >> 16) & 0xFF, (p_border >> 8) & 0xFF, p_border & 0xFF),
        (145, 132, 217),
        tolerance=3,
    )
    # Glow matches lavender (145, 132, 217; tol=4 for 0.10 alpha premultiplication rounding)
    _assert_channel_close(
        ((p_glow >> 16) & 0xFF, (p_glow >> 8) & 0xFF, p_glow & 0xFF),
        (145, 132, 217),
        tolerance=4,
    )

    # unfocused: muted border at (0, 20), no glow at (1, 20)
    img_unfoc = _render_frame(False)
    p_unfoc_border = img_unfoc.pixel(0, 20)
    p_unfoc_glow = img_unfoc.pixel(1, 20)
    assert ((p_unfoc_glow >> 24) & 0xFF) == 0, "unfocused frame drew unexpected glow"
    _assert_channel_close(
        ((p_unfoc_border >> 16) & 0xFF, (p_unfoc_border >> 8) & 0xFF, p_unfoc_border & 0xFF),
        (233, 233, 237),
        tolerance=3,
    )


@pytest.mark.medium
def test_hud_prompt_box_renders_same_pixels(qapp):
    """HudPromptBox renders identical pixels to paint_prompt_frame plus surface fill."""
    def _reference_render(w, h, radius, focused, alpha=1.0):
        img = QImage(int(w), int(h), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        bg_col = QColor(32, 34, 48, int(round(0.94 * alpha * 255)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(bg_col))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), radius, radius)
        paint_prompt_frame(p, w, h, radius, focused=focused, alpha=alpha)
        p.end()
        return img.convertToFormat(QImage.Format.Format_ARGB32)

    class FakeWin(QWidget):
        def __init__(self, focused):
            super().__init__()
            self._bar_alpha = 1.0
            self.input_box = QWidget()
            self.input_box.hasFocus = lambda: focused

    for focused in (True, False):
        win = FakeWin(focused)
        box = HudPromptBox(win)
        box.resize(300, 50)
        img_box = QImage(300, 50, QImage.Format.Format_ARGB32_Premultiplied)
        img_box.fill(Qt.GlobalColor.transparent)
        box.render(img_box, QPoint(), QRegion(), box.RenderFlag(0))
        img_box = img_box.convertToFormat(QImage.Format.Format_ARGB32)

        from src.theme import RADIUS_LG
        img_ref = _reference_render(300, 50, float(RADIUS_LG), focused, 1.0)
        for y in range(50):
            for x in range(300):
                assert img_box.pixel(x, y) == img_ref.pixel(x, y), (
                    f"Pixel mismatch at ({x}, {y}) for focused={focused}"
                )


@pytest.mark.medium
def test_capsule_container_focus_and_fill(qapp, tmp_path, monkeypatch):
    """PromptBarContainer fills surface color, paints lavender border on input focus, and updates on focus events."""
    class FakeCapsule(QWidget):
        def __init__(self, focused):
            super().__init__()
            self.input_box = QWidget()
            # Patched hasFocus to test focus state
            self.input_box.hasFocus = lambda: focused

    expected_surface = palette_qcolor(NOCTURNE_PALETTE.surface)

    # 1. Focused
    win_foc = FakeCapsule(True)
    c_foc = PromptBarContainer(win_foc)
    c_foc.resize(420, 44)
    img_foc = QImage(420, 44, QImage.Format.Format_ARGB32_Premultiplied)
    img_foc.fill(Qt.GlobalColor.transparent)
    c_foc.render(img_foc, QPoint(), QRegion(), c_foc.RenderFlag(0))
    img_foc = img_foc.convertToFormat(QImage.Format.Format_ARGB32)

    # Center fill pixel at (210, 22)
    p_center = img_foc.pixel(210, 22)
    center_alpha = (p_center >> 24) & 0xFF
    center_rgb = ((p_center >> 16) & 0xFF, (p_center >> 8) & 0xFF, p_center & 0xFF)
    assert center_alpha > 0, "Center fill is transparent"
    assert center_rgb != (0, 0, 0), "Center fill is black"
    _assert_channel_close(center_rgb, (expected_surface.red(), expected_surface.green(), expected_surface.blue()))

    # Border pixel at (0, 22) for focused vs unfocused
    border_foc = img_foc.pixel(0, 22)

    # 2. Unfocused
    win_unfoc = FakeCapsule(False)
    c_unfoc = PromptBarContainer(win_unfoc)
    c_unfoc.resize(420, 44)
    img_unfoc = QImage(420, 44, QImage.Format.Format_ARGB32_Premultiplied)
    img_unfoc.fill(Qt.GlobalColor.transparent)
    c_unfoc.render(img_unfoc, QPoint(), QRegion(), c_unfoc.RenderFlag(0))
    img_unfoc = img_unfoc.convertToFormat(QImage.Format.Format_ARGB32)

    border_unfoc = img_unfoc.pixel(0, 22)
    assert border_foc != border_unfoc, "Focused and unfocused containers painted identical border pixels"

    # Assert focused and unfocused border pixel colors (A2: full accent #9184d9 when focused, muted border when unfocused)
    _assert_channel_close(
        ((border_foc >> 16) & 0xFF, (border_foc >> 8) & 0xFF, border_foc & 0xFF),
        (145, 132, 217),
        tolerance=3,
    )
    _assert_channel_close(
        ((border_unfoc >> 16) & 0xFF, (border_unfoc >> 8) & 0xFF, border_unfoc & 0xFF),
        (90, 90, 102),
        tolerance=3,
    )

    # 3. Real PromptBarWindow input focus events trigger container.update()
    from test_prompt_bar_transcript import Bar

    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        updates = 0
        orig_update = bar.window.container.update

        def _counted_update():
            nonlocal updates
            updates += 1
            orig_update()

        monkeypatch.setattr(bar.window.container, "update", _counted_update)

        QApplication.sendEvent(bar.window.input_box, QFocusEvent(QEvent.Type.FocusIn))
        assert updates == 1
        QApplication.sendEvent(bar.window.input_box, QFocusEvent(QEvent.Type.FocusOut))
        assert updates == 2
    finally:
        bar.close()


@pytest.mark.medium
def test_placeholders(qapp, tmp_path, monkeypatch):
    """Placeholders match spec, follow target in HUD, and contain no 'Ctrl' hint."""
    import win32gui
    from test_prompt_bar_transcript import Bar
    from test_hud import _target_hud, _FakeTurns

    # Capsule: after construction and after show_bar
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        assert bar.window.input_box.placeholderText() == CAPSULE_PLACEHOLDER
        assert "Ctrl" not in bar.window.input_box.placeholderText()

        # Monkeypatch win32 calls for show_bar
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
        monkeypatch.setattr(bar.window, "show", lambda: None)
        bar.window.show_bar()
        assert bar.window.input_box.placeholderText() == CAPSULE_PLACEHOLDER
        assert "Ctrl" not in bar.window.input_box.placeholderText()
    finally:
        bar.close()

    # HUD: hud_placeholder unit test
    assert hud_placeholder("middleman") == "Ask the Middleman for anything"
    assert hud_placeholder("frontline") == "Ask the Frontline anything"
    assert "Ctrl" not in hud_placeholder("middleman")
    assert "Ctrl" not in hud_placeholder("frontline")

    # HUD: with target switching
    hud, *_ = _target_hud(tmp_path / "hud", _FakeTurns())
    try:
        assert hud.input_box.placeholderText() == "Ask the Middleman for anything"
        assert "Ctrl" not in hud.input_box.placeholderText()

        hud.set_target("frontline")
        assert hud.input_box.placeholderText() == "Ask the Frontline anything"
        assert "Ctrl" not in hud.input_box.placeholderText()

        hud.set_target("middleman")
        assert hud.input_box.placeholderText() == "Ask the Middleman for anything"
        assert "Ctrl" not in hud.input_box.placeholderText()
    finally:
        hud.close()


def test_format_duration():
    """format_duration handles units, zero suppression, thresholds, and invalid values."""
    cases = [
        (0, "0s"),
        (0.4, "<1s"),
        (1.9, "1s"),
        (2, "2s"),
        (59.9, "59s"),
        (60, "1m"),
        (62, "1m 2s"),
        (3600, "1h"),
        (3604, "1h 4s"),
        (3904, "1h 5m 4s"),
        (-1, "0s"),
        (float("nan"), "0s"),
        (float("inf"), "0s"),
    ]
    for val, expected in cases:
        assert format_duration(val) == expected, f"Failed for {val}: expected {expected}, got {format_duration(val)}"


@pytest.mark.medium
def test_capsule_engine_done_card_status(qapp, tmp_path, monkeypatch):
    """_on_engine_done card status is format_duration(elapsed) with no 'answered in'."""
    from test_prompt_bar_transcript import Bar

    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        bar.window.turn_started_at = time.time() - 2.5
        ctx = TurnContext(prompt="test prompt", capture=None, submitted_at=time.time() - 2.5)
        bar.window._on_engine_done("agy", "Here is an answer", context=ctx)
        header = bar.window.response_card.header_label.text()
        assert "answered in" not in header
        assert "· 2s" in header
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_card_progress_duration(qapp, tmp_path, monkeypatch):
    """Capsule card progress shows format_duration ("1m 15s") and not raw seconds ("75s")."""
    from test_prompt_bar_transcript import Bar

    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.turn_surface = "capsule"
        w.turn_status = "Thinking..."
        now = 1000.0
        monkeypatch.setattr(time, "time", lambda: now)
        w.turn_started_at = now - 75.0
        w._render_progress()
        header = w.response_card.header_label.text()
        assert "Thinking... · 1m 15s" in header
        assert "75s" not in header
    finally:
        bar.close()


def test_running_status_format_durations():
    """format_running_status formats elapsed with format_duration ("1m 5s", "<1s")."""
    started = 1000.0
    ex = Exchange(exchange_id="ex-1", state="running", started_at=started, status="Thinking...")
    assert format_running_status(ex, now=started + 65.0) == "Thinking... · 1m 5s"
    assert format_running_status(ex, now=started + 0.4) == "Thinking... · <1s"


def _render_widget_img(w: QWidget) -> QImage:
    img = QImage(max(1, w.width()), max(1, w.height()), QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    w.render(img, QPoint(), QRegion(), QWidget.RenderFlag(0))
    return img.convertToFormat(QImage.Format.Format_ARGB32)


def _count_diff_pixels(a: QImage, b: QImage) -> int:
    assert a.size() == b.size()
    diff = 0
    for y in range(a.height()):
        for x in range(a.width()):
            if a.pixel(x, y) != b.pixel(x, y):
                diff += 1
    return diff


@pytest.mark.medium
def test_step_a_controls_pressed_focus_disabled_and_no_disabled_hover(qapp, monkeypatch):
    """#137: Step A painted controls render distinct pressed, focus, disabled states and suppress hover when disabled."""
    from src.hud import HudTargetChip

    def _mk_compact_badge():
        b = ModelBadgeButton()
        b.set_engine("claude", True)
        return b

    def _mk_chip(target: str):
        def _f():
            c = HudTargetChip()
            c.set_target(target)
            return c
        return _f

    def _mk_engine():
        e = HudEngineButton()
        e.set_engine("claude")
        return e

    controls = [
        ("SendButton", SendButton),
        ("CameraToggleButton", lambda: CameraToggleButton(checked=False)),
        ("HudSendButton", HudSendButton),
        ("HudCameraButton", lambda: HudCameraButton(checked=False)),
        ("HudKeepShownButton", HudKeepShownButton),
        ("HudPinButton", HudPinButton),
        ("HudMinimizeButton", HudMinimizeButton),
        ("HudCloseButton", HudCloseButton),
        ("ModelBadgeButton(compact)", _mk_compact_badge),
        ("HudTargetChip(middleman)", _mk_chip("middleman")),
        ("HudTargetChip(frontline)", _mk_chip("frontline")),
        ("HudEngineButton", _mk_engine),
    ]

    for name, factory in controls:
        def _snap(*, hovered=False, pressed=False, focused=False, enabled=True):
            w = factory()
            w.setEnabled(enabled)
            monkeypatch.setattr(w, "underMouse", lambda h=hovered: h)
            monkeypatch.setattr(w, "isDown", lambda p=pressed: p)
            monkeypatch.setattr(w, "hasFocus", lambda f=focused: f)
            return _render_widget_img(w)

        im_norm = _snap()
        im_hov = _snap(hovered=True)
        im_prs = _snap(pressed=True)
        im_foc = _snap(focused=True)
        im_dis = _snap(enabled=False)
        im_dis_hov = _snap(hovered=True, enabled=False)

        assert _count_diff_pixels(im_norm, im_prs) > 0, f"{name}: pressed identical to normal"
        assert _count_diff_pixels(im_hov, im_prs) > 0, f"{name}: pressed identical to hover"
        assert _count_diff_pixels(im_norm, im_foc) > 0, f"{name}: focus identical to normal"
        assert _count_diff_pixels(im_norm, im_dis) > 0, f"{name}: disabled identical to normal"
        assert _count_diff_pixels(im_dis, im_dis_hov) == 0, f"{name}: hover leaked onto disabled"


@pytest.mark.medium
def test_prompt_inputs_and_boxes_disabled_state(qapp, tmp_path, monkeypatch):
    """#137: C46/C47 (HudPromptBox/HudPromptEdit) and C55/C56 (PromptBarContainer/PromptInput) have disabled styling."""
    from src.hud import HudPromptEdit
    from src.theme import COLOR_SELECTION
    from test_prompt_bar_transcript import Bar

    class _FakeHudWin(QWidget):
        def __init__(self, enabled: bool):
            super().__init__()
            self._bar_alpha = 1.0
            self.input_box = HudPromptEdit(self)
            self.input_box.setEnabled(enabled)

    w_en = _FakeHudWin(True)
    pb_en = HudPromptBox(w_en)
    pb_en.resize(240, 48)
    w_dis = _FakeHudWin(False)
    pb_dis = HudPromptBox(w_dis)
    pb_dis.setEnabled(False)
    pb_dis.resize(240, 48)
    assert _count_diff_pixels(_render_widget_img(pb_en), _render_widget_img(pb_dis)) > 0

    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        win = bar.window
        ss = win.styleSheet()
        assert "QPlainTextEdit#PromptInput:disabled" in ss
        assert f"selection-background-color: {COLOR_SELECTION}" in ss

        win.setFixedWidth(240)
        win.show()
        qapp.processEvents()
        win.container.setEnabled(True)
        win.input_box.setEnabled(True)
        qapp.processEvents()
        im_en = _render_widget_img(win.container)

        win.container.setEnabled(False)
        win.input_box.setEnabled(False)
        qapp.processEvents()
        im_dis = _render_widget_img(win.container)
        assert _count_diff_pixels(im_en, im_dis) > 0
    finally:
        bar.close()
