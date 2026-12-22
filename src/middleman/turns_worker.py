"""Background worker thread, host job queue, and capture-copy helpers for `MiddlemanTurns` (#144).

Job: runs `host.submit`, `host.cancel`, `host.switch_engine`, and `host.shutdown` off the Qt
thread on a single FIFO worker thread, cleans leftover `deeper-*.jpg` copies at startup, and
creates screenshot copies for `[DEEPER]` hand-offs.

Threads: `copy_capture`, `enqueue_*`, and `shutdown` are called on the Qt thread; `run` and
`clean_leftover_copies` run on the `ShadowCursorMiddlemanTurns` worker thread; `stop_host` runs
on `ShadowCursorMiddlemanStop` or the worker thread (never the Qt thread). All results reach
the Qt thread via `send_fn` (queued Qt signal, Hard Rule 10).
"""

from __future__ import annotations

import os
import queue
import re
import shutil
import threading
import time
from typing import Any, Callable, Optional, Tuple

from src.config import EngineConfig
from src.middleman.engine_adapters import get_adapter
from src.middleman.host import failure_reason
from src.pointing import ScreenCapture
from src.transcript import log, log_once

_COPY_NAME = re.compile(r"^deeper-(\d+)\.jpg$")


def remove_file(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        log_once(f"middleman turns: could not delete {path}: {e}")


class TurnWorker:
    """Owns the middle-man host job queue and its single background worker thread."""

    def __init__(
        self,
        *,
        host: Any,
        engine_config: EngineConfig,
        started_ms: int,
        join_timeout_sec: float,
        guard_fn: Callable[..., None],
        send_fn: Callable[..., None],
        snapshot_fn: Callable[[], Optional[dict]],
        stopping_getter: Callable[[], bool],
        clean_leftover_fn: Optional[Callable[[], None]] = None,
        remove_file_fn: Callable[[Optional[str]], None] = remove_file,
    ) -> None:
        self._host = host
        self._engine_config = engine_config
        self._started_ms = started_ms
        self._join_timeout = float(join_timeout_sec)
        self._guard = guard_fn
        self._send = send_fn
        self._snapshot = snapshot_fn
        self._stopping_getter = stopping_getter
        self._clean_leftover_fn = clean_leftover_fn or self.clean_leftover_copies
        self._remove_file = remove_file_fn

        self._jobs: "queue.Queue[tuple]" = queue.Queue()
        self._host_stop_lock = threading.Lock()
        self._host_stopped = False
        self.thread = threading.Thread(
            target=self.run, daemon=True, name="ShadowCursorMiddlemanTurns"
        )

    def start(self) -> None:
        self.thread.start()

    def enqueue(self, job: tuple) -> None:
        self._jobs.put(job)

    def copy_capture(self, capture: Any, engine: str) -> Optional[Tuple[ScreenCapture, str]]:
        """Copies `capture` into the engine's capture folder as `deeper-<ms>.jpg` (Qt thread)."""
        source = getattr(capture, "path", None)
        if not isinstance(source, str) or not source:
            return None
        try:
            folder = get_adapter(engine).capture_folder(self._engine_config)
        except ValueError:
            folder = self._engine_config.claude_workspace_dir
        stamp = int(time.time() * 1000)
        target = os.path.join(folder, f"deeper-{stamp}.jpg")
        while os.path.exists(target):
            stamp += 1
            target = os.path.join(folder, f"deeper-{stamp}.jpg")
        try:
            os.makedirs(folder, exist_ok=True)
            shutil.copyfile(source, target)
        except OSError as e:
            log(f"middleman turns: could not copy the screenshot for a longer answer ({e}); sending it without")
            self._remove_file(target)
            return None
        return (
            ScreenCapture(
                path=target,
                image_width=capture.image_width,
                image_height=capture.image_height,
                monitor_left=capture.monitor_left,
                monitor_top=capture.monitor_top,
                monitor_width=capture.monitor_width,
                monitor_height=capture.monitor_height,
            ),
            target,
        )

    def clean_leftover_copies(self) -> None:
        """Deletes `deeper-*.jpg` copies left behind by an earlier crashed run (worker thread)."""
        for folder in {self._engine_config.workspace_dir, self._engine_config.claude_workspace_dir}:
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                match = _COPY_NAME.match(name)
                if match and int(match.group(1)) < self._started_ms:
                    self._remove_file(os.path.join(folder, name))

    def stop_host(self) -> None:
        """Shuts the host down once, off the Qt thread."""
        with self._host_stop_lock:
            if self._host_stopped:
                return
            self._host_stopped = True
        try:
            self._host.shutdown()
        except Exception as e:  # noqa: BLE001
            log(f"middleman turns: the host's shutdown raised {type(e).__name__}: {e}")

    def shutdown(self) -> None:
        """Stops the host and the worker thread with a bounded wait (Qt thread)."""
        stopper = threading.Thread(target=self.stop_host, daemon=True, name="ShadowCursorMiddlemanStop")
        stopper.start()
        self._jobs.put(("stop",))
        if threading.current_thread() is not self.thread:
            deadline = time.monotonic() + self._join_timeout
            stopper.join(self._join_timeout)
            self.thread.join(max(0.0, deadline - time.monotonic()))
            if stopper.is_alive() or self.thread.is_alive():
                log("middleman turns: the host or the worker thread is still running after the shutdown wait")

    def run(self) -> None:
        """Worker thread main loop."""
        self._guard(self._clean_leftover_fn)
        while True:
            job = self._jobs.get()
            kind = job[0]
            if kind == "stop":
                self.stop_host()
                return
            if self._stopping_getter():
                continue
            try:
                if kind == "submit":
                    self._work_submit(*job[1:])
                elif kind == "cancel":
                    self._host.cancel()
                    self._send("cancel_done", job[1])
                    self._send("state", self._snapshot(), False)
                elif kind == "switch":
                    result = self._host.switch_engine(job[1])
                    if isinstance(result, dict) and result.get("refused"):
                        log(f"middleman turns: the engine switch was refused ({result['refused']})")
                    self._send("state", self._snapshot(), True)
            except Exception as e:  # noqa: BLE001 -- the worker never dies of one job
                log(f"middleman turns: a {kind} job raised {type(e).__name__}: {e}")
                if kind == "submit":
                    self._send("refused", job[1], failure_reason(e))
                elif kind == "switch":
                    self._send("state", self._snapshot(), True)

    def _work_submit(self, exchange_id: str, prompt: str, capture: Any) -> None:
        result = self._host.submit(prompt, capture, exchange_id)
        if isinstance(result, dict) and result.get("queued"):
            self._send("state", self._snapshot(), False)
            return
        reason = result.get("refused") if isinstance(result, dict) else None
        self._send("refused", exchange_id, str(reason) if reason else "The middle-man refused the prompt.")
        self._send("state", self._snapshot(), False)
