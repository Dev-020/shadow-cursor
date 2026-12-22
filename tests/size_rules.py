"""Pure static AST rules for classifying pytest tests by size (small, medium, large).

Used by `internal notes` and tested in
``tests/test_conftest_guards.py``. Never imports test modules or ``src``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Iterable


@dataclass(frozen=True)
class Classification:
    """Result of classifying a single test function."""

    size: str  # "small" | "medium" | "large"
    evidence: list[str] = field(default_factory=list)
    unclear: bool = False


# ---------------------------------------------------------------------------
# Signal tables
# ---------------------------------------------------------------------------

MEDIUM_FIXTURE_NAMES: frozenset[str] = frozenset({
    "tmp_path",
    "tmp_path_factory",
    "tmpdir",
    "tmpdir_factory",
    "app",
    "qapp",
    "qtbot",
    "qt_app",
    "qapp_cls",
})

MEDIUM_CALL_NAMES: frozenset[str] = frozenset({
    "Popen",
    "settle",
    "_settle",
    "processEvents",
    "sleep",
    "mkdtemp",
    "mkstemp",
    "TemporaryDirectory",
    "NamedTemporaryFile",
    "SpooledTemporaryFile",
    "QApplication",
    "QGuiApplication",
    "QWidget",
    "QWindow",
    "QMainWindow",
    "QDialog",
    "QQuickWindow",
    "QQuickView",
    "QSystemTrayIcon",
    "QThread",
    "QThreadPool",
    "QProcess",
    "QTcpServer",
    "QTcpSocket",
    "QLocalServer",
    "QLocalSocket",
    "Thread",
    "ThreadPoolExecutor",
    "ProcessPoolExecutor",
    "TestClient",
    "Ledger",
    "RunLedger",
})

MEDIUM_ATTR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("subprocess", "subprocess"),
    ("threading", "threading"),
    ("concurrent.futures", "concurrent.futures"),
    ("socket", "socket"),
    ("uvicorn", "uvicorn"),
    ("websockets", "websockets"),
    ("http", "http"),
    ("urllib.request", "urllib.request"),
    ("httpx", "httpx"),
    ("aiohttp", "aiohttp"),
)

MEDIUM_METHOD_NAMES: frozenset[str] = frozenset({
    "write_text",
    "write_bytes",
    "mkdir",
    "touch",
    "unlink",
    "rmdir",
    "processEvents",
    "qWait",
})

MEDIUM_MODULE_IMPORTS: frozenset[str] = frozenset({
    "subprocess",
    "uvicorn",
    "websockets",
    "socket",
    "fake_claude",
    "fake_agy",
    "fake_hermes",
    "fake_pi",
    "fake_worker",
    "fake_worker_committing",
    "fake_middleman",
    "fake_middleman_agy",
})

MEDIUM_NAME_SUBSTRINGS: tuple[str, ...] = (
    "fake_claude",
    "fake_agy",
    "fake_hermes",
    "fake_pi",
    "fake_worker",
    "fake_middleman",
)

MEDIUM_STRING_LITERALS: tuple[str, ...] = (
    "fake_claude.py",
    "fake_agy.py",
    "fake_hermes.py",
    "fake_pi.py",
    "fake_worker.py",
    "fake_worker_committing.py",
)

WRITE_MODES: frozenset[str] = frozenset({
    "w", "wb", "wt", "w+", "w+b", "wb+",
    "a", "ab", "at", "a+", "a+b", "ab+",
    "x", "xb", "xt", "x+", "x+b", "xb+",
    "r+", "r+b", "rb+",
})

LARGE_STRING_LITERALS: tuple[str, ...] = (
    "SHADOW_CURSOR_DESKTOP_TESTS",
)

LARGE_WIN32_DESKTOP_ATTRS: frozenset[str] = frozenset({
    "GetForegroundWindow",
    "SetForegroundWindow",
    "WindowFromPoint",
    "EnumWindows",
    "GetWindowThreadProcessId",
    "GetAncestor",
})

LARGE_REAL_CLI_NAMES: frozenset[str] = frozenset({
    "claude",
    "agy",
    "hermes",
    "pi",
})

QT_WIDGET_MODULES: tuple[str, ...] = (
    "PyQt6.QtWidgets",
    "PyQt6.QtQuick",
)

QT_GUI_WINDOW_SURFACE_CLASSES: frozenset[str] = frozenset({
    "QGuiApplication",
    "QWindow",
    "QOffscreenSurface",
    "QOpenGLContext",
    "QPaintDeviceWindow",
    "QRasterWindow",
    "QOpenGLWindow",
    "QSurface",
    "QBackingStore",
    "QScreen",
})


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------

def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return None


def _is_fixture_decorator(dec: ast.AST) -> tuple[bool, bool]:
    """Return (is_fixture, is_autouse)."""
    if isinstance(dec, ast.Name) and dec.id == "fixture":
        return True, False
    if isinstance(dec, ast.Attribute) and dec.attr == "fixture":
        return True, False
    if isinstance(dec, ast.Call):
        is_fix, _ = _is_fixture_decorator(dec.func)
        if not is_fix:
            return False, False
        autouse = any(
            kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True
            for kw in dec.keywords
        )
        return True, autouse
    return False, False


def _usefixtures_names(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> list[str]:
    names: list[str] = []
    for dec in node.decorator_list:
        if isinstance(dec, ast.Call):
            dotted = _dotted_name(dec.func) or ""
            if dotted.endswith("usefixtures"):
                for arg in dec.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        names.append(arg.value)
    return names


def _collect_imports(tree: ast.Module) -> tuple[dict[str, str], set[str]]:
    """Return (alias_to_module_or_symbol, imported_modules)."""
    aliases: dict[str, str] = {}
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                as_name = alias.asname or alias.name.split(".")[0]
                aliases[as_name] = alias.name
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            for alias in node.names:
                as_name = alias.asname or alias.name
                aliases[as_name] = f"{node.module}.{alias.name}"
    return aliases, modules


def _scan_node_signals(
    node: ast.AST,
    aliases: dict[str, str],
    imported_modules: set[str],
) -> tuple[set[str], set[str], bool]:
    """Scan an AST node for (medium_evidence, large_evidence, unclear)."""
    med: set[str] = set()
    large: set[str] = set()
    unclear = False

    for child in ast.walk(node):
        # String literals
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            val = child.value
            for lit in MEDIUM_STRING_LITERALS:
                if lit in val:
                    med.add(f"literal:{lit}")

        # Calls
        if isinstance(child, ast.Call):
            dotted = _dotted_name(child.func) or ""
            resolved = dotted
            if "." in dotted:
                head, tail = dotted.split(".", 1)
                if head in aliases:
                    resolved = f"{aliases[head]}.{tail}"
            elif dotted in aliases:
                resolved = aliases[dotted]

            leaf = resolved.rsplit(".", 1)[-1]

            if leaf in MEDIUM_CALL_NAMES:
                med.add(f"call:{leaf}")

            if leaf in MEDIUM_METHOD_NAMES:
                med.add(f"call:{leaf}")

            if leaf == "system" and resolved in ("os.system", "system"):
                med.add("call:os.system")

            if resolved in ("time.sleep",) or (leaf == "sleep" and "time" in imported_modules):
                med.add("call:time.sleep")

            if resolved.startswith("subprocess."):
                med.add(f"call:{resolved}")

            if resolved.startswith("threading.") or resolved.startswith("concurrent.futures."):
                med.add(f"call:{resolved}")

            if resolved.startswith("socket.") or resolved.startswith("uvicorn.") or resolved.startswith("websockets."):
                med.add(f"call:{resolved}")

            if resolved.startswith("shutil.") and leaf in {"copy", "copy2", "copytree", "move", "rmtree"}:
                med.add(f"call:{resolved}")

            if resolved.startswith("os.") and leaf in {"makedirs", "mkdir", "remove", "unlink", "rmdir", "rename", "replace"}:
                med.add(f"call:{resolved}")

            if leaf == "open" and len(child.args) >= 2:
                mode_arg = child.args[1]
                if isinstance(mode_arg, ast.Constant) and mode_arg.value in WRITE_MODES:
                    med.add(f"file_write:open({mode_arg.value!r})")
            if leaf == "open":
                for kw in child.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and kw.value.value in WRITE_MODES:
                        med.add(f"file_write:open(mode={kw.value.value!r})")

            if resolved == "sqlite3.connect" or (leaf == "connect" and "sqlite3" in imported_modules):
                is_mem = (
                    child.args
                    and isinstance(child.args[0], ast.Constant)
                    and child.args[0].value == ":memory:"
                )
                if not is_mem:
                    med.add("sqlite:disk")

            # shutil.which("claude" | "agy" | "hermes" | "pi")
            if resolved == "shutil.which" and child.args:
                arg0 = child.args[0]
                if isinstance(arg0, ast.Constant) and arg0.value in LARGE_REAL_CLI_NAMES:
                    large.add(f"real_cli:which({arg0.value})")

            # win32gui real desktop calls
            if resolved.startswith("win32gui.") and leaf in LARGE_WIN32_DESKTOP_ATTRS:
                large.add(f"desktop:{resolved}")

            if resolved.startswith("PyQt6.QtGui.") and leaf in QT_GUI_WINDOW_SURFACE_CLASSES:
                med.add(f"qt:{resolved}")

            # Check for git subprocess list args like ["git", ...]
            if child.args and isinstance(child.args[0], (ast.List, ast.Tuple)) and child.args[0].elts:
                first_elt = child.args[0].elts[0]
                if isinstance(first_elt, ast.Constant) and first_elt.value == "git":
                    med.add("subprocess:git")

        # Attribute / Name references
        if isinstance(child, ast.Attribute):
            dotted = _dotted_name(child) or ""
            head = dotted.split(".", 1)[0]
            if head in aliases:
                tail = dotted.split(".", 1)[1] if "." in dotted else ""
                resolved_attr = f"{aliases[head]}.{tail}" if tail else aliases[head]
                for prefix, label in MEDIUM_ATTR_PREFIXES:
                    if resolved_attr == prefix or resolved_attr.startswith(prefix + "."):
                        med.add(f"attr:{label}")
                if resolved_attr.startswith("PyQt6.QtGui.") and child.attr in QT_GUI_WINDOW_SURFACE_CLASSES:
                    med.add(f"qt:{resolved_attr}")
            if dotted.startswith("win32gui.") and child.attr in LARGE_WIN32_DESKTOP_ATTRS:
                large.add(f"desktop:{dotted}")

        if isinstance(child, ast.Name):
            resolved = aliases.get(child.id, child.id)
            for sub in MEDIUM_NAME_SUBSTRINGS:
                if sub in resolved:
                    med.add(f"name:{sub}")
            for mod in QT_WIDGET_MODULES:
                if resolved.startswith(mod + "."):
                    med.add(f"qt:{resolved}")
            if resolved.startswith("PyQt6.QtGui.") and resolved.rsplit(".", 1)[-1] in QT_GUI_WINDOW_SURFACE_CLASSES:
                med.add(f"qt:{resolved}")
            if resolved.rsplit(".", 1)[-1] in MEDIUM_CALL_NAMES:
                med.add(f"ref:{child.id}")

    return med, large, unclear


def _extract_defs(tree: ast.Module) -> tuple[
    dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
]:
    """Return (top_level_funcs, fixtures_map[name -> (node, autouse)])."""
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    fixtures: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]] = {}

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = node
            for dec in node.decorator_list:
                is_fix, autouse = _is_fixture_decorator(dec)
                if is_fix:
                    fixtures[node.name] = (node, autouse)
                    break
    return funcs, fixtures


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            if isinstance(child.func, ast.Name):
                names.add(child.func.id)
            elif isinstance(child.func, ast.Attribute):
                names.add(child.func.attr)
    return names


def classify_file_tests(
    source: str,
    *,
    file_name: str = "",
    extra_sources: dict[str, str] | None = None,
    conftest_source: str | None = None,
) -> dict[str, Classification]:
    """Classify every test function in ``source`` statically using AST.

    ``extra_sources`` maps module names (e.g. ``"close_test_helpers"``) to
    their source text so helper calls and fixtures can be followed.
    ``conftest_source`` is the source of ``tests/conftest.py`` for resolving
    shared fixtures requested by tests.
    """
    tree = ast.parse(source)
    aliases, imported_mods = _collect_imports(tree)
    file_funcs, file_fixtures = _extract_defs(tree)

    # Parse conftest if provided
    conftest_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    conftest_fixtures: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]] = {}
    conftest_aliases: dict[str, str] = {}
    conftest_mods: set[str] = set()
    if conftest_source:
        ctree = ast.parse(conftest_source)
        conftest_aliases, conftest_mods = _collect_imports(ctree)
        conftest_funcs, conftest_fixtures = _extract_defs(ctree)

    # Parse extra helper modules
    helper_trees: dict[
        str,
        tuple[
            ast.Module,
            dict[str, str],
            set[str],
            dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
            dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
        ],
    ] = {}
    for mod_name, mod_src in (extra_sources or {}).items():
        htree = ast.parse(mod_src)
        h_aliases, h_mods = _collect_imports(htree)
        h_funcs, h_fixtures = _extract_defs(htree)
        helper_trees[mod_name] = (htree, h_aliases, h_mods, h_funcs, h_fixtures)

    # Fixtures imported from helper modules (by name or `*`), preserving autouse
    imported_helper_fixtures: dict[
        str,
        tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool, str, dict[str, str], set[str]],
    ] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            mod_stem = node.module.rsplit(".", 1)[-1]
            if mod_stem not in helper_trees:
                continue
            _, h_aliases, h_mods, _, h_fixtures = helper_trees[mod_stem]
            for alias in node.names:
                if alias.name == "*":
                    for fname, (fnode, is_auto) in h_fixtures.items():
                        imported_helper_fixtures[fname] = (fnode, is_auto, mod_stem, h_aliases, h_mods)
                elif alias.name in h_fixtures:
                    fnode, is_auto = h_fixtures[alias.name]
                    local_name = alias.asname or alias.name
                    imported_helper_fixtures[local_name] = (fnode, is_auto, mod_stem, h_aliases, h_mods)

    # Module-level signals (only large desktop-test gate at module level;
    # imports alone do not make every test in a file medium).
    module_med: set[str] = set()
    module_large: set[str] = set()
    if file_name.endswith("test_desktop_protection.py"):
        module_large.add("desktop:SHADOW_CURSOR_DESKTOP_TESTS")
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _, lg, _ = _scan_node_signals(node, aliases, imported_mods)
            module_large |= lg

    # File-level autouse fixtures (defined in this file or imported from helpers)
    file_autouse = [name for name, (_, is_auto) in file_fixtures.items() if is_auto]
    for name, (_, is_auto, _, _, _) in imported_helper_fixtures.items():
        if is_auto and name not in file_fixtures:
            file_autouse.append(name)

    def resolve_fixture(
        fix_name: str,
        visited: set[str],
        class_fixtures: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
        cur_helper_mod: str | None = None,
    ) -> tuple[set[str], set[str], bool]:
        if fix_name in visited:
            return set(), set(), False
        visited.add(fix_name)
        med: set[str] = set()
        lg: set[str] = set()
        unc = False

        if fix_name in MEDIUM_FIXTURE_NAMES:
            med.add(f"fixture:{fix_name}")

        node_info = (
            class_fixtures.get(fix_name)
            or file_fixtures.get(fix_name)
        )
        src_aliases, src_mods = aliases, imported_mods
        next_helper_mod = cur_helper_mod
        if node_info is None and fix_name in imported_helper_fixtures:
            fnode, is_auto, mod_stem, h_aliases, h_mods = imported_helper_fixtures[fix_name]
            node_info = (fnode, is_auto)
            src_aliases, src_mods = h_aliases, h_mods
            next_helper_mod = mod_stem
        if node_info is None and cur_helper_mod is not None:
            _, h_aliases, h_mods, _, h_fixtures = helper_trees[cur_helper_mod]
            if fix_name in h_fixtures:
                node_info = h_fixtures[fix_name]
                src_aliases, src_mods = h_aliases, h_mods
        if node_info is None and fix_name in conftest_fixtures:
            node_info = conftest_fixtures[fix_name]
            src_aliases, src_mods = conftest_aliases, conftest_mods
            next_helper_mod = None

        if node_info is not None:
            fnode, _ = node_info
            m, l, u = _scan_node_signals(fnode, src_aliases, src_mods)
            if m:
                med.add(f"fixture_body:{fix_name}({','.join(sorted(m))})")
            if l:
                lg.add(f"fixture_body:{fix_name}({','.join(sorted(l))})")
            unc = unc or u
            for arg in fnode.args.args + fnode.args.kwonlyargs:
                if arg.arg != "self":
                    fm, fl, fu = resolve_fixture(arg.arg, visited, class_fixtures, next_helper_mod)
                    med |= fm
                    lg |= fl
                    unc = unc or fu
            for callee in _called_names(fnode):
                hm, hl, hu = resolve_helper(callee, visited)
                med |= hm
                lg |= hl
                unc = unc or hu

        return med, lg, unc

    def resolve_helper(
        name: str,
        visited: set[str],
        class_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] | None = None,
    ) -> tuple[set[str], set[str], bool]:
        key = f"fn:{name}"
        if key in visited:
            return set(), set(), False
        visited.add(key)
        med: set[str] = set()
        lg: set[str] = set()
        unc = False

        if class_methods and name in class_methods:
            fn_node = class_methods[name]
            m, l, u = _scan_node_signals(fn_node, aliases, imported_mods)
            med |= m
            lg |= l
            unc = unc or u
            for callee in _called_names(fn_node):
                hm, hl, hu = resolve_helper(callee, visited, class_methods)
                med |= hm
                lg |= hl
                unc = unc or hu

        if name in file_funcs and name not in file_fixtures:
            fn_node = file_funcs[name]
            m, l, u = _scan_node_signals(fn_node, aliases, imported_mods)
            med |= m
            lg |= l
            unc = unc or u
            for callee in _called_names(fn_node):
                hm, hl, hu = resolve_helper(callee, visited, class_methods)
                med |= hm
                lg |= hl
                unc = unc or hu

        # Check imported helper modules
        target = aliases.get(name, "")
        for mod_name, (_, h_aliases, h_mods, h_funcs, _) in helper_trees.items():
            if target.startswith(mod_name + ".") or name in h_funcs:
                fn_node = h_funcs.get(name)
                if fn_node is not None:
                    m, l, u = _scan_node_signals(fn_node, h_aliases, h_mods)
                    if m:
                        med.add(f"helper:{mod_name}.{name}({','.join(sorted(m))})")
                    if l:
                        lg.add(f"helper:{mod_name}.{name}({','.join(sorted(l))})")
                    unc = unc or u
                    for callee in _called_names(fn_node):
                        hm, hl, hu = resolve_helper(callee, visited)
                        med |= hm
                        lg |= hl
                        unc = unc or hu

        return med, lg, unc

    def classify_func(
        fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
        qualname: str,
        class_fixtures: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]],
        extra_usefixtures: Iterable[str],
        class_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] | None = None,
    ) -> Classification:
        med = set(module_med)
        lg = set(module_large)
        unclear = False

        m, l, u = _scan_node_signals(fn_node, aliases, imported_mods)
        med |= m
        lg |= l
        unclear = unclear or u

        visited: set[str] = set()
        requested = (
            [a.arg for a in fn_node.args.args + fn_node.args.kwonlyargs if a.arg != "self"]
            + _usefixtures_names(fn_node)
            + list(extra_usefixtures)
            + file_autouse
        )
        for fix_name in requested:
            fm, fl, fu = resolve_fixture(fix_name, visited, class_fixtures)
            med |= fm
            lg |= fl
            unclear = unclear or fu

        for callee in _called_names(fn_node):
            hm, hl, hu = resolve_helper(callee, visited, class_methods)
            med |= hm
            lg |= hl
            unclear = unclear or hu

        if lg:
            return Classification(size="large", evidence=sorted(lg | med), unclear=unclear)
        if med:
            return Classification(size="medium", evidence=sorted(med), unclear=unclear)
        return Classification(size="small", evidence=[], unclear=unclear)

    results: dict[str, Classification] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            results[node.name] = classify_func(node, node.name, {}, ())
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            cls_fixtures: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, bool]] = {}
            cls_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
            cls_autouse: list[str] = []
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    cls_methods[item.name] = item
                    for dec in item.decorator_list:
                        is_fix, autouse = _is_fixture_decorator(dec)
                        if is_fix:
                            cls_fixtures[item.name] = (item, autouse)
                            if autouse:
                                cls_autouse.append(item.name)
                            break
            cls_use = _usefixtures_names(node) + cls_autouse
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                    qname = f"{node.name}::{item.name}"
                    results[qname] = classify_func(item, qname, cls_fixtures, cls_use, cls_methods)

    return results


def classify_source(source: str) -> Classification:
    """Classify a single-test snippet (returns the largest size among its tests)."""
    res = classify_file_tests(source)
    if not res:
        return Classification(size="small", evidence=[])
    order = {"small": 0, "medium": 1, "large": 2}
    best = max(res.values(), key=lambda c: order[c.size])
    return best
