r"""#079 S3: building the launcher. Pure tests of the binary writers on synthetic data, and one
module-scoped integration fixture that builds the launcher into a temporary folder from the real
`pythonw.exe` (read only: it is copied, never edited) and runs the built exe once.

Nothing here touches the real %LOCALAPPDATA%, %APPDATA% or the Start menu. The tray glyph is
rendered in a subprocess, so no QApplication (and no offscreen Qt platform) is left in the test
process for later tests."""

import os
import struct
import subprocess
import sys

import pytest

import src.launcher as launcher
from src.launcher import (
    build_icon_resources,
    build_launcher,
    build_version_resource,
    launcher_status,
    strip_signature,
    write_ico,
)

FIELDS = {
    "CompanyName": "Shadow Cursor",
    "FileDescription": "Shadow Cursor",
    "FileVersion": "0.1.0",
    "InternalName": "ShadowCursor",
    "OriginalFilename": "ShadowCursor.exe",
    "ProductName": "Shadow Cursor",
    "ProductVersion": "0.1.0",
}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


# ---- build_version_resource: the blob itself --------------------------------------------------

def parse_node(blob, offset=0):
    """(key, value bytes, wValueLength, wType, children, end) of the node at `offset`; asserts the
    layout rules (DWORD alignment of the node, its value and each child, wLength covering it all)."""
    assert offset % 4 == 0, f"node at {offset} is not DWORD-aligned"
    length, value_length, node_type = struct.unpack_from("<HHH", blob, offset)
    end = offset + length
    key_end = offset + 6
    while blob[key_end:key_end + 2] != b"\0\0":
        key_end += 2
    key = blob[offset + 6:key_end].decode("utf-16-le")
    value_start = (key_end + 2 + 3) & ~3
    value_size = value_length * 2 if node_type == 1 else value_length
    value = blob[value_start:value_start + value_size]
    children = []
    cursor = value_start + value_size
    while True:
        cursor = (cursor + 3) & ~3
        if cursor >= end:
            break
        child = parse_node(blob, cursor)
        children.append(child)
        cursor = child[-1]
    assert cursor <= end + 3 and end <= len(blob)
    return key, value, value_length, node_type, children, end


def test_version_blob_header_and_fixed_file_info():
    blob = build_version_resource(FIELDS, (0, 1, 2, 3))

    key, value, value_length, node_type, children, end = parse_node(blob)
    assert key == "VS_VERSION_INFO"
    assert end == len(blob)                       # wLength covers the whole resource
    assert value_length == 52 and node_type == 0
    (signature, struct_version, file_ms, file_ls, product_ms, product_ls, mask, flags, file_os,
     file_type, subtype, date_ms, date_ls) = struct.unpack("<13I", value)
    assert signature == 0xFEEF04BD and struct_version == 0x00010000
    assert (file_ms, file_ls) == (0x00000001, 0x00020003) == (product_ms, product_ls)
    assert file_os == 0x00040004 and file_type == 1


def test_version_blob_string_table_and_translation():
    blob = build_version_resource(FIELDS, (0, 1, 0, 0))
    _, _, _, _, children, _ = parse_node(blob)

    assert [c[0] for c in children] == ["StringFileInfo", "VarFileInfo"]
    string_info, var_info = children
    assert string_info[3] == 1 and var_info[3] == 1               # text nodes
    [table] = string_info[4]
    assert table[0] == "000004b0" and table[2] == 0
    strings = {}
    for key, value, value_length, node_type, grandchildren, _ in table[4]:
        assert node_type == 1 and not grandchildren
        text = value.decode("utf-16-le")
        assert value_length == len(text) and text.endswith("\0")  # WORDs, terminator included
        strings[key] = text[:-1]
    assert strings == FIELDS
    [translation] = var_info[4]
    assert translation[0] == "Translation" and translation[2] == 4 and translation[3] == 0
    assert struct.unpack("<HH", translation[1]) == (0x0000, 0x04B0)


def test_version_blob_with_one_field_stays_aligned():
    for name, value in (("A", ""), ("AB", "x"), ("ABC", "xy"), ("ABCD", "xyz")):
        blob = build_version_resource({name: value}, (1, 2, 3, 4))
        _, _, _, _, [string_info, _], _ = parse_node(blob)
        [(key, text, *_)] = string_info[4][0][4]
        assert key == name and text.decode("utf-16-le") == value + "\0"


# ---- icons ------------------------------------------------------------------------------------

