"""#134: check docs/components.json and docs/COMPONENTS.md against convention/ui-component-list §7, the record
and the design system.

1. both headers' audit id and commit match the record's UI lens;
2. every lens component has a built entry and every built entry is a lens component;
3. ids are unique across built and planned, and record-id equals id (first list);
4. every `uses`, variant, state and part evidence `path:line` exists at the commit; a part's line holds its search text;
5. statuses follow §3 (built `null (behind)`, planned `specified` or `planned`), every spec file has an entry,
   and every spec link is a spec file;
6. every lens gap is in the data and under Not shown in the index;
7. the index has one row per entry, and its Planned block equals the data's planned entries;
8. every term the retired UI_NOMENCLATURE.md defines is in the list (also-called, parts, not-in-code)
   or in docs/design-system/words.md.
Usage:
    python -I tools/design_system/check_components.py --record docs/audits/2026-11-14-96b04ba
"""
import argparse
import json
import pathlib
import re
import subprocess
import sys

import yaml


# Injectable so tests can pass a fake source reader without creating a git repo (Key Rule 7).
def git_read_source(commit, path):
    r = subprocess.run(["git", "show", f"{commit}:{path}"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return None if r.returncode else r.stdout


def _default_record(root_path: pathlib.Path, data: dict) -> pathlib.Path:
    audits = root_path / "docs/audits"
    if audits.is_dir():
        candidates = sorted(
            (p for p in audits.iterdir()
             if p.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}-", p.name) and (p / "lens-ui.md").is_file()),
            key=lambda p: p.name,
            reverse=True,
        )
        if candidates:
            return candidates[0]
    return pathlib.Path(data["record"])


def _run_checks(root=".", read_source=None, record=None):
    root_path = pathlib.Path(root)
    if read_source is None:
        read_source = git_read_source
    here = pathlib.Path(__file__).parent
    problems = []
    data = json.loads((root_path / "docs/components.json").read_text(encoding="utf-8"))
    index = (root_path / "docs/COMPONENTS.md").read_text(encoding="utf-8")

    rec_arg = pathlib.Path(record) if record is not None else _default_record(root_path, data)
    rec = rec_arg if rec_arg.is_absolute() else root_path / rec_arg

    lens = (rec / "lens-ui.md").read_text(encoding="utf-8")
    lens_head = yaml.safe_load(lens.split("---\n")[1])
    results = yaml.safe_load(re.findall(r"```yaml\n(.*?)```", lens.split("## Results")[1], re.S)[0])
    gaps = yaml.safe_load(re.findall(r"```yaml\n(.*?)```", lens.split("## Gaps")[1], re.S)[0])["gaps"]
    commit = lens_head["audit-id"].rsplit("-", 1)[1]

    ih = yaml.safe_load(index.split("---\n")[1])
    for name, h in (("components.json", data), ("COMPONENTS.md", ih)):
        if h["audit-id"] != lens_head["audit-id"] or str(h["commit"]) != commit:
            problems.append(f"{name}: audit-id/commit {h['audit-id']} {h['commit']} differ from the record")

    built = {e["id"]: e for e in data["entries"]}
    planned = {e["id"]: e for e in data["planned"]}
    if len(built) != len(data["entries"]) or set(built) & set(planned):
        problems.append("duplicate ids")
    lens_by_id = {c["id"]: c for c in results["components"]}
    lens_ids = set(lens_by_id)
    problems += [f"lens component {x} has no built entry" for x in sorted(lens_ids - set(built))]
    problems += [f"built entry {x} is not a lens component" for x in sorted(set(built) - lens_ids)]
    problems += [f"{k}: record-id {e.get('record-id')} differs" for k, e in built.items() if e.get("record-id") != k]

    ds_reviewed = re.search(
        r"\| Last reviewed \| (\S+) \|",
        (root_path / "docs/DESIGN_SYSTEM.md").read_text(encoding="utf-8"),
    ).group(1)
    lens_ds = results.get("design-system")
    behind = (lens_ds is None) or (str(ds_reviewed) > str(lens_ds.get("last-reviewed", "")))

    src = {}

    def line_of(ev):
        path, _, ln = str(ev).rpartition(":")
        if path not in src:
            text = read_source(commit, path)
            src[path] = text.splitlines() if text is not None else None
        if src[path] is None:
            return None
        first = int(re.split(r"[-,]", ln)[0])
        return src[path][first - 1] if 0 < first <= len(src[path]) else None

    names = yaml.safe_load((here / "names.yaml").read_text(encoding="utf-8"))
    n_ev = 0
    for k, e in built.items():
        for group in ("uses", "variants", "states"):
            for item in e.get(group) or []:
                for ev in str(item.get("evidence") or "").split(","):
                    ev = ev.strip()
                    if not ev:
                        problems.append(f"{k} {group} {item.get('name') or item.get('id')}: no evidence")
                        continue
                    if ":" not in ev:   # a bare line after a comma, e.g. "src/hud.py:3424,3653"
                        continue
                    n_ev += 1
                    if line_of(ev) is None:
                        problems.append(f"{k} {group}: {ev} not at {commit}")
        finds = {p["name"]: p["find"] for p in names["components"].get(k, {}).get("parts") or []}
        for p in e.get("parts") or []:
            if p["evidence"] is None:
                if "not found by name" not in p["note"]:
                    problems.append(f"{k} part {p['name']}: no evidence and not marked")
                continue
            n_ev += 1
            ln = line_of(p["evidence"])
            if ln is None or finds.get(p["name"], "\0") not in ln:
                problems.append(f"{k} part {p['name']}: {p['evidence']} doesn't hold its search text")
        if behind:
            if e.get("status") != "null (behind)":
                problems.append(f"{k}: status {e.get('status')}, expected null (behind) (design system newer than the record)")
        else:
            expected = lens_by_id[k].get("status") if k in lens_by_id else None
            if expected not in ("matches", "drifts", "not-covered") or e.get("status") != expected:
                problems.append(f"{k}: status {e.get('status')}, expected {expected}")
    problems += [f"planned {k}: status {e.get('status')}" for k, e in planned.items() if e.get("status") not in ("specified", "planned")]

    spec_files = {p.relative_to(root_path).as_posix() for p in (root_path / "docs/design-system/components").glob("*.md")}
    used = set()
    for k, e in list(built.items()) + list(planned.items()):
        sp = e.get("spec")
        for s in (sp if isinstance(sp, list) else [sp] if sp else []):
            used.add(s)
            if s not in spec_files:
                problems.append(f"{k}: spec {s} is not a spec file")
    problems += [f"spec {s} has no entry" for s in sorted(spec_files - used)]

    gap_ids = {g["id"] for g in data["gaps"]}
    not_shown = index.split("## Not shown")[1]
    for g in gaps:
        if g["id"] not in gap_ids:
            problems.append(f"lens gap {g['id']} missing from components.json")
        if f"**{g['id']}**" not in not_shown:
            problems.append(f"lens gap {g['id']} not under Not shown")

    rows = re.findall(r"^\| (C\d+) \|", index.split("## Index")[1].split("## Planned")[0], re.M)
    if sorted(rows) != sorted(list(built) + list(planned)):
        problems.append(f"index rows ({len(rows)}) don't match the entries ({len(built) + len(planned)})")
    blk = index.split("<!-- planned:start -->")[1].split("<!-- planned:end -->")[0]
    if (yaml.safe_load(re.findall(r"```yaml\n(.*?)```", blk, re.S)[0]) or []) != data["planned"]:
        problems.append("the index's Planned block differs from components.json's planned entries")

    old = read_source(commit, "docs/UI_NOMENCLATURE.md") or ""
    terms = set(re.findall(r"\*\*`([^`]+)`\*\*", old))
    words_file = root_path / "docs/design-system/words.md"
    words = words_file.read_text(encoding="utf-8").lower() if words_file.exists() else ""
    listed = json.dumps(data, ensure_ascii=False)
    missing = []
    for t in sorted(terms):
        parts = [w.strip() for w in re.split(r"[/(),]", t) if w.strip()]
        in_list = any(re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", listed) for w in parts)
        in_words = any(w.lower().replace("_", " ") in words.replace("_", " ") or w.lower() in words for w in parts)
        if not (in_list or in_words):
            missing.append(t)
    problems += [f"old nomenclature term `{t}` is in neither the list nor words.md" for t in missing]

    stats = {
        "built": len(built),
        "planned": len(planned),
        "n_ev": n_ev,
        "spec_files": len(spec_files),
        "with_entries": len(used & spec_files),
        "terms": len(terms),
        "gaps": len(gaps),
        "index_chars": len(index),
    }
    return problems, stats


def check(root=".", read_source=None, record=None) -> list[str]:
    """Check docs/components.json and docs/COMPONENTS.md under `root`; return a list of problems."""
    problems, _ = _run_checks(root=root, read_source=read_source, record=record)
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--record", default=None, help="audit record folder (defaults to newest UI lens record)")
    ap.add_argument("--root", default=".", help="repository root")
    a = ap.parse_args(argv)
    problems, s = _run_checks(root=a.root, record=a.record)
    print(f"built {s['built']}; planned {s['planned']}; evidence lines checked {s['n_ev']}; spec files {s['spec_files']} "
          f"(with entries {s['with_entries']}); old terms {s['terms']}; gaps {s['gaps']}; index {s['index_chars']} chars")
    print("PROBLEMS:" if problems else "OK: no problems")
    for p in problems:
        print(" -", p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
