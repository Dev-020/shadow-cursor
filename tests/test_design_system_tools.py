"""Tests for tools/design_system/ (tokens, refresh_tables, check_ds, build_components, check_components)."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest
import yaml

TOOLS_DIR = pathlib.Path(__file__).resolve().parent.parent / "tools" / "design_system"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import build_theme  # noqa: E402
import build_components  # noqa: E402
import check_components  # noqa: E402
import check_ds  # noqa: E402
import refresh_tables  # noqa: E402
import tokens as T  # noqa: E402
from quick_layer_test_helpers import app  # noqa: F401, E402

pytestmark = pytest.mark.medium

COMMIT = "96b04ba"
AUDIT_ID = f"2026-11-16-{COMMIT}"


def _write(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _make_ds_fixture(root: pathlib.Path) -> tuple[pathlib.Path, dict[str, str]]:
    """Create a minimal valid design-system + audit fixture in `root`."""
    tokens_data = {
        "palette": {
            "white": {"$type": "color", "$value": {"hex": "#ffffff", "alpha": 1.0}},
            "black": {"$type": "color", "$value": {"hex": "#000000", "alpha": 1.0}},
            "muted": {"$type": "color", "$value": {"hex": "#555555", "alpha": 1.0}},
        },
        "color": {
            "bg": {"$type": "color", "$value": "{palette.black}"},
            "fg": {"$type": "color", "$value": "{color.fg-alias}"},
            "fg-alias": {"$type": "color", "$value": "{palette.white}"},
            "muted": {"$type": "color", "$value": "{palette.muted}"},
        },
        "space": {
            "sm": {"$type": "dimension", "$value": "8px"},
        },
    }
    _write(root / "docs/tokens.json", json.dumps(tokens_data, indent=2) + "\n")

    pairs_path = root / "contrast_pairs.yaml"
    pairs_data = {
        "grounds": [{"token": "color.bg"}],
        "foregrounds": [
            {"token": "color.fg", "needs": 4.5},
            {"token": "color.muted", "needs": 4.5},
        ],
        "singles": [],
    }
    _write(pairs_path, yaml.safe_dump(pairs_data, sort_keys=False))

    _write(
        root / "docs/design-system/components/01_button.md",
        "# 7.1 Button\n\n**Components:** C1\n\n**Purpose:** Primary action button.\n",
    )
    _write(
        root / "docs/design-system/components/02_badge.md",
        "# 7.2 Badge\n\n**Components:** C3–C5\n\n**Purpose:** Status badge.\n",
    )
    _write(
        root / "docs/design-system/decisions.md",
        "# Decisions\n\n| Date | Decision |\n|---|---|\n| 2026-11-16 | Initial tokens |\n",
    )
    _write(root / "docs/design-system/words.md", "# Shared words\n")
    _write(
        root / "docs/design-system/contrast.md",
        "# Contrast\n\n"
        "<!-- generated:contrast (tools/design_system/refresh_tables.py; don't edit by hand) -->\n"
        "placeholder\n"
        "<!-- /generated:contrast -->\n",
    )
    _write(
        root / "docs/DESIGN_SYSTEM.md",
        "# Design System\n\n"
        "| Field | Value |\n|---|---|\n"
        "| Source of truth | `docs/tokens.json` |\n"
        "| Owner | UI team |\n"
        "| Last reviewed | 2026-11-16 |\n"
        f"| Code cited at | `{COMMIT}` |\n\n"
        "## 2. Decisions\n\n"
        "See [decisions](design-system/decisions.md) and [contrast](design-system/contrast.md).\n"
        "Uses `color.fg` and `space.sm` in `src/button.py:2`.\n\n"
        "## 3. Tokens\n\n"
        "<!-- generated:token-names (tools/design_system/refresh_tables.py; don't edit by hand) -->\n"
        "placeholder\n"
        "<!-- /generated:token-names -->\n\n"
        "## 7. Components\n\n"
        "<!-- generated:spec-index (tools/design_system/refresh_tables.py; don't edit by hand) -->\n"
        "placeholder\n"
        "<!-- /generated:spec-index -->\n\n"
        "## 9. Accessibility\n\n"
        "**Findings**\n"
        "- `color.muted` fails 4.5:1 on `color.bg`.\n\n"
        "**Keyboard.**\nTab order is preserved.\n",
    )
    refresh_tables.run(check=False, root=root, pairs=pairs_path)
    build_theme.build(root=root)

    sources = {
        "src/button.py": "class Button:\n    pass\n",
        "src/panel.py": "class Panel:\n    pass\n",
        "src/badge.py": "class Badge:\n    pass\n",
    }

    rec = root / f"docs/audits/{AUDIT_ID}"
    _write(
        rec / "core.md",
        "---\n"
        "type: audit-core\n"
        f"audit-id: {AUDIT_ID}\n"
        "---\n\n"
        "## Units\n"
        "```yaml\n"
        "units:\n"
        "  - { id: src/button.py:Button, kind: symbol, path: src/button.py, parent: ui, purpose: 'Action button', entry: null, confidence: CONFIRMED }\n"
        "  - { id: src/panel.py:Panel, kind: symbol, path: src/panel.py, parent: ui, purpose: 'Container panel', entry: null, confidence: CONFIRMED }\n"
        "  - { id: src/badge.py:Badge, kind: symbol, path: src/badge.py, parent: ui, purpose: 'Status badge', entry: null, confidence: CONFIRMED }\n"
        "```\n\n"
        "## Relations\n"
        "```yaml\n"
        "relations:\n"
        "  - { id: R1, from: src/panel.py:Panel, to: src/button.py:Button, type: calls, evidence: 'src/panel.py:1', confidence: CONFIRMED, note: renders }\n"
        "```\n\n"
        "## Outside things\n"
        "```yaml\n"
        "outside: []\n"
        "```\n\n"
        "## Gaps\n"
        "```yaml\n"
        "gaps: []\n"
        "```\n",
    )
    _write(
        rec / "lens-ui.md",
        "---\n"
        "type: audit-lens\n"
        f"audit-id: {AUDIT_ID}\n"
        "lens: protocol/audit-lens-ui\n"
        "lens-version: 0.1.0\n"
        "needs: { depth: symbol, history: false }\n"
        "mode: judged\n"
        "---\n\n"
        "## Criteria\n"
        "```yaml\n"
        "criteria: []\n"
        "```\n\n"
        "## Results\n"
        "```yaml\n"
        "design-system:\n"
        "  path: docs/DESIGN_SYSTEM.md\n"
        "  source-of-truth: docs/tokens.json\n"
        "  last-reviewed: 2026-11-16\n"
        "components:\n"
        "  - id: C1\n"
        "    unit: src/button.py:Button\n"
        "    name: Button\n"
        "    kind: primitive\n"
        "    uses: [R1]\n"
        "    variants: []\n"
        "    states: [{ name: default, evidence: 'src/button.py:1' }]\n"
        "    props: []\n"
        "    status: matches\n"
        "    confidence: CONFIRMED\n"
        "  - id: C2\n"
        "    unit: src/panel.py:Panel\n"
        "    name: Panel\n"
        "    kind: composite\n"
        "    uses: []\n"
        "    variants: []\n"
        "    states: []\n"
        "    props: []\n"
        "    status: not-covered\n"
        "    confidence: CONFIRMED\n"
        "  - id: C3\n"
        "    unit: src/badge.py:Badge\n"
        "    name: Badge\n"
        "    kind: primitive\n"
        "    uses: []\n"
        "    variants: []\n"
        "    states: []\n"
        "    props: []\n"
        "    status: drifts\n"
        "    confidence: CONFIRMED\n"
        "raw-values: []\n"
        "```\n\n"
        "## Findings\n"
        "```yaml\n"
        "findings: []\n"
        "```\n\n"
        "## Gaps\n"
        "```yaml\n"
        "gaps:\n"
        "  - { id: G1, area: 'src/theme', reason: 'runtime', impact: 'none' }\n"
        "```\n",
    )
    return pairs_path, sources


def _readers(sources: dict[str, str]):
    def read_source(commit: str, path: str) -> str | None:
        return sources.get(path)

    def list_tree(commit: str) -> list[str]:
        return sorted(sources)

    return read_source, list_tree


# --- tokens ---

def test_tokens_alias_chain_loop_missing_contrast_and_over(tmp_path):
    p = _write(
        tmp_path / "tokens.json",
        json.dumps(
            {
                "a": {"$value": "{b}"},
                "b": {"$value": "{c}"},
                "c": {"$value": "12px"},
                "loop1": {"$value": "{loop2}"},
                "loop2": {"$value": "{loop1}"},
                "broken": {"$value": "{missing}"},
            }
        ),
    )
    flat = T.load(p)
    assert T.resolve(flat, "a") == "12px"
    with pytest.raises(ValueError, match="alias loop"):
        T.resolve(flat, "loop1")
    with pytest.raises(KeyError):
        T.resolve(flat, "broken")

    assert T.contrast((0, 0, 0), (255, 255, 255)) == 21.0
    assert T.over((255, 255, 255, 0.5), (0, 0, 0)) == (128, 128, 128)


# --- refresh_tables ---

def test_refresh_preserves_outside_text_and_expands_ranges(tmp_path):
    pairs_path, _ = _make_ds_fixture(tmp_path)
    core_path = tmp_path / "docs/DESIGN_SYSTEM.md"
    text = core_path.read_text(encoding="utf-8")
    assert "Tab order is preserved." in text
    assert "C3, C4, C5" in text


def test_spec_index_keeps_gaps_in_long_id_runs(tmp_path):
    specs_dir = tmp_path / "specs"
    _write(
        specs_dir / "01_drawings.md",
        "# 7.14 Drawings\n\n**Components:** C2–C17, C19\n",
    )
    _write(
        specs_dir / "02_mixed.md",
        "# 7.15 Mixed\n\n**Components:** C1, C3–C8, C10–C15\n",
    )
    table = refresh_tables.spec_index(specs_dir)
    assert "| 7.14 | [Drawings](design-system/components/01_drawings.md) | C2–C17, C19 |" in table
    assert "| 7.15 | [Mixed](design-system/components/02_mixed.md) | C1, C3–C8, C10–C15 |" in table


def test_refresh_missing_marker_exits_with_block_name(tmp_path):
    pairs_path, _ = _make_ds_fixture(tmp_path)
    core_path = tmp_path / "docs/DESIGN_SYSTEM.md"
    core_path.write_text(
        core_path.read_text(encoding="utf-8").replace("<!-- /generated:token-names -->", ""),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="token-names"):
        refresh_tables.run(check=False, root=tmp_path, pairs=pairs_path)


def test_refresh_check_writes_nothing_and_returns_stale(tmp_path):
    pairs_path, _ = _make_ds_fixture(tmp_path)
    core_path = tmp_path / "docs/DESIGN_SYSTEM.md"
    stale_text = core_path.read_text(encoding="utf-8").replace("C3, C4, C5", "C3")
    core_path.write_text(stale_text, encoding="utf-8")

    stale = refresh_tables.run(check=True, root=tmp_path, pairs=pairs_path)
    assert stale == [core_path.as_posix()]
    assert core_path.read_text(encoding="utf-8") == stale_text


# --- check_ds ---

def test_check_ds_clean(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    assert check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path) == []


def test_check_ds_broken_alias(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    tp = tmp_path / "docs/tokens.json"
    data = json.loads(tp.read_text(encoding="utf-8"))
    data["color"]["bad"] = {"$type": "color", "$value": "{palette.nope}"}
    tp.write_text(json.dumps(data), encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("does not resolve" in p for p in probs)


def test_check_ds_missing_named_token(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    core = tmp_path / "docs/DESIGN_SYSTEM.md"
    core.write_text(core.read_text(encoding="utf-8") + "\nUses `color.ghost`.\n", encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("color.ghost" in p for p in probs)


def test_check_ds_cited_line_past_end(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    core = tmp_path / "docs/DESIGN_SYSTEM.md"
    core.write_text(core.read_text(encoding="utf-8").replace("src/button.py:2", "src/button.py:99"), encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("beyond the end" in p for p in probs)


def test_check_ds_stale_block(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    core = tmp_path / "docs/DESIGN_SYSTEM.md"
    core.write_text(core.read_text(encoding="utf-8").replace("C3, C4, C5", "C3"), encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("generated block out of date" in p for p in probs)


def test_check_ds_failing_pair_without_finding(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    core = tmp_path / "docs/DESIGN_SYSTEM.md"
    core.write_text(core.read_text(encoding="utf-8").replace("color.muted", "color.other"), encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("has no finding in §9" in p for p in probs)


def test_check_ds_no_owner(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    core = tmp_path / "docs/DESIGN_SYSTEM.md"
    core.write_text(core.read_text(encoding="utf-8").replace("| Owner | UI team |", ""), encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("owner or single source of truth missing" in p for p in probs)


def test_check_ds_broken_link(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    core = tmp_path / "docs/DESIGN_SYSTEM.md"
    core.write_text(core.read_text(encoding="utf-8") + "\nSee [missing](design-system/missing.md).\n", encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("doesn't resolve" in p for p in probs)


def test_check_ds_core_over_16000_chars(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)
    core = tmp_path / "docs/DESIGN_SYSTEM.md"
    core.write_text(core.read_text(encoding="utf-8") + ("\nx" * 16_001), encoding="utf-8")
    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("16,000" in p for p in probs)


# --- build_components & check_components ---

def test_build_components_uses_judged_statuses_and_is_deterministic(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    read_source, _ = _readers(sources)
    rec = f"docs/audits/{AUDIT_ID}"

    build_components.build(rec, "2026-11-16", root=tmp_path, read_source=read_source)
    first_json = (tmp_path / "docs/components.json").read_bytes()
    first_md = (tmp_path / "docs/COMPONENTS.md").read_bytes()

    data = json.loads(first_json.decode("utf-8"))
    statuses = {e["id"]: e["status"] for e in data["entries"]}
    assert statuses == {"C1": "matches", "C2": "not-covered", "C3": "drifts"}

    build_components.build(rec, "2026-11-16", root=tmp_path, read_source=read_source)
    assert (tmp_path / "docs/components.json").read_bytes() == first_json
    assert (tmp_path / "docs/COMPONENTS.md").read_bytes() == first_md


def test_build_components_behind_when_design_system_is_newer(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    read_source, _ = _readers(sources)
    ds_path = tmp_path / "docs/DESIGN_SYSTEM.md"
    ds_path.write_text(ds_path.read_text(encoding="utf-8").replace("2026-11-16", "2026-11-18"), encoding="utf-8")

    build_components.build(f"docs/audits/{AUDIT_ID}", "2026-11-18", root=tmp_path, read_source=read_source)
    data = json.loads((tmp_path / "docs/components.json").read_text(encoding="utf-8"))
    assert all(e["status"] == "null (behind)" for e in data["entries"])


def test_build_components_unmatched_spec_gives_specified_and_planned_carries_over(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    read_source, _ = _readers(sources)
    _write(
        tmp_path / "docs/design-system/components/03_toast.md",
        "# 7.3 Toast\n\n**Purpose:** Transient notice.\n",
    )
    _write(
        tmp_path / "docs/COMPONENTS.md",
        "<!-- planned:start -->\n```yaml\n"
        "- id: C10\n  name: Drawer\n  kind: composite\n  purpose: Side drawer\n  spec: null\n  status: planned\n"
        "```\n<!-- planned:end -->\n",
    )
    build_components.build(f"docs/audits/{AUDIT_ID}", "2026-11-16", root=tmp_path, read_source=read_source)
    data = json.loads((tmp_path / "docs/components.json").read_text(encoding="utf-8"))
    assert "planned" not in data
    index_text = (tmp_path / "docs/COMPONENTS.md").read_text(encoding="utf-8")
    blk = index_text.split("<!-- planned:start -->")[1].split("<!-- planned:end -->")[0]
    planned = {e["name"]: e for e in build_components.yaml_blocks(blk)[0]}
    assert planned["Drawer"]["status"] == "planned"
    assert planned["Drawer"]["id"] == "C10"
    assert planned["Toast"]["status"] == "specified"
    assert planned["Toast"]["spec"] == "docs/design-system/components/03_toast.md"


def test_build_components_renumbered_record_keeps_ids_and_check_passes(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    _write(
        tmp_path / "docs/design-system/components/01_button.md",
        "# 7.1 Button\n\n> spec\n\n**Components:** C1\n\n**Purpose:** Primary action button.\n",
    )
    _write(
        tmp_path / "docs/design-system/components/02_badge.md",
        "# 7.2 Badge\n\n> spec\n\n**Components:** C3–C5\n\n**Purpose:** Status badge.\n",
    )
    read_source, _ = _readers(sources)
    rec1 = f"docs/audits/{AUDIT_ID}"
    build_components.build(rec1, "2026-11-16", root=tmp_path, read_source=read_source)

    rec2_id = f"2026-11-20-{COMMIT}"
    rec2 = tmp_path / f"docs/audits/{rec2_id}"
    core1 = (tmp_path / rec1 / "core.md").read_text(encoding="utf-8")
    lens1 = (tmp_path / rec1 / "lens-ui.md").read_text(encoding="utf-8")
    # Renumber C1->C20, C2->C21, C3->C22 in the second record
    lens2 = (
        lens1.replace(AUDIT_ID, rec2_id)
        .replace("id: C1\n", "id: C20\n")
        .replace("id: C2\n", "id: C21\n")
        .replace("id: C3\n", "id: C22\n")
    )
    _write(rec2 / "core.md", core1.replace(AUDIT_ID, rec2_id))
    _write(rec2 / "lens-ui.md", lens2)

    build_components.build(f"docs/audits/{rec2_id}", "2026-11-20", root=tmp_path, read_source=read_source)
    data = json.loads((tmp_path / "docs/components.json").read_text(encoding="utf-8"))
    by_name = {e["name"]: e for e in data["entries"]}
    assert by_name["Button"]["id"] == "C1" and by_name["Button"]["record-id"] == "C20"
    assert by_name["Panel"]["id"] == "C2" and by_name["Panel"]["record-id"] == "C21"
    assert by_name["Badge"]["id"] == "C3" and by_name["Badge"]["record-id"] == "C22"
    assert len({e["id"] for e in data["entries"]}) == 3
    assert by_name["Button"]["spec"] == "docs/design-system/components/01_button.md"
    assert check_components.check(root=tmp_path, read_source=read_source, record=f"docs/audits/{rec2_id}") == []


def test_build_components_dropped_component_moves_to_removed_and_id_not_reused(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    _write(
        tmp_path / "docs/design-system/components/01_button.md",
        "# 7.1 Button\n\n> spec\n\n**Components:** C1\n\n**Purpose:** Primary action button.\n",
    )
    _write(
        tmp_path / "docs/design-system/components/02_badge.md",
        "# 7.2 Badge\n\n> spec\n\n**Components:** C3–C5\n\n**Purpose:** Status badge.\n",
    )
    sources["src/chip.py"] = "class Chip:\n    pass\n"
    read_source, _ = _readers(sources)
    rec1 = f"docs/audits/{AUDIT_ID}"
    build_components.build(rec1, "2026-11-16", root=tmp_path, read_source=read_source)

    rec2_id = f"2026-11-20-{COMMIT}"
    rec2 = tmp_path / f"docs/audits/{rec2_id}"
    core2 = (tmp_path / rec1 / "core.md").read_text(encoding="utf-8").replace(AUDIT_ID, rec2_id).replace(
        "units:\n",
        "units:\n  - { id: src/chip.py:Chip, kind: symbol, path: src/chip.py, parent: ui, purpose: 'Chip', entry: null, confidence: CONFIRMED }\n",
    )
    lens2 = (tmp_path / rec1 / "lens-ui.md").read_text(encoding="utf-8").replace(AUDIT_ID, rec2_id).replace(
        "  - id: C3\n    unit: src/badge.py:Badge\n    name: Badge\n    kind: primitive\n    uses: []\n    variants: []\n    states: []\n    props: []\n    status: drifts\n    confidence: CONFIRMED\n",
        "  - id: C3\n    unit: src/chip.py:Chip\n    name: Chip\n    kind: primitive\n    uses: []\n    variants: []\n    states: []\n    props: []\n    status: matches\n    confidence: CONFIRMED\n",
    )
    _write(rec2 / "core.md", core2)
    _write(rec2 / "lens-ui.md", lens2)

    build_components.build(f"docs/audits/{rec2_id}", "2026-11-20", root=tmp_path, read_source=read_source)
    data = json.loads((tmp_path / "docs/components.json").read_text(encoding="utf-8"))
    by_name = {e["name"]: e for e in data["entries"]}
    assert by_name["Chip"]["id"] == "C4" and by_name["Chip"]["record-id"] == "C3"
    assert data["removed"] == [{"id": "C3", "name": "Badge", "record": rec2_id}]
    index_text = (tmp_path / "docs/COMPONENTS.md").read_text(encoding="utf-8")
    assert f"- **C3** Badge (removed in {rec2_id})" in index_text


def test_build_components_planned_entry_becomes_built_with_planned_as(tmp_path, capsys):
    _, sources = _make_ds_fixture(tmp_path)
    _write(
        tmp_path / "docs/design-system/components/01_button.md",
        "# 7.1 Button\n\n> spec\n\n**Components:** C1\n\n**Purpose:** Primary action button.\n",
    )
    _write(
        tmp_path / "docs/design-system/components/02_badge.md",
        "# 7.2 Badge\n\n> spec\n\n**Components:** C3–C5\n\n**Purpose:** Status badge.\n",
    )
    sources["src/drawer.py"] = "class Drawer:\n    pass\n"
    read_source, _ = _readers(sources)
    _write(
        tmp_path / "docs/COMPONENTS.md",
        "---\ntype: component-list\ndate: 2026-11-10\n---\n"
        "<!-- planned:start -->\n```yaml\n"
        "- id: C10\n  name: Drawer\n  kind: composite\n  purpose: Side drawer\n  spec: null\n  status: planned\n"
        "```\n<!-- planned:end -->\n",
    )
    rec1 = f"docs/audits/{AUDIT_ID}"
    build_components.build(rec1, "2026-11-16", root=tmp_path, read_source=read_source)

    rec2_id = f"2026-11-20-{COMMIT}"
    rec2 = tmp_path / f"docs/audits/{rec2_id}"
    core2 = (tmp_path / rec1 / "core.md").read_text(encoding="utf-8").replace(AUDIT_ID, rec2_id).replace(
        "units:\n",
        "units:\n  - { id: src/drawer.py:Drawer, kind: symbol, path: src/drawer.py, parent: ui, purpose: 'Side drawer', entry: null, confidence: CONFIRMED }\n",
    )
    lens2 = (tmp_path / rec1 / "lens-ui.md").read_text(encoding="utf-8").replace(AUDIT_ID, rec2_id).replace(
        "raw-values: []",
        "  - id: C99\n    unit: src/drawer.py:Drawer\n    name: Drawer\n    kind: composite\n    uses: []\n    variants: []\n    states: []\n    props: []\n    status: not-covered\n    confidence: CONFIRMED\n"
        "raw-values: []",
    )
    _write(rec2 / "core.md", core2)
    _write(rec2 / "lens-ui.md", lens2)

    capsys.readouterr()
    build_components.build(f"docs/audits/{rec2_id}", "2026-11-20", root=tmp_path, read_source=read_source)
    out = capsys.readouterr().out
    assert "planned -> built: C10 Drawer (planned-as 2026-11-16)" in out

    data = json.loads((tmp_path / "docs/components.json").read_text(encoding="utf-8"))
    by_name = {e["name"]: e for e in data["entries"]}
    assert by_name["Drawer"]["id"] == "C10"
    assert by_name["Drawer"]["record-id"] == "C99"
    assert by_name["Drawer"]["planned-as"] == "2026-11-16"
    index_text = (tmp_path / "docs/COMPONENTS.md").read_text(encoding="utf-8")
    blk = index_text.split("<!-- planned:start -->")[1].split("<!-- planned:end -->")[0]
    remaining_planned = build_components.yaml_blocks(blk)[0] or []
    assert "Drawer" not in {e["name"] for e in remaining_planned}
    assert check_components.check(root=tmp_path, read_source=read_source, record=f"docs/audits/{rec2_id}") == []


def test_check_components_clean_and_wrong_status(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    read_source, _ = _readers(sources)
    rec = f"docs/audits/{AUDIT_ID}"
    build_components.build(rec, "2026-11-16", root=tmp_path, read_source=read_source)

    assert check_components.check(root=tmp_path, read_source=read_source) == []

    data_path = tmp_path / "docs/components.json"
    data = json.loads(data_path.read_text(encoding="utf-8"))
    data["entries"][0]["status"] = "drifts"
    data_path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")

    probs = check_components.check(root=tmp_path, read_source=read_source)
    assert any("status drifts, expected" in p for p in probs)


def test_build_components_qml_file_unit_gets_root_raw_value(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    sources["src/layer.qml"] = "Item {\n  id: root\n}\n"
    read_source, _ = _readers(sources)
    rec = tmp_path / f"docs/audits/{AUDIT_ID}"
    core_path = rec / "core.md"
    core_path.write_text(
        core_path.read_text(encoding="utf-8").replace(
            "units:\n",
            "units:\n  - { id: src/layer.qml, kind: file, path: src/layer.qml, parent: ui, purpose: 'QML layer', entry: null, confidence: CONFIRMED }\n",
        ),
        encoding="utf-8",
    )
    lens_path = rec / "lens-ui.md"
    lens_text = lens_path.read_text(encoding="utf-8")
    lens_text = lens_text.replace(
        "raw-values: []",
        "  - id: C4\n    unit: src/layer.qml\n    name: Layer\n    kind: primitive\n    uses: []\n    variants: []\n    states: []\n    props: []\n    status: drifts\n    confidence: CONFIRMED\n"
        "raw-values:\n"
        "  - id: V1\n    category: colour\n    value: '#123456'\n    count: 1\n    at: ['src/layer.qml:2']\n    units: ['src/layer.qml:root']\n    token: null",
    )
    lens_path.write_text(lens_text, encoding="utf-8")

    build_components.build(f"docs/audits/{AUDIT_ID}", "2026-11-16", root=tmp_path, read_source=read_source)
    data = json.loads((tmp_path / "docs/components.json").read_text(encoding="utf-8"))
    by_id = {e["id"]: e for e in data["entries"]}
    assert by_id["C4"]["raw-values"] == ["V1"]


def test_check_components_defaults_to_newest_ui_record(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    read_source, _ = _readers(sources)
    core_src = (tmp_path / f"docs/audits/{AUDIT_ID}/core.md").read_text(encoding="utf-8")
    lens_src = (tmp_path / f"docs/audits/{AUDIT_ID}/lens-ui.md").read_text(encoding="utf-8")
    for date in ("2026-11-14", "2026-11-18"):
        rec = tmp_path / f"docs/audits/{date}-{COMMIT}"
        _write(rec / "core.md", core_src.replace(AUDIT_ID, f"{date}-{COMMIT}"))
        _write(rec / "lens-ui.md", lens_src.replace(AUDIT_ID, f"{date}-{COMMIT}"))
    build_components.build(f"docs/audits/2026-11-18-{COMMIT}", "2026-11-18", root=tmp_path, read_source=read_source)

    assert check_components.check(root=tmp_path, read_source=read_source) == []


def test_check_components_falls_back_to_data_record(tmp_path):
    _, sources = _make_ds_fixture(tmp_path)
    read_source, _ = _readers(sources)
    fallback_rec = tmp_path / "custom_audit"
    core_src = (tmp_path / f"docs/audits/{AUDIT_ID}/core.md").read_text(encoding="utf-8")
    lens_src = (tmp_path / f"docs/audits/{AUDIT_ID}/lens-ui.md").read_text(encoding="utf-8")
    _write(fallback_rec / "core.md", core_src)
    _write(fallback_rec / "lens-ui.md", lens_src)
    (tmp_path / f"docs/audits/{AUDIT_ID}/lens-ui.md").unlink()

    build_components.build("custom_audit", "2026-11-16", root=tmp_path, read_source=read_source)
    data = json.loads((tmp_path / "docs/components.json").read_text(encoding="utf-8"))
    assert data["record"].rstrip("/") == "custom_audit"
    assert check_components.check(root=tmp_path, read_source=read_source) == []


# --- build_theme ---

FIXTURE_TOKENS = pathlib.Path(__file__).resolve().parent / "fixtures" / "theme_tokens.json"


def _load_module_from_path(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(name, None)
    return mod


def test_build_theme_resolves_fixture_tokens_and_excludes_primitives(tmp_path):
    _write(tmp_path / "docs/tokens.json", FIXTURE_TOKENS.read_text(encoding="utf-8"))
    py_path, qml_path, qmldir_path = build_theme.build(root=tmp_path)

    assert py_path.exists()
    assert qml_path.exists()
    assert qmldir_path.exists()

    mod = _load_module_from_path("_test_generated_theme", py_path)
    assert mod.COLOR_ACCENT_BASE == "#9184d9"
    assert mod.COLOR_ACCENT_LINE == "rgba(145, 132, 217, 0.42)"
    assert mod.COLOR_FOCUS_RING == "#9184d9"
    assert mod.COMPONENT_BUTTON_PRIMARY_BORDER == "#9184d9"
    assert mod.FONT_FAMILY_UI == ("Segoe UI", "system-ui", "sans-serif")
    assert mod.FONT_WEIGHT_STRONG == 600
    assert mod.FONT_SIZE_2XS == 10
    assert mod.FONT_SIZE_XS == 10.5
    assert mod.SPACE_8 == 8
    assert mod.OPACITY_GLASS == 0.94
    assert mod.MOTION_DURATION_FADE_IN == 200
    assert mod.MOTION_EASING_STANDARD == (0.455, 0.03, 0.515, 0.955)
    assert len(mod.SHADOW_SM) == 1
    assert mod.SHADOW_SM[0].color == "#3f424d"
    assert mod.SHADOW_SM[0].spread == 1

    # Primitives must not be emitted
    assert not hasattr(mod, "LAVENDER_BASE")
    assert not hasattr(mod, "NEUTRAL_800")


def test_build_theme_deterministic_and_stale_check_fails_on_edit(tmp_path):
    pairs_path, sources = _make_ds_fixture(tmp_path)
    read_source, list_tree = _readers(sources)

    first_py = (tmp_path / build_theme.PY_OUT).read_bytes()
    first_qml = (tmp_path / build_theme.QML_OUT).read_bytes()
    assert b"\r\n" not in first_py
    assert b"\r\n" not in first_qml

    build_theme.build(root=tmp_path)
    assert (tmp_path / build_theme.PY_OUT).read_bytes() == first_py
    assert (tmp_path / build_theme.QML_OUT).read_bytes() == first_qml
    assert build_theme.check_stale(root=tmp_path) == []

    # Edit a token in the copy -> stale check and check_ds must fail
    tp = tmp_path / "docs/tokens.json"
    data = json.loads(tp.read_text(encoding="utf-8"))
    data["space"]["sm"]["$value"] = "12px"
    tp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    stale = build_theme.check_stale(root=tmp_path)
    assert (tmp_path / build_theme.PY_OUT).as_posix() in stale
    assert (tmp_path / build_theme.QML_OUT).as_posix() in stale

    probs = check_ds.check(root=tmp_path, read_source=read_source, list_tree=list_tree, pairs=pairs_path)
    assert any("theme out of date" in p for p in probs)


def test_build_theme_real_tokens_and_nocturne_palette_intact():
    import src.theme as theme
    from src.config import NocturnePalette

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    flat = T.load(repo_root / T.TOKENS)
    expected_names = [
        build_theme.py_name(k) for k in flat if build_theme._is_theme_token(k)
    ]
    for name in expected_names:
        assert hasattr(theme, name), f"missing {name} in src/theme.py"

    assert build_theme.check_stale(root=repo_root) == []
    palette = NocturnePalette()
    assert palette.accent == "#9184d9"


def test_qml_reads_theme_singleton(app, tmp_path):
    from PyQt6.QtCore import QUrl
    from PyQt6.QtGui import QColor
    from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlProperty

    qml_dir = (pathlib.Path(__file__).resolve().parent.parent / "src/overlay/drawing/qml").resolve()
    probe_qml = _write(
        tmp_path / "ThemeProbe.qml",
        f'import QtQuick\n'
        f'import "{qml_dir.as_uri()}"\n'
        f'QtObject {{\n'
        f'    property color focusRing: Theme.colorFocusRing\n'
        f'    property int space8: Theme.space8\n'
        f'    property string fontFamily: Theme.fontFamilyUi\n'
        f'}}\n',
    )
    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(probe_qml)))
    assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
    obj = component.create()
    assert obj is not None
    assert QColor(QQmlProperty(obj, "focusRing").read()).name().lower() == "#9184d9"
    assert int(QQmlProperty(obj, "space8").read()) == 8
    assert QQmlProperty(obj, "fontFamily").read() == "Segoe UI"

