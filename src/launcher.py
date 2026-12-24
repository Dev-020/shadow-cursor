r"""
Shadow Cursor's own launcher (#079): a copy of `pythonw.exe` named `ShadowCursor.exe`, so Task
Manager lists the app as "Shadow Cursor" instead of "Python".

The top of this module holds what the running app needs: `helper_python()` and
`launcher_status()`. It imports nothing from `src` and nothing heavy at import time (win32api,
PyQt6 and `src.__version__` are imported inside the functions that build the launcher), so
`engine_profiles`, the figure renderer and the command hook can import it freely.

Layout under `<root>` (default `%LOCALAPPDATA%\ShadowCursor`):
    launcher\bin\ShadowCursor.exe, python3*.dll, vcruntime140*.dll, pyvenv.cfg
"""

from __future__ import annotations

import glob
import os
import sys
from typing import Optional

LAUNCHER_EXE_NAME = "ShadowCursor.exe"


def default_root() -> str:
    r"""`%LOCALAPPDATA%\ShadowCursor`, resolved when called (never at import)."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "ShadowCursor")


def launcher_bin_dir(root: Optional[str] = None) -> str:
    return os.path.join(root if root is not None else default_root(), "launcher", "bin")


def helper_python() -> str:
    r"""The interpreter helper processes (the MCP server, the figure renderer, the command hook)
    should run on. Under a normal interpreter that is `sys.executable`. Under the launcher,
    `sys.executable` is `ShadowCursor.exe` and `sys._base_executable` names a file that doesn't
    exist (`<base>\ShadowCursor.exe`), so use the base install's console `python.exe`, which
    stdio servers need; only the app's own process should be "Shadow Cursor"."""
    if os.path.basename(sys.executable).lower() in ("python.exe", "pythonw.exe"):
        return sys.executable
    base = os.path.join(sys.base_prefix, "python.exe")
    return base if os.path.isfile(base) else sys.executable


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _read_pyvenv_home(cfg_path: str) -> Optional[str]:
    try:
        with open(cfg_path, encoding="utf-8") as handle:
            for line in handle:
                key, separator, value = line.partition("=")
                if separator and key.strip().lower() == "home":
                    return value.strip()
    except OSError:
        # Runs before the app starts; missing or unreadable pyvenv.cfg falls back to None.
        pass
    return None


def _python_dll_map(folder: str) -> dict[str, str]:
    return {os.path.basename(p).lower(): p for p in glob.glob(os.path.join(glob.escape(folder), "python3*.dll"))}


def _file_fingerprint(path: str) -> Optional[tuple[int, bytes]]:
    import hashlib

    try:
        size = os.path.getsize(path)
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return size, digest.digest()
    except OSError:
        return None


def _python_dlls_match(bin_dir: str, base_dir: str) -> bool:
    bin_map = _python_dll_map(bin_dir)
    base_map = _python_dll_map(base_dir)
    if set(bin_map) != set(base_map):
        return False
    for name in bin_map:
        left = _file_fingerprint(bin_map[name])
        right = _file_fingerprint(base_map[name])
        if left is None or left != right:
            return False
    return True


def launcher_status(root: Optional[str] = None) -> str:
    r""""missing" when `<root>\launcher\bin\ShadowCursor.exe` doesn't exist; "stale" when it was
    built for another Python (`pyvenv.cfg`'s `home` differs from `sys.base_prefix`, case-insensitively,
    or the `python3*.dll` files in `bin` differ from the base folder's in name, size or hash);
    otherwise "current". Reads files only."""
    bin_dir = launcher_bin_dir(root)
    if not os.path.isfile(os.path.join(bin_dir, LAUNCHER_EXE_NAME)):
        return "missing"
    home = _read_pyvenv_home(os.path.join(bin_dir, "pyvenv.cfg"))
    if home is None or not _same_path(home, sys.base_prefix):
        return "stale"
    if not _python_dlls_match(bin_dir, sys.base_prefix):
        return "stale"
    return "current"


# ---- building the launcher (S3) ---------------------------------------------------------------

