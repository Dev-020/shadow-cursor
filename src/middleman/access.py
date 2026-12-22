"""Which files the middle-man may read (#063 MM1 step 1).

The middle-man sees the user's screen and can open files, so this module decides what it may open.
The principle throughout is to fail closed: a rule the code can't enforce refuses the start with
an `AccessError` that says why, and is never skipped or narrowed silently. Qt-free, standard
library only.

What it produces, at every session start (`build_read_access`):

- **Roots,** the absolute folders it may read: `MiddlemanConfig.read_roots` when set, else the
  target repo (`OrchestrationConfig.target_repo`, else the repo of the working directory, as
  `RunHost._resolve_repo` finds it). With neither there are no roots and it reads no files.
  A root is refused when it is relative, has a drive part that isn't a plain letter (`X:`: a device
  path `\\\\?\\` or a network (UNC) path, written with any mix of `/` and `\\`), is a drive root or has
  fewer than two folders below the drive (so `C:\\Users` and `C:\\Projects` are refused and
  `C:\\Users\\dev` is not), is the user's home folder or contains it, is, contains or lies inside
  `%LOCALAPPDATA%\\ShadowCursor`, or doesn't exist or isn't a folder. Each check runs on the path
  as given and on its resolved form, so a link can't hide a refused folder. **What is used is the
  folder's real path** (`check_root` returns it: its true case, no trailing space or dot, links and
  8.3 short names resolved): for the ignore file, the walk, `ReadAccess.roots` and every denied path.
- **Denied paths,** concrete files and folders inside the roots that it must not read. They come
  from a built-in list (`BUILTIN_DENY_PATTERNS`) and from a `.shadowcursorignore` file in each
  root's top folder, expanded by walking the root. MM0 proved only exact paths in deny rules on
  both engines, which is why patterns become concrete paths.
- **Patterns,** the same lines kept beside the roots (`ReadAccess.patterns`: for each root, the
  built-in list and that root's `.shadowcursorignore` as they stood at the session's start), for the
  app's own file tools (`src/middleman/files.py`, #063 MM5a), which check a path against them at the
  time of each call, so a file created after the session started is covered too.

Limits to know about:

- **A file created after the session started is covered from the next session on.** The walk
  happens once, at the start.
- Matching is case-insensitive on every platform (NTFS is, and a deny list that a different
  spelling gets past is no list).
- The walk never follows a symlink or a junction, so a deny pattern doesn't reach through one.
  Instead **every link the walk meets is denied** (the link and, as a folder, everything under it),
  since a link is a second spelling of what it points at and nothing under it was checked. They
  count toward the match cap.
- A `.shadowcursorignore` anywhere below a root's top folder, and a file named
  `.shadowcursorignore.<anything>` in it, are rule files the app doesn't read: the start is
  refused, naming the file. (A nested root's own top-level file is that root's, and is fine.)
- A folder that matches is denied as a whole and not walked into, so the walk's caps are about the
  files that stay readable: past `MAX_WALK_ENTRIES` entries or `MAX_DENIED_MATCHES` matches under
  one root, the start is refused, and the fix is to name the big folders (`node_modules/`) in
  `.shadowcursorignore`.

`.shadowcursorignore` is a subset of `.gitignore`:

- blank lines and lines starting with `#` are skipped;
- a pattern with no `/` (a trailing one doesn't count) matches a file or folder of that name at any
  depth; a pattern with a `/` is anchored at the root (a leading `/` is allowed);
- a trailing `/` means folders only, and what is inside a matched folder is denied with it;
- `*` and `?` match within one path segment; `**` as a whole segment matches any number of
  folders (`**/x`, `a/**/b`), and `a/**` means the folder `a` and everything in it; a run of `**`
  segments is one.
- Anything else refuses the start, naming the file, the line number and the line: `!` negation,
  `[...]` classes, backslashes, empty, `.` or `..` segments, `**` inside a longer segment
  (git lets it cross folders, which a name match can't say), a control character or any of
  `< > : " |` (no Windows file name has them, so the line could never match; this also refuses an
  absolute path such as `C:/work/x`), and a file that isn't valid UTF-8 (a UTF-16 file).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

IGNORE_FILE_NAME = ".shadowcursorignore"

# Always denied, in every root, on top of the root's own `.shadowcursorignore`.
BUILTIN_DENY_PATTERNS: tuple[str, ...] = (
    ".git/",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "id_rsa*",
    "id_ed25519*",
    ".npmrc",
    ".pypirc",
    ".netrc",
)

# expand_denied's caps, per root: entries looked at, and paths matched. Past either, the start is
# refused (an unbounded walk would stall the session start; a truncated one would drop rules).
MAX_WALK_ENTRIES = 200_000
MAX_DENIED_MATCHES = 5_000


class AccessError(Exception):
    """The read rules can't be built or enforced as asked. The message says which root, file or
    line and why; the session's start is refused with it."""


