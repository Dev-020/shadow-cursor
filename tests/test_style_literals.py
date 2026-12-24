"""Check that no new hard-coded style literals are added to UI files under src/.

Patterns are copied from audit measure M7 (internal notes)
because `tests/` never imports from the internal notes. Pure standard library: no Qt and no
import of `src/`.

The allowlist (`tests/style_literals_allowlist.json`) is keyed by
`file -> value -> {category, count, reason}` (never `path:line`). The check
fails on:
  - a literal not in the allowlist,
  - a literal whose count exceeds the allowlist, or
  - an allowlist entry whose count exceeds what the code still has (stale).
"""

from __future__ import annotations

import json
import pathlib
import re
from collections import defaultdict

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
ALLOWLIST_PATH = pathlib.Path(__file__).resolve().parent / "style_literals_allowlist.json"
EXCLUDED_FILES = frozenset({"src/theme.py", "src/overlay/drawing/qml/Theme.qml"})

# --- Copied verbatim from internal notes (measure M7) ---

UI_SIGNALS = {
    "imports-qtwidgets": re.compile(r"\bQtWidgets\b"),
    "imports-qtgui": re.compile(r"\bQtGui\b"),
    "imports-qtquick": re.compile(r"\bQtQuick\b|\bQtQml\b"),
    "uses-qpainter": re.compile(r"\bQPainter\b"),
    "calls-setstylesheet": re.compile(r"\bsetStyleSheet\s*\("),
    "has-colour-literals": re.compile(
        r"""['"]#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?['"]|['"]rgba?\(\s*\d"""
    ),
}

NUM = r"-?\d+(?:\.\d+)?"
VALUE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # colour
    ("colour", re.compile(r"#[0-9a-fA-F]{8}\b|#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3,4}\b")),
    ("colour", re.compile(r"\b(?:rgba?|hsla?)\(\s*[^)]*\)")),
    ("colour", re.compile(r"\bQColor\(\s*" + NUM + r"(?:\s*,\s*" + NUM + r"){2,3}\s*\)")),
    ("colour", re.compile(r"\bQColor\(\s*['\"][^'\"]+['\"]\s*\)")),
    ("colour", re.compile(r"\bQt\.(?:GlobalColor\.)?(?:white|black|red|green|blue|cyan|magenta|yellow|gray|darkGray|lightGray|transparent)\b")),
    ("colour", re.compile(r"\bQColor\.fromRgbF?\([^)]*\)|\bQColor\.fromHsvF?\([^)]*\)")),
    # typography
    ("typography", re.compile(r"font-size\s*:\s*" + NUM + r"\s*(?:px|pt|em)")),
    ("typography", re.compile(r"font-weight\s*:\s*\w+")),
    ("typography", re.compile(r"""font-family\s*:\s*(?:'[^']*'|"[^"]*"|\{[^}]*\}|[^;"'}{])+""")),
    ("typography", re.compile(r"\bset(?:PointSize|PointSizeF|PixelSize|Weight)\(\s*[^)]*\)")),
    ("typography", re.compile(r"\bQFont\([^)]*\)")),
    ("typography", re.compile(r"\bfont\.(?:pixelSize|pointSize|weight|family|bold)\s*:\s*[^;\n]+")),
    ("typography", re.compile(r"line-height\s*:\s*[^;\"'}]+|letter-spacing\s*:\s*[^;\"'}]+")),
    # spacing
    ("spacing", re.compile(r"\b(?:padding|margin)(?:-(?:top|bottom|left|right))?\s*:\s*[^;\"'}]+")),
    ("spacing", re.compile(r"\bset(?:ContentsMargins|Spacing|HorizontalSpacing|VerticalSpacing)\(\s*[^)]*\)")),
    ("spacing", re.compile(r"\b(?:spacing|anchors\.\w*[mM]argins?|padding|leftPadding|rightPadding|topPadding|bottomPadding)\s*:\s*" + NUM)),
    # dimension (an extension: fixed sizes, not in the lens's category list)
    ("dimension", re.compile(r"\bset(?:Fixed|Minimum|Maximum)(?:Size|Width|Height)\(\s*[^)]*\)")),
    ("dimension", re.compile(r"\b(?:min|max)?-?(?:width|height)\s*:\s*" + NUM + r"\s*px")),
    # radius
    ("radius", re.compile(r"border(?:-(?:top|bottom)-(?:left|right))?-radius\s*:\s*[^;\"'}]+")),
    ("radius", re.compile(r"\b(?:add|draw)RoundedRect\([^)]*\)")),
    ("radius", re.compile(r"(?<![\w.])radius\s*:\s*" + NUM)),
    # elevation
    ("elevation", re.compile(r"box-shadow\s*:\s*[^;\"'}]+")),
    ("elevation", re.compile(r"\bset(?:BlurRadius|Offset)\(\s*[^)]*\)")),
    ("elevation", re.compile(r"\b(?:shadowBlur|shadowColor|shadowHorizontalOffset|shadowVerticalOffset|blurMax)\s*:\s*[^;\n]+")),
    # border
    ("border", re.compile(r"\bborder(?:-(?:top|bottom|left|right))?(?:-width)?\s*:\s*[^;\"'}]+")),
    ("border", re.compile(r"\bQPen\([^)]*\)|\bset(?:Width|WidthF)\(\s*" + NUM + r"\s*\)")),
    ("border", re.compile(r"\bborder\.(?:width|color)\s*:\s*[^;\n]+")),
    # opacity
    ("opacity", re.compile(r"(?<![\w-])opacity\s*:\s*" + NUM)),
    ("opacity", re.compile(r"\bset(?:Opacity|AlphaF|Alpha|WindowOpacity)\(\s*[^)]*\)")),
    # motion
    ("motion", re.compile(r"\bsetDuration\(\s*[^)]*\)|(?<![\w.])duration\s*:\s*" + NUM)),
    ("motion", re.compile(r"\bQEasingCurve\.(?:Type\.)?\w+|\beasing\.type\s*:\s*[\w.]+")),
    # z-order
    ("z-order", re.compile(r"\bsetZValue\(\s*[^)]*\)|(?<![\w.])z\s*:\s*" + NUM)),
]

