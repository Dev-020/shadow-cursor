"""
Settings widget and Target & trust page (#056, #067 P3).

Provides the Settings widget in Full Shadow with page navigation and the
Target & trust page for managing trusted repositories and current target folder.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import threading
from typing import Any, Callable, Optional

from PyQt6.QtCore import QEvent, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QPainter
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from src.base_widget import BaseDashboardWidget
from src.config import ORCHESTRATION_CONFIG
from src.settings_editor import Row, SettingsEditor
from src.orchestration.target import (
    FolderRow,
    SOURCE_WORDS,
    TargetState,
    add_ignore_lines,
    check_for_trust,
    folder_rows,
    path_key,
)
from src.theme import (
    BORDER_WIDTH_FOCUS,
    BORDER_WIDTH_HAIRLINE,
    COLOR_ACCENT_BASE,
    COLOR_ACCENT_LINE,
    COLOR_ACCENT_LINE_MID,
    COLOR_ACCENT_LINE_STRONG,
    COLOR_ACCENT_PRESSED,
    COLOR_ACCENT_SOFT,
    COLOR_ACCENT_STRONG,
    COLOR_ACCENT_TINT,
    COLOR_ACCENT_TINT_STRONG,
    COLOR_FILL_HOVER,
    COLOR_FILL_PRESSED,
    COLOR_FILL_TRACK,
    COLOR_FOCUS_RING,
    COLOR_LINE_DEFAULT,
    COLOR_LINE_STRONG,
    COLOR_LINE_SUBTLE,
    COLOR_SELECTION,
    COLOR_STATUS_ALERT_BASE,
    COLOR_STATUS_ALERT_LINE,
    COLOR_STATUS_ALERT_TINT,
    COLOR_STATUS_ALERT_TINT_STRONG,
    COLOR_SURFACE_DEEP,
    COLOR_TEXT_PRIMARY,
    COLOR_TEXT_SECONDARY,
    COLOR_TEXT_STRONG,
    COLOR_TEXT_TERTIARY,
    COMPONENT_INPUT_BORDER,
    COMPONENT_INPUT_BORDER_FOCUS,
    COMPONENT_SCROLLBAR_HANDLE,
    COMPONENT_SCROLLBAR_HANDLE_HOVER,
    COMPONENT_SCROLLBAR_WIDTH,
    FONT_FAMILY_CODE,
    FONT_SIZE_2XS,
    FONT_SIZE_LG,
    FONT_SIZE_MD,
    FONT_SIZE_SM,
    FONT_SIZE_XL,
    FONT_SIZE_XS,
    FONT_WEIGHT_MEDIUM,
    FONT_WEIGHT_STRONG,
    OPACITY_DISABLED,
    RADIUS_MD,
    RADIUS_SM,
    RADIUS_XS,
    SPACE_10,
    SPACE_12,
    SPACE_16,
    SPACE_2,
    SPACE_20,
    SPACE_4,
    SPACE_6,
    SPACE_8,
)

_RGBA_RE = re.compile(
    r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([0-9.]+)\s*)?\)$",
    re.IGNORECASE,
)


def _with_alpha(color_css: str, scale: float) -> str:
    """Return an ``rgba(r, g, b, a)`` CSS string with *color_css*'s alpha scaled by *scale*."""
    m = _RGBA_RE.match(color_css.strip())
    if m:
        r, g, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
        base_a = float(m.group(4)) if m.group(4) is not None else 1.0
    else:
        qc = QColor(color_css)
        r, g, b, base_a = qc.red(), qc.green(), qc.blue(), qc.alphaF()
    a = max(0.0, min(1.0, base_a * scale))
    return f"rgba({r}, {g}, {b}, {a:.3g})"


def _check_svg_path() -> str:
    return (Path(__file__).resolve().parent / "ui_assets" / "check.svg").as_posix()


_SCROLL_AREA_QSS = (
    "QScrollArea { background: transparent; border: none; } "
    f"QScrollBar:vertical {{ width: {COMPONENT_SCROLLBAR_WIDTH}px; background: transparent; margin: {SPACE_2}px; }} "
    f"QScrollBar::handle:vertical {{ background: {COMPONENT_SCROLLBAR_HANDLE}; border-radius: {RADIUS_XS}px; min-height: {SPACE_20}px; }} "
    f"QScrollBar::handle:vertical:hover {{ background: {COMPONENT_SCROLLBAR_HANDLE_HOVER}; }} "
    f"QScrollBar::handle:vertical:pressed {{ background: {COLOR_ACCENT_LINE_STRONG}; }} "
    "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; } "
    "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
)


def _card_qss(obj_name: str, *, bg: str = COLOR_FILL_HOVER, border: str = COLOR_LINE_SUBTLE, radius: int = RADIUS_MD) -> str:
    return (
        f"QFrame#{obj_name} {{ background: {bg}; border: {BORDER_WIDTH_HAIRLINE}px solid {border}; "
        f"border-radius: {radius}px; padding: {SPACE_6}px; }}"
    )


def _secondary_btn_qss(pad_v: int, pad_h: int, font_size: float | int) -> str:
    return (
        f"QPushButton {{ background: {COLOR_FILL_HOVER}; color: {COLOR_TEXT_PRIMARY}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_DEFAULT}; border-radius: {RADIUS_SM}px; "
        f"padding: {pad_v}px {pad_h}px; font-size: {font_size}px; }} "
        f"QPushButton:hover {{ background: {COLOR_FILL_PRESSED}; color: {COLOR_TEXT_STRONG}; }} "
        f"QPushButton:pressed {{ background: {COLOR_FILL_TRACK}; color: {COLOR_TEXT_STRONG}; }} "
        f"QPushButton:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QPushButton:disabled {{ color: {_with_alpha(COLOR_TEXT_PRIMARY, OPACITY_DISABLED)}; "
        f"border-color: {_with_alpha(COLOR_LINE_DEFAULT, OPACITY_DISABLED)}; "
        f"background: {_with_alpha(COLOR_FILL_HOVER, OPACITY_DISABLED)}; }}"
    )


def _accent_btn_qss(
    *,
    fill: str,
    hover_fill: str,
    pressed_fill: str,
    text_color: str,
    pad_v: int,
    pad_h: int,
    font_size: float | int,
    bold: bool = False,
) -> str:
    weight = f" font-weight: {FONT_WEIGHT_STRONG};" if bold else ""
    return (
        f"QPushButton {{ background: {fill}; color: {text_color}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_ACCENT_LINE}; border-radius: {RADIUS_SM}px; "
        f"padding: {pad_v}px {pad_h}px; font-size: {font_size}px;{weight} }} "
        f"QPushButton:hover {{ background: {hover_fill}; color: {COLOR_TEXT_STRONG}; }} "
        f"QPushButton:pressed {{ background: {pressed_fill}; border-color: {COLOR_ACCENT_PRESSED}; }} "
        f"QPushButton:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QPushButton:disabled {{ color: {_with_alpha(text_color, OPACITY_DISABLED)}; "
        f"border-color: {_with_alpha(COLOR_ACCENT_LINE, OPACITY_DISABLED)}; "
        f"background: {_with_alpha(fill, OPACITY_DISABLED)}; }}"
    )


