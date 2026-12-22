r"""
Build Shadow Cursor's launcher and its Start-menu shortcuts (#079).

    python tools/install_launcher.py
        build or rebuild the launcher (<root>\launcher) and write the default shortcut
    python tools/install_launcher.py --name Work --target-repo C:\Projects\Work [--set NAME=VALUE ...]
        also write "Shadow Cursor (Work).lnk", which starts the app on that repository
    python tools/install_launcher.py --list
    python tools/install_launcher.py --remove Work        (--remove default: the plain shortcut)
    python tools/install_launcher.py --uninstall           (the launcher folder and the shortcut folder)

`--root` (default %LOCALAPPDATA%\ShadowCursor) and `--shortcut-dir` (default the Start menu's
"Shadow Cursor" folder) move everything elsewhere, for dry runs. Run it with python.exe, not with the
launcher. Prints every file and shortcut it writes.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from typing import Optional

if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import launcher, single_instance
from src.launch_args import (
    TARGET_REPO_VAR, LaunchArgumentError, add_launch_arguments, apply_launch_overrides, resolve_target_folder,
)

try:
    import pywintypes
    _BUILD_ERRORS: tuple[type[BaseException], ...] = (OSError, pywintypes.error, RuntimeError, ValueError)
except ImportError:
    _BUILD_ERRORS = (OSError, RuntimeError, ValueError)

_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class InstallError(Exception):
    """A refusal or failure the user should read; `main` prints it and returns `code`."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_launcher.py",
        description="Build Shadow Cursor's launcher (ShadowCursor.exe) and its Start-menu shortcuts.",
    )
    parser.add_argument("--name", metavar="NAME",
                        help='also write the shortcut "Shadow Cursor (NAME)" (with --target-repo and --set)')
    add_launch_arguments(parser)  # --target-repo PATH, --set NAME=VALUE
    parser.add_argument("--list", action="store_true", help="list the shortcuts and their arguments")
    parser.add_argument("--remove", metavar="NAME",
                        help='delete one shortcut ("default" is the plain "Shadow Cursor")')
    parser.add_argument("--uninstall", action="store_true",
                        help="delete the launcher folder and the shortcut folder, and nothing else")
    parser.add_argument("--root", metavar="PATH",
                        help=r"where the launcher goes (default %%LOCALAPPDATA%%\ShadowCursor)")
    parser.add_argument("--shortcut-dir", metavar="PATH", dest="shortcut_dir",
                        help="where the shortcuts go (default: the Start menu's Shadow Cursor folder)")
    return parser


def _check_name(name: str) -> str:
    name = name.strip()
    if not name or _INVALID_NAME.search(name) or name.endswith(".") or name.lower() == "default":
        raise InstallError(
            f"--name {name!r} can't be used in a file name (and 'default' is the plain shortcut's name)"
        )
    return name


def _git_warning(path: str) -> Optional[str]:
    """None when `path` is the top level of a git repository; otherwise the warning to print.
    Never a refusal: the middle-man reads any folder, only orchestration runs need git."""
    try:
        result = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return (f"warning: couldn't check {path} with git ({error}): "
                "orchestration runs there may be refused.")
    if result.returncode != 0:
        return (f"warning: {path} is not a git repository: the middle-man can read it, "
                "but orchestration runs there will be refused.")
    toplevel = os.path.normpath(result.stdout.strip())
    if os.path.normcase(os.path.realpath(toplevel)) != os.path.normcase(os.path.realpath(path)):
        return (f"warning: {path} is inside the repository {toplevel}, not one of its own: "
                "orchestration runs there will be refused.")
    return None


def _target_setting(setting: str) -> Optional[str]:
    """The value of a `--set SHADOW_CURSOR_TARGET_REPO=VALUE` (VALUE may be empty), else None."""
    name, separator, value = setting.partition("=")
    return value if separator and name == TARGET_REPO_VAR else None


def launch_flags(args: argparse.Namespace) -> tuple[list[str], Optional[str]]:
    """The flags a named shortcut carries and the target folder they name (None when none, or when
    `--set` leaves it empty), validated with the launch-flag rules: the target, given by
    `--target-repo` or `--set SHADOW_CURSOR_TARGET_REPO=`, must be an existing folder and is stored
    absolute; every other `--set` is kept as typed."""
    flags: list[str] = []
    if args.target_repo is not None:
        flags += ["--target-repo", args.target_repo]
    for setting in args.settings or []:
        flags += ["--set", setting]
    if not flags:
        return [], None
    scratch: dict[str, str] = {}
    try:
        apply_launch_overrides(flags, scratch)  # raises on a bad folder, name or conflict
    except LaunchArgumentError as error:
        raise InstallError(str(error)) from error
    if args.target_repo is not None:
        flags[1] = scratch[TARGET_REPO_VAR]
    for index in range(len(flags) - 1):
        value = _target_setting(flags[index + 1]) if flags[index] == "--set" else None
        if value and value.strip():  # already checked above, so this resolves
            flags[index + 1] = f"{TARGET_REPO_VAR}={resolve_target_folder(value, '--set')}"
    return flags, scratch.get(TARGET_REPO_VAR) or None