TRIVIAL = re.compile(
    r":\s*(?:0(?:px)?|none|auto|inherit|transparent)\s*$|\(\s*0(?:\s*,\s*0)*\s*\)$", re.I
)

# Literal check: a match counts only if it actually holds a literal value,
# not purely names, `{...}` placeholders, or calls on names.
_HEX_COLOUR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_QT_NAMED_COLOUR_RE = re.compile(
    r"\bQt\.(?:GlobalColor\.)?(?:white|black|red|green|blue|cyan|magenta|yellow|gray|darkGray|lightGray|transparent)\b"
)
_EASING_RE = re.compile(r"\bQEasingCurve\.(?:Type\.)?\w+|\beasing\.type\s*:\s*[\w.]+")
_QT_WEIGHT_ENUM_RE = re.compile(r"\bQFont\.Weight\.\w+")
_QUOTED_STR_RE = re.compile(r"""['"][^'"]*['"]""")
_FMT_SPEC_RE = re.compile(
    r"(\{[^}:]*):(?:[<>=^]?[+\- ]?#?0?\d*[_,]?(?:\.\d+)?[bcdeEfFgGnosxX%])(?=\s*\}|\s*$)"
)
_NAME_INDEX_RE = re.compile(r"(?<=[A-Za-z0-9_])\[\s*\d+\s*\]")
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_])(?:\d+(?:\.\d+)?|\.\d+)")
_PLAIN_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_ENUM_WORD_RE = re.compile(r"^[A-Z][a-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$")
_ALL_CAPS_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")
_FONT_FAMILY_WORDS_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_-]*(?:\s*,\s*[A-Za-z][A-Za-z0-9_-]*)+$"
)


def _has_literal(val: str) -> bool:
    """Return True if a matched style expression contains a literal value."""
    if (
        _HEX_COLOUR_RE.search(val)
        or _QT_NAMED_COLOUR_RE.search(val)
        or _EASING_RE.search(val)
        or _QT_WEIGHT_ENUM_RE.search(val)
        or _QUOTED_STR_RE.search(val)
    ):
        return True
    cleaned = _FMT_SPEC_RE.sub(r"\1", val)
    cleaned = _NAME_INDEX_RE.sub("", cleaned)
    if _NUMBER_RE.search(cleaned):
        return True
    if ":" in val and "(" not in val and "{" not in val:
        rhs = val.split(":", 1)[1].strip()
        if not rhs.startswith("Theme."):
            if _PLAIN_WORD_RE.match(rhs) and not _ALL_CAPS_RE.match(rhs):
                return True
            if _ENUM_WORD_RE.match(rhs):
                return True
            if _FONT_FAMILY_WORDS_RE.match(rhs) and val.lower().startswith("font-family"):
                return True
    return False

