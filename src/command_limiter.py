"""
Overlay update limiter for Shadow Cursor (backlog #013).

Any local agent can queue overlay commands, so a looping or misbehaving agent could make
the screen flash. The limiter sits between the command queue and the overlay:

- A token bucket allows short bursts (a normal prompt-bar answer is one batch) and then
  caps visual updates at a steady rate. The default of 3 per second follows the common
  guideline that content should not flash more than three times a second (WCAG 2.3.1).
- Commands that arrive while no update is allowed are coalesced to the latest state
  instead of piling up: everything before the last `clear` is dropped, and the newest
  command of each kind wins (appending marker/highlight commands merge their items).
- Throttling is logged once when it starts and once, with a count, when it ends.

Pure Python with an injectable clock, so it is testable without Qt.
"""

import time
from typing import Any, Callable, Dict, List, Optional

from src.config import VISUAL_CONFIG
from src.overlay.drawing.commands import owner_of

Command = Dict[str, Any]

# Commands that replace unless they ask to append (clear_existing: false)
_LIST_ACTIONS = {"cursors": "markers", "highlight": "regions"}

# What a replacing `shapes` command removes of the owner's earlier entries (all but `clear`).
_DRAWING_ACTIONS = ("cursors", "highlight", "caption", "text", "image", "group", "shapes")


def _replaces(command: Command) -> bool:
    """Whether the command replaces what the owner already shows (`clear_existing`, default True;
    None means True), read as `commands._replace` reads it."""
    value = command.get("clear_existing", True)
    return True if value is None else bool(value)


def coalesce_commands(commands: List[Command]) -> List[Command]:
    """
    Owner-aware command coalescing (#081 A2b Decision 13, F8).
    For one owner the result equals applying the commands one by one: the same live drawings (kind,
    geometry, props, lifetime, effects). The z order across kinds is not part of that, and so
    neither is which drawings fill the animating slots (`max_animating`) when more than that many
    pulse: a merged command's operations come in kind order. Across owners,
    an owner's cursor followed by its own clear in the same batch cancel out and
    leave another owner's flight running, and a caption that one-by-one application
    would push out of the three-caption band can survive.
    Rules:
      - cursors, highlight: (owner, action) latest wins, merging when clear_existing: false
      - cursor: global (the pointer is shared), latest wins
      - shapes (#082): with clear_existing true (the default) it drops the owner's earlier
               cursors, highlight, caption, text, image, group and shapes entries, like the owner's
               clear does for drawings, but keeps an earlier clear (it also resets the flight),
               the global cursor and every cursor_state. With clear_existing false it merges into
               the owner's latest shapes entry only when that is the owner's last entry and the
               duration and effects are equal; otherwise it is kept in order. A cursors or
               highlight command that appends does not merge across a shapes entry of the owner.
      - caption, text, image, group: not coalesced, kept in order (D13, #081 A4a, A4b)
      - cursor_state: not coalesced, passes through and stays last (D3)
      - clear: per owner, latest per owner is kept, dropping that owner's prior drawings,
               flight, captions, text notes, images, and groups, but never cursor_state
      - unknown actions: pass through and stay last
    """
    entries: Dict[Any, Command] = {}
    order: List[Any] = []
    passthrough: List[Command] = []
    global_cursor_owner = None

    def _remove(owner, actions):
        for k in [k for k in order if k[0] == owner and k[1] in actions]:
            order.remove(k)
            entries.pop(k, None)

    def _latest_key(owner, action):
        for k in reversed(order):
            if k[0] == owner and k[1] == action:
                return k
        return None

    def _last_key_of(owner):
        for k in reversed(order):
            if k[0] == owner:
                return k
        return None

    def _after(key, owner, action):
        """Whether the owner has an `action` entry later in `order` than `key`."""
        return any(k[0] == owner and k[1] == action for k in order[order.index(key) + 1:])

    for position, command in enumerate(commands):
        if not isinstance(command, dict):
            passthrough.append(command)
            continue

        action = command.get("action")
        owner = owner_of(command)

        if action == "clear":
            # An agent's clear drops that owner's prior drawings and flight:
            # - (owner, "cursors"), (owner, "highlight")
            # - all (owner, "caption", ...)
            # - any prior (owner, "clear")
            # - global cursor IF it was sent by this owner
            to_remove = [k for k in order if isinstance(k, tuple) and len(k) >= 2 and k[0] == owner]
            for k in to_remove:
                order.remove(k)
                entries.pop(k, None)

            if global_cursor_owner == owner:
                cursor_key = ("__global__", "cursor")
                if cursor_key in order:
                    order.remove(cursor_key)
                    entries.pop(cursor_key, None)
                global_cursor_owner = None

            key = (owner, "clear")
            if key in order:
                order.remove(key)
            order.append(key)
            entries[key] = command

        elif action == "shapes":
            replacing = _replaces(command)
            if replacing:
                # Replacing: like the owner's `clear` for drawings (the flight and an earlier
                # `clear` entry stay).
                _remove(owner, _DRAWING_ACTIONS)
            items = command.get("shapes")
            previous_key = _latest_key(owner, "shapes")
            previous = entries.get(previous_key) if previous_key is not None else None
            if (not replacing and previous is not None
                    and _last_key_of(owner) == previous_key
                    and previous.get("duration") == command.get("duration")
                    and ("effects" in previous) == ("effects" in command)
                    and previous.get("effects") == command.get("effects")
                    and isinstance(items, list) and isinstance(previous.get("shapes"), list)
                    and len(items) + len(previous["shapes"]) <= VISUAL_CONFIG.max_items_per_command):
                merged = dict(command)
                merged["clear_existing"] = previous.get("clear_existing", True)
                merged["shapes"] = list(previous["shapes"]) + list(items)
                entries[previous_key] = merged
            else:
                key = (owner, "shapes") if replacing else (owner, "shapes", position)
                order.append(key)
                entries[key] = command

        elif action in _LIST_ACTIONS:
            item_key = _LIST_ACTIONS[action]
            replacing = _replaces(command)
            previous_key = _latest_key(owner, action)
            previous = entries.get(previous_key) if previous_key is not None else None
            items = command.get(item_key)
            prev_items = previous.get(item_key) if previous is not None else None
            if replacing:
                # Everything this owner queued for these items earlier is replaced.
                _remove(owner, (action,))
                key = (owner, action)
            elif (previous is not None
                  and not _after(previous_key, owner, "shapes")
                  and not _after(previous_key, owner, "group")
                  and isinstance(items, list) and isinstance(prev_items, list)
                  and len(items) + len(prev_items) <= VISUAL_CONFIG.max_items_per_command):
                # Merge into the latest entry (moving it to the end), unless a `shapes` or `group`
                # command sits between: merging past it would alter same-kind order or owner-cap eviction.
                merged = dict(command)
                merged["clear_existing"] = previous.get("clear_existing", True)
                merged[item_key] = list(prev_items) + list(items)
                command = merged
                key = previous_key
                order.remove(key)
            else:
                key = (owner, action, position) if previous is not None else (owner, action)
            order.append(key)
            entries[key] = command

        elif action == "cursor":
            key = ("__global__", "cursor")
            global_cursor_owner = owner
            if key in order:
                order.remove(key)
            order.append(key)
            entries[key] = command

        elif action in ("caption", "text", "image", "group"):
            key = (owner, action, position)
            order.append(key)
            entries[key] = command

        elif action == "cursor_state":
            passthrough.append(command)

        else:
            passthrough.append(command)

    result = [entries[k] for k in order]
    result.extend(passthrough)
    return result


