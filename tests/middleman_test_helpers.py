"""
Shared helpers for the middle-man, bridge and session tests (#146 P5b).

Keep helpers small, stateless and free of Qt/app globals so any test module can
import them safely.
"""

from dataclasses import replace
from pathlib import Path
import os
import subprocess

import pytest

from src.config import ENGINE_CONFIG, MiddlemanConfig


def make_fake_home(tmp_path, monkeypatch) -> Path:
    """Create a fake home folder (and AppData/Local/ShadowCursor/engines) in tmp_path."""
    user = tmp_path / "users" / "dev"
    user.mkdir(parents=True)
    local = user / "AppData" / "Local"
    (local / "ShadowCursor" / "engines").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    return user


def make_symlink(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("this platform or account can't create symlinks")


def make_junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        pytest.skip("junctions are a Windows feature")
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    if result.returncode != 0:
        pytest.skip("can't create a junction here")


def make_service_repo(tmp_path, monkeypatch) -> Path:
    """Create a temp user profile and repo with src/app.py and .env for service/bridge tests."""
    user = tmp_path / "users" / "dev"
    local = user / "AppData" / "Local"
    (local / "ShadowCursor").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    root = Path(os.path.realpath(tmp_path)) / "work" / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n# TODO: fix\n", encoding="utf-8")
    (root / ".env").write_text("SECRET_VALUE=1\n", encoding="utf-8")
    return root


def drain_queue(q) -> list:
    """Pop and return every item currently in a Queue without blocking."""
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    return items


def make_real_middleman_setup(tmp_path):
    """Build a repo, MiddlemanConfig, engine_config and FakeClaudeMiddleman factory."""
    from test_middleman_session import FakeClaudeMiddleman

    repo = tmp_path / "work" / "repo"
    repo.mkdir(parents=True)
    (repo / "notes.txt").write_text("hello", encoding="utf-8")
    config = MiddlemanConfig(
        enabled=True,
        engine="claude",
        read_roots=(str(repo),),
        idle_stop_sec=1800.0,
        turn_timeout_sec=30.0,
        workspace_dir=str(tmp_path / "mm" / "workspace"),
        streams_dir=str(tmp_path / "mm" / "streams"),
    )
    engine_config = replace(
        ENGINE_CONFIG,
        profiles_dir=str(tmp_path / "engines"),
        workspace_dir=str(tmp_path / "captures"),
    )
    built = []

    def session_factory(engine, access, events):
        session = FakeClaudeMiddleman(
            engine, access, events, config=config, engine_config=engine_config
        )
        built.append(session)
        return session

    return repo, config, engine_config, built, session_factory


def make_fake_figure_draw(
    png_bytes: bytes = b"\x89PNG\r\n\x1a\nfake-png",
    thumb_bytes: bytes = b"\x89PNG\r\n\x1a\nfake-thumb",
):
    """Return a _drawer callable that writes canned PNG and thumbnail bytes."""

    def _fake_draw(spec, png_p, thumb_p):
        with open(png_p, "wb") as f:
            f.write(png_bytes)
        with open(thumb_p, "wb") as f:
            f.write(thumb_bytes)
        return {"ok": True}

    return _fake_draw
