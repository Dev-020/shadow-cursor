"""The middle-man's file tools: `list_files` and `search_files` (#063 MM5a step 1; brief decisions
9 to 13, plan decision 25).

On AGY the model never calls the engine's own listing and search tools (MM1 live check, finding
F2), so the app provides them. They are pure functions over a `ReadAccess` (`src/middleman/access.py`),
Qt-free and standard library only. Their one rule: **they never show more than the read rules allow.**
What the rules deny is never listed, entered, searched or named, and a result that left something out
says only `"hidden": true`, with no name and no count.

**A path is served only when all of these hold,** and a failure of any refuses the call (`Refused`,
one reason line):

- It is an absolute path with a plain drive letter: no relative path, no device path (`\\\\?\\`,
  `\\\\.\\`), no network (UNC) path, and nothing after the drive that Windows reads as something else
  (a `:` for an alternate data stream, a wildcard, a control character).
- No part of the path as written below the drive is a link (a symlink or a junction), so a path
  *through* a link is refused even where it lands inside a root.
- Its real path (`os.path.realpath`, then normalised: links, 8.3 short names, case, a trailing dot
  or space and `..` resolved) is a root or lies inside one. **The real path is what is then used,**
  for the rules and for the walk, so every spelling of a path reaches the same decision.
- Neither it nor any folder above it, up to the root, is in `ReadAccess.denied` or matches one of the
  root's patterns (`ReadAccess.patterns_for`). The patterns are matched **at the time of the call**
  (the start-time walk found only what existed then), so a file created later that matches one is
  covered. A path inside two roots is refused when either root's rules refuse it, as the denied
  list is the union.

The reason for a path that can't be served is one line (`REASON_NOT_ALLOWED`) that doesn't say whether
the path exists, and is the same for a path that is missing, outside every root, through a link, a
reserved device name (`NUL`, `CON`...) or excluded by a rule. Only the form of the path (not absolute) and
an allowed, existing file given as a folder get a line of their own: neither says anything about a denied path.

**While walking,** an entry that is a link, is denied or matches a pattern is left out and never
entered. Links are never followed: a link is a second spelling of what it points at.

**Limits** (constants here, not settings: the settings file is #067): a listing is at most
`LIST_MAX_ENTRIES` entries and `LIST_MAX_DEPTH` levels; a search returns at most
`SEARCH_MAX_RESULTS` lines, skips a file over `MAX_FILE_BYTES` or with a NUL byte in its first
`BINARY_SNIFF_BYTES`, cuts a line to `LINE_MAX_CHARS` and the result to `RESULT_MAX_CHARS`; both
walks stop at `MAX_ENTRIES_WALKED` entries or `TIME_BUDGET_SEC` seconds and return what they have
with `"truncated": true`. The clock is injectable for tests.

Known limit: a process with write access to a root can swap a folder for a link between the check
and the read; the engines' own tools share that window. A file is opened only after an `lstat` shows a
regular file and is dropped if the handle isn't the same file.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import islice

from .access import (
    ReadAccess,
    _DEVICE_NAMES,
    _drive_problem,
    _fold,
    _is_absolute,
    _is_link,
    _PatternError,
    _reserved_name,
    _unaddressable,
    _within,
    compile_pattern,
)
from .tools import InvalidArguments, MAX_FILE_BYTES

LIST_MAX_DEPTH = 5
LIST_MAX_ENTRIES = 500
SEARCH_MAX_RESULTS = 200
SEARCH_DEFAULT_RESULTS = 50
SEARCH_TEXT_MAX_CHARS = 200
NAME_PATTERN_MAX_CHARS = 200
BINARY_SNIFF_BYTES = 8_192
LINE_MAX_CHARS = 300
RESULT_MAX_CHARS = 30_000
MAX_ENTRIES_WALKED = 20_000
TIME_BUDGET_SEC = 20.0

# What the envelope around the entries or matches may take of RESULT_MAX_CHARS.
_ENVELOPE_RESERVE = 1_000

REASON_NOT_ABSOLUTE = ("Use an absolute path that starts with a drive letter, such as C:\\work\\repo "
                       "(no relative, device or network path).")
# ONE line for a path that is missing, outside every root, through a link, a device name or excluded by a
# rule: whichever it is, the reason tells nothing about whether a denied path exists (a spelling Windows
# maps to a denied name, such as `.env \\x`, would otherwise answer differently when it is there).
REASON_NOT_ALLOWED = ("Nothing readable at that path: it doesn't exist, is outside the folders you may "
                      "read, or the read rules exclude it.")
REASON_NOT_FOUND = REASON_NOT_ALLOWED  # the same line, under the name an earlier version used
REASON_NOT_A_FOLDER = "That path is a file, not a folder."
REASON_NOT_A_FILE = "That path is a folder, not a file; use list_files to list a folder."
REASON_CANT_READ = "That folder can't be read."
REASON_NO_RULES = "The read rules can't be applied, so nothing is served."


class Refused(Exception):
    """A call the read rules (or the state of the path) refuse. `reason` is the one line the model
    sees; `path` is the path as asked for (for the denial the listener is shown). The reason never
    says whether a refused path exists."""

    def __init__(self, reason: str, path: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.path = path


# ---- the rules, applied to one path or one entry ------------------------------------------------


@dataclass(frozen=True)
class _RootRules:
    path: str
    fold: str
    patterns: tuple


def _is_junction(path: str) -> bool:
    probe = getattr(os.path, "isjunction", None)
    try:
        return bool(probe(path)) if probe is not None else False
    except OSError:
        return True  # can't tell: a link, which is never served


class _Rules:
    """The read rules of one `ReadAccess`, ready to check paths. Built once per call."""

    def __init__(self, access: ReadAccess):
        roots = []
        for root in access.roots:
            try:
                patterns = tuple(compile_pattern(text) for text in access.patterns_for(root))
            except _PatternError as exc:
                raise Refused(REASON_NO_RULES) from exc  # fail closed: a rule it can't read is no rule
            roots.append(_RootRules(path=os.path.normpath(root), fold=_fold(root), patterns=patterns))
        self.roots = tuple(roots)
        self.denied = frozenset(_fold(item.path) for item in access.denied)

    def containing(self, key: str) -> list[_RootRules]:
        return [root for root in self.roots if _within(key, root.fold)]

    def path_excluded(self, real: str, final_is_dir: bool) -> bool:
        """The real path, or a folder above it up to a root, is denied or matches a pattern."""
        key = _fold(real)
        if key in self.denied:
            return True
        for root in self.containing(key):
            try:
                rel = os.path.relpath(real, root.path)
            except ValueError:  # a path that can't be compared (a device name): fail closed
                return True
            parts = [] if rel == os.curdir else rel.split(os.sep)
            for index, part in enumerate(parts):
                if _fold(os.path.join(root.path, *parts[: index + 1])) in self.denied:
                    return True
                is_dir = index < len(parts) - 1 or final_is_dir
                rel_path = "/".join(parts[: index + 1])
                if any(p.matches(part, rel_path, is_dir=is_dir, is_link=False) for p in root.patterns):
                    return True
        return False

    def entry_excluded(self, path: str, name: str, is_dir: bool, is_link: bool) -> bool:
        """A walked entry (its folder already passed): a link, denied, or matching a pattern of any
        root it lies in."""
        if is_link:
            return True
        key = _fold(path)
        if key in self.denied:
            return True
        for root in self.containing(key):
            try:
                rel_path = os.path.relpath(path, root.path).replace(os.sep, "/")
            except ValueError:  # a path that can't be compared: fail closed
                return True
            if any(p.matches(name, rel_path, is_dir=is_dir, is_link=False) for p in root.patterns):
                return True
        return False


_AFTER_DRIVE_NEVER = re.compile(r'[<>:"|*?\x00-\x1f]')


def _through_link(given: str) -> bool:
    """Some part of `given` below the drive is a symlink or a junction (the first part that doesn't
    exist ends the search: nothing after it can be a link)."""
    drive, rest = os.path.splitdrive(given)
    current = drive + os.sep
    for part in (p for p in re.split(r"[\\/]+", rest) if p):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or _is_junction(current):
            return True
    return False


def _resolve(rules: _Rules, raw, *, want_folder: bool = True) -> tuple[str, bool]:
    """The real path to serve for `raw` and whether it is a folder, or `Refused`. See the module
    docstring for the checks, in this order: the form of the path, links in it, its real path
    against the roots, then the rules; only after all of those does it say what is at the path."""
    if not isinstance(raw, str) or not raw.strip():
        raise Refused(REASON_NOT_ABSOLUTE, raw if isinstance(raw, str) else None)
    shown = raw
    if _drive_problem(raw) or not _is_absolute(raw):
        raise Refused(REASON_NOT_ABSOLUTE, shown)
    after_drive = os.path.splitdrive(raw)[1]
    if _AFTER_DRIVE_NEVER.search(after_drive) or any(
            _unaddressable(part) for part in re.split(r"[\\/]+", after_drive) if part):
        raise Refused(REASON_NOT_ALLOWED, shown)
    given = os.path.normpath(raw)
    if _through_link(given):
        raise Refused(REASON_NOT_ALLOWED, shown)
    try:
        real = os.path.normpath(os.path.realpath(given))
    except (OSError, ValueError) as exc:
        raise Refused(REASON_NOT_ALLOWED, shown) from exc
    if _drive_problem(real) or not rules.containing(_fold(real)):
        raise Refused(REASON_NOT_ALLOWED, shown)
    is_dir = os.path.isdir(real)
    # A path that isn't there is judged as if it were a folder, which the folder-only patterns
    # (`build/`) also match: otherwise "nothing there" for `build` and a refusal for an existing
    # `build` would tell whether a denied folder exists.
    if rules.path_excluded(real, is_dir or not os.path.lexists(real)):
        raise Refused(REASON_NOT_ALLOWED, shown)
    if not os.path.exists(real):
        raise Refused(REASON_NOT_FOUND, shown)
    if want_folder and not is_dir:
        raise Refused(REASON_NOT_A_FOLDER, shown)
    return real, is_dir


# ---- the walk -------------------------------------------------------------------------------------


@dataclass
class _WalkState:
    clock: Callable[[], float]
    started: float
    walked: int = 0
    hidden: bool = False
    truncated: bool = False
    unreadable_folders: int = 0

    def out_of_budget(self) -> bool:
        """The walk has looked at its cap of entries, or has used its time: it stops, and the result
        says `truncated`."""
        if self.walked >= MAX_ENTRIES_WALKED or self.clock() - self.started > TIME_BUDGET_SEC:
            self.truncated = True
            return True
        return False


@dataclass(frozen=True)
class _Found:
    path: str
    name: str
    is_dir: bool
    entry: os.DirEntry


def _scan(folder: str, state: _WalkState) -> list[os.DirEntry]:
    with os.scandir(folder) as scan:
        entries = list(islice(scan, MAX_ENTRIES_WALKED + 1))
    if len(entries) > MAX_ENTRIES_WALKED:
        state.truncated = True
        entries = entries[:MAX_ENTRIES_WALKED]
    return sorted(entries, key=lambda e: (e.name.lower(), e.name))


def _walk(rules: _Rules, top: str, max_depth: int, state: _WalkState) -> Iterator[_Found]:
    """The files and folders under `top` (a real path that passed the rules), in tree order (each
    folder, then what is in it, names sorted without regard to case). A link, a denied entry and an
    entry matching a pattern are left out (`state.hidden`) and not entered. Stops at the entry cap or
    the time budget (`state.truncated`)."""
    try:
        first = _scan(top, state)
    except OSError as exc:
        raise Refused(REASON_CANT_READ, top) from exc
    stack: list[tuple[Iterator[os.DirEntry], int, str]] = [(iter(first), 1, top)]
    while stack:
        entries, depth, folder = stack[-1]
        entry = next(entries, None)
        if entry is None:
            stack.pop()
            continue
        if state.out_of_budget():
            return
        state.walked += 1
        path = os.path.join(folder, entry.name)
        link = _is_link(entry)
        try:
            is_dir = False if link else entry.is_dir(follow_symlinks=False)
            is_file = False if link else entry.is_file(follow_symlinks=False)
        except OSError:
            is_dir = is_file = False
        if _unaddressable(entry.name) or rules.entry_excluded(path, entry.name, is_dir, link):
            state.hidden = True  # (a name ending in a dot or space opens its denied twin: never entered or opened)
            continue
        if not (is_dir or is_file):
            continue  # a device, a socket, a file that can't be looked at: nothing to show or read
        yield _Found(path=path, name=entry.name, is_dir=is_dir, entry=entry)
        if is_dir and depth < max_depth:
            try:
                children = _scan(path, state)
            except OSError:
                state.unreadable_folders += 1
                continue
            stack.append((iter(children), depth + 1, path))


def _clock_or_default(clock):
    return time.monotonic if clock is None else clock


def _cost(item: dict) -> int:
    """What one entry or match adds to the result, counted the way it is serialised (ASCII-escaped:
    the longest form)."""
    return len(json.dumps(item)) + 2


# ---- list_files -------------------------------------------------------------------------------------


def list_files(access: ReadAccess, folder, depth=1, *, clock: Callable[[], float] | None = None) -> dict:
    """`{"folder", "entries": [{"path", "type": "file" | "folder", "size"}], "truncated", "hidden"}`:
    the entries of `folder` down to `depth` levels (1 to `LIST_MAX_DEPTH`), absolute real paths, in
    tree order, at most `LIST_MAX_ENTRIES` (and `RESULT_MAX_CHARS` of result). A folder's `size` is
    None. Raises `Refused` for a path the rules refuse and `InvalidArguments` for a bad `depth`."""
    if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= LIST_MAX_DEPTH:
        raise InvalidArguments(f"depth must be a whole number from 1 to {LIST_MAX_DEPTH}", field="depth")
    rules = _Rules(access)
    real, _ = _resolve(rules, folder)
    clock = _clock_or_default(clock)
    state = _WalkState(clock=clock, started=clock())
    entries: list[dict] = []
    used = _ENVELOPE_RESERVE + len(json.dumps(real))
    for found in _walk(rules, real, depth, state):
        if len(entries) >= LIST_MAX_ENTRIES:
            state.truncated = True
            break
        item: dict = {"path": found.path, "type": "folder" if found.is_dir else "file", "size": None}
        if not found.is_dir:
            try:
                item["size"] = found.entry.stat(follow_symlinks=False).st_size
            except OSError:
                item["size"] = None
        used += _cost(item)
        if used > RESULT_MAX_CHARS:
            state.truncated = True
            break
        entries.append(item)
    return {"folder": real, "entries": entries, "truncated": state.truncated, "hidden": state.hidden}


# ---- search_files -----------------------------------------------------------------------------------


def _name_matches(pattern: str, name: str) -> bool:
    """Whether the whole file `name` matches `pattern`: `*` is any run of characters (none included), `?`
    is one character, anything else is itself; case-insensitive as Windows file names are. Linear in the
    sizes of the two (it remembers only the last `*`), and no regular expression is built from the
    model's pattern, so no pattern can make it backtrack."""
    pattern, name = pattern.casefold(), name.casefold()
    p = n = 0
    star = -1
    mark = 0
    while n < len(name):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, n
            p += 1
        elif p < len(pattern) and (pattern[p] == "?" or pattern[p] == name[n]):
            p += 1
            n += 1
        elif star != -1:
            p = star + 1
            mark += 1
            n = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def _open_checked_bytes(
    path: str,
    limit: int,
    *,
    reject_oversized: bool = False,
) -> tuple[bytes, int, bool] | tuple[None, int, str]:
    """Reads up to `limit` bytes from a regular non-link file; returns `(raw, total_bytes, truncated)`
    or `(None, 0, reason_key)` where `reason_key` is `'unreadable'`, `'binary'`, or `'too_large'`."""
    if _unaddressable(os.path.basename(path)):  # defence in depth: the walk never yields such a name
        return None, 0, "unreadable"
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode) or _is_junction(path):
            return None, 0, "unreadable"
        if reject_oversized and before.st_size > limit:
            return None, 0, "too_large"
        with open(path, "rb") as handle:
            after = os.fstat(handle.fileno())
            if (before.st_ino, before.st_dev) != (after.st_ino, after.st_dev):
                return None, 0, "unreadable"
            data = handle.read(max(limit + 1, BINARY_SNIFF_BYTES))
    except OSError:
        return None, 0, "unreadable"
    if b"\x00" in data[:BINARY_SNIFF_BYTES]:
        return None, 0, "binary"
    truncated = len(data) > limit or before.st_size > limit
    if reject_oversized and truncated:
        return None, 0, "too_large"
    total_bytes = max(before.st_size, len(data))
    return data[:limit], total_bytes, truncated


