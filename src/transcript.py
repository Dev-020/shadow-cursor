"""
Prompt-bar history: turn records and the screenshot archive (backlog #032).

Two jobs, both append-only:
  - **Archive.** A capture is never deleted. When its turn ends it moves from the engine's
    working folder to %LOCALAPPDATA%\\ShadowCursor\\archive\\screenshots\\<YYYY-MM-DD>\\, and the
    record written for that turn points at its new home. `sweep_captures` does the same for
    leftovers (a crash, a kill, a turn that never finished).
  - **Transcript.** One JSON object per line in
    %LOCALAPPDATA%\\ShadowCursor\\transcripts\\<YYYY-MM-DD>.jsonl, holding everything about one
    turn: prompt, raw reply, the text the card showed, the parsed tags, the overlay commands
    they became, the archived screenshot, duration and outcome.

Dates and times are local with an explicit UTC offset (user decision, 2026-09-18).

Nothing here may break a turn: every public function catches its own failures, logs each
distinct one once per process and carries on. Callers get a usable value back regardless
(the original path when a move failed, None when nothing was written).

Pure Python on purpose - no Qt, no Win32, no mss - so it is testable without a display,
like src/pointing.py. The prompt bar decides *when* to record; this module decides *how*.
"""

import glob
import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from src.config import HISTORY_CONFIG, HistoryConfig
from src.pointing import ReplyTags, ScreenCapture
from src.tag_grammar import ItemStyle

SCHEMA_VERSION = 1

OUTCOME_ANSWERED = "answered"
OUTCOME_ERROR = "error"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_CANCELLED = "cancelled"


def log(msg: str):
    print(f"[Shadow Cursor] {msg}", flush=True)


# Touched by any thread (GUI, worker, conversation reader/writer, bridge) via log_once;
# guarded by _logged_failures_lock.
_logged_failures: set[str] = set()
_logged_failures_lock = threading.Lock()


def log_once(msg: str):
    """A broken folder must not print one line per prompt for the rest of the session."""
    with _logged_failures_lock:
        if msg in _logged_failures:
            return
        _logged_failures.add(msg)
    log(msg)


# ---- time ----------------------------------------------------------------

def local_day(timestamp: float) -> str:
    """Local calendar day of a POSIX timestamp, as it names the transcript file and archive folder."""
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")


def local_iso(timestamp: float) -> str:
    """Local time with an explicit UTC offset, e.g. 2026-09-18T14:03:11.482+02:00."""
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="milliseconds")


# ---- screenshot archive --------------------------------------------------

def _free_name(folder: str, basename: str) -> str:
    """<folder>/<basename>, with -1, -2 ... before the extension if that name is taken."""
    candidate = os.path.join(folder, basename)
    if not os.path.exists(candidate):
        return candidate
    stem, extension = os.path.splitext(basename)
    for suffix in range(1, 1000):
        candidate = os.path.join(folder, f"{stem}-{suffix}{extension}")
        if not os.path.exists(candidate):
            return candidate
    return os.path.join(folder, f"{stem}-{uuid.uuid4().hex[:8]}{extension}")


def archive_capture(path: Optional[str], archive_dir: str, when: Optional[float] = None) -> Tuple[Optional[str], bool]:
    """
    Moves one capture into <archive_dir>/<YYYY-MM-DD>/ and returns (path, archived).
    The day comes from `when` (the turn's submit time) or the file's own mtime.
    On any failure the original path comes back with archived=False: the file stays where it is,
    still on disk, and the turn carries on.
    """
    try:
        if not path:
            return path, False
        if os.path.abspath(path).startswith(os.path.abspath(archive_dir) + os.sep):
            return path, True  # already archived, for instance when a record is written twice
        if not os.path.isfile(path):
            return path, False
        stamp = when if when is not None else os.path.getmtime(path)
        day_dir = os.path.join(archive_dir, local_day(stamp))
        os.makedirs(day_dir, exist_ok=True)
        target = _free_name(day_dir, os.path.basename(path))
        try:
            os.replace(path, target)
        except OSError:
            shutil.move(path, target)  # a different volume: a copy, not a rename
        return target, True
    except Exception as e:
        log_once(f"transcript: could not archive {path}: {e}")
        return path, False


