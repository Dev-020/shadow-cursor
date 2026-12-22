"""
The Claude `PreToolUse` command hook (#038 O5b decision 4, plan Q1): the shell allowlist.

Claude runs it before every Bash or PowerShell call of an orchestration session, from the
app-owned `--settings` file:

    "<sys.executable>" "<absolute path of this file>" --root "<dir>" [--root "<dir>" ...]

or, for the orchestrator (#038 O6 decision 4),

    "<sys.executable>" "<absolute path of this file>" --roots-file "<path>"

where the roots file is `{"roots": [...], "read_roots": [...]}`, written by the app (atomically,
in the orchestrator's session folder under profiles_dir) and read at every call, so a chore opened
mid-session is covered. A roots file that is missing, unreadable, invalid or has no roots denies,
with the cause. `read_roots` reach `policy.check_command(read_roots=)`: read-class commands may
also use them.

It reads the hook input on stdin (`tool_name`, `tool_input.command`, `cwd`), asks
`policy.check_command` for Bash, denies PowerShell ("use the Bash tool") and every other tool,
and prints

    {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                            "permissionDecision": "allow" | "deny",
                            "permissionDecisionReason": <reason>}}

then exits 0 (the form the O0 probe confirmed, note 21 §4).

It fails closed: an exception, unreadable JSON, a missing field, an unknown argument or no
`--root` prints a deny with a generic reason and still exits 0. So does a decision that takes
longer than HOOK_DECISION_DEADLINE_SEC (#038 O5b fix step F, S1): reading the input and checking
the command run on a daemon thread, and past the deadline the hook prints a deny and exits. It must
answer before Claude's own timeout for it (engine_profiles.COMMAND_HOOK_TIMEOUT_SEC), because a
hook that answers nothing decides nothing, and under `dontAsk` Claude then runs a command it
classifies read-only (note 21 §2). It imports only the standard library and `policy`: no ledger,
no settings, no Qt, and no token. Its start time matters, since it runs before every shell call.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Sequence, TextIO

# How long the hook may take to decide before it denies on its own (S1). Well under Claude's
# timeout for the hook (engine_profiles.COMMAND_HOOK_TIMEOUT_SEC, 30 s), leaving room for the
# interpreter's start and the answer's write.
HOOK_DECISION_DEADLINE_SEC = 10.0
_DECISION_THREAD_NAME = "command-hook-decision"

_APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

GENERIC_DENY = (
    "The command policy could not check this call, so it is denied. "
    "Don't try to get around this with another tool; ask the orchestrator if you need something else."
)
POWERSHELL_DENY = (
    "The PowerShell tool is not available to you; use the Bash tool for allowed commands. "
    "Don't try to get around this with another tool; ask the orchestrator if you need something else."
)
DEADLINE_DENY = (
    "The command policy took too long to check this call, so it is denied. "
    "Don't try to get around this with another tool; ask the orchestrator if you need something else."
)
OTHER_TOOL_DENY = (
    "This hook only allows Bash commands, so this tool call is denied. "
    "Don't try to get around this with another tool; ask the orchestrator if you need something else."
)


def hook_command(
    roots: Sequence[str] = (), *, roots_file: str | None = None, python: str | None = None,
) -> str:
    """The hook's command line for a settings file: this Python and this file, quoted, with
    forward slashes, and either one `--root` per root (a worker) or, #038 O6 decision 4,
    `--roots-file <path>` (the orchestrator; never both). Raises ValueError for no roots and no
    roots file, both, or a path the quoting can't carry safely (a quote, `$`, a backtick, `%` or a
    newline)."""
    roots = list(roots)
    if roots_file is not None and roots:
        raise ValueError("the command hook takes --root or --roots-file, never both")
    targets = [roots_file] if roots_file is not None else roots
    parts = [python or sys.executable, os.path.abspath(__file__), *targets]
    if not targets or any(not str(p).strip() for p in parts):
        raise ValueError("the command hook needs a Python, its own path and at least one root or a roots file")
    for p in parts:
        if any(ch in str(p) for ch in '"$`%\n\r'):
            raise ValueError(f"can't quote this path for the command hook: {p!r}")

    def q(p: str) -> str:
        return '"' + os.fspath(p).replace("\\", "/") + '"'

    exe, script, *rest = parts
    if roots_file is not None:
        return " ".join([q(exe), q(script), f"--roots-file {q(rest[0])}"])
    return " ".join([q(exe), q(script), *(f"--root {q(r)}" for r in rest)])


def _output(decision: str, reason: str) -> str:
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        },
        ensure_ascii=True,
    )


def _parse_args(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """`--root <dir>` / `--root=<dir>`, repeatable (a worker), or one `--roots-file <path>` /
    `--roots-file=<path>` (#038 O6 decision 4, the orchestrator), never both. Returns (roots, None)
    or ([], roots_file). Anything else raises (fail closed)."""
    roots: list[str] = []
    files: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--root", "--roots-file") and i + 1 < len(argv):
            (roots if a == "--root" else files).append(argv[i + 1])
            i += 2
        elif a.startswith("--root="):
            roots.append(a[len("--root="):])
            i += 1
        elif a.startswith("--roots-file="):
            files.append(a[len("--roots-file="):])
            i += 1
        else:
            raise ValueError(f"unknown argument {a!r}")
    if files:
        if roots or len(files) != 1 or not files[0].strip():
            raise ValueError("one --roots-file, and no --root with it")
        return [], files[0]
    if not roots or any(not r.strip() for r in roots):
        raise ValueError("no --root")
    return roots, None


# The roots file (#038 O6 decision 4): the app writes it atomically; the hook reads it at every
# call, so a chore opened mid-session is covered without restarting the session. Anything but a
# well-formed file denies, with the cause.
ROOTS_FILE_MAX_BYTES = 256 * 1024
ROOTS_FILE_MAX_ENTRIES = 256
_ROOTS_FILE_KEYS = frozenset({"roots", "read_roots"})


class RootsFileError(Exception):
    """The roots file can't be used; `cause` says why, in words for the model (no path)."""

    def __init__(self, cause: str):
        super().__init__(cause)
        self.cause = cause


def roots_file_deny(cause: str) -> str:
    return (
        f"The command policy could not read the list of your folders ({cause}), so it is denied. "
        "Don't try to get around this with another tool; ask the user if this keeps happening."
    )


def _string_list(data: dict, key: str, *, required: bool) -> list[str]:
    value = data.get(key, None if required else [])
    if value is None:
        raise RootsFileError(f"it has no {key}")
    if not isinstance(value, list) or len(value) > ROOTS_FILE_MAX_ENTRIES:
        raise RootsFileError(f"its {key} is not a list of folders")
    if any(not isinstance(v, str) or not v.strip() for v in value):
        raise RootsFileError(f"its {key} has an entry that is not a folder")
    if required and not value:
        raise RootsFileError(f"its {key} is empty")
    return list(value)


def read_roots_file(path: str) -> tuple[list[str], list[str]]:
    """(roots, read_roots) from the JSON file `{"roots": [...], "read_roots": [...]}`. Raises
    RootsFileError when it is missing, unreadable, too large, not valid JSON, has a key other than
    those two, or has no roots."""
    try:
        with open(path, "rb") as f:
            raw = f.read(ROOTS_FILE_MAX_BYTES + 1)
    except FileNotFoundError:
        raise RootsFileError("the file is missing") from None
    except OSError:
        raise RootsFileError("the file can't be read") from None
    if len(raw) > ROOTS_FILE_MAX_BYTES:
        raise RootsFileError("the file is too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RootsFileError("the file is not valid JSON") from None
    if not isinstance(data, dict):
        raise RootsFileError("the file is not a JSON object")
    if set(data) - _ROOTS_FILE_KEYS:
        raise RootsFileError("the file has an unknown key")
    return _string_list(data, "roots", required=True), _string_list(data, "read_roots", required=False)


def decide(payload: object, roots: Sequence[str], read_roots: Sequence[str] = ()) -> tuple[str, str]:
    """("allow" | "deny", reason) for one hook input. Raises on a malformed input. `read_roots`
    (the orchestrator's, from its roots file) widen where read-class commands may reach."""
    if not isinstance(payload, dict):
        raise ValueError("the hook input is not an object")
    event = payload.get("hook_event_name", "PreToolUse")
    if event != "PreToolUse":
        raise ValueError("not a PreToolUse input")
    tool = payload["tool_name"]
    if tool == "PowerShell":
        return "deny", POWERSHELL_DENY
    if tool != "Bash":
        return "deny", OTHER_TOOL_DENY
    command = payload["tool_input"]["command"]
    cwd = payload["cwd"]
    if not isinstance(command, str) or not isinstance(cwd, str) or not cwd.strip():
        raise ValueError("the command or cwd is missing")

    if _APP_ROOT not in sys.path:
        sys.path.insert(0, _APP_ROOT)
    from src.orchestration import policy

    verdict = policy.check_command(command, roots=roots, cwd=cwd, read_roots=read_roots)
    return ("allow" if verdict.allowed else "deny"), verdict.reason


def main(
    stdin: TextIO | None = None,
    argv: Sequence[str] | None = None,
    stdout: TextIO | None = None,
    *,
    deadline: float | None = None,
) -> int:
    """Run the hook: read the input, print the decision, return 0. Never raises. The reading and
    the check run on a daemon thread; if they haven't finished within `deadline` seconds
    (default HOOK_DECISION_DEADLINE_SEC), the decision is a deny (DEADLINE_DENY)."""
    out = stdout if stdout is not None else sys.stdout
    result: list[tuple[str, str]] = []

    def work() -> None:
        try:
            roots, roots_file = _parse_args(list(sys.argv[1:] if argv is None else argv))
            raw = stdin.read() if stdin is not None else sys.stdin.buffer.read().decode("utf-8")
            payload = json.loads(raw)
            read_roots: list[str] = []
            if roots_file is not None:
                try:
                    roots, read_roots = read_roots_file(roots_file)
                except RootsFileError as e:
                    result.append(("deny", roots_file_deny(e.cause)))
                    return
            result.append(decide(payload, roots, read_roots))
        except BaseException:  # noqa: BLE001 -- fail closed on anything, SystemExit included
            result.append(("deny", GENERIC_DENY))

    try:
        worker = threading.Thread(target=work, name=_DECISION_THREAD_NAME, daemon=True)
        worker.start()
        worker.join(HOOK_DECISION_DEADLINE_SEC if deadline is None else deadline)
        decision, reason = result[0] if result else ("deny", DEADLINE_DENY)
    except BaseException:  # noqa: BLE001 -- no thread, or interrupted: fail closed
        decision, reason = "deny", GENERIC_DENY
    try:
        out.write(_output(decision, reason) + "\n")
        out.flush()
    except Exception:  # noqa: BLE001 -- nothing more to do; Claude treats no output as no decision
        pass
    return 0


def _decision_still_running() -> bool:
    return any(t.name == _DECISION_THREAD_NAME and t.is_alive() for t in threading.enumerate())


if __name__ == "__main__":
    code = main()
    if _decision_still_running():
        # The deadline passed with the check still running: the answer is written and flushed;
        # exit now rather than let a stuck thread hold the interpreter's shutdown.
        try:
            sys.stdout.flush()
        finally:
            os._exit(code)
    sys.exit(code)
