"""
#038 O7 live check, issue 21: the app's own identity, so toasts say "Shadow Cursor", not "Python".

`install_app_identity` sets the process's AppUserModelID and registers it per user with a display
name and an icon; `write_app_icon` writes that icon, the tray glyph, as a PNG. Both go through an
injectable seam or a temp path here: no test touches the real registry, the real process id or the
real %LOCALAPPDATA% (tests/conftest.py also swaps the real seam for a recorder).
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import app_identity
from src.app_identity import (APP_DISPLAY_NAME, APP_USER_MODEL_ID, IdentityCalls, install_app_identity,
                              write_app_icon)

# Taken at import, before tests/conftest.py swaps it for a temp path in every test
ORIGINAL_ICON_PATH = app_identity.app_icon_path


class Seam:
    def __init__(self, fail_id=None, fail_register=None):
        self.calls = []
        self.fail_id, self.fail_register = fail_id, fail_register

    def calls_(self):
        def set_app_id(app_id):
            self.calls.append(("set_app_id", app_id))
            if self.fail_id:
                raise self.fail_id

        def register(app_id, name, icon):
            self.calls.append(("register", app_id, name, icon))
            if self.fail_register:
                raise self.fail_register

        return IdentityCalls(set_app_id=set_app_id, register=register)


@pytest.mark.medium
def test_the_seam_is_called_once_with_the_id_the_name_and_the_icon(tmp_path):
    seam, lines = Seam(), []
    icon = tmp_path / "ShadowCursor" / "app-icon.png"
    assert install_app_identity(calls=seam.calls_(), icon_path=icon, platform="win32", log=lines.append) is True
    assert seam.calls == [
        ("set_app_id", "ShadowCursor.App"),
        ("register", "ShadowCursor.App", "Shadow Cursor", str(icon)),
    ]
    assert (APP_USER_MODEL_ID, APP_DISPLAY_NAME) == ("ShadowCursor.App", "Shadow Cursor")
    assert lines == []


@pytest.mark.medium
@pytest.mark.parametrize("fail", ["id", "register", "both"])
def test_failures_are_swallowed_with_one_line(tmp_path, fail):
    seam = Seam(fail_id=OSError("E_ACCESSDENIED") if fail in ("id", "both") else None,
                fail_register=PermissionError("no HKCU") if fail in ("register", "both") else None)
    lines = []
    assert install_app_identity(calls=seam.calls_(), icon_path=tmp_path / "i.png", platform="win32",
                                log=lines.append) is False
    assert len(lines) == 1 and "Python" in lines[0]
    assert [c[0] for c in seam.calls] == ["set_app_id", "register"]  # one failing doesn't skip the other


def test_a_broken_seam_factory_never_raises(monkeypatch):
    def broken():
        raise ImportError("no winreg")

    monkeypatch.setattr(app_identity, "real_calls", broken)
    lines = []
    assert install_app_identity(platform="win32", log=lines.append) is False
    assert len(lines) == 1


@pytest.mark.medium
def test_it_is_idempotent(tmp_path):
    seam = Seam()
    for _ in range(2):
        assert install_app_identity(calls=seam.calls_(), icon_path=tmp_path / "i.png", platform="win32",
                                    log=lambda line: None)
    assert seam.calls[:2] == seam.calls[2:]


@pytest.mark.medium
def test_nothing_happens_off_windows(tmp_path):
    seam = Seam()
    assert install_app_identity(calls=seam.calls_(), icon_path=tmp_path / "i.png", platform="linux") is False
    assert seam.calls == []


@pytest.mark.medium
def test_without_a_seam_it_uses_real_calls_which_the_suite_replaces(_no_real_app_identity, _app_identity_scratch):
    """The default path: `real_calls()` -- swapped by tests/conftest.py for a recorder -- and the
    default icon path, also swapped for a temp one."""
    assert install_app_identity(platform="win32", log=lambda line: None) is True
    assert _no_real_app_identity == [
        ("set_app_id", "ShadowCursor.App"),
        ("register", "ShadowCursor.App", "Shadow Cursor", str(_app_identity_scratch / "app-icon.png")),
    ]


@pytest.mark.medium
def test_the_guard_turns_even_a_direct_call_into_a_record(_no_real_app_identity):
    """Review nit N7: tests/conftest.py replaces the two Windows calls themselves, so a test
    that calls them directly still reaches no real API."""
    getattr(app_identity, "_set_app_id")("ShadowCursor.Test")
    getattr(app_identity, "_register")("ShadowCursor.Test", "Test", "icon.png")
    assert _no_real_app_identity == [("set_app_id", "ShadowCursor.Test"),
                                     ("register", "ShadowCursor.Test", "Test", "icon.png")]
    calls = app_identity.real_calls()
    assert calls.set_app_id is getattr(app_identity, "_set_app_id")
    assert calls.register is getattr(app_identity, "_register")


@pytest.mark.medium
def test_importing_the_module_outside_the_tests_is_unaffected(tmp_path):
    """Review nit N7: the guard lives in tests/conftest.py only. In a process of its own (no
    pytest, no conftest) the module's seam is the real Windows calls and the icon goes under
    %LOCALAPPDATA%. Nothing is called: this only looks at what the names refer to."""
    import subprocess
    repo = Path(__file__).resolve().parents[1]
    code = (
        "import sys; from src import app_identity as a; c = a.real_calls(); "
        "print(c.set_app_id is a._set_app_id and c.register is a._register "
        "and 'windll' in a._set_app_id.__code__.co_names and 'winreg' in a._register.__code__.co_names "
        "and a.app_icon_path('base') == __import__('pathlib').Path('base', 'ShadowCursor', 'app-icon.png') "
        "and 'pytest' not in sys.modules)"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    out = subprocess.run([sys.executable, "-c", code], cwd=str(repo), env=env, capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "True"


def test_the_icon_path_is_under_localappdata_shadowcursor():
    base = r"C:\Users\x\AppData\Local"
    assert ORIGINAL_ICON_PATH(base) == Path(base) / "ShadowCursor" / "app-icon.png"


# --- the icon: the tray glyph as a PNG ---------------------------------------------------------

@pytest.fixture(scope="module")
def app():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


@pytest.mark.medium
def test_the_icon_is_the_tray_glyph_written_as_a_png(app, tmp_path):
    target = tmp_path / "ShadowCursor" / "app-icon.png"
    assert write_app_icon(target, log=lambda line: None) is True
    data = target.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    from PyQt6.QtGui import QImage
    image = QImage(str(target))
    assert (image.width(), image.height()) == (app_identity.APP_ICON_PX, app_identity.APP_ICON_PX)
    assert not (target.parent / "app-icon.png.partial").exists()
    assert write_app_icon(target, log=lambda line: None) is True  # again: the same file


@pytest.mark.medium
def test_a_failed_move_deletes_the_partial_file_and_keeps_the_old_icon(app, tmp_path, monkeypatch):
    """Review nit N8: when the move into place fails, the temporary file is deleted, the old
    icon stays, and one line is logged."""
    target = tmp_path / "app-icon.png"
    target.write_bytes(b"old icon")

    def refuse(src, dst):
        raise PermissionError("the icon is in use")

    monkeypatch.setattr(app_identity.os, "replace", refuse)
    lines = []
    assert write_app_icon(target, log=lines.append) is False
    assert target.read_bytes() == b"old icon"
    assert not (tmp_path / "app-icon.png.partial").exists()
    assert len(lines) == 1 and "Toast icon not written" in lines[0] and "in use" in lines[0]


@pytest.mark.medium
def test_an_icon_that_cannot_be_written_is_one_line(tmp_path):
    class Unsaveable:
        def save(self, path, fmt):
            return False

    lines = []
    assert write_app_icon(tmp_path / "i.png", render=Unsaveable, log=lines.append) is False
    assert len(lines) == 1 and "Toast icon" in lines[0]

    def boom():
        raise RuntimeError("no QGuiApplication")

    lines.clear()
    assert write_app_icon(tmp_path / "i.png", render=boom, log=lines.append) is False
    assert len(lines) == 1
