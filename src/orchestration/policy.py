"""
Safety and fan-out policy for the orchestration engine (#038) — the security boundary.

Pure module: no Qt, no `cli_session`, no `bridge`, no `ledger` imports, so it stays
unit-testable in isolation (AGENTS.md invariant #5). Command safety is decided here by a
static allowlist, never by a model's own judgement (invariant #7) — an agent-judged safety
check is precisely the thing a prompt injection would edit.

#038 O5b G1 (plan Q1, decisions 2–3): `scan_command` is the one quote-aware scanner,
`classify_command` is rebuilt on it (#050 items 3–4), and `check_command` is the shell
allowlist with path confinement that both enforcement points call: the Claude `PreToolUse`
hook (`command_hook.py`) and AGY's `run_command` tool. Deny by default: the `approval` class is
denied until an approval path to the UI exists.

#038 O6 (decision 3): `check_command(read_roots=)` lets a read-class command (`_is_read_class`:
the read-only programs, `cd <folder>` and git's reading subcommands, never with `--output`) have
its cwd and paths in the read roots too; everything else still needs `roots`. `cd <folder>` alone
is on the allowlist, confined like any path. Workers pass no read roots.

#038 O3 C2 adds the close's scope matcher (`touches_cover`, plan Q4) and the Q10 floor
(`PROTECTED_CLOSE_PATHS`, `protected_close_files`). The latter reads two blobs from git through
`worktree`'s one git runner, imported lazily inside the function, so importing this module still
pulls in nothing beyond `models`.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import sys
from dataclasses import dataclass
from pathlib import PurePath
from typing import Iterable, Literal, Sequence

from src.orchestration.models import TaskRecord

Classification = Literal["auto", "approval", "forbidden"]

# ---------------------------------------------------------------------------
# The scanner (#038 O5b decision 2, #050 item 4)
# ---------------------------------------------------------------------------
#
# One pass over the raw string, tracking single and double quotes. Operators outside quotes
# separate segments; inside quotes they are literal, so `git commit -m "fix a & b"` is one
# segment. Deliberately not `shlex`: `shlex(posix=True)` treats backslash as an escape character
# and mangles Windows paths like `C:\Users\x`.
#
# Backslashes. A no-shell runner (AGY's `run_command`) passes them through literally; bash (the
# Claude Bash tool) drops an unquoted backslash and keeps the character after it, so `.\./x` is
# `../x` to bash. Every token therefore carries both readings, and `check_command` allows a
# command only when both pass. A backslash that would change how the string is split or quoted
# (before a space, a quote, an operator, `$`, a backtick or another backslash) is unparseable.

# Operator characters outside quotes. A run of them is one operator (`&&`, `||`, `>>`, `2>`,
# `&>`, `|&` ...). Parentheses (subshells, `$(`) count as operators too.
_OPERATOR_CHARS = frozenset(";&|<>()\n")
_UNSAFE_AFTER_BACKSLASH = frozenset(" \t\n'\"\\$`;&|<>()")
_DQ_ESCAPABLE = frozenset('"\\$`\n')
_QUOTED = "\x01"  # stands for a quoted or escaped character in a token's shape


def _has_brace_expansion(shape: str) -> bool:
    """True when `shape` (quoted/escaped characters masked as `_QUOTED`) has an unquoted `{`
    with a matching unquoted `}`, and between them, at any nesting depth, an unquoted `,` or
    `..` (#058 P2 decision 1)."""
    stack: list[bool] = []
    i, n = 0, len(shape)
    while i < n:
        c = shape[i]
        if c == "{":
            stack.append(False)
        elif c == "}":
            if stack and stack.pop():
                return True
        elif stack and c == ",":
            stack = [True] * len(stack)
        elif stack and c == "." and i + 1 < n and shape[i + 1] == ".":
            stack = [True] * len(stack)
            i += 1
        i += 1
    return False


@dataclass(frozen=True)
class Token:
    """One word of a command. `text` has the quotes removed and backslashes kept (what a runner
    without a shell passes on); `shell` is how bash reads it (an unquoted backslash dropped)."""

    text: str
    shell: str


@dataclass(frozen=True)
class ScannedCommand:
    """A command split into segments of tokens. `operators` are the operator runs found outside
    quotes, `expansions` what the shell would expand (`$`, a backtick, `~`, `{…}`), and `problem`
    why the string can't be parsed reliably (None when it can)."""

    segments: tuple[tuple[Token, ...], ...]
    operators: tuple[str, ...]
    expansions: tuple[str, ...]
    problem: str | None


def scan_command(cmd: str) -> ScannedCommand:
    """Split `cmd` into segments and tokens, quote-aware, in one pass. Never raises."""
    segments: list[tuple[Token, ...]] = []
    operators: list[str] = []
    expansions: list[str] = []
    problems: list[str] = []
    seg: list[Token] = []
    text: list[str] = []
    shell: list[str] = []
    shape: list[str] = []  # unquoted characters as themselves, quoted/escaped ones as _QUOTED
    in_token = False
    quote: str | None = None

    def note(bucket: list[str], item: str) -> None:
        if item not in bucket:
            bucket.append(item)

    def end_token() -> None:
        nonlocal in_token
        if in_token:
            if _has_brace_expansion("".join(shape)):
                note(expansions, "{…}")
            seg.append(Token("".join(text), "".join(shell)))
        text.clear()
        shell.clear()
        shape.clear()
        in_token = False

    def end_segment() -> None:
        end_token()
        if seg:
            segments.append(tuple(seg))
            seg.clear()

    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if (ord(c) < 32 and c not in "\t\n") or c == "\x7f":
            note(problems, "a control character")
            i += 1
            continue
        if quote == "'":
            if c == "'":
                quote = None
            else:
                text.append(c)
                shell.append(c)
                shape.append(_QUOTED)
            i += 1
            continue
        if quote == '"':
            if c == '"':
                quote = None
            else:
                if c == "\\" and i + 1 < n and cmd[i + 1] in _DQ_ESCAPABLE:
                    note(problems, "a backslash escape inside double quotes")
                elif c in "$`":
                    note(expansions, c)
                text.append(c)
                shell.append(c)
                shape.append(_QUOTED)
            i += 1
            continue
        # Outside quotes.
        if c in "'\"":
            quote = c
            in_token = True
            i += 1
            continue
        if c == "\\":
            nxt = cmd[i + 1] if i + 1 < n else ""
            in_token = True
            if not nxt or nxt in _UNSAFE_AFTER_BACKSLASH:
                note(problems, "a backslash before a space, quote, operator or the end")
                text.append(c)
                shell.append(c)
                shape.append(_QUOTED)
                i += 1
                continue
            text.append(c + nxt)
            shell.append(nxt)
            shape.append(_QUOTED)
            i += 2
            continue
        if c in " \t":
            end_token()
            i += 1
            continue
        if c in _OPERATOR_CHARS:
            if c in "<>" and in_token and shape and all(ch.isdigit() for ch in shape):
                # `2>`: the digits are the redirected descriptor, not an argument.
                text.clear()
                shell.clear()
                shape.clear()
                in_token = False
            end_segment()
            j = i
            while j < n and cmd[j] in _OPERATOR_CHARS:
                j += 1
            operators.append(cmd[i:j])
            i = j
            continue
        if c in "$`":
            note(expansions, c)
        elif c == "~" and (not shape or shape[-1] in "=:"):
            note(expansions, "~")
        elif c == "#" and not in_token:
            note(problems, "a # comment")
        text.append(c)
        shell.append(c)
        shape.append(c)
        in_token = True
        i += 1
    if quote:
        note(problems, "an unbalanced quote")
    end_segment()
    return ScannedCommand(tuple(segments), tuple(operators), tuple(expansions), "; ".join(problems) or None)


# ---------------------------------------------------------------------------
# Classification: forbidden, the allowlist ("auto"), and everything else ("approval")
# ---------------------------------------------------------------------------
#
# Matched on the resolved executable + subcommand of each segment, never a substring search of
# the raw string. `auto` is exactly the allowlist of plan Q1 / O5b decision 3; nothing else is.

_READ_ONLY_EXECUTABLES = frozenset(
    {"ls", "dir", "cat", "type", "head", "tail", "wc", "grep", "findstr", "pwd", "echo"}
)
_FILE_EXECUTABLES = frozenset({"mkdir", "touch", "rm"})
_PYTHON_EXECUTABLES = frozenset({"python", "python3", "py"})
_GIT_READ_SUBCOMMANDS = frozenset({"status", "log", "diff", "show", "ls-files", "rev-parse", "blame", "grep"})
_GIT_WRITE_SUBCOMMANDS = frozenset({"add", "rm", "mv", "restore", "commit"})
_GIT_BRANCH_LISTING_FLAGS = frozenset({"--list", "-a", "-r", "-v", "-vv", "--show-current"})
_GIT_MERGE_FLAGS = frozenset({"--abort", "--continue", "--no-edit"})
# Git global options that take the next word as their value (when not given as `--opt=value`).
_GIT_GLOBAL_WITH_VALUE = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env", "--super-prefix"}
)
# The only git global option allowed before the subcommand; every other one (-C, -c, --git-dir,
# --work-tree, --exec-path, --namespace, --config-env, -p ...) is denied.
_GIT_GLOBAL_ALLOWED = frozenset({"--no-pager"})