# Exact fast pre-filter: every VALUE_PATTERNS regex contains at least one of these tokens.
_LINE_PREFILTER = re.compile(
    r"#|rgba?\(|hsla?\(|QColor|Qt\.|font-|font\.|QFont|line-height|letter-spacing|"
    r"padding|margin|Padding|Margins?|spacing|width|height|radius|RoundedRect|"
    r"box-shadow|shadow|blurMax|border|QPen|opacity|duration|QEasingCurve|easing\.|"
    r"set(?:PointSize|PixelSize|Weight|ContentsMargins|Spacing|HorizontalSpacing|"
    r"VerticalSpacing|Fixed|Minimum|Maximum|BlurRadius|Offset|Width|Opacity|Alpha|"
    r"WindowOpacity|Duration|ZValue)|z\s*:"
)


def _is_comment(line: str, suffix: str) -> bool:
    s = line.lstrip()
    return s.startswith("#") if suffix == ".py" else s.startswith("//")


def _looks_like_id(m: re.Match[str]) -> bool:
    tok = m.group(0)[1:]
    return tok.isdigit() and len(tok) == 3


def scan_source(rel: str, text: str, suffix: str) -> dict[str, tuple[str, list[int]]]:
    """Return `{value: (category, [line_numbers])}` for one file's source text."""
    is_ui = suffix == ".qml" or any(pat.search(text) for pat in UI_SIGNALS.values())
    if not is_ui:
        return {}
    found: dict[str, tuple[str, list[int]]] = {}
    for i, line in enumerate(text.splitlines(), 1):
        if _is_comment(line, suffix) or not _LINE_PREFILTER.search(line):
            continue
        seen: set[tuple[int, int]] = set()
        for cat, pat in VALUE_PATTERNS:
            for m in pat.finditer(line):
                if any(a <= m.start() < b for a, b in seen):
                    continue
                val = " ".join(m.group(0).split()).rstrip(",;")
                if TRIVIAL.search(val):
                    continue
                if cat == "colour" and val.startswith("#") and _looks_like_id(m):
                    continue
                if not _has_literal(val):
                    continue
                seen.add((m.start(), m.end()))
                entry = found.get(val)
                if entry is None:
                    found[val] = (cat, [i])
                else:
                    entry[1].append(i)
    return found


def scan_tree(root: pathlib.Path, src_rel: str = "src") -> dict[str, dict[str, tuple[str, list[int]]]]:
    """Scan all `.py` and `.qml` files under `root / src_rel`, skipping EXCLUDED_FILES."""
    src_dir = root / src_rel
    results: dict[str, dict[str, tuple[str, list[int]]]] = {}
    files = sorted(
        p for p in src_dir.rglob("*")
        if p.suffix in (".py", ".qml") and "__pycache__" not in p.parts
    )
    for p in files:
        rel = p.relative_to(root).as_posix()
        if rel in EXCLUDED_FILES:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        hits = scan_source(rel, text, p.suffix)
        if hits:
            results[rel] = hits
    return results


