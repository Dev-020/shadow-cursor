"""
Inspector Views for Full Shadow Dashboard Mode (Phase 3, #046).
Implements SwarmView, WorkLogView, and VisionView panels adhering to the
Nocturne design specifications and UI nomenclature.

#038 O7 (internal notes decisions 12-14): a live SwarmCard shows what the ledger's
WorkerRecord says -- state, name and id, current query, elapsed, tokens, turns out of the worker
turn cap (the bar), last tool, task ids and branch -- and never sets its own state. Its × asks
"Stop?" for 3 s and a second click emits `terminate_requested` (the dashboard stops the worker
through the RunHost). A terminal worker whose claim branch still exists shows its kept work, with
Open folder and an inline-confirmed Discard. Every label that shows agent text is plain text.

Issue 20 (#038 O7 live check): under the cards, a "Kept work" section lists kept work across runs
(`RunHost.kept_work_all`), each claim with Open folder and the same inline-confirmed Discard. A
claim a card shows as kept is on the card only (a non-terminal worker's claim in an ended run is
on no card, so the section lists it); the section hides when empty.
"""

import os
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from PyQt6.QtCore import Qt, QPointF, QRectF, pyqtSignal, QTimer
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QFont
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QFrame,
    QProgressBar,
)

from src import config as app_config
from src.config import NOCTURNE_PALETTE
from src.orchestration.models import EventRecord, WorkerRecord

# How long an inline confirm ("Stop?", "Discard?") waits for its second click (decisions 13-14)
CONFIRM_MS = 3000


def open_folder(path: str) -> bool:
    """Opens a folder in Explorer if it exists (kept work's Open folder). Returns whether it did."""
    if not path or not os.path.isdir(path):
        return False
    os.startfile(path)  # noqa: S606 -- a folder the ledger names, opened for the user
    return True


def _plain(label: QLabel) -> QLabel:
    """Agent text is never guessed as HTML (decision 11a: Swarm cards stay plain text)."""
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def kept_line(entry: Dict[str, Any]) -> str:
    """"Kept: claim/run-0021/w-..., 3 commits not merged" (issue 11)."""
    commits = entry.get("commits")
    if commits is None:
        count = "commits not counted"
    else:
        count = f"{commits} commit{'s' if commits != 1 else ''} not merged"
    return f"Kept: {entry.get('branch') or '?'}, {count}"


# Role -> glyph, following the sample workers' convention. Falls back to a generic robot glyph
# for a role this hasn't seen before, rather than guessing.
_ROLE_ICONS = {
    "researcher": "🌐",
    "scout": "🔍",
    "reviewer": "🔍",
    "shell": "💻",
    "inspector": "💻",
    "author": "📝",
    "orchestrator": "✦",
}
_DEFAULT_ROLE_ICON = "🤖"


def _format_tokens(count: int) -> str:
    if count >= 1000:
        return f"{count / 1000:.1f}k"
    return str(count)


def _format_elapsed(started_at: Optional[str]) -> str:
    if not started_at:
        return "—"
    try:
        started = datetime.fromisoformat(started_at)
    except ValueError:
        return "—"
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    seconds = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _format_event_time(ts: Optional[str]) -> str:
    if not ts:
        return "--:--:--"
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return ts
    return parsed.strftime("%H:%M:%S")


# =====================================================================
# 1. SWARM VIEW & SUBAGENT CARDS
# =====================================================================

# Terminal statuses hide the terminate button and give the progress bar its resting color.
# Covers both the pre-#038-O1 WorkerStatus strings (COMPLETED/CANCELLED, still used by the demo
# path's _populate_sample_workers()) and the plan §2 WorkerState terminal set {CLOSED, STOPPED,
# FAILED} that worker.state.value now feeds in from the live ledger path.
_TERMINAL_STATUSES = ("COMPLETED", "CANCELLED", "FAILED", "CLOSED", "STOPPED")
_TERMINAL_BAR_COLORS = {
    "COMPLETED": "#7fc39a",
    "CLOSED": "#7fc39a",
    "FAILED": "#f2665c",
    "CANCELLED": "#dc7f74",
    "STOPPED": "#dc7f74",
}


