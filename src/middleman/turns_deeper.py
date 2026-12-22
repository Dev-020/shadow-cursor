"""Deeper hand-off exchange builder for `MiddlemanTurns` (#144).

Job: validates `[DEEPER]` hand-off inputs, copies the frontline screenshot, prepends pending
elevation notes, and constructs the `_Exchange` and prompt for `submit_deeper`.

Threads: all methods run on the Qt thread only.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.cli_session import TurnContext
from src.middleman.instructions import build_deeper_prompt
from src.middleman.turns_types import _Exchange


class DeeperCoordinator:
    """Builds `[DEEPER]` hand-off exchanges and tracks which exchange IDs have been taken."""

    def __init__(
        self,
        *,
        open_exchanges_getter: Callable[[], Dict[str, _Exchange]],
        engine_getter: Callable[[], str],
        copy_capture_fn: Callable[[Any, str], Optional[Tuple[Any, str]]],
        consume_pending_notes_fn: Callable[[], List[str]],
    ) -> None:
        self._open_exchanges_getter = open_exchanges_getter
        self._engine_getter = engine_getter
        self._copy_capture = copy_capture_fn
        self._consume_pending_notes = consume_pending_notes_fn
        self.taken: set[str] = set()

    def build(
        self, context: Any, short_answer: str, capture: Any
    ) -> Optional[Tuple[_Exchange, str, Any]]:
        """Builds `(ex, prompt_to_send, copied_cap)` or returns None if invalid/already taken."""
        text = getattr(context, "prompt", None)
        text = text.strip() if isinstance(text, str) else ""
        exchange_id = getattr(context, "exchange_id", None)
        if not text or not isinstance(exchange_id, str) or not exchange_id:
            return None
        if exchange_id in self.taken or exchange_id in self._open_exchanges_getter():
            return None
        self.taken.add(exchange_id)
        source = capture if capture is not None else getattr(context, "capture", None)
        copy = self._copy_capture(source, exchange_id)
        copied_cap = copy[0] if copy else None
        question = TurnContext(
            prompt=text,
            capture=copied_cap,
            submitted_at=getattr(context, "submitted_at", None) or time.time(),
            surface=getattr(context, "surface", None) or "capsule",
            exchange_id=exchange_id,
        )
        prompt = build_deeper_prompt(
            text, short_answer if isinstance(short_answer, str) else "", copied_cap is not None
        )
        notes_to_send = self._consume_pending_notes()
        if notes_to_send:
            prefix = "\n".join(notes_to_send)
            prompt_to_send = f"{prefix}\n\n{prompt}"
        else:
            prompt_to_send = prompt
        ex = _Exchange(
            exchange_id=exchange_id,
            context=question,
            engine=self._engine_getter(),
            prompt=text,
            capture=copied_cap,
            submitted_at=question.submitted_at,
            handoff=True,
            copy_path=copy[1] if copy else None,
        )
        return ex, prompt_to_send, copied_cap
