"""Unit tests for the #066 item 5 slot excepthook and #133 worktree/branch guard in tests/conftest.py."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _pytest.outcomes import Failed
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

import conftest
import size_rules


def test_added_reports_new_worktree_and_branch_and_empty_when_matching():
    before = frozenset({"C:/repo", "refs/heads/main"})
    assert conftest._added(before, frozenset(before)) == []

    after_wt = frozenset({"C:/repo", "C:/repo/.claude/worktrees/extra"})
    assert conftest._added(frozenset({"C:/repo"}), after_wt) == ["C:/repo/.claude/worktrees/extra"]

    after_br = frozenset({"refs/heads/main", "refs/heads/leaked-branch"})
    assert conftest._added(frozenset({"refs/heads/main"}), after_br) == ["refs/heads/leaked-branch"]


@pytest.mark.medium
def test_repo_refs_snapshot_detects_new_worktree_and_branch_in_temp_repo(tmp_path):
    repo = tmp_path / "repo"
    wt = tmp_path / "wt"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    (repo / "f.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    wt_before, br_before = conftest._repo_refs_snapshot(repo)
    try:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", "temp-branch", str(wt)],
            check=True,
            capture_output=True,
            text=True,
        )
        wt_after, br_after = conftest._repo_refs_snapshot(repo)
        added_wt = conftest._added(wt_before, wt_after)
        added_br = conftest._added(br_before, br_after)
        assert len(added_wt) == 1
        assert added_wt[0].replace("\\", "/").endswith("/wt")
        assert added_br == ["refs/heads/temp-branch"]
    finally:
        shutil.rmtree(wt, ignore_errors=True)


@pytest.mark.medium
def test_qt_slot_excepthook_captures_signal_slot_exception_and_clears():
    _app = QApplication.instance() or QApplication(sys.argv)

    class _Emitter(QObject):
        fired = pyqtSignal()

    emitter = _Emitter()

    def _bad_slot():
        raise RuntimeError("boom in slot")

    emitter.fired.connect(_bad_slot)
    emitter.fired.emit()

    assert len(conftest._QT_SLOT_EXCEPTIONS) == 1
    exc_type, exc_value, _ = conftest._QT_SLOT_EXCEPTIONS[0]
    assert exc_type is RuntimeError
    assert str(exc_value) == "boom in slot"

    captured = list(conftest._QT_SLOT_EXCEPTIONS)
    gen = conftest._fail_on_qt_slot_exception.__wrapped__()
    next(gen)
    conftest._QT_SLOT_EXCEPTIONS.extend(captured)
    with pytest.raises(
        Failed,
        match=r"an exception escaped a Qt slot: RuntimeError: boom in slot",
    ):
        next(gen)
    assert conftest._QT_SLOT_EXCEPTIONS == []


def test_qt_slot_excepthook_records_even_when_stderr_raises(monkeypatch):
    class _DeadStream:
        def write(self, _text: str) -> int:
            raise OSError(6, "The handle is invalid")

        def flush(self) -> None:
            raise OSError(6, "The handle is invalid")

    monkeypatch.setattr(sys, "__stderr__", _DeadStream())
    monkeypatch.setattr(sys, "stderr", _DeadStream())

    try:
        raise RuntimeError("boom with dead stderr")
    except RuntimeError as exc:
        err = exc

    conftest._QT_SLOT_EXCEPTIONS.clear()
    try:
        conftest._qt_slot_excepthook(RuntimeError, err, err.__traceback__)
        assert conftest._QT_SLOT_EXCEPTIONS == [(RuntimeError, err, err.__traceback__)]
    finally:
        conftest._QT_SLOT_EXCEPTIONS.clear()


def test_stderr_note_never_raises_when_both_streams_raise(monkeypatch):
    class _DeadStream:
        def write(self, _text: str) -> int:
            raise OSError(6, "The handle is invalid")

        def flush(self) -> None:
            raise OSError(6, "The handle is invalid")

    monkeypatch.setattr(sys, "__stderr__", _DeadStream())
    monkeypatch.setattr(sys, "stderr", _DeadStream())

    conftest._stderr_note("note that should not raise")


@pytest.mark.medium
def test_under_normalizes_slashes_and_case(tmp_path):
    root = tmp_path / "TempRoot"
    root.mkdir()
    forward = str(root / "Sub" / "WorkTree").replace("\\", "/")
    backslash_mixed = str(root / "SUB" / "worktree").replace("/", "\\")
    sibling = str(tmp_path / "TempRoot2" / "WorkTree")

    assert conftest._under(forward, [Path(str(root).lower())]) is True
    assert conftest._under(backslash_mixed, [Path(str(root).upper())]) is True
    assert conftest._under(sibling, [root]) is False


@pytest.mark.medium
def test_test_made_classifies_temp_and_external_worktrees_and_branches(tmp_path):
    temp_root = tmp_path / "TempRoot"
    temp_root.mkdir()
    orca_wt = str(tmp_path / "orca" / "workspaces" / "089-p1a-fix2").replace("\\", "/")
    temp_wt = str(temp_root / "pytest-of-user" / "chores" / "c1").replace("\\", "/")
    detached_temp_wt = str(temp_root / "detached-wt").replace("\\", "/")
    mixed_temp_wt = str(temp_root).upper().replace("/", "\\") + "\\MixedCase\\wt"

    # Orca-style worktree outside temp with its new branch: nothing flagged.
    assert conftest._test_made(
        {orca_wt: "refs/heads/Dev-020/089-p1a-fix2"},
        {"refs/heads/Dev-020/089-p1a-fix2"},
        [temp_root],
    ) == ([], [])

    # Worktree under a temp root with its branch: both flagged.
    assert conftest._test_made(
        {temp_wt: "refs/heads/chore/run-0001/c1"},
        {"refs/heads/chore/run-0001/c1"},
        [temp_root],
    ) == ([temp_wt], ["refs/heads/chore/run-0001/c1"])

    # New branch with no worktree: flagged.
    assert conftest._test_made(
        {},
        {"refs/heads/leaked-branch"},
        [temp_root],
    ) == ([], ["refs/heads/leaked-branch"])

    # Detached worktree under temp: worktree flagged, no branches.
    assert conftest._test_made(
        {detached_temp_wt: None},
        set(),
        [temp_root],
    ) == ([detached_temp_wt], [])

    # Mixed case and backslashes in a path under a temp root: still flagged.
    assert conftest._test_made(
        {mixed_temp_wt: "refs/heads/chore/mixed"},
        {"refs/heads/chore/mixed"},
        [temp_root],
    ) == ([mixed_temp_wt], ["refs/heads/chore/mixed"])


@pytest.mark.medium
def test_guard_classifier_with_temp_repo_external_vs_temp_worktrees(tmp_path):
    repo = tmp_path / "repo"
    temp_root = tmp_path / "temp_root"
    external_parent = tmp_path / "orca_workspaces"
    temp_root.mkdir()
    external_parent.mkdir()
    external_wt = external_parent / "w1"
    temp_wt = temp_root / "c1"

    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    (repo / "f.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    wt_before, br_before = conftest._repo_refs_snapshot(repo)
    try:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", "Dev-020/w1", str(external_wt)],
            check=True,
            capture_output=True,
            text=True,
        )
        wt_mid, br_mid = conftest._repo_refs_snapshot(repo)
        added_wt_mid = conftest._added(wt_before, wt_mid)
        flagged_wt_mid, flagged_br_mid = conftest._test_made(
            {wt: wt_mid[wt] for wt in added_wt_mid},
            set(conftest._added(br_before, br_mid)),
            [temp_root],
        )
        assert flagged_wt_mid == []
        assert flagged_br_mid == []

        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", "chore/c1", str(temp_wt)],
            check=True,
            capture_output=True,
            text=True,
        )
        wt_after, br_after = conftest._repo_refs_snapshot(repo)
        added_wt_after = conftest._added(wt_mid, wt_after)
        flagged_wt_after, flagged_br_after = conftest._test_made(
            {wt: wt_after[wt] for wt in added_wt_after},
            set(conftest._added(br_mid, br_after)),
            [temp_root],
        )
        assert len(flagged_wt_after) == 1
        assert flagged_wt_after[0].replace("\\", "/").endswith("/temp_root/c1")
        assert flagged_br_after == ["refs/heads/chore/c1"]
    finally:
        shutil.rmtree(external_wt, ignore_errors=True)
        shutil.rmtree(temp_wt, ignore_errors=True)


@pytest.mark.medium
def test_a_plain_core_application_does_not_break_the_module_fixture():
    try:
        import random_order  # noqa: F401
    except ImportError:
        pytest.skip("random_order (pytest-random-order) is not importable")

    # Run in a subprocess because Qt allows only one QCoreApplication/QApplication
    # instance per process; creating a plain QCoreApplication in the suite's own
    # process would break the live Qt app for subsequent tests.
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--timeout=120",
            "-p",
            "random_order",
            "--random-order-bucket=global",
            "--random-order-seed=2",
            "-p",
            "no:cacheprovider",
            "tests/test_shutdown.py",
            "tests/test_zorder.py",
            "tests/test_transcript.py",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = f"{result.stdout}\n{result.stderr}"
    summary_line = next(
        (line for line in reversed(result.stdout.splitlines()) if line.strip()),
        "",
    )
    assert result.returncode == 0, output
    assert "error" not in summary_line.lower(), summary_line


def _plant_suite_conftest(suite_dir: Path, repo_root: Path) -> None:
    real_conftest = str(repo_root / "tests" / "conftest.py")
    suite_dir.mkdir(parents=True, exist_ok=True)
    (suite_dir / "conftest.py").write_text(
        "import importlib.util\n"
        f"_spec = importlib.util.spec_from_file_location('_real_conftest', {real_conftest!r})\n"
        "_mod = importlib.util.module_from_spec(_spec)\n"
        "_spec.loader.exec_module(_mod)\n"
        "globals().update({k: v for k, v in vars(_mod).items() if not k.startswith('__')})\n",
        encoding="utf-8",
    )


@pytest.mark.medium
def test_xdist_workers_each_get_their_own_localappdata(tmp_path):
    try:
        import xdist  # noqa: F401
    except ImportError:
        pytest.skip("xdist (pytest-xdist) is not importable")

    import json
    import os

    repo_root = Path(__file__).resolve().parent.parent
    suite_dir = tmp_path / "suite"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake_real_localappdata = tmp_path / "real_localappdata"
    fake_real_localappdata.mkdir()
    _plant_suite_conftest(suite_dir, repo_root)

    (suite_dir / "conftest.py").write_text(
        (suite_dir / "conftest.py").read_text(encoding="utf-8")
        + "\nimport json as _json, os as _os\n"
        "def pytest_configure(config):\n"
        "    if not hasattr(config, 'workerinput'):\n"
        f"        (__import__('pathlib').Path({str(out_dir)!r}) / 'controller.json').write_text("
        "_json.dumps({\n"
        "            'pid': _os.getpid(),\n"
        "            'localappdata': _os.environ['LOCALAPPDATA'],\n"
        "            'test_localappdata': TEST_LOCALAPPDATA,\n"
        "            'real_localappdata': REAL_LOCALAPPDATA,\n"
        "        }), encoding='utf-8')\n",
        encoding="utf-8",
    )

    for idx, name in enumerate(("test_one.py", "test_two.py")):
        (suite_dir / name).write_text(
            "import json, os\n"
            "from pathlib import Path\n"
            "import conftest\n\n"
            f"def test_worker_{idx}():\n"
            "    wid = os.environ.get('PYTEST_XDIST_WORKER', 'main')\n"
            f"    out = Path({str(out_dir)!r}) / f'{{wid}}.json'\n"
            "    out.write_text(json.dumps({\n"
            "        'pid': os.getpid(),\n"
            "        'localappdata': os.environ['LOCALAPPDATA'],\n"
            "        'test_localappdata': conftest.TEST_LOCALAPPDATA,\n"
            "        'real_localappdata': conftest.REAL_LOCALAPPDATA,\n"
            "    }), encoding='utf-8')\n",
            encoding="utf-8",
        )

    env = dict(os.environ, LOCALAPPDATA=str(fake_real_localappdata))
    env.pop("SC_TEST_REAL_LOCALAPPDATA", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_XDIST_TESTRUNUID", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "2",
            "--dist",
            "loadfile",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(suite_dir),
            str(suite_dir),
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

    records = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in out_dir.glob("*.json")}
    worker_keys = [k for k in records if k.startswith("gw")]
    assert len(worker_keys) == 2, records
    assert "controller" in records, records

    all_keys = ("controller", *worker_keys)
    all_paths = [Path(records[k]["localappdata"]).resolve() for k in all_keys]
    assert len(set(all_paths)) == 3, records
    for key in all_keys:
        rec = records[key]
        path = Path(rec["localappdata"]).resolve()
        assert path != fake_real_localappdata.resolve()
        assert path.name.startswith("shadow-cursor-tests-")
        assert Path(rec["test_localappdata"]).resolve() == path, rec
        assert Path(rec["real_localappdata"]).resolve() == fake_real_localappdata.resolve(), rec
        assert not path.exists(), f"{key} scratch folder still exists: {path}"


@pytest.mark.medium
def test_xdist_guard_snapshots_once_in_controller_and_reports_branch_once(tmp_path):
    try:
        import xdist  # noqa: F401
    except ImportError:
        pytest.skip("xdist (pytest-xdist) is not importable")

    import json
    import os

    repo_root = Path(__file__).resolve().parent.parent
    throwaway_repo = tmp_path / "throwaway_repo"
    subprocess.run(["git", "init", str(throwaway_repo)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(throwaway_repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(throwaway_repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    (throwaway_repo / "f.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(throwaway_repo), "add", "f.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(throwaway_repo), "commit", "-m", "init"], check=True, capture_output=True)

    suite_dir = tmp_path / "suite"
    log_file = tmp_path / "guard_calls.jsonl"
    leak_guard_file = tmp_path / "worker_guard_leak.jsonl"
    clean_guard_file = tmp_path / "worker_guard_clean.jsonl"
    _plant_suite_conftest(suite_dir, repo_root)
    (suite_dir / "conftest.py").write_text(
        (suite_dir / "conftest.py").read_text(encoding="utf-8")
        + "\nimport json as _json, os as _os\n"
        "_orig_snap = _mod._repo_refs_snapshot\n"
        "_orig_note = _mod._stderr_note\n"
        "def _append_guard_log(kind, text=None):\n"
        "    role = _os.environ.get('PYTEST_XDIST_WORKER', 'controller')\n"
        "    entry = {'kind': kind, 'role': role, 'pid': _os.getpid(), 'text': text}\n"
        f"    with open({str(log_file)!r}, 'a', encoding='utf-8') as _f:\n"
        "        _f.write(_json.dumps(entry) + '\\n')\n"
        "def _wrapped_snap(r):\n"
        "    _append_guard_log('snapshot')\n"
        "    return _orig_snap(r)\n"
        "def _wrapped_note(text):\n"
        "    _append_guard_log('note', text)\n"
        "    return _orig_note(text)\n"
        "_mod._repo_refs_snapshot = _wrapped_snap\n"
        "_mod._stderr_note = _wrapped_note\n",
        encoding="utf-8",
    )
    (suite_dir / "test_leak.py").write_text(
        "import json, os, subprocess\n"
        "import conftest\n\n"
        "def test_adds_branch():\n"
        f"    with open({str(leak_guard_file)!r}, 'a', encoding='utf-8') as f:\n"
        "        f.write(json.dumps({'role': os.environ.get('PYTEST_XDIST_WORKER', 'controller'), 'guard_active': conftest._mod._GUARD_ACTIVE}) + '\\n')\n"
        f"    subprocess.run(['git', '-C', {str(throwaway_repo)!r}, 'branch', 'leaked-branch'], check=True)\n",
        encoding="utf-8",
    )
    (suite_dir / "test_clean.py").write_text(
        "import json, os\n"
        "import conftest\n\n"
        "def test_ok():\n"
        f"    with open({str(clean_guard_file)!r}, 'a', encoding='utf-8') as f:\n"
        "        f.write(json.dumps({'role': os.environ.get('PYTEST_XDIST_WORKER', 'controller'), 'guard_active': conftest._mod._GUARD_ACTIVE}) + '\\n')\n"
        "    assert True\n",
        encoding="utf-8",
    )

    env = dict(
        os.environ,
        SC_TEST_GUARD_REPO=str(throwaway_repo),
        SC_TEST_GUARD_TEMP_ROOTS=str(tmp_path / "temp_roots"),
    )
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_XDIST_TESTRUNUID", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            "2",
            "--dist",
            "loadfile",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(suite_dir),
            str(suite_dir),
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = f"{result.stdout}\n{result.stderr}"
    assert result.returncode == 1, output
    assert output.count("test run added branch refs/heads/leaked-branch") == 1, output

    entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    snap_entries = [e for e in entries if e["kind"] == "snapshot"]
    assert len(snap_entries) == 2, snap_entries
    assert all(e["role"] == "controller" for e in snap_entries), snap_entries

    branch_notes = [
        e for e in entries
        if e["kind"] == "note" and e["text"] == "test run added branch refs/heads/leaked-branch"
    ]
    assert len(branch_notes) == 1, branch_notes
    assert branch_notes[0]["role"] == "controller", branch_notes

    worker_records = [
        json.loads(line)
        for path in (leak_guard_file, clean_guard_file)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(worker_records) == 2, worker_records
    assert len({r["role"] for r in worker_records}) == 2, worker_records
    assert all(r["role"].startswith("gw") and r["guard_active"] is False for r in worker_records), worker_records


@pytest.mark.parametrize(
    ("expected_size", "src", "file_name", "extra_sources"),
    [
        pytest.param("small", "def test_pure():\n    assert 1 + 1 == 2\n", "", None, id="small_pure"),
        pytest.param("small", "import sqlite3\ndef test_mem():\n    sqlite3.connect(':memory:')\n", "", None, id="small_sqlite_memory"),
        pytest.param("small", "from PyQt6.QtGui import QColor\ndef test_color():\n    QColor(0, 0, 0)\n", "", None, id="small_qcolor"),
        pytest.param("small", "def test_http(http):\n    http.get('/ok')\n", "", None, id="small_local_http"),
        pytest.param("small", "def test_ip():\n    assert '127.0.0.1' != ''\n", "", None, id="small_literal_ip"),
        pytest.param("medium", "def test_disk(tmp_path):\n    assert tmp_path is not None\n", "", None, id="medium_tmp_path"),
        pytest.param("medium", "def test_write(p):\n    p.write_text('x')\n", "", None, id="medium_write_text"),
        pytest.param("medium", "import subprocess\ndef test_sub():\n    subprocess.run(['echo', 'hi'])\n", "", None, id="medium_subprocess"),
        pytest.param("medium", "def test_git(run):\n    run(['git', 'status'])\n", "", None, id="medium_git_arg"),
        pytest.param("medium", "import threading\ndef test_thr():\n    threading.Thread(target=lambda: None)\n", "", None, id="medium_threading"),
        pytest.param("medium", "import time\ndef test_wait():\n    time.sleep(0.01)\n", "", None, id="medium_sleep"),
        pytest.param("medium", "import socket\ndef test_net():\n    socket.socket()\n", "", None, id="medium_socket"),
        pytest.param("medium", "from fastapi.testclient import TestClient\ndef test_api(api):\n    TestClient(api)\n", "", None, id="medium_test_client"),
        pytest.param("medium", "def test_qt(app):\n    assert app is not None\n", "", None, id="medium_qt_app"),
        pytest.param("medium", "import sqlite3\ndef test_db():\n    sqlite3.connect('file.db')\n", "", None, id="medium_sqlite_disk"),
        pytest.param("medium", "def test_fake():\n    p = 'fake_claude.py'\n    assert p\n", "", None, id="medium_fake_cli"),
        pytest.param(
            "medium",
            "from helper_mod import auto_tmp\ndef test_uses_helper_autouse():\n    assert True\n",
            "",
            {
                "helper_mod": (
                    "import pytest\n"
                    "@pytest.fixture(autouse=True)\n"
                    "def auto_tmp(tmp_path):\n"
                    "    return tmp_path\n"
                )
            },
            id="medium_helper_autouse",
        ),
        pytest.param("large", "import win32gui\ndef test_desk():\n    win32gui.GetForegroundWindow()\n", "", None, id="large_win32gui"),
        pytest.param("large", "def test_overlay():\n    assert True\n", "tests/test_desktop_protection.py", None, id="large_desktop_file"),
    ],
)
def test_size_rules_classify_planted_sources(expected_size, src, file_name, extra_sources):
    res = size_rules.classify_file_tests(src, file_name=file_name, extra_sources=extra_sources)
    assert len(res) == 1
    cls = next(iter(res.values()))
    assert cls.size == expected_size, f"expected {expected_size}, got {cls} for:\n{src}"
