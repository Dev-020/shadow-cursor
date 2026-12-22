"""
Test isolation (#062 H1 step 1): `tests/conftest.py` redirects `LOCALAPPDATA` to a session scratch
folder before `src` is imported, so default `HistoryConfig`, `EngineConfig` and
`ledger.default_runs_root()` paths never point at the user's real `%LOCALAPPDATA%\\ShadowCursor`.

Run: python -m pytest tests/test_test_isolation.py
"""

from __future__ import annotations

import os
from pathlib import Path

import conftest
from src.config import ENGINE_CONFIG, HISTORY_CONFIG
from src.orchestration import ledger


def _default_app_paths() -> dict[str, Path]:
    return {
        "HISTORY_CONFIG.transcripts_dir": Path(HISTORY_CONFIG.transcripts_dir),
        "HISTORY_CONFIG.archive_dir": Path(HISTORY_CONFIG.archive_dir),
        "ENGINE_CONFIG.workspace_dir": Path(ENGINE_CONFIG.workspace_dir),
        "ENGINE_CONFIG.claude_workspace_dir": Path(ENGINE_CONFIG.claude_workspace_dir),
        "ENGINE_CONFIG.profiles_dir": Path(ENGINE_CONFIG.profiles_dir),
        "ENGINE_CONFIG.hermes_workspace_dir": Path(ENGINE_CONFIG.hermes_workspace_dir),
        "ledger.default_runs_root()": ledger.default_runs_root(),
    }


def test_default_paths_sit_under_the_conftest_scratch_folder():
    scratch = Path(conftest.TEST_LOCALAPPDATA).resolve()
    assert scratch.is_dir()
    assert scratch.name.startswith("shadow-cursor-tests-")
    assert Path(os.environ["LOCALAPPDATA"]).resolve() == scratch

    for label, path in _default_app_paths().items():
        resolved = path.resolve()
        assert resolved.is_relative_to(scratch), f"{label} ({resolved}) is not under scratch {scratch}"


def test_no_default_path_is_under_the_real_localappdata():
    """None of the default paths may point into the user's real `LOCALAPPDATA`.

    Note: on Windows `%TEMP%` is `%LOCALAPPDATA%\\Temp`, so `tempfile.mkdtemp()` sits inside
    `REAL_LOCALAPPDATA\\Temp\\shadow-cursor-tests-*`. Every default path's `ShadowCursor` root
    therefore sits directly under `TEST_LOCALAPPDATA`, never under `REAL_LOCALAPPDATA\\ShadowCursor`,
    and the `LOCALAPPDATA` base of every path is `TEST_LOCALAPPDATA`, not `REAL_LOCALAPPDATA`.
    """
    scratch = Path(conftest.TEST_LOCALAPPDATA).resolve()
    raw_real = conftest.REAL_LOCALAPPDATA or os.path.expanduser("~")
    real_base = Path(raw_real).resolve()
    real_shadow_cursor = (real_base / "ShadowCursor").resolve()

    assert scratch != real_base

    for label, path in _default_app_paths().items():
        resolved = path.resolve()
        assert not resolved.is_relative_to(real_shadow_cursor), (
            f"{label} ({resolved}) points inside real {real_shadow_cursor}"
        )
        # Walk up to the `ShadowCursor` directory and confirm its parent is the scratch folder,
        # never the real LOCALAPPDATA.
        shadow_ancestors = [p for p in (resolved, *resolved.parents) if p.name == "ShadowCursor"]
        assert shadow_ancestors, f"{label} ({resolved}) has no ShadowCursor segment"
        assert shadow_ancestors[0].parent == scratch, (
            f"{label} ({resolved}) has ShadowCursor parent {shadow_ancestors[0].parent}, expected {scratch}"
        )
        assert shadow_ancestors[0].parent != real_base
