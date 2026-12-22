"""
#038 O7 step R1 (internal notes decision 20; plan Q6): the tray toast's rate cap,
`ToastLimiter`, alone -- a driven clock, no tray, no Qt.
Run: python -m pytest tests/test_orchestration_toasts.py
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration.toasts import Toast, ToastLimiter


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_the_first_toast_is_shown_at_once():
    limiter = ToastLimiter(60, clock=Clock())
    assert limiter.offer("run-0021", "attention", "Run run-0021 is done.") == Toast(
        title="Shadow Cursor · run-0021", text="Run run-0021 is done.", urgency="attention", run_id="run-0021",
    )


def test_info_never_toasts_and_isnt_held():
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    assert limiter.offer("run-0021", "info", "fyi") is None
    assert limiter.held == 0
    clock.now += 120
    assert limiter.flush() is None
    assert limiter.offer("run-0021", "urgent", "broke") is not None  # info didn't use the minute


def test_within_the_interval_notices_are_held_and_coalesced_with_the_count_and_latest_text():
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    assert limiter.offer("run-0021", "attention", "first") is not None
    clock.now += 10
    assert limiter.offer("run-0021", "attention", "second") is None
    clock.now += 10
    assert limiter.offer("run-0021", "urgent", "third") is None
    clock.now += 10
    assert limiter.offer("run-0021", "attention", "fourth") is None
    assert limiter.held == 3
    clock.now += 29.9
    assert limiter.flush() is None  # 59.9 s since the first

    clock.now += 0.1
    toast = limiter.flush()
    assert toast.count == 3
    assert toast.text == "3 more notices from run-0021\nfourth"
    assert toast.title == "Shadow Cursor · run-0021"
    assert toast.urgency == "urgent"  # the highest among them: the tray's warning icon
    assert limiter.held == 0 and limiter.flush() is None

    clock.now += 1
    assert limiter.offer("run-0021", "attention", "fifth") is None  # the minute starts again


def test_a_notice_after_the_interval_joins_the_held_ones_in_one_toast():
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    limiter.offer("run-0021", "attention", "first")
    clock.now += 5
    limiter.offer("run-0021", "attention", "second")
    clock.now += 100
    toast = limiter.offer("run-0022", "attention", "from the next run")
    assert toast.count == 2
    assert toast.text == "2 more notices from run-0021 and run-0022\nfrom the next run"
    assert toast.title == "Shadow Cursor · run-0022" and toast.urgency == "attention"


def test_a_single_held_notice_is_shown_as_itself():
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    limiter.offer("run-0021", "attention", "first")
    clock.now += 1
    limiter.offer("run-0021", "attention", "second")
    clock.now += 60
    toast = limiter.flush()
    assert (toast.text, toast.count) == ("second", 1)


def test_the_interval_comes_from_the_config():
    assert ORCHESTRATION_CONFIG.toast_min_interval_sec == 60.0
    clock = Clock()
    limiter = ToastLimiter(clock=clock)
    assert limiter.min_interval_sec == 60.0
    limiter.offer("run-0021", "attention", "a")
    clock.now += 59
    assert limiter.offer("run-0021", "attention", "b") is None
    clock.now += 1
    assert limiter.flush().text == "b"


# ---------------------------------------------------------------------------
# #038 issue 21: toast text is short; the full text stays in Chat
# ---------------------------------------------------------------------------

from src.orchestration.toasts import FULL_TEXT_NOTE, TOAST_TEXT_MAX_CHARS, short_toast_text  # noqa: E402

CUT_SUFFIX = "…" + chr(10) + FULL_TEXT_NOTE


def test_short_text_is_unchanged():
    assert short_toast_text("Run run-0021 is done.") == "Run run-0021 is done."
    exact = "x" * TOAST_TEXT_MAX_CHARS
    assert short_toast_text(exact) == exact
    assert TOAST_TEXT_MAX_CHARS == 120


def test_long_text_is_cut_at_a_sentence_end_with_an_ellipsis_and_the_note():
    text = ("The worker finished its task and asked for a merge. "
            "The merge touched AGENTS.md, which needs your approval before anything lands on main today.")
    short = short_toast_text(text)
    assert len(short) <= TOAST_TEXT_MAX_CHARS
    assert short == "The worker finished its task and asked for a merge" + CUT_SUFFIX


def test_without_a_sentence_end_it_is_cut_at_a_word_boundary():
    words = " ".join(f"word{n}" for n in range(40))
    short = short_toast_text(words)
    assert len(short) <= TOAST_TEXT_MAX_CHARS and short.endswith(CUT_SUFFIX)
    kept = short[: -len(CUT_SUFFIX)]
    assert words.startswith(kept) and words[len(kept)] == " "  # whole words only


def test_one_endless_word_is_cut_inside_it():
    short = short_toast_text("a" * 500)
    assert len(short) == TOAST_TEXT_MAX_CHARS and short == "a" * (TOAST_TEXT_MAX_CHARS - len(CUT_SUFFIX)) + CUT_SUFFIX


def test_spaces_are_collapsed_and_line_breaks_kept():
    assert short_toast_text("2 more notices from run-0021" + chr(10) + "  the   latest  ") == (
        "2 more notices from run-0021" + chr(10) + "the latest")


def test_the_limiter_shortens_a_toast_and_keeps_its_title():
    limiter = ToastLimiter(60, clock=Clock())
    long_text = "The run needs you. " + "Details follow here. " * 20
    toast = limiter.offer("run-0021", "urgent", long_text)
    assert toast.title == "Shadow Cursor · run-0021"
    assert len(toast.text) <= TOAST_TEXT_MAX_CHARS and toast.text.endswith(CUT_SUFFIX)


def test_a_coalesced_toast_is_shortened_too_and_keeps_its_count_line():
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    limiter.offer("run-0021", "attention", "first")
    limiter.offer("run-0021", "attention", "second")
    limiter.offer("run-0021", "attention", "x " * 200)
    clock.now += 61
    toast = limiter.flush()
    assert toast.text.startswith("2 more notices from run-0021" + chr(10))
    assert len(toast.text) <= TOAST_TEXT_MAX_CHARS and toast.text.endswith(CUT_SUFFIX)


# ---------------------------------------------------------------------------
# Review nit N9: the minimum length, an empty notice, many runs in one toast
# ---------------------------------------------------------------------------

from src.orchestration.toasts import NO_TEXT, TOAST_TEXT_MIN_CHARS  # noqa: E402


def test_max_chars_is_clamped_to_the_documented_minimum():
    assert TOAST_TEXT_MIN_CHARS == 40
    for tiny in (0, 1, 10, 21, TOAST_TEXT_MIN_CHARS):
        short = short_toast_text("word " * 40, max_chars=tiny)
        assert len(short) <= TOAST_TEXT_MIN_CHARS and short.endswith(CUT_SUFFIX)
        assert short == short_toast_text("word " * 40, max_chars=TOAST_TEXT_MIN_CHARS)
    assert short_toast_text("a short one", max_chars=5) == "a short one"  # fits the minimum
    for limit in (41, 60, 120, 200):
        assert len(short_toast_text("x" * 500, max_chars=limit)) == limit


def test_a_notice_with_no_text_gives_a_non_empty_body():
    for blank in ("", "   ", "\n\n\n", " \r\n \t "):
        toast = ToastLimiter(0, clock=Clock()).offer("run-0021", "urgent", blank)
        assert toast.text == NO_TEXT
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    limiter.offer("run-0021", "attention", "first")
    limiter.offer("run-0021", "attention", "second")
    limiter.offer("run-0021", "attention", "  \n  ")
    clock.now += 61
    assert limiter.flush().text == "2 more notices from run-0021\n" + NO_TEXT


def test_many_runs_are_counted_so_the_latest_notice_keeps_room():
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    limiter.offer("run-0001", "attention", "first")
    for i in range(2, 12):
        limiter.offer(f"run-{i:04d}", "attention", f"notice {i} " + "z " * 80)
    clock.now += 61
    toast = limiter.flush()
    assert toast.count == 10
    assert toast.text.startswith("10 more notices from 10 runs\nnotice 11 z")
    assert len(toast.text) <= TOAST_TEXT_MAX_CHARS and toast.text.endswith(CUT_SUFFIX)


def test_a_few_runs_that_fit_are_still_named():
    clock = Clock()
    limiter = ToastLimiter(60, clock=clock)
    limiter.offer("run-0001", "attention", "first")
    limiter.offer("run-0002", "attention", "second")
    limiter.offer("run-0003", "urgent", "third")
    clock.now += 61
    assert limiter.flush().text == "2 more notices from run-0002 and run-0003\nthird"