def _read_text(path: str, skipped: dict, max_bytes: int | None = None) -> str | None:
    """The file's text, or None with the reason counted in `skipped`. Opened only after `lstat` shows
    a regular file that is not a link; the handle must be that same file."""
    limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
    raw, _total, reason = _open_checked_bytes(path, limit, reject_oversized=True)
    if raw is None:
        skipped[reason] += 1  # reason holds the key ('unreadable', 'binary', 'too_large') when raw is None
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        skipped["binary"] += 1
        return None


def search_files(
    access: ReadAccess,
    folder,
    text,
    name=None,
    case_sensitive=False,
    max_results=SEARCH_DEFAULT_RESULTS,
    *,
    clock: Callable[[], float] | None = None,
) -> dict:
    """`{"matches": [{"path", "line", "text"}], "files_searched", "truncated", "hidden", "skipped":
    {"too_large", "binary", "unreadable"}}`: the lines under `folder` that hold `text`, a literal
    string (never a regular expression) of 1 to `SEARCH_TEXT_MAX_CHARS` characters. `name` limits it to
    file names matching a pattern with `*` and `?`; `case_sensitive` is off by default; at most
    `max_results` (to `SEARCH_MAX_RESULTS`) lines, each cut to `LINE_MAX_CHARS`, the whole result to
    `RESULT_MAX_CHARS`. A file that isn't text or can't be opened is counted in `skipped`, never named.
    Raises `Refused` for a path the rules refuse and `InvalidArguments` for a bad argument."""
    if not isinstance(text, str) or not 1 <= len(text) <= SEARCH_TEXT_MAX_CHARS:
        raise InvalidArguments(f"text must be 1 to {SEARCH_TEXT_MAX_CHARS} characters", field="text")
    if name is not None and (not isinstance(name, str) or not 1 <= len(name) <= NAME_PATTERN_MAX_CHARS
                             or "/" in name or "\\" in name):
        raise InvalidArguments("name must be a file-name pattern (* and ?), without a folder part", field="name")
    if not isinstance(case_sensitive, bool):
        raise InvalidArguments("case_sensitive must be true or false", field="case_sensitive")
    if isinstance(max_results, bool) or not isinstance(max_results, int) or not 1 <= max_results <= SEARCH_MAX_RESULTS:
        raise InvalidArguments(f"max_results must be a whole number from 1 to {SEARCH_MAX_RESULTS}", field="max_results")
    rules = _Rules(access)
    real, _ = _resolve(rules, folder)
    clock = _clock_or_default(clock)
    state = _WalkState(clock=clock, started=clock())
    needle = text if case_sensitive else text.casefold()
    skipped = {"too_large": 0, "binary": 0, "unreadable": 0}
    matches: list[dict] = []
    searched = 0
    used = _ENVELOPE_RESERVE
    done = False
    for found in _walk(rules, real, 10**6, state):
        if found.is_dir or (name and not _name_matches(name, found.name)):
            continue
        content = _read_text(found.path, skipped)
        if content is None:
            continue
        searched += 1
        for number, line in enumerate(content.split("\n"), start=1):
            line = line.rstrip("\r")
            if needle not in (line if case_sensitive else line.casefold()):
                continue
            item = {"path": found.path, "line": number, "text": line[:LINE_MAX_CHARS]}
            used += _cost(item)
            if len(matches) >= max_results or used > RESULT_MAX_CHARS:
                state.truncated = True
                done = True
                break
            matches.append(item)
        if done:
            break
    skipped["unreadable"] += state.unreadable_folders  # a folder that couldn't be read, counted, never named
    return {
        "matches": matches,
        "files_searched": searched,
        "truncated": state.truncated,
        "hidden": state.hidden,
        "skipped": skipped,
    }


