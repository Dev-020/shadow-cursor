"""
The screenshot archive (backlog #032, acceptance criterion #1): captures leave an engine's
working folder only into %LOCALAPPDATA%\\ShadowCursor\\archive\\screenshots\\<YYYY-MM-DD>\\,
and nothing is ever deleted. No display and no real screen grab needed: the sweep is a pure
function, and the one test that goes through capture_cursor_monitor_to_file fakes mss.
Run: python -m pytest tests/test_screenshot_archive.py
"""

import glob
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.transcript import archive_capture, local_day, sweep_captures
import pytest

pytestmark = pytest.mark.medium

NOW = 1_800_000_000.0  # fixed clock, so the tests never depend on the real one


def make_captures(folder, count, age_sec=1000.0, now=NOW, base_ms=None):
    """`count` capture files named like real ones (screen-<epoch ms>.jpg), all `age_sec` old."""
    os.makedirs(folder, exist_ok=True)
    base_ms = int((now - age_sec) * 1000) if base_ms is None else base_ms
    paths = []
    for index in range(count):
        path = os.path.join(folder, f"screen-{base_ms + index}.jpg")
        with open(path, "wb") as f:
            f.write(b"jpeg-bytes")
        os.utime(path, (now - age_sec, now - age_sec))
        paths.append(path)
    return paths


def archived_files(archive_dir):
    return sorted(glob.glob(os.path.join(archive_dir, "*", "*.jpg")))


def test_surplus_captures_are_archived_and_none_are_deleted(tmp_path):
    working, archive = str(tmp_path / "claude"), str(tmp_path / "archive")
    paths = make_captures(working, 12)

    moved = sweep_captures(working, archive, keep=10, stale_after_sec=300.0, now=NOW)

    assert len(moved) == 2
    # The newest ten stay where a turn can still use them
    assert sorted(glob.glob(os.path.join(working, "screen-*.jpg"))) == paths[2:]
    # The two oldest are in the archive, under the day they were taken, and nothing was lost
    assert archived_files(archive) == sorted(moved)
    assert len(archived_files(archive)) + len(glob.glob(os.path.join(working, "*.jpg"))) == 12
    day = local_day(NOW - 1000.0)
    assert all(os.path.basename(os.path.dirname(path)) == day for path in moved)
    assert [os.path.basename(path) for path in moved] == [os.path.basename(path) for path in paths[:2]]


def test_a_recent_capture_is_left_alone_even_beyond_the_keep_limit(tmp_path):
    """A queue deeper than `keep` must not lose the screenshot a waiting turn will send."""
    working, archive = str(tmp_path / "agy"), str(tmp_path / "archive")
    paths = make_captures(working, 12, age_sec=5.0)

    moved = sweep_captures(working, archive, keep=10, stale_after_sec=300.0, now=NOW)

    assert moved == []
    assert sorted(glob.glob(os.path.join(working, "screen-*.jpg"))) == paths
    assert archived_files(archive) == []


def test_archive_capture_moves_one_file_and_reports_the_new_path(tmp_path):
    working, archive = str(tmp_path / "claude"), str(tmp_path / "archive")
    path = make_captures(working, 1)[0]

    target, archived = archive_capture(path, archive, when=NOW)

    assert archived is True
    assert os.path.isfile(target)
    assert not os.path.exists(path)
    assert os.path.dirname(target) == os.path.join(archive, local_day(NOW))


def test_an_already_archived_capture_is_not_moved_again(tmp_path):
    archive = str(tmp_path / "archive")
    day_dir = os.path.join(archive, local_day(NOW))
    path = make_captures(day_dir, 1)[0]

    target, archived = archive_capture(path, archive, when=NOW)

    assert (target, archived) == (path, True)
    assert os.path.isfile(path)


def test_a_name_collision_keeps_both_captures(tmp_path):
    working, archive = str(tmp_path / "claude"), str(tmp_path / "archive")
    first = make_captures(working, 1)[0]
    archive_capture(first, archive, when=NOW)
    second = make_captures(working, 1)[0]  # same name again

    target, archived = archive_capture(second, archive, when=NOW)

    assert archived is True
    assert len(archived_files(archive)) == 2
    assert os.path.basename(target) == f"{os.path.splitext(os.path.basename(first))[0]}-1.jpg"


def test_a_broken_archive_keeps_the_capture_and_does_not_raise(tmp_path):
    working = str(tmp_path / "claude")
    path = make_captures(working, 12)[0]
    blocked = str(tmp_path / "not-a-folder")
    with open(blocked, "w", encoding="utf-8") as f:
        f.write("this is a file, so no day folder can be created inside it")

    assert archive_capture(path, blocked, when=NOW) == (path, False)
    assert sweep_captures(working, blocked, keep=10, stale_after_sec=300.0, now=NOW) == []
    assert len(glob.glob(os.path.join(working, "screen-*.jpg"))) == 12


# ---- the prompt bar's entry point ----------------------------------------

class _FakeShot:
    def __init__(self, width, height):
        self.size = (width, height)
        self.bgra = bytes([30, 60, 90, 255]) * (width * height)


class _FakeSct:
    monitors = [{"left": 0, "top": 0, "width": 64, "height": 40},
                {"left": 0, "top": 0, "width": 64, "height": 40}]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def grab(self, monitor):
        return _FakeShot(monitor["width"], monitor["height"])


def fake_screen(monkeypatch):
    import src.screen_capture as screen_capture
    monkeypatch.setattr(screen_capture.mss, "mss", lambda: _FakeSct())
    monkeypatch.setattr(screen_capture.win32gui, "GetCursorPos", lambda: (10, 10))
    return screen_capture


def test_capture_archives_the_files_the_working_folder_no_longer_needs(tmp_path, monkeypatch):
    screen_capture = fake_screen(monkeypatch)
    working, archive = str(tmp_path / "claude"), str(tmp_path / "archive")
    old = make_captures(working, 2, age_sec=1000.0, now=time.time())

    capture = screen_capture.capture_cursor_monitor_to_file(
        working, keep=1, archive_dir=archive, stale_after_sec=300.0)

    assert os.path.isfile(capture.path)
    assert capture.image_width == 64 and capture.monitor_width == 64
    # Both older captures moved; the one just taken is the newest and stays
    assert len(archived_files(archive)) == 2
    assert [os.path.basename(path) for path in archived_files(archive)] == \
           sorted(os.path.basename(path) for path in old)
    assert glob.glob(os.path.join(working, "screen-*.jpg")) == [capture.path]


def test_capture_without_an_archive_folder_deletes_nothing(tmp_path, monkeypatch):
    screen_capture = fake_screen(monkeypatch)
    working = str(tmp_path / "claude")
    old = make_captures(working, 12, age_sec=1000.0, now=time.time())

    capture = screen_capture.capture_cursor_monitor_to_file(working, keep=1)

    assert sorted(glob.glob(os.path.join(working, "screen-*.jpg"))) == sorted(old + [capture.path])