_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")

# AGENTS.md invariant #6 / plan §4: nothing may touch the engine profile directories.
_PROTECTED_PATH_FRAGMENTS = ("shadowcursor/engines", "shadowcursor/settings.json")

ALLOWED_SUMMARY = (
    "Allowed: one command at a time, with no chaining, redirection or $, backtick or ~ expansion, "
    "and paths inside your worktree: ls, dir, cat, type, head, tail, wc, grep, findstr, pwd, echo; "
    "git status, log, diff, show, ls-files, rev-parse, blame, grep, branch (listing only), add, rm, "
    "mv, restore, commit and merge; python -m pytest; mkdir, touch, and rm without -r; cd <folder>."
)
REASON_TAIL = "Don't try to get around this with another tool; ask the orchestrator if you need something else."


def _normalize(raw: str) -> str:
    return posixpath.normpath(raw.replace("\\", "/").lower())


def _touches_protected_path(raw: str) -> bool:
    folded = raw.replace("\\", "/").lower()
    norm = _normalize(raw)
    for frag in _PROTECTED_PATH_FRAGMENTS:
        if frag in folded or frag in norm:
            return True
        if any(frag in posixpath.normpath(part) for part in folded.split()):
            return True
    return False


def _protected_path_detail(raw: str) -> str:
    folded = raw.replace("\\", "/").lower()
    norm = _normalize(raw)
    for part in (folded, norm, *(posixpath.normpath(p) for p in folded.split())):
        if "shadowcursor/settings.json" in part:
            return "Shadow Cursor's settings file"
    return "a path under the app's engine profiles"


def _resolved_executable(token: str) -> str:
    name = PurePath(token.replace("\\", "/")).name.lower()
    if name.endswith(".exe"):
        name = name[: -len(".exe")]
    return name


def _is_long_opt(arg: str, full: str) -> bool:
    """`arg` is the long option `full`, or an abbreviation of it (git and GNU getopt accept
    unambiguous prefixes such as `--rec` for `--recursive`), with or without `=value`."""
    name = arg.split("=", 1)[0].lower()
    return len(name) >= 3 and name.startswith("--") and full.startswith(name)


def _has_flag_letters(args: Sequence[str], letters: str) -> bool:
    """True if every character in `letters` appears across this segment's short (`-xy`) flags."""
    remaining = set(letters)
    for arg in args:
        if arg.startswith("--") or not arg.startswith("-"):
            continue
        remaining -= set(arg[1:].lower())
    return not remaining


def _rm_is_recursive(args: Sequence[str]) -> bool:
    return any(_is_long_opt(a, "--recursive") for a in args) or _has_flag_letters(args, "r")


def _rm_is_forced(args: Sequence[str]) -> bool:
    return any(_is_long_opt(a, "--force") for a in args) or _has_flag_letters(args, "f")


def _is_root_like(target: str) -> bool:
    """`/`, `/*`, `~`, a drive (`C:`, `C:/`, `C:/*`) or Git Bash's drive form (`/c`, `/c/`)."""
    t = target.replace("\\", "/")
    if t.endswith("/*"):
        t = t[:-1]
    if len(t) > 1:
        t = t.rstrip("/") or "/"
    return t in ("/", "~") or re.fullmatch(r"[A-Za-z]:|/[A-Za-z]", t) is not None


def _is_rm_rf_of_root(tokens: Sequence[str]) -> bool:
    args = tokens[1:]
    targets = [a for a in args if not a.startswith("-")]
    root_like = (not targets) or any(_is_root_like(t) for t in targets)
    return _rm_is_recursive(args) and _rm_is_forced(args) and root_like


def _git_split(args: Sequence[str]) -> tuple[list[str], str, list[str]]:
    """git's words as (global options, subcommand, the rest)."""
    globals_: list[str] = []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        globals_.append(args[i])
        if args[i] in _GIT_GLOBAL_WITH_VALUE and i + 1 < len(args):
            globals_.append(args[i + 1])
            i += 1
        i += 1
    sub = args[i] if i < len(args) else ""
    return globals_, sub, list(args[i + 1 :])


@dataclass(frozen=True)
class _Judgement:
    klass: Classification
    cause: str  # "auto", "forbidden", "approval", "unlisted", "env", "empty", "hooks"
    detail: str = ""


_AUTO = _Judgement("auto", "auto")


def _judge_git(args: Sequence[str]) -> _Judgement:
    globals_, sub, rest = _git_split(args)
    low = sub.lower()
    if low == "push":
        return _Judgement("forbidden", "forbidden", "git push")
    if low == "reset" and any(_is_long_opt(a, "--hard") for a in rest):
        return _Judgement("forbidden", "forbidden", "git reset --hard")
    if low == "clean" and (any(_is_long_opt(a, "--force") for a in rest) or _has_flag_letters(rest, "f")) \
            and _has_flag_letters(rest, "d"):
        return _Judgement("forbidden", "forbidden", "git clean with --force and -d")
    bad_globals = [g for g in globals_ if g.startswith("-") and g not in _GIT_GLOBAL_ALLOWED]
    if bad_globals:
        return _Judgement("approval", "approval", f"git options before the subcommand ({bad_globals[0]})")
    if not sub:
        return _Judgement("approval", "approval", "git without a subcommand")
    if sub in _GIT_READ_SUBCOMMANDS:
        if sub in ("diff", "log", "show") and any(_is_long_opt(a, "--ext-diff") for a in rest):
            return _Judgement("approval", "approval", f"git {sub} --ext-diff")
        if sub == "grep" and any(
            _is_long_opt(a, "--open-files-in-pager") or (a.startswith("-") and not a.startswith("--") and "O" in a)
            for a in rest
        ):
            return _Judgement("approval", "approval", "git grep --open-files-in-pager")
        return _AUTO
    if sub == "branch":
        if all(a in _GIT_BRANCH_LISTING_FLAGS for a in rest):
            return _AUTO
        return _Judgement("approval", "approval", "git branch other than listing branches")
    if sub == "commit":
        if _commit_skips_hooks(rest):
            return _Judgement("approval", "hooks", "git commit --no-verify")
        if _commit_is_interactive(rest):
            return _Judgement("approval", "approval", "git commit with an interactive flag")
    if sub == "add" and _add_is_interactive(rest):
        return _Judgement("approval", "approval", "git add with an interactive flag")
    if sub == "rm" and _git_rm_is_recursive(rest):
        return _Judgement("approval", "approval", "git rm with -r or a glob pathspec")
    if sub == "restore" and _restore_is_interactive(rest):
        return _Judgement("approval", "approval", "git restore with an interactive flag")
    if sub in _GIT_WRITE_SUBCOMMANDS:
        return _AUTO
    if sub == "merge":
        return _judge_git_merge(rest)
    return _Judgement("approval", "approval", f"git {sub}")


