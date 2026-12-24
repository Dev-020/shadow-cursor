"""Import cycle check (#142), built from internal notes.

Scans `src/` and `tools/` using Python's `ast` only (never imports scanned modules).
Ignores `TYPE_CHECKING` imports; counts both top-level and function-level imports.
Importing a submodule from outside its package also counts as importing that package's `__init__.py`.
Allows exactly two known orchestration cycles by exact file set:
  - src/orchestration/ledger.py, policy.py, worktree.py
  - src/orchestration/orchestrator.py, orchestrator_session.py
Any other cycle (including a new file joining an allowed cycle) causes exit code 1.

Usage:
  python tools/check_import_cycles.py [--root .]
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

SCAN = ("src", "tools")

ALLOWED_CYCLES: frozenset[frozenset[str]] = frozenset({
    frozenset({
        "src/orchestration/ledger.py",
        "src/orchestration/policy.py",
        "src/orchestration/worktree.py",
    }),
    frozenset({
        "src/orchestration/orchestrator.py",
        "src/orchestration/orchestrator_session.py",
    }),
})


def module_index(root: Path, scan: tuple[str, ...] = SCAN) -> dict[str, str]:
    """Dotted module name -> repo-relative POSIX path, for every .py under `scan`."""
    index: dict[str, str] = {}
    for top in scan:
        base = root / top
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(root)
            parts = list(rel.with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            index[".".join(parts)] = rel.as_posix()
    return index


def _package_of(rel: str) -> list[str]:
    parts = list(Path(rel).with_suffix("").parts)
    return parts[:-1]


class _ImportVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.found: list[tuple[str, list[str], int, int, str]] = []
        self._depth = 0
        self._type_checking = 0

    def _scope(self) -> str:
        if self._type_checking:
            return "type-checking"
        return "function" if self._depth else "top"

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        self._depth += 1
        self.generic_visit(node)
        self._depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        test = node.test
        is_tc = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )
        if is_tc:
            self._type_checking += 1
            for child in node.body:
                self.visit(child)
            self._type_checking -= 1
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802
        for alias in node.names:
            self.found.append((alias.name, [], 0, node.lineno, self._scope()))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802
        self.found.append(
            (node.module or "", [a.name for a in node.names], node.level, node.lineno, self._scope())
        )


def resolve(index: dict[str, str], rel: str, module: str, names: list[str], level: int) -> list[str]:
    if level:
        pkg = _package_of(rel)
        if level > 1:
            pkg = pkg[: max(0, len(pkg) - (level - 1))]
        base = ".".join(pkg + ([module] if module else []))
    else:
        base = module
    targets: list[str] = []
    for name in names:
        sub = f"{base}.{name}" if base else name
        if sub in index:
            targets.append(index[sub])
    if base in index and (not names or len(targets) < len(names)):
        targets.append(index[base])
    if not targets and not level:
        parts = base.split(".")
        while parts:
            cand = ".".join(parts)
            if cand in index:
                targets.append(index[cand])
                break
            parts.pop()
    targets.extend(_entered_package_inits(index, rel, targets))
    return sorted(set(targets))


def _entered_package_inits(index: dict[str, str], rel: str, targets: list[str]) -> list[str]:
    """The `__init__.py` of each ancestor package of `targets` that `rel` is not already inside.

    Python runs those before the target module, so a cycle can close through one of them. The packages
    holding `rel` are left out: they are already being imported, and counting them would report every
    package that re-exports its own submodules as a cycle.
    """
    own = _package_of(rel)
    inits: list[str] = []
    for target in targets:
        parts = _package_of(target)
        for depth in range(1, len(parts) + 1):
            name = ".".join(parts[:depth])
            if parts[:depth] != own[:depth] and name in index:
                inits.append(index[name])
    return inits


def tarjan(nodes: list[str], edges: dict[str, set[str]]) -> list[list[str]]:
    sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))
    index_of: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on: set[str] = set()
    out: list[list[str]] = []
    counter = [0]

    def strong(v: str) -> None:
        index_of[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in edges.get(v, ()):
            if w not in index_of:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index_of[w])
        if low[v] == index_of[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                out.append(sorted(comp))

    for n in nodes:
        if n not in index_of:
            strong(n)
    return sorted(out, key=lambda c: (-len(c), c))


def find_cycles(root: Path) -> tuple[list[list[str]], list[dict[str, str]]]:
    """Returns `(cycles, parse_errors)` for `src/` and `tools/` under `root`.

    Includes top-level and function-level imports; ignores `TYPE_CHECKING` imports.
    """
    index = module_index(root)
    files = sorted(set(index.values()))
    edges: dict[str, set[str]] = {f: set() for f in files}
    errors: list[dict[str, str]] = []
    for rel in files:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            errors.append({"file": rel, "error": str(exc)})
            continue
        visitor = _ImportVisitor()
        visitor.visit(tree)
        for module, names, level, _line, scope in visitor.found:
            if scope == "type-checking":
                continue
            for target in resolve(index, rel, module, names, level):
                if target != rel:
                    edges[rel].add(target)
    return tarjan(files, edges), errors


def check_cycles(
    root: Path,
    allowed: frozenset[frozenset[str]] = ALLOWED_CYCLES,
) -> tuple[list[list[str]], list[dict[str, str]]]:
    """Returns `(disallowed_cycles, parse_errors)` under `root`."""
    cycles, errors = find_cycles(root)
    disallowed = [cycle for cycle in cycles if frozenset(cycle) not in allowed]
    return disallowed, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check for disallowed import cycles in src/ and tools/.")
    parser.add_argument("--root", default=".", help="Repository root to scan (default: .)")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    disallowed, errors = check_cycles(root)
    if errors:
        for err in errors:
            print(f"Parse error in {err['file']}: {err['error']}", file=sys.stderr)
        return 1
    if disallowed:
        print(f"Found {len(disallowed)} disallowed import cycle(s):")
        for cycle in disallowed:
            print(f"  - ({len(cycle)} files): {', '.join(cycle)}")
        return 1
    print("OK: no disallowed import cycles found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
