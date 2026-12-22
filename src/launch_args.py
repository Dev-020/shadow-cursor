"""
Launch flags (#079): settings a Start-menu shortcut can pass, because a shortcut carries
arguments but not environment variables.

Standard library only and no `src` imports: `src/main.py` runs `apply_launch_overrides` before
anything that imports `src.config`, which reads the SHADOW_CURSOR_* variables when it is imported.

Precedence of one setting: its flag, then the process environment, then `.env`, then the default.
The flags overwrite the environment; `load_dotenv()` never overrides an existing variable, so
`.env` ranks below both with no extra code.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from collections.abc import MutableMapping
from typing import Optional

TARGET_REPO_VAR = "SHADOW_CURSOR_TARGET_REPO"

# Names `--set` may not touch: the desktop tests' own switch, #088's `.env` switch and #099's
# instance-mutex override (a test seam).
_REFUSED_NAMES = frozenset({
    "SHADOW_CURSOR_DESKTOP_TESTS", "SHADOW_CURSOR_SKIP_DOTENV", "SHADOW_CURSOR_INSTANCE_MUTEX",
})
_NAME_PATTERN = re.compile(r"SHADOW_CURSOR_[A-Z0-9_]+")


class LaunchArgumentError(ValueError):
    """A launch flag the app refuses; the message is meant for the user."""


def add_launch_arguments(parser: argparse.ArgumentParser) -> None:
    """Add `--target-repo` and the repeatable `--set` to `parser` (used by `main.parse_args` too,
    so `--help` documents them)."""
    parser.add_argument(
        "--target-repo",
        metavar="PATH",
        help="Repository the orchestrator works on and the middle-man may read "
        f"(sets {TARGET_REPO_VAR} for this launch). Must be an existing folder.",
    )
    parser.add_argument(
        "--set",
        dest="settings",
        action="append",
        metavar="NAME=VALUE",
        help="Set one SHADOW_CURSOR_* setting for this launch, over the environment and .env. "
        "Repeatable; the last of the same name wins.",
    )


class _RaisingParser(argparse.ArgumentParser):
    """Reports a malformed flag as `LaunchArgumentError` instead of printing usage and exiting."""

    def error(self, message: str):
        raise LaunchArgumentError(message)


def _parse_setting(text: str) -> tuple[str, str]:
    name, separator, value = text.partition("=")
    if not separator or not name:
        raise LaunchArgumentError(f"--set expects NAME=VALUE, got {text!r}")
    if name in _REFUSED_NAMES:
        raise LaunchArgumentError(f"--set may not change {name}")
    if _NAME_PATTERN.fullmatch(name) is None:
        raise LaunchArgumentError(
            f"--set accepts only upper-case SHADOW_CURSOR_* names, got {name!r}"
        )
    return name, value


def resolve_target_folder(path: str, label: str) -> str:
    """The one rule for the target, wherever it is given: an existing folder, absolute and
    normalised. `label` names the flag in the error. Raises `LaunchArgumentError`."""
    if not path.strip():
        raise LaunchArgumentError(f"{label} cannot be blank")
    resolved = os.path.abspath(os.path.normpath(path))
    if not os.path.isdir(resolved):
        raise LaunchArgumentError(f"{label} is not an existing folder: {path}")
    return resolved


def apply_launch_overrides(argv: list[str], environ: MutableMapping[str, str]) -> list[str]:
    """Apply `--target-repo` and `--set` found in `argv` to `environ`; return the names set.

    Other arguments (such as `--demo`) are left alone for the full parser. Everything is checked
    before anything is written, so a refused flag changes nothing. Raises `LaunchArgumentError`.
    """
    parser = _RaisingParser(add_help=False, allow_abbrev=False)
    add_launch_arguments(parser)
    known, _unknown = parser.parse_known_args(argv)

    updates: dict[str, str] = {}
    target_repo: Optional[str] = known.target_repo
    if target_repo is not None:
        updates[TARGET_REPO_VAR] = resolve_target_folder(target_repo, "--target-repo")

    for text in known.settings or []:
        name, value = _parse_setting(text)
        if name == TARGET_REPO_VAR and target_repo is not None:
            raise LaunchArgumentError(
                f"--target-repo and --set {TARGET_REPO_VAR}=... both name the target; use one"
            )
        if name == TARGET_REPO_VAR:
            if value.strip():  # an empty or blank value stays allowed: it means unset
                value = resolve_target_folder(value, f"--set {TARGET_REPO_VAR}=")
            else:
                value = ""
        updates.pop(name, None)  # a later --set of the same name wins (and moves to the end)
        updates[name] = value

    environ.update(updates)
    return list(updates)


def default_log_dir() -> str:
    r"""`%LOCALAPPDATA%\ShadowCursor\logs`, resolved when called (never at import)."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "ShadowCursor", "logs")