# `git commit`'s options that take the next word as their value (or the rest of a short cluster:
# `-mfix`), and the short ones whose optional value can only be attached (`-uno`, `-S<keyid>`).
_COMMIT_VALUE_SHORT = frozenset("mFCct")
_COMMIT_ATTACHED_SHORT = frozenset("uS")
_COMMIT_VALUE_LONG = frozenset({
    "--message", "--file", "--template", "--reuse-message", "--reedit-message", "--author", "--date",
    "--cleanup", "--fixup", "--squash", "--trailer", "--pathspec-from-file",
})
_INTERACTIVE_GIT_LONG = ("--edit", "--interactive", "--patch")
_INTERACTIVE_GIT_SHORT = frozenset("eip")
_COMMIT_INTERACTIVE_LONG = ("--edit", "--interactive", "--patch", "--reedit-message")
_COMMIT_INTERACTIVE_SHORT = frozenset("eipc")


def _commit_skips_hooks(rest: Sequence[str]) -> bool:
    """`git commit`'s words include `--no-verify` (or an abbreviation of it) or `-n`, which skip
    the repository's pre-commit and commit-msg hooks. Option values (a message of "-n" or "--")
    are skipped over, including abbreviated long options (#058 P2 decision 4)."""
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            return False
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            if _is_long_opt(name, "--no-verify"):
                return True
            if not eq and any(_is_long_opt(name, opt) for opt in _COMMIT_VALUE_LONG):
                i += 1
        elif a.startswith("-") and len(a) > 1:
            for j in range(1, len(a)):
                ch = a[j]
                if ch == "n":
                    return True
                if ch in _COMMIT_ATTACHED_SHORT:
                    break
                if ch in _COMMIT_VALUE_SHORT:
                    if j == len(a) - 1:
                        i += 1
                    break
        i += 1
    return False


def _commit_is_interactive(rest: Sequence[str]) -> bool:
    """`git commit`'s words include `-e`/`--edit`, `-i`/`--interactive`, `-p`/`--patch`, or
    `-c`/`--reedit-message` (or a long prefix of them), which open an editor or wait for input
    (#058 P2 decision 7, fix round F4)."""
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            return False
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            if any(_is_long_opt(name, opt) for opt in _COMMIT_INTERACTIVE_LONG):
                return True
            if not eq and any(_is_long_opt(name, opt) for opt in _COMMIT_VALUE_LONG):
                i += 1
        elif a.startswith("-") and len(a) > 1:
            for j in range(1, len(a)):
                ch = a[j]
                if ch in _COMMIT_INTERACTIVE_SHORT:
                    return True
                if ch in _COMMIT_ATTACHED_SHORT:
                    break
                if ch in _COMMIT_VALUE_SHORT:
                    if j == len(a) - 1:
                        i += 1
                    break
        i += 1
    return False


def _restore_is_interactive(rest: Sequence[str]) -> bool:
    """`git restore` with `-p` / `--patch` (or prefix forms, or in a short cluster) prompts
    per hunk (#058 P2 fix round F4)."""
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            return False
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            if _is_long_opt(name, "--patch"):
                return True
            if not eq and (
                _is_long_opt(name, "--source")
                or _is_long_opt(name, "--pathspec-from-file")
                or _is_long_opt(name, "--conflict")
            ):
                i += 1
        elif a.startswith("-") and len(a) > 1:
            for j in range(1, len(a)):
                ch = a[j]
                if ch == "p":
                    return True
                if ch == "s":
                    if j == len(a) - 1:
                        i += 1
                    break
        i += 1
    return False


def _add_is_interactive(rest: Sequence[str]) -> bool:
    """`git add`'s words include `-e`/`--edit`, `-i`/`--interactive` or `-p`/`--patch` (or a
    long prefix of them) (#058 P2 decision 7)."""
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            return False
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            if any(_is_long_opt(name, opt) for opt in _INTERACTIVE_GIT_LONG):
                return True
            if not eq and _is_long_opt(name, "--pathspec-from-file"):
                i += 1
        elif a.startswith("-") and len(a) > 1:
            if any(ch in _INTERACTIVE_GIT_SHORT for ch in a[1:]):
                return True
        i += 1
    return False


def _git_rm_is_recursive(rest: Sequence[str]) -> bool:
    """`git rm`'s options before `--` include `-r` (alone or in a cluster) or `--recursive`
    (#058 P2 decision 7), or any pathspec is a glob pattern (#058 P2 fix round F3)."""
    i = 0
    after_sep = False
    while i < len(rest):
        a = rest[i]
        if after_sep:
            if any(ch in a for ch in "*?[") or a.startswith((":(" , ":/")):
                return True
        elif a == "--":
            after_sep = True
        elif a.startswith("--"):
            name, eq, _ = a.partition("=")
            if _is_long_opt(name, "--recursive"):
                return True
            if not eq and _is_long_opt(name, "--pathspec-from-file"):
                i += 1
        elif a.startswith("-") and len(a) > 1:
            if "r" in a[1:].lower():
                return True
        else:
            if any(ch in a for ch in "*?[") or a.startswith((":(" , ":/")):
                return True
        i += 1
    return False


def _judge_git_merge(rest: Sequence[str]) -> _Judgement:
    """`git merge <ref>`, or `--abort` / `--continue`, optionally with `--no-edit` and `-m`."""
    refs: list[str] = []
    control = False
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("--abort", "--continue"):
            control = True
        elif a in ("-m", "--message"):
            i += 1
            if i >= len(rest):
                return _Judgement("approval", "approval", f"git merge {a} without a message")
        elif a.startswith("--") and _is_long_opt(a, "--no-verify"):
            return _Judgement("approval", "hooks", "git merge --no-verify")
        elif a in _GIT_MERGE_FLAGS or a.startswith("--message=") or (a.startswith("-m") and not a.startswith("--")):
            pass
        elif a.startswith("-"):
            return _Judgement("approval", "approval", f"git merge {a}")
        else:
            refs.append(a)
        i += 1
    if control and not refs:
        return _AUTO
    if not control and len(refs) == 1:
        return _AUTO
    return _Judgement("approval", "approval", "git merge other than one ref, --abort or --continue")


def _judge_segment(tokens: Sequence[str]) -> _Judgement:
    if not tokens:
        return _Judgement("approval", "empty", "an empty command")
    if _ASSIGNMENT_RE.match(tokens[0]):
        return _Judgement("approval", "env", tokens[0].split("=", 1)[0])

    exe = _resolved_executable(tokens[0])
    args = list(tokens[1:])

    if exe == "format":
        return _Judgement("forbidden", "forbidden", "format")
    if exe == "rm":
        if _is_rm_rf_of_root(tokens):
            return _Judgement("forbidden", "forbidden", "rm -rf of a drive or filesystem root")
        if _rm_is_recursive(args):
            return _Judgement("approval", "approval", "rm with a recursive flag")
        return _AUTO
    if exe == "git":
        return _judge_git(args)
    if exe == "cd":
        # #038 O6 decision 3: `cd <folder>` alone, its folder confined like any path argument.
        # Claude's Bash tool keeps its cwd between calls, so this is how an agent reaches another
        # of its folders. `cd` alone, `cd -` and any option are denied (`cd ~` is an expansion).
        if len(args) == 1 and not args[0].startswith("-"):
            return _AUTO
        return _Judgement("approval", "approval", "cd other than `cd <folder>`")
    if exe in _READ_ONLY_EXECUTABLES or exe in _FILE_EXECUTABLES:
        return _AUTO
    if exe in _PYTHON_EXECUTABLES:
        if len(args) >= 2 and args[0] == "-m" and args[1].lower() == "pytest":
            return _AUTO
        return _Judgement("approval", "unlisted", f"{exe} other than `{exe} -m pytest`")
    return _Judgement("approval", "unlisted", exe or tokens[0])


