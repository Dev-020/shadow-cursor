"""
Dashboard Stage & TopBar for Full Shadow Dashboard Mode (Phase 1, #044).
Implements DashboardCanvas and DashboardTopBar according to the Nocturne design language
and UI Nomenclature.

#038 O7 (internal notes, step R2):
- the dashboard follows the live run through the app's RunWatcher (decisions 2-4, 6-7): opening
  it with a live run attaches to that run in Active mode, otherwise it shows the Idle launcher;
  while open, a new live run is attached on the next tick; the run shown has its notifications
  marked read (off the Qt thread);
- a run that ends (decision 5) keeps its history, "Start a new run" in place of the composer, and
  its end state on the step badge ("ended: done", with the reason). Its one line in the Run room
  is the scheduler's run-end notice, which carries the summary; the dashboard adds none (R3);
- the user's controls go to the RunHost off the Qt thread, never through a tool: a worker's stop
  and its kept work from the Swarm cards (13-14), and Stop run, Restart orchestrator and Extend
  30 min in the top bar (15);
- the launcher's engine toggle is passed to RunHost.start_run (22);
- `visibility_changed(bool)` from the show and hide events: the overlay's AmbientRunPill hides
  while the dashboard is visible (R3, decision 21).
"""

import logging
import threading
from typing import Any, Callable, List, Optional
import win32gui
from PyQt6.QtCore import Qt, QPoint, QRect, QTimer, pyqtSignal
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QHideEvent, QShowEvent, QKeyEvent
from PyQt6.QtWidgets import (
    QWidget,
    QHBoxLayout,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QFrame,
)

from src.config import DASHBOARD_CONFIG, NOCTURNE_PALETTE, ORCHESTRATION_CONFIG
from src.win32_window import get_virtual_screen_geometry, exclude_from_screen_capture
from src.base_widget import BaseDashboardWidget, SampleMetricWidget
from src.task_widget import InspectorWidget, TaskWorkflowWidget, StepNodeState
from src.chat_widget import ChatWidget
from src.orchestration import ledger
from src.orchestration.models import TERMINAL_WORKER_STATES, RunStatus, TaskStatus
from src.orchestration.orchestrator import orchestrator_status_text
from src.orchestration.state import OrchestrationState

log = logging.getLogger(__name__)

# Decision 15: how much "Extend" adds to the run's wall-clock limit (plan Q12: only the user does)
EXTEND_SECONDS = 1800
# How long an inline confirm ("Stop run?") waits for its second click
CONFIRM_MS = 3000
# Decision 5: the words for an ended run's status
END_WORDS = {RunStatus.DONE: "done", RunStatus.FAILED: "failed", RunStatus.CANCELLED: "stopped"}
# The step badge of an ended run ("ended: done — <reason>") is cut to this many characters (R3)
END_BADGE_MAX_CHARS = 80


def _run_number(run_id: Optional[str]) -> int:
    """A run id's number ("run-0021" -> 21), -1 when it has none. The ledger allocates run
    numbers in creation order (only ever up), so a higher number is a run created later."""
    try:
        return int(str(run_id).rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return -1


def end_badge_tooltip(word: str, reason: str) -> str:
    """O7 review (S3): the ended badge's tooltip. The end word is ours; the reason is agent text.
    QToolTip picks rich text when its *first line* looks like HTML (`Qt.mightBeRichText`), so the
    reason goes on its own line under a first line that never can: the whole tip is then shown as
    plain text, tags and all, and nothing in the reason is ever rendered or loaded."""
    return f"ended: {word}" + (f"\n{reason}" if reason else "")


def stop_worker_text(worker_id: str, result: Any) -> str:
    """Decision 13: RunHost.stop_worker's result or refusal, as the Run room's notice."""
    if not isinstance(result, dict):
        return f"{worker_id} wasn't stopped: no answer"
    if "refused" in result:
        return f"{worker_id} wasn't stopped: {result['refused']}"
    if result.get("deferred") == "closing":
        return f"{worker_id}: Stops after its close finishes."
    if result.get("deferred"):
        return f"{worker_id}: its process was stopped; the stop is applied when the run resumes."
    if "moot" in result:
        return f"{worker_id}'s work was already merged; it is finishing."
    if "already" in result:
        return f"{worker_id} is already {result['already']}."
    cancelled = result.get("cancelled") or []
    tasks = f" Its tasks {', '.join(cancelled)} were cancelled." if cancelled else ""
    return f"Stopped {worker_id}.{tasks}"


class WidgetPillButton(QPushButton):
    """
    Status pill button in DashboardTopBar WidgetTray representing a modular widget.
    Shows active lavender dot when the widget is open, and muted dot when hidden.
    Clicking unhides/summons the widget and elevates it to the front.
    """

    def __init__(self, target_widget: BaseDashboardWidget, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.target_widget = target_widget
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(26)

        # Wire lifecycle signals to keep appearance updated
        self.target_widget.widget_closed.connect(self.update_appearance)
        self.target_widget.widget_shown.connect(self.update_appearance)
        self.clicked.connect(self._on_click)

        self.update_appearance()

    def update_appearance(self):
        is_open = not self.target_widget.isHidden()
        name = getattr(self.target_widget, "widget_display_name", "Widget")

        if is_open:
            self.setText(f"● {name}")
            self.setStyleSheet(
                "QPushButton { background: rgba(145, 132, 217, 0.16); color: #f3f5fe; "
                "border: 1px solid rgba(145, 132, 217, 0.45); border-radius: 13px; "
                "padding: 2px 10px; font-size: 8pt; font-family: 'Segoe UI'; font-weight: 600; } "
                "QPushButton:hover { background: rgba(145, 132, 217, 0.28); border-color: rgba(145, 132, 217, 0.7); }"
            )
            self.setToolTip(f"{name} is visible (click to elevate)")
        else:
            self.setText(f"○ {name}")
            self.setStyleSheet(
                "QPushButton { background: rgba(32, 34, 48, 0.6); color: rgba(233, 233, 237, 0.5); "
                "border: 1px solid rgba(233, 233, 237, 0.14); border-radius: 13px; "
                "padding: 2px 10px; font-size: 8pt; font-family: 'Segoe UI'; font-weight: 500; } "
                "QPushButton:hover { background: rgba(233, 233, 237, 0.12); color: #e9e9ed; border-color: rgba(233, 233, 237, 0.25); }"
            )
            self.setToolTip(f"{name} is hidden (click to summon)")

    def _on_click(self):
        if self.target_widget.isHidden():
            self.target_widget.summon()
        else:
            self.target_widget.elevate()
        self.update_appearance()


class WidgetTray(QWidget):
    """
    Persistent container in DashboardTopBar managing registered widget pills
    and a Reset Layout action.
    """

    reset_layout_requested = pyqtSignal()
    idle_toggle_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.pills: List[WidgetPillButton] = []

        self.layout = QHBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(6)

        # Label
        lbl = QLabel("Widgets:", self)
        lbl.setStyleSheet("color: rgba(233, 233, 237, 0.38); font-size: 8pt; font-family: 'Segoe UI';")
        self.layout.addWidget(lbl)

        # Pill container
        self.pill_container = QWidget(self)
        self.pill_layout = QHBoxLayout(self.pill_container)
        self.pill_layout.setContentsMargins(0, 0, 0, 0)
        self.pill_layout.setSpacing(6)
        self.layout.addWidget(self.pill_container)

        # Reset layout button
        self.reset_btn = QPushButton("Reset Layout", self)
        self.reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_btn.setFixedHeight(24)
        self.reset_btn.setToolTip("Restore widgets to default 2-column layout")
        self.reset_btn.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid rgba(233, 233, 237, 0.14); "
            "color: rgba(233, 233, 237, 0.55); border-radius: 6px; padding: 2px 8px; font-size: 7.5pt; font-family: 'Segoe UI'; } "
            "QPushButton:hover { background: rgba(233, 233, 237, 0.1); color: #ffffff; }"
        )
        self.reset_btn.clicked.connect(self.reset_layout_requested.emit)
        self.layout.addWidget(self.reset_btn)

        # Idle mode toggle button (Turn 1h)
        self.idle_toggle_btn = QPushButton("Idle Mode", self)
        self.idle_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.idle_toggle_btn.setFixedHeight(24)
        self.idle_toggle_btn.setToolTip("Toggle between active orchestration and idle empty dashboard")
        self.idle_toggle_btn.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid rgba(145, 132, 217, 0.25); "
            "color: rgba(210, 206, 253, 0.7); border-radius: 6px; padding: 2px 8px; font-size: 7.5pt; font-family: 'Segoe UI'; } "
            "QPushButton:hover { background: rgba(145, 132, 217, 0.15); color: #f3f5fe; border-color: rgba(145, 132, 217, 0.5); }"
        )
        self.idle_toggle_btn.clicked.connect(self.idle_toggle_requested.emit)
        self.layout.addWidget(self.idle_toggle_btn)

    def register_widget(self, widget: BaseDashboardWidget):
        pill = WidgetPillButton(widget, self.pill_container)
        self.pills.append(pill)
        self.pill_layout.addWidget(pill)


