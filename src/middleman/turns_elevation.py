"""Elevation handoff coordinator for `MiddlemanTurns` (#063 MM10, #144).

Job: stages elevation proposals (`conversation.md`, screenshot, artifacts), handles user Approve /
Decline decisions, dispatches orchestrator handoff off the Qt thread, and records decisions to
the conversation store.

Threads: all public and handler methods run on the Qt thread, except `approve`'s `_do_handoff`
worker which runs on a daemon thread and reports back through `send_fn` (queued Qt signal).
"""

from __future__ import annotations

import os
import shutil
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.config import MiddlemanConfig
from src.middleman.artifacts import build_slug
from src.middleman.turns_types import (
    AGENT,
    _Exchange,
    _Notice,
    _StagedElevation,
    _StoreSession,
)
from src.orchestration.orchestrator import describe_hand_off
from src.pointing import parse_reply_tags
from src.transcript import local_iso, log, log_once


def _extract_reply_text(exchange: Any, current_ex: _Exchange) -> str:
    """Extracts the middle-man's display reply text for one exchange."""
    if exchange.exchange_id == current_ex.exchange_id:
        written = current_ex.text.strip()
        if written:
            parsed = parse_reply_tags(written, allow_card=True)
            return (parsed.display_text if parsed.found_tag else written).strip()
    reply_parts = [
        p.text.strip()
        for p in getattr(exchange, "parts", [])
        if p.kind == "reply" and getattr(p, "form", "long") != "short" and p.text.strip()
    ]
    return "\n\n".join(reply_parts).strip()


def _budget_blocks(blocks: List[str], max_chars: int) -> Tuple[str, int]:
    """Keeps as many trailing conversation blocks as fit within `max_chars`."""
    if not blocks:
        return "", 0
    kept: List[str] = []
    total_chars = 0
    for block in reversed(blocks):
        sep = 2 if kept else 0
        if total_chars + len(block) + sep <= max_chars:
            kept.append(block)
            total_chars += len(block) + sep
        else:
            if not kept:
                kept.append(block[:max_chars])
            break
    kept.reverse()
    return "\n\n".join(kept), len(kept)


def _artifact_field(rec: Any, attr: str, *dict_keys: str) -> Any:
    if isinstance(rec, dict):
        for key in dict_keys or (attr,):
            val = rec.get(key)
            if val:
                return val
        return None
    return getattr(rec, attr, None)


def _format_attachment_line(attachments: List[str]) -> str:
    has_conv = any(a.endswith("conversation.md") for a in attachments)
    has_shot = any(a.endswith("screenshot.jpg") for a in attachments)
    doc_count = sum(
        1 for a in attachments if not a.endswith("conversation.md") and not a.endswith("screenshot.jpg")
    )
    items: List[str] = []
    if has_conv:
        items.append("the middle-man's conversation")
    if has_shot:
        items.append("a screenshot")
    if doc_count == 1:
        items.append("1 document")
    elif doc_count > 1:
        items.append(f"{doc_count} documents")

    if not items:
        return ""
    if len(items) == 1:
        return f"{items[0].capitalize()} is attached."
    if len(items) == 2:
        return f"{items[0].capitalize()} and {items[1]} are attached."
    return f"{items[0].capitalize()}, {', '.join(items[1:-1])}, and {items[-1]} are attached."