def _assess(cmd: str) -> tuple[Classification, str, ScannedCommand | None]:
    """(class, the forbidden detail when forbidden, the scan)."""
    raw = cmd.strip()
    if not raw:
        return "approval", "", None
    sc = scan_command(raw)
    views = [
        " ".join(t.text for seg in sc.segments for t in seg),
        " ".join(t.shell for seg in sc.segments for t in seg),
        raw,
        raw.replace("\\", ""),
    ]
    for v in views:
        if _touches_protected_path(v):
            return "forbidden", _protected_path_detail(v), sc

    literal = [_judge_segment([t.text for t in seg]) for seg in sc.segments]
    for seg, lit in zip(sc.segments, literal):
        if lit.klass == "forbidden":
            return "forbidden", lit.detail, sc
        sh = _judge_segment([t.shell for t in seg])
        if sh.klass == "forbidden":
            return "forbidden", sh.detail, sc

    if not literal or sc.problem or sc.operators or sc.expansions or len(literal) > 1:
        return "approval", "", sc
    if literal[0].klass == "auto":
        for view in ([t.text for t in sc.segments[0]], [t.shell for t in sc.segments[0]]):
            try:
                _path_args(view)
            except (_AmbiguousOption, _UnrecognizedOption):
                return "approval", "", sc
    return literal[0].klass, "", sc


def classify_command(cmd: str) -> Classification:
    """Classify a shell command string: "forbidden" (never runs), "auto" (the allowlist of plan
    Q1, O5b decision 3) or "approval" (everything else). A chain, an expansion or an unparseable
    string is never "auto"; it is "forbidden" when any segment is. Never raises."""
    try:
        return _assess(cmd)[0]
    except Exception:  # noqa: BLE001 -- the classifier never raises; unknown is not "auto"
        return "approval"


# ---------------------------------------------------------------------------
# check_command: the allowlist plus path confinement (#038 O5b decision 3)
# ---------------------------------------------------------------------------

_EXEMPT, _PATH, _VALUE, _ATTACHED = "exempt", "path", "value", "attached"
_GREP_SHORT = {"e": _EXEMPT, "f": _PATH, "A": _VALUE, "B": _VALUE, "C": _VALUE, "m": _VALUE, "d": _VALUE, "D": _VALUE}
_GREP_LONG = {
    "--regexp": _EXEMPT, "--file": _PATH, "--after-context": _VALUE, "--before-context": _VALUE,
    "--context": _VALUE, "--max-count": _VALUE, "--directories": _VALUE, "--devices": _VALUE,
    "--include": _VALUE, "--exclude": _VALUE, "--exclude-dir": _VALUE, "--exclude-from": _PATH,
    "--label": _VALUE, "--binary-files": _VALUE,
}
_GIT_GREP_SHORT = {"e": _EXEMPT, "f": _PATH, "A": _VALUE, "B": _VALUE, "C": _VALUE, "m": _VALUE}
_GIT_GREP_LONG = {"--max-depth": _VALUE, "--max-count": _VALUE, "--context": _VALUE}
_MESSAGE_SHORT = {"m": _EXEMPT}
_MESSAGE_LONG = {"--message": _EXEMPT}
_COMMIT_SHORT = {"m": _EXEMPT, "F": _PATH, "C": _VALUE, "c": _VALUE, "t": _PATH, "S": _ATTACHED, "u": _ATTACHED}
_COMMIT_LONG = {
    "--message": _EXEMPT, "--file": _PATH, "--template": _PATH,
    "--reuse-message": _VALUE, "--reedit-message": _VALUE,
    "--author": _EXEMPT, "--date": _VALUE, "--cleanup": _VALUE,
    "--fixup": _VALUE, "--squash": _VALUE, "--trailer": _EXEMPT,
    "--pathspec-from-file": _PATH,
}
_LOG_LONG = {"--grep": _EXEMPT}
_FINDSTR_FLAGS = frozenset("belrsixvnmop?")
_FINDSTR_WHOLE = frozenset({"/off", "/offline", "-off", "-offline"})
_FINDSTR_FLAG_RE = re.compile(r"[/-](?:[belrsixvnmop]|off(?:line)?|\?)", re.I)
_FINDSTR_VALUE_RE = re.compile(r"[/-]([a-z]):(.*)", re.I | re.S)
_GLOB_CHARS = "*?["
_GIT_BASH_DRIVE_RE = re.compile(r"/([A-Za-z])(?=/|$)")
# How many directory entries one glob's check may look at (#038 O5b fix step F, S1). The walk is
# bounded by entries visited, not only by matches, so a pattern that matches little over a huge
# tree can't keep the hook past its deadline; past the bound the command is denied.
_MAX_GLOB_ENTRIES = 20_000


class _AmbiguousOption(Exception):
    """A long option prefix matches several table entries with different kinds."""

    def __init__(self, option: str):
        super().__init__(option)
        self.option = option


class _UnrecognizedOption(Exception):
    """An option does not match known flags or value syntax."""

    def __init__(self, option: str):
        super().__init__(option)
        self.option = option


def _resolve_long_opt(name: str, long: dict[str, str]) -> str | None:
    """Resolve `--name` against `long` by exact match or `_is_long_opt` prefix (#058 P2 decision 4).
    Raises `_AmbiguousOption` when several matches have different kinds."""
    low = name.lower()
    if low in long:
        return long[low]
    matches = [full for full in long if _is_long_opt(low, full)]
    if not matches:
        return None
    kinds = {long[m] for m in matches}
    if len(kinds) > 1:
        raise _AmbiguousOption(name)
    return next(iter(kinds))


def _looks_like_path(value: str) -> bool:
    return (
        "/" in value or "\\" in value or value.startswith((".", "~"))
        or re.match(r"[A-Za-z]:", value) is not None
    )


def _walk_args(
    args: Sequence[str],
    *,
    short: dict[str, str] | None = None,
    long: dict[str, str] | None = None,
    pattern_first: bool = False,
    pattern_short: str = "",
    pattern_long: Iterable[str] = (),
) -> list[str]:
    """The arguments of one command whose paths must be confined: every positional and every
    option value, except message and pattern values (`_EXEMPT`) and optional attached values
    (`_ATTACHED`). With `pattern_first`, the first positional is the search pattern unless a
    pattern option (`-e`, `-f`, `--regexp`, `--file`, or a prefix of them) was given."""
    short = short or {}
    long = long or {}
    pattern_long = tuple(pattern_long)
    checked: list[str] = []
    positionals: list[str] = []
    had_pattern_option = False
    end_of_options = False
    i = 0
    while i < len(args):
        a = args[i]
        if end_of_options or a == "-" or not a.startswith("-"):
            positionals.append(a)
        elif a == "--":
            end_of_options = True
        elif a.startswith("--"):
            name, eq, value = a.partition("=")
            kind = _resolve_long_opt(name, long)
            if any(_is_long_opt(name, p) for p in pattern_long):
                had_pattern_option = True
            if eq:
                if kind != _EXEMPT:
                    checked.append(value)
            elif kind is not None:
                i += 1
                if i < len(args) and kind != _EXEMPT:
                    checked.append(args[i])
        else:
            for j in range(1, len(a)):
                ch = a[j]
                if ch in pattern_short:
                    had_pattern_option = True
                kind = short.get(ch)
                attached = a[j + 1 :]
                if kind is None:
                    if attached and _looks_like_path(attached):
                        checked.append(attached)
                    continue
                if kind == _ATTACHED:
                    break
                if attached:
                    if kind != _EXEMPT:
                        checked.append(attached)
                else:
                    i += 1
                    if i < len(args) and kind != _EXEMPT:
                        checked.append(args[i])
                break
        i += 1
    if pattern_first and not had_pattern_option and positionals:
        positionals = positionals[1:]
    return checked + positionals