def sweep_captures(out_dir: str, archive_dir: str, keep: int = 10,
                   stale_after_sec: float = 300.0, now: Optional[float] = None) -> List[str]:
    """
    Archives the captures left over in an engine's working folder. Deletes nothing, ever.

    Two guards keep a running or queued turn's screenshot in place: the newest `keep` files are
    never touched, and neither is a file younger than `stale_after_sec` (a deep queue can hold
    more than `keep` unanswered prompts, and Claude re-reads the file when its turn is written).
    Returns the archived paths.
    """
    moved: List[str] = []
    try:
        now = time.time() if now is None else now
        # screen-<epoch ms>.jpg, so the name sorts chronologically
        captures = sorted(glob.glob(os.path.join(out_dir, "screen-*.jpg")))
        surplus = captures[:-keep] if keep > 0 else captures
        for old in surplus:
            try:
                if now - os.path.getmtime(old) < stale_after_sec:
                    continue
            except OSError:
                continue
            target, archived = archive_capture(old, archive_dir)
            if archived:
                moved.append(target)
    except Exception as e:
        log_once(f"transcript: could not sweep captures in {out_dir}: {e}")
    return moved


# ---- records -------------------------------------------------------------

def _point_json(point) -> Optional[Dict[str, Any]]:
    if not point:
        return None
    x, y, label = point
    return {"x": x, "y": y, "label": label}


def _styles(styles, count: int):
    """`styles` padded with empty ones to `count`, so a ReplyTags built by hand without them still works."""
    return list(styles) + [ItemStyle()] * (count - len(styles))


def _with_style(item: Dict[str, Any], style) -> Dict[str, Any]:
    """`item` plus the colour and lifetime the model asked for, only when it gave them (#082 P2)."""
    if style.color is not None:
        item["color"] = style.color
    if style.seconds is not None:
        item["for"] = style.seconds
    return item


def _note_json(note) -> Dict[str, Any]:
    return {"x": note.x, "y": note.y, "text": note.text, "color": note.color, "style": note.style,
            "for": note.seconds}


def tags_json(tags: Optional[ReplyTags], coordinate_grid: Optional[int]) -> Dict[str, Any]:
    """
    The parsed tags as stored. Coordinates are the engine's own (Claude: screenshot pixels,
    AGY: the 0-1000 grid), with `coordinate_grid` saying which, so a stored coordinate can still
    be read years later. A turn without a reply gets the same shape with nothing in it.
    """
    if tags is None:
        tags = ReplyTags(display_text="")
    stored = {
        "found_tag": tags.found_tag,
        "clear": tags.clear,
        "point": _point_json(tags.point),
        "markers": [_with_style(_point_json(marker), style)
                    for marker, style in zip(tags.markers, _styles(tags.marker_styles, len(tags.markers)))],
        "highlights": [_with_style({"x": x, "y": y, "w": w, "h": h, "label": label}, style)
                       for (x, y, w, h, label), style in zip(tags.highlights,
                                                             _styles(tags.highlight_styles, len(tags.highlights)))],
        "notes": [_note_json(note) for note in tags.notes],
        "arrows": [_with_style({"from": [x1, y1], "to": [x2, y2], "label": label}, style)
                   for (x1, y1, x2, y2, label), style in zip(tags.arrows,
                                                             _styles(tags.arrow_styles, len(tags.arrows)))],
        "paths": [_with_style({"points": [[x, y] for x, y in points], "label": label}, style)
                  for (points, label), style in zip(tags.paths,
                                                    _styles(tags.path_styles, len(tags.paths)))],
        "caption": tags.caption,
        "coordinate_grid": coordinate_grid,
    }
    if tags.caption_seconds is not None:
        stored["caption_for"] = tags.caption_seconds   # as written (#082 P2 review N2)
    return stored


@dataclass
class TurnRecord:
    """One prompt-bar turn, from the moment the user pressed Ctrl + Space to its outcome."""
    engine: str
    model: str = ""
    effort: Optional[str] = None
    prompt: str = ""
    outcome: str = OUTCOME_ANSWERED
    error: Optional[str] = None
    reply: str = ""                     # What the engine said, tags included
    display_text: str = ""              # What the response card showed
    tags: Optional[ReplyTags] = None
    coordinate_grid: Optional[int] = None
    overlay_commands: List[Dict[str, Any]] = field(default_factory=list)
    capture: Optional[ScreenCapture] = None
    submitted_at: float = field(default_factory=time.time)
    completed_at: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # Filled in by TranscriptRecorder.record once the capture has been archived
    screenshot_path: Optional[str] = None
    screenshot_archived: bool = False

    def to_json_dict(self) -> Dict[str, Any]:
        screenshot = None
        if self.capture is not None:
            screenshot = {
                "path": self.screenshot_path or self.capture.path,
                "archived": self.screenshot_archived,
                "image_width": self.capture.image_width,
                "image_height": self.capture.image_height,
                "monitor": {
                    "left": self.capture.monitor_left,
                    "top": self.capture.monitor_top,
                    "width": self.capture.monitor_width,
                    "height": self.capture.monitor_height,
                },
            }
        return {
            "schema": SCHEMA_VERSION,
            "id": self.id,
            "submitted_at": local_iso(self.submitted_at),
            "completed_at": local_iso(self.completed_at),
            "duration_sec": round(max(0.0, self.completed_at - self.submitted_at), 3),
            "engine": self.engine,
            "model": self.model,
            "effort": self.effort,
            "outcome": self.outcome,
            "error": self.error,
            "prompt": self.prompt,
            "reply": self.reply,
            "display_text": self.display_text,
            "tags": tags_json(self.tags, self.coordinate_grid),
            "overlay_commands": self.overlay_commands,
            "screenshot": screenshot,
        }


