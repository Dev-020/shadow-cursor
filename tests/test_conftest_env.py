"""#081 A0: the SHADOW_CURSOR_* clearing in conftest.py keeps exactly two variables (#088 added the `.env` switch).

Plain dicts, no Qt: `_clear_shadow_cursor_env` takes any mapping, so the rule is checked without
touching the real environment.
"""

import json
import os
import subprocess
import sys

import pytest

from conftest import DESKTOP_TESTS_VAR, INSTANCE_MUTEX_VAR, SKIP_DOTENV_VAR, _clear_shadow_cursor_env


def test_clears_shadow_cursor_names_but_keeps_the_desktop_switch_and_unrelated_ones():
    environ = {
        "SHADOW_CURSOR_TARGET_REPO": "C:/repo",
        "shadow_cursor_orchestrator_engine": "claude",
        "SHADOW_CURSOR_ANY_OTHER": "x",
        "SHADOW_CURSOR_DESKTOP_TESTS": "1",
        "SHADOW_CURSOR_SKIP_DOTENV": "1",
        "SHADOW_CURSOR_INSTANCE_MUTEX": "Local/Tests-1-abcd1234",
        "PATH": "C:/bin",
    }

    _clear_shadow_cursor_env(environ)

    assert environ == {
        "SHADOW_CURSOR_DESKTOP_TESTS": "1", "SHADOW_CURSOR_SKIP_DOTENV": "1",
        "SHADOW_CURSOR_INSTANCE_MUTEX": "Local/Tests-1-abcd1234", "PATH": "C:/bin",
    }


def test_changes_nothing_without_shadow_cursor_names():
    environ = {"PATH": "C:/bin", "HOME": "C:/Users/x"}

    _clear_shadow_cursor_env(environ)

    assert environ == {"PATH": "C:/bin", "HOME": "C:/Users/x"}


@pytest.mark.medium
def test_importing_conftest_clears_the_real_environment():
    """Deleting the import-time call in conftest.py would leave the dict tests above green. This
    imports conftest.py in a fresh process that exports SHADOW_CURSOR_TARGET_REPO (plus the kept
    desktop switch) and checks which SHADOW_CURSOR_* names are left.

    A fresh process, not this one's os.environ: `src.config` calls `load_dotenv()`, so by the time
    a test runs, a `.env` file may have put SHADOW_CURSOR_* values back (see the A0 report)."""
    code = (
        "import json, os, shutil, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import conftest\n"
        "print(json.dumps([n for n in os.environ if n.upper().startswith('SHADOW_CURSOR_')]))\n"
        "shutil.rmtree(conftest.TEST_LOCALAPPDATA, ignore_errors=True)\n"
    )
    env = dict(os.environ)
    env["SHADOW_CURSOR_TARGET_REPO"] = "x"
    env["shadow_cursor_orchestrator_engine"] = "x"
    env[DESKTOP_TESTS_VAR] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code, os.path.dirname(os.path.abspath(__file__))],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    # #088: the second kept name is the `.env` switch, which conftest sets to "1" after clearing.
    # #099: the third is the instance-mutex override, which conftest sets to a per-run test name.
    assert sorted(json.loads(result.stdout.strip().splitlines()[-1])) == sorted(
        [DESKTOP_TESTS_VAR, SKIP_DOTENV_VAR, INSTANCE_MUTEX_VAR])


# --- #088: the repo's `.env` must not put SHADOW_CURSOR_* settings back into the test run ---------

KEPT_NAMES = {DESKTOP_TESTS_VAR, SKIP_DOTENV_VAR, INSTANCE_MUTEX_VAR}


def _shadow_cursor_names(environ):
    return {n for n in environ if n.upper().startswith("SHADOW_CURSOR_")}


def test_the_dotenv_switch_is_set_for_the_test_process():
    assert os.environ.get(SKIP_DOTENV_VAR) == "1"


def test_importing_src_config_leaves_no_other_shadow_cursor_names():
    import src.config  # noqa: F401  (on purpose: the import is what loads `.env`)

    assert _shadow_cursor_names(os.environ) <= KEPT_NAMES


