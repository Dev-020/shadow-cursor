"""
Tests for middle-man artifacts: store, preview builder, opener, and migration 7 (#063 MM11).
"""

import ast
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import uuid

import pytest

from src.config import MiddlemanConfig, MIDDLEMAN_CONFIG
import src.middleman.artifacts as artifacts_module
from src.middleman.artifacts import (
    ArtifactRecord,
    ArtifactRefusal,
    ArtifactStore,
    build_preview,
    build_slug,
    extract_first_line,
    open_artifact,
)
import src.orchestration.ledger as ledger


# ---------------------------------------------------------------------------
# Qt-free boundary check
# ---------------------------------------------------------------------------


def test_artifacts_module_has_no_qt_imports():
    """src/middleman/artifacts.py must stay 100% Qt-free so it can run off-thread and headless."""
    source = Path(artifacts_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "PyQt6" not in imported
    assert "PyQt5" not in imported
    assert "PySide6" not in imported


# ---------------------------------------------------------------------------
# Names, slugs, and directory isolation
# ---------------------------------------------------------------------------


def test_build_slug_handles_awkward_titles():
    """Names: slugs from awkward titles; lowercase, alphanumeric + hyphens, <= 40 chars, 'document' if empty."""
    assert build_slug("") == "document"
    assert build_slug("   ") == "document"
    assert build_slug("!@#$%^&*()_+") == "document"
    assert build_slug(r"..\..\x") == "x"
    assert build_slug("CON") == "con"
    assert build_slug("a" * 500) == "a" * 40
    assert len(build_slug("a" * 500)) == 40
    assert build_slug("🎉 Happy Day 🎉") == "happy-day"
    assert build_slug("C:\\Windows\\System32\\calc.exe") == "c-windows-system32-calc-exe"
    assert build_slug("   Leading and Trailing   ") == "leading-and-trailing"
    assert build_slug("Multiple---Hyphens___Underscores") == "multiple-hyphens-underscores"


@pytest.mark.medium
def test_artifact_folder_always_under_artifacts_dir_and_no_collision(tmp_path):
    """The folder is always strictly under artifacts_dir; two artifacts with the same title never share a folder."""
    root = tmp_path / "artifacts"
    store = ArtifactStore(folder=root, runs_root=tmp_path)

    art1 = store.create("My Notes", "Content 1", exchange_id="ex1", session_id="s1")
    art2 = store.create("My Notes", "Content 2", exchange_id="ex2", session_id="s2")

    path1 = Path(art1.path)
    path2 = Path(art2.path)

    # Folders are strictly under root
    assert path1.parent.resolve().is_relative_to(root.resolve())
    assert path2.parent.resolve().is_relative_to(root.resolve())

    # Two artifacts with identical titles have separate folder paths (different id8)
    assert path1.parent != path2.parent
    assert art1.artifact_id != art2.artifact_id


# ---------------------------------------------------------------------------
# Versions, overwrites, and caps
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_create_and_update_versions_never_overwrites(tmp_path):
    """Versions: create then update gives v1 and v2; never overwrites v1."""
    root = tmp_path / "artifacts"
    store = ArtifactStore(folder=root, runs_root=tmp_path)

    v1_record = store.create("Derivation", "Initial derivation v1", exchange_id="ex1", session_id="s1")
    assert v1_record.version == 1
    assert v1_record.path.endswith("v1.md")
    v1_file = Path(v1_record.path)
    assert v1_file.exists()
    assert v1_file.read_text(encoding="utf-8") == "Initial derivation v1"

    v2_record = store.update(v1_record.artifact_id, "Updated derivation v2", exchange_id="ex2", session_id="s2")
    assert v2_record.version == 2
    assert v2_record.path.endswith("v2.md")
    v2_file = Path(v2_record.path)
    assert v2_file.exists()
    assert v2_file.read_text(encoding="utf-8") == "Updated derivation v2"

    # v1 is untouched
    assert v1_file.exists()
    assert v1_file.read_text(encoding="utf-8") == "Initial derivation v1"


@pytest.mark.medium
def test_update_unknown_id_is_refused(tmp_path):
    """An update of an unknown artifact id is refused."""
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path)
    with pytest.raises(ArtifactRefusal, match="Unknown artifact id"):
        store.update("unknown-123", "New text", exchange_id="ex1", session_id="s1")


@pytest.mark.medium
def test_version_cap_50_refuses_51st(tmp_path):
    """At most 50 versions per artifact; 51st version is refused."""
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path)
    rec = store.create("Test Doc", "v1", exchange_id="ex", session_id="s")

    # Manually update or fast-forward the version in ledger to 50
    with ledger.write_txn(tmp_path) as conn:
        conn.execute(
            "UPDATE artifacts SET version = 50 WHERE artifact_id = ?",
            (rec.artifact_id,),
        )

    with pytest.raises(ArtifactRefusal, match="maximum version limit"):
        store.update(rec.artifact_id, "v51 attempt", exchange_id="ex", session_id="s")


@pytest.mark.medium
def test_daily_cap_refuses_201st_create(tmp_path):
    """At most 200 artifacts created per day; the 201st is refused."""
    config = MiddlemanConfig(artifact_daily_cap=2)
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path, config=config)

    store.create("Doc 1", "Content 1", exchange_id="ex", session_id="s")
    store.create("Doc 2", "Content 2", exchange_id="ex", session_id="s")

    with pytest.raises(ArtifactRefusal, match="Daily limit"):
        store.create("Doc 3", "Content 3", exchange_id="ex", session_id="s")


@pytest.mark.medium
def test_title_and_content_caps_validation(tmp_path):
    """Title 1-120 chars, stripped, single line; content 1-200,000 chars."""
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path)

    # Empty title
    with pytest.raises(ArtifactRefusal):
        store.create("", "Content", exchange_id="ex", session_id="s")
    with pytest.raises(ArtifactRefusal):
        store.create("   ", "Content", exchange_id="ex", session_id="s")

    # Multiline title
    with pytest.raises(ArtifactRefusal, match="single line"):
        store.create("Title\nSecond Line", "Content", exchange_id="ex", session_id="s")
    with pytest.raises(ArtifactRefusal, match="single line"):
        store.create("Title\rCarriage", "Content", exchange_id="ex", session_id="s")

    # Title too long (> 120 chars)
    with pytest.raises(ArtifactRefusal, match="Title length"):
        store.create("A" * 121, "Content", exchange_id="ex", session_id="s")

    # Content empty
    with pytest.raises(ArtifactRefusal, match="Content length"):
        store.create("Valid Title", "", exchange_id="ex", session_id="s")

    # Content too long (> 200,000 chars)
    with pytest.raises(ArtifactRefusal, match="Content length"):
        store.create("Valid Title", "X" * 200_001, exchange_id="ex", session_id="s")


# ---------------------------------------------------------------------------
# Index, list, and get
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_index_rows_written_read_back_and_listed(tmp_path):
    """Rows written and read back; list newest first, latest version each."""
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path)

    doc1 = store.create("Doc 1", "# Header 1\nBody line 1", exchange_id="ex1", session_id="s1")
    assert doc1.first_line == "# Header 1"
    assert doc1.size == len("# Header 1\nBody line 1".encode("utf-8"))

    doc2 = store.create("Doc 2", "Just line 1 of doc 2", exchange_id="ex2", session_id="s2")
    doc1_v2 = store.update(doc1.artifact_id, "# Header 1 Updated\nNew body", exchange_id="ex3", session_id="s3")

    # get latest
    retrieved_latest = store.get(doc1.artifact_id)
    assert retrieved_latest is not None
    assert retrieved_latest.version == 2
    assert retrieved_latest.first_line == "# Header 1 Updated"

    # get specific version
    retrieved_v1 = store.get(doc1.artifact_id, version=1)
    assert retrieved_v1 is not None
    assert retrieved_v1.version == 1
    assert retrieved_v1.first_line == "# Header 1"

    # get unknown
    assert store.get("non-existent-id") is None
    assert store.get(doc1.artifact_id, version=99) is None

    # list: newest first, latest version of each artifact
    listing = store.list(limit=20)
    assert len(listing) == 2
    # doc1_v2 was updated last, so it's first
    assert listing[0].artifact_id == doc1.artifact_id
    assert listing[0].version == 2
    assert listing[1].artifact_id == doc2.artifact_id
    assert listing[1].version == 1