class _PatternError(ValueError):
    """A pattern outside the supported subset (the reason only; callers add the place)."""


@dataclass(frozen=True)
class DeniedPath:
    """One concrete path the middle-man must not read, marked a file or a folder (a folder is
    denied with everything in it)."""
    path: str
    is_dir: bool


@dataclass(frozen=True)
class ReadAccess:
    """What the middle-man may read: `roots`, minus `denied`. Rebuilt at every session start.

    `patterns` holds, for each root, the pattern lines in force when the session started: pairs of
    (root, lines), the lines being the built-in list and that root's `.shadowcursorignore`. The
    app's file tools match a path against them at the time of a call (decision 8). It defaults to
    empty, so a `ReadAccess` built by hand is unchanged; `patterns_for` then falls back to the
    built-in list, which never stops applying."""
    roots: tuple[str, ...] = ()
    denied: tuple[DeniedPath, ...] = ()
    patterns: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "roots", tuple(self.roots))
        object.__setattr__(self, "denied", tuple(self.denied))
        object.__setattr__(self, "patterns", tuple((str(root), tuple(lines)) for root, lines in self.patterns))

    def patterns_for(self, root: str) -> tuple[str, ...]:
        """The pattern lines of `root`: the ones recorded for it, else (a root with none recorded)
        the built-in deny list, so a root is never without the built-in rules."""
        key = _fold(root)
        for recorded, lines in self.patterns:
            if _fold(recorded) == key:
                return lines
        return BUILTIN_DENY_PATTERNS

    @property
    def reads_nothing(self) -> bool:
        """True with no roots: the middle-man then reads no files, and says so."""
        return not self.roots


# ---- patterns -------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Pattern:
    text: str
    regex: re.Pattern
    anchored: bool  # matched against the path from the root; else against the entry's own name
    dir_only: bool

    def matches(self, name: str, rel_path: str, *, is_dir: bool, is_link: bool) -> bool:
        # A link is matched whatever the pattern's folder-only mark says: what it points at is
        # not looked at, and a deny rule that a link can slip past would be no rule.
        if self.dir_only and not (is_dir or is_link):
            return False
        return self.regex.fullmatch(rel_path if self.anchored else name) is not None


_STAR_RUN = re.compile(r"\*+")

# No Windows file name holds these (nor a control character), so a line that has one can never match.
_NEVER_IN_A_NAME = frozenset('<>:"|')


def _segment_regex(segment: str) -> str:
    """One path segment as a regex: `*` (any run of them) is `[^/]*`, `?` is `[^/]`."""
    out = []
    for part in re.split(r"(\*+|\?)", segment):
        if not part:
            continue
        if _STAR_RUN.fullmatch(part):
            out.append("[^/]*")
        elif part == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(part))
    return "".join(out)