@pytest.mark.medium
def test_a_subprocess_with_the_test_environment_gets_no_other_names_from_dotenv():
    """The switch is an environment variable, so subprocesses the tests start inherit it (#088 AC #1)."""
    code = (
        "import json, os\n"
        "import src.config\n"
        "print(json.dumps(sorted(n for n in os.environ if n.upper().startswith('SHADOW_CURSOR_'))))\n"
    )
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    result = subprocess.run(
        [sys.executable, "-c", code], env=dict(os.environ), cwd=root,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert set(json.loads(result.stdout.strip().splitlines()[-1])) <= KEPT_NAMES


@pytest.mark.medium
def test_load_dotenv_skips_the_file_when_the_switch_is_1(tmp_path, monkeypatch):
    from src.config import _load_dotenv

    dotenv = tmp_path / ".env"
    dotenv.write_text("SHADOW_CURSOR_TARGET_REPO=C:/from-dotenv\n", encoding="utf-8")
    monkeypatch.delenv("SHADOW_CURSOR_TARGET_REPO", raising=False)
    environ = {SKIP_DOTENV_VAR: "1"}

    _load_dotenv(environ, dotenv_path=str(dotenv))

    assert environ == {SKIP_DOTENV_VAR: "1"}
    assert "SHADOW_CURSOR_TARGET_REPO" not in os.environ


@pytest.mark.medium
@pytest.mark.parametrize("environ", [{}, {SKIP_DOTENV_VAR: "0"}, {SKIP_DOTENV_VAR: ""}])
def test_load_dotenv_still_reads_the_file_without_the_switch(tmp_path, monkeypatch, environ):
    """The app's own use of `.env` is unchanged (#088 AC #2). python-dotenv writes into the real
    `os.environ`, so the name is registered with monkeypatch to be removed again afterwards."""
    from src.config import _load_dotenv

    dotenv = tmp_path / ".env"
    dotenv.write_text("SHADOW_CURSOR_TARGET_REPO=C:/from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("SHADOW_CURSOR_TARGET_REPO", "placeholder")
    monkeypatch.delenv("SHADOW_CURSOR_TARGET_REPO")

    _load_dotenv(environ, dotenv_path=str(dotenv))

    assert os.environ.get("SHADOW_CURSOR_TARGET_REPO") == "C:/from-dotenv"


@pytest.mark.medium
def test_dotenv_never_overrides_an_existing_variable(tmp_path, monkeypatch):
    """Why a launch flag (which writes the environment) outranks `.env` with no extra code."""
    from src.config import _load_dotenv

    dotenv = tmp_path / ".env"
    dotenv.write_text("SHADOW_CURSOR_TARGET_REPO=C:/from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("SHADOW_CURSOR_TARGET_REPO", "C:/from-flag")

    _load_dotenv({}, dotenv_path=str(dotenv))

    assert os.environ["SHADOW_CURSOR_TARGET_REPO"] == "C:/from-flag"


# --- #088 AC #1 for real: a planted `.env` through python-dotenv's own lookup ---------------------

PLANTED_TARGET = "C:/planted-by-dotenv"


def _import_config_with_planted_dotenv(tmp_path, *, keep_switch):
    """Import `src.config` in a fresh process where python-dotenv's `find_dotenv` returns a temporary
    `.env` that sets SHADOW_CURSOR_TARGET_REPO. Returns {SHADOW_CURSOR_* name: value} afterwards.
    `find_dotenv` is patched before the import, so this holds on a machine with no `.env` anywhere
    above the tree, and a bare `load_dotenv()` in `src/config.py` would pick the planted file up."""
    dotenv_file = tmp_path / "planted.env"
    dotenv_file.write_text(f"SHADOW_CURSOR_TARGET_REPO={PLANTED_TARGET}\n", encoding="utf-8")
    code = (
        "import json, os, sys\n"
        "import dotenv.main\n"
        "dotenv.main.find_dotenv = lambda *a, **k: sys.argv[1]\n"
        "import src.config\n"
        "print(json.dumps({n: v for n, v in os.environ.items() if n.upper().startswith('SHADOW_CURSOR_')}))\n"
    )
    env = dict(os.environ)
    if keep_switch:
        assert env.get(SKIP_DOTENV_VAR) == "1"  # the test environment's switch
    else:
        env.pop(SKIP_DOTENV_VAR, None)
    env.pop("SHADOW_CURSOR_TARGET_REPO", None)
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    result = subprocess.run([sys.executable, "-c", code, str(dotenv_file)], env=env, cwd=root,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.medium
def test_a_planted_dotenv_does_not_reach_the_test_environment(tmp_path):
    names = _import_config_with_planted_dotenv(tmp_path, keep_switch=True)
    assert "SHADOW_CURSOR_TARGET_REPO" not in names
    assert set(names) <= KEPT_NAMES


@pytest.mark.medium
def test_the_planting_works_without_the_switch(tmp_path):
    """The counterpart: proves the planted file is what python-dotenv loads, so the test above can fail."""
    names = _import_config_with_planted_dotenv(tmp_path, keep_switch=False)
    assert names.get("SHADOW_CURSOR_TARGET_REPO") == PLANTED_TARGET