# ---------------------------------------------------------------------------
# Migration 7
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_migration_6_to_7_preserves_data_and_fresh_db_has_artifacts(tmp_path, monkeypatch):
    """A version-6 database walks to 7 with the new table; a brand-new database reaches version 7."""
    # 1. Fresh database reaches version 7
    fresh_path = tmp_path / "fresh"
    ledger.open_database(fresh_path)
    conn = sqlite3.connect(str(ledger.db_path(fresh_path)))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7 == ledger._SCHEMA_VERSION
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "artifacts" in tables
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {"idx_artifacts_artifact_id", "idx_artifacts_created_at"} <= indexes
    finally:
        conn.close()
    ledger.close_connections(fresh_path)

    # 2. Migration from genuine v6 database
    v6_path = tmp_path / "v6_upgrade"
    monkeypatch.setattr(ledger, "_SCHEMA_VERSION", 6)
    run = ledger.open_run("test v6 upgrade", runs_root=v6_path)
    task = ledger.open_task(run.run_id, "v6 task", runs_root=v6_path)
    ledger.close_connections(v6_path)

    raw_conn = sqlite3.connect(str(ledger.db_path(v6_path)))
    try:
        assert raw_conn.execute("PRAGMA user_version").fetchone()[0] == 6
        tables_v6 = {
            r[0] for r in raw_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "artifacts" not in tables_v6
    finally:
        raw_conn.close()

    # Reopen under schema 7
    monkeypatch.undo()
    assert ledger._SCHEMA_VERSION == 7

    ledger.open_database(v6_path)
    raw_conn = sqlite3.connect(str(ledger.db_path(v6_path)))
    try:
        assert raw_conn.execute("PRAGMA user_version").fetchone()[0] == 7
        tables_v7 = {
            r[0] for r in raw_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "artifacts" in tables_v7
    finally:
        raw_conn.close()

    # Existing run and task survived untouched
    assert ledger.get_run(run.run_id, runs_root=v6_path).goal == "test v6 upgrade"
    assert ledger.get_task(run.run_id, task.id, runs_root=v6_path).title == "v6 task"


# ---------------------------------------------------------------------------
# Preview builder (Decision 5)
# ---------------------------------------------------------------------------


def test_build_preview_math_backslashes_doubled():
    r"""Backslashes doubled inside inline and display math, with \,, \\ and \{ as probe cases."""
    # Inline math
    assert build_preview(r"Formula $\int f(x)\,dx$ is standard.") == r"Formula $\\int f(x)\\,dx$ is standard."
    assert build_preview(r"Set $\{x \in X\}$") == r"Set $\\{x \\in X\\}$"

    # Display math
    assert build_preview(r"\[\int_0^1 f(x)\,dx\]") == r"\\[\\int_0^1 f(x)\\,dx\\]"
    aligned = "$$\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}$$"
    assert build_preview(aligned) == aligned.replace("\\", "\\\\")


def test_build_preview_dollar_signs_outside_math():
    """$5 and $10 outside math becomes \\$5 and \\$10."""
    assert build_preview("Costs $5 and $10 today.") == r"Costs \\$5 and \\$10 today."
    assert build_preview("Range: $5-$10.") == r"Range: \\$5-\\$10."


def test_build_preview_fenced_code_untouched():
    """Fenced code blocks (backticks and tildes) are left exactly as they are."""
    fenced_backticks = "```python\ndef calc():\n    return '$5 and <script>'\n```"
    assert build_preview(fenced_backticks) == fenced_backticks

    fenced_tildes = "~~~markdown\n$5 and \\int inside tildes\n~~~"
    assert build_preview(fenced_tildes) == fenced_tildes


def test_build_preview_inline_code_is_not_special():
    """An inline code span gets the same escaping as any other text (QuickLook parsing is not guessed)."""
    inline = "`$5 and <script>alert(1)</script> and $\\int x$`"
    assert build_preview(inline) == r"`\\$5 and \<script>alert(1)\</script> and $\\int x$`"
    assert build_preview("`a<b>`") == r"`a\<b>`"
    assert build_preview("`![x](y)`") == r"`!\[x](y)`"


def test_build_preview_html_tags_escaped():
    """<script>, <img src=...> and <iframe> are escaped to \\< outside math and code."""
    assert build_preview("<script>alert(1)</script>") == r"\<script>alert(1)\</script>"
    assert build_preview('<img src="https://example.com/pic.png">') == r'\<img src="https://example.com/pic.png">'
    assert build_preview('<iframe src="evil.com"></iframe>') == r'\<iframe src="evil.com">\</iframe>'


def test_build_preview_images_cannot_start_and_links_kept():
    r"""Every ![ becomes !\[ so no image can start; links stay unchanged."""
    assert build_preview("![alt](https://example.com/x.png)") == r"!\[alt](https://example.com/x.png)"
    assert build_preview("![chart][ref]") == r"!\[chart][ref]"
    assert build_preview(r"\![x](y)") == r"\!\[x](y)"
    assert build_preview("[link to site](https://example.com)") == "[link to site](https://example.com)"


def test_build_preview_plain_text_unchanged():
    """Text with none of these is unchanged."""
    plain = "This is a simple document with normal text, words, and sentences."
    assert build_preview(plain) == plain
    assert build_preview("") == ""


def test_build_preview_math_inside_code_block_left_alone():
    """A math span inside a code block is left alone."""
    doc = r"""Here is code:
```python
formula = "$x^2 + y^2 = z^2$"
display = r"\int_0^1 f(x)\,dx"
```
And here is real math: $x^2 + y^2 = z^2$ and $5 price."""
    expected = r"""Here is code:
```python
formula = "$x^2 + y^2 = z^2$"
display = r"\int_0^1 f(x)\,dx"
```
And here is real math: $x^2 + y^2 = z^2$ and \\$5 price."""
    assert build_preview(doc) == expected


def test_build_preview_escaped_backtick_never_opens_code_span():
    """An escaped backtick is a literal backtick: the tag after it is not inside a code span."""
    out = build_preview(r"Text \`<img src=https://example.com/x.png>` more")
    assert "<img" not in out.replace(r"\<", "")
    assert out == r"Text \`\<img src=https://example.com/x.png>` more"


def test_build_preview_both_backticks_escaped_is_not_code():
    out = build_preview(r"\`<script>alert(1)</script>\` and <b>x</b>")
    assert "<" not in out.replace(r"\<", "")
    assert out.count(r"\<") == 4


def test_build_preview_escaped_dollars_come_out_as_double_backslash_dollar():
    assert build_preview(r"\$5 and \$10") == r"\\$5 and \\$10"


def test_build_preview_escaped_less_than_stays_escaped():
    out = build_preview(r"\<b>bold</b>")
    assert "<" not in out.replace(r"\<", "")
    assert out == r"\<b>bold\</b>"


def test_build_preview_text_after_escaped_backtick_is_escaped_like_any_other():
    """A real code span after an escaped backtick is not special either: its < is escaped."""
    assert build_preview(r"\` then `<b>` here") == r"\` then `\<b>` here"


def test_build_preview_backslash_before_non_punctuation_unchanged():
    src = "a \\b \\1 \\ c \\"
    assert build_preview(src) == src


def test_build_preview_unmatched_backtick_run_never_pairs_part_of_itself():
    """A run of two backticks with no closing pair is literal: its second backtick opens nothing."""
    out = build_preview("``<b>`")
    assert out == r"``\<b>`"


def test_build_preview_image_alt_text_has_no_raw_tag():
    assert build_preview("![<img src=x>](http://evil.com/x.png)") == r"!\[\<img src=x>](http://evil.com/x.png)"
    assert build_preview("![a <b>][ref]") == r"!\[a \<b>][ref]"
    assert build_preview("![chart](x.png)") == r"!\[chart](x.png)"


def test_build_preview_math_span_with_image_start_and_tag():
    r"""Inside a math span: < as \lt, ![ as !\[ (then every backslash doubled)."""
    assert build_preview("$![a](b)$ <i>") == r"$!\\[a](b)$ \<i>"
    assert build_preview(r"$a < b$") == r"$a \\lt b$"


def test_build_preview_mermaid_fence_info_string_becomes_text():
    """A fence whose info string starts with mermaid (any case) shows its source, not a diagram."""
    assert build_preview("```mermaid\ngraph TD; A-->B\n```") == "```text\ngraph TD; A-->B\n```"
    assert build_preview("~~~ Mermaid-js\r\nx <b>\r\n~~~\r\n") == "~~~ text\r\nx <b>\r\n~~~\r\n"
    assert build_preview("  ```MERMAID extra\n<b>\n```\n<i>") == "  ```text\n<b>\n```\n\\<i>"
    # Other languages, and a plain fence, are left exactly as they are.
    for src in ("```python\nx\n```", "```\nx\n```", "```text\nx\n```", "```notmermaid\nx\n```"):
        assert build_preview(src) == src
    # Unclosed mermaid fence at the end of the text.
    assert build_preview("```mermaid\n<b>") == "```text\n<b>"


def _outside_fenced_code(text: str):
    """Independent scanner (no regex, not build_preview's logic): yields (position, character) for every
    character of `text` that is outside a fenced code block, reading it line by line.

    A fence opens on a line indented at most 3 spaces that starts with three or more backticks or
    tildes (a backtick fence's rest of the line has no backtick). It closes on a line indented at
    most 3 spaces made of the same character, at least as many times, and then only whitespace.
    An unclosed fence runs to the end of the text. The opening and closing lines are inside it.
    """
    import re

    pos = 0
    fence_char = ""
    fence_len = 0
    for line in re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+", text):
        body = line.rstrip("\r\n")
        indent = len(body) - len(body.lstrip(" "))
        rest = body[indent:]
        run = len(rest) - len(rest.lstrip(rest[:1])) if rest[:1] in ("`", "~") else 0
        inside = False
        if fence_char:
            inside = True
            if indent <= 3 and rest[:1] == fence_char and run >= fence_len and not rest[run:].strip(" \t"):
                fence_char = ""
        elif indent <= 3 and run >= 3 and not (rest[0] == "`" and "`" in rest[run:]):
            fence_char, fence_len = rest[0], run
            inside = True
        if not inside:
            for i, ch in enumerate(line):
                yield pos + i, ch
        pos += len(line)


def _raw_markup_outside_fences(text: str) -> list[int]:
    """Positions of an unescaped '<' or of the start of '![' outside fenced code blocks."""
    chars = dict(_outside_fenced_code(text))
    bad = []
    for at, ch in chars.items():
        if ch == "<":
            bs = 0
            p = at - 1
            while chars.get(p) == "\\":
                bs += 1
                p -= 1
            if bs % 2 == 0:
                bad.append(at)
        elif ch == "!" and chars.get(at + 1) == "[":
            bad.append(at)
    return bad


HOSTILE_PREVIEW_INPUTS = [
    r"Text \`<img src=https://example.com/x.png>` more",
    r"\`<script>alert(1)</script>\`",
    r"\\`<b>x</b>`",
    r"\\\`<b>x</b>`",
    r"\$5 and \$10 <i>x</i>",
    r"\<b>x</b>",
    r"\` then `<b>` here <u>",
    "``a`<img src=x>``` <b>",
    "`a``<img src=x>`` <b>",
    "```<img src=x>``",
    "`<img src=x>",
    "<img src=x>`",
    "\\`<img>\\",
    "<img>\\",
    "\\",
    "$\\`<img>`$ <b>",
    "$$ <script> $$ \\` <b>` <i>",
    "\\( <object> \\) \\` <b>`",
    "\\[ <iframe> \\] \\`<b>`",
    "![a](<http://evil.com/x.png>) \\`<img>`",
    "![\\`<img src=x>`](http://evil.com/x.png)",
    "\\![x](<y>) <b>",
    "\\``<img>``",
    "\\```\n<img src=x>\n```",
    "```\n<img src=x>\n```\n\\`<img>`",
    "~~~\n<b>\n~~~\n<b>",
    "\\`\\`\\`<img>\\`\\`\\`",
    "a\\\n`<b>\\`<i>`",
    "`\\`<img>`",
    "\\<\\<\\<img>",
    "<<<>>>\\",
    "``<b>`",
    "`<b>``",
    "```<b>`` <i>`",
    "![<img src=x>](http://evil.com/x.png)",
    "![a <b>][ref]",
    "![a`](u) `<b>`",
    # the two corners the escaping used to guess wrong
    "$a`b$ and `<img src=x>`",
    "`a\n\n<img src=x>`",
    # the new rule
    "`a<b>`",
    "`![x](http://evil.com/x.png)`",
    "$x`y$ <b> `z`",
    "text <b>\n```\n<b>\nnever closed <img src=x>",
    "<u>\n~~~\n<b>\n```\n<i>\n",
    "<u>\n```mermaid\n<b>\ngraph TD; A[<img src=x>]\n```\n<i>",
    "<u>\n```\r\n<b>\r\n```\r\n<i>\r\n",
    "<u>\n    ```\n<b>\n    ```\n<i>",
]


@pytest.mark.parametrize("source", HOSTILE_PREVIEW_INPUTS)
def test_build_preview_no_raw_less_than_or_image_start_outside_fences(source):
    out = build_preview(source)
    assert _raw_markup_outside_fences(out) == [], out


def test_build_preview_unclosed_and_mismatched_fences_stay_fences():
    # An unclosed fence runs to the end: its content is left as it is.
    assert build_preview("a <b>\n```\n<b>") == r"a \<b>" + "\n```\n<b>"
    # A ~~~ fence is not closed by ``` : the later < is still inside it.
    assert build_preview("<u>\n~~~\n<b>\n```\n<i>\n") == r"\<u>" + "\n~~~\n<b>\n```\n<i>\n"
    # A fence indented four spaces is not a fence.
    assert build_preview("    ```\n<b>") == "    ```\n\\<b>"


def test_build_preview_probe_5_and_6_formulas_and_dollars_unchanged():
    """Formulas, < in math and dollars come out as before (the user's probes 5 and 6)."""
    assert build_preview(r"If $a < b$ then $\int_0^1 f(x)\,dx$ holds.") == (
        r"If $a \\lt b$ then $\\int_0^1 f(x)\\,dx$ holds."
    )
    assert build_preview(r"\[x < y\] and $$a<b$$") == r"\\[x \\lt y\\] and $$a\\lt b$$"
    assert build_preview(r"It costs \$5 and $6, not $x<y$.") == r"It costs \\$5 and \\$6, not $x\\lt y$."


def test_build_preview_math_lt_before_letter_has_space():
    """< followed by a letter inside math becomes \\lt  so LaTeX does not merge tokens."""
    assert build_preview("$a<b$") == r"$a\\lt b$"
    assert build_preview("$x<y$") == r"$x\\lt y$"
    assert build_preview("$$i<n$$") == r"$$i\\lt n$$"
    assert build_preview("$a < b$") == r"$a \\lt b$"


def test_build_preview_random_token_strings_leave_no_raw_markup_outside_fences():
    import random
    import time

    tokens = [
        "`", "``", "```", "~~~", "~", "\n", "\r\n", "\n\n", "\\", "\\\\", "$", "$$", "<", "<b>",
        "<img src=x>", "![", "!", "](x)", "[", "]", "(", ")", "\\(", "\\)", "\\[", "\\]", "a", " ",
        "  ", "    ", "mermaid", "> ", "- ", "&lt;",
    ]
    rng = random.Random(20261008)
    started = time.perf_counter()
    for _ in range(20000):
        source = "".join(rng.choice(tokens) for _ in range(rng.randint(1, 14)))
        out = build_preview(source)
        assert _raw_markup_outside_fences(out) == [], (source, out)
    assert time.perf_counter() - started < 2.0


def test_build_preview_fence_corners_and_html_entities():
    import html

    # 1. Line breaks Markdown doesn't count (\x0c, \u2028, etc.)
    out_ff = build_preview("x\x0c```\n<b>\n```")
    assert r"\<b>" in html.unescape(out_ff)

    # 2. Fence inside a list item that closes implicitly
    out_list = build_preview("1. a\n   ```\n<b>\n```")
    assert r"\<b>" in html.unescape(out_list)

    # 3. '<' in a fence's info string
    out_info = build_preview("~~~<img src=x>\nhi\n~~~")
    assert "<img" not in out_info.replace(r"\<", "")

    # 4. Entities outside formulas: '&' -> '&amp;', '<' -> '\<'
    out_ent = build_preview("&lt;b> and &#60;i> and a & b")
    assert out_ent == r"&amp;lt;b> and &amp;#60;i> and a &amp; b"
    assert html.unescape(out_ent) == "&lt;b> and &#60;i> and a & b"

    # 5. Entities & '<' inside formulas: '<' -> '\lt' (then doubled), '&...;' neutralised, bare '&' kept
    out_math = build_preview(r"$a < b$ and $&lt;b>$ and $$\begin{aligned} a &= b \end{aligned}$$")
    assert r"\\lt" in out_math
    assert "&amp;lt;" in out_math
    assert "a &= b" in out_math
    assert _unescaped_lt_outside_fences(html.unescape(out_math)) == []


def _unescaped_lt_outside_fences(text: str) -> list[int]:
    """Positions of '<' outside fenced code blocks not preceded by an odd number of backslashes."""
    chars = dict(_outside_fenced_code(text))
    bad = []
    for at, ch in chars.items():
        if ch == "<":
            bs = 0
            p = at - 1
            while chars.get(p) == "\\":
                bs += 1
                p -= 1
            if bs % 2 == 0:
                bad.append(at)
    return bad


def test_build_preview_property_no_unescaped_lt_after_entity_decode():
    import html
    import random

    adversarial_cases = [
        "$&lt b>$",
        "$&LT/b>$",
        "$&#60img src=x>$",
        "$&#x3c/script>$",
        "1. a\n\n   ```\n<b>\n```",
        "1. a\nlazy\n   ```\n<b>\n```",
        "- ```\n  x\n  ```\n  <img src=x>",
        "1. ```\n   x\n   ```\n   <script>alert(1)</script>",
        "> a\n ```\n<b>\n```",
        "```\n&#96;&#96;&#96;\n<img src=x>\n```",
        "```\n&#x60;&#x60;&#x60;\n<script>alert(1)</script>\n```",
        "```\n&grave;&grave;&grave;\n<b>evil</b>\n```",
        "~~~\n&#126;&#126;&#126;\n<img src=x>\n~~~",
        "~~~\\<img src=x>\nhi\n~~~",
        "```\\<img src=x>\nhi\n```",
    ]
    for source in adversarial_cases:
        out = build_preview(source)
        decoded = html.unescape(out)
        assert _unescaped_lt_outside_fences(decoded) == [], (source, out, decoded)

    tokens = [
        "`", "```", "~~~", "\n", "\r\n", "\r", "\x0c", "\\", "$", "$$", "<", "<b>",
        "<img src=x>", "![", "&", "&lt;", "&lt", "&#60;", "&#60", "&#x3c;", "&#x3c",
        "&amp;", "&#96;", "&#126;", "1. a\n   ", "- ```\n", "> ", " ", "a",
    ]
    rng = random.Random(20261203)
    for _ in range(5000):
        source = "".join(rng.choice(tokens) for _ in range(rng.randint(1, 16)))
        out = build_preview(source)
        decoded = html.unescape(out)
        assert _unescaped_lt_outside_fences(decoded) == [], (source, out, decoded)


def test_build_preview_commonmark_renderer_no_live_html_or_images():
    """Real CommonMark renderer (with html=True) never receives live HTML, images, or mermaid fences."""
    import html
    import random
    import re
    import time
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": True})
    live_html_re = re.compile(
        r"<(?:x-evil|img\b|script\b|svg\b|iframe\b|object\b|b\b|i\b|u\b|!--|\?)",
        re.IGNORECASE,
    )

    def _assert_safe(src: str) -> None:
        out = build_preview(src)
        rendered = md.render(html.unescape(out))
        assert not live_html_re.search(rendered), (src, out, rendered)
        assert "language-mermaid" not in rendered, (src, out, rendered)

    # Fix-review probe_01 sections 2, 3, and 6
    fix_review_cases = [
        # Section 2: phase-inversion via untrusted container/indented fences
        "> ```\n> ```\n```\n```\n<img src=x>",
        "> ```\n> code\n\n```\n```\n<img src=x>",
        "- ```\n  code\n- next\n```\n```\n<img src=x>",
        "   - ```\n     x\n     ```\n```\n```\n<img src=x>",
        "1. a\n\n   ```\n   code\n1. b\n```\n```\n<img src=x>",
        "- a\n  ```\n  code\noutside\n```\n```\n<img src=x>",
        "1. ```\n```\t\n~~~\n<x-evil>\n````\n![a](http://evil/x.png)",
        # Section 3: _FENCE_END whitespace desync
        "```\ncode\n```\u00a0\n```\n<img src=x>",
        "```\ncode\n```\x0c\n```\n<img src=x>",
        "```\ncode\n```\x0b\n```\n<img src=x>",
        "```\ncode\n```\u3000\n```\n<img src=x>",
        # Section 6: fence info strings
        "```\\<img src=x>\nhi\n```",
        "```\\\\<img src=x>\nhi\n```",
        "```\\\\\\<img src=x>\nhi\n```",
        "```$a<b$\nhi\n```",
        "```&#109;ermaid\ngraph TD; A-->B\n```",
        "```&#x6d;ermaid\ngraph TD; A-->B\n```",
        "10. a\n\n    ```mermaid\n    graph TD\n    ```",
    ]
    # First-review probe_01 cases
    first_review_cases = [
        "x\r```\n<b>\n```",
        "x\x0b```\n<b>\n```",
        "x\x0c```\n<b>\n```",
        "x\u0085```\n<b>\n```",
        "x\u2028```\n<b>\n```",
        "x\u2029```\n<b>\n```",
        "&lt;script&gt;",
        "&#60;b>",
        "&#x3c;b>",
        "&lt b>",
        "&lt/b>",
        "&#60b>",
        "$a < b$",
        "$&lt;b>$",
        "$&#60;b>$",
        "$&#x3c;b>$",
        "$&lt b>$",
        "$&LT/b>$",
        "$&#60img src=x>$",
        "$&#x3c/script>$",
        r"\<b>",
        r"\\<b>",
        r"\\\<b>",
        r"\\\\<b>",
        r"\$<b>",
        r"\!<b>",
        "~~~<img src=x>\nhi\n~~~",
        "```<script>alert(1)</script>\nhi\n```",
        "~~~\\<img src=x>\nhi\n~~~",
        "```\\<img src=x>\nhi\n```",
        "~~~&lt;img src=x>\nhi\n~~~",
        "1. a\n\n   ```\n<b>\n```",
        "1. a\nlazy\n   ```\n<b>\n```",
        "- ```\n  x\n  ```\n  <img src=x>",
        "1. ```\n   x\n   ```\n   <script>alert(1)</script>",
        "> a\n ```\n<b>\n```",
        "![<img src=x>](http://evil.com/x.png)",
        "![x](<http://evil.com/x.png>)",
        "$a<b$\n![a](http://evil.com/x.png)",
        "```\n&#96;&#96;&#96;\n<img src=x>\n```",
        "```\n&#x60;&#x60;&#x60;\n<script>alert(1)</script>\n```",
        "```\n&grave;&grave;&grave;\n<b>evil</b>\n```",
        "~~~\n&#126;&#126;&#126;\n<img src=x>\n~~~",
    ]
    for src in fix_review_cases + first_review_cases + HOSTILE_PREVIEW_INPUTS:
        _assert_safe(src)

    line_templates = [
        "```", "````", "~~~", "~~~~", " ```", "  ```", "   ```", "    ```",
        "```\t", "```\x0c", "```\x0b", "```\u00a0", "```\u3000",
        "```python", "```\\<x-evil>", "```&#109;ermaid", "```mermaid",
        "- ```", "1. ```", "10. a", "> ```", "> - ```", "   - ```", "     ```",
        "\t```", "\t```mermaid", "\t~~~mermaid", " \t```mermaid", "  \t```&#109;ermaid",
        "    - ```", "    - ```mermaid", "    > ```", "    > ```mermaid", "\t- ```mermaid",
        "- a", "1. a", "> a", "", "text", "<x-evil>", "  <x-evil>",
        "<img src=x>", "&lt;script&gt;", "&#60;b>", "$&lt b>$", "![a](u)",
    ]
    rng = random.Random(20261203)
    started = time.perf_counter()
    for _ in range(2500):
        src = "\n".join(rng.choice(line_templates) for _ in range(rng.randint(3, 8)))
        _assert_safe(src)
    assert time.perf_counter() - started < 3.0


def test_build_preview_container_mermaid_cases_no_language_mermaid():
    """Tab-indented and 4+-space-nested container mermaid fences never render as language-mermaid."""
    import html
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": True})
    cases = [
        "- a\n\n\t```mermaid\n\tgraph TD\n\t```",
        "10. a\n\n\t```mermaid\n\tgraph TD\n\t```",
        "- a\n\n \t```mermaid\n \tgraph TD\n \t```",
        "10. a\n\n  \t```mermaid\n  \tgraph TD\n  \t```",
        "- a\n\n\t- ```mermaid\n\t  graph TD\n\t  ```",
        "10. a\n\n    - ```mermaid\n      graph TD\n      ```",
        "10. a\n\n    > ```mermaid\n    > graph TD\n    > ```",
    ]
    for src in cases:
        out = build_preview(src)
        rendered = md.render(html.unescape(out))
        assert "language-mermaid" not in rendered, (src, out, rendered)


@pytest.mark.medium
def test_build_preview_container_regex_linear_speed():
    """Nested container/whitespace prefixes finish in linear time (no exponential ReDoS)."""
    import sys

    script = """
import time
from src.middleman.artifacts import build_preview

cases = [
    ">   " * 25 + "x",
    "-   " * 25 + "x",
    ("> - 1. " * 1143)[:8000],
]
for src in cases:
    started = time.perf_counter()
    out = build_preview(src)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.5, f"build_preview took {elapsed:.3f}s on len={len(src)}"
    assert out.endswith("x") or len(out) >= 8000
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.medium
def test_write_preview_file(tmp_path):
    """ArtifactStore.write_preview writes .preview/v<N>.md."""
    store = ArtifactStore(folder=tmp_path / "artifacts", runs_root=tmp_path)
    rec = store.create("Sample", "Costs $5 and formula $\\int x\\,dx$.", exchange_id="ex", session_id="s")

    preview_path = store.write_preview(rec.artifact_id, version=1)
    assert preview_path.exists()
    assert preview_path.parent.name == ".preview"
    assert preview_path.name == "v1.md"
    content = preview_path.read_text(encoding="utf-8")
    assert r"\\$5" in content
    assert r"$\\int x\\,dx$" in content


# ---------------------------------------------------------------------------
# Opener (Decision 6)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_open_artifact_quicklook_success(monkeypatch, tmp_path):
    """Command found and exits 0 -> 'quicklook'; command list is exactly [resolved, path] with CREATE_NO_WINDOW and no shell."""
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "artifacts_dir", str(tmp_path))
    doc_path = tmp_path / "v1.md"
    doc_path.write_text("content", encoding="utf-8")

    fake_resolved = r"C:\tools\ql.cmd"
    monkeypatch.setattr(artifacts_module.shutil, "which", lambda cmd: fake_resolved)

    recorded_calls = []

    class FakeProc:
        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, shell=False, creationflags=0):
        recorded_calls.append({"cmd": cmd, "shell": shell, "creationflags": creationflags})
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = open_artifact(doc_path, quicklook_command="ql")

    assert result["status"] == "quicklook"
    assert result["path"] == str(doc_path)
    assert len(recorded_calls) == 1
    call = recorded_calls[0]
    assert call["cmd"] == [fake_resolved, str(doc_path)]
    assert call["shell"] is False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert call["creationflags"] == flags


def _setup_open_doc(monkeypatch, tmp_path, which_result=None):
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "artifacts_dir", str(tmp_path))
    doc_path = tmp_path / "v1.md"
    doc_path.write_text("content", encoding="utf-8")
    monkeypatch.setattr(artifacts_module.shutil, "which", lambda cmd: which_result)
    opened = []
    monkeypatch.setattr(os, "startfile", lambda p: opened.append(p), raising=False)
    return doc_path, opened


@pytest.mark.medium
def test_open_artifact_command_not_found_falls_back_to_default_app(monkeypatch, tmp_path):
    """Command not found -> falls back to os.startfile on the source -> 'default_app'."""
    doc_path, opened = _setup_open_doc(monkeypatch, tmp_path, which_result=None)
    result = open_artifact(doc_path)
    assert result["status"] == "default_app"
    assert result["path"] == str(doc_path)
    assert opened == [str(doc_path)]


@pytest.mark.medium
def test_open_artifact_preview_resolves_to_source_file_on_fallback(monkeypatch, tmp_path):
    """When path is a .preview/v1.md file, fallback opens the underlying v1.md source."""
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "artifacts_dir", str(tmp_path))
    doc_folder = tmp_path / "art-1"
    doc_folder.mkdir()
    preview_folder = doc_folder / ".preview"
    preview_folder.mkdir()

    source_file = doc_folder / "v1.md"
    source_file.write_text("source", encoding="utf-8")
    preview_file = preview_folder / "v1.md"
    preview_file.write_text("preview", encoding="utf-8")

    monkeypatch.setattr(artifacts_module.shutil, "which", lambda cmd: None)

    opened = []
    monkeypatch.setattr(os, "startfile", lambda p: opened.append(p), raising=False)

    result = open_artifact(preview_file)
    assert result["status"] == "default_app"
    assert result["path"] == str(source_file)
    assert opened == [str(source_file)]


@pytest.mark.medium
def test_open_artifact_nonzero_exit_falls_back_to_default_app(monkeypatch, tmp_path):
    """Quicklook exiting non-zero -> falls back to os.startfile -> 'default_app'."""
    doc_path, opened = _setup_open_doc(monkeypatch, tmp_path, which_result=r"C:\tools\ql.cmd")

    class FailingProc:
        def wait(self, timeout=None):
            return 1

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, shell=False, creationflags=0: FailingProc())

    result = open_artifact(doc_path)
    assert result["status"] == "default_app"
    assert result["path"] == str(doc_path)
    assert opened == [str(doc_path)]


@pytest.mark.medium
def test_open_artifact_failing_both_returns_failed_and_never_raises(monkeypatch, tmp_path):
    """When both quicklook and startfile fail, returns 'failed' with reason, never raising."""
    monkeypatch.setattr(MIDDLEMAN_CONFIG, "artifacts_dir", str(tmp_path))
    doc_path = tmp_path / "v1.md"
    doc_path.write_text("content", encoding="utf-8")

    monkeypatch.setattr(artifacts_module.shutil, "which", lambda cmd: None)

    def failing_startfile(p):
        raise OSError("WinError 1155: No application is associated with the specified file")

    monkeypatch.setattr(os, "startfile", failing_startfile, raising=False)

    result = open_artifact(doc_path)
    assert result["status"] == "failed"
    assert result["path"] == str(doc_path)
    assert "No application is associated" in result["reason"]


@pytest.mark.medium
def test_open_artifact_rejects_outside_path(tmp_path):
    """open_artifact validates containment and returns failed without launching subprocess."""
    outside_file = tmp_path / "other" / "doc.md"
    outside_file.parent.mkdir()
    outside_file.write_text("hello", encoding="utf-8")

    allowed_dir = tmp_path / "artifacts"
    allowed_dir.mkdir()

    result = open_artifact(outside_file, artifacts_dir=allowed_dir)
    assert result["status"] == "failed"
    assert result["reason"] == "Path is not an app-made artifact path"


@pytest.mark.medium
def test_open_artifact_rejects_non_md_and_non_png_file(tmp_path):
    """open_artifact validates that only .md and .png files can be opened."""
    bad_file = tmp_path / "script.bat"
    bad_file.write_text("echo evil", encoding="utf-8")

    result = open_artifact(bad_file, artifacts_dir=tmp_path)
    assert result["status"] == "failed"
    assert result["reason"] == "Path is not an app-made artifact path"

    json_file = tmp_path / "v1.json"
    json_file.write_text('{"spec": 1}', encoding="utf-8")
    res_json = open_artifact(json_file, artifacts_dir=tmp_path)
    assert res_json["status"] == "failed"
    assert res_json["reason"] == "Path is not an app-made artifact path"


@pytest.mark.medium
def test_open_artifact_accepts_png_inside_artifacts_dir(monkeypatch, tmp_path):
    """open_artifact accepts a .png file within the artifacts directory (#063 MM12)."""
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    png_file = art_dir / "v1.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-data")

    # 1. QuickLook success path
    monkeypatch.setattr("shutil.which", lambda cmd: "C:/fake/ql.exe")
    class FakeProc:
        def wait(self, timeout=None):
            return 0
    monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: FakeProc())

    res_ql = open_artifact(png_file, artifacts_dir=art_dir, quicklook_command="ql")
    assert res_ql["status"] == "quicklook"
    assert res_ql["path"] == str(png_file)

    # 2. Fallback to default app path
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    opened = []
    monkeypatch.setattr("os.startfile", lambda p: opened.append(p), raising=False)

    res_def = open_artifact(png_file, artifacts_dir=art_dir)
    assert res_def["status"] == "default_app"
    assert res_def["path"] == str(png_file)
    assert opened == [str(png_file)]


@pytest.mark.medium
def test_open_artifact_rejects_png_outside_artifacts_dir(tmp_path):
    """open_artifact rejects a .png file that resolves outside artifacts_dir (#063 MM12)."""
    outside = tmp_path / "other" / "v1.png"
    outside.parent.mkdir()
    outside.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-data")

    allowed_dir = tmp_path / "artifacts"
    allowed_dir.mkdir()

    res = open_artifact(outside, artifacts_dir=allowed_dir)
    assert res["status"] == "failed"
    assert res["reason"] == "Path is not an app-made artifact path"


# ---- #063 MM12: figure artifacts in ArtifactStore -------------------------------------------


def _fake_draw(spec, png_path, thumb_path):
    with open(png_path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\nfake-figure-png")
    with open(thumb_path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\nfake-thumb-png")
    return {"ok": True}


@pytest.mark.medium
def test_create_and_update_figure_files_and_record(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    spec1 = {"x": {"min": -10, "max": 10}, "functions": [{"expr": "sin(x)"}]}
    rec1 = store.create_figure("Sine Wave", spec1, exchange_id="ex-1", session_id="s-1", _drawer=_fake_draw)

    assert rec1.kind == "figure"
    assert rec1.version == 1
    assert rec1.title == "Sine Wave"
    assert rec1.first_line == "Sine Wave"
    assert Path(rec1.path).exists()
    assert rec1.path.endswith("v1.png")

    folder = Path(rec1.path).parent
    assert (folder / "v1.png").exists()
    assert (folder / "v1.thumb.png").exists()
    assert (folder / "v1.json").exists()
    assert json.loads((folder / "v1.json").read_text(encoding="utf-8")) == spec1

    # Update figure to v2
    spec2 = {"x": {"min": -5, "max": 5}, "functions": [{"expr": "cos(x)"}]}
    rec2 = store.update_figure(rec1.artifact_id, spec2, exchange_id="ex-2", session_id="s-1", _drawer=_fake_draw)

    assert rec2.kind == "figure"
    assert rec2.version == 2
    assert rec2.title == "Sine Wave"
    assert rec2.path.endswith("v2.png")
    assert (folder / "v2.png").exists()
    assert (folder / "v2.thumb.png").exists()
    assert (folder / "v2.json").exists()
    assert json.loads((folder / "v2.json").read_text(encoding="utf-8")) == spec2

    # Listing returns latest version with kind
    items = store.list()
    assert len(items) == 1
    assert items[0].artifact_id == rec1.artifact_id
    assert items[0].version == 2
    assert items[0].kind == "figure"

    # Get by id and version
    got_latest = store.get(rec1.artifact_id)
    assert got_latest is not None and got_latest.version == 2 and got_latest.kind == "figure"
    got_v1 = store.get(rec1.artifact_id, version=1)
    assert got_v1 is not None and got_v1.version == 1 and got_v1.kind == "figure"


@pytest.mark.medium
def test_create_figure_failed_drawing_writes_no_files_and_no_ledger(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)

    def failing_draw(spec, png_path, thumb_path):
        return {"ok": False, "field": "drawing", "reason": "Matplotlib subprocess exited 1"}

    spec = {"x": {"min": 0, "max": 1}, "functions": [{"expr": "x"}]}
    with pytest.raises(ArtifactRefusal) as exc:
        store.create_figure("Fail", spec, exchange_id="ex-1", session_id="s-1", _drawer=failing_draw)
    assert "drawing: Matplotlib subprocess exited 1" in str(exc.value)

    # Check artifacts dir has no leftover files
    assert list(store.folder.glob("**/*.*")) == []
    assert store.list() == []


@pytest.mark.medium
def test_figure_and_document_mutual_exclusion(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    doc = store.create("My Doc", "# Hello", exchange_id="ex-1", session_id="s-1")
    spec = {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}
    fig = store.create_figure("My Fig", spec, exchange_id="ex-2", session_id="s-1", _drawer=_fake_draw)

    # Updating figure with update() must refuse
    with pytest.raises(ArtifactRefusal) as exc1:
        store.update(fig.artifact_id, "# New Text", exchange_id="ex-3", session_id="s-1")
    assert "use update_figure instead" in str(exc1.value)

    # Updating document with update_figure() must refuse
    with pytest.raises(ArtifactRefusal) as exc2:
        store.update_figure(doc.artifact_id, spec, exchange_id="ex-4", session_id="s-1", _drawer=_fake_draw)
    assert "use update_artifact instead" in str(exc2.value)


@pytest.mark.medium
def test_create_figure_invalid_spec_refused(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    with pytest.raises(ArtifactRefusal) as exc:
        store.create_figure("Bad", {"x": {"min": 1, "max": -1}}, exchange_id="ex-1", session_id="s-1", _drawer=_fake_draw)
    assert "x: min must be less than max" in str(exc.value)


# ---------------------------------------------------------------------------
# Versions, open_version, and save_version (MM13)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_versions_returns_ordered_list(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    
    assert store.versions("unknown-id") == []
    
    doc = store.create("My Doc", "content 1", exchange_id="ex", session_id="s")
    store.update(doc.artifact_id, "content 2", exchange_id="ex", session_id="s")
    store.update(doc.artifact_id, "content 3", exchange_id="ex", session_id="s")
    
    versions = store.versions(doc.artifact_id)
    assert len(versions) == 3
    assert versions[0].version == 1
    assert versions[1].version == 2
    assert versions[2].version == 3


@pytest.mark.medium
def test_list_keeps_order_with_limit(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    
    doc1 = store.create("Doc 1", "content", exchange_id="ex", session_id="s")
    doc2 = store.create("Doc 2", "content", exchange_id="ex", session_id="s")
    doc3 = store.create("Doc 3", "content", exchange_id="ex", session_id="s")
    
    # Update doc1 to make it the newest
    store.update(doc1.artifact_id, "content v2", exchange_id="ex", session_id="s")
    
    # Should return newest first: doc1_v2, doc3_v1, doc2_v1
    listing = store.list(limit=2)
    assert len(listing) == 2
    assert listing[0].artifact_id == doc1.artifact_id
    assert listing[0].version == 2
    assert listing[1].artifact_id == doc3.artifact_id


@pytest.mark.medium
def test_list_breaks_same_clock_tick_ties_by_write_order(tmp_path, monkeypatch):
    fixed_now = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    uuids = iter([
        uuid.UUID("ffffffff-0000-4000-8000-000000000001"),
        uuid.UUID("88888888-0000-4000-8000-000000000002"),
        uuid.UUID("11111111-0000-4000-8000-000000000003"),
    ])
    monkeypatch.setattr(artifacts_module, "datetime", _FixedDateTime)
    monkeypatch.setattr(artifacts_module.uuid, "uuid4", lambda: next(uuids))

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    doc1 = store.create("Doc 1", "content", exchange_id="ex", session_id="s")
    doc2 = store.create("Doc 2", "content", exchange_id="ex", session_id="s")
    doc3 = store.create("Doc 3", "content", exchange_id="ex", session_id="s")
    doc1_v2 = store.update(doc1.artifact_id, "content v2", exchange_id="ex", session_id="s")

    assert doc1.created_at == doc2.created_at == doc3.created_at == doc1_v2.created_at
    assert [(r.artifact_id, r.version) for r in store.list(limit=2)] == [
        (doc1.artifact_id, 2),
        (doc3.artifact_id, 1),
    ]
    assert [(r.artifact_id, r.version) for r in store.list(limit=3)] == [
        (doc1.artifact_id, 2),
        (doc3.artifact_id, 1),
        (doc2.artifact_id, 1),
    ]


@pytest.mark.medium
def test_open_version(tmp_path, monkeypatch):
    from src.middleman.artifacts import open_version
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    
    doc = store.create("My Doc", "content", exchange_id="ex", session_id="s")
    fig = store.create_figure("My Fig", {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    
    calls = []
    def fake_open_artifact(path, artifacts_dir=None, quicklook_command=None):
        calls.append(path)
        return {"status": "quicklook", "path": str(path)}
    
    
    
    # Document creates preview
    res = open_version(store, doc.artifact_id, 1, _opener=fake_open_artifact)
    assert res["status"] == "quicklook"
    assert res["title"] == "My Doc"
    assert len(calls) == 1
    assert calls[0].name == "v1.md"
    assert calls[0].parent.name == ".preview"
    
    # Figure opens directly
    calls.clear()
    res = open_version(store, fig.artifact_id, 1, _opener=fake_open_artifact)
    assert res["status"] == "quicklook"
    assert res["title"] == "My Fig"
    assert len(calls) == 1
    assert str(calls[0]) == fig.path
    
    # Missing file
    os.remove(fig.path)
    res = open_version(store, fig.artifact_id, 1, _opener=fake_open_artifact)
    assert res["status"] == "failed"
    assert res["reason"] == "File missing"
    assert res["title"] == "My Fig"
    
    # Unknown version
    res = open_version(store, "unknown", 1, _opener=fake_open_artifact)
    assert res["status"] == "failed"
    assert res["reason"] == "Artifact version not found"
    
    # Failing opener
    def failing_open(path, artifacts_dir=None, quicklook_command=None):
        return {"status": "failed", "reason": "broken"}
    
    res = open_version(store, doc.artifact_id, 1, _opener=failing_open)
    assert res["status"] == "failed"
    assert res["reason"] == "broken"
    assert res["title"] == "My Doc"


@pytest.mark.medium
def test_save_version(tmp_path):
    from src.middleman.artifacts import save_version
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    doc = store.create("My Doc", "content to save", exchange_id="ex", session_id="s")
    
    target = tmp_path / "saved" / "doc.md"
    res = save_version(store, doc.artifact_id, 1, str(target))
    assert res["ok"] is True
    assert res["title"] == "My Doc"
    assert target.exists()
    assert target.read_text(encoding="utf-8") == "content to save"
    
    # Unknown
    res = save_version(store, "unknown", 1, str(target))
    assert res["ok"] is False
    assert res["reason"] == "Artifact version not found"
    
    # Missing source
    os.remove(doc.path)
    res = save_version(store, doc.artifact_id, 1, str(tmp_path / "saved2.md"))
    assert res["ok"] is False
    assert res["reason"] == "Source file missing"
    assert res["title"] == "My Doc"
    
    # Unwritable target
    # Write to a directory path
    doc2 = store.create("Doc 2", "content", exchange_id="ex", session_id="s")
    bad_target = tmp_path / "bad_dir"
    bad_target.mkdir()
    res = save_version(store, doc2.artifact_id, 1, str(bad_target))
    assert res["ok"] is False
    assert "reason" in res
    assert res["title"] == "Doc 2"


# ---------------------------------------------------------------------------
# F14 failure-path tests (before refactor)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_create_figure_title_validation(tmp_path):
    """create_figure enforces the same title checks as create."""
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    spec = {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}

    with pytest.raises(ArtifactRefusal, match="Title must be a string"):
        store.create_figure(123, spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(ArtifactRefusal, match="single line"):
        store.create_figure("Bad\nTitle", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(ArtifactRefusal, match="Title length"):
        store.create_figure("   ", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(ArtifactRefusal, match="Title length"):
        store.create_figure("A" * 121, spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)


@pytest.mark.medium
def test_update_content_validation(tmp_path):
    """update enforces the same content checks as create."""
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rec = store.create("Doc", "v1", exchange_id="ex", session_id="s")

    with pytest.raises(ArtifactRefusal, match="Content must be a string"):
        store.update(rec.artifact_id, 42, exchange_id="ex", session_id="s")
    with pytest.raises(ArtifactRefusal, match="Content length"):
        store.update(rec.artifact_id, "", exchange_id="ex", session_id="s")
    with pytest.raises(ArtifactRefusal, match="Content length"):
        store.update(rec.artifact_id, "X" * 200_001, exchange_id="ex", session_id="s")


@pytest.mark.medium
def test_create_figure_daily_cap_refused(tmp_path):
    """create_figure enforces the daily artifact cap."""
    config = MiddlemanConfig(artifact_daily_cap=1)
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path, config=config)
    spec = {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}

    store.create_figure("Fig 1", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(ArtifactRefusal, match="Daily limit"):
        store.create_figure("Fig 2", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)


@pytest.mark.medium
def test_update_figure_validation_caps_and_failed_draw(tmp_path):
    """update_figure validates spec, unknown id, version cap, and cleans up failed draws."""
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    spec = {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}
    fig = store.create_figure("Fig", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)

    with pytest.raises(ArtifactRefusal, match="spec must be an object"):
        store.update_figure(fig.artifact_id, "not-a-dict", exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(ArtifactRefusal, match="x: min must be less than max"):
        store.update_figure(fig.artifact_id, {"x": {"min": 1, "max": -1}}, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(ArtifactRefusal, match="Unknown artifact id"):
        store.update_figure("no-such-id", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)

    def failing_draw(s, png_path, thumb_path):
        Path(png_path).write_bytes(b"partial-png")
        Path(thumb_path).write_bytes(b"partial-thumb")
        return {"ok": False, "field": "drawing", "reason": "boom"}

    with pytest.raises(ArtifactRefusal, match="drawing: boom"):
        store.update_figure(fig.artifact_id, spec, exchange_id="ex", session_id="s", _drawer=failing_draw)

    folder = Path(fig.path).parent
    assert sorted(p.name for p in folder.iterdir()) == ["v1.json", "v1.png", "v1.thumb.png"]
    assert len(store.versions(fig.artifact_id)) == 1

    with ledger.write_txn(tmp_path) as conn:
        conn.execute("UPDATE artifacts SET version = 50 WHERE artifact_id = ?", (fig.artifact_id,))
    with pytest.raises(ArtifactRefusal, match="maximum version limit"):
        store.update_figure(fig.artifact_id, spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)


@pytest.mark.medium
def test_atomic_write_failure_cleans_up_temp_file(tmp_path, monkeypatch):
    """If os.replace fails during text writes, the temp file is unlinked and no target is created."""
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rec = store.create("Doc", "v1", exchange_id="ex", session_id="s")

    # Monkeypatch os.replace because simulating a filesystem rename failure requires intercepting it.
    def fail_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        store.create("Fail Doc", "body", exchange_id="ex", session_id="s")
    with pytest.raises(OSError, match="replace failed"):
        store.update(rec.artifact_id, "v2", exchange_id="ex", session_id="s")
    with pytest.raises(OSError, match="replace failed"):
        store.write_preview(rec.artifact_id, version=1)

    doc_folder = Path(rec.path).parent
    assert sorted(p.name for p in doc_folder.iterdir()) == [".preview", "v1.md"]
    assert list((doc_folder / ".preview").iterdir()) == []
    # Only the original artifact folder should exist under today's directory
    assert len(list(store.folder.rglob("*.md"))) == 1
    assert len(list(store.folder.rglob("tmp*"))) == 0


@pytest.mark.medium
def test_figure_json_write_failure_cleans_up_rendered_files(tmp_path, monkeypatch):
    """If writing vN.json fails, temp JSON and newly replaced PNG/thumb files are removed."""
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    spec = {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}
    fig = store.create_figure("Existing Fig", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    real_replace = os.replace

    # Intercept only the .json rename to simulate a failure after PNG/thumb are moved into place.
    def fail_json_replace(src, dst):
        if str(dst).endswith(".json"):
            raise OSError("json replace failed")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_json_replace)

    with pytest.raises(OSError, match="json replace failed"):
        store.create_figure("New Fig", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(OSError, match="json replace failed"):
        store.update_figure(fig.artifact_id, spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)

    fig_folder = Path(fig.path).parent
    assert sorted(p.name for p in fig_folder.iterdir()) == ["v1.json", "v1.png", "v1.thumb.png"]
    assert len(store.list()) == 1
    assert len(list(store.folder.rglob("tmp*"))) == 0
    assert sorted(p.name for p in store.folder.rglob("*.*")) == ["v1.json", "v1.png", "v1.thumb.png"]


@pytest.mark.medium
def test_ledger_insert_failure_rolls_back_files(tmp_path, monkeypatch):
    """If the ledger INSERT raises, create/update/create_figure/update_figure remove written files."""
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    spec = {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}
    doc = store.create("Doc", "v1", exchange_id="ex", session_id="s")
    fig = store.create_figure("Fig", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)

    # Monkeypatch write_txn to simulate a database failure after files are written to disk.
    def fail_write_txn(runs_root=None):
        raise sqlite3.OperationalError("database locked")

    monkeypatch.setattr(ledger, "write_txn", fail_write_txn)

    with pytest.raises(sqlite3.OperationalError, match="database locked"):
        store.create("New Doc", "body", exchange_id="ex", session_id="s")
    with pytest.raises(sqlite3.OperationalError, match="database locked"):
        store.update(doc.artifact_id, "v2", exchange_id="ex", session_id="s")
    with pytest.raises(sqlite3.OperationalError, match="database locked"):
        store.create_figure("New Fig", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(sqlite3.OperationalError, match="database locked"):
        store.update_figure(fig.artifact_id, spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)

    assert sorted(p.name for p in Path(doc.path).parent.iterdir()) == [".preview", "v1.md"]
    assert sorted(p.name for p in Path(fig.path).parent.iterdir()) == ["v1.json", "v1.png", "v1.thumb.png"]
    assert sorted(p.name for p in store.folder.rglob("*.*") if p.is_file()) == [
        "v1.json", "v1.md", "v1.png", "v1.thumb.png"
    ]


@pytest.mark.medium
def test_figure_json_dumps_failure_rolls_back_rendered_files(tmp_path, monkeypatch):
    """If json.dumps(spec) raises in create_figure or update_figure, PNG and thumb are removed."""
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    spec = {"x": {"min": -1, "max": 1}, "functions": [{"expr": "x"}]}
    fig = store.create_figure("Existing Fig", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)

    real_dumps = artifacts_module.json.dumps

    # Monkeypatch json.dumps (only indent=2, used when writing vN.json) so check_spec passes
    # and the failure happens inside _render_figure_files after PNG/thumb are replaced.
    def fail_dumps(*args, **kwargs):
        if kwargs.get("indent") == 2:
            raise TypeError("Object is not JSON serializable")
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(artifacts_module.json, "dumps", fail_dumps)

    with pytest.raises(TypeError, match="not JSON serializable"):
        store.create_figure("New Fig", spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)
    with pytest.raises(TypeError, match="not JSON serializable"):
        store.update_figure(fig.artifact_id, spec, exchange_id="ex", session_id="s", _drawer=_fake_draw)

    fig_folder = Path(fig.path).parent
    assert sorted(p.name for p in fig_folder.iterdir()) == ["v1.json", "v1.png", "v1.thumb.png"]
    assert len(store.list()) == 1
    assert sorted(p.name for p in store.folder.rglob("*.*") if p.is_file()) == [
        "v1.json", "v1.png", "v1.thumb.png"
    ]