class SwarmCard(QFrame):
    """
    Individual card displaying a delegated subagent worker:
    Role icon, name, worker ID, live status badge, command snippet,
    elapsed duration, and progress/token meter.
    """

    terminate_requested = pyqtSignal(str)
    # #038 O7 (decision 14): Discard confirmed for this worker's kept work
    discard_requested = pyqtSignal(str)

    def __init__(
        self,
        worker_id: str,
        name: str,
        icon: str,
        status: str,
        command: str,
        duration: str = "00:00",
        tokens_str: str = "0",
        progress_pct: float = 0.0,
        parent: Optional[QWidget] = None,
        turns: Optional[int] = None,
        max_turns: Optional[int] = None,
        last_tool: Optional[str] = None,
        task_ids: Optional[List[str]] = None,
        branch: Optional[str] = None,
    ):
        super().__init__(parent)
        self.worker_id = worker_id
        self.worker_name = name
        self.worker_icon = icon
        self.status = status.upper()
        self.command = command
        self.duration = duration
        self.tokens_str = tokens_str
        self.progress_pct = max(0.0, min(1.0, progress_pct))
        self.turns = turns
        self.max_turns = max_turns
        self.last_tool = last_tool
        self.task_ids = list(task_ids or [])
        self.branch = branch
        self.kept: Optional[Dict[str, Any]] = None
        # #038 O7: the inline confirms (a second click within CONFIRM_MS)
        self._confirming_stop = False
        self._confirming_discard = False
        self._stop_confirm_timer = QTimer(self)
        self._stop_confirm_timer.setSingleShot(True)
        self._stop_confirm_timer.setInterval(CONFIRM_MS)
        self._stop_confirm_timer.timeout.connect(self.cancel_stop_confirm)
        self._discard_confirm_timer = QTimer(self)
        self._discard_confirm_timer.setSingleShot(True)
        self._discard_confirm_timer.setInterval(CONFIRM_MS)
        self._discard_confirm_timer.timeout.connect(self.cancel_discard_confirm)

        self.setStyleSheet(
            "QFrame { background: rgba(18, 20, 32, 0.55); border: 1px solid rgba(145, 132, 217, 0.22); "
            "border-radius: 10px; } "
            "QFrame:hover { border-color: rgba(145, 132, 217, 0.45); }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        # Header: Icon + Name + ID + Status + Terminate button
        header = QHBoxLayout()
        header.setSpacing(8)

        icon_lbl = QLabel(self.worker_icon, self)
        icon_lbl.setStyleSheet("font-size: 11pt;")
        header.addWidget(icon_lbl)

        name_lbl = _plain(QLabel(self.worker_name, self))
        name_lbl.setStyleSheet("color: #f3f5fe; font-size: 9.5pt; font-family: 'Segoe UI'; font-weight: 600;")
        header.addWidget(name_lbl)

        id_lbl = _plain(QLabel(self.worker_id, self))
        id_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.38); font-size: 8pt; font-family: 'Segoe UI';")
        header.addWidget(id_lbl)

        header.addStretch()

        # Status badge
        self.status_lbl = _plain(QLabel(self))
        self._apply_status_style()
        header.addWidget(self.status_lbl)

        # Terminate button
        self.term_btn = QPushButton("×", self)
        self.term_btn.setFixedSize(18, 18)
        self.term_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.term_btn.setToolTip(f"Terminate {self.worker_id}")
        self.term_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: rgba(233, 233, 237, 0.35); "
            "font-size: 12pt; font-family: 'Segoe UI'; font-weight: 300; padding: 0; line-height: 18px; } "
            "QPushButton:hover { color: #dc7f74; background: rgba(220, 127, 116, 0.15); border-radius: 9px; }"
        )
        self.term_btn.clicked.connect(self._on_terminate)
        if self.status in _TERMINAL_STATUSES:
            self.term_btn.hide()
        header.addWidget(self.term_btn)

        layout.addLayout(header)

        # Monospace command snippet
        self.cmd_lbl = _plain(QLabel(self.command, self))
        self.cmd_lbl.setStyleSheet(
            "color: rgba(233, 233, 237, 0.65); font-family: ui-monospace, Consolas, monospace; "
            "font-size: 8pt; padding: 2px 0;"
        )
        self.cmd_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.cmd_lbl)

        # #038 O7 (decision 12): last tool, task ids and branch
        self.meta_lbl = _plain(QLabel("", self))
        self.meta_lbl.setWordWrap(True)
        self.meta_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.45); font-size: 7.5pt; font-family: 'Segoe UI';")
        self.meta_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.meta_lbl)

        # Telemetry footer: duration + progress meter + token count
        footer = QHBoxLayout()
        footer.setSpacing(10)

        self.dur_lbl = QLabel(self.duration, self)
        self.dur_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.4); font-size: 8pt; font-family: 'Segoe UI';")
        footer.addWidget(self.dur_lbl)

        # Vector-like progress bar
        self.bar = QProgressBar(self)
        self.bar.setFixedHeight(4)
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 100)
        self.bar.setValue(int(self.progress_pct * 100))
        chunk_color = _TERMINAL_BAR_COLORS.get(self.status, "#9184d9")
        self.bar.setStyleSheet(
            f"QProgressBar {{ background: rgba(233, 233, 237, 0.1); border: none; border-radius: 2px; }} "
            f"QProgressBar::chunk {{ background: {chunk_color}; border-radius: 2px; }}"
        )
        footer.addWidget(self.bar, 1)

        # #038 O7 (decision 12): turns out of the worker turn cap -- what the bar shows
        self.turns_lbl = _plain(QLabel("", self))
        self.turns_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.4); font-size: 8pt; font-family: 'Segoe UI';")
        footer.addWidget(self.turns_lbl)

        self.tok_lbl = _plain(QLabel(self.tokens_str, self))
        self.tok_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.4); font-size: 8pt; font-family: 'Segoe UI';")
        footer.addWidget(self.tok_lbl)

        layout.addLayout(footer)

        # #038 O7 (decision 14, issue 11): kept work of a terminal worker
        self.kept_frame = QWidget(self)
        kept_layout = QHBoxLayout(self.kept_frame)
        kept_layout.setContentsMargins(0, 2, 0, 0)
        kept_layout.setSpacing(8)
        self.kept_lbl = _plain(QLabel("", self.kept_frame))
        self.kept_lbl.setWordWrap(True)
        self.kept_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.kept_lbl.setStyleSheet("color: #fbbf24; font-size: 8pt; font-family: 'Segoe UI';")
        kept_layout.addWidget(self.kept_lbl, 1)
        small_btn = (
            "QPushButton { background: transparent; border: 1px solid rgba(233, 233, 237, 0.18); "
            "color: rgba(233, 233, 237, 0.75); border-radius: 5px; padding: 1px 8px; font-size: 7.5pt; "
            "font-family: 'Segoe UI'; } QPushButton:hover { background: rgba(233, 233, 237, 0.1); color: #ffffff; } "
            "QPushButton:disabled { color: rgba(233, 233, 237, 0.3); }"
        )
        self.open_folder_btn = QPushButton("Open folder", self.kept_frame)
        self.open_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_folder_btn.setStyleSheet(small_btn)
        self.open_folder_btn.clicked.connect(self._on_open_folder)
        kept_layout.addWidget(self.open_folder_btn)
        self.discard_btn = QPushButton("Discard", self.kept_frame)
        self.discard_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.discard_btn.setStyleSheet(small_btn)
        self.discard_btn.clicked.connect(self._on_discard)
        kept_layout.addWidget(self.discard_btn)
        self.kept_frame.hide()
        layout.addWidget(self.kept_frame)

        self._update_meta()

    def _apply_status_style(self):
        if self.status == "RUNNING":
            self.status_lbl.setText("● RUNNING")
            self.status_lbl.setStyleSheet(
                "color: #d2cefd; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(145, 132, 217, 0.2); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(145, 132, 217, 0.45);"
            )
        elif self.status == "COMPLETED":
            self.status_lbl.setText("✓ COMPLETED")
            self.status_lbl.setStyleSheet(
                "color: #7fc39a; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(127, 195, 154, 0.15); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(127, 195, 154, 0.35);"
            )
        elif self.status == "WAITING":
            self.status_lbl.setText("⏳ WAITING")
            self.status_lbl.setStyleSheet(
                "color: #fbbf24; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(251, 191, 36, 0.15); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(251, 191, 36, 0.35);"
            )
        elif self.status == "CANCELLED":
            self.status_lbl.setText("✕ CANCELLED")
            self.status_lbl.setStyleSheet(
                "color: #dc7f74; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(220, 127, 116, 0.15); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(220, 127, 116, 0.35);"
            )
        elif self.status == "FAILED":
            self.status_lbl.setText("⚠ FAILED")
            self.status_lbl.setStyleSheet(
                "color: #f2665c; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(242, 102, 92, 0.18); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(242, 102, 92, 0.45);"
            )
        # -- WorkerState values (#038 O1 step 2): the ledger's worker.state.value now flows here
        # (uppercased) instead of the old WorkerStatus.value, so every member needs its own badge
        # rather than falling through to the generic style below.
        elif self.status in ("STARTING",):
            self.status_lbl.setText("⏳ STARTING")
            self.status_lbl.setStyleSheet(
                "color: #fbbf24; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(251, 191, 36, 0.15); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(251, 191, 36, 0.35);"
            )
        elif self.status in ("WORKING", "CLOSING", "FINISHING"):
            self.status_lbl.setText(f"● {self.status}")
            self.status_lbl.setStyleSheet(
                "color: #d2cefd; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(145, 132, 217, 0.2); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(145, 132, 217, 0.45);"
            )
        elif self.status == "CLOSED":
            self.status_lbl.setText("✓ CLOSED")
            self.status_lbl.setStyleSheet(
                "color: #7fc39a; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(127, 195, 154, 0.15); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(127, 195, 154, 0.35);"
            )
        elif self.status == "INTERRUPTED":
            self.status_lbl.setText("⚠ INTERRUPTED")
            self.status_lbl.setStyleSheet(
                "color: #f2665c; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(242, 102, 92, 0.18); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(242, 102, 92, 0.45);"
            )
        elif self.status == "STOPPED":
            self.status_lbl.setText("✕ STOPPED")
            self.status_lbl.setStyleSheet(
                "color: #dc7f74; font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "letter-spacing: 0.08em; background: rgba(220, 127, 116, 0.15); padding: 2px 7px; "
                "border-radius: 5px; border: 1px solid rgba(220, 127, 116, 0.35);"
            )
        else:
            self.status_lbl.setText(self.status)
            self.status_lbl.setStyleSheet(
                "color: rgba(233, 233, 237, 0.5); font-size: 7.5pt; font-family: 'Segoe UI'; font-weight: 600; "
                "background: rgba(233, 233, 237, 0.08); padding: 2px 7px; border-radius: 5px;"
            )

    def set_status(self, new_status: str):
        self.status = new_status.upper()
        self._apply_status_style()
        if self.status in _TERMINAL_STATUSES:
            self.cancel_stop_confirm()
            self.term_btn.hide()
            chunk_color = _TERMINAL_BAR_COLORS.get(self.status, "#dc7f74")
            self.bar.setStyleSheet(
                f"QProgressBar {{ background: rgba(233, 233, 237, 0.1); border: none; border-radius: 2px; }} "
                f"QProgressBar::chunk {{ background: {chunk_color}; border-radius: 2px; }}"
            )

    @property
    def confirming_stop(self) -> bool:
        return self._confirming_stop

    @property
    def confirming_discard(self) -> bool:
        return self._confirming_discard

    def _on_terminate(self):
        """#038 O7 (decision 13): the first click asks "Stop?" for 3 s; a second click confirms.
        The card never sets its own state: it shows the ledger's once the stop lands."""
        if self._confirming_stop:
            self.cancel_stop_confirm()
            self.terminate_requested.emit(self.worker_id)
            return
        self._confirming_stop = True
        self.term_btn.setText("Stop?")
        self.term_btn.setFixedSize(46, 18)
        self._stop_confirm_timer.start()

    def cancel_stop_confirm(self):
        self._confirming_stop = False
        self._stop_confirm_timer.stop()
        self.term_btn.setText("×")
        self.term_btn.setFixedSize(18, 18)

    def _on_discard(self):
        """Decision 14: Discard asks "Discard?" for 3 s; a second click confirms."""
        if self._confirming_discard:
            self.cancel_discard_confirm()
            self.discard_requested.emit(self.worker_id)
            return
        self._confirming_discard = True
        self.discard_btn.setText("Discard?")
        self._discard_confirm_timer.start()

    def cancel_discard_confirm(self):
        self._confirming_discard = False
        self._discard_confirm_timer.stop()
        self.discard_btn.setText("Discard")

    def _on_open_folder(self):
        if self.kept and self.kept.get("path"):
            open_folder(self.kept["path"])

    def set_kept(self, entry: Optional[Dict[str, Any]]):
        """Decision 14: kept work as RunHost.kept_work lists it (or None: nothing kept)."""
        self.kept = dict(entry) if entry else None
        if not self.kept:
            self.cancel_discard_confirm()
            self.kept_frame.hide()
            return
        self.kept_lbl.setText(kept_line(self.kept))
        self.open_folder_btn.setEnabled(bool(self.kept.get("path_exists")) and bool(self.kept.get("path")))
        self.kept_frame.show()

    def _update_meta(self):
        bits = []
        if self.last_tool:
            bits.append(f"last tool: {self.last_tool}")
        if self.task_ids:
            bits.append(f"tasks: {', '.join(self.task_ids)}")
        if self.branch:
            bits.append(self.branch)
        self.meta_lbl.setText(" · ".join(bits))
        self.meta_lbl.setVisible(bool(bits))
        if self.turns is not None and self.max_turns:
            self.turns_lbl.setText(f"{self.turns}/{self.max_turns} turns")
            self.turns_lbl.show()
        else:
            self.turns_lbl.hide()

    def set_telemetry(
        self, command: str, duration: str, tokens_str: str, progress_pct: float, *,
        turns: Optional[int] = None, max_turns: Optional[int] = None, last_tool: Optional[str] = None,
        task_ids: Optional[List[str]] = None, branch: Optional[str] = None,
    ):
        """Live update for #038 Phase 2 wiring (SwarmView.on_worker_updated); #038 O7 adds the
        turns, last tool, task ids and branch."""
        self.command = command
        self.duration = duration
        self.tokens_str = tokens_str
        self.progress_pct = max(0.0, min(1.0, progress_pct))
        self.cmd_lbl.setText(self.command)
        self.dur_lbl.setText(self.duration)
        self.tok_lbl.setText(self.tokens_str)
        self.bar.setValue(int(self.progress_pct * 100))
        self.turns = turns if turns is not None else self.turns
        self.max_turns = max_turns if max_turns is not None else self.max_turns
        self.last_tool = last_tool if last_tool is not None else self.last_tool
        self.task_ids = list(task_ids) if task_ids is not None else self.task_ids
        self.branch = branch if branch is not None else self.branch
        self._update_meta()


