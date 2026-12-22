"""Shared data structures and constants for `MiddlemanTurns` and its collaborators.

Thread-neutral data definitions only; no Qt or `turns.py` imports so collaborators stay cycle-free.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.cli_session import TurnContext

AGENT = "middleman"
SURFACE = "hud"

NO_ANSWER_TEXT = "The middle-man gave no answer."
CLOSING_TEXT = "Cancelled: the app is closing."
RECONCILED_TEXT = "Cancelled."
TOOL_STATUS_TEXT = "Reading files…"
WRITING_STATUS_TEXT = "Writing…"
# The note on a reply whose turn ended in an error or a cancel after some text was written.
STOPPED_NOTE = "Stopped before it finished."
# How often a streaming answer is shown in the panel (decision 6).
STREAM_INTERVAL_MS = 120
# The host ends what a cancel or an engine switch dropped with an error that starts with this.
CANCELLED_PREFIX = "Cancelled"

# A [DEEPER] hand-off (#063 MM9): the frontline's exchange gets a long answer from the middle-man.
HANDOFF_STATUS_TEXT = "Writing a longer answer\u2026"
HANDOFF_FAILED_PREFIX = "The longer answer failed: "
HANDOFF_CANCELLED_TEXT = "The longer answer was cancelled."


@dataclass
class _Notice:
    """One entry written beside the reply, in arrival order: a notice, or a tool the agent used."""

    text: str
    data: Optional[Dict[str, Any]]
    ts: str
    kind: str = "notice"  # "notice" or "tool"


@dataclass
class _StoreSession:
    """A middle-man CLI session as the store knows it. `session_id` is None when recording is off."""

    session_id: Optional[str]
    sealed: bool = False
    # Set when the session ends because of a cancel or a loss: the exchanges the host is about to
    # end with it (open then, and not yet in a later session), which are written into it.
    waiting: set = field(default_factory=set)


@dataclass
class _Exchange:
    exchange_id: str
    context: TurnContext
    engine: str
    prompt: str
    capture: Any
    submitted_at: float
    started_at: Optional[float] = None
    # The store session its entries are written to: set when its prompt entry is written at submit
    # (a session was open), else when its turn starts.
    session: Optional[_StoreSession] = None
    claimed: bool = False  # the prompt entry is in the store (decision 1)
    notices: List[_Notice] = field(default_factory=list)  # notices and tool entries, in arrival order
    ended: bool = False
    # Streaming (MM4): everything the agent wrote so far, what the panel was last given of it, and
    # which of the two the timer has seen.
    text: str = ""
    shown: str = ""
    text_version: int = 0
    shown_version: int = 0
    streaming: bool = False  # some text arrived: the timer shows it until the exchange ends
    after_tool: bool = False  # the next text is joined to the text before it with a blank line
    activity: str = ""  # "tool" or "text": what the status line says
    # A [DEEPER] hand-off: the exchange belongs to the frontline, which wrote its prompt and short
    # answer. It adds no prompt to the thread or the store and always ends `answered`.
    handoff: bool = False
    copy_path: Optional[str] = None  # the screenshot copy made for it, deleted when it ends
    look_captures: List[Tuple[Any, _Notice]] = field(default_factory=list)  # (capture, notice) per look (#063 MM5b)
    elevation_notes: List[str] = field(default_factory=list)  # decisions prefixed to prompt (#063 MM10)


@dataclass
class _StagedElevation:
    """A staged proposal for the orchestrator (#063 MM10)."""

    elevation_id: str
    exchange_id: str
    goal: str
    notes: str
    repo: str
    mode: str
    live_run_id: Optional[str]
    folder: str
    attachments: List[str]
    sends: Dict[str, Any]
    staged_at: float
    session_id: Optional[str] = None
    _state: str = "pending"
