"""Refresh the generated tables in the design system docs from docs/tokens.json and the spec files.

Only the text between a pair of markers is rewritten; everything else in the files is left as written:

    <!-- generated:NAME (tools/design_system/refresh_tables.py; don't edit by hand) -->
    ...
    <!-- /generated:NAME -->

Blocks:
  token-names   docs/DESIGN_SYSTEM.md §3   semantic and component token names by family (names only)
  spec-index    docs/DESIGN_SYSTEM.md §7   one row per file in docs/design-system/components/, with its C ids
  contrast      docs/design-system/contrast.md   every pair in contrast_pairs.yaml, measured

Run after changing docs/tokens.json, a spec file, or contrast_pairs.yaml:
    python -I tools/design_system/refresh_tables.py           # rewrite the blocks
    python -I tools/design_system/refresh_tables.py --check   # exit 1 if any block is out of date (check_ds.py runs this)
"""
import argparse
import pathlib
import re
import sys
from collections import OrderedDict

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import tokens as T  # noqa: E402

HERE = pathlib.Path(__file__).parent
CORE = pathlib.Path("docs/DESIGN_SYSTEM.md")
CONTRAST = pathlib.Path("docs/design-system/contrast.md")
SPECS = pathlib.Path("docs/design-system/components")
FAMILIES = ("color", "font", "space", "radius", "border", "opacity", "shadow", "motion", "component")


def table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    return "\n".join(out)


def token_names(flat):
    fam = OrderedDict()
    for p in flat:
        if p.split(".")[0] in FAMILIES:
            head, _, leaf = p.rpartition(".")
            fam.setdefault(head, []).append(leaf)
    return table(["Family", "Names"], [(f"`{h}.*`", ", ".join(v)) for h, v in fam.items()])


def spec_ids(body):
    ids = set()
    for x, y in re.findall(r"\bC(\d+)(?:[–-]C(\d+))?\b", body):
        ids |= set(range(int(x), int(y or x) + 1))
    return ids


def specs(specs_dir=SPECS):
    """Each spec file: (number, title, path, C ids)."""
    out = []
    for p in pathlib.Path(specs_dir).glob("*.md"):
        text = p.read_text(encoding="utf-8")
        num, title = re.search(r"^# (7\.\d+) ([^\n]+)", text, re.M).groups()
        out.append((num, title, p, spec_ids(text.split("\n", 1)[1])))
    return sorted(out, key=lambda s: tuple(int(n) for n in s[0].split(".")))


def _format_id_runs(ids):
    """Format integer C ids as contiguous runs (e.g. 'C2–C17, C19'); a run of one is the single id."""
    sorted_ids = sorted(ids)
    if not sorted_ids:
        return ""
    runs = []
    start = end = sorted_ids[0]
    for i in sorted_ids[1:]:
        if i == end + 1:
            end = i
        else:
            runs.append(f"C{start}" if start == end else f"C{start}–C{end}")
            start = end = i
    runs.append(f"C{start}" if start == end else f"C{start}–C{end}")
    return ", ".join(runs)


def spec_index(specs_dir=SPECS):
    rows = []
    for num, title, p, ids in specs(specs_dir):
        shown = ", ".join(f"C{i}" for i in sorted(ids)) if len(ids) < 12 else _format_id_runs(ids)
        rows.append((num, f"[{title}](design-system/components/{p.name})", shown or "—"))
    return table(["Spec", "File", "Components"], rows)


def contrast_tables(flat, pairs_path=None):
    if pairs_path is None:
        pairs_path = HERE / "contrast_pairs.yaml"
    cfg = yaml.safe_load(pathlib.Path(pairs_path).read_text(encoding="utf-8"))
    grounds = OrderedDict()
    for g in cfg["grounds"]:
        c = T.rgba(flat, g["token"])
        if "opacity" in g:
            c = T.over(c[:3] + (float(T.resolve(flat, g["opacity"])),), grounds[g["over"]])
        else:
            c = c[:3]
        grounds[g["token"]] = c

    def on(token, bg, alpha=1.0):
        c = T.rgba(flat, token)
        c = c[:3] + (c[3] * alpha,)
        return T.over(c, bg) if c[3] < 0.999 else c[:3]

    rows = []
    for f in cfg["foregrounds"]:
        rs = [T.contrast(on(f["token"], bg), bg) for bg in grounds.values()]
        rows.append((f"`{f['token']}`", *(f"{r}:1" for r in rs), f"{f['needs']}:1", "yes" if min(rs) >= f["needs"] else "**no**"))
    main = table(["Foreground", *(f"on `{g}`" for g in grounds), "Needs", "Pass"], rows)
    singles = []
    for s in cfg["singles"]:
        bg = grounds.get(s["background"]) or T.rgba(flat, s["background"])[:3]
        if "over" in s:
            bg = T.over(T.rgba(flat, s["background"]), grounds[s["over"]])
        alpha = float(T.resolve(flat, s["alpha"])) if "alpha" in s else 1.0
        r = T.contrast(on(s["token"], bg, alpha), bg)
        need = "exempt" if s.get("exempt") else f"{s['needs']}:1"
        ok = s.get("exempt") or r >= s["needs"]
        singles.append((s["label"], s.get("background-label", f"`{s['background']}`"), f"{r}:1", need, "yes" if ok else "**no**"))
    return main + "\n\n" + table(["Foreground", "Background", "Ratio", "Needs", "Pass"], singles)


def blocks(flat, root=".", pairs_path=None):
    root_path = pathlib.Path(root)
    return {
        root_path / CORE: {"token-names": token_names(flat), "spec-index": spec_index(root_path / SPECS)},
        root_path / CONTRAST: {"contrast": contrast_tables(flat, pairs_path=pairs_path)},
    }


def apply(text, name, body):
    pat = re.compile(rf"(<!-- generated:{name} [^\n]*-->\n)(.*?)(\n<!-- /generated:{name} -->)", re.S)
    if not pat.search(text):
        raise SystemExit(f"marker for block '{name}' not found")
    return pat.sub(lambda m: m.group(1) + body + m.group(3), text)


def run(check=False, root=".", pairs=None):
    """Refresh every block; with check, write nothing and return the files that are out of date."""
    root_path = pathlib.Path(root)
    flat = T.load(root_path / T.TOKENS)
    pairs_path = pathlib.Path(pairs) if pairs is not None else HERE / "contrast_pairs.yaml"
    stale = []
    for path, bs in blocks(flat, root=root_path, pairs_path=pairs_path).items():
        old = path.read_text(encoding="utf-8")
        new = old
        for name, body in bs.items():
            new = apply(new, name, body)
        if new != old:
            stale.append(path.as_posix())
            if not check:
                path.write_text(new, encoding="utf-8", newline="\n")
    return stale


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report out-of-date blocks; change nothing")
    ap.add_argument("--root", default=".", help="repository root")
    ap.add_argument("--pairs", default=None, help="override contrast_pairs.yaml path")
    a = ap.parse_args(argv)
    stale = run(check=a.check, root=a.root, pairs=a.pairs)
    if a.check:
        print("out of date: " + ", ".join(stale) if stale else "OK: generated blocks are current")
        return 1 if stale else 0
    print("refreshed: " + ", ".join(stale) if stale else "nothing to refresh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