def compile_pattern(text: str) -> _Pattern:
    """One pattern line in the supported subset, compiled. Raises `_PatternError` with the reason
    for anything else. The caller skips blank and comment lines first."""
    line = text.strip()
    if not line:
        raise _PatternError("the pattern is empty")
    if line.startswith("!"):
        raise _PatternError("a ! negation isn't supported: it would let a file through that an "
                            "earlier line denies, and the app can't enforce that")
    if "\\" in line:
        raise _PatternError("a backslash isn't supported (write / between folders)")
    if "[" in line or "]" in line:
        raise _PatternError("a [...] character class isn't supported")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in line):
        raise _PatternError("a control character (a NUL from a UTF-16 file, a tab, a stray carriage "
                            "return) can't be in a file name, so the line could never match")
    bad = next((ch for ch in line if ch in _NEVER_IN_A_NAME), None)
    if bad is not None:
        raise _PatternError(f"{bad!r} can't be in a Windows file name, so the line could never match "
                            f"(an absolute path, or a quoted name, can't be written this way: use a "
                            f"path from the root's folder, without quotes)")
    dir_only = line.endswith("/")
    body = line[:-1] if dir_only else line
    leading = body.startswith("/")
    if leading:
        body = body[1:]
    segments = body.split("/")
    if any(not seg for seg in segments):
        raise _PatternError("an empty path segment (a stray or doubled /)")
    if any(seg in (".", "..") for seg in segments):
        raise _PatternError("a '.' or '..' segment isn't supported")
    if any("**" in seg and seg != "**" for seg in segments):
        raise _PatternError("a ** inside a longer name isn't supported (git lets it cross folders, "
                            "which a name match can't say); write ** as a whole segment, like a/**/b")
    anchored = leading or len(segments) > 1
    collapsed = [seg for index, seg in enumerate(segments) if not (seg == "**" and index and segments[index - 1] == "**")]
    segments = collapsed  # `a/**/**` is `a/**`: a run of ** segments is one
    if len(segments) > 1 and segments[-1] == "**":
        # `a/**` is the folder `a` and all of it: denying the folder says the same and doesn't
        # list every file inside against the match cap.
        segments = segments[:-1]
        dir_only = True
    if anchored:
        parts = []
        for index, seg in enumerate(segments):
            if seg == "**" and index < len(segments) - 1:
                parts.append("(?:[^/]+/)*")  # any number of folders, none included
            elif index < len(segments) - 1:
                parts.append(_segment_regex(seg) + "/")
            else:
                parts.append(_segment_regex(seg))
        regex = "".join(parts)
    else:
        regex = _segment_regex(segments[0])
    return _Pattern(text=line, regex=re.compile(regex, re.IGNORECASE), anchored=anchored, dir_only=dir_only)


def parse_ignore_file(root: str) -> list[str]:
    """The pattern lines of `<root>/.shadowcursorignore` (none when there is no such file). Any
    line outside the supported subset, and any file that can't be read, raises `AccessError`
    naming the file (and the line number and the line)."""
    path = os.path.join(root, IGNORE_FILE_NAME)
    if not os.path.lexists(path):
        return []
    try:
        with open(path, encoding="utf-8-sig") as handle:
            text = handle.read()
    except (OSError, UnicodeError) as exc:
        raise AccessError(f"Can't read {path}: {exc}. A rule file that can't be read would leave "
                          f"its files readable, so the middle-man doesn't start.") from exc
    patterns: list[str] = []
    for number, raw in enumerate(text.split("\n"), start=1):
        line = raw.rstrip("\r").strip()
        if not line or line.startswith("#"):
            continue
        try:
            compile_pattern(line)
        except _PatternError as exc:
            raise AccessError(f"{path}, line {number}: {raw.rstrip(chr(13))!r}: {exc}. A rule the app "
                              f"can't enforce is never skipped, so the middle-man doesn't start.") from exc
        patterns.append(line)
    return patterns


def root_patterns(root: str) -> list[str]:
    """The built-in deny list, then the root's own `.shadowcursorignore` lines."""
    return [*BUILTIN_DENY_PATTERNS, *parse_ignore_file(root)]


_DEVICE_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                           *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))})