def _leaf(path: str) -> str:
    return os.path.basename(os.path.normpath(path)).lower()


def _paths(args: argparse.Namespace) -> tuple[str, str]:
    root = os.path.abspath(args.root) if args.root else launcher.default_root()
    shortcut_dir = os.path.abspath(args.shortcut_dir) if args.shortcut_dir else launcher.default_shortcut_dir()
    return root, shortcut_dir


def do_install(args: argparse.Namespace, root: str, shortcut_dir: str, out) -> None:
    if not launcher._same_path(sys.prefix, sys.base_prefix):
        raise InstallError(
            "run this with the base Python, not from a virtual environment "
            "(the launcher uses the base install and would not see the venv's packages)"
        )
    if single_instance.is_instance_running():
        raise InstallError(
            "Shadow Cursor is running. Quit it from its tray icon and run this again.",
            code=1,
        )
    name = _check_name(args.name) if args.name is not None else None
    flags, target = launch_flags(args)
    if name is None and flags:
        raise InstallError("--target-repo and --set need --name: they belong to a named shortcut")
    if target is not None:
        warning = _git_warning(target)
        if warning is not None:
            print(warning, file=sys.stderr)

    try:
        exe = launcher.build_launcher(root)
    except _BUILD_ERRORS as error:
        raise InstallError(
            f"couldn't build the launcher ({error}). If Shadow Cursor is running, quit it from its "
            "tray icon and run this again.", code=1,
        ) from error
    icon = os.path.join(root, "launcher", "ShadowCursor.ico")
    print(f"launcher: {exe}", file=out)
    print(f"icon: {icon}", file=out)

    main_py = os.path.join(launcher.repo_root(), "src", "main.py")
    names = [None] + ([name] if name is not None else [])
    for shortcut_name in names:
        path = os.path.join(shortcut_dir, launcher.shortcut_file_name(shortcut_name))
        arguments = [main_py] + (flags if shortcut_name is not None else [])
        launcher.write_shortcut(path, exe, arguments, launcher.repo_root(), icon)
        print(f"shortcut: {path}  {subprocess.list2cmdline(arguments)}", file=out)


def do_list(shortcut_dir: str, out) -> None:
    names = sorted(n for n in os.listdir(shortcut_dir) if n.lower().endswith(".lnk")) if os.path.isdir(shortcut_dir) else []
    if not names:
        print(f"no shortcuts in {shortcut_dir}", file=out)
    for file_name in names:
        info = launcher.read_shortcut(os.path.join(shortcut_dir, file_name))
        print(f"{file_name}: {info['arguments']}", file=out)


def do_remove(name: str, shortcut_dir: str, out) -> None:
    file_name = launcher.shortcut_file_name(None if name.strip().lower() == "default" else _check_name(name))
    path = os.path.join(shortcut_dir, file_name)
    if not os.path.isfile(path):
        raise InstallError(f"no shortcut {file_name} in {shortcut_dir}", code=1)
    os.remove(path)
    print(f"removed: {path}", file=out)


def do_uninstall(root: str, shortcut_dir: str, out) -> None:
    launcher_dir = os.path.join(root, "launcher")
    if _leaf(launcher_dir) != "launcher" or _leaf(shortcut_dir) != launcher.SHORTCUT_FOLDER_NAME.lower():
        raise InstallError(
            f"refusing to delete {launcher_dir!r} and {shortcut_dir!r}: the folders must be named "
            f"'launcher' and '{launcher.SHORTCUT_FOLDER_NAME}'"
        )
    for folder in (launcher_dir, shortcut_dir):
        if os.path.isdir(folder):
            try:
                shutil.rmtree(folder)
            except OSError as error:
                raise InstallError(
                    f"couldn't delete {folder} ({error}). If Shadow Cursor is running, quit it first.", code=1
                ) from error
            print(f"removed: {folder}", file=out)
        else:
            print(f"not there: {folder}", file=out)


def main(argv: Optional[list[str]] = None, out=None) -> int:
    out = out if out is not None else sys.stdout
    parser = build_parser()
    args = parser.parse_args(argv)
    modes = [bool(args.list), args.remove is not None, bool(args.uninstall)]
    try:
        if launcher.helper_python() != sys.executable:
            raise InstallError("run this with python.exe, not with the Shadow Cursor launcher "
                               "(it would be replacing the file it runs from)")
        if sum(modes) > 1:
            raise InstallError("--list, --remove and --uninstall can't be combined")
        if any(modes) and (args.name is not None or args.target_repo is not None or args.settings):
            raise InstallError("--name, --target-repo and --set only go with building (no --list/--remove/--uninstall)")
        root, shortcut_dir = _paths(args)
        if args.list:
            do_list(shortcut_dir, out)
        elif args.remove is not None:
            do_remove(args.remove, shortcut_dir, out)
        elif args.uninstall:
            do_uninstall(root, shortcut_dir, out)
        else:
            do_install(args, root, shortcut_dir, out)
    except InstallError as error:
        print(f"install_launcher: {error}", file=sys.stderr)
        return error.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