class ElevationCoordinator:
    """Manages staged elevation proposals and their lifecycle."""

    def __init__(
        self,
        *,
        config: MiddlemanConfig,
        thread: Any,
        store: Any,
        run_host: Any,
        artifacts_getter: Callable[[], Any],
        send_fn: Callable[..., None],
        session_getter: Callable[[], Optional[_StoreSession]],
        last_session_id_getter: Callable[[], Optional[str]],
        engine_state_getter: Callable[[], Tuple[str, str, Optional[str]]],
        open_exchanges_getter: Callable[[], Dict[str, _Exchange]],
        session_exchange_ids_getter: Callable[[], set],
        orchestrator_enabled: Optional[bool] = None,
    ) -> None:
        from src.config import ORCHESTRATION_CONFIG

        self._config = config
        self._thread = thread
        self._store = store
        self._orchestrator_enabled = (
            ORCHESTRATION_CONFIG.enabled if orchestrator_enabled is None else bool(orchestrator_enabled)
        )
        self._run_host = run_host if self._orchestrator_enabled else None
        self._artifacts_getter = artifacts_getter
        self._send = send_fn
        self._session_getter = session_getter
        self._last_session_id_getter = last_session_id_getter
        self._engine_state_getter = engine_state_getter
        self._open_exchanges_getter = open_exchanges_getter
        self._session_exchange_ids_getter = session_exchange_ids_getter
        self.elevations: Dict[str, _StagedElevation] = {}
        self.pending_notes: List[str] = []

    def clean_leftover_elevations(self) -> None:
        """Deletes leftover staged elevation folders from earlier runs (Qt thread at init)."""
        elev_dir = self._config.elevations_dir
        if not os.path.isdir(elev_dir):
            return
        try:
            names = os.listdir(elev_dir)
        except OSError:
            return
        for name in names:
            path = os.path.join(elev_dir, name)
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
            except OSError as e:
                log_once(f"middleman turns: could not clean leftover elevation {path}: {e}")

    @staticmethod
    def clean_staged_folder(folder: str) -> None:
        if not folder:
            return
        try:
            if os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=True)
        except Exception as e:
            log_once(f"middleman turns: could not delete staged elevation folder {folder}: {e}")

    def cleanup_on_shutdown(self) -> None:
        for elev_id, staged in list(self.elevations.items()):
            if getattr(staged, "_state", "pending") != "approving":
                self.clean_staged_folder(staged.folder)
                self.elevations.pop(elev_id, None)

    def consume_pending_notes(self) -> List[str]:
        notes = list(self.pending_notes)
        self.pending_notes.clear()
        return notes

    def build_conversation(self, current_ex: _Exchange) -> Tuple[str, int]:
        """Builds `conversation.md` text from the current session's exchanges (Qt thread)."""
        session_ids = self._session_exchange_ids_getter()
        all_exchanges = getattr(self._thread, "exchanges", [])
        candidates = [
            e for e in all_exchanges if e.exchange_id in session_ids or e.exchange_id == current_ex.exchange_id
        ]
        if not candidates:
            candidates = [e for e in all_exchanges if e.exchange_id == current_ex.exchange_id]

        blocks: List[str] = []
        for ex in candidates:
            user_text = (getattr(ex, "prompt", "") or "").strip()
            middleman_text = _extract_reply_text(ex, current_ex)
            if middleman_text:
                blocks.append(f"User: {user_text}\n\nMiddle-man: {middleman_text}")
            else:
                blocks.append(f"User: {user_text}\n\nMiddle-man:")

        return _budget_blocks(blocks, int(self._config.elevation_context_chars))

    def _stage_conversation(self, ex: _Exchange, folder: str, staged_files: List[str]) -> Tuple[bool, int]:
        try:
            os.makedirs(folder, exist_ok=True)
            conv_content, exchanges_count = self.build_conversation(ex)
            if not conv_content:
                return False, exchanges_count
            conv_path = os.path.join(folder, "conversation.md")
            with open(conv_path, "w", encoding="utf-8") as f:
                f.write(conv_content)
            staged_files.append(conv_path)
            return True, exchanges_count
        except Exception as e:
            log(f"middleman turns: could not stage conversation for elevation ({e})")
            return False, 0

    def _stage_screenshot(self, ex: _Exchange, folder: str, staged_files: List[str]) -> bool:
        try:
            shot_source = getattr(ex.capture, "path", None)
            if shot_source and os.path.isfile(shot_source):
                shot_target = os.path.join(folder, "screenshot.jpg")
                shutil.copyfile(shot_source, shot_target)
                staged_files.append(shot_target)
                return True
        except Exception as e:
            log(f"middleman turns: could not stage screenshot for elevation ({e})")
        return False

    def _resolve_artifact_record(self, item: Any, store: Any) -> Any:
        if hasattr(item, "title") and hasattr(item, "path"):
            return item
        if isinstance(item, str) and store is not None:
            try:
                return store.get(item)
            except Exception:
                return None
        if isinstance(item, dict):
            return item
        return None

    def _stage_single_artifact(
        self, rec: Any, folder: str, staged_files: List[str]
    ) -> Optional[Dict[str, Any]]:
        title = _artifact_field(rec, "title")
        version = _artifact_field(rec, "version")
        source_path = _artifact_field(rec, "path")
        art_id = _artifact_field(rec, "artifact_id", "artifact_id", "id")
        kind = _artifact_field(rec, "kind")
        if not kind:
            kind = "figure" if (source_path and str(source_path).lower().endswith(".png")) else "document"
        default_title = "figure" if kind == "figure" else "document"
        title_str = str(title or default_title)
        version_int = int(version or 1)
        slug = build_slug(title_str)
        is_png = kind == "figure" or (source_path and str(source_path).lower().endswith(".png"))
        ext = ".png" if is_png else ".md"
        dest_path = os.path.join(folder, f"{slug}-v{version_int}{ext}")
        if os.path.exists(dest_path) or dest_path in staged_files:
            dest_path = os.path.join(folder, f"{slug}-{str(art_id)[:6]}-v{version_int}{ext}")
        try:
            if source_path and os.path.isfile(source_path):
                shutil.copyfile(source_path, dest_path)
                staged_files.append(dest_path)
                return {
                    "title": title_str,
                    "id": str(art_id or ""),
                    "version": version_int,
                    "path": dest_path,
                    "kind": kind,
                }
        except Exception as e:
            log(f"middleman turns: could not stage artifact {art_id} for elevation ({e})")
        return None

    def _stage_artifacts(self, artifacts: Optional[Any], folder: str, staged_files: List[str]) -> List[Dict[str, Any]]:
        if not artifacts:
            return []
        raw_store = self._artifacts_getter()
        store = raw_store() if callable(raw_store) else raw_store
        staged: List[Dict[str, Any]] = []
        for item in artifacts:
            rec = self._resolve_artifact_record(item, store)
            if rec is None:
                continue
            entry = self._stage_single_artifact(rec, folder, staged_files)
            if entry is not None:
                staged.append(entry)
        return staged

    def _resolve_session_id(self, ex: _Exchange) -> Optional[str]:
        if ex.session is not None and getattr(ex.session, "session_id", None):
            return ex.session.session_id
        current = self._session_getter()
        if current is not None and getattr(current, "session_id", None):
            return current.session_id
        return None

    def handle_elevation(
        self, ex: _Exchange, goal: Any, notes: Any, target: Any, artifacts: Optional[Any] = None
    ) -> None:
        """Stages an elevation proposal and adds its pending card to the exchange (Qt thread)."""
        if not self._orchestrator_enabled:
            return
        goal_text = str(goal or "").strip()
        notes_text = str(notes or "").strip() if notes else ""
        target_dict = target if isinstance(target, dict) else {}
        repo = target_dict.get("repo", "")
        live_run_id = target_dict.get("live_run_id")
        mode = "add" if live_run_id else "start"
        elev_id = f"elev-{uuid.uuid4().hex[:12]}"
        folder = os.path.join(self._config.elevations_dir, elev_id)

        staged_files: List[str] = []
        staged_conv, exchanges_count = self._stage_conversation(ex, folder, staged_files)
        staged_shot = self._stage_screenshot(ex, folder, staged_files)
        staged_artifacts = self._stage_artifacts(artifacts, folder, staged_files)

        sends: Dict[str, Any] = {}
        if staged_conv and exchanges_count > 0:
            sends["exchanges"] = exchanges_count
        if staged_shot:
            sends["screenshot"] = True
        if staged_artifacts:
            sends["artifacts"] = staged_artifacts

        self.elevations[elev_id] = _StagedElevation(
            elevation_id=elev_id,
            exchange_id=ex.exchange_id,
            goal=goal_text,
            notes=notes_text,
            repo=repo,
            mode=mode,
            live_run_id=live_run_id,
            folder=folder,
            attachments=staged_files,
            sends=sends,
            staged_at=time.time(),
            session_id=self._resolve_session_id(ex),
        )

        elevation_data = {
            "elevation": {
                "id": elev_id,
                "goal": goal_text,
                "notes": notes_text,
                "repo": repo,
                "mode": mode,
                "live_run_id": live_run_id,
                "sends": sends,
                "state": "pending",
                "result_text": "",
            }
        }
        ex.notices.append(_Notice(text=goal_text, data=elevation_data, ts=local_iso(time.time()), kind="notice"))
        self._thread.add_part(
            ex.exchange_id,
            "elevation",
            agent=AGENT,
            text=goal_text,
            note=notes_text,
            data=elevation_data,
            state="pending",
        )

    def approve(self, exchange_id: str, elevation_id: str, *, closed: bool) -> None:
        """Approves a pending elevation proposal and hands off on a daemon thread (Qt thread)."""
        if closed:
            return
        if not self._orchestrator_enabled:
            self._send("elevation_approved", exchange_id, elevation_id, {"off": True})
            return
        staged = self.elevations.get(elevation_id)
        if staged is None or staged.exchange_id != exchange_id:
            return
        if getattr(staged, "_state", "pending") != "pending":
            return
        staged._state = "approving"
        self._thread.set_elevation_state(exchange_id, elevation_id, "approving")

        parts = [staged.goal.strip()]
        if staged.notes and staged.notes.strip():
            parts.append(staged.notes.strip())
        attachment_line = _format_attachment_line(staged.attachments)
        if attachment_line:
            parts.append(attachment_line)
        text = "\n\n".join(parts).strip()
        attachments = list(staged.attachments)

        def _do_handoff() -> None:
            try:
                if self._run_host is not None:
                    res = self._run_host.hand_off(text, attachments=attachments)
                else:
                    res = {"refused": "Shadow Cursor's orchestrator isn't available."}
            except Exception as e:
                res = {"refused": f"Hand-off failed: {e}"}
            self._send("elevation_approved", exchange_id, elevation_id, res)

        t = threading.Thread(target=_do_handoff, daemon=True, name="ShadowCursorMiddlemanElevationHandOff")
        t.start()

    def handle_approved(self, exchange_id: str, elevation_id: str, result: dict, *, closed: bool) -> None:
        """Updates UI, cleans staged files, and records approval result (Qt thread)."""
        if closed:
            return
        staged = self.elevations.pop(elevation_id, None)
        if staged is None:
            return
        staged._state = "approved"
        result_line = describe_hand_off(result)
        refused = isinstance(result, dict) and (
            "refused" in result or bool(result.get("unavailable")) or bool(result.get("off"))
        )
        self._thread.set_elevation_state(
            exchange_id, elevation_id, "refused" if refused else "approved", result_text=result_line
        )
        self.clean_staged_folder(staged.folder)
        if refused:
            self.pending_notes.append(
                f'(The user approved your proposal "{staged.goal}", but it couldn\'t be handed over: {result_line})'
            )
        else:
            self.pending_notes.append(f'(The user approved your proposal "{staged.goal}": {result_line})')
        decision_data = {
            "elevation_decision": {
                "id": elevation_id,
                "decision": "approved",
                "result": result if isinstance(result, dict) else {},
            }
        }
        self.record_decision(exchange_id, decision_data, target_sid=staged.session_id)

    def decline(self, exchange_id: str, elevation_id: str, *, closed: bool) -> None:
        """Declines a pending elevation proposal (Qt thread)."""
        if closed:
            return
        staged = self.elevations.get(elevation_id)
        if staged is None or staged.exchange_id != exchange_id:
            return
        if getattr(staged, "_state", "pending") != "pending":
            return
        self.elevations.pop(elevation_id, None)
        staged._state = "declined"
        self._thread.set_elevation_state(exchange_id, elevation_id, "declined")
        self.clean_staged_folder(staged.folder)
        self.pending_notes.append(f'(The user declined your proposal "{staged.goal}".)')
        decision_data = {
            "elevation_decision": {
                "id": elevation_id,
                "decision": "declined",
                "result": {},
            }
        }
        self.record_decision(exchange_id, decision_data, target_sid=staged.session_id)

    def record_decision(
        self, exchange_id: str, decision_data: dict, target_sid: Optional[str] = None
    ) -> None:
        """Writes the decision notice to the store (#063 MM10, decision 12; Qt thread)."""
        if self._store is None:
            return
        ex = self._open_exchanges_getter().get(exchange_id)
        if ex is not None:
            ex.notices.append(_Notice(text="", data=decision_data, ts=local_iso(time.time()), kind="notice"))
            return

        if target_sid is None:
            elev_id = (decision_data.get("elevation_decision") or {}).get("id")
            staged = self.elevations.get(elev_id) if elev_id else None
            target_sid = getattr(staged, "session_id", None) if staged else None

        session = self._session_getter()
        own_session = False
        if (
            session is None
            or session.session_id is None
            or session.sealed
            or (target_sid is not None and session.session_id != target_sid)
        ):
            own_session = True
            engine, model, effort = self._engine_state_getter()
            session = _StoreSession(
                self._store.begin_session(
                    AGENT,
                    engine=engine,
                    model=model,
                    effort=effort,
                    previous_session_id=self._last_session_id_getter(),
                )
            )
        sid = session.session_id
        if sid is None:
            return
        self._store.add_entry(
            sid, exchange_id, "notice", agent=AGENT, text="", data=decision_data, ts=local_iso(time.time())
        )
        if own_session:
            self._store.end_session(sid)
