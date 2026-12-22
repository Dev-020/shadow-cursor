"""
The "Hide from screen capture" tray toggle and its startup setting (backlog #031, step S2).

The tray items are plain checkable QActions wired to callbacks, tested the way tests/test_tray.py
tests Quit: against a FakeApp, with nothing shown. The startup setting is a small JSON file
(`{"hide_at_startup": true|false}`); its load, atomic save and the helper `main()` calls are tested
with a `tmp_path` file and a fresh `CaptureExclusion` with a no-op setter (never the singleton).

Run: python -m pytest -q tests/test_capture_toggle.py
"""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

import src
from src import capture_exclusion, config
from src.capture_exclusion import (
    CaptureExclusion,
    apply_hide_at_startup,
    load_hide_at_startup,
    save_hide_at_startup,
)
from src.tray import HIDE_AT_STARTUP_TEXT, HIDE_FROM_CAPTURE_TEXT, QUIT_TEXT, TOGGLE_DASHBOARD_TEXT, install_tray

TRAY_SOURCE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "src", "tray.py")


class FakeApp:
    def quit(self):
        pass

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def make_tray(app):
    """install_tray against a FakeApp; removes every icon it made afterwards."""
    made = []

    def make(**kwargs):
        handle = install_tray(FakeApp(), log=lambda msg: None, **kwargs)
        assert handle is not None, "no system tray on this machine; cannot test the menu wiring"
        made.append(handle)
        return handle

    yield make
    for handle in made:
        handle.tray.hide()


VERSION_TEXT = f"Shadow Cursor {src.__version__}"  # the disabled version line before Quit (#131)


def layout(handle):
    """The menu as text: each item's text, a separator as '---'."""
    return ["---" if action.isSeparator() else action.text() for action in handle.menu.actions()]


# --- The tray items -----------------------------------------------------------------------------

@pytest.mark.medium
def test_the_items_appear_only_with_their_callbacks(make_tray):
    assert layout(make_tray()) == [VERSION_TEXT, QUIT_TEXT]
    only_hide = make_tray(on_hide_from_capture=lambda on: None)
    assert layout(only_hide) == [HIDE_FROM_CAPTURE_TEXT, "---", VERSION_TEXT, QUIT_TEXT]
    assert only_hide.hide_at_startup_action is None
    only_startup = make_tray(on_hide_at_startup=lambda on: None)
    assert layout(only_startup) == [HIDE_AT_STARTUP_TEXT, "---", VERSION_TEXT, QUIT_TEXT]
    assert only_startup.hide_from_capture_action is None


@pytest.mark.medium
def test_no_callbacks_leaves_exactly_the_quit_action(make_tray):
    handle = make_tray(hide_from_capture=True, hide_at_startup=True)  # states without callbacks add nothing
    # Only the disabled version line and Quit: no capture items without their callbacks.
    assert layout(handle) == [VERSION_TEXT, QUIT_TEXT]
    assert handle.hide_from_capture_action is None and handle.hide_at_startup_action is None


@pytest.mark.medium
def test_the_menu_order_is_toggle_separator_capture_items_separator_quit(make_tray):
    handle = make_tray(
        on_toggle_dashboard=lambda: None,
        on_hide_from_capture=lambda on: None,
        on_hide_at_startup=lambda on: None,
    )
    assert layout(handle) == [TOGGLE_DASHBOARD_TEXT, "---", HIDE_FROM_CAPTURE_TEXT, HIDE_AT_STARTUP_TEXT,
                              "---", VERSION_TEXT, QUIT_TEXT]
    assert HIDE_FROM_CAPTURE_TEXT == "Hide from screen capture"
    assert HIDE_AT_STARTUP_TEXT == "Always hide from screen capture at startup"


@pytest.mark.medium
def test_the_items_are_checkable_with_the_initial_checks_from_the_arguments(make_tray):
    handle = make_tray(
        hide_from_capture=True, on_hide_from_capture=lambda on: None,
        hide_at_startup=False, on_hide_at_startup=lambda on: None,
    )
    for action in (handle.hide_from_capture_action, handle.hide_at_startup_action):
        assert action.isCheckable()
    assert handle.hide_from_capture_action.isChecked()
    assert not handle.hide_at_startup_action.isChecked()

    swapped = make_tray(
        hide_from_capture=False, on_hide_from_capture=lambda on: None,
        hide_at_startup=True, on_hide_at_startup=lambda on: None,
    )
    assert not swapped.hide_from_capture_action.isChecked()
    assert swapped.hide_at_startup_action.isChecked()


