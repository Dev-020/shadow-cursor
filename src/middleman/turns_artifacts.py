"""Artifact notice, preview open, and save-to-disk coordinator for `MiddlemanTurns` (#063 MM11-12, #144).

Job: turns `on_artifact` records into exchange notices, opens artifact previews via `open_version`
and saves source files via `save_version` on background threads, and reports results back as
exchange notices.

Threads: `handle_artifact`, `open_artifact`, `save_artifact`, `handle_open_failed`, and
`handle_save_result` run on the Qt thread. `_do_open` and `_do_save` run on daemon threads and
report back through `send_fn` (queued Qt signal, Hard Rule 10).
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from src.middleman.artifacts import open_version, save_version
from src.middleman.turns_types import _Exchange, _Notice
from src.transcript import local_iso


class ArtifactCoordinator:
    """Handles artifact notifications, QuickLook preview opening, and saving."""

    def __init__(
        self,
        *,
        artifacts_getter: Callable[[], Any],
        send_fn: Callable[..., None],
        add_exchange_notice_fn: Callable[[str, str], None],
    ) -> None:
        self._artifacts_getter = artifacts_getter
        self._send = send_fn
        self._add_exchange_notice = add_exchange_notice_fn

    def _resolve_store(self) -> Any:
        raw = self._artifacts_getter()
        return raw() if callable(raw) else raw

    def handle_artifact(
        self, ex: _Exchange, record: Any, attach_notice_fn: Callable[[_Exchange, _Notice], None]
    ) -> None:
        """Attaches an artifact creation/update notice to `ex` (Qt thread)."""
        art_id = getattr(record, "artifact_id", "")
        title = getattr(record, "title", "")
        version = getattr(record, "version", 1)
        kind = getattr(record, "kind", "document")
        data = {
            "artifact": {
                "id": art_id,
                "artifact_id": art_id,
                "version": version,
                "kind": kind,
                "title": title,
                "path": getattr(record, "path", ""),
                "first_line": getattr(record, "first_line", ""),
                "size": getattr(record, "size", 0),
            }
        }
        prefix = "Figure" if kind == "figure" else "Document"
        notice = _Notice(text=f"{prefix}: {title} v{version}", data=data, ts=local_iso(time.time()))
        attach_notice_fn(ex, notice)

    def open_artifact(
        self,
        exchange_id: str,
        artifact_id: str,
        version: int,
        *,
        closed: bool,
        opener: Callable[..., Any],
    ) -> None:
        """Opens an artifact preview off the Qt thread (#063 MM11; launched from Qt thread)."""
        if closed:
            return

        def _do_open() -> None:
            title = artifact_id
            try:
                store = self._resolve_store()
                if store is None:
                    self._send("artifact_open_failed", exchange_id, title, "Artifact store is not available.")
                    return

                res = open_version(store, artifact_id, version, _opener=opener)
                title = res.get("title", title)
                if res.get("status") == "failed":
                    reason = res.get("reason", "failed to open")
                    self._send("artifact_open_failed", exchange_id, title, reason)
            except Exception as e:
                self._send("artifact_open_failed", exchange_id, title, str(e))

        t = threading.Thread(target=_do_open, daemon=True, name="ShadowCursorMiddlemanOpenArtifact")
        t.start()

    def handle_open_failed(self, exchange_id: str, title: str, reason: str) -> None:
        """Records an open failure notice on the exchange (Qt thread)."""
        self._add_exchange_notice(exchange_id, f"Couldn't open {title}: {reason}")

    def save_artifact(
        self, exchange_id: str, artifact_id: str, version: int, target_path: str, *, closed: bool
    ) -> None:
        """Saves an artifact source file to `target_path` off the Qt thread (#063 MM11; launched from Qt thread)."""
        if closed or not target_path:
            return

        def _do_save() -> None:
            title = artifact_id
            try:
                store = self._resolve_store()
                if store is None:
                    self._send(
                        "artifact_save_result",
                        exchange_id,
                        title,
                        version,
                        target_path,
                        "Artifact store is not available.",
                    )
                    return

                res = save_version(store, artifact_id, version, target_path)
                title = res.get("title", title)
                err = None if res.get("ok") else res.get("reason", "failed to save")
                self._send("artifact_save_result", exchange_id, title, version, target_path, err)
            except Exception as e:
                self._send("artifact_save_result", exchange_id, title, version, target_path, str(e))

        t = threading.Thread(target=_do_save, daemon=True, name="ShadowCursorMiddlemanSaveArtifact")
        t.start()

    def handle_save_result(
        self, exchange_id: str, title: str, version: int, target_path: str, error: Optional[str] = None
    ) -> None:
        """Records a save success or failure notice on the exchange (Qt thread)."""
        if error:
            text = f"Couldn't save {title} v{version} to {target_path}: {error}"
        else:
            text = f"Saved {title} v{version} to {target_path}"
        self._add_exchange_notice(exchange_id, text)