ICON_SIZES = (16, 24, 32, 48, 64, 256)
_VERSION_STRING_FIELDS = {
    "CompanyName": "Shadow Cursor",
    "FileDescription": "Shadow Cursor",
    "InternalName": "ShadowCursor",
    "OriginalFilename": "ShadowCursor.exe",
    "ProductName": "Shadow Cursor",
}
_DIRECTORY_ENTRY_SECURITY = 4  # IMAGE_DIRECTORY_ENTRY_SECURITY: the Authenticode certificate table


def strip_signature(path: str) -> bool:
    """Remove the Authenticode signature from the PE file at `path`: truncate the file at the
    certificate table (it must be the file's tail, else ValueError and the file is left as it is),
    zero the security data-directory entry and the optional header's CheckSum. Resource edits on a
    signed file would leave a stale certificate table. Returns True when one was removed, False
    (file untouched) when the file is unsigned."""
    import struct

    with open(path, "rb") as handle:
        data = bytearray(handle.read())
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError(f"not a PE file: {path}")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError(f"not a PE file: {path}")
    optional = pe + 24
    magic = struct.unpack_from("<H", data, optional)[0]
    if magic == 0x10B:
        directories = optional + 96
    elif magic == 0x20B:
        directories = optional + 112
    else:
        raise ValueError(f"unknown optional-header magic {magic:#x}: {path}")
    entry = directories + _DIRECTORY_ENTRY_SECURITY * 8
    offset, size = struct.unpack_from("<II", data, entry)
    if offset == 0 and size == 0:
        return False
    if offset == 0 or offset + size != len(data):
        raise ValueError(
            f"the certificate table ({offset}+{size}) is not the tail of the {len(data)}-byte file: {path}"
        )
    del data[offset:]
    struct.pack_into("<II", data, entry, 0, 0)
    struct.pack_into("<I", data, optional + 64, 0)  # CheckSum
    with open(path, "wb") as handle:
        handle.write(data)
    return True


def _pad4(blob: bytes) -> bytes:
    return blob + b"\0" * (-len(blob) % 4)


def _version_node(key: str, value: bytes = b"", value_length: int = 0, text: bool = False,
                  children: tuple = ()) -> bytes:
    """One VS_VERSIONINFO / StringFileInfo / StringTable / String / VarFileInfo / Var node:
    wLength, wValueLength, wType, the key (UTF-16LE, terminated), padding to a DWORD, the value,
    padding, then the children (each DWORD-aligned). wLength covers the node and its children."""
    import struct

    body = _pad4(struct.pack("<HHH", 0, value_length, 1 if text else 0) + key.encode("utf-16-le") + b"\0\0")
    body += value
    for child in children:
        body = _pad4(body)  # before every child (the first one follows the value)
        body += child
    return struct.pack("<H", len(body)) + body[2:]


def build_version_resource(fields: dict[str, str], file_version: tuple[int, int, int, int]) -> bytes:
    """A `VS_VERSIONINFO` block for RT_VERSION: VS_FIXEDFILEINFO (file and product version both
    `file_version`, VOS_NT_WINDOWS32, VFT_APP), one StringTable for translation 000004b0 (language 0,
    codepage 1200) holding `fields`, and VarFileInfo/Translation 0x0000, 0x04B0. UTF-16LE, every
    node DWORD-aligned."""
    import struct

    major, minor, build, revision = file_version
    ms, ls = (major << 16) | minor, (build << 16) | revision
    fixed = struct.pack(
        "<13I",
        0xFEEF04BD, 0x00010000,   # signature, struct version
        ms, ls, ms, ls,           # file version, product version
        0x3F, 0,                  # flags mask, flags
        0x00040004,               # VOS_NT_WINDOWS32
        1, 0,                     # VFT_APP, subtype
        0, 0,                     # date
    )
    strings = tuple(
        _version_node(name, (value + "\0").encode("utf-16-le"), len(value) + 1, text=True)
        for name, value in fields.items()
    )
    table = _version_node("000004b0", text=True, children=strings)
    string_info = _version_node("StringFileInfo", text=True, children=(table,))
    translation = _version_node("Translation", struct.pack("<HH", 0x0000, 0x04B0), 4)
    var_info = _version_node("VarFileInfo", text=True, children=(translation,))
    return _version_node("VS_VERSION_INFO", fixed, len(fixed), children=(string_info, var_info))