def _findstr_args(args: Sequence[str]) -> list[str]:
    checked: list[str] = []
    positionals: list[str] = []
    had_pattern_option = False
    for a in args:
        if a in ("/", "-") or not (a.startswith("/") or a.startswith("-")):
            positionals.append(a)
            continue
        if a.lower() in _FINDSTR_WHOLE:
            continue
        if ":" in a[1:]:
            colon = a.index(":")
            prefix = a[1:colon]
            if not prefix or any(ch.lower() not in _FINDSTR_FLAGS for ch in prefix[:-1]) or not prefix[-1].isalpha():
                raise _UnrecognizedOption(a)
            letter = prefix[-1].lower()
            value = a[colon + 1 :]
            if letter == "c":
                had_pattern_option = True
            elif letter == "a":
                pass
            elif letter == "g":
                had_pattern_option = True
                checked.append(value)
            elif letter == "d":
                checked.extend(v for v in value.split(";") if v)
            else:  # /F:file, and anything unknown, is a path
                checked.append(value if letter == "f" else a)
            continue
        if len(a) > 1 and all(ch.lower() in _FINDSTR_FLAGS for ch in a[1:]):
            continue
        raise _UnrecognizedOption(a)
    if not had_pattern_option and positionals:
        positionals = positionals[1:]
    return checked + positionals


def _path_args(tokens: Sequence[str]) -> list[str]:
    """The arguments of an allowlisted command that must lie inside the roots."""
    exe = _resolved_executable(tokens[0])
    args = list(tokens[1:])
    if exe == "echo":
        return []
    if exe == "findstr":
        return _findstr_args(args)
    if exe == "grep":
        return _walk_args(args, short=_GREP_SHORT, long=_GREP_LONG, pattern_first=True,
                          pattern_short="ef", pattern_long=("--regexp", "--file"))
    if exe in _PYTHON_EXECUTABLES:
        return _walk_args(args[2:])  # after `-m pytest`
    if exe == "git":
        _globals, sub, rest = _git_split(args)
        if sub == "commit":
            return _walk_args(rest, short=_COMMIT_SHORT, long=_COMMIT_LONG)
        if sub == "merge":
            return _walk_args(rest, short=_MESSAGE_SHORT, long=_MESSAGE_LONG)
        if sub == "grep":
            return _walk_args(rest, short=_GIT_GREP_SHORT, long=_GIT_GREP_LONG, pattern_first=True,
                              pattern_short="ef")
        if sub == "log":
            return _walk_args(rest, long=_LOG_LONG)
        return _walk_args(rest)
    return _walk_args(args)


def _native(path: str) -> str:
    """Git Bash's `/c/…` as `C:/…` (Windows only)."""
    if os.name == "nt" and path.startswith("/"):
        m = _GIT_BASH_DRIVE_RE.match(path)
        if m:
            return f"{m.group(1)}:" + (path[2:] or "/")
    return path


def _real(path: str) -> str:
    """`os.path.realpath`, so a symlink or junction is followed, then case-folded."""
    r = os.path.realpath(path)
    if r.startswith("\\\\?\\UNC\\"):
        r = "\\\\" + r[8:]
    elif r.startswith("\\\\?\\"):
        r = r[4:]
    return os.path.normcase(r)


def _inside(real: str, roots: Sequence[str]) -> bool:
    if not os.path.isabs(real):
        return False
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root:
                return True
        except ValueError:  # another drive, or relative against absolute
            continue
    return False


class _GlobTooBroad(Exception):
    """A glob's check looked at more than _MAX_GLOB_ENTRIES directory entries."""


class _UnsupportedGlob(Exception):
    """A bracket glob uses a POSIX class, equivalence or collating form (`[:`, `[=`, `[.`)."""


class _GlobDotDot(Exception):
    """A path combines a glob segment with a later `..` segment."""


def _rewrite_glob_brackets(part: str) -> str:
    """Rewrite bash's leading `^` negation in `[...]` to fnmatch's `!`, and reject bracket
    expressions containing `[:`, `[=` or `[.` with `_UnsupportedGlob` (#058 P2 decision 2)."""
    out: list[str] = []
    i, n = 0, len(part)
    while i < n:
        c = part[i]
        if c == "[":
            start = i + 1
            negate = start < n and part[start] in "!^"
            first = start + 1 if negate else start
            j = part.find("]", first + 1)
            if j != -1:
                body = part[i + 1 : j]
                if "[:" in body or "[=" in body or "[." in body:
                    raise _UnsupportedGlob()
                if part[start] == "^":
                    out.append("[!")
                    out.append(part[start + 1 : j + 1])
                else:
                    out.append(part[i : j + 1])
                i = j + 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _check_glob_segments(arg: str) -> None:
    """Validate glob segments in `arg`: reject `..` after any glob segment (decision 3a) and
    unsupported POSIX bracket forms in any segment (decision 2)."""
    seen_glob = False
    for seg in re.split(r"[\\/]+", _native(arg)):
        if seg == ".." and seen_glob:
            raise _GlobDotDot()
        if any(c in seg for c in _GLOB_CHARS):
            seen_glob = True
            _rewrite_glob_brackets(seg)


def _glob_walk(folder: str, parts: Sequence[str], budget: list[int]) -> Iterable[str]:
    """The existing paths under `folder` that `parts` (one pattern per path segment) name,
    looking at no more than `budget[0]` directory entries in all (then _GlobTooBroad). A wildcard
    segment matches as `fnmatch` does (case-insensitively on Windows), dot files included; a
    matched directory is followed even when it is a symlink or junction, as bash does."""
    if not parts:
        yield folder
        return
    part, rest = parts[0], parts[1:]
    if part in ("", "."):
        yield from _glob_walk(folder, rest, budget)
        return
    if not any(c in part for c in _GLOB_CHARS):
        path = os.path.join(folder, part)
        if (os.path.isdir(path) if rest else os.path.lexists(path)):
            yield from _glob_walk(path, rest, budget)
        return
    pattern = _rewrite_glob_brackets(part)
    try:
        with os.scandir(folder) as entries:
            names = []
            for entry in entries:
                budget[0] -= 1
                if budget[0] < 0:
                    raise _GlobTooBroad()
                if fnmatch.fnmatch(entry.name, pattern):
                    names.append(entry.name)
    except OSError:
        return
    for name in names:
        path = os.path.join(folder, name)
        if rest and not os.path.isdir(path):
            continue
        yield from _glob_walk(path, rest, budget)


def _real_candidates(arg: str, cwd: str) -> Iterable[str]:
    """The real path(s) `arg` resolves to from `cwd`: its literal prefix, the whole literal path
    (decision 3b), and every existing `_glob_walk` match when `arg` holds a glob character.
    Raises _GlobTooBroad, _UnsupportedGlob or _GlobDotDot."""
    cut = min((arg.index(c) for c in _GLOB_CHARS if c in arg), default=None)
    if cut is not None:
        _check_glob_segments(arg)
    prefix = arg if cut is None else arg[:cut]
    target = os.path.join(cwd, _native(prefix)) if prefix else cwd
    yield _real(target)
    if cut is not None:
        native = _native(arg)
        literal = os.path.join(cwd, native) if native else cwd
        yield _real(literal)
        cut_n = min((native.index(c) for c in _GLOB_CHARS if c in native), default=len(native))
        sep = max(native.rfind("/", 0, cut_n), native.rfind("\\", 0, cut_n))
        folder = os.path.join(cwd, native[: sep + 1]) if sep >= 0 else cwd
        parts = re.split(r"[\\/]+", native[sep + 1 :])
        budget = [_MAX_GLOB_ENTRIES]
        for match in _glob_walk(folder, parts, budget):
            yield _real(match)