class OverlayCommandLimiter:
    def __init__(self, updates_per_sec: float = 3.0, burst: int = 5,
                 clock: Callable[[], float] = time.monotonic,
                 log: Optional[Callable[[str], None]] = None):
        self.updates_per_sec = updates_per_sec
        self.burst = burst
        self.clock = clock
        self.log = log or (lambda message: print(f"[Shadow Cursor] {message}", flush=True))
        self.tokens = float(burst)
        self.last_refill = clock()
        self.pending: List[Command] = []
        self.throttling = False
        self.coalesced_count = 0  # commands dropped by coalescing during the current throttle

    def _refill(self):
        now = self.clock()
        self.tokens = min(float(self.burst), self.tokens + (now - self.last_refill) * self.updates_per_sec)
        self.last_refill = now

    def add(self, commands: List[Command]):
        """Queues a batch drained from the overlay command queue in one tick."""
        self.pending.extend(commands)

    def take_ready(self) -> List[Command]:
        """Commands to apply now: the coalesced pending batch if an update is allowed, else nothing."""
        self._refill()
        if not self.pending:
            if self.throttling and self.tokens >= 1.0:
                self.log(f"overlay: update throttling ended ({self.coalesced_count} command(s) coalesced)")
                self.throttling = False
                self.coalesced_count = 0
            return []

        if self.tokens < 1.0:
            if not self.throttling:
                self.throttling = True
                self.log(f"overlay: throttling updates to {self.updates_per_sec:g}/s (burst {self.burst})")
            return []

        batch = coalesce_commands(self.pending)
        if self.throttling:
            self.coalesced_count += len(self.pending) - len(batch)
        self.pending = []
        self.tokens -= 1.0
        return batch

    def clear(self):
        """Discards all pending commands and resets throttle bookkeeping without refilling tokens (A2b D8, F7)."""
        self.pending.clear()
        self.throttling = False
        self.coalesced_count = 0


