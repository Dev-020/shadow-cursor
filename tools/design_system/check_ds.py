"""Check the design system docs and docs/tokens.json (convention/design-system §9, in #134's split layout).

1. every alias in tokens.json resolves, with no loops;
2. every token the docs name exists;
3. every code `path:line` the docs cite exists at the commit named in the header's "Code cited at" row;
4. the generated blocks are current (refresh_tables.py --check);
5. every contrast pair that fails has a finding in DESIGN_SYSTEM.md §9;
6. the header names one owner and one source of truth; the decision log has entries and is linked;
7. every relative link between the files resolves;
8. the core stays under 16,000 characters (detail belongs in docs/design-system/).
The files: docs/DESIGN_SYSTEM.md (the core) and every .md under docs/design-system/.

    python -I tools/design_system/check_ds.py
"""
import argparse
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import build_theme  # noqa: E402
import refresh_tables  # noqa: E402
import tokens as T  # noqa: E402

CORE = pathlib.Path("docs/DESIGN_SYSTEM.md")
PREFIX = ("color.", "font.", "space.", "radius.", "border.", "opacity.", "shadow.", "motion.", "component.",
          "neutral.", "lavender.", "paper.", "ink.", "status.", "drawing.", "agent.")
FUTURE = {"src/theme.py"}   # named in the docs as not built yet (the token migration)


# Injectable so tests can pass a fake source reader and tree lister without creating a git repo (Key Rule 7).
def git_read_source(commit, path):
    r = subprocess.run(["git", "show", f"{commit}:{path}"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return None if r.returncode else r.stdout


def git_list_tree(commit):
    return subprocess.run(["git", "ls-tree", "-r", "--name-only", commit], capture_output=True, text=True).stdout.split()


def _run_checks(root=".", read_source=None, list_tree=None, pairs=None):
    root_path = pathlib.Path(root)
    if read_source is None:
        read_source = git_read_source
    if list_tree is None:
        list_tree = git_list_tree

    core_path = root_path / CORE
    problems = []
    core = core_path.read_text(encoding="utf-8")
    ds_files = {core_path: core} | {
        f: f.read_text(encoding="utf-8") for f in sorted((root_path / "docs/design-system").rglob("*.md"))
    }
    doc = "\n".join(ds_files.values())

    flat = T.load(root_path / T.TOKENS)
    for k in flat:
        try:
            T.resolve(flat, k)
        except KeyError as e:
            problems.append(f"alias in {k} -> {{{e.args[0]}}} does not resolve")
        except ValueError as e:
            problems.append(str(e))

    named = set()
    for m in re.finditer(r"`([a-z][a-z0-9\-]*(?:\.[a-z0-9\-]+)+)`", doc):
        n = m.group(1)
        if n.startswith(PREFIX) and not re.search(r"\.(py|qml|md|json|yaml|svg|html|css)$", n):
            named.add(n)
    problems += [f"docs name token `{n}`, not in tokens.json" for n in sorted(named)
                 if n not in flat and not any(k.startswith(n + ".") for k in flat)]

    m = re.search(r"\| Code cited at \| `([0-9a-f]{7,40})`", core)
    if not m:
        problems.append("header: no 'Code cited at' row with a commit")
    commit = m.group(1) if m else "HEAD"
    lines_cache = {}

    def lines_of(path):
        if path not in lines_cache:
            text = read_source(commit, path)
            lines_cache[path] = None if text is None else text.count("\n") + 1
        return lines_cache[path]

    cited = set()
    for line in doc.splitlines():
        last = None
        for mm in re.finditer(r"`?((?:[\w/]+/)?[\w]+\.(?:py|qml))(?::(\d+))?`?|`:(\d+)`", line):
            if mm.group(1):
                last = mm.group(1)
                if mm.group(2):
                    cited.add((last, mm.group(2)))
            elif last and mm.group(3):   # a bare ":NNN" after a file named earlier on the line
                cited.add((last, mm.group(3)))
    tree = list_tree(commit)
    n_checked = 0
    for path, ln in sorted(cited, key=lambda x: (x[0], int(x[1] or 0))):
        cand = [path] if path in tree else [h for h in tree if h.endswith("/" + path)]
        if len(cand) != 1:
            if path not in FUTURE:
                problems.append(f"cited file {path}: {len(cand)} matches at {commit}")
            continue
        n = lines_of(cand[0])
        n_checked += 1
        if ln and n is not None and int(ln) > n:
            problems.append(f"{cand[0]}:{ln} beyond the end ({n} lines) at {commit}")

    stale = refresh_tables.run(check=True, root=root_path, pairs=pairs)
    problems += [f"{p}: generated block out of date (run tools/design_system/refresh_tables.py)" for p in stale]

    if not any("does not resolve" in p or "alias loop" in p for p in problems):
        stale_theme = build_theme.check_stale(root=root_path)
        problems += [f"{p}: theme out of date (run tools/design_system/build_theme.py)" for p in stale_theme]

    contrast = ds_files.get(root_path / "docs/design-system/contrast.md", "")
    fail_fg = {f.strip("`") for f in re.findall(r"^\| (`?[^|]+?`?) \|(?: [^|]+ \|)+ \*\*no\*\* \|$", contrast, re.M)}
    findings = core.split("**Findings**")[1].split("**Keyboard.**")[0] if "**Findings**" in core else ""
    problems += [f"failing pair foreground {f} has no finding in §9" for f in sorted(fail_fg) if f not in findings]

    hdr = core.split("## 2.")[0]
    if hdr.count("| Source of truth |") != 1 or "| Owner | " not in hdr:
        problems.append("header: owner or single source of truth missing")
    log = ds_files.get(root_path / "docs/design-system/decisions.md", "")
    if not re.search(r"^\| 20\d\d-\d\d-\d\d \|", log, re.M) or "design-system/decisions.md" not in core:
        problems.append("decision log empty or not linked from the core")

    n_links = 0
    for f, text in ds_files.items():
        for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text):
            if target.startswith(("http:", "https:", "mailto:")):
                continue
            n_links += 1
            if not (f.parent / target).resolve().exists():
                problems.append(f"{f.as_posix()}: link {target} doesn't resolve")
    if len(core) > 16_000:
        problems.append(f"core is {len(core)} characters; keep it under 16,000 (move detail into docs/design-system/)")

    stats = {
        "files": len(ds_files),
        "core_chars": len(core),
        "tokens": len(flat),
        "named": len(named),
        "commit": commit,
        "checked": n_checked,
        "links": n_links,
        "failing_pairs": len(fail_fg),
    }
    return problems, stats


def check(root=".", read_source=None, list_tree=None, pairs=None) -> list[str]:
    """Check the design system docs and tokens.json under `root`; return a list of problems."""
    problems, _ = _run_checks(root=root, read_source=read_source, list_tree=list_tree, pairs=pairs)
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="repository root")
    ap.add_argument("--pairs", default=None, help="override contrast_pairs.yaml path")
    a = ap.parse_args(argv)
    problems, s = _run_checks(root=a.root, pairs=a.pairs)
    print(f"files {s['files']} (core {s['core_chars']} chars); tokens {s['tokens']}; token names in the docs {s['named']}; "
          f"code citations checked at {s['commit']} {s['checked']}; links {s['links']}; failing pairs {s['failing_pairs']}")
    print("PROBLEMS:" if problems else "OK: no problems")
    for p in problems:
        print(" -", p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