@pytest.mark.medium
def test_triggering_an_item_calls_its_callback_with_the_new_checked_state(make_tray):
    hide_calls, startup_calls = [], []
    handle = make_tray(
        on_hide_from_capture=hide_calls.append,
        hide_at_startup=True, on_hide_at_startup=startup_calls.append,
    )
    handle.hide_from_capture_action.trigger()
    handle.hide_from_capture_action.trigger()
    handle.hide_at_startup_action.trigger()
    assert hide_calls == [True, False]
    assert startup_calls == [False]
    assert handle.hide_from_capture_action.isChecked() is False
    assert handle.hide_at_startup_action.isChecked() is False


def test_the_tray_module_does_not_import_the_capture_guard():
    source = open(TRAY_SOURCE_PATH, encoding="utf-8").read()
    imports = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
    assert not [line for line in imports if "capture_exclusion" in line or "win32" in line]


@pytest.mark.medium
def test_the_toggle_drives_a_guard_end_to_end(make_tray):
    """The wiring `main()` does: the first item's callback is the guard's `set_hidden`."""
    calls = []
    guard = CaptureExclusion(lambda hwnd, affinity: calls.append((hwnd, affinity)) or True,
                             lambda hwnd: True, lambda msg: None)
    guard.register(101)
    handle = make_tray(on_hide_from_capture=guard.set_hidden)
    handle.hide_from_capture_action.trigger()
    assert guard.hidden and calls[-1] == (101, capture_exclusion.WDA_EXCLUDEFROMCAPTURE)
    handle.hide_from_capture_action.trigger()
    assert not guard.hidden and calls[-1] == (101, capture_exclusion.WDA_NONE)


# --- The startup setting file -------------------------------------------------------------------

@pytest.mark.medium
def test_a_missing_file_means_false_and_logs_nothing(tmp_path):
    logs = []
    assert load_hide_at_startup(str(tmp_path / "capture.json"), logs.append) is False
    assert logs == []


@pytest.mark.medium
@pytest.mark.parametrize("text, expected", [
    ('{"hide_at_startup": true}', True),
    ('{"hide_at_startup": false}', False),
    ('{}', False),
])
def test_a_valid_file_gives_its_value(tmp_path, text, expected):
    path = tmp_path / "capture.json"
    path.write_text(text, encoding="utf-8")
    logs = []
    assert load_hide_at_startup(str(path), logs.append) is expected
    assert logs == []


@pytest.mark.medium
@pytest.mark.parametrize("text", [
    "{not json",
    "",
    "[true]",
    '"yes"',
    '{"hide_at_startup": "true"}',
    '{"hide_at_startup": 1}',
    '{"hide_at_startup": null}',
])
def test_a_malformed_or_wrongly_typed_file_means_false_and_logs_once(tmp_path, text):
    path = tmp_path / "capture.json"
    path.write_text(text, encoding="utf-8")
    logs = []
    assert load_hide_at_startup(str(path), logs.append) is False
    assert len(logs) == 1 and str(path) in logs[0]


@pytest.mark.medium
def test_an_unreadable_file_means_false_and_logs_once(tmp_path):
    folder = tmp_path / "capture.json"
    folder.mkdir()  # opening a folder as a file fails with an OS error other than "not found"
    logs = []
    assert load_hide_at_startup(str(folder), logs.append) is False
    assert len(logs) == 1 and str(folder) in logs[0]


@pytest.mark.medium
def test_a_non_utf8_file_means_false_and_logs_once(tmp_path):
    path = tmp_path / "capture.json"
    path.write_bytes(b"\xff\xfe\x00{")
    logs = []
    assert load_hide_at_startup(str(path), logs.append) is False
    assert len(logs) == 1


