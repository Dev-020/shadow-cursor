"""
The capture guard (backlog #031): Shadow Cursor's windows are capturable by default and excluded
from screen capture only while Shadow Cursor takes its own screenshot, or while the session toggle
"Hide from screen capture" is on.

Every test injects a recording affinity setter and a fake `IsWindow`, so no real window is touched.
The last block checks that both grabs in `src/screen_capture.py` run inside the guard, with a fake
`mss`.

Run: python -m pytest -q tests/test_capture_exclusion.py
"""

import os
import sys
import threading

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from src import capture_exclusion, screen_capture, win32_window
from src.capture_exclusion import WDA_EXCLUDEFROMCAPTURE, WDA_NONE, CaptureExclusion


class Recorder:
    """A fake `SetWindowDisplayAffinity` plus `IsWindow` that remembers every call."""

    def __init__(self):
        self.calls = []        # (hwnd, affinity), in order
        self.affinity = {}     # hwnd -> the last affinity set
        self.dead = set()      # hwnds IsWindow reports as gone
        self.failing = set()   # hwnds whose SetWindowDisplayAffinity returns false
        self.raising = set()   # hwnds whose SetWindowDisplayAffinity raises
        self.logged = []
        self._lock = threading.Lock()

    def set_affinity(self, hwnd, affinity):
        with self._lock:
            self.calls.append((hwnd, affinity))
            if hwnd in self.raising:
                raise OSError("boom")
            if hwnd in self.failing:
                return False
            self.affinity[hwnd] = affinity
            return True

    def is_window(self, hwnd):
        return hwnd not in self.dead

    def guard(self):
        return CaptureExclusion(self.set_affinity, self.is_window, self.logged.append)

    def calls_with(self, affinity):
        return [call for call in self.calls if call[1] == affinity]


@pytest.fixture
def rec():
    return Recorder()


def test_the_affinity_constants_match_win32_window():
    assert capture_exclusion.WDA_EXCLUDEFROMCAPTURE == win32_window.WDA_EXCLUDEFROMCAPTURE == 0x11
    assert capture_exclusion.WDA_NONE == 0


def test_a_registered_window_is_capturable_by_default(rec):
    guard = rec.guard()
    guard.register(101)
    assert rec.affinity == {101: WDA_NONE}
    assert not guard.excluded and not guard.hidden


def test_registering_the_same_window_twice_is_harmless(rec):
    guard = rec.guard()
    guard.register(101)
    guard.register(101)
    with guard.during_capture():
        pass
    assert rec.affinity == {101: WDA_NONE}
    # one exclusion and one restore for the one window, not two of each
    assert len(rec.calls_with(WDA_EXCLUDEFROMCAPTURE)) == 1


def test_during_capture_excludes_every_window_then_restores_them(rec):
    guard = rec.guard()
    for hwnd in (101, 102, 103):
        guard.register(hwnd)
    with guard.during_capture():
        assert guard.excluded
        assert rec.affinity == {101: WDA_EXCLUDEFROMCAPTURE, 102: WDA_EXCLUDEFROMCAPTURE,
                                103: WDA_EXCLUDEFROMCAPTURE}
    assert not guard.excluded
    assert rec.affinity == {101: WDA_NONE, 102: WDA_NONE, 103: WDA_NONE}


def test_the_windows_are_restored_when_the_body_raises(rec):
    guard = rec.guard()
    guard.register(101)
    with pytest.raises(RuntimeError, match="grab failed"):
        with guard.during_capture():
            raise RuntimeError("grab failed")
    assert rec.affinity == {101: WDA_NONE}
    assert not guard.excluded
    # and the next capture still works: the counter did not stay at one
    with guard.during_capture():
        assert rec.affinity == {101: WDA_EXCLUDEFROMCAPTURE}
    assert rec.affinity == {101: WDA_NONE}


def test_nested_captures_exclude_once_and_restore_after_the_last(rec):
    guard = rec.guard()
    guard.register(101)
    rec.calls.clear()
    with guard.during_capture():
        with guard.during_capture():
            assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE
        assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE, "the inner capture restored too early"
        assert guard.excluded
    assert rec.affinity[101] == WDA_NONE
    assert rec.calls == [(101, WDA_EXCLUDEFROMCAPTURE), (101, WDA_NONE)]


