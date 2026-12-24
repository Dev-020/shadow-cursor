"""
Artifact storage, preview builder, and opener for the middle-man agent (#063 MM11).

Qt-free on purpose: safe to run on any worker thread, testable without QApplication.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid

from src.config import MIDDLEMAN_CONFIG, MiddlemanConfig
from src.math_span import MATH_SPAN
from src.middleman.figures import FigureRefusal, check_spec, draw_figure
from src.transcript import log_once
import src.orchestration.ledger as ledger


class ArtifactRefusal(ValueError):
    """Raised when an artifact operation is refused due to caps, unknown id, or invalid input."""
    pass


@dataclass
class ArtifactRecord:
    artifact_id: str
    version: int
    kind: str
    title: str
    path: str
    size: int
    first_line: str
    created_at: str
    exchange_id: str
    session_id: str
    agent: str = "middleman"


def _row_to_record(row) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=row["artifact_id"],
        version=int(row["version"]),
        kind=row["kind"],
        title=row["title"],
        path=row["path"],
        size=int(row["size"]),
        first_line=row["first_line"],
        created_at=row["created_at"],
        exchange_id=row["exchange_id"],
        session_id=row["session_id"],
        agent=row["agent"],
    )


def build_slug(title: str) -> str:
    """Builds a safe filename slug from an artifact title.

    Decisions 1 & 4: lowercase, ASCII letters, digits and single hyphens only,
    at most 40 characters, 'document' if empty.
    """
    s = title.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    s = s[:40].rstrip("-")
    return s if s else "document"


def extract_first_line(content: str) -> str:
    """Extracts the first non-empty line of content, stripped."""
    for line in content.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


_FENCE_START = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CONTAINER_MERMAID_FENCE = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+|>[ \t]*)*(`{3,}|~{3,})(.*)$"
)
_LIST_OR_QUOTE_MARKER = re.compile(r"^ {0,3}(?:(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)|>)")
_FENCE_END = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_ENTITY_SHAPED = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);?")


def _split_lines_keepends(text: str) -> list[str]:
    """Splits only on \\r\\n, \\n, and \\r (never \\x0b, \\x0c, \\u2028, etc.)."""
    return re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+", text)


def _transform_non_fence(s: str) -> str:
    r"""Escapes everything outside fenced code (Decision 5), without guessing where code spans are.

    - Outside math: every '<' becomes '\<', '&' becomes '&amp;', '![' becomes '!\[', '$' becomes '\\$'.
    - Inside a math span (found with MATH_SPAN): entity-shaped '&...;' neutralised to '&amp;...;',
      '<' becomes '\lt', '![' becomes '!\[', and every backslash doubled (bare '&' stays for alignment).
    """
    out = []
    idx = 0
    n = len(s)
    while idx < n:
        # A backslash before a backslash, '$' or '<' is one escape. A math span cannot start at
        # these (MATH_SPAN needs '\(' or '\['), so the order against the math check does not matter.
        if s[idx] == "\\" and idx + 1 < n and s[idx + 1] in "\\$<":
            nxt = s[idx + 1]
            if nxt == "$":
                out.append(r"\\$")
            elif nxt == "<":
                out.append(r"\<")
            else:
                out.append("\\\\")
            idx += 2
            continue

        m_math = MATH_SPAN.match(s, idx)
        if m_math is not None:
            span_text = m_math.group(0)
            span_text = _ENTITY_SHAPED.sub(lambda m: "&amp;" + m.group(0)[1:], span_text)
            span_text = re.sub(r"<(?=[A-Za-z])", r"\\lt ", span_text).replace("<", r"\lt")
            span_text = span_text.replace("![", "!\\[")
            span_text = span_text.replace("\\", "\\\\")
            out.append(span_text)
            idx = m_math.end()
            continue

        ch = s[idx]
        if ch == "$":
            out.append(r"\\$")
        elif ch == "<":
            out.append(r"\<")
        elif ch == "&":
            out.append("&amp;")
        elif ch == "!" and idx + 1 < n and s[idx + 1] == "[":
            out.append("!\\[")
            idx += 1  # the '[' is part of this replacement
        else:
            out.append(ch)
        idx += 1

    return "".join(out)


def _fence_opener_line(line: str, match: "re.Match[str]") -> str:
    """The fence's opening line: mermaid info strings become 'text', and info is escaped."""
    info = match.group(2)
    eol = line[len(line.rstrip("\r\n")) :]
    if html.unescape(info).lstrip().lower().startswith("mermaid"):
        lead = info[: len(info) - len(info.lstrip())]
        return line[: match.start(2)] + lead + "text" + eol
    if info:
        return line[: match.start(2)] + _transform_non_fence(info) + eol
    return line


