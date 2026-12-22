"""#079 S1: launch flags (--target-repo, --set NAME=VALUE) applied to the environment before
`src.config` is imported. Plain dicts as the environment; the one subprocess test fails before any
Qt import, so no window opens."""

import os
import subprocess
import sys

import pytest

from src.launch_args import LaunchArgumentError, apply_launch_overrides
from src.main import parse_args

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


@pytest.mark.medium
def test_target_repo_is_made_absolute_and_set(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(tmp_path)
    environ = {}

    names = apply_launch_overrides(["--target-repo", os.path.join(".", "sub", "..", "repo")], environ)

    assert names == ["SHADOW_CURSOR_TARGET_REPO"]
    assert environ == {"SHADOW_CURSOR_TARGET_REPO": str(repo)}
    assert os.path.isabs(environ["SHADOW_CURSOR_TARGET_REPO"])


@pytest.mark.medium
def test_a_missing_target_folder_is_refused_and_nothing_is_set(tmp_path):
    environ = {}
    with pytest.raises(LaunchArgumentError, match="existing folder"):
        apply_launch_overrides(["--target-repo", str(tmp_path / "nope")], environ)
    assert environ == {}


@pytest.mark.medium
def test_a_file_is_not_a_target_folder(tmp_path):
    a_file = tmp_path / "file.txt"
    a_file.write_text("x")
    with pytest.raises(LaunchArgumentError):
        apply_launch_overrides(["--target-repo", str(a_file)], {})


def test_set_is_accepted():
    environ = {}
    names = apply_launch_overrides(
        ["--set", "SHADOW_CURSOR_ORCHESTRATOR_ENGINE=agy", "--set=SHADOW_CURSOR_X1=a=b"], environ
    )
    assert names == ["SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "SHADOW_CURSOR_X1"]
    assert environ == {"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy", "SHADOW_CURSOR_X1": "a=b"}


def test_set_with_an_empty_value_sets_it_to_empty():
    environ = {"SHADOW_CURSOR_X": "old"}
    apply_launch_overrides(["--set", "SHADOW_CURSOR_X="], environ)
    assert environ == {"SHADOW_CURSOR_X": ""}


@pytest.mark.parametrize("setting", [
    "shadow_cursor_x=1",                        # lower case
    "SHADOW_CURSOR_x=1",                        # mixed case
    "PATH=C:\\evil",                            # not prefixed
    "MY_SHADOW_CURSOR_X=1",                     # prefix not at the start
    "SHADOW_CURSOR_=1",                         # nothing after the prefix
    "SHADOW_CURSOR_DESKTOP_TESTS=1",            # the desktop tests' own switch
    "SHADOW_CURSOR_SKIP_DOTENV=1",              # #088's switch
    "SHADOW_CURSOR_INSTANCE_MUTEX=x",           # #099's test seam
    "SHADOW_CURSOR_X",                          # no "="
    "=1",                                       # no name
    "",                                         # nothing
])
def test_set_refuses_bad_settings(setting):
    environ = {}
    with pytest.raises(LaunchArgumentError):
        apply_launch_overrides(["--set", setting], environ)
    assert environ == {}


def test_a_bad_setting_after_a_good_one_changes_nothing():
    environ = {}
    with pytest.raises(LaunchArgumentError):
        apply_launch_overrides(["--set", "SHADOW_CURSOR_A=1", "--set", "PATH=x"], environ)
    assert environ == {}


def test_a_set_with_no_value_argument_is_a_launch_error_not_a_usage_exit():
    with pytest.raises(LaunchArgumentError):
        apply_launch_overrides(["--set"], {})


@pytest.mark.medium
def test_flags_overwrite_the_environment(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    environ = {"SHADOW_CURSOR_TARGET_REPO": "C:\\old", "SHADOW_CURSOR_X": "old", "PATH": "p"}

    apply_launch_overrides(["--target-repo", str(repo), "--set", "SHADOW_CURSOR_X=new"], environ)

    assert environ == {"SHADOW_CURSOR_TARGET_REPO": str(repo), "SHADOW_CURSOR_X": "new", "PATH": "p"}


@pytest.mark.medium
def test_target_repo_together_with_set_of_the_same_name_is_refused(tmp_path):
    with pytest.raises(LaunchArgumentError, match="both name the target"):
        apply_launch_overrides(
            ["--target-repo", str(tmp_path), "--set", f"SHADOW_CURSOR_TARGET_REPO={tmp_path}"], {}
        )
    with pytest.raises(LaunchArgumentError):
        apply_launch_overrides(
            ["--set", f"SHADOW_CURSOR_TARGET_REPO={tmp_path}", "--target-repo", str(tmp_path)], {}
        )


@pytest.mark.medium
def test_set_can_name_the_target_repo_on_its_own(tmp_path):
    environ = {}
    apply_launch_overrides(["--set", f"SHADOW_CURSOR_TARGET_REPO={tmp_path}"], environ)
    assert environ == {"SHADOW_CURSOR_TARGET_REPO": str(tmp_path)}


@pytest.mark.medium
def test_set_of_the_target_is_made_absolute_like_target_repo(tmp_path, monkeypatch):
    """#079 r3: one rule for the target, wherever it is given."""
    (tmp_path / "repo").mkdir()
    monkeypatch.chdir(tmp_path)
    environ = {}

    apply_launch_overrides(["--set", "SHADOW_CURSOR_TARGET_REPO=" + os.path.join(".", "sub", "..", "repo")], environ)

    assert environ == {"SHADOW_CURSOR_TARGET_REPO": str(tmp_path / "repo")}


@pytest.mark.medium
def test_set_of_a_missing_target_folder_is_refused_and_nothing_is_set(tmp_path):
    environ = {"SHADOW_CURSOR_X": "old"}
    with pytest.raises(LaunchArgumentError, match="not an existing folder"):
        apply_launch_overrides(["--set", f"SHADOW_CURSOR_TARGET_REPO={tmp_path / 'nope'}",
                                "--set", "SHADOW_CURSOR_X=new"], environ)
    assert environ == {"SHADOW_CURSOR_X": "old"}


def test_set_of_an_empty_target_is_allowed_and_means_unset():
    environ = {}
    names = apply_launch_overrides(["--set", "SHADOW_CURSOR_TARGET_REPO="], environ)
    assert names == ["SHADOW_CURSOR_TARGET_REPO"]
    assert environ == {"SHADOW_CURSOR_TARGET_REPO": ""}


@pytest.mark.medium
def test_set_of_a_blank_target_means_unset_and_blank_target_repo_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    environ = {}
    names = apply_launch_overrides(["--set", "SHADOW_CURSOR_TARGET_REPO=   "], environ)
    assert names == ["SHADOW_CURSOR_TARGET_REPO"]
    assert environ == {"SHADOW_CURSOR_TARGET_REPO": ""}

    with pytest.raises(LaunchArgumentError, match="blank"):
        apply_launch_overrides(["--target-repo", "   "], {})


def test_the_last_set_of_a_name_wins():
    environ = {}
    names = apply_launch_overrides(
        ["--set", "SHADOW_CURSOR_X=1", "--set", "SHADOW_CURSOR_Y=2", "--set", "SHADOW_CURSOR_X=3"], environ
    )
    assert environ == {"SHADOW_CURSOR_X": "3", "SHADOW_CURSOR_Y": "2"}
    assert sorted(names) == ["SHADOW_CURSOR_X", "SHADOW_CURSOR_Y"]


def test_unknown_arguments_pass_through_untouched():
    environ = {"KEEP": "1"}
    assert apply_launch_overrides(["--demo"], environ) == []
    assert apply_launch_overrides([], environ) == []
    assert apply_launch_overrides(["--demo", "--set", "SHADOW_CURSOR_X=1", "--other", "v"], environ) == [
        "SHADOW_CURSOR_X"
    ]
    assert environ == {"KEEP": "1", "SHADOW_CURSOR_X": "1"}


def test_abbreviated_flags_are_not_accepted():
    """Pytest's own arguments (`--setup-show`, `--se...`) must never be read as launch flags."""
    assert apply_launch_overrides(["--se", "SHADOW_CURSOR_X=1", "--target", "x"], {}) == []


@pytest.mark.medium
def test_the_full_parser_accepts_and_documents_the_launch_flags(tmp_path, capsys):
    args = parse_args(["--demo", "--target-repo", str(tmp_path), "--set", "SHADOW_CURSOR_X=1",
                       "--set", "SHADOW_CURSOR_Y=2"])
    assert args.demo is True
    assert args.target_repo == str(tmp_path)
    assert args.settings == ["SHADOW_CURSOR_X=1", "SHADOW_CURSOR_Y=2"]
    with pytest.raises(SystemExit):
        parse_args(["--help"])
    help_text = capsys.readouterr().out
    assert "--target-repo" in help_text and "--set" in help_text and "--demo" in help_text


@pytest.mark.medium
def test_a_bad_flag_exits_2_with_the_message_before_any_window(tmp_path):
    """`python src/main.py --target-repo <missing>`: fails before any Qt import, so no window."""
    missing = tmp_path / "does-not-exist"
    result = subprocess.run(
        [sys.executable, os.path.join(ROOT, "src", "main.py"), "--target-repo", str(missing)],
        capture_output=True, text=True, timeout=60, cwd=str(tmp_path),
    )
    assert result.returncode == 2, result.stderr
    assert result.stdout.startswith("[Shadow Cursor] ")
    assert "--target-repo" in result.stdout and "existing folder" in result.stdout


@pytest.mark.medium
def test_env_example_documents_only_real_settings():
    import re
    env_text = open(os.path.join(ROOT, ".env.example"), encoding="utf-8").read()
    config_text = open(os.path.join(ROOT, "src", "config.py"), encoding="utf-8").read()
    for dead in ("CLAUDE_MODEL=", "CLAUDE_EFFORT=", "AGY_MODEL="):
        assert not re.search(rf"^[#\s]*{dead}", env_text, re.M)
    documented = re.findall(r"(SHADOW_CURSOR_[A-Z0-9_]+)=", env_text)
    assert documented
    for name in documented:
        assert name in config_text, f"{name} in .env.example not found in src/config.py"