def fake_pngs(*sizes):
    return {px: PNG_SIGNATURE + bytes([px % 256]) * (10 + px) for px in sizes}


def test_group_icon_directory_for_16_and_256():
    pngs = fake_pngs(256, 16)                       # given out of order: ids follow ascending size
    group, images = build_icon_resources(pngs)

    assert struct.unpack_from("<HHH", group) == (0, 1, 2)
    assert len(group) == 6 + 2 * 14
    first = struct.unpack_from("<BBBBHHIH", group, 6)
    second = struct.unpack_from("<BBBBHHIH", group, 6 + 14)
    assert first == (16, 16, 0, 0, 1, 32, len(pngs[16]), 1)
    assert second == (0, 0, 0, 0, 1, 32, len(pngs[256]), 2)   # width and height byte 0 means 256
    assert images == [pngs[16], pngs[256]]


@pytest.mark.medium
def test_write_ico_is_a_standard_icon_file_with_png_entries(tmp_path):
    pngs = fake_pngs(16, 32, 256)
    path = tmp_path / "sub" / "x.ico"

    write_ico(str(path), pngs)

    data = path.read_bytes()
    assert struct.unpack_from("<HHH", data) == (0, 1, 3)
    offset = 6 + 3 * 16
    for index, px in enumerate((16, 32, 256)):
        width, height, colours, reserved, planes, bits, size, where = struct.unpack_from("<BBBBHHII", data, 6 + 16 * index)
        assert (width, height) == ((px, px) if px < 256 else (0, 0))
        assert (colours, reserved, planes, bits) == (0, 0, 1, 32)
        assert where == offset and size == len(pngs[px])
        assert data[where:where + size] == pngs[px]
        offset += size
    assert offset == len(data)
    assert not (tmp_path / "sub" / "x.ico.partial").exists()


# ---- strip_signature --------------------------------------------------------------------------

def synthetic_pe(magic=0x20B, certificate=b"CERT" * 8, certificate_at=None, checksum=0xDEADBEEF):
    """Minimal PE headers (DOS stub, PE signature, COFF header, optional header with 16 data
    directories) plus a body, then `certificate` as the tail unless None."""
    pe = 0x80
    optional_size = (96 if magic == 0x10B else 112) + 16 * 8
    headers = bytearray(pe + 24 + optional_size)
    headers[:2] = b"MZ"
    struct.pack_into("<I", headers, 0x3C, pe)
    headers[pe:pe + 4] = b"PE\0\0"
    struct.pack_into("<H", headers, pe + 20, optional_size)
    optional = pe + 24
    struct.pack_into("<H", headers, optional, magic)
    struct.pack_into("<I", headers, optional + 64, checksum)
    data = bytearray(headers) + b"BODY" * 16
    entry = optional + (96 if magic == 0x10B else 112) + 4 * 8
    if certificate is not None:
        at = len(data) if certificate_at is None else certificate_at
        struct.pack_into("<II", data, entry, at, len(certificate))
        data += certificate
    return data, entry, optional + 64


@pytest.mark.medium
@pytest.mark.parametrize("magic", [0x10B, 0x20B])
def test_strip_signature_truncates_and_zeroes(tmp_path, magic):
    data, entry, checksum_at = synthetic_pe(magic)
    unsigned_length = len(data) - 32
    path = tmp_path / "a.exe"
    path.write_bytes(data)

    assert strip_signature(str(path)) is True

    stripped = path.read_bytes()
    assert len(stripped) == unsigned_length
    assert stripped[entry:entry + 8] == b"\0" * 8
    assert stripped[checksum_at:checksum_at + 4] == b"\0" * 4
    assert stripped[unsigned_length - 4:] == b"BODY"
    assert strip_signature(str(path)) is False            # now unsigned
    assert path.read_bytes() == stripped


@pytest.mark.medium
def test_strip_signature_returns_false_and_changes_nothing_when_unsigned(tmp_path):
    data, _, _ = synthetic_pe(certificate=None)
    path = tmp_path / "a.exe"
    path.write_bytes(data)

    assert strip_signature(str(path)) is False
    assert path.read_bytes() == bytes(data)


@pytest.mark.medium
def test_strip_signature_refuses_a_table_that_is_not_the_tail(tmp_path):
    data, _, _ = synthetic_pe()
    data += b"TRAILING DATA"                                # something after the certificate
    path = tmp_path / "a.exe"
    path.write_bytes(data)

    with pytest.raises(ValueError, match="tail"):
        strip_signature(str(path))
    assert path.read_bytes() == bytes(data)                 # left as it was