def launcher_version_fields(version: str) -> dict[str, str]:
    """The strings of decision 4, with `version` ("0.1.0") as FileVersion and ProductVersion."""
    fields = dict(_VERSION_STRING_FIELDS)
    fields["FileVersion"] = version
    fields["ProductVersion"] = version
    return dict(sorted(fields.items()))


def _image_size_byte(px: int) -> int:
    return 0 if px >= 256 else px


def build_icon_resources(pngs: dict[int, bytes]) -> tuple[bytes, list[bytes]]:
    """The RT_GROUP_ICON data (a GRPICONDIR plus one 14-byte GRPICONDIRENTRY per image) and the
    RT_ICON images in id order (id 1 is the smallest size). Every image is a 32-bit PNG entry."""
    import struct

    sizes = sorted(pngs)
    group = struct.pack("<HHH", 0, 1, len(sizes))
    for icon_id, px in enumerate(sizes, start=1):
        size = _image_size_byte(px)
        group += struct.pack("<BBBBHHIH", size, size, 0, 0, 1, 32, len(pngs[px]), icon_id)
    return group, [pngs[px] for px in sizes]


def write_ico(path: str, pngs: dict[int, bytes]) -> None:
    """A standard .ico file with one PNG entry per size (for a shortcut's IconLocation)."""
    import struct

    sizes = sorted(pngs)
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = len(header) + 16 * len(sizes)
    entries = b""
    for px in sizes:
        size = _image_size_byte(px)
        entries += struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(pngs[px]), offset)
        offset += len(pngs[px])
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    partial = path + ".partial"
    with open(partial, "wb") as handle:
        handle.write(header + entries + b"".join(pngs[px] for px in sizes))
    os.replace(partial, path)


def render_icon_pngs(sizes: tuple = ICON_SIZES) -> dict[int, bytes]:
    """The tray glyph (`draw_tray_pixmap`) as PNG bytes at each size. Needs a QApplication (a
    QPixmap does): one is created when none exists, on Qt's offscreen platform; the
    QT_QPA_PLATFORM variable is set only for that moment."""
    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice
    from PyQt6.QtWidgets import QApplication

    if QApplication.instance() is None:
        previous = os.environ.get("QT_QPA_PLATFORM")
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        try:
            _app = QApplication(["ShadowCursor"])
        finally:
            if previous is None:
                os.environ.pop("QT_QPA_PLATFORM", None)
            else:
                os.environ["QT_QPA_PLATFORM"] = previous
        globals()["_icon_app"] = _app  # keep it alive for the rest of this process
    from src.tray import draw_tray_pixmap

    result: dict[int, bytes] = {}
    for px in sizes:
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not draw_tray_pixmap(px).save(buffer, "PNG"):
            raise OSError(f"the {px}px tray glyph couldn't be encoded as PNG")
        buffer.close()
        result[px] = bytes(data)
    return result


def _resource_language(path: str, resource_type: int, name: int) -> int:
    import win32api
    import win32con

    handle = win32api.LoadLibraryEx(path, 0, win32con.LOAD_LIBRARY_AS_DATAFILE)
    try:
        languages = win32api.EnumResourceLanguages(handle, resource_type, name)
    finally:
        win32api.FreeLibrary(handle)
    if len(languages) != 1:
        raise RuntimeError(f"expected one language for resource type {resource_type} id {name}, got {languages}")
    return languages[0]


def _icon_ids(path: str) -> list[int]:
    import win32api
    import win32con

    handle = win32api.LoadLibraryEx(path, 0, win32con.LOAD_LIBRARY_AS_DATAFILE)
    try:
        return [n for n in win32api.EnumResourceNames(handle, win32con.RT_ICON) if isinstance(n, int)]
    finally:
        win32api.FreeLibrary(handle)