class DashboardTopBar(QWidget):
    """
    Persistent horizontal navigation and telemetry bar spanning the top of DashboardCanvas.
    Contains BrandCluster, TaskLabel, StepBadge, WidgetTray, SessionStats, and DismissTrigger.
    """

    dismiss_requested = pyqtSignal()
    # #038 O7 (decision 15): the attached run's controls
    stop_run_requested = pyqtSignal()
    restart_requested = pyqtSignal()
    extend_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedHeight(DASHBOARD_CONFIG.topbar_height)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 0, 18, 0)
        layout.setSpacing(12)

        # 1. BrandCluster: Sparkle icon + "Full Shadow" title + vertical divider
        self.brand_cluster = QWidget(self)
        brand_layout = QHBoxLayout(self.brand_cluster)
        brand_layout.setContentsMargins(0, 0, 0, 0)
        brand_layout.setSpacing(8)

        sparkle = QLabel("✦", self.brand_cluster)
        sparkle.setStyleSheet("color: #9184d9; font-size: 13pt; font-weight: bold;")
        brand_layout.addWidget(sparkle)

        title = QLabel("Full Shadow", self.brand_cluster)
        title.setStyleSheet(
            "color: #f3f5fe; font-family: 'Segoe UI'; font-size: 11pt; font-weight: 600;"
        )
        brand_layout.addWidget(title)

        divider = QFrame(self.brand_cluster)
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setFixedHeight(18)
        divider.setStyleSheet("color: rgba(233, 233, 237, 0.16);")
        brand_layout.addWidget(divider)

        layout.addWidget(self.brand_cluster)

        # 2. TaskLabel: Active high-level goal
        self.task_label = QLabel("Autonomous Orchestrator Workspace", self)
        # O7 review (decision 11a's rule): the goal is agent/user text; never let Qt guess HTML
        self.task_label.setTextFormat(Qt.TextFormat.PlainText)
        self.task_label.setStyleSheet(
            "color: #e9e9ed; font-family: 'Segoe UI'; font-size: 10pt; font-weight: 500;"
        )
        layout.addWidget(self.task_label)

        # 3. StepBadge: Progress pill badge
        self.step_badge = QLabel("no steps yet", self)
        # O7 review (S3): an ended run's badge carries its end_run reason, agent text
        self.step_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.step_badge.setStyleSheet(
            "QLabel { background-color: rgba(145, 132, 217, 0.18); color: #d2cefd; "
            "border: 1px solid rgba(145, 132, 217, 0.35); border-radius: 10px; "
            "padding: 2px 8px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 600; }"
        )
        layout.addWidget(self.step_badge)

        # 3b. RunControls (#038 O7, decision 15): for the attached run while it is ACTIVE
        self.run_controls = QWidget(self)
        controls_layout = QHBoxLayout(self.run_controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(6)
        control_style = (
            "QPushButton { background: transparent; border: 1px solid rgba(233, 233, 237, 0.18); "
            "color: rgba(233, 233, 237, 0.8); border-radius: 6px; padding: 2px 8px; font-size: 7.5pt; "
            "font-family: 'Segoe UI'; } QPushButton:hover { background: rgba(233, 233, 237, 0.1); color: #ffffff; }"
        )
        self.stop_run_btn = QPushButton("Stop run", self.run_controls)
        self.restart_btn = QPushButton("Restart orchestrator", self.run_controls)
        self.extend_btn = QPushButton("Extend 30 min", self.run_controls)
        for btn in (self.stop_run_btn, self.restart_btn, self.extend_btn):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(24)
            btn.setStyleSheet(control_style)
            controls_layout.addWidget(btn)
        self.stop_run_btn.clicked.connect(self._on_stop_run_clicked)
        self.restart_btn.clicked.connect(self.restart_requested.emit)
        self.extend_btn.clicked.connect(self.extend_requested.emit)
        self._confirming_stop_run = False
        self._stop_run_timer = QTimer(self)
        self._stop_run_timer.setSingleShot(True)
        self._stop_run_timer.setInterval(CONFIRM_MS)
        self._stop_run_timer.timeout.connect(self.cancel_stop_run_confirm)
        self.restart_btn.hide()
        self.extend_btn.hide()
        self.run_controls.hide()
        layout.addWidget(self.run_controls)

        # 4. WidgetTray: Persistent widget summoner and layout reset
        self.widget_tray = WidgetTray(self)
        layout.addWidget(self.widget_tray)

        layout.addStretch(1)

        # 5. SessionStats: Telemetry text (blank until demo mode or real run data sets it --
        # #038 Phase 2 removed the baked-in fake numbers from the live path)
        self.stats_label = QLabel("", self)
        self.stats_label.setStyleSheet(
            "color: rgba(233, 233, 237, 0.60); font-family: 'Segoe UI'; font-size: 9pt;"
        )
        layout.addWidget(self.stats_label)

        # 6. DismissTrigger: "Esc close" pill button
        self.dismiss_btn = QPushButton("Esc close", self)
        self.dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dismiss_btn.setStyleSheet(
            "QPushButton { background-color: rgba(32, 34, 48, 0.85); color: #e9e9ed; "
            "border: 1px solid rgba(233, 233, 237, 0.18); border-radius: 12px; "
            "padding: 4px 12px; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 500; } "
            "QPushButton:hover { background-color: rgba(145, 132, 217, 0.28); color: #f3f5fe; "
            "border: 1px solid rgba(145, 132, 217, 0.45); }"
        )
        self.dismiss_btn.clicked.connect(self.dismiss_requested.emit)
        layout.addWidget(self.dismiss_btn)

    def paintEvent(self, event):
        painter = QPainter(self)
        # Background bar fill
        bg_color = QColor(21, 22, 38, int(255 * 0.90))
        border_color = QColor(233, 233, 237, int(255 * 0.12))
        painter.fillRect(self.rect(), bg_color)
        # Bottom border hairline
        painter.setPen(QPen(border_color, 1.0))
        painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)

    def set_task(self, text: str):
        self.task_label.setText(text)

    def set_step(self, text: str):
        self.step_badge.setText(text)

    def set_stats(self, text: str):
        self.stats_label.setText(text)

    # -- run controls (#038 O7, decision 15) --------------------------------------------------

    @property
    def confirming_stop_run(self) -> bool:
        return self._confirming_stop_run

    def _on_stop_run_clicked(self):
        """The first click asks "Stop run?" for 3 s; a second click confirms."""
        if self._confirming_stop_run:
            self.cancel_stop_run_confirm()
            self.stop_run_requested.emit()
            return
        self._confirming_stop_run = True
        self.stop_run_btn.setText("Stop run?")
        self._stop_run_timer.start()

    def cancel_stop_run_confirm(self):
        self._confirming_stop_run = False
        self._stop_run_timer.stop()
        self.stop_run_btn.setText("Stop run")

    def set_run_controls(self, active: bool, *, restart: bool = False, extend: bool = False):
        """Shows the controls for an ACTIVE attached run: Restart only when no orchestrator
        session is attached, Extend only past the run's wall-clock deadline."""
        if not active:
            self.cancel_stop_run_confirm()
        self.run_controls.setVisible(active)
        self.restart_btn.setVisible(active and restart)
        self.extend_btn.setVisible(active and extend)


