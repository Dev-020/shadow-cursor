"""
Task Workflow Dashboard Widget (Phase 2, #045).
Implements TaskWorkflowWidget with StepTree, StepRow, StepNode, StepRail,
StatusTicker, and StepActionBar following the Nocturne design specifications.
"""

from enum import Enum
from typing import Optional, List, Dict, Any
from PyQt6.QtCore import Qt, QPointF, QRectF, QTimer, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QFont
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QFrame,
    QStackedWidget,
)

from src.config import NOCTURNE_PALETTE, ORCHESTRATION_CONFIG
from src.base_widget import BaseDashboardWidget
from src.inspector_views import SwarmView, WorkLogView, VisionView
from src.orchestration.models import TaskRecord, TaskStatus


class StepNodeState(Enum):
    DONE = "done"
    ACTIVE = "active"
    QUEUED = "queued"
    APPROVAL = "approval"
    SKIPPED = "skipped"


# Maps ledger task status onto the five visuals StepNode already knows how to paint (#038
# Phase 2; #038 O1 step 2 ripples this onto the plan §2 TaskStatus enum). The UI is not being
# redesigned, so CLOSING and FAILED reuse the closest existing state rather than getting a new
# one: CLOSING (still IN_PROGRESS from the operator's point of view -- its worker is wrapping up)
# reads as ACTIVE; FAILED reuses the coral "needs attention" APPROVAL styling. The task's own
# status and outcome are still shown verbatim in the row's meta text, so nothing is lost, just
# redrawn with an existing brush.
_TASK_STATUS_TO_STEP_STATE = {
    TaskStatus.PENDING: StepNodeState.QUEUED,
    TaskStatus.IN_PROGRESS: StepNodeState.ACTIVE,
    TaskStatus.CLOSING: StepNodeState.ACTIVE,
    TaskStatus.COMPLETE: StepNodeState.DONE,
    TaskStatus.FAILED: StepNodeState.APPROVAL,
    TaskStatus.CANCELLED: StepNodeState.SKIPPED,
}


def _task_meta_text(task: TaskRecord) -> str:
    bits = [task.id]
    if task.worker_id:
        bits.append(task.worker_id)
    bits.append(task.status.value)
    if task.outcome:
        bits.append(task.outcome)
    return " · ".join(bits)