def _sweep_leftover_logs(folder: str) -> None:
    """Best effort: delete `shadow-cursor-<pid>.log` files left by earlier second instances. One
    still being written by a running instance is held open, so its delete fails and is ignored."""
    try:
        names = os.listdir(folder)
    except OSError:
        # Best-effort sweep; missing or unreadable log folder is ignored.
        return
    for name in names:
        if name.startswith("shadow-cursor-") and name.endswith(".log"):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                # Best-effort sweep; files held open by a running instance are skipped.
                pass


_SECRET_NAME_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def _mask_set_arg(text: str) -> str:
    name, separator, value = text.partition("=")
    if separator and value and any(part in name.upper() for part in _SECRET_NAME_PARTS):
        return f"{name}=***"
    return text


def _masked_argv(argv: list[str]) -> list[str]:
    masked: list[str] = []
    mask_next = False
    for arg in argv:
        if arg == "--set":
            masked.append(arg)
            mask_next = True
        elif arg.startswith("--set="):
            masked.append("--set=" + _mask_set_arg(arg[len("--set="):]))
            mask_next = False
        elif mask_next:
            masked.append(_mask_set_arg(arg))
            mask_next = False
        else:
            masked.append(arg)
    return masked


def log_header() -> str:
    """The first line of every redirected log: the pid, the start time (local), the executable and
    the command line. `tools/live/079.py` reads the pid from "Log of pid <digits>": keep that shape."""
    return (f"[Shadow Cursor] Log of pid {os.getpid()}, started {time.strftime('%Y-%m-%d %H:%M:%S')} "
            f"({os.path.basename(sys.executable)}): {subprocess.list2cmdline(_masked_argv(sys.argv))}")


def redirect_output_if_no_console(log_dir: Optional[str] = None) -> bool:
    """Under `pythonw.exe` (the launcher) `sys.stdout` and `sys.stderr` are None, so every `print`
    and log line is lost. Then: keep the last run's log as `shadow-cursor.log.1` (replacing the old
    one), open a fresh `shadow-cursor.log` in `log_dir` and make both streams write to it. Returns
    True when it redirected, False (touching nothing) when both streams exist. A redirected log
    starts with a header line (`log_header`), also the `-<pid>` fallback; `os.devnull` gets none.

    A log that can't be renamed is held open by another running instance: it is never truncated.
    This instance writes to `shadow-cursor-<pid>.log` in the same folder instead. After a
    successful rotation, leftover `shadow-cursor-*.log` files are deleted (best effort).

    Must run before `configure_logging()`: that handler binds `sys.stderr` when it is created."""
    if sys.stdout is not None and sys.stderr is not None:
        return False
    folder = log_dir if log_dir is not None else default_log_dir()
    log_path = os.path.join(folder, "shadow-cursor.log")
    try:
        os.makedirs(folder, exist_ok=True)
        try:
            os.replace(log_path, log_path + ".1")
        except FileNotFoundError:
            _sweep_leftover_logs(folder)  # no previous log: nothing to rotate
        except OSError:
            if os.path.exists(log_path):  # held by another instance: leave it alone
                log_path = os.path.join(folder, f"shadow-cursor-{os.getpid()}.log")
        else:
            _sweep_leftover_logs(folder)
        stream = open(log_path, "w", encoding="utf-8", errors="backslashreplace", buffering=1)
        stream.write(log_header() + "\n")  # #079 r2: whose log this is (the live-check helper parses it)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")  # no folder to log in: still not None
    sys.stdout = stream
    sys.stderr = stream
    return True
