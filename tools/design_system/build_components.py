"""#134: build the component list (convention/ui-component-list 0.2.0) from the audit record.

Inputs:
  <record>/lens-ui.md                  the UI lens results (components, raw-value ids, gaps)
  <record>/core.md                     unit paths and purposes, renders relations and their evidence
  docs/design-system/components/*.md   the specs and the C ids each names (fills `spec`; adds `specified` entries)
  names.yaml                           the retired UI_NOMENCLATURE.md's names, mapped onto components
  docs/COMPONENTS.md (if present)      its Planned block, which is kept by hand and carried over
Outputs:
  docs/components.json   every built entry with the convention's §4 fields; removed entries; the gaps
  docs/COMPONENTS.md     the short index: one line per entry, the hand-kept Planned block, Removed, Not shown

Usage:
    python -I tools/design_system/build_components.py --record docs/audits/2026-11-14-96b04ba --date 2026-11-16
"""
import argparse
import json
import pathlib
import re
import subprocess
from collections import OrderedDict

import yaml

KIND_ORDER = {"screen": 0, "composite": 1, "primitive": 2}


# Injectable so tests can pass a fake source reader without creating a git repo (Key Rule 7).
def git_read_source(commit, path):
    r = subprocess.run(["git", "show", f"{commit}:{path}"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return None if r.returncode else r.stdout


def yaml_blocks(text):
    return [yaml.safe_load(b) for b in re.findall(r"```yaml\n(.*?)```", text, re.S)]


def unit_matches(u: str, unit_id: str) -> bool:
    """Return True if raw-value unit `u` belongs to `unit_id` (exact, dotted child, or QML `:id`)."""
    return u == unit_id or u.startswith(unit_id + ".") or u.startswith(unit_id + ":")


def build(record, date, root=".", read_source=None):
    """Build docs/components.json and docs/COMPONENTS.md under `root` from `record`."""
    here = pathlib.Path(__file__).parent
    root_path = pathlib.Path(root)
    if read_source is None:
        read_source = git_read_source

    rec_arg = pathlib.Path(record)
    rec = rec_arg if rec_arg.is_absolute() else root_path / rec_arg
    try:
        rec_rel = rec.relative_to(root_path).as_posix().rstrip("/")
    except ValueError:
        rec_rel = rec_arg.as_posix().rstrip("/")

    INDEX = root_path / "docs/COMPONENTS.md"
    DATA = root_path / "docs/components.json"
    SPECS = root_path / "docs/design-system/components"

    lens_text = (rec / "lens-ui.md").read_text(encoding="utf-8")
    lens_head = yaml.safe_load(lens_text.split("---\n")[1])
    results = yaml_blocks(lens_text.split("## Results")[1].split("## Findings")[0])[0]
    gaps = yaml_blocks(lens_text.split("## Gaps")[1])[0]["gaps"]
    audit_id = lens_head["audit-id"]
    commit = audit_id.rsplit("-", 1)[1]
    core = (rec / "core.md").read_text(encoding="utf-8")

    def core_list(section):
        body = core.split(f"## {section}\n")[1].split("\n## ")[0]
        out = []
        for blk in re.findall(r"```yaml\n(.*?)```", body, re.S):
            v = yaml.safe_load(blk)
            out += v if isinstance(v, list) else next(iter(v.values()))
        return out

    units = {u["id"]: u for u in core_list("Units")}
    rels = {r["id"]: r for r in core_list("Relations")}

    ds_reviewed = re.search(
        r"\| Last reviewed \| (\S+) \|",
        (root_path / "docs/DESIGN_SYSTEM.md").read_text(encoding="utf-8"),
    ).group(1)
    lens_ds = results.get("design-system")
    behind = (lens_ds is None) or (str(ds_reviewed) > str(lens_ds.get("last-reviewed", "")))

    specs = []
    for p in sorted(SPECS.glob("*.md")):
        text = p.read_text(encoding="utf-8")
        num, title = re.search(r"^# (7\.\d+) ([^\n]+)", text, re.M).groups()
        body = text.split("\n", 3)[-1]
        ids = set()
        for x, y in re.findall(r"\bC(\d+)(?:[–-]C(\d+))?\b", body):
            ids |= set(range(int(x), int(y or x) + 1))
        pm = re.search(r"\*\*Purpose:\*\* ([^\n]+)", body)
        try:
            link = p.relative_to(root_path).as_posix()
        except ValueError:
            link = p.as_posix()
        specs.append({"num": num, "title": title, "link": link, "ids": ids, "purpose": pm.group(1) if pm else title})

    names = yaml.safe_load((here / "names.yaml").read_text(encoding="utf-8"))
    src_cache = {}

    def find_line(path, needle):
        if path not in src_cache:
            text = read_source(commit, path)
            src_cache[path] = text.splitlines() if text is not None else []
        for i, line in enumerate(src_cache[path], 1):
            if needle in line:
                return f"{path}:{i}"
        return None

    raw_by_unit = {}
    for v in results["raw-values"]:
        for u in v.get("units") or []:
            raw_by_unit.setdefault(u, []).append(v["id"])

    def raws_for(unit):
        out = []
        for u, ids in raw_by_unit.items():
            if unit_matches(u, unit):
                out += [i for i in ids if i not in out]
        return sorted(out, key=lambda x: int(x[1:]))

    def spec_of(n):
        sp = [s["link"] for s in specs if n in s["ids"]]
        return sp[0] if len(sp) == 1 else (sp or None)

    # Previous list (convention/ui-component-list 0.2.0 §5 step 3): keep stable C ids and removed history
    prev_data = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else None
    prev_entries = list(prev_data.get("entries") or []) if prev_data else []
    prev_removed = list(prev_data.get("removed") or []) if prev_data else []
    prev_date = prev_data.get("date") if prev_data else None
    planned = []
    if INDEX.exists():
        index_text = INDEX.read_text(encoding="utf-8")
        if prev_date is None and index_text.startswith("---\n"):
            ih = yaml.safe_load(index_text.split("---\n")[1]) or {}
            prev_date = str(ih["date"]) if ih.get("date") else None
        if "<!-- planned:start -->" in index_text:
            blk = index_text.split("<!-- planned:start -->")[1].split("<!-- planned:end -->")[0]
            planned = [OrderedDict(x) for x in (yaml_blocks(blk) or [[]])[0] or []]

    def _outside_key(outside, name):
        out = tuple(outside) if isinstance(outside, list) else outside
        return (out, name)

    prev_by_unit = {e["unit"]: e for e in prev_entries if e.get("unit")}
    prev_by_outside_name = {_outside_key(e["outside"], e["name"]): e for e in prev_entries if e.get("outside")}
    prev_outside_by_name = {}
    for e in prev_entries:
        if e.get("outside"):
            prev_outside_by_name.setdefault(e["name"], []).append(e)

    matched_prev_ids = set()
    matched_planned_ids = set()
    all_known_ids = {
        int(e["id"][1:])
        for e in (prev_entries + planned + prev_removed)
        if isinstance(e.get("id"), str) and re.fullmatch(r"C\d+", e["id"])
    }
    next_id = max(all_known_ids, default=0) + 1

    def _match_prev(c):
        if "unit" in c:
            uid = c["unit"]
            pe = prev_by_unit.get(uid)
            if pe and pe["id"] not in matched_prev_ids:
                return pe
            was = units.get(uid, {}).get("was")
            if isinstance(was, str):
                was = [was]
            for old_uid in was or []:
                pe = prev_by_unit.get(old_uid)
                if pe and pe["id"] not in matched_prev_ids:
                    return pe
            return None
        key = _outside_key(c.get("outside"), c.get("name"))
        pe = prev_by_outside_name.get(key)
        if pe and pe["id"] not in matched_prev_ids:
            return pe
        for pe in prev_outside_by_name.get(c.get("name"), []):
            if pe["id"] not in matched_prev_ids:
                return pe
        return None

    def _match_planned(c):
        for p in planned:
            if p["id"] in matched_planned_ids:
                continue
            if p.get("name") == c.get("name"):
                return p
        return None

    built = []
    for c in results["components"]:
        record_id = c["id"]
        planned_as = None
        pe = _match_prev(c)
        if pe is not None:
            cid = pe["id"]
            matched_prev_ids.add(cid)
            planned_as = pe.get("planned-as")
        else:
            pl = _match_planned(c)
            if pl is not None:
                cid = pl["id"]
                matched_planned_ids.add(cid)
                planned_as = prev_date or date
                print(f"planned -> built: {cid} {c['name']} (planned-as {planned_as})")
            else:
                cid = f"C{next_id}"
                next_id += 1

        e = OrderedDict([("id", cid), ("record-id", record_id), ("name", c["name"]), ("kind", c["kind"])])
        if "unit" in c:
            path = c["unit"].split(":")[0]
            e["unit"] = c["unit"]
            e["path"] = path
            e["purpose"] = units.get(c["unit"], {}).get("purpose") or units.get(path, {}).get("purpose")
        else:
            path = None
            e["outside"] = c["outside"]
            e["path"] = "—"
            e["purpose"] = f"Qt's {c['name'].split(' ')[0]}, used without a project wrapper: " + "; ".join(c.get("roles") or [])
            e["at"] = c.get("at", [])
        nm = names["components"].get(cid, {})
        if nm.get("also-called"):
            e["also-called"] = nm["also-called"]
        if nm.get("note"):
            e["note"] = nm["note"]
        if nm.get("parts"):
            e["parts"] = []
            for p in nm["parts"]:
                ev = find_line(path, p["find"]) if path else None
                e["parts"].append({"name": p["name"], "evidence": ev, "note": p["note"] + ("" if ev else " (not found by name in the code)")})
        e["uses"] = [{"id": r, "evidence": str(rels[r]["evidence"]).split(",")[0].strip()} for r in c.get("uses") or []]
        e["variants"] = c.get("variants") or []
        e["states"] = c.get("states") or []
        e["props"] = c.get("props") or []
        e["raw-values"] = raws_for(c["unit"]) if "unit" in c else []
        e["spec"] = spec_of(int(cid[1:]))
        e["status"] = "null (behind)" if behind else c["status"]
        for k in ("built-with", "card", "confidence"):
            if c.get(k):
                e[k] = c[k]
        if planned_as is not None:
            e["planned-as"] = str(planned_as)
        built.append(e)

    # planned: remaining entries from the index's hand-kept block, plus one `specified` entry per spec no entry carries
    planned = [p for p in planned if p["id"] not in matched_planned_ids]
    removed = list(prev_removed)
    removed_ids = {r["id"] for r in removed}
    for pe in prev_entries:
        if pe["id"] not in matched_prev_ids and pe["id"] not in removed_ids:
            removed.append(OrderedDict([("id", pe["id"]), ("name", pe["name"]), ("record", audit_id)]))
            removed_ids.add(pe["id"])

    have_spec = {s for e in built + planned for s in ([e["spec"]] if isinstance(e.get("spec"), str) else e.get("spec") or [])}
    for s in specs:
        if s["link"] in have_spec:
            continue
        planned.append(OrderedDict([("id", f"C{next_id}"), ("name", s["title"]), ("kind", "primitive"), ("purpose", s["purpose"]),
                                    ("spec", s["link"]), ("status", "specified"),
                                    ("note", "built today only as copies inside other components (the spec lists them); no component of its own yet")]))
        next_id += 1

    def sort_key(e):
        return (KIND_ORDER[e["kind"]], e["name"].lower(), int(e["id"][1:]))

    built.sort(key=sort_key)
    planned.sort(key=sort_key)

    if lens_ds is None:
        ds_val = None
        ds_note = (f"the lens ran in inventory mode; docs/DESIGN_SYSTEM.md (last reviewed {ds_reviewed}) came after it, "
                   "so every built status is 'null (behind)' until the UI lens runs in judged mode")
        ds_front = f"null   # the lens ran in inventory mode; docs/DESIGN_SYSTEM.md (last reviewed {ds_reviewed}) came after it"
        status_para = ("**Status `null (behind)`:** the design system was approved after this audit, so no component has been compared\n"
                       "with it yet (#134 Phase 6).")
    elif behind:
        ds_val = OrderedDict([("path", lens_ds["path"]), ("last-reviewed", str(lens_ds["last-reviewed"]))])
        ds_note = (f"the design system (last reviewed {ds_reviewed}) is newer than the lens ({lens_ds.get('last-reviewed')}), "
                   "so every built status is 'null (behind)' until the UI lens runs in judged mode")
        ds_front = f"{{ path: \"{lens_ds['path']}\", last-reviewed: {lens_ds['last-reviewed']} }}   # behind: docs/DESIGN_SYSTEM.md (last reviewed {ds_reviewed}) is newer"
        status_para = (f"**Status `null (behind)`:** docs/DESIGN_SYSTEM.md (last reviewed {ds_reviewed}) is newer than the lens\n"
                       f"({lens_ds.get('last-reviewed')}), so no component has current judged statuses.")
    else:
        ds_val = OrderedDict([("path", lens_ds["path"]), ("last-reviewed", str(lens_ds["last-reviewed"]))])
        ds_note = None
        ds_front = f"{{ path: \"{lens_ds['path']}\", last-reviewed: {lens_ds['last-reviewed']} }}"
        status_para = f"**Status:** compared against `docs/DESIGN_SYSTEM.md` (last reviewed {ds_reviewed}) in `{audit_id}`."

    data_items = [
        ("type", "component-list"),
        ("audit-id", audit_id), ("commit", commit), ("record", f"{rec_rel}/"), ("date", date),
        ("design-system", ds_val),
    ]
    if ds_note is not None:
        data_items.append(("design-system-note", ds_note))
    data_items += [
        ("built-by", "tools/design_system/build_components.py"),
        ("generated", "do not edit: correct the audit record or tools/design_system/names.yaml and rebuild; planned entries are kept in docs/COMPONENTS.md"),
        ("raw-values-source", f"{rec_rel}/lens-ui.md (raw-values, by V id)"),
        ("entries", built),
        ("removed", removed),
        ("gaps", gaps),
        ("not-in-code", names.get("not-in-code", [])),
    ]
    data = OrderedDict(data_items)
    DATA.parent.mkdir(parents=True, exist_ok=True)
    DATA.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    def esc(s):
        return str(s).replace("|", "\\|")

    def spec_cell(sp):
        if not sp:
            return "—"
        sp = [sp] if isinstance(sp, str) else sp
        return ", ".join(f"[{next(s['num'] for s in specs if s['link'] == x)}]({x.removeprefix('docs/')})" for x in sp)

    rows = ["| Id | Name | Also called | Kind | Path | Status | Spec |", "|---|---|---|---|---|---|---|"]
    for e in sorted(built + planned, key=sort_key):
        path_cell = f"`{e['path']}`" if e.get("path") and e["path"] != "—" else "—"
        rows.append(f"| {e['id']} | {esc(e['name'])} | {esc(', '.join(e.get('also-called', [])) or '—')} | {e['kind']} | "
                    f"{path_cell} | {e['status']} | {spec_cell(e.get('spec'))} |")
    planned_yaml = yaml.safe_dump([dict(x) for x in planned], sort_keys=False, allow_unicode=True, width=120).rstrip()
    removed_block = "\n".join(f"- **{r['id']}** {esc(r['name'])} (removed in {r['record']})" for r in removed) if removed else "None."
    gap_lines = [f"- **{g['id']}** {esc(g['area'])}" for g in gaps]
    gap_lines += [f"- Old name `{t['term']}`: no code by that name at {commit}." for t in names.get("not-in-code", [])]

    index = f"""---
type: component-list
audit-id: {audit_id}
commit: {commit}
record: "{rec_rel}/"
date: {date}
design-system: {ds_front}
data: docs/components.json
built-by: "tools/design_system/build_components.py"
---

# Shadow Cursor components

Built from audit {audit_id} at commit {commit}. To check freshness:
`git diff --name-only {commit}..HEAD`

**How to use this.** Find the component in the index below before making a new one. Its full entry (code path,
purpose, what uses it with the line, variants, states, props, named parts, raw-value ids) is in
[`docs/components.json`](components.json):
- one entry: `jq '.entries[] | select(.id == "C50")' docs/components.json`, or by name: `select(.name | test("HUD"; "i"))`;
- without jq: `grep -n '"id": "C50"' docs/components.json`, then read from that line.

The spec says how it should look ([`design-system/components/`](design-system/components/), linked in the Spec
column); the tokens are in [`tokens.json`](tokens.json).

{status_para} **Generated:** this index and `components.json` are rebuilt from the audit record and
`tools/design_system/names.yaml`; only the Planned block below is kept by hand. **Raw values** stay in the
audit record ([`lens-ui.md`](audits/{rec.name}/lens-ui.md), `raw-values`); entries list their `V` ids.

## Index

{chr(10).join(rows)}

## Planned

Kept by hand: add or edit entries in this block (the build carries it over and adds a `specified` entry for any
spec with no component). Fields: `id` (next free `C<n>`), `name`, `kind`, `purpose`, `spec`, `status`, `note`.

<!-- planned:start -->
```yaml
{planned_yaml}
```
<!-- planned:end -->

## Removed

{removed_block}

## Not shown

The audit's gaps (details in `components.json` → `gaps`):

{chr(10).join(gap_lines)}
"""
    INDEX.write_text(index, encoding="utf-8", newline="\n")
    return INDEX, len(index), DATA, DATA.stat().st_size, len(built), len(planned)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--record", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--root", default=".", help="repository root")
    a = ap.parse_args(argv)
    idx, idx_len, data_path, data_size, n_built, n_planned = build(a.record, a.date, root=a.root)
    print(f"{idx}: {idx_len} chars; {data_path}: {data_size} bytes; {n_built} built, {n_planned} planned")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