def _edit_resources(exe: str, version: bytes, group: bytes, images: list[bytes]) -> None:
    """Replace RT_VERSION 1, RT_GROUP_ICON 1 and the RT_ICON images of `exe`, in the language the
    file already uses (never a second RT_VERSION in another language), and delete the other RT_ICON ids."""
    import win32api
    import win32con

    language = _resource_language(exe, win32con.RT_VERSION, 1)
    if _resource_language(exe, win32con.RT_GROUP_ICON, 1) != language:
        raise RuntimeError("RT_VERSION 1 and RT_GROUP_ICON 1 use different languages")
    old_ids = _icon_ids(exe)
    handle = win32api.BeginUpdateResource(exe, False)
    try:
        win32api.UpdateResource(handle, win32con.RT_VERSION, 1, version, language)
        win32api.UpdateResource(handle, win32con.RT_GROUP_ICON, 1, group, language)
        for icon_id in old_ids:
            if icon_id > len(images):
                win32api.UpdateResource(handle, win32con.RT_ICON, icon_id, None, language)
        for icon_id, image in enumerate(images, start=1):
            win32api.UpdateResource(handle, win32con.RT_ICON, icon_id, image, language)
    except BaseException:
        win32api.EndUpdateResource(handle, True)  # discard
        raise
    win32api.EndUpdateResource(handle, False)


def _remove_tree(path: str) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def build_launcher(root: Optional[str] = None) -> str:
    r"""Build (or rebuild) `<root>\launcher\bin` and `<root>\launcher\ShadowCursor.ico`; return the
    exe's path. `ShadowCursor.exe` is a copy of the base install's `pythonw.exe` (never edited in
    place) with its signature stripped, "Shadow Cursor" as its version information and the tray
    glyph as its icons, beside the base `python3*.dll` and `vcruntime140*.dll` and a `pyvenv.cfg`
    pointing at `sys.base_prefix`. It is made in `bin.new` beside `bin` and swapped in at the end, so
    a failed build leaves the old launcher as it was."""
    import shutil

    from src import __version__

    base = sys.base_prefix
    source = os.path.join(base, "pythonw.exe")
    if not os.path.isfile(source):
        raise FileNotFoundError(f"no pythonw.exe in {base}")
    launcher_dir = os.path.join(root if root is not None else default_root(), "launcher")
    bin_dir = os.path.join(launcher_dir, "bin")
    staging = os.path.join(launcher_dir, "bin.new")
    retired = os.path.join(launcher_dir, "bin.old")

    parts = tuple(int(p) for p in __version__.split(".")[:4])
    file_version = (parts + (0, 0, 0, 0))[:4]
    pngs = render_icon_pngs()
    group, images = build_icon_resources(pngs)
    version = build_version_resource(launcher_version_fields(__version__), file_version)

    os.makedirs(launcher_dir, exist_ok=True)
    _remove_tree(staging)
    _remove_tree(retired)
    os.makedirs(staging)
    try:
        exe = os.path.join(staging, LAUNCHER_EXE_NAME)
        shutil.copyfile(source, exe)
        strip_signature(exe)
        _edit_resources(exe, version, group, images)
        for pattern in ("python3*.dll", "vcruntime140*.dll"):
            for dll in sorted(glob.glob(os.path.join(glob.escape(base), pattern))):
                shutil.copyfile(dll, os.path.join(staging, os.path.basename(dll)))
        with open(os.path.join(staging, "pyvenv.cfg"), "w", encoding="utf-8", newline="\r\n") as cfg:
            cfg.write(f"home = {base}\ninclude-system-site-packages = true\n")
        write_ico(os.path.join(launcher_dir, "ShadowCursor.ico"), pngs)
        if os.path.isdir(bin_dir):
            # Windows lets a running exe's folder be renamed once; _remove_tree then leaves
            # bin.old behind and the second rebuild fails, so install_launcher refuses up front
            # while an instance runs.
            os.replace(bin_dir, retired)
        try:
            os.replace(staging, bin_dir)
        except BaseException:
            if os.path.isdir(retired) and not os.path.isdir(bin_dir):
                os.replace(retired, bin_dir)
            raise
    except BaseException:
        _remove_tree(staging)
        raise
    _remove_tree(retired)
    return os.path.join(bin_dir, LAUNCHER_EXE_NAME)