def _alert_btn_qss() -> str:
    return (
        f"QPushButton {{ background: {COLOR_STATUS_ALERT_TINT_STRONG}; color: {COLOR_TEXT_STRONG}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_STATUS_ALERT_LINE}; border-radius: {RADIUS_SM}px; "
        f"padding: {SPACE_4}px {SPACE_10}px; font-size: {FONT_SIZE_SM}px; font-weight: {FONT_WEIGHT_STRONG}; }} "
        f"QPushButton:hover {{ background: {_with_alpha(COLOR_STATUS_ALERT_BASE, 0.42)}; border-color: {COLOR_STATUS_ALERT_BASE}; }} "
        f"QPushButton:pressed {{ background: {_with_alpha(COLOR_STATUS_ALERT_BASE, 0.55)}; border-color: {COLOR_STATUS_ALERT_BASE}; }} "
        f"QPushButton:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QPushButton:disabled {{ color: {_with_alpha(COLOR_TEXT_STRONG, OPACITY_DISABLED)}; "
        f"border-color: {_with_alpha(COLOR_STATUS_ALERT_LINE, OPACITY_DISABLED)}; "
        f"background: {_with_alpha(COLOR_STATUS_ALERT_TINT_STRONG, OPACITY_DISABLED)}; }}"
    )


def _ghost_btn_qss() -> str:
    return (
        f"QPushButton {{ background: transparent; border: {BORDER_WIDTH_HAIRLINE}px solid transparent; "
        f"border-radius: {RADIUS_SM}px; color: {COLOR_TEXT_SECONDARY}; font-size: {FONT_SIZE_MD}px; padding: {SPACE_4}px; }} "
        f"QPushButton:hover {{ color: {COLOR_TEXT_PRIMARY}; background: {COLOR_FILL_HOVER}; }} "
        f"QPushButton:pressed {{ color: {COLOR_TEXT_STRONG}; background: {COLOR_FILL_PRESSED}; }} "
        f"QPushButton:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QPushButton:disabled {{ color: {_with_alpha(COLOR_TEXT_SECONDARY, OPACITY_DISABLED)}; background: transparent; }}"
    )


def _input_qss(
    selector: str,
    *,
    bg: str = COLOR_FILL_HOVER,
    pad_v: int = SPACE_2,
    pad_h: int = SPACE_6,
    font_size: float | int = FONT_SIZE_SM,
    monospace: bool = False,
    with_hover_bg: bool = False,
) -> str:
    mono = f" font-family: {FONT_FAMILY_CODE[0]}, monospace;" if monospace else ""
    hover_extra = f" background: {COLOR_FILL_PRESSED};" if with_hover_bg else ""
    pressed = (
        f"{selector}:pressed {{ background: {COLOR_FILL_TRACK}; }} "
        if with_hover_bg
        else ""
    )
    return (
        f"{selector} {{ background: {bg}; color: {COLOR_TEXT_STRONG}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COMPONENT_INPUT_BORDER}; border-radius: {RADIUS_SM}px; "
        f"padding: {pad_v}px {pad_h}px; font-size: {font_size}px; selection-background-color: {COLOR_SELECTION};{mono} }} "
        f"{selector}:hover {{ border-color: {COLOR_LINE_STRONG};{hover_extra} }} "
        f"{pressed}"
        f"{selector}:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COMPONENT_INPUT_BORDER_FOCUS}; }} "
        f"{selector}:disabled {{ color: {_with_alpha(COLOR_TEXT_STRONG, OPACITY_DISABLED)}; "
        f"border-color: {_with_alpha(COMPONENT_INPUT_BORDER, OPACITY_DISABLED)}; "
        f"background: {_with_alpha(bg, OPACITY_DISABLED)}; }}"
    )


def _checkbox_qss(
    svg_path: str,
    *,
    text_color: str = COLOR_TEXT_STRONG,
    font_weight: int | None = None,
) -> str:
    weight = f" font-weight: {font_weight};" if font_weight is not None else ""
    disabled_accent = _with_alpha(COLOR_ACCENT_BASE, OPACITY_DISABLED)
    return (
        f"QCheckBox {{ background: transparent; border: none; color: {text_color}; font-size: {FONT_SIZE_SM}px;{weight} }} "
        f"QCheckBox:disabled {{ color: {_with_alpha(text_color, OPACITY_DISABLED)}; }} "
        f"QCheckBox::indicator {{ width: 14px; height: 14px; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_STRONG}; border-radius: {RADIUS_XS}px; "
        f"background: {COLOR_FILL_HOVER}; }} "
        f"QCheckBox::indicator:hover {{ border-color: {COLOR_TEXT_SECONDARY}; }} "
        f"QCheckBox::indicator:pressed {{ background: {COLOR_FILL_PRESSED}; }} "
        f"QCheckBox::indicator:checked {{ background: {COLOR_ACCENT_BASE}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_ACCENT_BASE}; image: url({svg_path}); }} "
        f"QCheckBox::indicator:checked:hover {{ background: {COLOR_ACCENT_BASE}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_ACCENT_SOFT}; image: url({svg_path}); }} "
        f"QCheckBox::indicator:checked:pressed {{ background: {COLOR_ACCENT_PRESSED}; "
        f"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_ACCENT_PRESSED}; image: url({svg_path}); }} "
        f"QCheckBox::indicator:focus {{ border: {BORDER_WIDTH_FOCUS}px solid {COLOR_FOCUS_RING}; }} "
        f"QCheckBox::indicator:disabled {{ border-color: {_with_alpha(COLOR_LINE_STRONG, OPACITY_DISABLED)}; "
        f"background: {_with_alpha(COLOR_FILL_HOVER, OPACITY_DISABLED)}; }} "
        f"QCheckBox::indicator:checked:disabled {{ background: {disabled_accent}; "
        f"border-color: {disabled_accent}; image: url({svg_path}); }}"
    )


