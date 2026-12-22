"""
Shadow Cursor's own app identity for Windows (#038 O7 live check, issue 21).

Windows names a toast after the app identity of the process that shows it. Shadow Cursor runs
as `python.exe`, so its tray toasts said "Python". At startup the app now:

1. calls `SetCurrentProcessExplicitAppUserModelID("ShadowCursor.App")`, before any window or
   tray icon exists, so the shell ties this process's toasts (and taskbar entries) to that id;
2. registers the id per user under `HKCU\\Software\\Classes\\AppUserModelId\\ShadowCursor.App`
   with `DisplayName` "Shadow Cursor" and an `IconUri`, so the name and icon show without a
   Start-menu shortcut (no admin rights: HKCU only);
3. once Qt is up, writes that icon -- the tray glyph (`src/tray.py`'s `draw_tray_pixmap`) as a
   PNG -- to `%LOCALAPPDATA%\\ShadowCursor\\app-icon.png`.

Best effort throughout: nothing here raises, a failure prints one line and the app carries on
(its toasts are then labelled "Python" again). Every step is idempotent, so each launch, `--demo`
included, simply does it again.

The Windows calls sit behind `IdentityCalls`, an injectable seam: tests pass a recorder, and
`tests/conftest.py` swaps `real_calls` for one, so no test touches the real registry or this
process's real app id.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

APP_USER_MODEL_ID = "ShadowCursor.App"
APP_DISPLAY_NAME = "Shadow Cursor"
APP_ICON_FILE = "app-icon.png"
APP_ICON_PX = 256
REGISTRY_PARENT = r"Software\Classes\AppUserModelId"


def _log(msg: str) -> None:
    print(f"[Shadow Cursor] {msg}", flush=True)


@dataclass(frozen=True)
class IdentityCalls:
    """The two Windows calls, injectable. Each raises on failure; `install_app_identity` catches."""

    set_app_id: Callable[[str], None]
    register: Callable[[str, str, str], None]  # (app id, display name, icon path)


def _set_app_id(app_id: str) -> None:
    import ctypes

    shell32 = ctypes.windll.shell32
    shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
    shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
    hr = shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    if hr != 0:
        raise OSError(f"SetCurrentProcessExplicitAppUserModelID returned {hr & 0xFFFFFFFF:#010x}")


def _register(app_id: str, display_name: str, icon_path: str) -> None:
    import winreg

    subkey = f"{REGISTRY_PARENT}\\{app_id}"
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, display_name)
        winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, icon_path)


def real_calls() -> IdentityCalls:
    """The real Windows calls. Replaced in tests (tests/conftest.py)."""
    return IdentityCalls(set_app_id=_set_app_id, register=_register)


def app_icon_path(localappdata: Optional[str] = None) -> Path:
    """`%LOCALAPPDATA%\\ShadowCursor\\app-icon.png` (the home folder when LOCALAPPDATA is unset)."""
    base = localappdata or os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "ShadowCursor" / APP_ICON_FILE


def install_app_identity(*, calls: Optional[IdentityCalls] = None, icon_path: Optional[Path] = None,
                         platform: str = sys.platform, log: Callable[[str], None] = _log) -> bool:
    """Steps 1 and 2 of the module docstring: this process's app id, and its per-user
    registration with the display name and the icon's path. Call it early in `main()`, before the
    QApplication, the tray icon and any toast. Returns whether both steps worked; never raises;
    prints one line when anything failed. Does nothing off Windows."""
    if platform != "win32":
        return False
    try:
        calls = calls if calls is not None else real_calls()
        icon = str(icon_path if icon_path is not None else app_icon_path())
    except Exception as e:  # noqa: BLE001 -- best effort
        log(f"App identity not set, toasts may be labelled Python: {type(e).__name__}: {e}")
        return False
    failures = []
    try:
        calls.set_app_id(APP_USER_MODEL_ID)
    except Exception as e:  # noqa: BLE001 -- best effort
        failures.append(f"app id: {type(e).__name__}: {e}")
    try:
        calls.register(APP_USER_MODEL_ID, APP_DISPLAY_NAME, icon)
    except Exception as e:  # noqa: BLE001 -- best effort
        failures.append(f"registration: {type(e).__name__}: {e}")
    if failures:
        log("App identity incomplete, toasts may be labelled Python (" + "; ".join(failures) + ")")
        return False
    return True


def _render_tray_glyph():
    from src.tray import draw_tray_pixmap

    return draw_tray_pixmap(APP_ICON_PX)


def write_app_icon(path: Optional[Path] = None, *, render: Optional[Callable[[], object]] = None,
                   log: Callable[[str], None] = _log) -> bool:
    """Step 3: the registered icon, the tray glyph as a PNG. Needs the QApplication (a QPixmap).
    Written to a temporary name and moved into place, so a reader never sees half a file; when
    the move fails the temporary file is deleted (review nit N8) and the old icon stays.
    Returns whether it was written; never raises; prints one line on failure."""
    try:
        target = Path(path) if path is not None else app_icon_path()
        pixmap = (render or _render_tray_glyph)()
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        if not pixmap.save(str(partial), "PNG"):
            raise OSError(f"the PNG couldn't be written to {partial}")
        try:
            os.replace(partial, target)
        except OSError:
            try:
                partial.unlink()
            except OSError:
                pass  # best effort: the next launch overwrites it
            raise
        return True
    except Exception as e:  # noqa: BLE001 -- best effort
        log(f"Toast icon not written: {type(e).__name__}: {e}")
        return False