def _reserved_name(name: str) -> bool:
    """A name Windows reads as a device (`NUL`, `con.txt`, `COM1`...): before the first dot, any case,
    trailing spaces ignored."""
    return name.split(".", 1)[0].rstrip(" ").upper() in _DEVICE_NAMES


def _unaddressable(name: str) -> bool:
    """A name Windows can't address plainly: one that ends in a dot or a space (Win32 drops the
    character, so opening it opens its twin, which may be a denied file) or that is a device name. Such
    an entry is left out of a walk, never opened and never entered, and a path with such a part is refused."""
    return name.endswith((".", " ")) or _reserved_name(name)


# ---- expanding patterns into paths ---------------------------------------------------------


def _is_link(entry: os.DirEntry) -> bool:
    """A symlink or a junction (Python 3.12 reports a junction as neither a symlink nor, to
    os.walk, anything it won't enter)."""
    try:
        if entry.is_symlink():
            return True
        is_junction = getattr(entry, "is_junction", None)
        return bool(is_junction()) if is_junction is not None else False
    except OSError:
        return True  # can't tell: treat it as a link, which is never walked into


def expand_denied(root: str, patterns: Iterable[str], *, other_roots: Iterable[str] = ()) -> list[DeniedPath]:
    """Walk `root` and return the concrete files and folders its `patterns` match, in path order.
    A matched folder is returned once and not walked into. A symlink or junction is never
    followed, and is itself returned as denied (a folder when it points at one, so everything under
    it is denied too). Raises `AccessError` past `MAX_WALK_ENTRIES` entries walked or
    `MAX_DENIED_MATCHES` matches, naming the root; for a folder that can't be read; for a pattern
    outside the supported subset; and for a rule file the app doesn't read: a
    `.shadowcursorignore` below the root's top folder (except the top folder of one of
    `other_roots`, which is that root's own) or a `.shadowcursorignore.<anything>` in the top
    folder."""
    compiled = []
    for text in patterns:
        try:
            compiled.append(compile_pattern(text))
        except _PatternError as exc:
            raise AccessError(f"{root}: pattern {text!r}: {exc}") from exc
    root = os.path.normpath(os.path.abspath(root))
    own_folders = {_fold(root), *(_fold(other) for other in other_roots)}
    ignore_name = IGNORE_FILE_NAME.lower()
    found: list[DeniedPath] = []
    walked = 0
    pending: list[tuple[str, str]] = [(root, "")]
    while pending:
        folder, rel_prefix = pending.pop()
        try:
            with os.scandir(folder) as scan:
                entries = sorted(scan, key=lambda e: e.name.lower())
        except OSError as exc:
            raise AccessError(f"{root}: can't read the folder {folder}: {exc}. Files in it could "
                              f"match a deny rule, so the middle-man doesn't start.") from exc
        for entry in entries:
            walked += 1
            if walked > MAX_WALK_ENTRIES:
                raise AccessError(
                    f"{root}: more than {MAX_WALK_ENTRIES:,} entries to walk. Name the large folders "
                    f"(node_modules/ and the like) in {os.path.join(root, IGNORE_FILE_NAME)}, which are "
                    f"then denied without being walked, or grant a smaller folder.")
            link = _is_link(entry)
            try:
                is_dir = entry.is_dir() if link else entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            _refuse_unread_rule_file(root, folder, entry.name, ignore_name, own_folders)
            if _unaddressable(entry.name):
                found.append(DeniedPath(os.path.join(folder, entry.name), is_dir))
                if len(found) > MAX_DENIED_MATCHES:
                    raise AccessError(
                        f"{root}: more than {MAX_DENIED_MATCHES:,} paths match the deny rules (links "
                        f"count). Name their folders in {os.path.join(root, IGNORE_FILE_NAME)} instead, "
                        f"or grant a smaller folder.")
                continue
            rel = rel_prefix + entry.name
            # A link nothing else denies is denied anyway: it is a second spelling of what it points
            # at, the walk didn't look there, and the root's allow rule would cover it.
            if link or any(p.matches(entry.name, rel, is_dir=is_dir, is_link=link) for p in compiled):
                found.append(DeniedPath(os.path.join(folder, entry.name), is_dir))
                if len(found) > MAX_DENIED_MATCHES:
                    raise AccessError(
                        f"{root}: more than {MAX_DENIED_MATCHES:,} paths match the deny rules (links "
                        f"count). Name their folders in {os.path.join(root, IGNORE_FILE_NAME)} instead, "
                        f"or grant a smaller folder.")
            elif is_dir:
                pending.append((os.path.join(folder, entry.name), rel + "/"))
    found.sort(key=lambda d: os.path.normcase(d.path))
    return found