def kept_all_line(entry: Dict[str, Any]) -> str:
    """Issue 20: one row of the Swarm tab's "Kept work" section --
    "run-0020 · worker 2 · claim/run-0020/w-run-0020-2 · 1 commit not merged", or, for a claim
    branch the ledger doesn't know, "run-0099 · unknown · claim/run-0099/w-... · not in the ledger"."""
    branch = entry.get("branch") or "?"
    if not entry.get("known"):
        parts = [entry.get("run_id"), "unknown", branch, "not in the ledger"]
        return " · ".join(p for p in parts if p)
    commits = entry.get("commits")
    if commits is None:
        count = "commits not counted"
    else:
        count = f"{commits} commit{'s' if commits != 1 else ''} not merged"
    parts = [entry.get("run_id") or "?", entry.get("name") or entry.get("worker_id") or "?", branch, count]
    if not entry.get("discardable"):
        parts.append(f"worker {entry.get('state') or '?'}")
    return " · ".join(parts)


class KeptWorkRow(QFrame):
    """Issue 20: one claim in the Swarm tab's "Kept work" section, with Open folder and an
    inline-confirmed Discard (as on the cards). A claim the ledger doesn't know, or whose worker
    isn't in a terminal state, has no Discard: `RunHost.discard_kept_work` would refuse it."""

    discard_requested = pyqtSignal(str, str)  # run id, worker id

    def __init__(self, entry: Dict[str, Any], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.entry = dict(entry)
        self._confirming_discard = False
        self._discard_confirm_timer = QTimer(self)
        self._discard_confirm_timer.setSingleShot(True)
        self._discard_confirm_timer.setInterval(CONFIRM_MS)
        self._discard_confirm_timer.timeout.connect(self.cancel_discard_confirm)
        self.setStyleSheet("QFrame { background: transparent; border: none; }")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(8)
        self.label = _plain(QLabel(kept_all_line(self.entry), self))
        self.label.setWordWrap(True)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        color = "#fbbf24" if self.entry.get("known") else "rgba(233, 233, 237, 0.55)"
        self.label.setStyleSheet(f"color: {color}; font-size: 8pt; font-family: 'Segoe UI';")
        layout.addWidget(self.label, 1)
        small_btn = (
            "QPushButton { background: transparent; border: 1px solid rgba(233, 233, 237, 0.18); "
            "color: rgba(233, 233, 237, 0.75); border-radius: 5px; padding: 1px 8px; font-size: 7.5pt; "
            "font-family: 'Segoe UI'; } QPushButton:hover { background: rgba(233, 233, 237, 0.1); color: #ffffff; } "
            "QPushButton:disabled { color: rgba(233, 233, 237, 0.3); }"
        )
        self.open_folder_btn = QPushButton("Open folder", self)
        self.open_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_folder_btn.setStyleSheet(small_btn)
        self.open_folder_btn.setEnabled(bool(self.entry.get("path_exists")) and bool(self.entry.get("path")))
        self.open_folder_btn.clicked.connect(self._on_open_folder)
        layout.addWidget(self.open_folder_btn)
        self.discard_btn = QPushButton("Discard", self)
        self.discard_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.discard_btn.setStyleSheet(small_btn)
        self.discard_btn.clicked.connect(self._on_discard)
        self.discard_btn.setVisible(bool(self.entry.get("discardable")))
        layout.addWidget(self.discard_btn)

    @property
    def confirming_discard(self) -> bool:
        return self._confirming_discard

    def _on_open_folder(self):
        if self.entry.get("path"):
            open_folder(self.entry["path"])

    def _on_discard(self):
        """Discard asks "Discard?" for 3 s; a second click confirms."""
        if not self.entry.get("discardable"):
            return
        if self._confirming_discard:
            self.cancel_discard_confirm()
            self.discard_requested.emit(self.entry.get("run_id") or "", self.entry.get("worker_id") or "")
            return
        self._confirming_discard = True
        self.discard_btn.setText("Discard?")
        self._discard_confirm_timer.start()

    def cancel_discard_confirm(self):
        self._confirming_discard = False
        self._discard_confirm_timer.stop()
        self.discard_btn.setText("Discard")


class SwarmView(QWidget):
    """
    Subagent Swarm Panel (Turn 6b).
    Displays a scrollable list of active, waiting, and completed subagents
    with live resource metrics and task previews.
    """

    worker_terminated = pyqtSignal(str)
    # #038 O7 (decision 14): Discard of a worker's kept work, confirmed on its card
    kept_discard_requested = pyqtSignal(str)
    # Issue 20: Discard confirmed in the "Kept work" section -- (run id, worker id), any run
    kept_all_discard_requested = pyqtSignal(str, str)

    def __init__(self, parent: Optional[QWidget] = None, demo: bool = False):
        super().__init__(parent)
        self.demo = demo
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        # Scroll area for cards
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; } "
            "QScrollBar:vertical { width: 6px; background: transparent; margin: 2px; } "
            "QScrollBar::handle:vertical { background: rgba(233, 233, 237, 0.2); border-radius: 3px; } "
            "QScrollBar::handle:vertical:hover { background: rgba(145, 132, 217, 0.5); } "
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }"
        )

        self.cards_container = QWidget(scroll)
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(10)
        # Issue 20: kept work across runs, under the cards; hidden while there is none
        self.kept_section = QFrame(self.cards_container)
        self.kept_section.setObjectName("keptSection")
        self.kept_section.setStyleSheet(
            "QFrame#keptSection { background: rgba(18, 20, 32, 0.45); "
            "border: 1px solid rgba(251, 191, 36, 0.25); border-radius: 10px; }"
        )
        kept_layout = QVBoxLayout(self.kept_section)
        kept_layout.setContentsMargins(12, 8, 12, 8)
        kept_layout.setSpacing(4)
        self.kept_title = QLabel("Kept work", self.kept_section)
        self.kept_title.setStyleSheet(
            "color: #f3f5fe; font-size: 9pt; font-family: 'Segoe UI'; font-weight: 600; border: none;"
        )
        kept_layout.addWidget(self.kept_title)
        self.kept_rows_layout = QVBoxLayout()
        self.kept_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.kept_rows_layout.setSpacing(2)
        kept_layout.addLayout(self.kept_rows_layout)
        self.kept_section.hide()
        self.cards_layout.addWidget(self.kept_section)
        self.kept_rows: List[KeptWorkRow] = []
        self._kept_all: List[Dict[str, Any]] = []
        self._attached_run_id: Optional[str] = None

        self.cards_layout.addStretch()
        scroll.setWidget(self.cards_container)

        layout.addWidget(scroll, 1)

        # Footer info line
        footer = QHBoxLayout()
        footer.setContentsMargins(2, 4, 2, 0)
        self.footer_lbl = QLabel("Telemetry at 2 Hz · POST /orchestration/subagent", self)
        self.footer_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.38); font-size: 8pt; font-family: 'Segoe UI';")
        footer.addWidget(self.footer_lbl)
        footer.addStretch()
        layout.addLayout(footer)

        self.cards: Dict[str, SwarmCard] = {}

        # Populate reference subagents from Turn 6b (screenshots/demo only -- #038 Phase 2 moved
        # this off the live path; a real run's workers arrive via on_worker_added() from state.py)
        if demo:
            self._populate_sample_workers()

    def add_worker(
        self,
        worker_id: str,
        name: str,
        icon: str,
        status: str,
        command: str,
        duration: str = "00:00",
        tokens_str: str = "0",
        progress_pct: float = 0.0,
        **extra: Any,
    ) -> SwarmCard:
        card = SwarmCard(
            worker_id=worker_id,
            name=name,
            icon=icon,
            status=status,
            command=command,
            duration=duration,
            tokens_str=tokens_str,
            progress_pct=progress_pct,
            parent=self.cards_container,
            **extra,
        )
        card.terminate_requested.connect(self._on_card_terminated)
        card.discard_requested.connect(self.kept_discard_requested.emit)
        self.cards[worker_id] = card
        # Insert after the other cards, before the "Kept work" section and the stretch
        idx = max(0, self.cards_layout.indexOf(self.kept_section))
        self.cards_layout.insertWidget(idx, card)
        self._render_kept_all()
        return card

    def terminate_worker(self, worker_id: str):
        if worker_id in self.cards:
            self._on_card_terminated(worker_id)

    def _on_card_terminated(self, worker_id: str):
        """#038 O7: on the live path the dashboard stops the worker and the card shows the
        ledger's state when it lands; the demo, which has no ledger, shows it cancelled itself."""
        if self.demo and worker_id in self.cards:
            self.cards[worker_id].set_status("CANCELLED")
        self.worker_terminated.emit(worker_id)

    def set_kept_work(self, entries: List[Dict[str, Any]]):
        """Decision 14: RunHost.kept_work's list; every card not in it shows nothing kept."""
        by_worker = {e.get("worker_id"): e for e in entries or []}
        for worker_id, card in self.cards.items():
            card.set_kept(by_worker.get(worker_id))
        self._render_kept_all()

    def set_kept_work_all(self, entries: List[Dict[str, Any]], attached_run_id: Optional[str] = None):
        """Issue 20: RunHost.kept_work_all's list. A claim a card shows is on that card only
        (decision 14; see `kept_section_entries`); every other claim -- earlier runs', a
        non-terminal worker's in an ended run, and branches the ledger doesn't know -- is a
        row here. The section hides while it's empty. The attached run comes from the dashboard's
        attach (`set_attached_run`), not from the fetch; `attached_run_id`, when given, sets it
        too."""
        self._kept_all = [dict(e) for e in entries or []]
        if attached_run_id is not None:
            self._attached_run_id = attached_run_id
        self._render_kept_all()

    def set_attached_run(self, run_id: Optional[str]):
        """Review nit N4: the run whose workers have the cards, set by the dashboard when it
        attaches to a run (None when it shows none), so the section never judges the cards
        against the run of an older kept_work_all fetch."""
        self._attached_run_id = run_id
        self._render_kept_all()

    def _card_shows(self, entry: Dict[str, Any]) -> bool:
        """Review nit N5: whether a card shows this claim as kept. A card is its worker's, and
        shows what `RunHost.kept_work` lists for it: the claim of a worker in a terminal state
        (kept_work_all's known, discardable entries). Its worker id `w-<run>-<n>` names the run,
        so a claim of another run or a branch the ledger doesn't know is never a card's. A
        non-terminal worker's claim (in an ended run) is on no card: the section lists it."""
        run_id, worker_id = entry.get("run_id"), entry.get("worker_id")
        card = self.cards.get(worker_id) if worker_id else None
        if card is None or not run_id or not str(worker_id).startswith(f"w-{run_id}-"):
            return False
        if self._attached_run_id is not None and run_id != self._attached_run_id:
            return False
        kept = getattr(card, "kept", None)
        if kept and kept.get("branch") == entry.get("branch"):
            return True
        return bool(entry.get("known")) and bool(entry.get("discardable"))

    def kept_section_entries(self) -> List[Dict[str, Any]]:
        """The claims the section lists now: all of them but those a card shows."""
        return [e for e in self._kept_all if not self._card_shows(e)]

    def _render_kept_all(self):
        entries = self.kept_section_entries()
        if [row.entry for row in self.kept_rows] != entries:
            for row in self.kept_rows:
                self.kept_rows_layout.removeWidget(row)
                row.deleteLater()
            self.kept_rows = []
            for entry in entries:
                row = KeptWorkRow(entry, self.kept_section)
                row.discard_requested.connect(self.kept_all_discard_requested.emit)
                self.kept_rows_layout.addWidget(row)
                self.kept_rows.append(row)
            self.kept_title.setText(f"Kept work ({len(entries)})" if entries else "Kept work")
        self.kept_section.setVisible(bool(entries))

    def get_running_count(self) -> int:
        return sum(1 for c in self.cards.values() if c.status == "RUNNING")

    # -- Live wiring (#038 Phase 2): fed by src.orchestration.state.OrchestrationState --------

    @staticmethod
    def _telemetry(worker: WorkerRecord) -> Dict[str, Any]:
        """#038 O7 (decision 12): what the card shows, from the ledger's record. The bar is the
        worker's turns out of OrchestrationConfig.worker_max_turns (plan Q12's cap)."""
        max_turns = int(app_config.ORCHESTRATION_CONFIG.worker_max_turns or 0)
        turns = int(worker.turns or 0)
        return dict(
            command=worker.current_query,
            duration=_format_elapsed(worker.started_at),
            tokens_str=_format_tokens(worker.tokens),
            progress_pct=(turns / max_turns) if max_turns > 0 else 0.0,
            turns=turns,
            max_turns=max_turns or None,
            last_tool=worker.last_tool or "",
            task_ids=list(worker.task_ids or []),
            branch=worker.branch or "",
        )

    def _card_kwargs(self, worker: WorkerRecord) -> Dict[str, Any]:
        return dict(
            worker_id=worker.worker_id,
            name=worker.name,
            icon=_ROLE_ICONS.get(worker.role, _DEFAULT_ROLE_ICON),
            status=worker.state.value,
            **self._telemetry(worker),
        )

    def on_worker_added(self, worker: WorkerRecord):
        if worker.worker_id in self.cards:
            self.on_worker_updated(worker)
            return
        self.add_worker(**self._card_kwargs(worker))

    def on_worker_updated(self, worker: WorkerRecord):
        card = self.cards.get(worker.worker_id)
        if card is None:
            self.on_worker_added(worker)
            return
        card.set_status(worker.state.value)
        card.set_telemetry(**self._telemetry(worker))

    def on_worker_removed(self, worker_id: str):
        card = self.cards.pop(worker_id, None)
        if card is not None:
            self.cards_layout.removeWidget(card)
            card.deleteLater()
            self._render_kept_all()

    def clear(self):
        """Removes every rendered card, e.g. when attach() switches to a different run -- state.py
        resets its own bookkeeping on attach, but nothing tells a widget to drop what it already
        drew for the previous run without this (#038 Phase 2 review)."""
        for card in list(self.cards.values()):
            self.cards_layout.removeWidget(card)
            card.deleteLater()
        self.cards = {}
        # A new run is being attached: the dashboard names it (set_attached_run) right after
        self._attached_run_id = None
        self._render_kept_all()

    def _populate_sample_workers(self):
        self.add_worker(
            worker_id="worker-892",
            name="Web Researcher",
            icon="🌐",
            status="RUNNING",
            command='fetch codec@0.4.0 CHANGELOG.md → grep "decodeFrame"',
            duration="00:12",
            tokens_str="8.1k",
            progress_pct=0.26,
        )
        self.add_worker(
            worker_id="worker-893",
            name="Editor Scout",
            icon="🔍",
            status="RUNNING",
            command='POST /highlight {"x":296,"y":210,"w":330,"h":26}',
            duration="00:19",
            tokens_str="3.6k",
            progress_pct=0.12,
        )
        self.add_worker(
            worker_id="worker-891",
            name="Shell Inspector",
            icon="💻",
            status="COMPLETED",
            command="npm run build 2>&1 | tail -40 → 1 error",
            duration="01:42",
            tokens_str="12.4k",
            progress_pct=0.44,
        )
        self.add_worker(
            worker_id="worker-894",
            name="Patch Author",
            icon="📝",
            status="WAITING",
            command="blocked on step 4 · sandboxes/worker-894",
            duration="—",
            tokens_str="0",
            progress_pct=0.0,
        )