def _confined(arg: str, cwd: str, roots: Sequence[str]) -> bool:
    """Whether `arg`, resolved against `cwd`, lies inside a root. For a glob, its literal prefix
    and the whole literal path (normalized) must, and so must every existing match (a match can be
    a symlink that points out). Raises _GlobTooBroad, _UnsupportedGlob or _GlobDotDot."""
    return all(_inside(r, roots) for r in _real_candidates(arg, cwd))


def _app_data_dirs() -> tuple[list[str], list[str]]:
    """`(profile_reals, app_data_reals)` read at call time from config / `LOCALAPPDATA` (#058 P2
    decision 8). Uses `sys.modules.get("src.config")` when loaded so `command_hook.py` never
    imports `src.config` in a standalone hook process."""
    app_data = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor")
    profiles = [os.path.join(app_data, "engines")]
    app_roots = [app_data]
    cfg = sys.modules.get("src.config")
    if cfg is not None:
        try:
            cfg_app = cfg._app_data_dir()
            if cfg_app:
                app_roots.append(cfg_app)
                profiles.append(os.path.join(cfg_app, "engines"))
        except Exception:  # noqa: BLE001
            pass
        eng_cfg = getattr(cfg, "ENGINE_CONFIG", None)
        prof_dir = getattr(eng_cfg, "profiles_dir", None)
        if prof_dir:
            profiles.append(prof_dir)
    profile_reals = list(dict.fromkeys(_real(_native(os.fspath(p))) for p in profiles if p))
    app_data_reals = list(dict.fromkeys(_real(_native(os.fspath(p))) for p in app_roots if p))
    return profile_reals, app_data_reals


def _check_app_data_reals(
    reals: Sequence[str],
    all_roots: Sequence[str],
    profile_reals: Sequence[str],
    app_data_reals: Sequence[str],
) -> _Judgement | None:
    """Decision 8 (#058 P2): any real path inside `ENGINE_CONFIG.profiles_dir` is `forbidden`
    always, whatever the roots; any real path inside the app data root (`_app_data_dir()`) and
    not inside one of this command's roots or read roots is `approval`."""
    for r in reals:
        if _inside(r, profile_reals):
            return _Judgement("forbidden", "forbidden", "a path under the app's engine profiles")
        for app_root in app_data_reals:
            s_file = _real(os.path.join(app_root, "settings.json"))
            s_tmp = _real(os.path.join(app_root, "settings.json.tmp"))
            if r == s_file or r == s_tmp:
                return _Judgement("forbidden", "forbidden", "Shadow Cursor's settings file")
        if _touches_protected_path(r):
            return _Judgement("forbidden", "forbidden", _protected_path_detail(r))
    for r in reals:
        if _inside(r, app_data_reals) and not _inside(r, all_roots):
            return _Judgement("approval", "approval", "a path in Shadow Cursor's own data")
    return None


def path_inside(path: str, roots: Sequence[str], *, on_error: bool = True) -> bool:
    """Whether `path` (absolute; Git Bash's `/c/…` accepted) resolves inside one of `roots`,
    following symlinks and junctions and comparing case-insensitively, as `check_command` does.
    `run_command` uses it to skip PATH entries inside a worker's folder, so an error answers
    `on_error` (default True: treated as inside, and skipped)."""
    try:
        real = _real(_native(os.fspath(path)))
        root_reals = [_real(_native(os.fspath(r))) for r in roots if r and os.fspath(r).strip()]
        return _inside(real, root_reals)
    except (OSError, ValueError, TypeError):
        return on_error


def _pieces(arg: str) -> list[str]:
    """`arg`, and what follows each `=` (a `key=value` word's value can be a path) and each `:`
    other than a drive letter's (Git Bash converts `a:/b` path lists for native programs)."""
    pieces = [arg]
    for idx, ch in enumerate(arg):
        if ch == "=" or (ch == ":" and idx != 1):
            pieces.append(arg[idx + 1 :])
    return pieces


@dataclass(frozen=True)
class CommandVerdict:
    """The policy's answer for one command. `argv` is the tokens the verdict was decided on,
    quotes removed and backslashes kept; it is empty unless `allowed`."""

    allowed: bool
    klass: Classification
    reason: str
    argv: tuple[str, ...] = ()


def deny_reason(why: str) -> str:
    """A denial the model can act on: why, what is allowed, and not to work around it."""
    return f"{why} {ALLOWED_SUMMARY} {REASON_TAIL}"


