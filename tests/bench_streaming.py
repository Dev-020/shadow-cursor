"""
#063 MM4 step 3: the speed test for a streaming answer (decision 15). Not collected by pytest.

A 3,000-word answer with 60+ formulas (the realistic text of tests/test_stream_text.py) is fed through the
real `Thread.set_partial` into a real `ReadingPanel` that already holds 30 exchanges, offscreen, with the
formulas rendered by the real shared renderer on its own thread. Each step is what 120 ms of streaming
produces (about 13 words, 80 characters by default), cut by `stream_text.streamable` as the controller does
before it calls `set_partial`. The limit: no streaming update takes longer than 50 ms.

Per update it measures the call (`streamable` + `set_partial`, which includes the panel's whole
reaction to `exchange_updated`) and, separately, the event-loop turn that follows it, where a formula that
finished rendering redraws its view. It prints the median, the 95th percentile and the maximum of each
(and of their sum), and the time of the final swap to one document, which isn't under the limit.

Run: python tests/bench_streaming.py [--chars 80] [--words 3000] [--exchanges 30] [--scrolled-up]
"""

from __future__ import annotations

import argparse
import os
import statistics
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
sys.path.insert(0, HERE)

from PyQt6.QtWidgets import QApplication

from src.cli_session import TurnContext
from src.config import HUD_CONFIG
from src.conversation import Thread
from src.hud import ReadingPanel
from src.math_render import MATH_SPAN, shared_math_renderer
from src.stream_text import split_chunks, streamable
from test_stream_text import _answer

LIMIT_MS = 50.0


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def summary(label: str, values: list[float]) -> str:
    return (f"{label:<26} median {statistics.median(values):7.2f} ms   p95 {percentile(values, 0.95):7.2f} ms"
            f"   max {max(values):7.2f} ms")


def build_panel(app: QApplication, exchanges: int):
    thread = Thread("timeline", run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(HUD_CONFIG.width, HUD_CONFIG.panel_height)
    panel.show()
    for i in range(exchanges):
        ctx = TurnContext(prompt=f"Question {i}: how does the setting called profile {i} work?", surface="hud")
        thread.add_prompt(ctx, "claude", target="middleman")
        thread.mark_started(ctx, target="middleman")
        thread.add_part(ctx.exchange_id, "reply", agent="middleman", form="long", shown_on="panel",
                        text=(f"Profile {i} works in two steps. First, $a_{i}$ is read from the file; then "
                              f"\\(b^{i}\\) is applied.\n\n- open the drawer\n- pick **Profile {i}**\n\n"
                              + "It takes a moment. " * 12))
        thread.set_state(ctx.exchange_id, "answered")
    app.processEvents()
    # the panel has been open for a while: the earlier answers' formulas are drawn already
    shared_math_renderer().wait_for_idle(60.0)
    app.processEvents()
    return thread, panel


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chars", type=int, default=80, help="characters per 120 ms step")
    parser.add_argument("--words", type=int, default=3000)
    parser.add_argument("--exchanges", type=int, default=30)
    parser.add_argument("--scrolled-up", action="store_true", help="the reader is not at the bottom")
    args = parser.parse_args()

    app = QApplication.instance() or QApplication(sys.argv)
    thread, panel = build_panel(app, args.exchanges)
    answer = _answer(words=args.words)
    formulas = len(MATH_SPAN.findall(answer))

    ctx = TurnContext(prompt="Explain eigenvalues at length", surface="hud")
    thread.add_prompt(ctx, "claude", target="middleman")
    thread.mark_started(ctx, target="middleman")
    thread.add_part(ctx.exchange_id, "tool", agent="middleman", text="Read")
    app.processEvents()
    if args.scrolled_up:
        panel._adjusting_scroll = True
        panel.verticalScrollBar().setValue(panel.verticalScrollBar().maximum() // 2)
        panel._adjusting_scroll = False

    calls: list[float] = []
    turns: list[float] = []
    off_bottom = 0
    for end in range(args.chars, len(answer) + args.chars, args.chars):
        text = answer[:end]
        t0 = time.perf_counter()
        thread.set_partial(ctx.exchange_id, "middleman", streamable(text))
        t1 = time.perf_counter()
        app.processEvents()  # formulas that finished rendering redraw their view here
        t2 = time.perf_counter()
        off_bottom += 0 if panel.is_at_bottom() else 1
        calls.append((t1 - t0) * 1000.0)
        turns.append((t2 - t1) * 1000.0)
    both = [a + b for a, b in zip(calls, turns)]

    shared_math_renderer().wait_for_idle(60.0)
    app.processEvents()
    t0 = time.perf_counter()
    thread.add_part(ctx.exchange_id, "reply", agent="middleman", text=answer, form="long", shown_on="panel",
                    duration_sec=1.0)
    swap_call = (time.perf_counter() - t0) * 1000.0
    t0 = time.perf_counter()
    app.processEvents()
    swap_turn = (time.perf_counter() - t0) * 1000.0
    thread.set_state(ctx.exchange_id, "answered")

    view = panel.view_for(ctx.exchange_id)
    sealed, live = split_chunks(answer)
    print(f"{args.words}-word answer, {formulas} formulas, {len(answer)} characters; {args.exchanges} exchanges "
          f"already in the panel; {len(calls)} updates of {args.chars} characters"
          f"{' (reader scrolled up)' if args.scrolled_up else ''}")
    print(summary("update (set_partial)", calls))
    print(summary("event loop after it", turns))
    print(summary("update + event loop", both))
    print(f"final swap to one document: {swap_call:.1f} ms in the call, {swap_turn:.1f} ms in the event loop "
          "after it (not under the limit)")
    bar = panel.verticalScrollBar()
    print(f"scroll range {bar.maximum()} px; updates after which the panel was not at the bottom: {off_bottom}"
          f"{' (expected: the reader scrolled up)' if args.scrolled_up else ' (the reader was at the bottom)'}")
    print(f"chunks in the finished text at 350 words: {len(sealed) + 1}; part views in the exchange: "
          f"{len(view.part_views)}; streaming body left: {view.part_views[-1].streaming_body is not None}")
    worst = max(calls)
    print(f"limit {LIMIT_MS:.0f} ms for an update: {'met' if worst <= LIMIT_MS else 'NOT MET'} "
          f"(worst call {worst:.2f} ms, worst call plus event loop {max(both):.2f} ms)")
    panel.close()
    shared_math_renderer().shutdown()
    return 0 if worst <= LIMIT_MS else 1


if __name__ == "__main__":
    sys.exit(main())