# ---- read_file --------------------------------------------------------------------------------------


def read_file(access: ReadAccess, path, max_bytes: int | None = None) -> dict:
    """`{"path": real, "content": text}` (with `"truncated"`, `"total_bytes"`, and `"note"` when cut):
    the text of `path`, an absolute real path inside a folder you may read, at most `max_bytes`
    (up to `MAX_FILE_BYTES`, 1 MB). A file larger than `max_bytes` returns its first `max_bytes`
    (without splitting a UTF-8 character) and a note with its full size. Raises `Refused` for a
    path the read rules refuse, a link, a folder, or a binary file. Raises `InvalidArguments` for a
    bad argument."""
    limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_FILE_BYTES:
        raise InvalidArguments(f"max_bytes must be a whole number from 1 to {MAX_FILE_BYTES}", field="max_bytes")
    rules = _Rules(access)
    real, is_dir = _resolve(rules, path, want_folder=False)
    shown = path if isinstance(path, str) else None
    if is_dir:
        raise Refused(REASON_NOT_A_FILE, shown)
    raw, total_bytes, truncated = _open_checked_bytes(real, limit)
    if raw is None:
        raise Refused(REASON_NOT_ALLOWED, shown)
    kept = raw
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        if truncated and exc.reason == "unexpected end of data" and exc.end == len(raw):
            kept = raw[: exc.start]
            content = kept.decode("utf-8-sig")
        else:
            raise Refused(REASON_NOT_ALLOWED, shown) from None
    if truncated:
        return {
            "path": real,
            "content": content,
            "truncated": True,
            "total_bytes": total_bytes,
            "note": f"File truncated to {len(kept)} of {total_bytes} bytes.",
        }
    return {"path": real, "content": content}