@pytest.mark.medium
def test_strip_signature_refuses_a_file_that_is_not_a_pe(tmp_path):
    path = tmp_path / "a.exe"
    path.write_bytes(b"not a program" * 10)
    with pytest.raises(ValueError):
        strip_signature(str(path))


# ---- the integration build --------------------------------------------------------------------

def render_in_subprocess(tmp_dir):
    """The tray glyph at every launcher size, rendered by `launcher.render_icon_pngs` in a fresh
    process (its own offscreen QApplication), returned as {size: png bytes}."""
    code = (
        "import sys, os\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from src.launcher import render_icon_pngs\n"
        "for px, data in render_icon_pngs().items():\n"
        "    open(os.path.join(sys.argv[2], f'{px}.png'), 'wb').write(data)\n"
    )
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    result = subprocess.run([sys.executable, "-c", code, root, str(tmp_dir)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return {px: (tmp_dir / f"{px}.png").read_bytes() for px in launcher.ICON_SIZES}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """One launcher built into a temporary folder from the real pythonw.exe."""
    scratch = tmp_path_factory.mktemp("launcher-build")
    pngs = render_in_subprocess(scratch)
    root = scratch / "root"
    mp = pytest.MonkeyPatch()
    mp.setattr(launcher, "render_icon_pngs", lambda sizes=launcher.ICON_SIZES: pngs)
    try:
        exe = build_launcher(str(root))
    finally:
        mp.undo()
    return {"root": root, "exe": exe, "pngs": pngs, "scratch": scratch}


@pytest.mark.medium
def test_the_rendered_glyphs_are_pngs_of_every_size(built):
    assert sorted(built["pngs"]) == [16, 24, 32, 48, 64, 256]
    assert all(data.startswith(PNG_SIGNATURE) for data in built["pngs"].values())


@pytest.mark.medium
def test_the_build_lays_out_the_launcher_folder(built):
    root, exe = built["root"], built["exe"]
    bin_dir = root / "launcher" / "bin"
    assert exe == str(bin_dir / "ShadowCursor.exe")
    base = sorted(n.lower() for n in os.listdir(sys.base_prefix)
                  if n.lower().startswith(("python3", "vcruntime140")) and n.lower().endswith(".dll"))
    assert sorted(n.lower() for n in os.listdir(bin_dir)) == sorted(["shadowcursor.exe", "pyvenv.cfg", *base])
    assert (root / "launcher" / "ShadowCursor.ico").is_file()
    assert not (root / "launcher" / "bin.new").exists() and not (root / "launcher" / "bin.old").exists()
    lines = (bin_dir / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    assert lines == [f"home = {sys.base_prefix}", "include-system-site-packages = true"]


@pytest.mark.medium
def test_the_version_information_reads_back(built):
    import win32api

    from src import __version__

    exe = built["exe"]
    for name, expected in {**FIELDS, "FileVersion": __version__, "ProductVersion": __version__}.items():
        assert win32api.GetFileVersionInfo(exe, "\\StringFileInfo\\000004b0\\" + name) == expected
    fixed = win32api.GetFileVersionInfo(exe, "\\")
    major, minor, patch = (int(part) for part in __version__.split("."))
    assert (fixed["FileVersionMS"], fixed["FileVersionLS"]) == (major << 16 | minor, patch << 16)
    assert fixed["ProductVersionMS"] == (major << 16 | minor) and fixed["FileOS"] == 0x00040004 and fixed["FileType"] == 1
    assert win32api.GetFileVersionInfo(exe, "\\VarFileInfo\\Translation") == ((0, 1200),)


def resources(exe):
    import win32api
    import win32con

    handle = win32api.LoadLibraryEx(exe, 0, win32con.LOAD_LIBRARY_AS_DATAFILE)
    try:
        return {
            "version_languages": win32api.EnumResourceLanguages(handle, win32con.RT_VERSION, 1),
            "version_names": win32api.EnumResourceNames(handle, win32con.RT_VERSION),
            "icon_ids": sorted(win32api.EnumResourceNames(handle, win32con.RT_ICON)),
            "group_ids": win32api.EnumResourceNames(handle, win32con.RT_GROUP_ICON),
            "group_languages": win32api.EnumResourceLanguages(handle, win32con.RT_GROUP_ICON, 1),
        }
    finally:
        win32api.FreeLibrary(handle)


@pytest.mark.medium
def test_one_version_language_and_exactly_the_new_icons(built):
    found = resources(built["exe"])
    assert found["version_names"] == [1]
    assert len(found["version_languages"]) == 1
    assert found["group_ids"] == [1] and found["group_languages"] == found["version_languages"]
    assert found["icon_ids"] == [1, 2, 3, 4, 5, 6]       # pythonw's own 1..12 are gone


@pytest.mark.medium
def test_the_exe_has_one_icon_group_and_no_signature(built):
    import win32gui

    assert win32gui.ExtractIconEx(built["exe"], -1, 0) == 1
    data = open(built["exe"], "rb").read()
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    magic = struct.unpack_from("<H", data, pe + 24)[0]
    entry = pe + 24 + (96 if magic == 0x10B else 112) + 4 * 8
    assert struct.unpack_from("<II", data, entry) == (0, 0)


@pytest.mark.medium
def test_the_original_pythonw_is_untouched_by_the_build(built):
    """The launcher is a copy: the base install's pythonw.exe keeps its description."""
    import win32api

    original = os.path.join(sys.base_prefix, "pythonw.exe")
    assert win32api.GetFileVersionInfo(original, "\\StringFileInfo\\000004b0\\FileDescription") != "Shadow Cursor"


@pytest.mark.medium
def test_the_built_exe_runs_the_app_environment_without_python_on_path(built, tmp_path):
    out = tmp_path / "executable.txt"
    base = os.path.normcase(os.path.normpath(sys.base_prefix))
    kept = [p for p in os.environ.get("PATH", "").split(os.pathsep)
            if p and not os.path.normcase(os.path.normpath(p)).startswith(base)]
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONHOME", "PYTHONPATH")}
    env["PATH"] = os.pathsep.join(kept)

    result = subprocess.run(
        [built["exe"], "-c", "import sys, PyQt6, fastapi, win32api; open(sys.argv[1], 'w').write(sys.executable)",
         str(out)],
        env=env, capture_output=True, timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert os.path.normcase(out.read_text()) == os.path.normcase(built["exe"])


@pytest.mark.medium
def test_the_status_of_the_built_launcher_is_current(built):
    assert launcher_status(str(built["root"])) == "current"


@pytest.mark.medium
def test_a_failed_rebuild_leaves_the_old_launcher_and_no_staging_folder(built, monkeypatch):
    """The swap is the last step: an error while editing resources keeps `bin` as it was."""
    root = built["root"]
    before = sorted(os.listdir(root / "launcher" / "bin"))
    exe_bytes = (root / "launcher" / "bin" / "ShadowCursor.exe").read_bytes()

    def boom(*args, **kwargs):
        raise RuntimeError("resource edit failed")

    monkeypatch.setattr(launcher, "render_icon_pngs", lambda sizes=launcher.ICON_SIZES: built["pngs"])
    monkeypatch.setattr(launcher, "_edit_resources", boom)
    with pytest.raises(RuntimeError, match="resource edit failed"):
        build_launcher(str(root))

    assert sorted(os.listdir(root / "launcher" / "bin")) == before
    assert (root / "launcher" / "bin" / "ShadowCursor.exe").read_bytes() == exe_bytes
    assert not (root / "launcher" / "bin.new").exists()


@pytest.mark.medium
def test_a_failed_swap_restores_bin_and_removes_staging(built, monkeypatch):
    """When moving `bin.new` to `bin` fails, `bin.old` is moved back and `bin.new` is removed."""
    root = built["root"]
    bin_dir = root / "launcher" / "bin"
    staging = root / "launcher" / "bin.new"
    before = sorted(os.listdir(bin_dir))
    exe_bytes = (bin_dir / "ShadowCursor.exe").read_bytes()
    real_replace = os.replace

    def fail_second_replace(src, dst):
        if os.path.normpath(src) == os.path.normpath(staging) and os.path.normpath(dst) == os.path.normpath(bin_dir):
            raise OSError("swap failed")
        return real_replace(src, dst)

    monkeypatch.setattr(launcher, "render_icon_pngs", lambda sizes=launcher.ICON_SIZES: built["pngs"])
    monkeypatch.setattr(launcher.os, "replace", fail_second_replace)
    with pytest.raises(OSError, match="swap failed"):
        build_launcher(str(root))

    assert sorted(os.listdir(bin_dir)) == before
    assert (bin_dir / "ShadowCursor.exe").read_bytes() == exe_bytes
    assert not staging.exists()
    assert not (root / "launcher" / "bin.old").exists()