class StepNode(QWidget):
    """
    20px vector circular indicator showing the execution state of a step:
    - DONE: Crisp green checkmark (#7fc39a)
    - ACTIVE: Rotating lavender spinner arc (#9184d9)
    - QUEUED: Muted hollow ring (rgba(233, 233, 237, 0.22))
    - APPROVAL: Coral alert badge (#dc7f74) with exclamation mark
    - SKIPPED: Muted double-chevron skip indicator (rgba(233, 233, 237, 0.45))
    """

    def __init__(self, state: StepNodeState = StepNodeState.QUEUED, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(22, 22)
        self.state = state
        self._spinner_angle = 0

        # Spin timer for ACTIVE state
        self._timer = QTimer(self)
        self._timer.setInterval(33)  # ~30 FPS
        self._timer.timeout.connect(self._on_spin)
        if self.state == StepNodeState.ACTIVE:
            self._timer.start()

    def set_state(self, state: StepNodeState):
        if self.state != state:
            self.state = state
            if self.state == StepNodeState.ACTIVE:
                self._timer.start()
            else:
                self._timer.stop()
            self.update()

    def _on_spin(self):
        self._spinner_angle = (self._spinner_angle + 12) % 360
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        r = 9.0

        if self.state == StepNodeState.DONE:
            # Green outline circle
            pen = QPen(QColor(127, 195, 154), 1.5)
            painter.setPen(pen)
            painter.setBrush(QBrush(QColor(127, 195, 154, 25)))
            painter.drawEllipse(QPointF(cx, cy), r, r)

            # Checkmark path
            check_pen = QPen(QColor(127, 195, 154), 1.8)
            check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            check_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(check_pen)
            painter.drawLine(QPointF(cx - 4.2, cy - 0.2), QPointF(cx - 1.2, cy + 3.0))
            painter.drawLine(QPointF(cx - 1.2, cy + 3.0), QPointF(cx + 4.5, cy - 3.2))

        elif self.state == StepNodeState.ACTIVE:
            # Subtle background track
            track_pen = QPen(QColor(145, 132, 217, 50), 2.2)
            painter.setPen(track_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), r, r)

            # Rotating lavender arc
            arc_pen = QPen(QColor(145, 132, 217), 2.2)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(arc_pen)
            rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)
            # drawArc uses 1/16ths of a degree
            painter.drawArc(rect, int(self._spinner_angle * 16), int(100 * 16))

        elif self.state == StepNodeState.APPROVAL:
            # Coral alert circle
            pen = QPen(QColor(220, 127, 116), 1.6)
            painter.setPen(pen)
            painter.setBrush(QBrush(QColor(220, 127, 116, 35)))
            painter.drawEllipse(QPointF(cx, cy), r, r)

            # Exclamation point
            alert_pen = QPen(QColor(220, 127, 116), 1.8)
            alert_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(alert_pen)
            painter.drawLine(QPointF(cx, cy - 4), QPointF(cx, cy + 0.5))
            painter.drawPoint(QPointF(cx, cy + 3.5))

        elif self.state == StepNodeState.SKIPPED:
            # Muted circle with fast-forward double-chevron
            pen = QPen(QColor(233, 233, 237, 45), 1.4)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), r, r)

            skip_pen = QPen(QColor(233, 233, 237, 110), 1.5)
            skip_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            skip_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(skip_pen)
            # double chevron »
            painter.drawLine(QPointF(cx - 3.5, cy - 3), QPointF(cx - 1.0, cy))
            painter.drawLine(QPointF(cx - 1.0, cy), QPointF(cx - 3.5, cy + 3))
            painter.drawLine(QPointF(cx + 0.5, cy - 3), QPointF(cx + 3.0, cy))
            painter.drawLine(QPointF(cx + 3.0, cy), QPointF(cx + 0.5, cy + 3))

        else:  # QUEUED
            # Hollow muted ring
            pen = QPen(QColor(233, 233, 237, 56), 1.4)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), r, r)