def _short(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _judgement_reason(j: _Judgement) -> str:
    if j.cause == "forbidden":
        return f"This command is forbidden ({j.detail}) and can never run here."
    if j.cause == "unlisted":
        return f"`{_short(j.detail)}` is not on the allowlist of commands you may run."
    if j.cause == "env":
        return f"Setting an environment variable before a command ({_short(j.detail)}=…) is not allowed."
    if j.cause == "empty":
        return "The command is empty."
    if j.cause == "hooks":
        return (
            f"This command ({_short(j.detail)}) skips the repository's git hooks, so it is denied; run it "
            "without --no-verify (or -n)."
        )
    return (
        f"This command ({_short(j.detail)}) needs the user's approval, and there is no approval path "
        "yet, so it is denied."
    )


def _is_read_class(tokens: Sequence[str]) -> bool:
    """#038 O6 decision 3: an allowlisted command that only reads, so its cwd and paths may also
    lie in the read roots: the read-only programs, `cd <folder>`, and git's reading subcommands
    (and `branch` listing). A git reading command with `--output` (or an abbreviation of it)
    writes a file, so it is not read class (fail closed)."""
    if not tokens:
        return False
    exe = _resolved_executable(tokens[0])
    if exe in _READ_ONLY_EXECUTABLES or exe == "cd":
        return True
    if exe != "git":
        return False
    _globals, sub, rest = _git_split(tokens[1:])
    if any(a.startswith("--") and _is_long_opt(a, "--output") for a in rest):
        return False
    if sub in _GIT_READ_SUBCOMMANDS:
        return True
    return sub == "branch" and all(a in _GIT_BRANCH_LISTING_FLAGS for a in rest)


def check_command(
    command: str, *, roots: Sequence[str], cwd: str, read_roots: Sequence[str] = (),
) -> CommandVerdict:
    """Allow `command` only when it is one segment (no operators, no expansion), classifies
    "auto", names its program without a path, and every path argument resolves inside `roots`
    (from `cwd`, which must itself lie inside a root). Everything else is denied with a reason
    the model can act on. Never raises: an internal error is a denial.

    #038 O6 decision 3: `read_roots` (the orchestrator's; workers pass none) are folders a
    read-class command (`_is_read_class`) may also have its cwd and paths in. Every other command
    still needs its cwd and every path in `roots`."""
    try:
        return _check_command(command, roots, cwd, read_roots)
    except Exception:  # noqa: BLE001 -- the policy fails closed
        return CommandVerdict(
            False, "approval", deny_reason("The command policy could not check this command, so it is denied.")
        )


def _root_list(roots) -> list[str] | None:
    """The roots as native absolute paths (blank entries dropped); None when they are a bare
    string (whose characters would be iterated) or any is relative (it would depend on the
    checking process's own directory)."""
    if isinstance(roots, (str, bytes)):
        return None
    paths = [_native(os.fspath(r)) for r in roots if r and os.fspath(r).strip()]
    if not all(os.path.isabs(r) for r in paths):
        return None
    return paths


def _check_command(command: str, roots: Sequence[str], cwd: str, read_roots: Sequence[str] = ()) -> CommandVerdict:
    if not isinstance(command, str):
        return CommandVerdict(False, "approval", deny_reason("The command is not a string."))
    klass, forbidden_detail, sc = _assess(command)

    def deny(why: str, deny_klass: Classification | None = None) -> CommandVerdict:
        return CommandVerdict(False, deny_klass or klass, deny_reason(why))

    root_paths = _root_list(roots)
    if not root_paths:
        return deny("No folder is set for you, so no command can run.")
    read_paths = _root_list(read_roots)
    if read_paths is None:
        return deny("The folders you may read are not set correctly, so no command can run.")
    root_reals = [_real(r) for r in root_paths]
    read_reals = [_real(r) for r in read_paths]
    all_roots = root_reals + read_reals
    profile_reals, app_data_reals = _app_data_dirs()
    cwd_real = _real(_native(os.fspath(cwd))) if cwd and os.fspath(cwd).strip() else ""
    if cwd_real:
        j_cwd = _check_app_data_reals([cwd_real], all_roots, profile_reals, app_data_reals)
        if j_cwd is not None and j_cwd.klass == "forbidden":
            return deny(_judgement_reason(j_cwd), j_cwd.klass)
        if sc is not None:
            for seg in sc.segments:
                for tok_obj in seg:
                    for tok in (tok_obj.text, tok_obj.shell):
                        for piece in _pieces(tok):
                            if _looks_like_path(piece):
                                try:
                                    cands = list(_real_candidates(piece, cwd_real))
                                except (_GlobTooBroad, _UnsupportedGlob, _GlobDotDot):
                                    cands = [_real(os.path.join(cwd_real, _native(piece)))]
                                j_tok = _check_app_data_reals(cands, all_roots, profile_reals, app_data_reals)
                                if j_tok is not None and j_tok.klass == "forbidden":
                                    return deny(_judgement_reason(j_tok), j_tok.klass)
        if j_cwd is not None:
            return deny(_judgement_reason(j_cwd), j_cwd.klass)
    if not cwd_real or not _inside(cwd_real, all_roots):
        if read_reals:
            return deny("The working directory is outside your folders; cd into your workspace, a chore "
                        "worktree, the repository or your run's folders.")
        return deny("The working directory is outside your folder; run commands from inside your worktree.")
    if sc is None:
        return deny("The command is empty.")
    if klass == "forbidden":
        return deny(f"This command is forbidden ({forbidden_detail}) and can never run here.")
    if sc.problem:
        return deny(f"The command can't be parsed ({sc.problem}).")
    if sc.expansions:
        return deny(
            f"The command uses shell expansion ({', '.join(sc.expansions)}), whose arguments can't be "
            "checked; use single quotes for literal text and spell paths out."
        )
    if sc.operators or len(sc.segments) != 1:
        ops = " ".join(dict.fromkeys(op.replace("\n", "newline") for op in sc.operators))
        return deny(
            f"The command is chained or redirected ({ops or 'several commands'}); run one command at a "
            "time, with no &&, ||, ;, |, &, <, >, parentheses or newline outside quotes."
        )

    tokens = sc.segments[0]
    literal = [t.text for t in tokens]
    views = [literal]
    shell = [t.shell for t in tokens]
    if shell != literal:
        views.append(shell)
    # #038 O6 decision 3: the read roots count only for a read-class command, in both readings.
    read_class = bool(read_reals) and all(_is_read_class(v) for v in views)
    confine = all_roots if read_class else root_reals
    outside = (
        "is outside the folders this command may use; commands that change files stay in your workspace "
        "and chore worktrees" if read_reals
        else "is outside your folder; paths must stay inside your worktree"
    )
    for view in views:
        for tok in view[1:]:
            for piece in _pieces(tok):
                if _looks_like_path(piece):
                    try:
                        cands = list(_real_candidates(piece, cwd_real))
                    except (_GlobTooBroad, _UnsupportedGlob, _GlobDotDot):
                        cands = [_real(os.path.join(cwd_real, _native(piece)))]
                    j_tok = _check_app_data_reals(cands, all_roots, profile_reals, app_data_reals)
                    if j_tok is not None and j_tok.klass == "forbidden":
                        return deny(_judgement_reason(j_tok), j_tok.klass)
        j = _judge_segment(view)
        if j.klass != "auto":
            return deny(_judgement_reason(j))
        if "/" in view[0] or "\\" in view[0]:
            return deny(
                f"`{_short(view[0])}` names a program by its path; run allowed programs by their bare "
                "name, which is looked up on PATH."
            )
        if not read_class and not _inside(cwd_real, root_reals):  # only with read roots
            return deny("This command can change files, and the working directory is in a folder you may "
                        "only read; cd into your workspace or a chore worktree first.")
        try:
            path_args = _path_args(view)
        except _AmbiguousOption as e:
            return deny(
                f"`{_short(e.option)}` is ambiguous; spell the option out in full.",
                "approval",
            )
        except _UnrecognizedOption as e:
            return deny(
                f"`{_short(e.option)}` isn't a recognized option; spell the option out in full.",
                "approval",
            )
        for arg in path_args:
            for piece in _pieces(arg):
                try:
                    cands = list(_real_candidates(piece, cwd_real))
                except _GlobTooBroad:
                    return deny(
                        f"`{_short(arg)}` matches too many files to check (more than "
                        f"{_MAX_GLOB_ENTRIES:,} entries looked at); name the files or use a narrower pattern."
                    )
                except _UnsupportedGlob:
                    return deny(
                        f"`{_short(arg)}`: this glob form isn't supported; name the files.",
                        "approval",
                    )
                except _GlobDotDot:
                    return deny(
                        f"`{_short(arg)}`: don't combine a pattern with `..`.",
                        "approval",
                    )
                j_arg = _check_app_data_reals(cands, all_roots, profile_reals, app_data_reals)
                if j_arg is not None:
                    return deny(_judgement_reason(j_arg), j_arg.klass)
                if not all(_inside(r, confine) for r in cands):
                    return deny(f"`{_short(arg)}` {outside}.")
    if klass != "auto":  # defensive: the views passed, so the class must agree
        return deny("The command policy could not check this command, so it is denied.")
    return CommandVerdict(True, "auto", "allowed by the command policy", tuple(literal))


def _glob_prefix(pattern: str) -> str:
    return pattern.split("*", 1)[0]


def _globs_may_overlap(a: str, b: str) -> bool:
    a_norm, b_norm = a.replace("\\", "/"), b.replace("\\", "/")
    if a_norm == b_norm:
        return True
    if fnmatch.fnmatch(a_norm, b_norm) or fnmatch.fnmatch(b_norm, a_norm):
        return True
    prefix_a, prefix_b = _glob_prefix(a_norm), _glob_prefix(b_norm)
    return prefix_a.startswith(prefix_b) or prefix_b.startswith(prefix_a)


def _touches_overlap(globs_a: Iterable[str], globs_b: Iterable[str]) -> str | None:
    for ga in globs_a:
        for gb in globs_b:
            if _globs_may_overlap(ga, gb):
                return ga if ga == gb else f"{ga} / {gb}"
    return None


def may_fan_out(tasks: Sequence[TaskRecord]) -> tuple[bool, str]:
    """The Augment 5-question test (architecture/codebuff-orchestration): refuse fan-out when
    any candidate pair has a dependency edge between them or declares overlapping `touches`.

    Note on the dependency-edge check: when `tasks` is exactly `ledger.ready_tasks()`'s output,
    this arm can never fire — readiness already requires every dependency to be closed DONE, and
    a DONE task is never itself a ready candidate, so no two ready tasks can have a live edge
    between them. It is kept as a defensive check for any other caller that assembles a candidate
    set from something broader than the ready set. Fed from `ready_tasks()`, the touches-overlap
    arm below is the one that actually explains a declined fan-out (plan [D3]).
    """
    if len(tasks) <= 1:
        return True, ""

    ids = {t.id for t in tasks}
    for t in tasks:
        for dep in t.depends_on:
            if dep in ids:
                return False, f"declined fan-out: {t.id} depends on {dep}"

    for i, a in enumerate(tasks):
        for b in tasks[i + 1 :]:
            overlap = _touches_overlap(a.touches, b.touches)
            if overlap:
                return False, f"declined fan-out: {a.id} and {b.id} both touch {overlap}"

    return True, ""


def max_parallel(tier: int, max_workers: int = 3) -> int:
    """Tier 1 -> 1. Tier 2 -> 1 author + 1 ephemeral reviewer, capped by max_workers ([#050] item
    2: a run configured for one worker cannot be handed two slots regardless of tier). Tier 3 ->
    up to max_workers."""
    if tier <= 1:
        return 1
    if tier == 2:
        return max(1, min(2, max_workers))
    return max(1, max_workers)


# ---------------------------------------------------------------------------
# The close's scope and protected-path checks (#038 O3 C2, plan §3 Q4 and Q10)
# ---------------------------------------------------------------------------


def _normalize_rel_path(path: str) -> str:
    """A repo-relative path or glob as compared by the close: POSIX separators, no leading `./`
    or `/`, no trailing `/`, no doubled `/`, lower-cased (the repo lives on Windows, whose
    filesystem is case-insensitive)."""
    p = path.replace("\\", "/")
    p = re.sub(r"/+", "/", p)
    while p.startswith("./"):
        p = p[2:]
    return p.strip("/").lower()


def _translate_segment(segment: str) -> str:
    """One path segment of a glob as a regex: `*` and `?` never cross `/`; `[...]` is a character
    class (`[!...]` negated) that never matches `/`; everything else is literal."""
    out: list[str] = []
    i, n = 0, len(segment)
    while i < n:
        c = segment[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            start = i + 1
            negate = start < n and segment[start] in "!^"
            if negate:
                start += 1
            # A `]` right after `[` (or `[!`) is a literal member, as in fnmatch.
            j = segment.find("]", start + 1)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = "".join(ch if ch == "-" else re.escape(ch) for ch in segment[start:j])
                out.append(f"(?!/)[{'^' if negate else ''}{body}]")
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def _glob_regex(glob: str) -> re.Pattern | None:
    """The close's glob dialect (plan Q4) as a compiled regex, matched with `fullmatch` against a
    `_normalize_rel_path()` path. None for an empty glob, which covers nothing.
      - `**` as a whole segment spans directories, including none (`a/**/b` matches `a/b`);
      - `*` and `?` stay inside one segment;
      - a glob with no wildcard covers itself and everything under it (`src` covers `src/x.py`);
      - a trailing `/**` also matches the bare directory path itself (N4, #038 O3 fix step F):
        `.claude/**` matches `.claude`, so a symlink or a gitlink committed there is caught.
    """
    g = _normalize_rel_path(glob)
    if not g:
        return None
    if not any(c in g for c in "*?["):
        return re.compile(re.escape(g) + r"(?:/.*)?", re.S)
    parts = g.split("/")
    trailing_any = len(parts) > 1 and parts[-1] == "**"
    if trailing_any:
        parts = parts[:-1]  # `dir/**` is `dir` itself or anything under it
    pieces: list[str] = []
    for idx, part in enumerate(parts):
        last = idx == len(parts) - 1
        if part == "**":
            pieces.append(".*" if last else "(?:.*/)?")
        else:
            pieces.append(_translate_segment(part) + ("" if last else "/"))
    if trailing_any:
        pieces.append(r"(?:/.*)?")
    return re.compile("".join(pieces), re.S)


def touches_cover(path: str, touches: Iterable[str]) -> bool:
    """Whether a changed file lies inside a task set's declared `touches` (plan Q4). Case-
    insensitive POSIX comparison; an empty `touches` covers nothing."""
    target = _normalize_rel_path(path)
    for glob in touches:
        rx = _glob_regex(glob)
        if rx is not None and rx.fullmatch(target):
            return True
    return False


def out_of_scope_files(files: Iterable[str], touches: Iterable[str]) -> list[str]:
    """The changed files no glob in `touches` covers, in the order given."""
    globs = list(touches)
    return [f for f in files if not touches_cover(f, globs)]


# Plan Q10: a close whose diff touches any of these always waits for the user, whatever the
# orchestrator decides. Agent configuration and instructions, git hooks and CI, and the verify
# configuration. The agent instruction files (CLAUDE.md, AGENTS.md, GEMINI.md) and conftest.py
# count at any depth: agent runtimes read nested instruction files, and pytest collects nested
# conftests (orchestrator, O3 C3). The other names without `**` are root-level only.
# pytest's own config files (pytest.toml, .pytest.toml, pytest.ini, .pytest.ini) are read before
# pyproject.toml/setup.cfg/tox.ini and take precedence over them, so they are protected whole
# (S3, #038 O3 fix step F; plan Q10 updated to match).
# pyproject.toml, setup.cfg and tox.ini are root-level too, and protected only when their pytest
# section changes (PYTEST_SECTION_FILES, below).
PROTECTED_CLOSE_PATHS: tuple[str, ...] = (
    ".claude/**",
    "**/CLAUDE.md",
    "**/AGENTS.md",
    "**/GEMINI.md",
    ".mcp.json",
    ".shadowcursorignore",
    "**/.shadowcursorignore",
    ".github/**",
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "**/conftest.py",
)

# Root-level config files that are protected only when the pytest section they carry differs
# between the two commits the close compares.
PYTEST_SECTION_FILES: tuple[str, ...] = ("pyproject.toml", "setup.cfg", "tox.ini")

_INI_PYTEST_SECTIONS = frozenset({"tool:pytest", "pytest"})


class _Unreadable(Exception):
    """A blob the protected check needed could not be read: counted as protected."""


def _blob_at(repo, sha: str, path: str) -> str | None:
    """`path`'s content at `sha`, or None when the file does not exist there. Raises
    `_Unreadable` when git itself fails, so a failed read never looks like an absent file."""
    from src.orchestration.worktree import _run_git  # lazy: worktree imports this module

    listing = _run_git(["ls-tree", "-z", sha, "--", path], cwd=repo)
    if listing.returncode != 0:
        raise _Unreadable(listing.stderr)
    if not listing.stdout.strip("\0").strip():
        return None
    blob = _run_git(["cat-file", "blob", f"{sha}:{path}"], cwd=repo)
    if blob.returncode != 0:
        raise _Unreadable(blob.stderr)
    return blob.stdout


def _pytest_sections(name: str, text: str | None) -> dict:
    """The pytest configuration a file carries: `[tool.pytest*]` tables of a pyproject.toml, or
    the `[tool:pytest]`/`[pytest]` sections of an ini-style file. An absent file carries none.
    Parse errors propagate (the caller counts them as protected)."""
    if text is None:
        return {}
    import configparser  # lazy: keeps the command hook's start fast
    import tomllib

    if name == "pyproject.toml":
        data = tomllib.loads(text)
        tool = data.get("tool", {})
        if not isinstance(tool, dict):
            raise ValueError("[tool] is not a table")
        return {k: v for k, v in tool.items() if k.lower().startswith("pytest")}
    parser = configparser.RawConfigParser(strict=True)
    parser.read_string(text)
    return {
        s: dict(parser.items(s, raw=True))
        for s in parser.sections()
        if s.strip().lower() in _INI_PYTEST_SECTIONS
    }


def protected_close_files(repo, base_sha: str, tip_sha: str, files: Iterable[str]) -> list[str]:
    """The files of a close's diff that make it wait for the user (plan Q10): any file matching
    `PROTECTED_CLOSE_PATHS`, plus a root-level pyproject.toml/setup.cfg/tox.ini whose pytest
    section differs between `base_sha` and `tip_sha`. Fails closed: a file that cannot be read or
    parsed at either commit is protected."""
    protected: list[str] = []
    patterns = [rx for rx in (_glob_regex(g) for g in PROTECTED_CLOSE_PATHS) if rx is not None]
    for f in files:
        norm = _normalize_rel_path(f)
        if any(rx.fullmatch(norm) for rx in patterns):
            protected.append(f)
            continue
        if norm in PYTEST_SECTION_FILES:
            try:
                before = _pytest_sections(norm, _blob_at(repo, base_sha, f))
                after = _pytest_sections(norm, _blob_at(repo, tip_sha, f))
            except Exception:  # noqa: BLE001 -- any read or parse failure fails closed
                protected.append(f)
                continue
            if before != after:
                protected.append(f)
    return protected