def build_preview(source_text: str) -> str:
    r"""Prepares a Markdown source document for QuickLook rendering (Decision 5).

    Pure function. The source file is never changed, only the preview.
    - Trusted fenced code blocks (``` and ~~~ at column 0, or indented 1-3 spaces before any list/quote
      container has been seen): '&' becomes '&amp;' in the body so entities cannot decode into a closing
      fence, mermaid info strings become 'text', and info strings are escaped with the non-fence pass.
      Container-marker fences and indented fences after a container are never entered as fences; any
      mermaid info string on them is rewritten to 'text' and their lines go through the non-fence pass.
    - Everywhere else, inline code spans included:
      - every < becomes \< and every & becomes &amp;
      - every ![ becomes !\[
      - every $ outside a math span becomes \\$
      - inside a math span: < becomes \lt (or \lt  before a letter), entity-shaped &... is
        neutralised, backslashes doubled
    """
    if not source_text:
        return ""

    lines = _split_lines_keepends(source_text)
    segments: list[tuple[str, str]] = []
    current_piece: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    seen_container = False
    trust_fences = True

    def _flush_non_fence() -> None:
        if current_piece:
            segments.append(("non_fence", "".join(current_piece)))
            current_piece.clear()

    def _is_mermaid_info(info: str) -> bool:
        return html.unescape(info).lstrip().lower().startswith("mermaid")

    def _is_valid_fence(m: "re.Match[str]") -> bool:
        return m.group(1)[0] != "`" or "`" not in m.group(2)

    def _open_or_append(line: str, stripped: str) -> None:
        nonlocal in_fence, fence_char, fence_len, seen_container, trust_fences
        m = _FENCE_START.match(stripped)
        if m and _is_valid_fence(m):
            indent = len(stripped) - len(stripped.lstrip(" "))
            if trust_fences and (indent == 0 or not seen_container):
                _flush_non_fence()
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                segments.append(("raw", _fence_opener_line(line, m)))
            else:
                trust_fences = False
                if _is_mermaid_info(m.group(2)):
                    _flush_non_fence()
                    segments.append(("raw", _fence_opener_line(line, m)))
                else:
                    current_piece.append(line)
            return

        if _LIST_OR_QUOTE_MARKER.match(stripped):
            seen_container = True

        if seen_container:
            m_cont = _CONTAINER_MERMAID_FENCE.match(stripped)
            if m_cont and _is_valid_fence(m_cont) and _is_mermaid_info(m_cont.group(2)):
                _flush_non_fence()
                segments.append(("raw", _fence_opener_line(line, m_cont)))
                return

        current_piece.append(line)

    for line in lines:
        stripped = line.rstrip("\r\n")
        if not in_fence:
            _open_or_append(line, stripped)
        else:
            m = _FENCE_END.match(stripped)
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                if current_piece:
                    segments.append(("fence_body", "".join(current_piece)))
                    current_piece.clear()
                segments.append(("raw", line))
                in_fence = False
            else:
                current_piece.append(line)

    if current_piece:
        segments.append(("fence_body" if in_fence else "non_fence", "".join(current_piece)))

    out: list[str] = []
    for kind, seg in segments:
        if kind == "raw":
            out.append(seg)
        elif kind == "fence_body":
            out.append(seg.replace("&", "&amp;"))
        else:
            out.append(_transform_non_fence(seg))
    return "".join(out)