# ---- shortcuts (S4) ---------------------------------------------------------------------------

SHORTCUT_FOLDER_NAME = "Shadow Cursor"
DEFAULT_SHORTCUT_NAME = "Shadow Cursor.lnk"


def repo_root() -> str:
    """The Shadow Cursor repository: the folder above `src`, from this file."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_shortcut_dir() -> str:
    r"""`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Shadow Cursor`, resolved when called."""
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    return os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs", SHORTCUT_FOLDER_NAME)


def shortcut_file_name(name: Optional[str] = None) -> str:
    """`Shadow Cursor.lnk`, or `Shadow Cursor (<name>).lnk` for a named one."""
    return DEFAULT_SHORTCUT_NAME if not name else f"Shadow Cursor ({name}).lnk"


class _Com:
    """CoInitialize on the calling thread, paired with CoUninitialize, so shortcut code doesn't
    depend on what else initialised COM there. A thread already in another apartment mode is left
    as it is."""

    def __enter__(self):
        import pythoncom

        self._pythoncom = pythoncom
        try:
            pythoncom.CoInitialize()
            self._initialized = True
        except pythoncom.com_error:
            self._initialized = False
        return self

    def __exit__(self, *exc):
        import gc

        gc.collect()  # release COM objects of the caller's frame before the apartment goes
        if self._initialized:
            self._pythoncom.CoUninitialize()


def _app_user_model_key():
    from win32com.propsys import propsys

    return propsys.PSGetPropertyKeyFromName("System.AppUserModel.ID")


def _write_shortcut(shortcut_path: str, exe: str, arguments: list[str], working_dir: str, icon: str) -> None:
    import subprocess

    import pythoncom
    from win32com.propsys import propsys
    from win32com.shell import shell

    from src.app_identity import APP_DISPLAY_NAME, APP_USER_MODEL_ID

    link = pythoncom.CoCreateInstance(
        shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
    )
    link.SetPath(exe)
    link.SetArguments(subprocess.list2cmdline(arguments))
    link.SetWorkingDirectory(working_dir)
    link.SetIconLocation(icon, 0)
    link.SetDescription(APP_DISPLAY_NAME)
    # The process sets this id itself; with it on the shortcut too, a pinned shortcut and the
    # running app share one taskbar entry.
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(_app_user_model_key(), propsys.PROPVARIANTType(APP_USER_MODEL_ID, pythoncom.VT_LPWSTR))
    store.Commit()
    os.makedirs(os.path.dirname(os.path.abspath(shortcut_path)), exist_ok=True)
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(shortcut_path, 0)


def write_shortcut(shortcut_path: str, exe: str, arguments: list[str], working_dir: str, icon: str) -> None:
    """Write a .lnk to `shortcut_path`: target `exe`, `arguments` joined with
    `subprocess.list2cmdline` (so a path with spaces is quoted), start folder `working_dir`, icon
    `icon` (an .ico), description "Shadow Cursor" and the app's AppUserModelID."""
    with _Com():
        _write_shortcut(shortcut_path, exe, arguments, working_dir, icon)


def _read_shortcut(shortcut_path: str) -> dict:
    import pythoncom
    from win32com.propsys import propsys
    from win32com.shell import shell

    link = pythoncom.CoCreateInstance(
        shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
    )
    link.QueryInterface(pythoncom.IID_IPersistFile).Load(shortcut_path, 0)
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    return {
        "target": link.GetPath(shell.SLGP_RAWPATH)[0],
        "arguments": link.GetArguments(),
        "working_dir": link.GetWorkingDirectory(),
        "icon": link.GetIconLocation()[0],
        "app_id": store.GetValue(_app_user_model_key()).GetValue(),
    }


def read_shortcut(shortcut_path: str) -> dict:
    """The fields of a .lnk: `target`, `arguments` (the raw command-line string), `working_dir`,
    `icon` (the file) and `app_id`. For `--list` and the tests."""
    with _Com():
        return _read_shortcut(shortcut_path)