# =====================================================================
# 2. WORK LOG VIEW & FILTERING
# =====================================================================

class WorkLogEntry(QWidget):
    """
    Individual event row in the orchestrator Work Log.
    Displays timestamp, event badge (thinking, plan, tool, decision),
    and narrative explanation or terminal command block.
    """

    def __init__(
        self,
        timestamp: str,
        category: str,
        title: str,
        body: str = "",
        status_text: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.timestamp = timestamp
        self.category = category.lower()  # thinking, plan, tool, decision
        self.title = title
        self.body = body
        self.status_text = status_text

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(12)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        # Monospace timestamp
        ts_lbl = QLabel(self.timestamp, self)
        ts_lbl.setTextFormat(Qt.TextFormat.PlainText)
        ts_lbl.setFixedWidth(54)
        ts_lbl.setStyleSheet(
            "color: rgba(233, 233, 237, 0.32); font-family: ui-monospace, Consolas, monospace; "
            "font-size: 8pt; padding-top: 1px;"
        )
        layout.addWidget(ts_lbl)

        # Content column
        content = QWidget(self)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(4)

        # Category title row
        title_row = QHBoxLayout()
        title_row.setSpacing(6)

        icon_str = self._get_category_icon()
        cat_lbl = QLabel(f"{icon_str} {self.title}", content)
        # O7 review (decision 11a's rule): an entry's title, status and body can carry agent text;
        # never let Qt guess HTML from it.
        cat_lbl.setTextFormat(Qt.TextFormat.PlainText)
        cat_color = self._get_category_color()
        cat_lbl.setStyleSheet(f"color: {cat_color}; font-size: 8.5pt; font-family: 'Segoe UI'; font-weight: 600;")
        title_row.addWidget(cat_lbl)

        if self.status_text:
            title_row.addStretch()
            status_lbl = QLabel(self.status_text, content)
            status_lbl.setTextFormat(Qt.TextFormat.PlainText)
            stat_color = "#7fc39a" if "200" in self.status_text or "exit 0" in self.status_text else "#e8a79f"
            status_lbl.setStyleSheet(f"color: {stat_color}; font-size: 8pt; font-family: 'Segoe UI'; font-weight: 500;")
            title_row.addWidget(status_lbl)

        title_row.addStretch()
        content_layout.addLayout(title_row)

        # Narrative body or payload card
        if self.body:
            if self.category == "tool":
                # Monospace shell box
                box = QFrame(content)
                box.setStyleSheet(
                    "background: rgba(11, 13, 20, 0.65); border: 1px solid rgba(233, 233, 237, 0.10); "
                    "border-radius: 6px; padding: 6px 10px;"
                )
                box_layout = QVBoxLayout(box)
                box_layout.setContentsMargins(2, 2, 2, 2)
                body_lbl = QLabel(self.body, box)
                body_lbl.setTextFormat(Qt.TextFormat.PlainText)
                body_lbl.setWordWrap(True)
                body_lbl.setStyleSheet(
                    "color: rgba(233, 233, 237, 0.7); font-family: ui-monospace, Consolas, monospace; font-size: 8pt;"
                )
                body_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                box_layout.addWidget(body_lbl)
                content_layout.addWidget(box)
            else:
                body_lbl = QLabel(self.body, content)
                body_lbl.setTextFormat(Qt.TextFormat.PlainText)
                body_lbl.setWordWrap(True)
                body_lbl.setStyleSheet(
                    "color: rgba(233, 233, 237, 0.68); font-size: 8.5pt; font-family: 'Segoe UI'; line-height: 1.45;"
                )
                body_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                content_layout.addWidget(body_lbl)

        layout.addWidget(content, 1)

    def _get_category_icon(self) -> str:
        if self.category == "thinking":
            return "🧠"
        elif self.category == "plan":
            return "📋"
        elif self.category == "tool":
            return "⌨"
        elif self.category == "decision":
            return "🚫"
        elif self.category in ("prompt", "turn", "frontline"):
            return "💬"
        return "✦"

    def _get_category_color(self) -> str:
        if self.category == "thinking":
            return "#d2cefd"
        elif self.category == "plan":
            return "#9184d9"
        elif self.category == "tool":
            return "#b2b6ca"
        elif self.category == "decision":
            return "#fbbf24"
        elif self.category in ("prompt", "turn", "frontline"):
            return "#7dd3fc"
        return "#e9e9ed"

    def matches_filter(self, filter_name: str) -> bool:
        fn = filter_name.lower()
        if fn == "all":
            return True
        if fn == "thinking":
            return self.category == "thinking"
        if fn == "plan":
            return self.category == "plan"
        if fn in ("tools", "tool"):
            return self.category == "tool"
        if fn in ("prompts", "prompt", "frontline"):
            return self.category in ("prompt", "turn", "frontline")
        return True


class WorkLogView(QWidget):
    """
    Work Log Panel (Turn 6b).
    Live stream of orchestrator decision events, reasoning, plan revisions,
    and raw tool results, filterable by All, Prompts, Thinking, Plan, and Tools.
    """

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        demo: bool = False,
        conversation_store: Optional[Any] = None,
        runs_root: Optional[Any] = None,
    ):
        super().__init__(parent)
        self.demo = demo
        self.conversation_store = None if demo else conversation_store
        self.runs_root = (
            runs_root
            if runs_root is not None
            else getattr(self.conversation_store, "runs_root", None)
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(10)

        # Filter bar
        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(6)

        self.current_filter = "All"
        self.filter_buttons: Dict[str, QPushButton] = {}

        for name in ("All", "Prompts", "Thinking", "Plan", "Tools"):
            btn = QPushButton(name, self)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda checked, n=name: self.set_filter(n))
            self.filter_buttons[name] = btn
            filter_bar.addWidget(btn)

        filter_bar.addStretch()

        self.count_lbl = QLabel(self)
        self.count_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.38); font-size: 8pt; font-family: 'Segoe UI';")
        filter_bar.addWidget(self.count_lbl)

        layout.addLayout(filter_bar)

        # Hairline
        sep = QFrame(self)
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: rgba(233, 233, 237, 0.10);")
        layout.addWidget(sep)

        # Scroll area for events
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; } "
            "QScrollBar:vertical { width: 6px; background: transparent; margin: 2px; } "
            "QScrollBar::handle:vertical { background: rgba(233, 233, 237, 0.2); border-radius: 3px; } "
            "QScrollBar::handle:vertical:hover { background: rgba(145, 132, 217, 0.5); } "
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }"
        )

        self.events_container = QWidget(scroll)
        self.events_layout = QVBoxLayout(self.events_container)
        self.events_layout.setContentsMargins(0, 4, 0, 4)
        self.events_layout.setSpacing(12)
        self.events_layout.addStretch()
        scroll.setWidget(self.events_container)

        layout.addWidget(scroll, 1)

        # Footer
        footer = QHBoxLayout()
        footer.setContentsMargins(2, 4, 2, 0)
        self.mirror_lbl = QLabel("mirrors transcripts\\2026-09-19.jsonl", self)
        self.mirror_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.38); font-size: 8pt; font-family: 'Segoe UI';")
        footer.addWidget(self.mirror_lbl)
        footer.addStretch()
        layout.addLayout(footer)

        self.entries: List[WorkLogEntry] = []

        # Populate sample log entries from Turn 6b (screenshots/demo only -- #038 Phase 2 moved
        # this off the live path; real entries arrive via on_work_log_added() from state.py)
        if demo:
            self._populate_sample_logs()
        self.set_filter("All")

    def add_entry(
        self,
        timestamp: str,
        category: str,
        title: str,
        body: str = "",
        status_text: Optional[str] = None,
    ) -> WorkLogEntry:
        entry = WorkLogEntry(timestamp, category, title, body, status_text, self.events_container)
        self.entries.append(entry)
        idx = max(0, self.events_layout.count() - 1)
        self.events_layout.insertWidget(idx, entry)
        self._update_counts()
        return entry

    def set_filter(self, filter_name: str):
        self.current_filter = filter_name

        # Update button styles
        for name, btn in self.filter_buttons.items():
            if name == filter_name:
                btn.setStyleSheet(
                    "QPushButton { background: rgba(145, 132, 217, 0.2); border: 1px solid rgba(145, 132, 217, 0.45); "
                    "color: #f3f5fe; border-radius: 11px; padding: 2px 10px; font-size: 8pt; font-family: 'Segoe UI'; "
                    "font-weight: 600; }"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { background: transparent; border: 1px solid rgba(233, 233, 237, 0.12); "
                    "color: rgba(233, 233, 237, 0.5); border-radius: 11px; padding: 2px 10px; font-size: 8pt; "
                    "font-family: 'Segoe UI'; } "
                    "QPushButton:hover { color: #e9e9ed; border-color: rgba(233, 233, 237, 0.25); }"
                )

        # Filter visibility of entries
        visible_count = 0
        for entry in self.entries:
            matches = entry.matches_filter(filter_name)
            entry.setVisible(matches)
            if matches:
                visible_count += 1

        self.count_lbl.setText(f"{visible_count} entries · live")

    def _update_counts(self):
        self.set_filter(self.current_filter)

    # -- Daily Transcripts & Live Prompt-Bar Wiring ---------------------------

    @staticmethod
    def _call_is_day_imported(
        store: Any,
        day: str,
        transcripts_dir: Optional[str],
        runs_root: Optional[Any],
    ) -> bool:
        fn = store.is_day_imported
        kwargs: Dict[str, Any] = {}
        if runs_root is not None:
            kwargs["runs_root"] = runs_root
        try:
            return bool(fn(day, transcripts_dir, **kwargs))
        except TypeError:
            try:
                return bool(fn(day, **kwargs))
            except TypeError:
                return bool(fn(day))

    @staticmethod
    def _call_frontline_turns(
        store: Any,
        day: str,
        runs_root: Optional[Any],
    ) -> List[Dict[str, Any]]:
        fn = store.frontline_turns
        if runs_root is not None:
            try:
                return list(fn(day, runs_root=runs_root))
            except TypeError:
                return list(fn(day))
        return list(fn(day))

    def load_daily_transcripts(
        self,
        date_str: Optional[str] = None,
        transcripts_dir: Optional[str] = None,
        runs_root: Optional[Any] = None,
    ):
        """
        Loads frontline prompt-bar turns for the day from the conversation store when imported,
        or falls back to %LOCALAPPDATA%\\ShadowCursor\\transcripts\\<date>.jsonl, and appends them
        to the Work Log feed.
        """
        import time
        from src.transcript import read_daily_transcript, local_day
        if date_str is None:
            date_str = local_day(time.time())

        store = self.conversation_store
        if store is None:
            self.mirror_lbl.setText(f"mirrors transcripts\\{date_str}.jsonl")
            turns = read_daily_transcript(date_str=date_str, transcripts_dir=transcripts_dir)
            for t in turns:
                self.add_prompt_turn(t)
            return

        effective_runs_root = (
            runs_root
            if runs_root is not None
            else (
                self.runs_root
                if self.runs_root is not None
                else getattr(store, "runs_root", None)
            )
        )
        effective_transcripts_dir = (
            transcripts_dir
            if transcripts_dir is not None
            else getattr(getattr(store, "config", None), "transcripts_dir", None)
        )

        turns: Optional[List[Dict[str, Any]]] = None
        try:
            if self._call_is_day_imported(
                store, date_str, effective_transcripts_dir, effective_runs_root
            ):
                turns = self._call_frontline_turns(store, date_str, effective_runs_root)
        except Exception:
            turns = None

        if turns is not None:
            self.mirror_lbl.setText(f"frontline turns · {date_str} · conversation store")
        else:
            self.mirror_lbl.setText(
                f"frontline turns · {date_str} · transcripts\\{date_str}.jsonl"
            )
            turns = read_daily_transcript(
                date_str=date_str,
                transcripts_dir=effective_transcripts_dir,
            )

        for t in turns:
            self.add_prompt_turn(t)

    def add_prompt_turn(self, turn: Dict[str, Any]) -> Optional[WorkLogEntry]:
        """Renders one prompt-bar turn dictionary into a WorkLogEntry."""
        raw_ts = turn.get("submitted_at") or ""
        ts = _format_event_time(raw_ts) if isinstance(raw_ts, str) else str(raw_ts)

        engine = turn.get("engine", "frontline")
        model = turn.get("model", "")
        prompt = turn.get("prompt", "")
        outcome = turn.get("outcome", "answered")
        duration = turn.get("duration_sec")
        error = turn.get("error")

        engine_tag = f"[{engine}]" if not model else f"[{engine} · {model.split('/')[-1]}]"
        title = f"{engine_tag} {prompt}"

        status_parts = [outcome]
        if duration is not None:
            status_parts.append(f"{float(duration):.1f}s")
        status_text = " · ".join(status_parts)
        if error:
            status_text = f"error: {str(error)[:30]}"

        body = turn.get("display_text") or turn.get("reply") or ""
        return self.add_entry(
            timestamp=ts,
            category="prompt",
            title=title,
            body=body,
            status_text=status_text,
        )

    # -- Live wiring (#038 Phase 2): fed by src.orchestration.state.OrchestrationState --------

    def on_work_log_added(self, event: EventRecord):
        suffix_bits = [b for b in (event.task_id, event.worker_id) if b]
        title = event.text if not suffix_bits else f"{event.text} ({', '.join(suffix_bits)})"
        self.add_entry(
            timestamp=_format_event_time(event.ts),
            category=event.category,
            title=title,
        )

    def clear(self):
        """Removes every rendered entry, e.g. when attach() switches to a different run (#038
        Phase 2 review) -- see SwarmView.clear() for why this can't just rely on state.py."""
        for entry in list(self.entries):
            self.events_layout.removeWidget(entry)
            entry.deleteLater()
        self.entries = []
        self._update_counts()

    def _populate_sample_logs(self):
        self.add_entry(
            timestamp="14:02:08",
            category="thinking",
            title="thinking",
            body="Build failure, one error, TypeScript. Cheapest read is the log itself before touching the tree — spawn a shell worker, don't guess.",
        )
        self.add_entry(
            timestamp="14:02:11",
            category="plan",
            title="plan posted · 5 steps",
            body="1 read log · 2 reproduce in worktree · 3 locate import · 4 apply fix · 5 re-run build",
        )
        self.add_entry(
            timestamp="14:02:49",
            category="tool",
            title="shell · npm run build 2>&1 | tail -40",
            body="npm run build 2>&1 | tail -40",
            status_text="exit 1",
        )
        self.add_entry(
            timestamp="14:03:02",
            category="decision",
            title="decided against",
            body="Downgrading codec to 0.3.9 would clear the error, but the user forbade package.json edits and it reverts a deliberate upgrade. Patch the import instead.",
        )
        self.add_entry(
            timestamp="14:03:41",
            category="plan",
            title="plan revised · step inserted",
            body='Hermes reports three moved exports, not one. Inserting "check the upstream changelog" as step 4 so the patch covers all of them — progress on steps 1–3 is kept.',
        )
        self.add_entry(
            timestamp="14:04:16",
            category="tool",
            title="shadow-cursor · highlight",
            body='POST /highlight {"x":296,"y":210,"w":330,"h":26,"label":"broken import"}',
            status_text="200 OK",
        )


# =====================================================================
# 3. VISION VIEW (DESKTOP PERCEPTION VIEWPORT)
# =====================================================================

class VisionCanvas(QWidget):
    """
    Miniature visual perception viewport.
    Paints dark background, fine coordinate grid dots, simulated window frames,
    target highlight boxes, coordinate crosshairs, and live scaled telemetry.
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setMinimumHeight(240)
        self.highlights: List[Dict[str, Any]] = [
            {"name": "OBS Settings", "rect": QRectF(40, 30, 140, 50), "color": QColor(145, 132, 217)},
            {"name": "Target Line", "rect": QRectF(110, 110, 180, 24), "color": QColor(127, 195, 154)},
        ]

    def set_highlights(self, highlights: List[Dict[str, Any]]):
        self.highlights = highlights
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()

        # Dark viewport fill
        painter.setBrush(QBrush(QColor(11, 13, 20)))
        painter.setPen(QPen(QColor(233, 233, 237, 25), 1))
        painter.drawRoundedRect(QRectF(0, 0, w, h), 10, 10)

        # Draw subtle coordinate grid dots
        dot_pen = QPen(QColor(233, 233, 237, 18), 1.5)
        painter.setPen(dot_pen)
        step = 24
        for x in range(step, w - 8, step):
            for y in range(step, h - 8, step):
                painter.drawPoint(x, y)

        # Draw mock desktop application windows
        mock_win1 = QRectF(25, 20, w * 0.58, h * 0.72)
        painter.setBrush(QBrush(QColor(18, 20, 32, 160)))
        painter.setPen(QPen(QColor(233, 233, 237, 30), 1))
        painter.drawRoundedRect(mock_win1, 6, 6)

        mock_win2 = QRectF(w * 0.62, 30, w * 0.32, h * 0.64)
        painter.drawRoundedRect(mock_win2, 6, 6)

        # Draw visual highlight boxes
        for hl in self.highlights:
            rect: QRectF = hl["rect"]
            col: QColor = hl.get("color", QColor(145, 132, 217))
            name: str = hl.get("name", "")

            # Fill & outline
            fill_col = QColor(col.red(), col.green(), col.blue(), 35)
            painter.setBrush(QBrush(fill_col))
            painter.setPen(QPen(col, 1.6))
            painter.drawRoundedRect(rect, 4, 4)

            # Label badge
            if name:
                painter.setFont(QFont("Segoe UI", 7, QFont.Weight.DemiBold.value))
                painter.setBrush(QBrush(QColor(11, 13, 20, 210)))
                painter.setPen(QPen(col, 1))
                tag_rect = QRectF(rect.x() + 3, rect.y() + 2, len(name) * 5.8 + 8, 14)
                painter.drawRoundedRect(tag_rect, 3, 3)
                painter.setPen(QColor(243, 245, 254))
                painter.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, name)

        # Target crosshair
        ch_x = w * 0.42
        ch_y = h * 0.55
        ch_pen = QPen(QColor(145, 132, 217, 180), 1.2, Qt.PenStyle.DashLine)
        painter.setPen(ch_pen)
        painter.drawLine(QPointF(ch_x - 12, ch_y), QPointF(ch_x + 12, ch_y))
        painter.drawLine(QPointF(ch_x, ch_y - 12), QPointF(ch_x, ch_y + 12))

        # Bottom corner viewport info
        painter.setFont(QFont("Segoe UI", 8))
        painter.setPen(QColor(233, 233, 237, 90))
        painter.drawText(12, int(h - 10), "Live Scaled View (1280×800) · Aspect 16:10")


class VisionView(QWidget):
    """
    Visual Perception Panel (Turn 6b).
    Real-time miniature screen preview with coordinate grid, bounding box
    highlights, coordinates chip, and clamp status indicator.
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        # Top bar: Coordinates + Clamped badge
        top_row = QHBoxLayout()
        top_row.setSpacing(8)

        self.coords_lbl = QLabel("Target Focus: (x: 296, y: 210, w: 330, h: 26)", self)
        self.coords_lbl.setStyleSheet(
            "color: #f3f5fe; font-size: 8.5pt; font-family: ui-monospace, Consolas, monospace; font-weight: 500;"
        )
        top_row.addWidget(self.coords_lbl)

        top_row.addStretch()

        self.clamped_badge = QLabel("Clamped ✅", self)
        self.clamped_badge.setStyleSheet(
            "color: #7fc39a; font-size: 8pt; font-family: 'Segoe UI'; font-weight: 600; "
            "background: rgba(127, 195, 154, 0.15); border: 1px solid rgba(127, 195, 154, 0.35); "
            "padding: 1px 7px; border-radius: 5px;"
        )
        top_row.addWidget(self.clamped_badge)

        layout.addLayout(top_row)

        # Canvas
        self.canvas = VisionCanvas(self)
        layout.addWidget(self.canvas, 1)

        # Bottom status
        bot_row = QHBoxLayout()
        bot_row.setContentsMargins(2, 2, 2, 0)
        status_lbl = QLabel("Virtual Screen: 1920×1080 · Capture Freshness: 0.4s ago", self)
        status_lbl.setStyleSheet("color: rgba(233, 233, 237, 0.38); font-size: 8pt; font-family: 'Segoe UI';")
        bot_row.addWidget(status_lbl)
        bot_row.addStretch()
        layout.addLayout(bot_row)