class TranscriptRecorder:
    """
    Archives a turn's capture and appends its record. Never raises.

    The archive runs even when `record_transcript` is off: not deleting captures is the older,
    separate decision (2026-09-17), and the off-switch only governs the written record.
    """

    def __init__(self, config: HistoryConfig = HISTORY_CONFIG, store: Any = None):
        self.config = config
        self.store = store

    def record(self, record: TurnRecord, context: Any = None) -> Optional[str]:
        """Returns the transcript file written (or record id when store-backed), or None when nothing was written."""
        try:
            if record.capture is not None:
                path, archived = archive_capture(record.capture.path, self.config.archive_dir,
                                                 when=record.submitted_at)
                record.screenshot_path, record.screenshot_archived = path, archived
            if not self.config.record_transcript:
                return None
            if self.store is not None:
                self.store.record_turn(record, context)
                return record.id
            return self._append(record)
        except Exception as e:
            log_once(f"transcript: could not record a {record.engine} turn: {e}")
            return None

    def _append(self, record: TurnRecord) -> Optional[str]:
        try:
            os.makedirs(self.config.transcripts_dir, exist_ok=True)
            path = os.path.join(self.config.transcripts_dir, f"{local_day(record.submitted_at)}.jsonl")
            line = json.dumps(record.to_json_dict(), ensure_ascii=False)
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
            return path
        except Exception as e:
            log_once(f"transcript: could not write to {self.config.transcripts_dir}: {e}")
            return None


def read_daily_transcript(
    date_str: Optional[str] = None,
    transcripts_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Reads all turn records from <transcripts_dir>/<date_str>.jsonl.
    If date_str is omitted, defaults to today's local day.
    If transcripts_dir is omitted, defaults to HISTORY_CONFIG.transcripts_dir.
    Returns a list of parsed record dicts. Skips corrupted lines without raising.
    """
    if date_str is None:
        date_str = local_day(time.time())
    if transcripts_dir is None:
        transcripts_dir = HISTORY_CONFIG.transcripts_dir

    path = os.path.join(transcripts_dir, f"{date_str}.jsonl")
    if not os.path.isfile(path):
        return []

    records: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        records.append(data)
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        log_once(f"transcript: could not read {path}: {e}")
        return []

    return records


class RawStreamLog:
    """Thread-safe append-only JSONL logger for a session's raw stdout stream.

    Writes one header JSON object when opened, then each raw line stripped of trailing CR/LF.
    All I/O errors are logged instead of raised so logging never interrupts a session.
    """

    def __init__(
        self,
        path: str,
        label: str,
        *,
        kind: str = "raw stream",
        log_fn=log,
        close_error_label: Optional[str] = None,
    ):
        self.path = path
        self.label = label
        self._kind = kind
        self._log = log_fn
        self._close_error_label = label if close_error_label is None else close_error_label
        self._handle: Any = None
        self._done = False
        self._lock = threading.Lock()

    def open(self, header: Dict[str, Any]) -> None:
        with self._lock:
            if self._handle is not None or self._done:
                return
            try:
                folder = os.path.dirname(self.path)
                if folder:
                    os.makedirs(folder, exist_ok=True)
                handle = open(self.path, "a", encoding="utf-8", newline="\n")
                self._handle = handle
                handle.write(json.dumps(header) + "\n")
                handle.flush()
            except OSError as exc:
                self._log(f"{self.label}: the {self._kind} file couldn't be opened: {exc}")
                self._handle = None

    def write(self, line: str) -> None:
        with self._lock:
            handle = self._handle
            if handle is None:
                return
            try:
                handle.write(str(line).rstrip("\r\n") + "\n")
                handle.flush()
            except OSError as exc:
                self._log(f"{self.label}: a {self._kind} line wasn't written: {exc}")

    def close(self) -> None:
        with self._lock:
            handle, self._handle = self._handle, None
            self._done = True
        if handle is not None:
            try:
                handle.close()
            except OSError as exc:
                log_once(f"{self._close_error_label}: failed to close {self._kind}: {exc}")


