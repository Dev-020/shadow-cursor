"""
#079 live check helper (internal notes). Run from the primary tree:

    python tools/live/079.py launcher    the launcher's status, version strings, icons and signature
    python tools/live/079.py shortcuts   each Start-menu shortcut: target, arguments, start-in folder, app id
    python tools/live/079.py procs       running Shadow Cursor processes (ShadowCursor.exe, or python running
                                      src/main.py): pid, start-in folder, arguments, children
    python tools/live/079.py log [N] [--all]
                                      every shadow-cursor*.log*, newest first: size, modified time, the pid
                                      in its header and running/ended; then the last N lines (default 15)
                                      of the newest log, or of every log with --all
    python tools/live/079.py instance    is the one-instance mutex (Local\\ShadowCursor.App) held right now?

It only reads: nothing is built, started, stopped or deleted, and no key or token is printed.
"""
import datetime
import glob
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src import launcher  # noqa: E402
from src.launch_args import default_log_dir  # noqa: E402

BS = "\\"


def cmd_launcher():
    import win32api
    import win32con

    exe = os.path.join(launcher.launcher_bin_dir(), launcher.LAUNCHER_EXE_NAME)
    print("status:", launcher.launcher_status())
    if not os.path.isfile(exe):
        print("no launcher at", exe)
        return
    print("exe:", exe, f"({os.path.getsize(exe)} bytes)")
    for key in ("FileDescription", "ProductName", "OriginalFilename", "FileVersion"):
        value = win32api.GetFileVersionInfo(exe, BS + "StringFileInfo" + BS + "000004b0" + BS + key)
        print(f"  {key}: {value!r}")
    handle = win32api.LoadLibraryEx(exe, 0, win32con.LOAD_LIBRARY_AS_DATAFILE)
    try:
        print("  icons:", win32api.EnumResourceNames(handle, win32con.RT_ICON))
    finally:
        win32api.FreeLibrary(handle)
    signature = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"(Get-AuthenticodeSignature '{exe}').Status"],
        capture_output=True, text=True).stdout.strip()
    print("  signature:", signature)
    cfg = os.path.join(launcher.launcher_bin_dir(), "pyvenv.cfg")
    with open(cfg, encoding="utf-8") as f:
        print("  pyvenv.cfg:", " | ".join(line.strip() for line in f if line.strip()))


def cmd_shortcuts():
    folder = launcher.default_shortcut_dir()
    links = sorted(glob.glob(os.path.join(folder, "*.lnk")))
    print(f"{len(links)} shortcut(s) in {folder}")
    for link in links:
        info = launcher.read_shortcut(link)
        print(f"- {os.path.basename(link)}")
        for key in ("target", "arguments", "working_dir", "app_id"):
            print(f"    {key}: {info.get(key)}")


def _is_app_main(cmdline):
    """True for a `python.exe`/`pythonw.exe` command line that runs the app's `src/main.py`."""
    if not cmdline or os.path.basename(cmdline[0]).lower() not in ("python.exe", "pythonw.exe"):
        return False
    return any(arg.replace(BS, "/").endswith("src/main.py") for arg in cmdline[1:])


def _app_processes():
    """Running Shadow Cursor processes: ShadowCursor.exe, or python(w).exe running src/main.py."""
    import psutil

    found = []
    for proc in psutil.process_iter(["name", "cmdline"]):
        name = (proc.info["name"] or "").lower()
        if name == "shadowcursor.exe" or _is_app_main(proc.info["cmdline"] or []):
            found.append(proc)
    return found


def cmd_procs():
    import psutil

    found = _app_processes()
    if not found:
        print("no Shadow Cursor process running (ShadowCursor.exe, or python running src/main.py)")
    for proc in found:
        try:
            cmdline = proc.cmdline()
            if (proc.name() or "").lower() == "shadowcursor.exe":
                print(f"ShadowCursor.exe pid {proc.pid}, start-in {proc.cwd()}")
                print("  arguments:", " ".join(cmdline[1:]))
            else:
                main = next(i for i, arg in enumerate(cmdline) if arg.replace(BS, "/").endswith("src/main.py"))
                print(f"{proc.name()} pid {proc.pid} running src/main.py, start-in {proc.cwd()}")
                print("  arguments:", " ".join(cmdline[main + 1:]))
            for child in proc.children(recursive=True):
                print(f"  child pid {child.pid}: {child.name()} {' '.join(child.cmdline()[1:3])}")
        except psutil.Error as exc:
            print(f"  pid {proc.pid}: {exc}")


def cmd_instance():
    """Does the one-instance mutex exist now? (OpenMutexW, closed at once.)"""
    import ctypes
    from ctypes import wintypes

    from src.single_instance import MUTEX_NAME

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ctypes.set_last_error(0) if hasattr(ctypes, "set_last_error") else None
    handle = kernel32.OpenMutexW(0x00100000, False, MUTEX_NAME)  # SYNCHRONIZE
    if handle:
        kernel32.CloseHandle(handle)
        status = "held (Shadow Cursor is running)"
    elif ctypes.get_last_error() == 5:  # ERROR_ACCESS_DENIED
        status = "exists (access denied)"
    else:
        status = "free"
    print(f"{MUTEX_NAME}: {status}")


def _header_pid(path):
    """The pid in a log's first line ("Log of pid 123, started ..."), or None for an older or unreadable log."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            match = re.search(r"pid (\d+)", f.readline())
        return int(match.group(1)) if match else None
    except OSError:
        return None


def _is_running(pid):
    """That pid is alive now and is the app (ShadowCursor.exe, or python running src/main.py)."""
    import psutil

    try:
        proc = psutil.Process(pid)
        return proc.name().lower() == "shadowcursor.exe" or _is_app_main(proc.cmdline())
    except psutil.Error:
        return False


def _safe_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return -1.0


def cmd_log(lines=15, show_all=False):
    folder = default_log_dir()
    logs = sorted(glob.glob(os.path.join(folder, "shadow-cursor*.log*")), key=_safe_mtime, reverse=True)
    print(f"{len(logs)} log file(s) in {folder}, newest first")
    for path in logs:
        try:
            mtime = os.path.getmtime(path)
            size = os.path.getsize(path)
        except OSError as error:
            print(f"- {os.path.basename(path)}  (unreadable: {error})")
            continue
        modified = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        pid = _header_pid(path)
        if pid is None:
            who = "no header"
        else:
            who = f"pid {pid}, " + ("running" if _is_running(pid) else "ended")
        print(f"- {os.path.basename(path)}  {size} bytes  modified {modified}  ({who})")
    for path in logs if show_all else logs[:1]:
        print(f"--- last {lines} lines of {os.path.basename(path)}")
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                tail = f.read().splitlines()[-lines:]
        except OSError as error:
            print(f"    (unreadable: {error})")
            continue
        for line in tail:
            print("   ", line.replace("\x00", "<NUL>"))


if __name__ == "__main__":
    args = sys.argv[1:]
    commands = {"launcher": cmd_launcher, "shortcuts": cmd_shortcuts, "procs": cmd_procs, "instance": cmd_instance}
    if args and args[0] in commands:
        commands[args[0]]()
    elif args and args[0] == "log":
        rest = args[1:]
        numbers = [a for a in rest if a.isdigit()]
        cmd_log(int(numbers[0]) if numbers else 15, "--all" in rest)
    else:
        print(__doc__)