def compare_with_allowlist(
    found: dict[str, dict[str, tuple[str, list[int]]]],
    allowlist_files: dict[str, dict[str, dict]],
) -> list[str]:
    """Compare scan results with allowlist entries; return human-readable failures."""
    problems: list[str] = []
    all_files = sorted(set(found) | set(allowlist_files))
    for rel in all_files:
        got_map = found.get(rel, {})
        exp_map = allowlist_files.get(rel, {})
        for val in sorted(set(got_map) | set(exp_map)):
            if val in got_map:
                cat, lines = got_map[val]
                got_n = len(lines)
                lines_str = ", ".join(str(ln) for ln in lines)
            else:
                cat, got_n, lines_str = exp_map[val].get("category", "?"), 0, "none"
            exp_entry = exp_map.get(val)
            exp_n = exp_entry["count"] if exp_entry is not None else 0
            if got_n > exp_n:
                kind = "new style literal" if exp_n == 0 else f"count raised ({exp_n} -> {got_n})"
                problems.append(
                    f"{rel}: lines [{lines_str}] {kind} ({cat}): {val!r} "
                    f"-- use a token from src/theme.py, or add/update an entry in "
                    f"tests/style_literals_allowlist.json with a reason."
                )
            elif got_n < exp_n:
                kind = "stale allowlist entry (no longer present)" if got_n == 0 else f"count dropped ({exp_n} -> {got_n})"
                problems.append(
                    f"{rel}: lines [{lines_str}] {kind} ({cat}): {val!r} "
                    f"-- shrink or remove the entry in tests/style_literals_allowlist.json."
                )
    return problems