class DashboardCanvas(QWidget):
    """
    The Fullscreen Stage for Full Shadow Dashboard Mode.
    Spans the virtual desktop, paints the semi-transparent CanvasScrim backdrop,
    hosts DashboardTopBar, and manages child BaseDashboardWidgets.
    """

    # RunHost.start_run's result, emitted from the launcher's background thread (#038 O6)
    run_start_finished = pyqtSignal(dict)
    # #038 O7: a user control's RunHost result, emitted from its background thread:
    # (what, run_id, context, result)
    host_result = pyqtSignal(str, str, object, object)
    # Open's failure text, from the worker thread to the Artifacts widget's status line
    artifact_open_failed = pyqtSignal(str)
    # #038 O7 (R3, decision 21): True from the show event, False from the hide event. The
    # overlay's AmbientRunPill subscribes instead of polling isVisible().
    visibility_changed = pyqtSignal(bool)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        demo: bool = False,
        orchestration_state: Optional[OrchestrationState] = None,
        runs_root=None,
        run_host: Optional[Any] = None,
        run_watcher: Optional[Any] = None,
        conversation_store: Optional[Any] = None,
        artifacts: Optional[Any] = None,
        target_state: Optional[Any] = None,
        settings_editor: Optional[Any] = None,
        orchestrator_enabled: Optional[bool] = None,
    ):
        super().__init__(parent)
        self.demo = demo
        self.orchestrator_enabled = (
            ORCHESTRATION_CONFIG.enabled if orchestrator_enabled is None else bool(orchestrator_enabled)
        )
        self._orch_off = (not demo) and (not self.orchestrator_enabled)
        self._runs_root = runs_root
        self.target_state = None if demo else target_state
        self.settings_editor = None if demo else settings_editor
        # The orchestration RunHost (#038 O6, decision 16); never used in demo mode or when the
        # orchestrator is off (#169). None: when on, the launcher opens a bare ledger run, as before.
        self.run_host = None if (demo or self._orch_off) else run_host
        self.conversation_store = None if demo else conversation_store
        # #038 O7 (decision 2): the app's RunWatcher, or None (demo, tests, no host): the
        # dashboard then follows no live run by itself, as before.
        self.run_watcher = None
        # What the top bar's run controls know about the attached run (decision 15)
        self._orchestrator_attached: Optional[bool] = None
        self._past_deadline = False
        self._end_word: Optional[str] = None
        self._end_badge: Optional[str] = None  # the step badge's text for an ended run
        self._mark_read_queued = False  # O7 review (N6): one mark per watcher tick
        self._attached_check_in_flight = False
        self._kept_fetch_in_flight = False
        self._kept_fetch_again = False
        self._kept_all_fetch_in_flight = False  # issue 20: kept work across runs
        self._kept_all_fetch_again = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        vx, vy, vw, vh = get_virtual_screen_geometry()
        self.setGeometry(vx, vy, vw, vh)

        self.previous_hwnd: Optional[int] = None
        self.widgets: List[BaseDashboardWidget] = []

        # Persistent Top Bar
        self.topbar = DashboardTopBar(self)
        self.topbar.setGeometry(0, 0, self.width(), DASHBOARD_CONFIG.topbar_height)
        self.topbar.dismiss_requested.connect(self.dismiss)
        self.topbar.widget_tray.reset_layout_requested.connect(self.reset_layout)
        if demo:
            self.topbar.set_task("Diagnose the failed renderer build")
            self.topbar.set_step("step 3 of 5")
            self.topbar.set_stats("orchestrator · agy · 02:41 elapsed · 48.6k tokens")
        elif self._orch_off:
            self.topbar.set_task("")
            self.topbar.task_label.hide()
            self.topbar.step_badge.hide()
            self.topbar.stats_label.hide()
            self.topbar.run_controls.hide()
            self.topbar.widget_tray.idle_toggle_btn.hide()

        # Operational Dashboard Widgets (Turn 6a/6b), fed by the ledger projection in non-demo
        # mode (#038 Phase 2) rather than by _populate_sample_*.
        self.inspector_widget = InspectorWidget(
            self,
            demo=demo,
            conversation_store=self.conversation_store,
            runs_root=runs_root,
            orchestrator_enabled=self.orchestrator_enabled,
        )
        self.tasks_widget = self.inspector_widget  # Backwards compatibility alias
        self.chat_widget = ChatWidget(self, demo=demo)
        self.status_widget = SampleMetricWidget(self)
        
        from src.artifacts_widget import ArtifactsWidget
        self.artifacts_widget = ArtifactsWidget(self, store=artifacts)
        self.artifacts_widget.open_requested.connect(self._on_artifact_open_requested)
        self.artifact_open_failed.connect(self.artifacts_widget._set_status)

        from src.settings_widget import SettingsWidget
        self.settings_widget = SettingsWidget(
            self,
            target_state=self.target_state,
            settings_editor=self.settings_editor,
            orchestrator_enabled=self.orchestrator_enabled,
        )

        self.add_widget(self.inspector_widget)
        self.add_widget(self.chat_widget)
        self.add_widget(self.status_widget)
        self.add_widget(self.artifacts_widget)
        self.add_widget(self.settings_widget)

        # Register with the TopBar widget shelf
        self.topbar.widget_tray.register_widget(self.inspector_widget)
        if not self._orch_off:
            self.topbar.widget_tray.register_widget(self.chat_widget)
            self.topbar.widget_tray.register_widget(self.status_widget)
        self.topbar.widget_tray.register_widget(self.artifacts_widget)
        self.topbar.widget_tray.register_widget(self.settings_widget)

        # Status starts hidden in shelf to keep clean 2-column workspace by default.
        # When the orchestrator is off (#169), Artifacts takes Chat's column and starts shown.
        self.status_widget.hide()
        if self._orch_off:
            self.chat_widget.hide()
            self.artifacts_widget.show()
        else:
            self.artifacts_widget.hide()
        self.settings_widget.hide()

        # Position widgets into default layout
        self.reset_layout()

        # Idle / Active State Management (Turn 1h)
        self.is_idle = False
        self.topbar.widget_tray.idle_toggle_requested.connect(self.toggle_idle_state)
        self.chat_widget.start_run_requested.connect(self.launch_run)
        self.chat_widget.set_run_host(self.run_host)
        self.chat_widget.new_run_requested.connect(self._on_new_run_requested)
        self.run_start_finished.connect(self._on_run_start_finished)
        self.host_result.connect(self._on_host_result)
        # #038 O7: the user's controls
        self.inspector_widget.swarm_view.worker_terminated.connect(self._stop_worker)
        self.inspector_widget.swarm_view.kept_discard_requested.connect(self._discard_kept_work)
        self.inspector_widget.swarm_view.kept_all_discard_requested.connect(self._discard_kept_work_any)
        self.topbar.stop_run_requested.connect(self._stop_run)
        self.topbar.restart_requested.connect(self._restart_orchestrator)
        self.topbar.extend_requested.connect(self._extend_run)

        # Ledger projection (#038 Phase 2): the sole source of live task/worker/log/chat/approval
        # data once a run is attached. Holds no data itself until attach() is called -- see
        # src/orchestration/state.py.
        self.orchestration_state = orchestration_state or OrchestrationState(runs_root=runs_root)
        self._wire_orchestration_state()

        if not demo:
            self.set_idle_state(True)
            self.inspector_widget.work_log_view.load_daily_transcripts()
        if run_watcher is not None and not self._orch_off:
            self.set_run_watcher(run_watcher)

    def paintEvent(self, event):
        painter = QPainter(self)
        # CanvasScrim backdrop: rgba(18, 20, 32, 0.70)
        scrim_color = QColor(18, 20, 32, int(255 * 0.70))
        painter.fillRect(self.rect(), scrim_color)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.topbar.setGeometry(0, 0, self.width(), DASHBOARD_CONFIG.topbar_height)
        for w in self.widgets:
            self.clamp_widget(w)

    def showEvent(self, event: QShowEvent):
        exclude_from_screen_capture(int(self.winId()))
        super().showEvent(event)
        self.visibility_changed.emit(True)

    def hideEvent(self, event: QHideEvent):
        super().hideEvent(event)
        self.visibility_changed.emit(False)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Escape:
            self.dismiss()
            event.accept()
        elif event.key() == Qt.Key.Key_F2 and (event.modifiers() & Qt.KeyboardModifier.AltModifier):
            self.dismiss()
            event.accept()
        else:
            super().keyPressEvent(event)

    def add_widget(self, widget: BaseDashboardWidget, pos: Optional[QPoint] = None):
        """Adds and manages a modular widget on the dashboard canvas."""
        widget.setParent(self)
        if pos:
            widget.move(pos)
        if widget not in self.widgets:
            self.widgets.append(widget)
        self.clamp_widget(widget)
        self.elevate_widget(widget)

    def elevate_widget(self, widget: BaseDashboardWidget):
        """Elevates a clicked widget to the top of the canvas z-order."""
        widget.raise_()

    def clamp_widget(self, widget: BaseDashboardWidget):
        """Ensures a widget remains below the TopBar and within screen bounds."""
        avail_h = max(0, self.height() - DASHBOARD_CONFIG.topbar_height)
        available_rect = QRect(
            0,
            DASHBOARD_CONFIG.topbar_height,
            self.width(),
            avail_h,
        )
        widget.clamp_to_rect(available_rect)

    def reset_layout(self):
        """
        Positions widgets cleanly in the default 2-column layout (Turn 6a):
        TaskWorkflow on the left (520px) and Chat taking the right column.
        """
        top_y = DASHBOARD_CONFIG.topbar_height + 20
        vh = self.height()
        vw = self.width()
        card_h = max(300, min(660, vh - top_y - 30))

        # Left: Inspector
        tasks_w = 520
        self.inspector_widget.setGeometry(30, top_y, tasks_w, card_h)
        self.inspector_widget.show()
        self.inspector_widget.raise_()

        # Right: Chat (or Artifacts when the orchestrator is off, #169)
        chat_x = 30 + tasks_w + 20
        chat_w = max(450, min(950, vw - chat_x - 30))
        self.chat_widget.setGeometry(chat_x, top_y, chat_w, card_h)
        if self._orch_off:
            self.chat_widget.hide()
            self.artifacts_widget.setGeometry(chat_x, top_y, chat_w, card_h)
            self.artifacts_widget.show()
            self.artifacts_widget.raise_()
        else:
            self.chat_widget.show()
            self.chat_widget.raise_()
            artifacts_w = 560
            self.artifacts_widget.setGeometry(vw - artifacts_w - 30, top_y, artifacts_w, card_h)

        # Settings widget
        settings_w = 560
        self.settings_widget.setGeometry(vw - settings_w - 30, top_y, settings_w, card_h)

        # Status widget remains available at default dimensions if summoned
        self.status_widget.setGeometry(30, top_y + 40, 420, 260)

        # Elevate active widgets
        self.elevate_widget(self.inspector_widget)
        self.elevate_widget(self.artifacts_widget if self._orch_off else self.chat_widget)

    def show_dashboard(self):
        """Summons the dashboard stage, remembering foreground window focus. #038 O7 (decision
        3): with a RunWatcher, a live run is attached and shown in Active mode; with none, the
        Idle launcher."""
        try:
            self.previous_hwnd = win32gui.GetForegroundWindow()
        except Exception:
            self.previous_hwnd = None

        if not self._orch_off:
            self._follow_live_run_on_open()
            self._fetch_kept_work_all()  # issue 20: kept work of every run, on each open

        vx, vy, vw, vh = get_virtual_screen_geometry()
        self.setGeometry(vx, vy, vw, vh)
        self.show()
        self.artifacts_widget.refresh()
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def dismiss(self):
        """Dismisses the dashboard stage and cleanly restores previous application focus."""
        self.hide()
        if self.previous_hwnd:
            try:
                win32gui.SetForegroundWindow(self.previous_hwnd)
            except Exception:
                pass

    def toggle_dashboard(self):
        """Toggles the dashboard stage open or closed."""
        if self.isVisible():
            self.dismiss()
        else:
            self.show_dashboard()

    def set_idle_state(self, is_idle: bool):
        """Switches dashboard between active supervision and empty idle mode (Turn 1h)."""
        self.is_idle = is_idle
        if self._orch_off:
            self.topbar.set_task("")
            self.topbar.task_label.hide()
            self.topbar.step_badge.hide()
            self.topbar.stats_label.hide()
            self.topbar.run_controls.hide()
            self.topbar.widget_tray.idle_toggle_btn.hide()
            self.chat_widget.hide()
            self.inspector_widget.set_empty_state(False)
            return
        if is_idle:
            if self.demo:
                self.topbar.set_task("idle — no orchestration")
                self.topbar.set_stats("last run 14 min ago · 5 steps · 91.3k tokens")
            self.topbar.step_badge.hide()
            self.chat_widget.set_empty_state(True)
            self.inspector_widget.set_empty_state(True)
            self.topbar.widget_tray.idle_toggle_btn.setText("Active Mode")
        else:
            if self.demo:
                self.topbar.set_task("Diagnose the failed renderer build")
                self.topbar.set_step("step 3 of 5")
                self.topbar.set_stats("orchestrator · agy · 02:41 elapsed · 48.6k tokens")
            self.topbar.step_badge.show()
            self.chat_widget.set_empty_state(False)
            self.inspector_widget.set_empty_state(False)
            self.topbar.widget_tray.idle_toggle_btn.setText("Idle Mode")
        if hasattr(self, "orchestration_state"):
            self._update_run_controls()

    def toggle_idle_state(self):
        """Toggles between active orchestration and idle state. #038 O7 (decision 6): on the live
        path, Active shows the live run, else the last attached run (in its ended state), else
        stays on the Idle launcher."""
        if self.demo or not self.is_idle:
            self.set_idle_state(not self.is_idle)
            return
        live = self._live_run_id()
        if live is not None and live != self.orchestration_state.run_id:
            self._attach_run(live)
            return
        if self.orchestration_state.run_id is None:
            self.set_idle_state(True)
            return
        self.set_idle_state(False)

    # -- following the live run (#038 O7, decisions 2-7) ----------------------------------------

    def set_run_watcher(self, watcher: Optional[Any]):
        """Subscribes to the app's RunWatcher (never in demo or while the orchestrator is off)."""
        if self.demo or self._orch_off or watcher is None:
            return
        self.run_watcher = watcher
        watcher.live_run_changed.connect(self._on_live_run_changed)
        watcher.live_summary.connect(self._on_live_summary)
        watcher.notification_posted.connect(self._on_notification_posted)

    def _live_run_id(self) -> Optional[str]:
        """The live run now, for a user's action (opening the dashboard, Active mode): the
        RunWatcher ticks once (one read transaction) rather than trust a reading up to a second
        old. None without a watcher."""
        watcher = self.run_watcher
        if self.demo or watcher is None:
            return None
        watcher.tick()
        return watcher.current_run_id

    def _follow_live_run_on_open(self):
        if self.demo or self._orch_off or self.run_watcher is None:
            return
        run_id = self._live_run_id()
        if run_id is None:
            self.set_idle_state(True)
            return
        if run_id != self.orchestration_state.run_id:
            self._attach_run(run_id)
        else:
            self.set_idle_state(False)
            self._mark_read(run_id)
            self._check_orchestrator_attached()

    def _on_live_run_changed(self, run_id: Optional[str]):
        """Decision 4: while open, a *new* live run is attached within one tick. A run that ends
        is seen by the projection itself (run_ended).

        O7 review (S2): the switch is automatic only when nothing is attached, or to a run created
        after the attached one -- with live runs in two repos, the newer one ending must not hand
        the screen to the older one; an ended run keeps its ended state until a newer run appears
        or the user acts (opening the dashboard, Active mode). Before any switch the projection
        polls once, so a pending `run_ended` is delivered first."""
        if self.demo or self._orch_off or run_id is None or not self.isVisible():
            return
        state = self.orchestration_state
        attached = state.run_id
        if run_id == attached:
            return
        if attached is not None:
            state.refresh()
            if state.run_id != attached or _run_number(run_id) <= _run_number(attached):
                return
        self._attach_run(run_id)

    def _clear_end_state(self):
        """O7 review (S1): a run being attached shows no previous run's end word, badge or tooltip."""
        self._end_word = None
        self._end_badge = None
        self.topbar.step_badge.setToolTip("")

    def _attached_run_has_ended(self) -> bool:
        run = self.orchestration_state.run
        return (
            run is not None and run.run_id == self.orchestration_state.run_id and run.status != RunStatus.ACTIVE
        )

    def _attach_run(self, run_id: str):
        if self._orch_off:
            return
        self._clear_end_state()
        self.chat_widget.set_run_context(run_id, self._runs_root)
        self.orchestration_state.attach(run_id)
        self._mark_read(run_id)

    def _on_live_summary(self, snap: Any):
        """Decision 15: Extend shows past the attached run's deadline; Restart when no session is
        attached (checked off the Qt thread)."""
        run_id = self.orchestration_state.run_id
        if run_id is None or getattr(snap, "run_id", None) != run_id:
            return
        self._past_deadline = bool(getattr(snap, "past_deadline", False))
        if self.isVisible():  # the Restart button is only seen while the dashboard is open
            self._check_orchestrator_attached()
        self._update_run_controls()

    def _on_notification_posted(self, notification: Any):
        """O7 review (N6): while the dashboard is visible and showing a run, that run's notices
        are marked read as they arrive -- off the Qt thread, at most once per tick (the tick posts
        its notices together; one mark runs after them) -- so the pill's unread count never
        counts notices the user already saw here."""
        if self.demo or self._orch_off or not self.isVisible() or self.is_idle:
            return
        run_id = self.orchestration_state.run_id
        if run_id is None or getattr(notification, "run_id", None) != run_id:
            return
        if self._mark_read_queued:
            return
        self._mark_read_queued = True
        QTimer.singleShot(0, self._flush_mark_read)

    def _flush_mark_read(self):
        self._mark_read_queued = False
        run_id = self.orchestration_state.run_id
        if run_id is not None and self.isVisible() and not self.is_idle:
            self._mark_read(run_id)

    def _mark_read(self, run_id: str):
        """Decision 7: the run the dashboard shows has its notifications marked read, off the Qt
        thread."""
        if self.demo or self._orch_off:
            return
        runs_root = self._runs_root

        def mark():
            try:
                ledger.mark_notifications_read(run_id, runs_root=runs_root)
            except (ledger.LedgerError, OSError) as e:
                log.warning("dashboard: %s's notifications weren't marked read: %s", run_id, e)

        threading.Thread(target=mark, daemon=True, name="ShadowCursorMarkRead").start()

    def _attached_run_is_active(self) -> bool:
        run = self.orchestration_state.run
        return (
            run is not None and run.run_id == self.orchestration_state.run_id
            and run.status == RunStatus.ACTIVE and self._end_word is None
        )

    def _update_run_controls(self):
        if self._orch_off:
            self.topbar.set_run_controls(False)
            return
        run = self.orchestration_state.run
        active = (
            not self.demo and self.run_host is not None and not self.is_idle and self._attached_run_is_active()
        )
        restart = active and bool(run.repo) and not run.legacy and self._orchestrator_attached is False
        self.topbar.set_run_controls(active, restart=restart, extend=active and self._past_deadline)

    def _on_attached(self, run_id: str):
        """The end of an attach's replay: history isn't news (unread counts reset); the run's
        controls and kept work are looked up afresh."""
        self.chat_widget.reset_unread()
        self._orchestrator_attached = None
        self._past_deadline = False
        snap = getattr(self.run_watcher, "last_snapshot", None)
        if snap is not None and getattr(snap, "run_id", None) == run_id:
            self._past_deadline = bool(snap.past_deadline)
        self._update_run_controls()
        if self.run_host is not None:
            self._fetch_kept_work()
            self._fetch_kept_work_all()
            if self._attached_run_is_active():
                self._check_orchestrator_attached()

    def _on_run_ended(self, run: Any):
        """Decision 5: the history stays; "Start a new run" instead of the composer; the step
        badge shows the end state, "ended: done" with the reason when there is one. The Run
        room's one line about it is the scheduler's run-end notice (it carries the summary), so
        the dashboard adds no line of its own (R3, settled by the Orchestrator)."""
        word = END_WORDS.get(run.status, run.status.value)
        self._end_word = word
        reason = (self.orchestration_state.end_reason or "").strip()
        full = f"ended: {word}" + (f" — {reason}" if reason else "")
        # A long reason is cut on the badge (it sits in the top bar's one row); the tooltip has it all
        self._end_badge = full if len(full) <= END_BADGE_MAX_CHARS else full[: END_BADGE_MAX_CHARS - 1].rstrip() + "…"
        self.chat_widget.set_run_ended(True)
        self.topbar.set_step(self._end_badge)
        self.topbar.step_badge.setToolTip(end_badge_tooltip(word, reason))
        self._update_run_controls()

    def _on_new_run_requested(self):
        """"Start a new run" under an ended run: the Idle launcher."""
        self.set_idle_state(True)

    # -- the user's controls, through the RunHost off the Qt thread (#038 O7, 13-15) -----------

    def _host_call(self, what: str, run_id: str, context: Any, fn: Callable[[], Any]):
        def call():
            try:
                result = fn()
            except Exception as e:  # noqa: BLE001 -- RunHost returns refusals; this is a bug's backstop
                result = {"refused": f"{type(e).__name__}: {e}"}
            self.host_result.emit(what, run_id, context, result)

        threading.Thread(target=call, daemon=True, name=f"ShadowCursor-{what}").start()

    def _no_host_notice(self, what: str) -> bool:
        if self.run_host is not None and self.orchestration_state.run_id is not None:
            return False
        if not self.demo:
            self.chat_widget.show_notice(f"{what} needs the orchestration host, which isn't running.")
        return True

    def _stop_worker(self, worker_id: str):
        """Decision 13: the card's confirmed ×, source USER."""
        if self.demo or self._no_host_notice(f"Stopping {worker_id}"):
            return
        host, run_id = self.run_host, self.orchestration_state.run_id
        self._host_call("stop_worker", run_id, worker_id, lambda: host.stop_worker(run_id, worker_id))

    def _discard_kept_work(self, worker_id: str):
        """Decision 14: the card's confirmed Discard."""
        if self.demo or self._no_host_notice(f"Discarding {worker_id}'s kept work"):
            return
        host, run_id = self.run_host, self.orchestration_state.run_id
        self._host_call("discard", run_id, worker_id, lambda: host.discard_kept_work(run_id, worker_id))

    def _fetch_kept_work(self):
        """Decision 14: RunHost.kept_work reads git, so off the Qt thread; one fetch at a time."""
        if self.demo or self.run_host is None or self.orchestration_state.run_id is None:
            return
        if self._kept_fetch_in_flight:
            self._kept_fetch_again = True
            return
        self._kept_fetch_in_flight = True
        host, run_id = self.run_host, self.orchestration_state.run_id
        self._host_call("kept_work", run_id, None, lambda: host.kept_work(run_id))

    def _fetch_kept_work_all(self):
        """Issue 20: RunHost.kept_work_all -- kept work of every run in the target repo -- reads
        git, so off the Qt thread; one fetch at a time. Fetched when the dashboard opens, when it
        attaches to a run, and after any stop or discard."""
        if self.demo or self.run_host is None:
            return
        if self._kept_all_fetch_in_flight:
            self._kept_all_fetch_again = True
            return
        self._kept_all_fetch_in_flight = True
        host = self.run_host
        self._host_call("kept_work_all", "", None, lambda: host.kept_work_all())

    def _discard_kept_work_any(self, run_id: str, worker_id: str):
        """Issue 20: a confirmed Discard in the Swarm tab's "Kept work" section, for a claim of any
        run. The same RunHost.discard_kept_work, with all its checks, as the cards use."""
        if self.demo or not run_id or not worker_id:
            return
        if self.run_host is None:
            self.chat_widget.show_notice(f"Discarding {worker_id}'s kept work needs the orchestration host, which isn't running.")
            return
        host = self.run_host
        self._host_call("discard_any", run_id, worker_id, lambda: host.discard_kept_work(run_id, worker_id))

    def _on_worker_updated(self, worker: Any):
        """A worker that reached a terminal state may have left kept work (issue 11)."""
        if self.run_host is not None and worker.state in TERMINAL_WORKER_STATES:
            self._fetch_kept_work()

    def _check_orchestrator_attached(self):
        """Whether the attached ACTIVE run has an orchestrator session: RunHost waits for its
        startup, so off the Qt thread, one check at a time."""
        if self.demo or self.run_host is None or self._attached_check_in_flight:
            return
        if not self._attached_run_is_active():
            return
        run_id = self.orchestration_state.run_id
        if run_id is None:
            return
        self._attached_check_in_flight = True
        host = self.run_host
        self._host_call("attached", run_id, None, lambda: host.orchestrator_attached(run_id))

    def _stop_run(self):
        if self.demo or self._no_host_notice("Stopping the run"):
            return
        host, run_id = self.run_host, self.orchestration_state.run_id
        self._host_call("stop_run", run_id, None, lambda: host.stop_run(run_id))

    def _restart_orchestrator(self):
        if self.demo or self._no_host_notice("Restarting the orchestrator"):
            return
        host, run_id = self.run_host, self.orchestration_state.run_id
        self._host_call("restart", run_id, None, lambda: host.restart_orchestrator(run_id))

    def _extend_run(self):
        if self.demo or self._no_host_notice("Extending the run"):
            return
        host, run_id = self.run_host, self.orchestration_state.run_id
        self._host_call("extend", run_id, None, lambda: host.extend_run(run_id, EXTEND_SECONDS))

    def _on_host_result(self, what: str, run_id: str, context: Any, result: Any):
        """A user control's result, back on the Qt thread. Results for a run no longer attached
        are dropped (their notice would land in the wrong run's room)."""
        if what == "kept_work":
            self._kept_fetch_in_flight = False
            if run_id == self.orchestration_state.run_id:
                self.inspector_widget.swarm_view.set_kept_work(result if isinstance(result, list) else [])
            if self._kept_fetch_again:
                self._kept_fetch_again = False
                self._fetch_kept_work()
            return
        if what == "kept_work_all":
            self._kept_all_fetch_in_flight = False
            # The attached run is the swarm view's own, set on attach (review nit N4), not the
            # run this fetch happened to start under
            self.inspector_widget.swarm_view.set_kept_work_all(result if isinstance(result, list) else [])
            if self._kept_all_fetch_again:
                self._kept_all_fetch_again = False
                self._fetch_kept_work_all()
            return
        if what == "discard_any":
            # Issue 20: any run's claim, so it isn't dropped for not being the attached run's
            refused = result.get("refused") if isinstance(result, dict) else "no answer"
            if refused:
                self.chat_widget.show_notice(f"{run_id} {context}'s kept work wasn't discarded: {refused}")
            else:
                branch = result.get("branch") if isinstance(result, dict) else None
                self.chat_widget.show_notice(
                    f"{run_id} {context}'s kept work{f' {branch}' if branch else ''} was discarded.")
            self._fetch_kept_work_all()
            if run_id == self.orchestration_state.run_id:
                self._fetch_kept_work()
            return
        if what == "attached":
            self._attached_check_in_flight = False
            if run_id == self.orchestration_state.run_id:
                self._orchestrator_attached = result is True
                self._update_run_controls()
            return
        if run_id != self.orchestration_state.run_id:
            return
        refused = result.get("refused") if isinstance(result, dict) else "no answer"
        if what == "stop_worker":
            self.chat_widget.show_notice(stop_worker_text(context, result))
            self._fetch_kept_work()
            self._fetch_kept_work_all()
        elif what == "discard":
            if refused:
                self.chat_widget.show_notice(f"{context}'s kept work wasn't discarded: {refused}")
            else:
                branch = result.get("branch") if isinstance(result, dict) else None
                self.chat_widget.show_notice(f"{context}'s kept work{f' {branch}' if branch else ''} was discarded.")
            self._fetch_kept_work()
            self._fetch_kept_work_all()
        elif what == "stop_run":
            if refused:
                self.chat_widget.show_notice(f"The run wasn't stopped: {refused}")
            self._fetch_kept_work_all()
        elif what == "restart":
            if refused:
                self.chat_widget.show_notice(f"The orchestrator wasn't restarted: {refused}")
            else:
                self.chat_widget.show_notice("The orchestrator was restarted.")
            self._orchestrator_attached = None
            self._check_orchestrator_attached()
            self._update_run_controls()
        elif what == "extend":
            if refused:
                self.chat_widget.show_notice(f"The run wasn't extended: {refused}")
            else:
                self._past_deadline = False
                self.chat_widget.show_notice(f"Run {run_id} was extended by {EXTEND_SECONDS // 60} min.")
                self._update_run_controls()

    def launch_run(self, prompt: str):
        """Launches a new orchestration run directly from the idle launcher (Turn 1h)."""
        if self._orch_off:
            return
        if self.demo:
            self.set_idle_state(False)
            self.topbar.set_task(prompt)
            self.topbar.set_step("step 1 of 1")
            self.topbar.set_stats("orchestrator · starting run · 0s elapsed")
            self.chat_widget.transcript_feed.add_message("You", prompt, "now", "user")
            self.chat_widget.transcript_feed.add_message(
                "Orchestrator",
                f"Orchestrating task: '{prompt}'. Initializing worktree and dispatching worker scouts.",
                "now",
                "agent",
            )
            self.inspector_widget.step_tree.set_steps([
                {"title": prompt, "meta": "orchestrator · active", "state": StepNodeState.ACTIVE}
            ])
            self.inspector_widget.set_title("Inspector", "✦", "0/1")
            return

        if self.run_host is not None:
            # #038 O6 (decision 16): a real run with its orchestrator. start_run runs git, so it
            # runs off the Qt thread; the projection is attached when its result comes back.
            # #038 O7 (decision 22): the launcher's engine toggle is passed on.
            engine = self.chat_widget.empty_view.selected_engine()
            threading.Thread(target=self._start_run_in_background, args=(self.run_host, prompt, engine),
                             daemon=True, name="ShadowCursorLaunchRun").start()
            return

        # #038 Phase 2: a real ledger run, with no planner or scheduler behind it yet (those are
        # Phase 4). This opens the run so the goal is durable and the UI is genuinely live, and
        # correctly shows zero steps -- nothing has planned any tasks for it. Kept for when the
        # orchestration host couldn't be built (#038 O6).
        run = ledger.open_run(prompt, runs_root=self._runs_root)
        self.chat_widget.set_run_context(run.run_id, self._runs_root)
        self.orchestration_state.attach(run.run_id)

    def _start_run_in_background(self, run_host: Any, prompt: str, engine: Optional[str] = None):
        """The launcher's background thread: never raises; always emits one result."""
        try:
            result = run_host.start_run(prompt, engine=engine)
        except Exception as e:  # noqa: BLE001 -- RunHost returns refusals; this is a bug's backstop
            result = {"refused": f"{type(e).__name__}: {e}"}
        if not isinstance(result, dict):
            result = {"refused": "the orchestrator gave no answer"}
        self.run_start_finished.emit(result)

    def _on_run_start_finished(self, result: dict):
        """Attaches the projection to the run RunHost.start_run returned (also when its
        orchestrator failed to start: the run exists, and the user has an urgent notify), or
        shows the refusal in the Chat panel."""
        if self._orch_off:
            return
        run_id = result.get("run_id")
        if not run_id:
            self.chat_widget.show_notice(f"The run wasn't started: {result.get('refused', 'no reason given')}")
            return
        self._clear_end_state()  # O7 review (S1): before attach(), whose signals repaint the badge
        self.chat_widget.set_run_context(run_id, self._runs_root)
        self.orchestration_state.attach(run_id)
        self._mark_read(run_id)
        # #038 O6 fix step F (S3): plain words when no orchestrator is running for the run the
        # goal went to, and a stale run the repo also has
        status = orchestrator_status_text(result)
        if result.get("fed"):
            text = result.get("note") or f"Sent to the orchestrator of run {run_id}."
            self.chat_widget.show_notice(f"{text} {status}".strip())
        elif not result.get("started", True):
            why = (result.get("orchestrator") or {}).get("refused") or "its session didn't start"
            self.chat_widget.show_notice(f"Run {run_id} was created, but its orchestrator didn't start. {why} {status}".strip())
        elif status:
            self.chat_widget.show_notice(status)

    def _wire_orchestration_state(self):
        """Connects the ledger projection to the widgets it feeds (#038 Phase 2)."""
        state = self.orchestration_state
        state.goal_changed.connect(self.topbar.set_task)
        state.active_state_changed.connect(self._on_active_state_changed)
        state.task_added.connect(self.inspector_widget.on_task_added)
        state.task_added.connect(self._on_tasks_changed)
        state.task_updated.connect(self.inspector_widget.on_task_updated)
        state.task_updated.connect(self._on_tasks_changed)
        state.tasks_cleared.connect(self.inspector_widget.on_tasks_cleared)
        state.tasks_cleared.connect(self._on_tasks_changed)
        state.worker_added.connect(self.inspector_widget.swarm_view.on_worker_added)
        state.worker_added.connect(self.chat_widget.on_worker_added)
        state.worker_updated.connect(self.inspector_widget.swarm_view.on_worker_updated)
        state.worker_updated.connect(self._on_worker_updated)
        state.worker_removed.connect(self.inspector_widget.swarm_view.on_worker_removed)
        state.work_log_added.connect(self.inspector_widget.work_log_view.on_work_log_added)
        state.approval_requested.connect(self.chat_widget.on_approval_requested)
        state.approval_resolved.connect(self.chat_widget.on_approval_resolved)
        state.chat_message_added.connect(self.chat_widget.on_chat_message_added)
        state.attached.connect(self._on_attached)
        state.run_ended.connect(self._on_run_ended)

    def _on_active_state_changed(self, is_active: bool):
        self._end_word = None
        self._end_badge = None
        self.topbar.step_badge.setToolTip("")
        self._orchestrator_attached = None
        if is_active:
            # attach() resets state.py's own bookkeeping, but nothing else removes a previous
            # run's rendered cards/entries/bubbles -- clear them right before the new run's
            # signal burst arrives (#038 Phase 2 review). tasks_cleared already covers step_tree.
            self.inspector_widget.swarm_view.clear()
            # Review nit N4: the Kept work section judges the cards against the run just attached
            # -- every attach (_attach_run, a started run, the Phase 2 fallback) comes through here
            self.inspector_widget.swarm_view.set_attached_run(self.orchestration_state.run_id)
            self.inspector_widget.work_log_view.clear()
            self.chat_widget.set_run_context(self.orchestration_state.run_id, self._runs_root)
        self.set_idle_state(not is_active)
        self._update_run_controls()
        if not is_active and not self.demo:
            self.inspector_widget.work_log_view.load_daily_transcripts()

    def _on_tasks_changed(self, *_args):
        """Keeps topbar.step_badge honest (plan: task_added/updated/cleared -> ... topbar.step_badge).
        Connected after the inspector_widget handlers above, so self.inspector_widget._tasks is
        already up to date by the time this runs."""
        if self.demo:
            return
        if self._end_badge is not None and self._attached_run_has_ended():
            self.topbar.set_step(self._end_badge)  # decision 5: an ended run's badge keeps its end state
            return
        tasks = list(self.inspector_widget._tasks.values())
        if not tasks:
            self.topbar.set_step("no steps yet")
            return
        done = sum(1 for t in tasks if t.status == TaskStatus.COMPLETE)
        self.topbar.set_step(f"step {done} of {len(tasks)}")

    def _on_artifact_open_requested(self, artifact_id: str, version: int):
        self.dismiss()
        store = self.artifacts_widget._get_store()
        if store is None:
            return
        
        from src.middleman.artifacts import open_version
        def _do_open():
            res = open_version(store, artifact_id, version)
            status = res.get("status")
            if status == "failed":
                reason = res.get("reason", "failed")
                title = res.get("title", artifact_id)
                self.artifact_open_failed.emit(f"Couldn't open {title}: {reason}")
        
        threading.Thread(target=_do_open, daemon=True, name="ShadowCursorDashboardArtifactOpen").start()