class StepRow(QWidget):
    """
    Individual step row in the timeline with StepNode, vertical StepRail connector line,
    StepTitle (strikes through when DONE), optional description, and metadata tags.
    """

    def __init__(
        self,
        title: str,
        meta_text: str = "",
        state: StepNodeState = StepNodeState.QUEUED,
        description: str = "",
        is_last: bool = False,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.state = state
        self.is_last = is_last
        self.title_text = title

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(12)

        # Left column: Node and vertical connector rail
        self.node_col = QWidget(self)
        self.node_col.setFixedWidth(24)
        node_col_layout = QVBoxLayout(self.node_col)
        node_col_layout.setContentsMargins(0, 0, 0, 0)
        node_col_layout.setSpacing(0)
        node_col_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        self.node = StepNode(state, self.node_col)
        node_col_layout.addWidget(self.node)
        layout.addWidget(self.node_col, 0, Qt.AlignmentFlag.AlignTop)

        # Right column: Title, description, and metadata
        self.content_col = QWidget(self)
        content_layout = QVBoxLayout(self.content_col)
        content_layout.setContentsMargins(0, 1, 0, 0)
        content_layout.setSpacing(4)

        # O7 review (decision 11a's rule): a task's title, description and meta are agent text;
        # never let Qt guess HTML from them.
        self.title_label = QLabel(title, self.content_col)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        content_layout.addWidget(self.title_label)

        self.desc_label = QLabel(description, self.content_col)
        self.desc_label.setTextFormat(Qt.TextFormat.PlainText)
        self.desc_label.setWordWrap(True)
        self.desc_label.setStyleSheet("color: rgba(233, 233, 237, 0.58); font-size: 8.5pt; line-height: 1.4;")
        if not description:
            self.desc_label.hide()
        content_layout.addWidget(self.desc_label)

        # Metadata row
        self.meta_container = QWidget(self.content_col)
        meta_layout = QHBoxLayout(self.meta_container)
        meta_layout.setContentsMargins(0, 2, 0, 0)
        meta_layout.setSpacing(8)

        self.meta_label = QLabel(meta_text, self.meta_container)
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        self.meta_label.setStyleSheet("color: rgba(233, 233, 237, 0.42); font-size: 8pt; font-family: 'Segoe UI';")
        meta_layout.addWidget(self.meta_label)
        meta_layout.addStretch()

        content_layout.addWidget(self.meta_container)
        layout.addWidget(self.content_col, 1)

        self._update_appearance()

    @property
    def title(self) -> str:
        return self.title_label.text()

    def set_state(self, state: StepNodeState):
        self.state = state
        self.node.set_state(state)
        self._update_appearance()

    def _update_appearance(self):
        font = QFont("Segoe UI", 10)
        font.setWeight(QFont.Weight.Medium)

        if self.state == StepNodeState.DONE:
            font.setStrikeOut(True)
            self.title_label.setFont(font)
            self.title_label.setStyleSheet("color: rgba(233, 233, 237, 0.48);")
            self.setStyleSheet("background: transparent;")
        elif self.state == StepNodeState.ACTIVE:
            font.setStrikeOut(False)
            self.title_label.setFont(font)
            self.title_label.setStyleSheet("color: #f3f5fe; font-weight: 600;")
            self.setStyleSheet("background: rgba(145, 132, 217, 0.08); border-radius: 8px;")
        elif self.state == StepNodeState.APPROVAL:
            font.setStrikeOut(False)
            self.title_label.setFont(font)
            self.title_label.setStyleSheet("color: #dc7f74; font-weight: 600;")
            self.setStyleSheet("background: rgba(220, 127, 116, 0.08); border-radius: 8px;")
        elif self.state == StepNodeState.SKIPPED:
            font.setStrikeOut(True)
            font.setItalic(True)
            self.title_label.setFont(font)
            self.title_label.setStyleSheet("color: rgba(233, 233, 237, 0.38);")
            self.setStyleSheet("background: transparent;")
        else:  # QUEUED
            font.setStrikeOut(False)
            self.title_label.setFont(font)
            self.title_label.setStyleSheet("color: rgba(233, 233, 237, 0.72);")
            self.setStyleSheet("background: transparent;")

    def paintEvent(self, event):
        super().paintEvent(event)
        # Draw 1px vertical StepRail connector if not the last step
        if not self.is_last:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            rail_pen = QPen(QColor(233, 233, 237, 32), 1.0)
            painter.setPen(rail_pen)

            node_center_x = self.node_col.x() + self.node_col.width() / 2.0
            start_y = self.node_col.y() + self.node.height() + 4
            end_y = self.height()
            painter.drawLine(int(node_center_x), int(start_y), int(node_center_x), int(end_y))


class StepTree(QWidget):
    """
    Vertical timeline container managing the sequential step rows.
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.rows: List[StepRow] = []
        self.active_index = 0

        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(0, 4, 0, 4)
        self.layout.setSpacing(2)
        self.layout.addStretch()

    def set_steps(self, steps_data: List[Dict[str, Any]]):
        """Clears and replaces current step list."""
        # Clear existing rows
        for row in self.rows:
            self.layout.removeWidget(row)
            row.deleteLater()
        self.rows.clear()

        n = len(steps_data)
        for i, data in enumerate(steps_data):
            is_last = (i == n - 1)
            row = StepRow(
                title=data.get("title", ""),
                meta_text=data.get("meta", ""),
                state=data.get("state", StepNodeState.QUEUED),
                description=data.get("description", ""),
                is_last=is_last,
                parent=self,
            )
            self.rows.append(row)
            # Insert before the trailing stretch
            self.layout.insertWidget(i, row)
            if row.state == StepNodeState.ACTIVE:
                self.active_index = i

    def advance_step(self) -> bool:
        """Marks current active step done and advances to the next queued step."""
        if 0 <= self.active_index < len(self.rows):
            self.rows[self.active_index].set_state(StepNodeState.DONE)
            next_idx = self.active_index + 1
            if next_idx < len(self.rows):
                self.active_index = next_idx
                self.rows[self.active_index].set_state(StepNodeState.ACTIVE)
                return True
        return False

    def skip_step(self) -> bool:
        """Marks current active step as SKIPPED and advances to the next queued step."""
        if 0 <= self.active_index < len(self.rows):
            self.rows[self.active_index].set_state(StepNodeState.SKIPPED)
            next_idx = self.active_index + 1
            if next_idx < len(self.rows):
                self.active_index = next_idx
                self.rows[self.active_index].set_state(StepNodeState.ACTIVE)
                return True
        return False

    def add_step(self, title: str, meta: str = "queued", description: str = ""):
        """Appends a new queued step to the end of the timeline."""
        # Mark previous last row as not last to connect rail
        if self.rows:
            self.rows[-1].is_last = False
            self.rows[-1].update()

        idx = len(self.rows)
        row = StepRow(
            title=title,
            meta_text=meta,
            state=StepNodeState.QUEUED,
            description=description,
            is_last=True,
            parent=self,
        )
        self.rows.append(row)
        self.layout.insertWidget(idx, row)


class StepActionBar(QWidget):
    """
    Bottom button bar for interacting with the active task timeline.
    Provides 'Tick step', 'Skip', and '+ Add step'.
    """

    tick_requested = pyqtSignal()
    skip_requested = pyqtSignal()
    add_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 6)
        layout.setSpacing(8)

        btn_style = (
            "QPushButton { background: rgba(233, 233, 237, 0.08); border: 1px solid rgba(233, 233, 237, 0.16); "
            "color: #e9e9ed; border-radius: 6px; padding: 5px 12px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 500; } "
            "QPushButton:hover { background: rgba(145, 132, 217, 0.22); border-color: rgba(145, 132, 217, 0.5); color: #ffffff; } "
            "QPushButton:pressed { background: rgba(145, 132, 217, 0.35); }"
        )

        self.tick_btn = QPushButton("Tick step", self)
        self.tick_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tick_btn.setStyleSheet(btn_style)
        self.tick_btn.clicked.connect(self.tick_requested.emit)
        layout.addWidget(self.tick_btn)

        self.skip_btn = QPushButton("Skip", self)
        self.skip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_btn.setStyleSheet(btn_style)
        self.skip_btn.clicked.connect(self.skip_requested.emit)
        layout.addWidget(self.skip_btn)

        layout.addStretch()

        self.add_btn = QPushButton("+ Add step", self)
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.setStyleSheet(btn_style)
        self.add_btn.clicked.connect(self.add_requested.emit)
        layout.addWidget(self.add_btn)


class StatusTicker(QWidget):
    """
    Single-line live summary under the header reporting background activity
    (e.g., '2 workers running · log: reading changelog · capture 0.4s ago').
    """

    def __init__(self, text: str = "2 workers running · log: reading changelog · capture 0.4s ago", parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 0, 14, 8)
        layout.setSpacing(12)

        self.dot = QWidget(self)
        self.dot.setFixedSize(6, 6)
        self.dot.setStyleSheet("background: #9184d9; border-radius: 3px;")
        layout.addWidget(self.dot)

        self.label = QLabel(text, self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setStyleSheet("color: rgba(233, 233, 237, 0.46); font-size: 8pt; font-family: 'Segoe UI';")
        layout.addWidget(self.label)
        layout.addStretch()

        # Hairline separator underneath
        self.separator = QFrame(self)
        self.separator.setFrameShape(QFrame.Shape.HLine)
        self.separator.setStyleSheet("color: rgba(233, 233, 237, 0.12);")

    def set_text(self, text: str):
        self.label.setText(text)


class EmptyStepView(QWidget):
    """
    Idle placeholder view for Inspector steps when no task is active (Turn 1h).
    Displays skeleton outlines, an explanatory notice, and an 'Add a step' button.
    """

    add_step_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(34, 40, 34, 30)
        layout.setSpacing(20)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Skeleton row container
        skeleton_box = QWidget(self)
        skel_layout = QVBoxLayout(skeleton_box)
        skel_layout.setContentsMargins(0, 0, 0, 0)
        skel_layout.setSpacing(14)

        for width_ratio in (0.68, 0.50, 0.38):
            row = QHBoxLayout()
            row.setSpacing(14)
            # Hollow ring node skeleton
            node = QWidget(skeleton_box)
            node.setFixedSize(20, 20)
            node.setStyleSheet(
                "border: 1.5px solid rgba(233, 233, 237, 0.16); border-radius: 10px; background: transparent;"
            )
            row.addWidget(node)

            # Bar skeleton
            bar = QWidget(skeleton_box)
            bar.setFixedHeight(9)
            bar.setFixedWidth(int(260 * width_ratio))
            bar.setStyleSheet("background: rgba(233, 233, 237, 0.08); border-radius: 4px;")
            row.addWidget(bar)
            row.addStretch()
            skel_layout.addLayout(row)

        layout.addWidget(skeleton_box)

        # Explanatory notice
        notice = QLabel(
            "No plan yet. Ask something multi-step in the prompt bar — Alt+F2 — "
            "or start a run. You can also write the first step yourself.",
            self,
        )
        notice.setWordWrap(True)
        notice.setStyleSheet("color: rgba(233, 233, 237, 0.55); font-size: 9.5pt; font-family: 'Segoe UI'; line-height: 1.6;")
        layout.addWidget(notice)

        # '+ Add a step' button
        self.add_btn = QPushButton("+ Add a step", self)
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.setStyleSheet(
            "QPushButton { background: #9184d9; border: none; border-radius: 6px; color: #151626; "
            "padding: 6px 16px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 600; } "
            "QPushButton:hover { background: #d2cefd; } "
            "QPushButton:pressed { background: #7b6cc4; }"
        )
        self.add_btn.clicked.connect(self.add_step_requested.emit)
        layout.addWidget(self.add_btn, 0, Qt.AlignmentFlag.AlignLeft)

        layout.addStretch()


class InspectorWidget(BaseDashboardWidget):
    """
    Complete modular panel for Mission Inspection & Supervision (Turn 6a/6b).
    Integrates multi-view stack (Steps, Swarm, Work log, Vision),
    StatusTicker, and StepActionBar.
    """

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        demo: bool = False,
        conversation_store: Optional[Any] = None,
        runs_root: Optional[Any] = None,
        orchestrator_enabled: Optional[bool] = None,
    ):
        super().__init__(parent, widget_id="inspector", display_name="Inspector")
        self.demo = demo
        self.orchestrator_enabled = (
            ORCHESTRATION_CONFIG.enabled if orchestrator_enabled is None else bool(orchestrator_enabled)
        )
        self._work_log_only = (not demo) and (not self.orchestrator_enabled)
        self._tasks: Dict[str, TaskRecord] = {}
        self.set_title("Inspector", "✦", "" if self._work_log_only else "0/0")
        self.resize(540, 640)

        # Tab buttons registry
        self.tab_buttons: Dict[int, QPushButton] = {}

        # Tab strip items in header action group
        self._setup_tabs()

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Sub-header StatusTicker
        self.status_ticker = StatusTicker(parent=container)
        layout.addWidget(self.status_ticker)

        # Multi-view stack
        self.stack = QStackedWidget(container)

        # --- Page 0: Steps Timeline ---
        self.steps_page = QWidget(self.stack)
        steps_layout = QVBoxLayout(self.steps_page)
        steps_layout.setContentsMargins(0, 0, 0, 0)
        steps_layout.setSpacing(0)

        self.scroll_area = QScrollArea(self.steps_page)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setStyleSheet(
            "QScrollArea { background: transparent; border: none; } "
            "QScrollBar:vertical { width: 6px; background: transparent; margin: 2px; } "
            "QScrollBar::handle:vertical { background: rgba(233, 233, 237, 0.2); border-radius: 3px; min-height: 20px; } "
            "QScrollBar::handle:vertical:hover { background: rgba(145, 132, 217, 0.5); } "
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; } "
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
        )

        self.step_tree = StepTree(self.scroll_area)
        self.scroll_area.setWidget(self.step_tree)
        steps_layout.addWidget(self.scroll_area, 1)

        # Footer StepActionBar
        self.action_bar = StepActionBar(self.steps_page)
        self.action_bar.tick_requested.connect(self._on_tick)
        self.action_bar.skip_requested.connect(self._on_skip)
        self.action_bar.add_requested.connect(self._on_add)
        steps_layout.addWidget(self.action_bar)

        self.stack.addWidget(self.steps_page)

        # --- Page 1: Swarm View ---
        self.swarm_view = SwarmView(self.stack, demo=demo)
        self.swarm_view.worker_terminated.connect(self._on_worker_terminated)
        self.stack.addWidget(self.swarm_view)

        # --- Page 2: Work Log View ---
        self.work_log_view = WorkLogView(
            self.stack,
            demo=demo,
            conversation_store=None if demo else conversation_store,
            runs_root=runs_root,
        )
        self.stack.addWidget(self.work_log_view)

        # --- Page 3: Vision View ---
        self.vision_view = VisionView(self.stack)
        self.stack.addWidget(self.vision_view)

        # --- Page 4: Empty Step View (Turn 1h) ---
        self.empty_step_view = EmptyStepView(self.stack)
        self.empty_step_view.add_step_requested.connect(self._on_empty_add_step)
        self.stack.addWidget(self.empty_step_view)

        layout.addWidget(self.stack, 1)
        self.set_content(container)

        # Set default active tab: Work log only when the orchestrator is off (#169), else Steps
        if self._work_log_only:
            for idx, btn in self.tab_buttons.items():
                btn.setVisible(idx == 2)
            self.status_ticker.set_text("")
            self.status_ticker.hide()
            self.set_active_tab(2)
        else:
            self.set_active_tab(0)

        # Populate reference initial steps (screenshots/demo only -- #038 Phase 2 moved this off
        # the live path; a real run's steps arrive via set_tasks()/on_task_added() from state.py)
        if demo:
            self._populate_sample_steps()
            done_cnt = sum(1 for r in self.step_tree.rows if r.state == StepNodeState.DONE)
            total = len(self.step_tree.rows)
            self.set_title("Inspector", "✦", f"{done_cnt}/{total}")

    def _setup_tabs(self):
        tabs = [
            ("Steps", 0),
            ("Swarm (2)", 1),
            ("Work log", 2),
            ("Vision", 3),
        ]
        for tab_name, idx in tabs:
            btn = QPushButton(tab_name, self.header.action_group)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda checked, i=idx: self.set_active_tab(i))
            self.tab_buttons[idx] = btn
            self.header.action_layout.addWidget(btn)

    def set_active_tab(self, index: int):
        """Switches visible stack page and updates tab button highlights."""
        if self._work_log_only:
            index = 2
        if 0 <= index < self.stack.count():
            self.stack.setCurrentIndex(index)
            for idx, btn in self.tab_buttons.items():
                if idx == index:
                    btn.setStyleSheet(
                        "QPushButton { background: rgba(145, 132, 217, 0.16); "
                        "border: 1px solid rgba(145, 132, 217, 0.45); color: #f3f5fe; "
                        "font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                        "padding: 2px 9px; border-radius: 6px; }"
                    )
                else:
                    btn.setStyleSheet(
                        "QPushButton { background: transparent; border: none; "
                        "color: rgba(233, 233, 237, 0.5); font-size: 8.5pt; "
                        "font-family: 'Segoe UI'; font-weight: 500; padding: 2px 9px; } "
                        "QPushButton:hover { background: rgba(233, 233, 237, 0.08); color: #ffffff; border-radius: 6px; }"
                    )

            if self._work_log_only:
                self.status_ticker.set_text("")
                self.status_ticker.hide()
                return

            # Update ticker summary according to context
            if index == 0:
                self.status_ticker.set_text("2 workers running · log: reading changelog · capture 0.4s ago")
            elif index == 1:
                running = self.swarm_view.get_running_count()
                self.status_ticker.set_text(f"{running} workers active · telemetry live at 2 Hz")
            elif index == 2:
                self.status_ticker.set_text("orchestrator decision stream · mirroring transcripts/2026-09-19.jsonl")
            elif index == 3:
                self.status_ticker.set_text("visual perception viewport · target coordinates clamped · 60 FPS")

    def set_empty_state(self, is_empty: bool):
        """Switches Inspector between active inspection tabs and empty skeleton state (Turn 1h)."""
        if self._work_log_only:
            self.set_active_tab(2)
            self.set_title("Inspector", "✦", "")
            return
        if is_empty:
            self.stack.setCurrentIndex(4)
            self.status_ticker.set_text("no active orchestration plan · prompt bar or direct launch ready")
            self.set_title("Inspector", "✦", "idle")
            for btn in self.tab_buttons.values():
                btn.setStyleSheet(
                    "QPushButton { background: transparent; border: none; "
                    "color: rgba(233, 233, 237, 0.25); font-size: 8.5pt; font-family: 'Segoe UI'; }"
                )
        else:
            self.set_active_tab(0)
            done_cnt = sum(1 for r in self.step_tree.rows if r.state == StepNodeState.DONE)
            total = len(self.step_tree.rows)
            self.set_title("Inspector", "✦", f"{done_cnt}/{total}")

    def _on_empty_add_step(self):
        self.set_empty_state(False)
        self._on_add()

    def _on_worker_terminated(self, worker_id: str):
        running = self.swarm_view.get_running_count()
        self.status_ticker.set_text(f"{running} workers running · log: {worker_id} terminated · capture 0.4s ago")
        if 1 in self.tab_buttons:
            self.tab_buttons[1].setText(f"Swarm ({running})")

    def _populate_sample_steps(self):
        sample_data = [
            {
                "title": "Read the failing build log",
                "meta": "worker-891 · TS2305 in src/render/frame.ts:14 · 38s",
                "state": StepNodeState.DONE,
            },
            {
                "title": "Reproduce the failure in a worktree",
                "meta": "worker-891 · worktrees/task-diagnose-crash · 1m 04s",
                "state": StepNodeState.DONE,
            },
            {
                "title": "Locate the broken import in the editor",
                "meta": "worker-893 · 296, 210 · 330×26 · 19s",
                "description": "Scanning src/render/frame.ts for symbols the codec barrel no longer exports, then pointing the cursor at the line.",
                "state": StepNodeState.ACTIVE,
            },
            {
                "title": "Check the upstream changelog for the move",
                "meta": "worker-892 · queued · inserted by orchestrator at 01:52",
                "state": StepNodeState.QUEUED,
            },
            {
                "title": "Apply the fix and re-run the build",
                "meta": "needs approval before writing",
                "state": StepNodeState.APPROVAL,
            },
        ]
        self.step_tree.set_steps(sample_data)

    def _on_tick(self):
        if self.step_tree.advance_step():
            done_cnt = sum(1 for r in self.step_tree.rows if r.state == StepNodeState.DONE)
            total = len(self.step_tree.rows)
            self.set_title("Inspector", "✦", f"{done_cnt}/{total}")

    def _on_skip(self):
        if self.step_tree.skip_step():
            completed_cnt = sum(1 for r in self.step_tree.rows if r.state in (StepNodeState.DONE, StepNodeState.SKIPPED))
            total = len(self.step_tree.rows)
            self.set_title("Inspector", "✦", f"{completed_cnt}/{total}")

    def _on_add(self):
        total = len(self.step_tree.rows) + 1
        self.step_tree.add_step(f"Step {total}: Verify build artifacts and run regression tests", meta="queued")
        done_cnt = sum(1 for r in self.step_tree.rows if r.state == StepNodeState.DONE)
        self.set_title("Inspector", "✦", f"{done_cnt}/{total}")

    # -- Live wiring (#038 Phase 2): fed by src.orchestration.state.OrchestrationState --------

    def set_tasks(self, tasks: List[TaskRecord]):
        """Rebuilds the step timeline from ledger task records, in the order given."""
        steps_data = [
            {
                "title": t.title,
                "meta": _task_meta_text(t),
                "description": t.description,
                "state": _TASK_STATUS_TO_STEP_STATE.get(t.status, StepNodeState.QUEUED),
            }
            for t in tasks
        ]
        self.step_tree.set_steps(steps_data)
        done_cnt = sum(1 for r in self.step_tree.rows if r.state == StepNodeState.DONE)
        total = len(self.step_tree.rows)
        if not self._work_log_only:
            self.set_title("Inspector", "✦", f"{done_cnt}/{total}")

    def on_task_added(self, task: TaskRecord):
        self._tasks[task.id] = task
        self.set_tasks(list(self._tasks.values()))

    def on_task_updated(self, task: TaskRecord):
        self._tasks[task.id] = task
        self.set_tasks(list(self._tasks.values()))

    def on_tasks_cleared(self):
        self._tasks = {}
        self.set_tasks([])


# Backwards compatibility alias
TaskWorkflowWidget = InspectorWidget