def open_artifact(
    path: str | Path,
    quicklook_command: str | None = None,
    *,
    artifacts_dir: str | Path | None = None,
) -> dict[str, str]:
    """Opens an artifact path using QuickLook if available, falling back to Windows default app.

    Qt-free, safe to run off the Qt thread. Never raises.
    - Validates that path resolves within artifacts_dir (default MIDDLEMAN_CONFIG.artifacts_dir)
      and has a .md or .png extension.
    - Resolved command launched with CREATE_NO_WINDOW and shell=False.
    - Waits up to 10s. If exit == 0 -> {"status": "quicklook", "path": str(path)}.
    - If not found, start fails, or exit != 0: falls back to os.startfile(source_path).
    - If os.startfile succeeds -> {"status": "default_app", "path": str(source_path)}.
    - If os.startfile fails -> {"status": "failed", "path": str(path), "reason": str(err)}.
    """
    path_str = str(path)
    try:
        p = Path(path).resolve()
        base_dir = Path(artifacts_dir if artifacts_dir is not None else MIDDLEMAN_CONFIG.artifacts_dir).resolve()
        is_rel = False
        try:
            p.relative_to(base_dir)
            is_rel = True
        except ValueError:
            try:
                Path(str(p).lower()).relative_to(Path(str(base_dir).lower()))
                is_rel = True
            except ValueError:
                is_rel = False

        if not is_rel or p.suffix.lower() not in (".md", ".png"):
            return {
                "status": "failed",
                "path": path_str,
                "reason": "Path is not an app-made artifact path",
            }

        cmd_name = quicklook_command if quicklook_command is not None else MIDDLEMAN_CONFIG.quicklook_command
        resolved = shutil.which(cmd_name) if cmd_name else None

        if resolved is not None:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            try:
                proc = subprocess.Popen([resolved, path_str], shell=False, creationflags=flags)
                try:
                    exit_code = proc.wait(timeout=10.0)
                    if exit_code == 0:
                        return {"status": "quicklook", "path": path_str}
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            except Exception as exc:  # noqa: BLE001 -- QuickLook failed; log once and fall back to default app
                log_once(f"middleman artifacts: QuickLook failed for {path_str}: {exc}")

        # Fallback to default app for the source file
        if p.parent.name == ".preview":
            source_path = p.parent.parent / p.name
        else:
            source_path = p

        resolved_source = source_path if source_path.exists() else p
        source_str = str(resolved_source)

        try:
            if hasattr(os, "startfile"):
                os.startfile(source_str)
            else:
                raise OSError("os.startfile not available on this platform")
            return {"status": "default_app", "path": source_str}
        except Exception as err:
            return {"status": "failed", "path": path_str, "reason": str(err)}
    except Exception as err:
        return {"status": "failed", "path": path_str, "reason": str(err)}