def _refuse_unread_rule_file(root: str, folder: str, name: str, ignore_name: str, own_folders: set[str]) -> None:
    """A rule file the app doesn't read refuses the start: its lines would be skipped in silence."""
    lowered = name.rstrip(". ").lower()
    at_top = _fold(folder) in own_folders
    if lowered == ignore_name and not at_top:
        raise AccessError(
            f"{root}: {os.path.join(folder, name)} is a rule file the middle-man doesn't read (only "
            f"the root's own top-level {IGNORE_FILE_NAME} is). Move its lines into "
            f"{os.path.join(root, IGNORE_FILE_NAME)} with the folder's name in front, or remove the "
            f"file; the middle-man doesn't start until then.")
    if lowered.startswith(ignore_name + ".") and _fold(folder) == _fold(root):
        raise AccessError(
            f"{root}: {os.path.join(folder, name)} looks like a rule file but isn't named "
            f"{IGNORE_FILE_NAME}, so it isn't read (Notepad adds .txt when it saves). Move its lines "
            f"into {os.path.join(root, IGNORE_FILE_NAME)} or remove the file; the middle-man doesn't "
            f"start until then.")


# ---- roots ----------------------------------------------------------------------------------


def _fold(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _forms(path: str) -> set[str]:
    """The path's comparison forms: as given, and resolved (links, 8.3 short names)."""
    forms = {_fold(path)}
    try:
        forms.add(os.path.normcase(os.path.realpath(path)))
    except (OSError, ValueError):
        pass
    return forms


def _within(inner: str, outer: str) -> bool:
    try:
        return os.path.commonpath([inner, outer]) == outer
    except ValueError:  # another drive, or one path absolute and the other not
        return False


def _app_data_folder() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ShadowCursor")


def _is_absolute(path: str) -> bool:
    if not os.path.isabs(path):
        return False
    return os.name != "nt" or bool(os.path.splitdrive(path)[0])


_DRIVE = re.compile(r"[A-Za-z]:")


def _drive_problem(path: str) -> str | None:
    """Why the path's drive part isn't a plain drive letter (`X:`), or None. Decided on the path
    with its slashes normalised, so a device or network path written with any mix of / and \\
    is seen for what it is."""
    probe = path.replace("/", "\\")
    if probe.startswith(("\\\\?\\", "\\\\.\\")):
        return "a device path isn't accepted; write the folder as a normal path"
    if probe.startswith("\\\\"):
        return "a network (UNC) path isn't accepted; map or copy it to a local folder"
    drive = os.path.splitdrive(probe)[0]
    if os.name == "nt" and drive and not _DRIVE.fullmatch(drive):  # no drive part: not absolute, refused after
        return "its drive part isn't a plain drive letter (X:)"
    return None


def check_root(path: str) -> str:
    """The folder's real path (its true case, no trailing space or dot, links and 8.3 short names
    resolved), or `AccessError` naming it and the reason. The checks run on the path as given and
    on the real path; the real one is what the rest of the module uses."""
    raw = os.fspath(path)

    def refuse(reason: str) -> AccessError:
        return AccessError(f"Can't read from '{raw}': {reason}. Change the read roots, or the target repo.")

    if not isinstance(raw, str) or not raw.strip():
        raise AccessError("Can't read from an empty folder name. Change the read roots, or the target repo.")
    problem = _drive_problem(raw)
    if problem:
        raise refuse(problem)
    if not _is_absolute(raw):
        raise refuse("it isn't an absolute path")

    def check_place(form: str, lead: str = "") -> None:
        drive, rest = os.path.splitdrive(form)
        segments = [part for part in re.split(r"[\\/]+", rest) if part]
        if not segments:
            raise refuse(lead + "it is a drive root")
        if len(segments) < 2:
            raise refuse(lead + "it is too broad (fewer than two folders below the drive)")
        forms = _forms(form)
        for home in _forms(os.path.expanduser("~")):
            for each in forms:
                if each == home:
                    raise refuse(lead + "it is your home folder")
                if _within(home, each):
                    raise refuse(lead + "it contains your home folder")
        for app in _forms(_app_data_folder()):
            for each in forms:
                if _within(each, app):
                    raise refuse(lead + "it is, or lies inside, Shadow Cursor's own data folder")
                if _within(app, each):
                    raise refuse(lead + "it contains Shadow Cursor's own data folder")

    given = os.path.normpath(raw)
    check_place(given)
    if not os.path.exists(given):
        raise refuse("it doesn't exist")
    if not os.path.isdir(given):
        raise refuse("it isn't a folder")
    try:
        real = os.path.normpath(os.path.realpath(given))
    except (OSError, ValueError) as exc:
        raise refuse(f"its real path can't be worked out ({exc})") from exc
    problem = _drive_problem(real)  # a link can lead to a device or network path
    if problem:
        raise refuse(f"it resolves to {real}, and {problem}")
    check_place(real, f"it resolves to {real}, and ")
    return real


def _cwd_repo() -> str | None:
    """The repo of the working directory, as RunHost finds it; None when there is none."""
    try:
        from src.orchestration import worktree

        return str(worktree.repo_root(os.getcwd()))
    except Exception:  # noqa: BLE001 -- not a repository, or no git: no default root
        return None


def resolve_read_roots(config, orchestration_config, *, cwd_repo: Callable[[], str | None] | None = None) -> list[str]:
    """The absolute folders the middle-man may read, each checked (`check_root`), without
    duplicates: `config.read_roots` if set, else the target repo (`orchestration_config.target_repo`,
    else the repo of the working directory). With neither, an empty list: it then reads no files.
    `cwd_repo` replaces the working-directory lookup (for tests). Raises `AccessError`."""
    configured = config.read_roots
    if isinstance(configured, (str, os.PathLike)):
        configured = (configured,)
    candidates = [os.fspath(item) for item in (configured or ())]
    if not candidates:
        repo = getattr(orchestration_config, "target_repo", None)
        if repo is None or not str(repo).strip():
            repo = (cwd_repo or _cwd_repo)()
        if repo is not None and str(repo).strip():
            candidates = [os.path.normpath(os.path.abspath(os.fspath(repo)))]
    roots: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        root = check_root(candidate)
        key = _fold(root)
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def build_read_access(config, orchestration_config, *, cwd_repo: Callable[[], str | None] | None = None) -> ReadAccess:
    """The roots and every denied path in them: the built-in list and each root's
    `.shadowcursorignore`, expanded now. A path under two roots is listed once. Raises
    `AccessError` for anything that can't be enforced. Rebuilt at every session start."""
    roots = resolve_read_roots(config, orchestration_config, cwd_repo=cwd_repo)
    denied: dict[str, DeniedPath] = {}
    patterns: list[tuple[str, tuple[str, ...]]] = []
    for root in roots:
        lines = root_patterns(root)
        patterns.append((root, tuple(lines)))
        for item in expand_denied(root, lines, other_roots=roots):
            denied.setdefault(_fold(item.path), item)
    ordered = [denied[key] for key in sorted(denied)]
    return ReadAccess(roots=tuple(roots), denied=tuple(ordered), patterns=tuple(patterns))
