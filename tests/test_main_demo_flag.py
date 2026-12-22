"""
--demo CLI flag parsing (src/main.py, #038 Phase 2). Does not import Qt or launch the app.
Run: python -m pytest tests/test_main_demo_flag.py
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from src.main import parse_args


def test_demo_flag_defaults_to_false():
    assert parse_args([]).demo is False


def test_demo_flag_can_be_set():
    assert parse_args(["--demo"]).demo is True


@pytest.mark.medium
@pytest.mark.parametrize("flag", ["--target", "--targ", "--se", "--dem"])
def test_abbreviated_flags_are_refused(flag, tmp_path):
    """#079 S1: the early launch-flag parser takes full names only, so this parser must too;
    otherwise `--target` would parse here and never reach the environment."""
    with pytest.raises(SystemExit) as raised:
        parse_args([flag, str(tmp_path)])
    assert raised.value.code == 2


@pytest.mark.medium
def test_full_flags_still_parse(tmp_path):
    args = parse_args(["--demo", "--target-repo", str(tmp_path)])
    assert args.demo is True and args.target_repo == str(tmp_path)