class ElidingLabel(QLabel):
    """A label that elides its plain text with an ellipsis when constrained."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        metrics = self.fontMetrics()
        elided = metrics.elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width())
        painter.drawText(self.rect(), self.alignment(), elided)

    def minimumSizeHint(self) -> QSize:
        return QSize(10, self.fontMetrics().height())


class TargetTrustPage(QWidget):
    """The Target & trust settings page (Page 1).

    Manages target folder viewing, switching, trust status, and revocation.
    """

    _action_done = pyqtSignal(str, object, object)  # (what, context, result)
    _state_changed = pyqtSignal()

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        target_state: Optional[Any] = None,
        runner: Optional[Any] = None,
        open_file: Optional[Callable[[str], Any]] = None,
        browse: Optional[Callable[[], str]] = None,
        orchestrator_enabled: Optional[bool] = None,
    ) -> None:
        super().__init__(parent)
        self.target_state = target_state
        self.runner = runner
        self.open_file_fn = open_file or (lambda p: QDesktopServices.openUrl(QUrl.fromLocalFile(p)))
        self.browse_fn = browse or (lambda: QFileDialog.getExistingDirectory(self, "Choose a folder"))
        self.orchestrator_enabled = (
            ORCHESTRATION_CONFIG.enabled if orchestrator_enabled is None else bool(orchestrator_enabled)
        )

        self._pending_action: Optional[tuple[str, str]] = None  # (action_type, path)
        self._action_in_flight = False
        self.current_report = None

        self._action_done.connect(self._on_action_done)
        self._state_changed.connect(self.refresh)

        if self.target_state is not None and hasattr(self.target_state, "add_listener"):
            self.target_state.add_listener(lambda old, new: self._state_changed.emit())

        self._init_ui()

    def _init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(10)

        # Demo mode unavailable notice (Decision 8)
        if self.target_state is None:
            self.unavailable_lbl = QLabel("Target & trust isn't available in this mode.", self)
            self.unavailable_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.unavailable_lbl.setStyleSheet(
                f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XL}px;"
            )
            main_layout.addWidget(self.unavailable_lbl)
            return

        self.view_stack = QStackedWidget(self)
        main_layout.addWidget(self.view_stack, 1)

        # View 0: List view
        self.list_view = QWidget(self)
        list_layout = QVBoxLayout(self.list_view)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(8)

        # --- Current Target Card ---
        self.target_card = QFrame(self.list_view)
        self.target_card.setObjectName("targetCard")
        self.target_card.setStyleSheet(_card_qss("targetCard"))
        card_layout = QVBoxLayout(self.target_card)
        card_layout.setContentsMargins(8, 8, 8, 8)
        card_layout.setSpacing(4)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        self.target_title_lbl = QLabel("Current Target:", self.target_card)
        self.target_title_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_SM}px; font-weight: {FONT_WEIGHT_STRONG};"
        )
        header_row.addWidget(self.target_title_lbl)

        self.target_path_lbl = ElidingLabel("No target", self.target_card)
        self.target_path_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_STRONG}; font-size: {FONT_SIZE_LG}px; font-weight: {FONT_WEIGHT_MEDIUM};"
        )
        header_row.addWidget(self.target_path_lbl, 1)

        self.trust_btn = QPushButton("Trust this folder…", self.target_card)
        self.trust_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.trust_btn.setStyleSheet(
            _accent_btn_qss(
                fill=COLOR_ACCENT_TINT,
                hover_fill=COLOR_ACCENT_TINT_STRONG,
                pressed_fill=COLOR_ACCENT_LINE,
                text_color=COLOR_ACCENT_STRONG,
                pad_v=SPACE_4,
                pad_h=SPACE_8,
                font_size=FONT_SIZE_SM,
            )
        )
        self.trust_btn.clicked.connect(self._on_trust_current_clicked)
        self.trust_btn.hide()
        header_row.addWidget(self.trust_btn)
        card_layout.addLayout(header_row)

        details_row = QHBoxLayout()
        details_row.setContentsMargins(0, 0, 0, 0)
        details_row.setSpacing(8)

        self.target_state_lbl = QLabel(self.target_card)
        self.target_state_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_SECONDARY}; font-size: {FONT_SIZE_SM}px;"
        )
        details_row.addWidget(self.target_state_lbl)

        self.target_source_lbl = QLabel(self.target_card)
        self.target_source_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XS}px; font-style: italic;"
        )
        details_row.addWidget(self.target_source_lbl)
        details_row.addStretch()
        card_layout.addLayout(details_row)

        self.locked_lbl = QLabel(self.target_card)
        self.locked_lbl.setWordWrap(True)
        self.locked_lbl.setStyleSheet(
            f"color: {COLOR_STATUS_ALERT_BASE}; font-size: {FONT_SIZE_XS}px; margin-top: {SPACE_2}px;"
        )
        self.locked_lbl.hide()
        card_layout.addWidget(self.locked_lbl)

        list_layout.addWidget(self.target_card)

        # --- Folder List Header ---
        folders_header = QHBoxLayout()
        folders_header.setContentsMargins(2, 4, 2, 0)
        list_lbl = QLabel("Folders", self.list_view)
        list_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_SECONDARY}; font-size: {FONT_SIZE_MD}px; font-weight: {FONT_WEIGHT_STRONG};"
        )
        folders_header.addWidget(list_lbl)
        folders_header.addStretch()
        list_layout.addLayout(folders_header)

        # --- Folder Scroll Area ---
        self.scroll_area = QScrollArea(self.list_view)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setStyleSheet(_SCROLL_AREA_QSS)

        self.folder_rows_container = QWidget()
        self.folder_rows_container.setStyleSheet("background: transparent;")
        self.folder_rows_layout = QVBoxLayout(self.folder_rows_container)
        self.folder_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.folder_rows_layout.setSpacing(4)
        self.folder_rows_layout.addStretch()

        self.scroll_area.setWidget(self.folder_rows_container)
        list_layout.addWidget(self.scroll_area, 1)

        self.row_widgets: list[QWidget] = []

        # --- Browse Button ---
        browse_row = QHBoxLayout()
        browse_row.setContentsMargins(0, 2, 0, 0)
        self.browse_btn = QPushButton("Browse…", self.list_view)
        self.browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.browse_btn.setStyleSheet(_secondary_btn_qss(SPACE_4, SPACE_12, FONT_SIZE_SM))
        self.browse_btn.clicked.connect(self._on_browse_clicked)
        browse_row.addWidget(self.browse_btn)
        browse_row.addStretch()
        list_layout.addLayout(browse_row)

        # --- Inline Confirm Bar ---
        self.confirm_bar = QFrame(self.list_view)
        self.confirm_bar.setObjectName("confirmBar")
        self.confirm_bar.setStyleSheet(
            _card_qss("confirmBar", bg=COLOR_STATUS_ALERT_TINT, border=COLOR_STATUS_ALERT_LINE)
        )
        confirm_layout = QVBoxLayout(self.confirm_bar)
        confirm_layout.setContentsMargins(6, 6, 6, 6)
        confirm_layout.setSpacing(6)

        self.confirm_msg_lbl = QLabel(self.confirm_bar)
        self.confirm_msg_lbl.setWordWrap(True)
        self.confirm_msg_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_STRONG}; font-size: {FONT_SIZE_SM}px;"
        )
        confirm_layout.addWidget(self.confirm_msg_lbl)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(6)
        btn_row.addStretch()

        self.cancel_btn = QPushButton("Cancel", self.confirm_bar)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.setStyleSheet(_secondary_btn_qss(SPACE_4, SPACE_10, FONT_SIZE_SM))
        self.cancel_btn.clicked.connect(self._on_cancel_confirm)
        btn_row.addWidget(self.cancel_btn)

        self.confirm_bar_btn = QPushButton("Stop and switch", self.confirm_bar)
        self.confirm_bar_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_bar_btn.setStyleSheet(_alert_btn_qss())
        self.confirm_bar_btn.clicked.connect(self._on_confirmed_action)
        btn_row.addWidget(self.confirm_bar_btn)
        confirm_layout.addLayout(btn_row)

        self.confirm_bar.confirm_btn = self.confirm_bar_btn
        self.confirm_btn = self.confirm_bar_btn  # default pointer in list view

        self.confirm_bar.hide()
        list_layout.addWidget(self.confirm_bar)

        # --- Status Line ---
        self.status_lbl = QLabel(self.list_view)
        self.status_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_SECONDARY}; font-size: {FONT_SIZE_SM}px;"
        )
        self.status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.status_lbl.setWordWrap(True)
        list_layout.addWidget(self.status_lbl)

        self.view_stack.addWidget(self.list_view)

        # View 1: Review view (Decisions 3, 4, 7)
        self.review_view = QWidget(self)
        rev_layout = QVBoxLayout(self.review_view)
        rev_layout.setContentsMargins(0, 0, 0, 0)
        rev_layout.setSpacing(10)

        # Header with Back button and path
        rev_header = QHBoxLayout()
        rev_header.setContentsMargins(0, 0, 0, 0)
        self.back_btn = QPushButton("‹ Back", self.review_view)
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.setStyleSheet(_ghost_btn_qss())
        self.back_btn.clicked.connect(self.show_list)
        rev_header.addWidget(self.back_btn)

        self.review_path_lbl = ElidingLabel("", self.review_view)
        self.review_path_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_STRONG}; font-size: {FONT_SIZE_LG}px; font-weight: {FONT_WEIGHT_STRONG};"
        )
        rev_header.addWidget(self.review_path_lbl, 1)
        rev_layout.addLayout(rev_header)

        # Checking status label
        self.review_status_lbl = QLabel("Checking…", self.review_view)
        self.review_status_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_MD}px;"
        )
        rev_layout.addWidget(self.review_status_lbl)

        # Container: Refused
        self.review_refused_container = QWidget(self.review_view)
        refused_layout = QVBoxLayout(self.review_refused_container)
        refused_layout.setContentsMargins(0, 4, 0, 4)
        self.refusal_lbl = QLabel(self.review_refused_container)
        self.refusal_lbl.setWordWrap(True)
        self.refusal_lbl.setStyleSheet(
            f"color: {COLOR_STATUS_ALERT_BASE}; font-size: {FONT_SIZE_MD}px; font-weight: {FONT_WEIGHT_MEDIUM};"
        )
        refused_layout.addWidget(self.refusal_lbl)
        self.review_refused_container.hide()
        rev_layout.addWidget(self.review_refused_container)

        # Container: Passed
        self.review_passed_container = QWidget(self.review_view)
        passed_layout = QVBoxLayout(self.review_passed_container)
        passed_layout.setContentsMargins(0, 0, 0, 0)
        passed_layout.setSpacing(10)

        # 1. Ignore lines (Decision 3)
        self.ignore_container = QFrame(self.review_passed_container)
        self.ignore_container.setObjectName("ignoreContainer")
        self.ignore_container.setStyleSheet(_card_qss("ignoreContainer"))
        ignore_layout = QVBoxLayout(self.ignore_container)
        ignore_layout.setContentsMargins(6, 6, 6, 6)
        ignore_layout.setSpacing(4)
        self.ignore_check = QCheckBox(self.ignore_container)
        self.ignore_check.setChecked(True)
        self.ignore_check.setStyleSheet(
            _checkbox_qss(_check_svg_path(), text_color=COLOR_TEXT_STRONG, font_weight=FONT_WEIGHT_MEDIUM)
        )
        ignore_layout.addWidget(self.ignore_check)
        self.ignore_note_lbl = QLabel(
            "Written to .git/info/exclude, so nothing in the repository changes. A worker's verify leaves these folders behind.",
            self.ignore_container,
        )
        self.ignore_note_lbl.setWordWrap(True)
        self.ignore_note_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XS}px;"
        )
        ignore_layout.addWidget(self.ignore_note_lbl)
        passed_layout.addWidget(self.ignore_container)

        # 2. Instructions (Decision 7)
        self.instructions_container = QFrame(self.review_passed_container)
        self.instructions_container.setObjectName("instructionsContainer")
        self.instructions_container.setStyleSheet(_card_qss("instructionsContainer"))
        inst_layout = QVBoxLayout(self.instructions_container)
        inst_layout.setContentsMargins(6, 6, 6, 6)
        inst_layout.setSpacing(4)
        self.instructions_header_lbl = QLabel("Copied into the prompts of the orchestrator and its workers.", self.instructions_container)
        self.instructions_header_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_SECONDARY}; font-size: {FONT_SIZE_SM}px; font-weight: {FONT_WEIGHT_STRONG};"
        )
        inst_layout.addWidget(self.instructions_header_lbl)

        self.no_instructions_lbl = QLabel("This repository has no AGENTS.md or CLAUDE.md.", self.instructions_container)
        self.no_instructions_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XS}px; font-style: italic;"
        )
        inst_layout.addWidget(self.no_instructions_lbl)

        self.instruction_rows_container = QWidget(self.instructions_container)
        self.instruction_rows_layout = QVBoxLayout(self.instruction_rows_container)
        self.instruction_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.instruction_rows_layout.setSpacing(3)
        inst_layout.addWidget(self.instruction_rows_container)
        self.instruction_row_widgets: list[QWidget] = []
        passed_layout.addWidget(self.instructions_container)

        # 3. Verify command (Decision 4)
        self.verify_container = QFrame(self.review_passed_container)
        self.verify_container.setObjectName("verifyContainer")
        self.verify_container.setStyleSheet(_card_qss("verifyContainer"))
        ver_layout = QVBoxLayout(self.verify_container)
        ver_layout.setContentsMargins(6, 6, 6, 6)
        ver_layout.setSpacing(4)

        ver_header = QLabel("Verify command:", self.verify_container)
        ver_header.setStyleSheet(
            f"color: {COLOR_TEXT_SECONDARY}; font-size: {FONT_SIZE_SM}px; font-weight: {FONT_WEIGHT_STRONG};"
        )
        ver_layout.addWidget(ver_header)

        self.verify_edit = QLineEdit(self.verify_container)
        self.verify_edit.setPlaceholderText("Blank means no tests.")
        self.verify_edit.setStyleSheet(
            _input_qss(
                "QLineEdit",
                bg=_with_alpha(COLOR_SURFACE_DEEP, 0.85),
                pad_v=SPACE_4,
                pad_h=SPACE_8,
                font_size=FONT_SIZE_SM,
                monospace=True,
            )
        )
        ver_layout.addWidget(self.verify_edit)

        self.verify_hint_lbl = QLabel("Blank means no tests.", self.verify_container)
        self.verify_hint_lbl.setStyleSheet(
            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_2XS}px;"
        )
        ver_layout.addWidget(self.verify_hint_lbl)
        passed_layout.addWidget(self.verify_container)

        self.review_passed_container.hide()
        rev_layout.addWidget(self.review_passed_container)

        # Review action buttons at the bottom
        rev_actions = QHBoxLayout()
        rev_actions.setContentsMargins(0, 4, 0, 0)
        rev_actions.addStretch()

        self.review_confirm_btn = QPushButton("Trust this folder", self.review_view)
        self.review_confirm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.review_confirm_btn.setStyleSheet(
            _accent_btn_qss(
                fill=COLOR_ACCENT_TINT_STRONG,
                hover_fill=COLOR_ACCENT_LINE,
                pressed_fill=COLOR_ACCENT_LINE_MID,
                text_color=COLOR_TEXT_STRONG,
                pad_v=SPACE_6,
                pad_h=SPACE_16,
                font_size=FONT_SIZE_SM,
                bold=True,
            )
        )
        self.review_confirm_btn.clicked.connect(self._on_review_confirm_clicked)
        rev_actions.addWidget(self.review_confirm_btn)
        rev_layout.addLayout(rev_actions)

        self.review_view.confirm_btn = self.review_confirm_btn
        rev_layout.addStretch()

        self.view_stack.addWidget(self.review_view)

        self.refresh()

    def _run_task(self, func: Callable[[], Any]) -> None:
        """Run task on daemon thread or runner."""
        if self.runner is not None:
            if callable(self.runner):
                self.runner(func)
            elif hasattr(self.runner, "submit"):
                self.runner.submit(func)
            else:
                threading.Thread(target=func, daemon=True).start()
        else:
            threading.Thread(target=func, daemon=True).start()

    def _run_action(self, what: str, context: Any, fn: Callable[[], Any]) -> None:
        """Run an action with busy state and signal return."""
        if self._action_in_flight:
            return
        self._set_busy(True)

        def worker() -> None:
            try:
                res = fn()
            except Exception as e:  # Returned in the result dict for the UI to display.
                res = {"refused": f"{type(e).__name__}: {e}"}
            self._action_done.emit(what, context, res)

        self._run_task(worker)

    def _set_busy(self, busy: bool) -> None:
        self._action_in_flight = busy
        if not hasattr(self, "browse_btn"):
            return
        self.browse_btn.setEnabled(not busy)
        self.trust_btn.setEnabled(not busy)
        self.confirm_bar_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(not busy)
        if hasattr(self, "review_confirm_btn"):
            self.review_confirm_btn.setEnabled(not busy and self.current_report is not None)

        snap = self.target_state.snapshot() if self.target_state else {}
        locked = snap.get("locked", False)

        for w in self.row_widgets:
            if hasattr(w, "switch_btn") and w.switch_btn is not None:
                w.switch_btn.setEnabled((not busy) and (not locked))
            if hasattr(w, "trust_btn") and w.trust_btn is not None:
                w.trust_btn.setEnabled(not busy)
            if hasattr(w, "review_btn") and w.review_btn is not None:
                w.review_btn.setEnabled(not busy)
            if hasattr(w, "revoke_btn") and w.revoke_btn is not None:
                w.revoke_btn.setEnabled(not busy)

    def refresh(self) -> None:
        """Refresh list view from TargetState snapshot."""
        if (
            self.target_state is None
            or not hasattr(self.target_state, "snapshot")
            or not hasattr(self, "target_path_lbl")
        ):
            return

        snapshot = self.target_state.snapshot()
        curr_path = snapshot.get("path")
        trusted = snapshot.get("trusted", False)
        locked = snapshot.get("locked", False)
        source = snapshot.get("source", "none")

        # Target card
        if curr_path:
            self.target_path_lbl.setText(curr_path)
            self.target_path_lbl.setToolTip(curr_path)
            self.target_source_lbl.setText(SOURCE_WORDS.get(source, source))
            self.target_source_lbl.show()
            if not self.orchestrator_enabled:
                self.target_state_lbl.setText("")
                self.target_state_lbl.hide()
                self.trust_btn.hide()
            elif trusted:
                self.target_state_lbl.setText("Trusted")
                self.trust_btn.hide()
            else:
                self.target_state_lbl.setText("Read-only: hand-offs are refused until you trust it")
                if snapshot.get("exists", False):
                    self.trust_btn.show()
                else:
                    self.trust_btn.hide()
            if self.orchestrator_enabled:
                self.target_state_lbl.show()
        else:
            self.target_path_lbl.setText("No target")
            self.target_path_lbl.setToolTip("")
            self.target_state_lbl.setText("")
            self.target_state_lbl.hide()
            self.target_source_lbl.setText(SOURCE_WORDS.get("none", "no target"))
            self.trust_btn.hide()

        if locked:
            self.locked_lbl.setText(
                "Set at launch, so it can't be switched here. Restart without --target-repo or SHADOW_CURSOR_TARGET_REPO to switch."
            )
            self.locked_lbl.show()
        else:
            self.locked_lbl.setText("")
            self.locked_lbl.hide()

        if not self.orchestrator_enabled:
            self.browse_btn.setVisible(not locked)
        else:
            self.browse_btn.show()

        # Render folder rows
        rows = folder_rows(snapshot)
        self._render_rows(rows, locked)

        if not self._action_in_flight:
            self._set_busy(False)

    def _render_rows(self, rows: list[FolderRow], locked: bool) -> None:
        # Clear existing row widgets
        for w in self.row_widgets:
            self.folder_rows_layout.removeWidget(w)
            w.deleteLater()
        self.row_widgets.clear()

        # Rebuild row widgets before stretch
        insert_idx = 0
        for row in rows:
            w = QWidget(self.folder_rows_container)
            w.setObjectName("folderRow")
            w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            w.setStyleSheet(
                f"QWidget#folderRow {{ background: {COLOR_FILL_HOVER}; border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_SUBTLE}; "
                f"border-radius: {RADIUS_SM}px; padding: {SPACE_2}px {SPACE_4}px; }}"
            )
            w.path = row.path
            w.row_data = row

            row_layout = QHBoxLayout(w)
            row_layout.setContentsMargins(6, 4, 6, 4)
            row_layout.setSpacing(8)

            path_text = row.path
            path_lbl = ElidingLabel(path_text, w)
            path_lbl.setToolTip(row.path)
            path_lbl.setStyleSheet(f"color: {COLOR_TEXT_PRIMARY}; font-size: {FONT_SIZE_SM}px;")
            w.path_lbl = path_lbl
            row_layout.addWidget(path_lbl, 1)

            state_text = "Trusted" if row.trusted else "Read-only"
            state_lbl = QLabel(state_text, w)
            state_color = COLOR_ACCENT_BASE if row.trusted else COLOR_TEXT_TERTIARY
            state_lbl.setStyleSheet(f"color: {state_color}; font-size: {FONT_SIZE_XS}px;")
            if not self.orchestrator_enabled:
                state_lbl.setText("")
                state_lbl.hide()
            w.state_lbl = state_lbl
            row_layout.addWidget(state_lbl)

            btn_style = _secondary_btn_qss(SPACE_2, SPACE_8, FONT_SIZE_XS)

            # Switch button (not on current folder)
            if not row.current:
                switch_btn = QPushButton("Switch", w)
                switch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                switch_btn.setStyleSheet(btn_style)
                switch_btn.setEnabled(not locked and not self._action_in_flight)
                switch_btn.clicked.connect(lambda _, p=row.path: self._on_switch_clicked(p))
                w.switch_btn = switch_btn
                row_layout.addWidget(switch_btn)
            else:
                w.switch_btn = None

            def _make_row_btn(label: str, slot: Callable[[], Any]) -> QPushButton:
                btn = QPushButton(label, w)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setStyleSheet(btn_style)
                btn.setEnabled(not self._action_in_flight)
                btn.clicked.connect(lambda _=False, fn=slot: fn())
                row_layout.addWidget(btn)
                return btn

            # Trust… / Review… / Revoke buttons (hidden while the orchestrator is off, #169)
            if not self.orchestrator_enabled:
                w.trust_btn = None
                w.review_btn = None
                w.revoke_btn = None
            else:
                if not row.trusted:
                    w.trust_btn = _make_row_btn("Trust…", lambda p=row.path: self.show_review(p))
                    w.review_btn = None
                else:
                    w.review_btn = _make_row_btn("Review…", lambda p=row.path: self.show_review(p))
                    w.trust_btn = None

                # Revoke button (only for trusted)
                if row.trusted:
                    w.revoke_btn = _make_row_btn("Revoke", lambda p=row.path: self._on_revoke_clicked(p))
                else:
                    w.revoke_btn = None

            self.folder_rows_layout.insertWidget(insert_idx, w)
            insert_idx += 1
            self.row_widgets.append(w)

    def show_list(self) -> None:
        """Switch view to folder list view."""
        self.confirm_btn = self.confirm_bar_btn
        self.view_stack.setCurrentIndex(0)

    def show_review(self, path: str) -> None:
        """Switch view to review view for given path and start check_for_trust."""
        if not self.orchestrator_enabled:
            return
        self.current_report = None
        self.confirm_btn = self.review_confirm_btn
        self.review_path_lbl.setText(path)
        self.review_path_lbl.setToolTip(path)
        self.review_status_lbl.setText("Checking…")
        self.review_status_lbl.show()
        self.review_refused_container.hide()
        self.review_passed_container.hide()
        self.review_confirm_btn.setEnabled(False)

        self.view_stack.setCurrentIndex(1)
        self._run_action("check_for_trust", path, lambda: check_for_trust(path))

    def _on_trust_current_clicked(self) -> None:
        if self.target_state is None:
            return
        snap = self.target_state.snapshot()
        curr = snap.get("path")
        if curr:
            self.show_review(curr)

    def _on_browse_clicked(self) -> None:
        chosen = self.browse_fn()
        if not chosen or not str(chosen).strip():
            return
        p = str(chosen).strip()
        snap = self.target_state.snapshot() if self.target_state else {}
        if snap.get("locked"):
            if self.orchestrator_enabled:
                self.show_review(p)
        else:
            self._on_switch_clicked(p)

    def _on_switch_clicked(self, path: str) -> None:
        self.confirm_bar.hide()
        self._run_action(
            "switch",
            {"path": path, "force": False},
            lambda: self.target_state.switch(path, force=False),
        )

    def _on_revoke_clicked(self, path: str) -> None:
        self.confirm_bar.hide()
        self._run_action(
            "revoke",
            {"path": path, "force": False},
            lambda: self.target_state.revoke(path, force=False),
        )

    def _on_cancel_confirm(self) -> None:
        self.confirm_bar.hide()
        self._pending_action = None

    def _on_confirmed_action(self) -> None:
        self.confirm_bar.hide()
        if not self._pending_action:
            return
        action_type, path = self._pending_action
        self._pending_action = None

        if action_type == "switch":
            self._run_action(
                "switch",
                {"path": path, "force": True},
                lambda: self.target_state.switch(path, force=True),
            )
        elif action_type == "revoke":
            self._run_action(
                "revoke",
                {"path": path, "force": True},
                lambda: self.target_state.revoke(path, force=True),
            )

    def _on_review_confirm_clicked(self) -> None:
        """When confirm_btn in review view is clicked, inserts ignore lines if checked and calls trust()."""
        if not hasattr(self, "current_report") or not self.current_report:
            return
        report = self.current_report
        should_ignore = (
            self.ignore_check.isChecked()
            if (report.gitignore_missing and not self.ignore_container.isHidden())
            else False
        )
        verify_text = self.verify_edit.text().strip()
        clean_verify = verify_text if verify_text else None

        def worker_action() -> Any:
            if should_ignore:
                err = add_ignore_lines(report.path, report.gitignore_missing)
                if err is not None:
                    return {"ignore_error": err}
            return self.target_state.trust(report.path, verify=clean_verify)

        self._run_action("trust", report.path, worker_action)

    def _on_action_done(self, what: str, context: Any, res: Any) -> None:
        self._set_busy(False)

        if what == "check_for_trust":
            self.review_status_lbl.hide()
            if isinstance(res, dict) and "refused" in res:
                self.current_report = None
                self.refusal_lbl.setText(res["refused"])
                self.review_refused_container.show()
                self.review_passed_container.hide()
                self.review_confirm_btn.setEnabled(False)
                return

            report = res
            if not getattr(report, "ok", False):
                self.current_report = None
                first_refusal = report.refusals[0] if report.refusals else "Trust checks failed"
                self.refusal_lbl.setText(first_refusal)
                self.review_refused_container.show()
                self.review_passed_container.hide()
                self.review_confirm_btn.setEnabled(False)
            else:
                self.current_report = report
                self.review_refused_container.hide()
                self.review_passed_container.show()
                self.review_confirm_btn.setEnabled(True)

                snap = (
                    self.target_state.snapshot()
                    if (self.target_state and hasattr(self.target_state, "snapshot"))
                    else {}
                )
                k = path_key(context)
                existing = next(
                    (e for e in snap.get("trusted_entries", []) if path_key(e.get("path")) == k),
                    None,
                )
                is_already_trusted = existing is not None
                if is_already_trusted:
                    self.review_confirm_btn.setText("Save")
                else:
                    self.review_confirm_btn.setText("Trust this folder")

                # Ignore lines (Decision 3)
                if report.gitignore_missing:
                    lines_text = " and ".join(report.gitignore_missing)
                    self.ignore_check.setText(f"Ignore {lines_text} in this repository")
                    self.ignore_check.setChecked(True)
                    self.ignore_container.show()
                else:
                    self.ignore_container.hide()

                # Instructions (Decision 7)
                for w in self.instruction_row_widgets:
                    self.instruction_rows_layout.removeWidget(w)
                    w.deleteLater()
                self.instruction_row_widgets.clear()

                if not report.instructions:
                    self.no_instructions_lbl.show()
                else:
                    self.no_instructions_lbl.hide()
                    for full_path in report.instructions:
                        name = os.path.basename(full_path)
                        row_w = QWidget(self.instruction_rows_container)
                        row_l = QHBoxLayout(row_w)
                        row_l.setContentsMargins(0, 2, 0, 2)
                        row_l.setSpacing(6)

                        name_lbl = QLabel(name, row_w)
                        name_lbl.setStyleSheet(
                            f"color: {COLOR_TEXT_STRONG}; font-weight: {FONT_WEIGHT_STRONG}; font-size: {FONT_SIZE_SM}px;"
                        )
                        row_l.addWidget(name_lbl)

                        path_lbl = ElidingLabel(full_path, row_w)
                        path_lbl.setToolTip(full_path)
                        path_lbl.setStyleSheet(
                            f"color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XS}px;"
                        )
                        row_l.addWidget(path_lbl, 1)

                        open_btn = QPushButton("Open", row_w)
                        open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                        open_btn.setStyleSheet(_secondary_btn_qss(SPACE_2, SPACE_8, FONT_SIZE_XS))

                        resolved = os.path.realpath(full_path)
                        if resolved.lower().endswith(".md"):
                            open_btn.setEnabled(True)
                            open_btn.setToolTip(f"Open {name}")
                            open_btn.clicked.connect(lambda _, p=resolved: self.open_file_fn(p))
                        else:
                            open_btn.setEnabled(False)
                            open_btn.setToolTip(f"Not a Markdown file: {resolved}")

                        row_w.open_btn = open_btn
                        row_w.path = full_path
                        row_l.addWidget(open_btn)

                        self.instruction_rows_layout.addWidget(row_w)
                        self.instruction_row_widgets.append(row_w)

                # Verify command (Decision 4)
                if existing is not None:
                    prefill = existing.get("verify") or ""
                elif report.suggested_verify is not None:
                    prefill = report.suggested_verify
                else:
                    prefill = ""
                self.verify_edit.setText(prefill)
            return

        if what == "trust":
            if isinstance(res, dict) and "ignore_error" in res:
                self.status_lbl.setText(str(res["ignore_error"]))
                self.show_list()
                self.refresh()
                return
            if isinstance(res, dict) and "refused" in res:
                self.status_lbl.setText(str(res["refused"]))
                self.show_list()
                self.refresh()
                return
            if isinstance(res, dict) and "trusted" in res:
                self.status_lbl.setText(f"{res['trusted']} is trusted.")
                self.show_list()
                self.refresh()
                return

        if not isinstance(res, dict):
            self.status_lbl.setText(str(res))
            self.refresh()
            return

        if "refused" in res:
            active_runs = res.get("active_runs")
            if active_runs and not context.get("force", False):
                runs_str = ", ".join(active_runs)
                self.confirm_msg_lbl.setText(f"This stops {runs_str} and everything they're doing.")
                if what == "switch":
                    self.confirm_bar_btn.setText("Stop and switch")
                else:
                    self.confirm_bar_btn.setText("Stop and revoke")
                self._pending_action = (what, context.get("path", ""))
                self.confirm_bar.show()
                return

            self.status_lbl.setText(str(res["refused"]))
            self.refresh()
            return

        if what == "switch" and "switched" in res:
            msg = f"Switched to {res['switched']}."
            if "stop_failed" in res and isinstance(res["stop_failed"], dict):
                for rid, reason in res["stop_failed"].items():
                    msg += f" {rid} wasn't stopped: {reason}"
            self.status_lbl.setText(msg)
            self.refresh()
        elif what == "revoke" and "revoked" in res:
            msg = f"Trust removed from {res['revoked']}."
            if "stop_failed" in res and isinstance(res["stop_failed"], dict):
                for rid, reason in res["stop_failed"].items():
                    msg += f" {rid} wasn't stopped: {reason}"
            self.status_lbl.setText(msg)
            self.refresh()
        elif "trusted" in res:
            self.status_lbl.setText(f"{res['trusted']} is trusted.")
            self.refresh()


class SettingsPage(QWidget):
    """A settings page dynamically built from SettingsEditor (Agents or Display, Decision 9)."""

    def __init__(
        self,
        page_title: str,
        editor: Optional[SettingsEditor] = None,
        parent: Optional[QWidget] = None,
        orchestrator_enabled: Optional[bool] = None,
    ) -> None:
        super().__init__(parent)
        self.page_title = page_title
        self.editor = editor
        self.orchestrator_enabled = (
            ORCHESTRATION_CONFIG.enabled if orchestrator_enabled is None else bool(orchestrator_enabled)
        )

        self.row_widgets: list[QWidget] = []
        self.rows_by_name: dict[str, QWidget] = {}
        self.section_headers: list[QLabel] = []
        self._live_values: dict[str, Any] = {}
        self._spin_timers: dict[str, QTimer] = {}
        self._updating = False

        self._init_ui()

    def eventFilter(self, obj: Any, event: Optional[QEvent]) -> bool:
        if event is not None and event.type() == QEvent.Type.Wheel:
            if hasattr(obj, "hasFocus") and not obj.hasFocus():
                event.ignore()
                return True
        return super().eventFilter(obj, event)

    def _init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(6)

        if self.editor is None or not hasattr(self.editor, 'rows'):
            self.unavailable_lbl = QLabel(f"{self.page_title} isn't available in this mode.", self)
            self.unavailable_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.unavailable_lbl.setFrameShape(QFrame.Shape.NoFrame)
            self.unavailable_lbl.setStyleSheet(
                f"background: transparent; border: none; color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XL}px;"
            )
            main_layout.addWidget(self.unavailable_lbl)
            return

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setStyleSheet(_SCROLL_AREA_QSS)

        content_widget = QWidget()
        content_widget.setStyleSheet("background: transparent;")
        content_layout = QVBoxLayout(content_widget)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(6)

        self._updating = True
        try:
            sections = self.editor.rows(self.page_title)
            for section_title, section_rows in sections:
                # While the orchestrator is off (#169), Agents hides Workers and every
                # Orchestrator row except the switch itself.
                if self.page_title == "Agents" and not self.orchestrator_enabled:
                    if section_title == "Workers":
                        continue
                    if section_title == "Orchestrator":
                        section_rows = [r for r in section_rows if r.name == "SHADOW_CURSOR_ORCHESTRATOR_ENABLED"]
                        if not section_rows:
                            continue
                header_lbl = QLabel(section_title, content_widget)
                header_lbl.setTextFormat(Qt.TextFormat.PlainText)
                header_lbl.setFrameShape(QFrame.Shape.NoFrame)
                header_lbl.setStyleSheet(
                    f"background: transparent; border: none; color: {COLOR_TEXT_SECONDARY}; "
                    f"font-size: {FONT_SIZE_MD}px; font-weight: {FONT_WEIGHT_STRONG}; margin-top: {SPACE_6}px;"
                )
                content_layout.addWidget(header_lbl)
                self.section_headers.append(header_lbl)

                for row in section_rows:
                    row_w = self._build_row_widget(content_widget, row)
                    content_layout.addWidget(row_w)
                    self.row_widgets.append(row_w)
                    self.rows_by_name[row.name] = row_w
                    self._live_values[row.name] = row.value
        finally:
            self._updating = False

        content_layout.addStretch()
        self.scroll_area.setWidget(content_widget)
        main_layout.addWidget(self.scroll_area, 1)

        self.status_lbl = QLabel("", self)
        self.status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setFrameShape(QFrame.Shape.NoFrame)
        self.status_lbl.setStyleSheet(
            f"background: transparent; border: none; color: {COLOR_TEXT_PRIMARY}; font-size: {FONT_SIZE_SM}px;"
        )
        main_layout.addWidget(self.status_lbl)

    def _build_row_widget(self, parent: QWidget, row: Row) -> QWidget:
        row_w = QWidget(parent)
        row_w.setting_name = row.name
        row_w.row_data = row
        row_w.setStyleSheet("background: transparent;")

        row_layout = QVBoxLayout(row_w)
        row_layout.setContentsMargins(0, 2, 0, 4)
        row_layout.setSpacing(2)

        top_layout = QHBoxLayout()
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(6)

        row_w.label_lbl = QLabel(row.label, row_w)
        row_w.label_lbl.setTextFormat(Qt.TextFormat.PlainText)
        row_w.label_lbl.setWordWrap(True)
        row_w.label_lbl.setFrameShape(QFrame.Shape.NoFrame)
        row_w.label_lbl.setStyleSheet(
            f"background: transparent; border: none; color: {COLOR_TEXT_STRONG}; font-size: {FONT_SIZE_SM}px;"
        )
        top_layout.addWidget(row_w.label_lbl, 1)

        if row.kind == "text":
            edit = QLineEdit(row_w)
            edit.setText(str(row.value))
            edit.setFixedWidth(130)
            edit.setStyleSheet(_input_qss("QLineEdit"))
            edit.editingFinished.connect(lambda n=row.name, e=edit: self._on_text_edited(n, e))
            edit.returnPressed.connect(lambda n=row.name, e=edit: self._on_text_edited(n, e))
            row_w.editor_widget = edit

        elif row.kind == "choice":
            combo = QComboBox(row_w)
            combo.setFixedWidth(130)
            combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            combo.installEventFilter(self)
            combo.setStyleSheet(_input_qss("QComboBox", with_hover_bg=True))
            combo.addItems(row.choices)
            combo.setCurrentText(str(row.value))
            combo.currentTextChanged.connect(lambda text, n=row.name: self._on_combo_changed(n, text))
            row_w.editor_widget = combo

        elif row.kind == "flag":
            check = QCheckBox(row_w)
            check.setFixedWidth(24)
            check.setChecked(bool(row.value))
            check.setStyleSheet(_checkbox_qss(_check_svg_path()))
            check.toggled.connect(lambda checked, n=row.name: self._on_check_toggled(n, checked))
            row_w.editor_widget = check

        elif row.kind in ("seconds", "fraction"):
            spin = QDoubleSpinBox(row_w)
            spin.setFixedWidth(85)
            spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            spin.installEventFilter(self)
            low = float(row.low) if row.low is not None else 0.0
            high = float(row.high) if row.high is not None else 100000.0
            spin.setRange(low, high)
            if row.kind == "seconds":
                spin.setDecimals(1)
                spin.setSuffix(" s")
            else:
                spin.setDecimals(2)
                spin.setSingleStep(0.05)
            spin.setValue(float(row.value))
            spin.setStyleSheet(_input_qss("QDoubleSpinBox", with_hover_bg=True))
            timer = QTimer(row_w)
            timer.setSingleShot(True)
            timer.setInterval(500)
            timer.timeout.connect(lambda n=row.name, s=spin: self._on_spin_timer_timeout(n, s))
            row_w.spin_timer = timer
            self._spin_timers[row.name] = timer

            spin.valueChanged.connect(lambda val, n=row.name, t=timer: self._on_spin_value_changed(n, val, t))
            spin.editingFinished.connect(lambda n=row.name, s=spin, t=timer: self._on_spin_edited(n, s, t))
            row_w.editor_widget = spin
        else:
            row_w.editor_widget = QLabel(str(row.value), row_w)

        if row.locked:
            row_w.editor_widget.setEnabled(False)
            row_w.editor_widget.setToolTip("Set at launch by a flag or the environment, so it can't be changed here.")
        else:
            row_w.editor_widget.setEnabled(True)
            row_w.editor_widget.setToolTip("")

        top_layout.addWidget(row_w.editor_widget)

        clear_btn = QPushButton("Clear", row_w)
        clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.setFixedWidth(46)
        clear_btn.setFixedHeight(22)
        clear_btn.setStyleSheet(_secondary_btn_qss(SPACE_2, SPACE_6, FONT_SIZE_XS))
        clear_btn.setVisible(row.source == "settings.json" and not row.locked)
        clear_btn.clicked.connect(lambda _, n=row.name: self._on_clear(n))
        row_w.clear_btn = clear_btn
        top_layout.addWidget(clear_btn)

        row_layout.addLayout(top_layout)

        row_w.meta_lbl = QLabel(self._meta_text(row.applies, row.source), row_w)
        row_w.meta_lbl.setTextFormat(Qt.TextFormat.PlainText)
        row_w.meta_lbl.setFrameShape(QFrame.Shape.NoFrame)
        row_w.meta_lbl.setStyleSheet(
            f"background: transparent; border: none; color: {COLOR_TEXT_TERTIARY}; font-size: {FONT_SIZE_XS}px;"
        )
        row_layout.addWidget(row_w.meta_lbl)

        return row_w

    @staticmethod
    def _meta_text(applies: str, source: str) -> str:
        if applies == "now":
            app_str = "Applies now"
        elif applies == "next_session":
            app_str = "Applies at the agent's next session"
        elif applies == "restart":
            app_str = "Applies after a restart"
        else:
            app_str = f"Applies {applies}"

        if source == "settings.json":
            src_str = " · from settings.json"
        elif source == "launch":
            src_str = " · set at launch"
        elif source == "default":
            src_str = " · default"
        else:
            src_str = f" · {source}"

        return f"{app_str}{src_str}"

    def _on_text_edited(self, name: str, edit: QLineEdit) -> None:
        if self._updating:
            return
        text = edit.text()
        if text == self._live_values.get(name):
            return
        self._on_change(name, text)

    def _on_combo_changed(self, name: str, text: str) -> None:
        if self._updating:
            return
        if text == self._live_values.get(name):
            return
        self._on_change(name, text)

    def _on_check_toggled(self, name: str, checked: bool) -> None:
        if self._updating:
            return
        if checked == self._live_values.get(name):
            return
        self._on_change(name, checked)

    def _on_spin_value_changed(self, name: str, val: float, timer: QTimer) -> None:
        if self._updating:
            return
        live = self._live_values.get(name)
        if live is not None and abs(val - float(live)) <= 1e-9:
            timer.stop()
            return
        timer.start(500)

    def _on_spin_timer_timeout(self, name: str, spin: QDoubleSpinBox) -> None:
        self._on_spin_edited(name, spin)

    def _on_spin_edited(
        self, name: str, spin: QDoubleSpinBox, timer: Optional[QTimer] = None
    ) -> None:
        t = timer or self._spin_timers.get(name)
        if t is not None:
            t.stop()
        if self._updating:
            return
        val = spin.value()
        live = self._live_values.get(name)
        if live is not None and abs(val - float(live)) <= 1e-9:
            return
        self._on_change(name, val)

    def _on_change(self, name: str, new_val: Any) -> None:
        if self.editor is None:
            return
        change = self.editor.set(name, new_val)
        self.status_lbl.setText(change.message)
        self.refresh()

    def _on_clear(self, name: str) -> None:
        if self.editor is None:
            return
        change = self.editor.clear(name)
        self.status_lbl.setText(change.message)
        self.refresh()

    def refresh(self) -> None:
        if self.editor is None or not hasattr(self.editor, "rows"):
            return
        for timer in self._spin_timers.values():
            timer.stop()
        sections = self.editor.rows(self.page_title)
        self._updating = True
        try:
            for section_title, section_rows in sections:
                for row in section_rows:
                    self._live_values[row.name] = row.value
                    row_w = self.rows_by_name.get(row.name)
                    if row_w is None:
                        continue
                    row_w.row_data = row
                    if row.kind == "text":
                        row_w.editor_widget.setText(str(row.value))
                    elif row.kind == "choice":
                        row_w.editor_widget.setCurrentText(str(row.value))
                    elif row.kind == "flag":
                        row_w.editor_widget.setChecked(bool(row.value))
                    elif row.kind in ("seconds", "fraction"):
                        row_w.editor_widget.setValue(float(row.value))

                    if row.locked:
                        row_w.editor_widget.setEnabled(False)
                        row_w.editor_widget.setToolTip(
                            "Set at launch by a flag or the environment, so it can't be changed here."
                        )
                    else:
                        row_w.editor_widget.setEnabled(True)
                        row_w.editor_widget.setToolTip("")

                    row_w.clear_btn.setVisible(row.source == "settings.json" and not row.locked)
                    row_w.meta_lbl.setText(self._meta_text(row.applies, row.source))
        finally:
            self._updating = False


class SettingsWidget(BaseDashboardWidget):
    """The Settings dashboard widget containing tabbed configuration pages."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        target_state: Optional[Any] = None,
        runner: Optional[Any] = None,
        open_file: Optional[Callable[[str], Any]] = None,
        browse: Optional[Callable[[], str]] = None,
        settings_editor: Optional[SettingsEditor] = None,
        orchestrator_enabled: Optional[bool] = None,
    ) -> None:
        super().__init__(parent, widget_id="settings", display_name="Settings")
        self.set_title("Settings", "⚙")
        self.target_state = target_state
        self.runner = runner
        self.open_file_fn = open_file
        self.browse_fn = browse
        self.settings_editor = settings_editor
        self.orchestrator_enabled = (
            ORCHESTRATION_CONFIG.enabled if orchestrator_enabled is None else bool(orchestrator_enabled)
        )

        self._init_pages()

    def _init_pages(self) -> None:
        # Page navigation bar
        self.page_bar = QWidget(self)
        page_bar_layout = QHBoxLayout(self.page_bar)
        page_bar_layout.setContentsMargins(0, 0, 0, 0)
        page_bar_layout.setSpacing(4)

        self.page_buttons: list[QPushButton] = []
        self.page_stack = QStackedWidget(self)

        pages = [
            (
                "Target && trust",
                lambda: TargetTrustPage(
                    parent=self,
                    target_state=self.target_state,
                    runner=self.runner,
                    open_file=self.open_file_fn,
                    browse=self.browse_fn,
                    orchestrator_enabled=self.orchestrator_enabled,
                ),
            ),
            (
                "Agents",
                lambda: SettingsPage(
                    page_title="Agents",
                    editor=self.settings_editor,
                    parent=self,
                    orchestrator_enabled=self.orchestrator_enabled,
                ),
            ),
            (
                "Display",
                lambda: SettingsPage(
                    page_title="Display",
                    editor=self.settings_editor,
                    parent=self,
                ),
            ),
        ]

        def _switch_page(idx: int) -> None:
            self.page_stack.setCurrentIndex(idx)
            current = self.page_stack.currentWidget()
            if current is not None and hasattr(current, "refresh"):
                current.refresh()

        for idx, (label, factory) in enumerate(pages):
            btn = QPushButton(label, self.page_bar)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                _accent_btn_qss(
                    fill=COLOR_ACCENT_TINT,
                    hover_fill=COLOR_ACCENT_TINT_STRONG,
                    pressed_fill=COLOR_ACCENT_LINE,
                    text_color=COLOR_TEXT_STRONG,
                    pad_v=SPACE_4,
                    pad_h=SPACE_10,
                    font_size=FONT_SIZE_SM,
                    bold=True,
                )
            )
            btn.clicked.connect(lambda _, i=idx: _switch_page(i))
            page_bar_layout.addWidget(btn)
            self.page_buttons.append(btn)

            page_widget = factory()
            self.page_stack.addWidget(page_widget)
            if idx == 0:
                self.target_trust_page = page_widget
            elif idx == 1:
                self.agents_page = page_widget
            elif idx == 2:
                self.display_page = page_widget

        page_bar_layout.addStretch()
        self.content_layout.addWidget(self.page_bar)
        self.content_layout.addWidget(self.page_stack, 1)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.target_trust_page.refresh()
        if hasattr(self, "agents_page"):
            self.agents_page.refresh()
        if hasattr(self, "display_page"):
            self.display_page.refresh()