class ArtifactStore:
    """Manages disk files and ledger index rows for middle-man documents (#063 MM11)."""

    def __init__(
        self,
        folder: str | Path | None = None,
        runs_root: str | Path | None = None,
        config: MiddlemanConfig | None = None,
    ) -> None:
        self.config = config or MIDDLEMAN_CONFIG
        self.folder = Path(folder) if folder is not None else Path(self.config.artifacts_dir)
        self.runs_root = runs_root

    @staticmethod
    def _unlink_quietly(*paths: str | Path) -> None:
        for path in paths:
            p = Path(path)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    def _check_title(self, title: str) -> str:
        if not isinstance(title, str):
            raise ArtifactRefusal("Title must be a string")
        if "\n" in title or "\r" in title:
            raise ArtifactRefusal("Title must be a single line")
        stripped_title = title.strip()
        if not (1 <= len(stripped_title) <= self.config.artifact_title_max_chars):
            raise ArtifactRefusal(
                f"Title length must be between 1 and {self.config.artifact_title_max_chars} characters"
            )
        return stripped_title

    def _check_content(self, content: str) -> None:
        if not isinstance(content, str):
            raise ArtifactRefusal("Content must be a string")
        if not (1 <= len(content) <= self.config.artifact_content_max_chars):
            raise ArtifactRefusal(
                f"Content length must be between 1 and {self.config.artifact_content_max_chars} characters"
            )

    @staticmethod
    def _check_figure_spec(spec: dict) -> None:
        if not isinstance(spec, dict):
            raise ArtifactRefusal("spec must be an object")
        try:
            check_spec(spec)
        except FigureRefusal as e:
            raise ArtifactRefusal(f"{e.field}: {e.reason}" if e.field else e.reason) from e

    def _check_folder_inside_root(self, artifact_folder: Path) -> None:
        # Security invariant: write must remain strictly inside artifacts_dir
        if not artifact_folder.resolve().is_relative_to(self.folder.resolve()):
            raise ArtifactRefusal("Artifact path resolves outside artifacts directory")

    def _prepare_new_artifact(self, stripped_title: str) -> tuple[str, str, Path]:
        now = datetime.now(timezone.utc).isoformat()
        today = now[:10]

        with ledger.read_txn(self.runs_root) as conn:
            row = conn.execute(
                "SELECT COUNT(DISTINCT artifact_id) FROM artifacts WHERE substr(created_at, 1, 10) = ?",
                (today,),
            ).fetchone()
            count = row[0] if row else 0
        if count >= self.config.artifact_daily_cap:
            raise ArtifactRefusal(f"Daily limit of {self.config.artifact_daily_cap} artifacts reached")

        artifact_id = str(uuid.uuid4())
        id8 = artifact_id[:8]
        slug = build_slug(stripped_title)
        artifact_folder = self.folder / today / f"{slug}-{id8}"
        self._check_folder_inside_root(artifact_folder)
        return artifact_id, now, artifact_folder

    def _prepare_update(self, artifact_id: str, *, expected_kind: str) -> tuple[object, int, Path]:
        with ledger.read_txn(self.runs_root) as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ? ORDER BY version DESC LIMIT 1",
                (artifact_id,),
            ).fetchone()
        if row is None:
            raise ArtifactRefusal(f"Unknown artifact id: {artifact_id}")
        if expected_kind == "document" and row["kind"] == "figure":
            raise ArtifactRefusal(f"Artifact {artifact_id} is a figure, use update_figure instead")
        if expected_kind == "figure" and row["kind"] != "figure":
            raise ArtifactRefusal(f"Artifact {artifact_id} is a document, use update_artifact instead")

        latest_version = int(row["version"])
        if latest_version >= self.config.artifact_max_versions:
            raise ArtifactRefusal(
                f"Artifact {artifact_id} reached maximum version limit of {self.config.artifact_max_versions}"
            )

        next_version = latest_version + 1
        artifact_folder = Path(row["path"]).parent
        self._check_folder_inside_root(artifact_folder)
        return row, next_version, artifact_folder

    @classmethod
    def _atomic_write_text(
        cls,
        folder: Path,
        target: Path,
        text: str,
        *,
        suffix: str = "",
        rollback_files: tuple[Path, ...] = (),
    ) -> None:
        temp_file = tempfile.NamedTemporaryFile(
            dir=folder, delete=False, mode="w", encoding="utf-8", suffix=suffix
        )
        try:
            temp_file.write(text)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_file.close()
            os.replace(temp_file.name, target)
        except Exception:
            cls._unlink_quietly(temp_file.name, *rollback_files)
            raise

    @classmethod
    def _render_figure_files(
        cls,
        artifact_folder: Path,
        spec: dict,
        target_png: Path,
        target_thumb: Path,
        target_json: Path,
        drawer,
    ) -> None:
        temp_png = tempfile.NamedTemporaryFile(dir=artifact_folder, suffix=".png", delete=False)
        temp_png.close()
        temp_thumb = tempfile.NamedTemporaryFile(dir=artifact_folder, suffix=".thumb.png", delete=False)
        temp_thumb.close()

        draw_res = drawer(spec, temp_png.name, temp_thumb.name)
        if not draw_res.get("ok"):
            cls._unlink_quietly(temp_png.name, temp_thumb.name)
            field = draw_res.get("field", "drawing")
            reason = draw_res.get("reason", "drawing failed")
            raise ArtifactRefusal(f"{field}: {reason}" if field else reason)

        os.replace(temp_png.name, target_png)
        os.replace(temp_thumb.name, target_thumb)

        try:
            spec_json = json.dumps(spec, indent=2)
        except Exception:
            cls._unlink_quietly(target_png, target_thumb)
            raise

        cls._atomic_write_text(
            artifact_folder,
            target_json,
            spec_json,
            suffix=".json",
            rollback_files=(target_png, target_thumb),
        )

    def _insert_and_record(
        self,
        *,
        artifact_id: str,
        version: int,
        kind: str,
        title: str,
        path: Path,
        size: int,
        first_line: str,
        created_at: str,
        exchange_id: str,
        session_id: str,
        rollback_files: tuple[Path, ...],
    ) -> ArtifactRecord:
        try:
            with ledger.write_txn(self.runs_root) as conn:
                conn.execute(
                    """
                    INSERT INTO artifacts (
                        artifact_id, version, kind, title, path, size, first_line,
                        created_at, exchange_id, session_id, agent
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        artifact_id,
                        version,
                        kind,
                        title,
                        str(path),
                        size,
                        first_line,
                        created_at,
                        exchange_id,
                        session_id,
                        "middleman",
                    ),
                )
        except Exception:
            self._unlink_quietly(*rollback_files)
            raise

        return ArtifactRecord(
            artifact_id=artifact_id,
            version=version,
            kind=kind,
            title=title,
            path=str(path),
            size=size,
            first_line=first_line,
            created_at=created_at,
            exchange_id=exchange_id,
            session_id=session_id,
            agent="middleman",
        )

    def create(
        self,
        title: str,
        content: str,
        *,
        exchange_id: str,
        session_id: str,
    ) -> ArtifactRecord:
        """Creates a new artifact document (v1.md) and records it in the ledger."""
        stripped_title = self._check_title(title)
        self._check_content(content)
        artifact_id, now, artifact_folder = self._prepare_new_artifact(stripped_title)

        artifact_folder.mkdir(parents=True, exist_ok=True)
        (artifact_folder / ".preview").mkdir(parents=True, exist_ok=True)

        target_file = artifact_folder / "v1.md"
        if target_file.exists():
            raise ArtifactRefusal(f"Version file {target_file.name} already exists on disk")

        self._atomic_write_text(artifact_folder, target_file, content)
        size = len(content.encode("utf-8"))
        first_line = extract_first_line(content)

        return self._insert_and_record(
            artifact_id=artifact_id,
            version=1,
            kind="document",
            title=stripped_title,
            path=target_file,
            size=size,
            first_line=first_line,
            created_at=now,
            exchange_id=exchange_id,
            session_id=session_id,
            rollback_files=(target_file,),
        )

    def update(
        self,
        artifact_id: str,
        content: str,
        *,
        exchange_id: str,
        session_id: str,
    ) -> ArtifactRecord:
        """Adds a new version to an existing artifact document (never overwrites)."""
        self._check_content(content)
        row, next_version, artifact_folder = self._prepare_update(artifact_id, expected_kind="document")

        target_file = artifact_folder / f"v{next_version}.md"
        if target_file.exists():
            raise ArtifactRefusal(f"Version file {target_file.name} already exists on disk")

        self._atomic_write_text(artifact_folder, target_file, content)
        title = row["title"]
        size = len(content.encode("utf-8"))
        first_line = extract_first_line(content)
        now = datetime.now(timezone.utc).isoformat()

        return self._insert_and_record(
            artifact_id=artifact_id,
            version=next_version,
            kind="document",
            title=title,
            path=target_file,
            size=size,
            first_line=first_line,
            created_at=now,
            exchange_id=exchange_id,
            session_id=session_id,
            rollback_files=(target_file,),
        )

    def create_figure(
        self,
        title: str,
        spec: dict,
        *,
        exchange_id: str,
        session_id: str,
        _drawer: Callable[[dict, str, str], dict] | None = None,
    ) -> ArtifactRecord:
        """Creates a new figure artifact (v1.json, v1.png, v1.thumb.png) and records it in the ledger."""
        stripped_title = self._check_title(title)
        self._check_figure_spec(spec)
        artifact_id, now, artifact_folder = self._prepare_new_artifact(stripped_title)

        target_png = artifact_folder / "v1.png"
        target_thumb = artifact_folder / "v1.thumb.png"
        target_json = artifact_folder / "v1.json"
        if target_png.exists() or target_thumb.exists() or target_json.exists():
            raise ArtifactRefusal("Version file v1 already exists on disk")

        artifact_folder.mkdir(parents=True, exist_ok=True)
        self._render_figure_files(
            artifact_folder, spec, target_png, target_thumb, target_json, _drawer or draw_figure
        )
        size = target_png.stat().st_size
        first_line = stripped_title if stripped_title else "Figure"

        return self._insert_and_record(
            artifact_id=artifact_id,
            version=1,
            kind="figure",
            title=stripped_title,
            path=target_png,
            size=size,
            first_line=first_line,
            created_at=now,
            exchange_id=exchange_id,
            session_id=session_id,
            rollback_files=(target_png, target_thumb, target_json),
        )

    def update_figure(
        self,
        artifact_id: str,
        spec: dict,
        *,
        exchange_id: str,
        session_id: str,
        _drawer: Callable[[dict, str, str], dict] | None = None,
    ) -> ArtifactRecord:
        """Adds a new version to an existing figure artifact."""
        self._check_figure_spec(spec)
        row, next_version, artifact_folder = self._prepare_update(artifact_id, expected_kind="figure")

        target_png = artifact_folder / f"v{next_version}.png"
        target_thumb = artifact_folder / f"v{next_version}.thumb.png"
        target_json = artifact_folder / f"v{next_version}.json"
        if target_png.exists() or target_thumb.exists() or target_json.exists():
            raise ArtifactRefusal(f"Version file v{next_version} already exists on disk")

        self._render_figure_files(
            artifact_folder, spec, target_png, target_thumb, target_json, _drawer or draw_figure
        )
        title = row["title"]
        size = target_png.stat().st_size
        first_line = row["first_line"] or title or "Figure"
        now = datetime.now(timezone.utc).isoformat()

        return self._insert_and_record(
            artifact_id=artifact_id,
            version=next_version,
            kind="figure",
            title=title,
            path=target_png,
            size=size,
            first_line=first_line,
            created_at=now,
            exchange_id=exchange_id,
            session_id=session_id,
            rollback_files=(target_png, target_thumb, target_json),
        )

    def list(self, limit: int = 20) -> list[ArtifactRecord]:
        """Returns the latest version of each artifact, newest first."""
        with ledger.read_txn(self.runs_root) as conn:
            rows = conn.execute(
                """
                WITH ranked AS (
                    SELECT *, rowid AS row_order, ROW_NUMBER() OVER (PARTITION BY artifact_id ORDER BY version DESC) as rn
                    FROM artifacts
                )
                SELECT artifact_id, version, kind, title, path, size, first_line, created_at, exchange_id, session_id, agent
                FROM ranked
                WHERE rn = 1
                ORDER BY created_at DESC, row_order DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [_row_to_record(r) for r in rows]

    def get(self, artifact_id: str, version: int | None = None) -> ArtifactRecord | None:
        """Returns the record for the given version (or latest if version is None)."""
        with ledger.read_txn(self.runs_root) as conn:
            if version is None:
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE artifact_id = ? ORDER BY version DESC LIMIT 1",
                    (artifact_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE artifact_id = ? AND version = ?",
                    (artifact_id, version),
                ).fetchone()
            if row is None:
                return None
            return _row_to_record(row)

    def write_preview(self, artifact_id: str, version: int | None = None) -> Path:
        """Builds and writes the QuickLook preview file for the specified artifact version."""
        record = self.get(artifact_id, version)
        if record is None:
            raise ArtifactRefusal(f"Artifact {artifact_id} version {version} not found")

        source_path = Path(record.path)
        source_text = source_path.read_text(encoding="utf-8")
        preview_text = build_preview(source_text)

        preview_dir = source_path.parent / ".preview"
        preview_dir.mkdir(parents=True, exist_ok=True)
        preview_file = preview_dir / source_path.name

        self._atomic_write_text(preview_dir, preview_file, preview_text)
        return preview_file

    def versions(self, artifact_id: str) -> list[ArtifactRecord]:
        """Returns every version of one artifact, oldest first. Empty list if unknown."""
        with ledger.read_txn(self.runs_root) as conn:
            rows = conn.execute(
                """
                SELECT artifact_id, version, kind, title, path, size, first_line, created_at, exchange_id, session_id, agent
                FROM artifacts
                WHERE artifact_id = ?
                ORDER BY version ASC
                """,
                (artifact_id,),
            ).fetchall()
            return [_row_to_record(r) for r in rows]


def open_version(store: ArtifactStore, artifact_id: str, version: int, _opener=open_artifact) -> dict:
    """Opens a version of an artifact (PNG for figure, preview for document)."""
    try:
        record = store.get(artifact_id, version)
        if record is None:
            return {"status": "failed", "reason": "Artifact version not found"}
            
        source_path = Path(record.path)
        if not source_path.exists():
            return {"status": "failed", "title": record.title, "reason": "File missing"}
            
        if record.kind == "document":
            target_path = store.write_preview(artifact_id, version)
        else:
            target_path = source_path
            
        result = _opener(target_path, artifacts_dir=store.folder)
        result["title"] = record.title
        return result
    except Exception as e:
        return {"status": "failed", "reason": str(e)}


def save_version(store: ArtifactStore, artifact_id: str, version: int, target_path: str) -> dict:
    """Saves a version's source file to target_path."""
    try:
        record = store.get(artifact_id, version)
        if record is None:
            return {"ok": False, "reason": "Artifact version not found"}
            
        source_path = Path(record.path)
        if not source_path.exists():
            return {"ok": False, "title": record.title, "reason": "Source file missing"}
            
        out_path = Path(target_path)
        if out_path.is_dir():
            return {"ok": False, "title": record.title, "reason": "Target path is a directory"}
            
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, out_path)
        
        return {"ok": True, "title": record.title}
    except Exception as e:
        # Title might be available or not depending on where it failed
        title_str = record.title if 'record' in locals() and record else "Artifact"
        return {"ok": False, "title": title_str, "reason": str(e)}