@pytest.mark.medium
def test_save_then_load_round_trips_and_creates_the_folder(tmp_path):
    path = tmp_path / "nested" / "capture.json"
    assert save_hide_at_startup(str(path), True) is True
    assert json.loads(path.read_text(encoding="utf-8")) == {"hide_at_startup": True}
    assert load_hide_at_startup(str(path)) is True
    assert save_hide_at_startup(str(path), False) is True
    assert load_hide_at_startup(str(path)) is False
    assert [p.name for p in path.parent.iterdir()] == ["capture.json"], "a temporary file was left behind"


@pytest.mark.medium
def test_save_is_atomic_when_the_replace_fails(tmp_path, monkeypatch):
    path = tmp_path / "capture.json"
    assert save_hide_at_startup(str(path), True)
    before = path.read_text(encoding="utf-8")

    def broken_replace(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(capture_exclusion.os, "replace", broken_replace)
    logs = []
    assert save_hide_at_startup(str(path), False, logs.append) is False
    assert path.read_text(encoding="utf-8") == before, "a failed save changed the file"
    assert [p.name for p in tmp_path.iterdir()] == ["capture.json"], "the temporary file was not cleaned up"
    assert len(logs) == 1 and str(path) in logs[0]


@pytest.mark.medium
def test_save_never_raises_when_the_folder_cannot_be_made(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder", encoding="utf-8")
    logs = []
    assert save_hide_at_startup(str(blocker / "capture.json"), True, logs.append) is False
    assert len(logs) == 1


def test_the_default_path_comes_from_the_config():
    expected = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                            "ShadowCursor", "capture.json")
    assert config.CaptureConfig().settings_path == expected
    assert config.CAPTURE_CONFIG.settings_path == expected
    assert config.CaptureConfig(settings_path="x.json").settings_path == "x.json"


# --- The startup helper main() calls ------------------------------------------------------------

def make_guard():
    calls, logs = [], []
    guard = CaptureExclusion(lambda hwnd, affinity: calls.append((hwnd, affinity)) or True,
                             lambda hwnd: True, logs.append)
    return guard, calls, logs


@pytest.mark.medium
def test_the_startup_value_sets_the_toggle(tmp_path):
    path = tmp_path / "capture.json"
    save_hide_at_startup(str(path), True)
    guard, calls, logs = make_guard()
    assert apply_hide_at_startup(guard, str(path), logs.append) is True
    assert guard.hidden
    assert logs == ["[Shadow Cursor] Hidden from screen capture: on"]
    guard.register(101)  # a window shown after startup comes up excluded
    assert calls[-1] == (101, capture_exclusion.WDA_EXCLUDEFROMCAPTURE)


@pytest.mark.medium
def test_without_the_file_the_toggle_starts_off_and_silent(tmp_path):
    guard, calls, logs = make_guard()
    assert apply_hide_at_startup(guard, str(tmp_path / "capture.json"), logs.append) is False
    assert not guard.hidden
    assert logs == [] and calls == []
    guard.register(101)
    assert calls[-1] == (101, capture_exclusion.WDA_NONE)


@pytest.mark.medium
def test_a_bad_file_starts_capturable_with_one_log_line(tmp_path):
    path = tmp_path / "capture.json"
    path.write_text("{oops", encoding="utf-8")
    guard, _calls, logs = make_guard()
    assert apply_hide_at_startup(guard, str(path), logs.append) is False
    assert not guard.hidden
    assert len(logs) == 1 and str(path) in logs[0]


@pytest.mark.medium
def test_ticking_the_startup_item_does_not_change_the_current_session(tmp_path):
    """main() wires the startup item to a save only: the session toggle is not touched."""
    path = tmp_path / "capture.json"
    guard, _calls, _logs = make_guard()
    on_hide_at_startup = lambda on: save_hide_at_startup(str(path), on)
    on_hide_at_startup(True)
    assert not guard.hidden
    assert load_hide_at_startup(str(path)) is True


@pytest.mark.medium
def test_capture_json_with_utf8_bom_loads_cleanly(tmp_path):
    path = tmp_path / "capture.json"
    path.write_text('{"hide_at_startup": true}\n', encoding="utf-8-sig")
    logs = []
    assert load_hide_at_startup(str(path), logs.append) is True
    assert logs == []