@pytest.mark.medium
def test_overlapping_captures_from_two_threads_exclude_once_and_restore_after_the_last(rec):
    guard = rec.guard()
    guard.register(101)
    rec.calls.clear()
    a_in, b_in, a_may_leave, b_may_leave = (threading.Event() for _ in range(4))
    seen = {}

    def capture_a():
        with guard.during_capture():
            a_in.set()
            assert a_may_leave.wait(5)

    def capture_b():
        assert a_in.wait(5)
        with guard.during_capture():
            b_in.set()
            assert b_may_leave.wait(5)

    thread_a = threading.Thread(target=capture_a)
    thread_b = threading.Thread(target=capture_b)
    thread_a.start()
    thread_b.start()
    assert b_in.wait(5)
    a_may_leave.set()
    thread_a.join(5)
    seen["after a left"] = rec.affinity[101]
    b_may_leave.set()
    thread_b.join(5)

    assert seen["after a left"] == WDA_EXCLUDEFROMCAPTURE, "A left and restored the windows under B"
    assert rec.affinity[101] == WDA_NONE
    assert rec.calls == [(101, WDA_EXCLUDEFROMCAPTURE), (101, WDA_NONE)]
    assert not guard.excluded


@pytest.mark.medium
def test_many_captures_on_threads_leave_the_windows_capturable(rec):
    guard = rec.guard()
    guard.register(101)

    def hammer():
        for _ in range(50):
            with guard.during_capture():
                assert guard.excluded

    threads = [threading.Thread(target=hammer) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not guard.excluded
    assert rec.affinity[101] == WDA_NONE


def test_a_window_registered_during_a_capture_is_excluded_at_once_and_restored_with_the_rest(rec):
    guard = rec.guard()
    guard.register(101)
    with guard.during_capture():
        guard.register(202)
        assert rec.affinity[202] == WDA_EXCLUDEFROMCAPTURE
    assert rec.affinity == {101: WDA_NONE, 202: WDA_NONE}


def test_hidden_excludes_everything_and_a_capture_leaves_it_excluded(rec):
    guard = rec.guard()
    guard.register(101)
    guard.set_hidden(True)
    assert guard.hidden and guard.excluded
    assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE
    rec.calls.clear()
    with guard.during_capture():
        assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE
    assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE, "a capture restored the windows under the toggle"
    assert rec.calls_with(WDA_NONE) == []


def test_a_window_registered_while_hidden_is_excluded(rec):
    guard = rec.guard()
    guard.set_hidden(True)
    guard.register(101)
    assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE


def test_hidden_off_restores_the_windows(rec):
    guard = rec.guard()
    guard.register(101)
    guard.set_hidden(True)
    guard.set_hidden(False)
    assert rec.affinity[101] == WDA_NONE
    assert not guard.hidden and not guard.excluded


def test_hidden_off_during_a_capture_restores_only_when_the_capture_ends(rec):
    guard = rec.guard()
    guard.register(101)
    guard.set_hidden(True)
    with guard.during_capture():
        guard.set_hidden(False)
        assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE, "the toggle restored the windows mid-capture"
        assert guard.excluded
    assert rec.affinity[101] == WDA_NONE
    assert not guard.excluded


def test_hidden_on_during_a_capture_keeps_the_windows_excluded_after_it(rec):
    guard = rec.guard()
    guard.register(101)
    with guard.during_capture():
        guard.set_hidden(True)
    assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE


def test_each_change_of_the_toggle_is_logged_and_a_repeat_is_not(rec):
    guard = rec.guard()
    guard.set_hidden(True)
    guard.set_hidden(True)
    guard.set_hidden(False)
    guard.set_hidden(False)
    assert rec.logged == ["[Shadow Cursor] Hidden from screen capture: on",
                          "[Shadow Cursor] Hidden from screen capture: off"]


def test_a_dead_window_is_pruned_and_never_touched_again(rec):
    guard = rec.guard()
    guard.register(101)
    guard.register(202)
    rec.dead.add(101)
    rec.calls.clear()
    with guard.during_capture():
        pass
    assert {hwnd for hwnd, _ in rec.calls} == {202}
    rec.calls.clear()
    rec.dead.clear()  # even if the number is reused later, it only comes back by registering again
    with guard.during_capture():
        pass
    assert {hwnd for hwnd, _ in rec.calls} == {202}


def test_a_window_that_is_already_dead_when_registered_is_not_kept(rec):
    guard = rec.guard()
    rec.dead.add(101)
    guard.register(101)
    assert rec.calls == []
    rec.dead.clear()
    with guard.during_capture():
        pass
    assert rec.calls == []


def test_a_failing_setter_is_logged_once_and_the_capture_still_runs(rec):
    guard = rec.guard()
    rec.failing.add(101)
    guard.register(101)
    guard.register(202)
    ran = []
    for _ in range(3):
        with guard.during_capture():
            ran.append(True)
    assert ran == [True, True, True]
    assert rec.logged == ["[Shadow Cursor] Could not change capture visibility of window 0x65"]
    assert rec.affinity[202] == WDA_NONE, "one window's failure stopped the others from being restored"


def test_a_raising_setter_is_logged_and_never_raised(rec):
    guard = rec.guard()
    rec.raising.add(101)
    guard.register(101)
    guard.register(202)
    with guard.during_capture():
        assert rec.affinity[202] == WDA_EXCLUDEFROMCAPTURE
    guard.set_hidden(True)
    guard.set_hidden(False)
    assert [line for line in rec.logged if "Could not change" in line] == [
        "[Shadow Cursor] Could not change capture visibility of window 0x65"
    ]
    assert rec.affinity[202] == WDA_NONE


def test_a_raising_is_window_counts_as_alive(rec):
    def broken(hwnd):
        raise OSError("boom")

    guard = CaptureExclusion(rec.set_affinity, broken, rec.logged.append)
    guard.register(101)
    with guard.during_capture():
        assert rec.affinity[101] == WDA_EXCLUDEFROMCAPTURE


def test_the_default_guard_works_without_injected_functions():
    guard = CaptureExclusion(log=lambda msg: None)
    assert not guard.excluded
    with guard.during_capture():
        assert guard.excluded
    assert not guard.excluded
    guard.set_hidden(True)
    assert guard.hidden
    guard.set_hidden(False)


def test_raising_log_on_failed_affinity_does_not_leak_counter_or_skip_restore(rec):
    calls = 0

    def broken_log(_msg):
        nonlocal calls
        calls += 1
        raise BrokenPipeError("closed stdout")

    guard = CaptureExclusion(rec.set_affinity, rec.is_window, log=broken_log)
    guard.register(101)
    rec.failing.add(101)
    with guard.during_capture():
        assert calls == 1
        assert guard.excluded
    assert not guard.excluded


def test_log_callback_reading_excluded_does_not_deadlock(rec):
    seen = []
    guard = CaptureExclusion(rec.set_affinity, rec.is_window, log=lambda _msg: seen.append(guard.excluded))
    guard.register(101)
    rec.failing.add(101)
    with guard.during_capture():
        assert seen == [True]
    assert len(seen) == 1


def test_pre_increment_interrupt_in_during_capture_does_not_steal_active_capture(rec):
    class _PreIncrementInterrupt(BaseException):
        pass

    class _InterruptOnceLock:
        def __init__(self, inner):
            self._inner = inner
            self.trip = False

        def __enter__(self):
            if self.trip:
                self.trip = False
                raise _PreIncrementInterrupt()
            return self._inner.__enter__()

        def __exit__(self, exc_type, exc_val, exc_tb):
            return self._inner.__exit__(exc_type, exc_val, exc_tb)

    guard = rec.guard()
    guard.register(101)
    guard._lock = _InterruptOnceLock(guard._lock)
    with guard.during_capture():
        assert guard.excluded
        rec.calls.clear()
        guard._lock.trip = True
        with pytest.raises(_PreIncrementInterrupt):
            with guard.during_capture():
                pass
        assert guard.excluded
        assert rec.calls == []
    assert not guard.excluded


def test_the_module_imports_neither_qt_nor_win32_window():
    source = open(capture_exclusion.__file__, encoding="utf-8").read()
    imports = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
    assert not [line for line in imports if "PyQt6" in line or "win32_window" in line or "win32gui" in line]


@pytest.mark.medium
def test_the_affinity_lock_is_not_held_during_the_body(rec):
    """The grab runs outside the lock: another thread can read the state while a capture runs."""
    guard = rec.guard()
    guard.register(101)
    observed = []
    with guard.during_capture():
        thread = threading.Thread(target=lambda: observed.append(guard.excluded))
        thread.start()
        thread.join(5)
    assert observed == [True], "the guard's lock was held across the body (or the state was wrong)"


# --- both grabs in src/screen_capture.py run inside the guard ---------------------------------

class _FakeShot:
    size = (4, 2)
    bgra = bytes(4 * 2 * 4)


class _FakeSct:
    monitors = [
        {"left": 0, "top": 0, "width": 4, "height": 2},
        {"left": 0, "top": 0, "width": 4, "height": 2},
    ]

    def __init__(self, seen, guard, rec, fail):
        self._seen, self._guard, self._rec, self._fail = seen, guard, rec, fail

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def grab(self, monitor):
        self._seen.append({"excluded": self._guard.excluded, "affinity": dict(self._rec.affinity)})
        if self._fail:
            raise RuntimeError("grab failed")
        return _FakeShot()


class _FakeMss:
    def __init__(self, guard, rec, fail=False):
        self.seen = []
        self._guard, self._rec, self._fail = guard, rec, fail

    def mss(self):
        return _FakeSct(self.seen, self._guard, self._rec, self._fail)


@pytest.fixture
def grabbed(monkeypatch, rec):
    """A guard with one registered window, installed in `screen_capture`, and a fake `mss`."""
    guard = rec.guard()
    guard.register(101)
    monkeypatch.setattr(screen_capture, "CAPTURE_EXCLUSION", guard)
    fake = _FakeMss(guard, rec)
    monkeypatch.setattr(screen_capture, "mss", fake)
    return fake, guard, rec


@pytest.mark.medium
def test_capture_cursor_monitor_to_file_grabs_inside_the_guard(grabbed, tmp_path):
    fake, guard, rec = grabbed
    screen_capture.capture_cursor_monitor_to_file(str(tmp_path))
    assert [shot["excluded"] for shot in fake.seen] == [True]
    assert fake.seen[0]["affinity"] == {101: WDA_EXCLUDEFROMCAPTURE}
    assert not guard.excluded and rec.affinity == {101: WDA_NONE}


def test_capture_screen_grabs_inside_the_guard(grabbed):
    fake, guard, rec = grabbed
    result = screen_capture.capture_screen(monitor_idx=1)
    assert result["status"] == "ok"
    assert [shot["excluded"] for shot in fake.seen] == [True]
    assert fake.seen[0]["affinity"] == {101: WDA_EXCLUDEFROMCAPTURE}
    assert not guard.excluded and rec.affinity == {101: WDA_NONE}


@pytest.mark.medium
def test_a_failing_grab_leaves_the_windows_capturable(grabbed, tmp_path, monkeypatch):
    fake, guard, rec = grabbed
    fake._fail = True
    with pytest.raises(RuntimeError, match="grab failed"):
        screen_capture.capture_cursor_monitor_to_file(str(tmp_path))
    with pytest.raises(RuntimeError, match="grab failed"):
        screen_capture.capture_screen(monitor_idx=1)
    assert not guard.excluded and rec.affinity == {101: WDA_NONE}


def test_every_grab_in_screen_capture_is_inside_the_guard():
    """Static guard: a new `sct.grab(` added without `during_capture()` above it is caught."""
    lines = open(screen_capture.__file__, encoding="utf-8").read().splitlines()
    grabs = [i for i, line in enumerate(lines) if ".grab(" in line]
    assert len(grabs) == 2
    for i in grabs:
        assert "CAPTURE_EXCLUSION.during_capture()" in lines[i - 1], (
            f"line {i + 1} grabs the screen outside the capture guard: the model would see Shadow Cursor"
        )


def test_protection_docstring_mentions_capture_guard():
    from src.overlay.protection import protect_layer_handle
    assert "registered with the capture guard (#031)" in (protect_layer_handle.__doc__ or "")


@pytest.mark.medium
def test_no_screen_grab_outside_screen_capture():
    """Static scan (#093 item 5): no module in src/ besides screen_capture.py imports or calls screen-grab APIs."""
    import ast
    from pathlib import Path

    src_root = Path(screen_capture.__file__).resolve().parent
    allowed = Path(screen_capture.__file__).resolve()
    forbidden = {"mss", "ImageGrab", "grabWindow", "PrintWindow", "BitBlt"}
    offenders = []
    for py_file in sorted(src_root.rglob("*.py")):
        if py_file.resolve() == allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in forbidden:
                        offenders.append(f"{py_file.relative_to(src_root)}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                if mod in forbidden or any(a.name in forbidden for a in node.names):
                    offenders.append(f"{py_file.relative_to(src_root)}:{node.lineno} from {node.module}")
            elif isinstance(node, ast.Name) and node.id in forbidden:
                offenders.append(f"{py_file.relative_to(src_root)}:{node.lineno} {node.id}")
            elif isinstance(node, ast.Attribute) and node.attr in forbidden:
                offenders.append(f"{py_file.relative_to(src_root)}:{node.lineno} .{node.attr}")
    assert offenders == []