def load_allowlist(path: pathlib.Path = ALLOWLIST_PATH) -> dict[str, dict[str, dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["files"]


def test_src_style_literals_match_allowlist() -> None:
    found = scan_tree(REPO_ROOT)
    allowlist_files = load_allowlist()
    problems = compare_with_allowlist(found, allowlist_files)
    assert not problems, (
        f"{len(problems)} style literal mismatch(es):\n" + "\n".join(problems[:40])
        + (f"\n... and {len(problems) - 40} more" if len(problems) > 40 else "")
    )


def test_allowlist_entries_have_reasons_and_positive_counts() -> None:
    allowlist_files = load_allowlist()
    for rel, entries in allowlist_files.items():
        assert rel not in EXCLUDED_FILES, f"{rel} is excluded from scanning and must not be allowlisted"
        for val, meta in entries.items():
            assert isinstance(meta.get("count"), int) and meta["count"] > 0, (
                f"{rel}: {val!r} must have a positive integer count"
            )
            assert isinstance(meta.get("reason"), str) and meta["reason"].strip(), (
                f"{rel}: {val!r} must have a non-empty reason"
            )
            assert isinstance(meta.get("category"), str) and meta["category"].strip(), (
                f"{rel}: {val!r} must have a non-empty category"
            )


def test_planted_colour_literal_fails(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "widget.py").write_text(
        "from PyQt6 import QtWidgets\n"
        "STYLE = 'background-color: #ff00aa;'\n",
        encoding="utf-8",
    )
    found = scan_tree(tmp_path)
    problems = compare_with_allowlist(found, {})
    assert len(problems) == 1
    assert "src/widget.py" in problems[0]
    assert "#ff00aa" in problems[0]
    assert "lines [2]" in problems[0]
    assert "src/theme.py" in problems[0]
    assert "reason" in problems[0]


def test_planted_theme_reference_passes(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "widget.py").write_text(
        "from PyQt6 import QtWidgets\n"
        "from src.theme import COLOR_ACCENT_BASE, COLOR_SURFACE_BASE\n"
        "STYLE = f'color: {COLOR_ACCENT_BASE}; background: {COLOR_SURFACE_BASE};'\n",
        encoding="utf-8",
    )
    found = scan_tree(tmp_path)
    problems = compare_with_allowlist(found, {})
    assert problems == []


def test_planted_raised_count_fails(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "widget.py").write_text(
        "from PyQt6 import QtWidgets\n"
        "A = '#abcdef'\n"
        "B = '#abcdef'\n",
        encoding="utf-8",
    )
    found = scan_tree(tmp_path)
    allowlist = {
        "src/widget.py": {
            "#abcdef": {"category": "colour", "count": 1, "reason": "not yet migrated"}
        }
    }
    problems = compare_with_allowlist(found, allowlist)
    assert len(problems) == 1
    assert "count raised (1 -> 2)" in problems[0]
    assert "src/widget.py" in problems[0]
    assert "#abcdef" in problems[0]
    assert "lines [2, 3]" in problems[0]


def test_planted_stale_allowlist_entry_fails(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "widget.py").write_text(
        "from PyQt6 import QtWidgets\n"
        "A = '#abcdef'\n",
        encoding="utf-8",
    )
    found = scan_tree(tmp_path)
    allowlist = {
        "src/widget.py": {
            "#abcdef": {"category": "colour", "count": 2, "reason": "not yet migrated"},
            "#112233": {"category": "colour", "count": 1, "reason": "not yet migrated"},
        }
    }
    problems = compare_with_allowlist(found, allowlist)
    assert len(problems) == 2
    assert any("stale allowlist entry" in p and "#112233" in p for p in problems)
    assert any("count dropped (2 -> 1)" in p and "#abcdef" in p for p in problems)


def test_theme_py_is_excluded(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "theme.py").write_text("COLOR_ACCENT_BASE = '#9184d9'\n", encoding="utf-8")
    found = scan_tree(tmp_path)
    assert found == {}


def test_theme_qml_is_excluded(tmp_path: pathlib.Path) -> None:
    qml_dir = tmp_path / "src" / "overlay" / "drawing" / "qml"
    qml_dir.mkdir(parents=True)
    (qml_dir / "Theme.qml").write_text("readonly property color accent: '#9184d9'\n", encoding="utf-8")
    found = scan_tree(tmp_path)
    assert found == {}


def test_planted_token_expressions_pass(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src"
    qml_dir = src / "overlay" / "drawing" / "qml"
    qml_dir.mkdir(parents=True)
    (src / "widget.py").write_text(
        "from PyQt6 import QtWidgets\n"
        "from src.theme import BORDER_WIDTH_HAIRLINE, SPACE_2, RADIUS_SM, COLOR_LINE_STRONG\n"
        "A = f\"border: {BORDER_WIDTH_HAIRLINE}px solid {COLOR_LINE_STRONG};\"\n"
        "B = f\"padding: {SPACE_2}px; border-radius: {RADIUS_SM}px;\"\n"
        "layout.setSpacing(SPACE_2)\n"
        "f = QFont(FONT_FAMILY_UI[0])\n"
        "p = QPen(palette_qcolor(COLOR_FOCUS_RING))\n"
        "C = f\"font-family: {FONT_FAMILY_UI[0]};\"\n"
        "D = f\"padding: {SPACE_2:.1f}px;\"\n",
        encoding="utf-8",
    )
    (qml_dir / "Box.qml").write_text("Rectangle { radius: Theme.radiusSm }\n", encoding="utf-8")
    found = scan_tree(tmp_path)
    assert compare_with_allowlist(found, {}) == []


def test_planted_placeholder_literal_fails(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "widget.py").write_text(
        "from PyQt6 import QtWidgets\n"
        "A = f\"padding: {8 if compact else 12}px\"\n"
        "B = f\"border-radius: {SPACE_2 + 3}px\"\n",
        encoding="utf-8",
    )
    found = scan_tree(tmp_path)
    problems = compare_with_allowlist(found, {})
    assert len(problems) == 2
    assert any("8 if compact else 12" in p for p in problems)
    assert any("SPACE_2 + 3" in p for p in problems)


@pytest.mark.parametrize(
    ("filename", "snippet", "expected"),
    [
        ("widget.py", "C = '#abc123'\n", "#abc123"),
        ("widget.py", "C = Qt.GlobalColor.red\n", "Qt.GlobalColor.red"),
        ("widget.py", "C = QColor(\"red\")\n", 'QColor("red")'),
        ("widget.py", "S = 'padding: 4px;'\n", "padding: 4px"),
        ("widget.py", "layout.setSpacing(6)\n", "setSpacing(6)"),
        ("widget.py", "layout.setContentsMargins(SPACE_2, 4, 0, 0)\n", "setContentsMargins(SPACE_2, 4, 0, 0)"),
        ("widget.py", "S = 'font-weight: bold;'\n", "font-weight: bold"),
        ("widget.py", "S = \"font-family: 'Arial';\"\n", "font-family: 'Arial'"),
        ("Box.qml", "Rectangle { radius: 6 }\n", "radius: 6"),
    ],
)
def test_planted_literals_still_fail(
    tmp_path: pathlib.Path, filename: str, snippet: str, expected: str
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    header = "from PyQt6 import QtWidgets\n" if filename.endswith(".py") else ""
    (src / filename).write_text(header + snippet, encoding="utf-8")
    found = scan_tree(tmp_path)
    problems = compare_with_allowlist(found, {})
    assert len(problems) == 1
    assert expected in problems[0]
