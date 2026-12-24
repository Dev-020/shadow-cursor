"""Tests for tools/check_import_cycles.py (#142)."""

from pathlib import Path

import pytest

from tools.check_import_cycles import ALLOWED_CYCLES, check_cycles, find_cycles, main

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_planted_cycle_fails_check(tmp_path):
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "a.py", "from src import b\n")
    _write(tmp_path / "src" / "b.py", "from src import a\n")

    disallowed, errors = check_cycles(tmp_path)
    assert errors == []
    assert disallowed == [["src/a.py", "src/b.py"]]
    assert main(["--root", str(tmp_path)]) == 1


def test_function_level_import_cycle_is_caught(tmp_path):
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "a.py", "def f():\n    import src.b\n")
    _write(tmp_path / "src" / "b.py", "import src.a\n")

    cycles, errors = find_cycles(tmp_path)
    assert errors == []
    assert cycles == [["src/a.py", "src/b.py"]]


@pytest.mark.parametrize("statement", [
    "from src.pkg.mod import Y\n",
    "import src.pkg.mod\n",
    "from src.pkg import mod\n",
    "from .pkg.mod import Y\n",
])
def test_cycle_through_a_package_init_is_caught(tmp_path, statement):
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "pkg" / "__init__.py", "from src.other import X\n")
    _write(tmp_path / "src" / "pkg" / "mod.py", "Y = 1\n")
    _write(tmp_path / "src" / "other.py", statement)

    disallowed, errors = check_cycles(tmp_path)
    assert errors == []
    assert disallowed == [["src/other.py", "src/pkg/__init__.py"]]
    assert main(["--root", str(tmp_path)]) == 1


def test_package_reexporting_its_own_submodules_is_not_a_cycle(tmp_path):
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "pkg" / "__init__.py", "from src.pkg.a import A\nfrom .sub.c import C\n")
    _write(tmp_path / "src" / "pkg" / "a.py", "from src.pkg.b import B\nA = B\n")
    _write(tmp_path / "src" / "pkg" / "b.py", "B = 1\n")
    _write(tmp_path / "src" / "pkg" / "sub" / "__init__.py", "")
    _write(tmp_path / "src" / "pkg" / "sub" / "c.py", "from src.pkg import b\nC = b.B\n")

    cycles, errors = find_cycles(tmp_path)
    assert errors == []
    assert cycles == []


def test_type_checking_only_cycle_is_ignored(tmp_path):
    _write(tmp_path / "src" / "__init__.py", "")
    _write(
        tmp_path / "src" / "a.py",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from src import b\n",
    )
    _write(tmp_path / "src" / "b.py", "from src import a\n")

    cycles, errors = find_cycles(tmp_path)
    assert errors == []
    assert cycles == []
    assert main(["--root", str(tmp_path)]) == 0


def test_new_file_joining_allowed_cycle_fails(tmp_path):
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "orchestration" / "__init__.py", "")
    _write(tmp_path / "src" / "orchestration" / "orchestrator.py", "from src.orchestration import orchestrator_session\n")
    _write(tmp_path / "src" / "orchestration" / "orchestrator_session.py", "from src.orchestration import extra\n")
    _write(tmp_path / "src" / "orchestration" / "extra.py", "from src.orchestration import orchestrator\n")

    disallowed, errors = check_cycles(tmp_path, allowed=ALLOWED_CYCLES)
    assert errors == []
    assert disallowed == [[
        "src/orchestration/extra.py",
        "src/orchestration/orchestrator.py",
        "src/orchestration/orchestrator_session.py",
    ]]


def test_allowed_cycle_exact_match_passes(tmp_path):
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "orchestration" / "__init__.py", "")
    _write(tmp_path / "src" / "orchestration" / "orchestrator.py", "from src.orchestration import orchestrator_session\n")
    _write(tmp_path / "src" / "orchestration" / "orchestrator_session.py", "from src.orchestration import orchestrator\n")

    disallowed, errors = check_cycles(tmp_path, allowed=ALLOWED_CYCLES)
    assert errors == []
    assert disallowed == []
    assert main(["--root", str(tmp_path)]) == 0


def test_repo_has_no_disallowed_import_cycles():
    disallowed, errors = check_cycles(REPO_ROOT)
    assert errors == []
    assert disallowed == [], f"Disallowed import cycles: {disallowed}"
