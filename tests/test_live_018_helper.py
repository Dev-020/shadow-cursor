"""Tests for tools/live/018.py (#018 live resource helper)."""
import importlib.util
import json
import os
import sys
from types import SimpleNamespace

import psutil
import pytest

_HELPER_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "tools", "live", "018.py")
)
_SPEC = importlib.util.spec_from_file_location("live_018", _HELPER_PATH)
live_018 = importlib.util.module_from_spec(_SPEC)
sys.modules["live_018"] = live_018
_SPEC.loader.exec_module(live_018)


class _FakeProc:
    """Plain fake process object matching the psutil.Process methods used by 018.py."""

    def __init__(
        self,
        pid,
        ppid,
        name,
        cmdline,
        private_mb=10.0,
        rss_mb=15.0,
        cpu_pct=0.0,
        exc=None,
    ):
        self.pid = pid
        self._ppid = ppid
        self._name = name
        self._cmdline = list(cmdline)
        self._mem = SimpleNamespace(
            private=int(private_mb * 1024 * 1024),
            rss=int(rss_mb * 1024 * 1024),
        )
        self._cpu_pct = cpu_pct
        self._exc = exc

    def ppid(self):
        if self._exc is not None:
            raise self._exc
        return self._ppid

    def name(self):
        if self._exc is not None:
            raise self._exc
        return self._name

    def cmdline(self):
        if self._exc is not None:
            raise self._exc
        return list(self._cmdline)

    def memory_info(self):
        if self._exc is not None:
            raise self._exc
        return self._mem

    def cpu_percent(self, interval=None):
        if self._exc is not None:
            raise self._exc
        return self._cpu_pct


def test_find_app_processes_matches_launcher_and_main_py():
    procs = [
        _FakeProc(1, 0, "explorer.exe", ["C:\\Windows\\explorer.exe"]),
        _FakeProc(10, 1, "python.exe", ["python.exe", "other_script.py"]),
        _FakeProc(20, 1, "python.exe", ["python.exe", "src\\main.py", "--debug"]),
        _FakeProc(30, 1, "ShadowCursor.exe", ["C:\\App\\ShadowCursor.exe"]),
    ]
    found = live_018.find_app_processes(procs)
    assert [p.pid for p in found] == [20, 30]


def test_walk_process_tree_and_mcp_flag():
    root = _FakeProc(100, 1, "python.exe", ["python.exe", "src/main.py"], private_mb=90.0)
    claude = _FakeProc(101, 100, "claude.exe", ["claude.exe", "-p"], private_mb=200.0)
    claude_child = _FakeProc(102, 101, "node.exe", ["node.exe", "helper.js"], private_mb=30.0)
    agy = _FakeProc(103, 100, "agy.exe", ["agy.exe", "--profile"], private_mb=150.0)
    agy_cmd = _FakeProc(104, 103, "cmd.exe", ["cmd.exe", "/c", "npx", "mcp-server"], private_mb=5.0)
    agy_node = _FakeProc(105, 104, "node.exe", ["node.exe", "server.js"], private_mb=60.0)
    agy_plain = _FakeProc(106, 103, "python.exe", ["python.exe", "worker.py"], private_mb=20.0)
    unrelated = _FakeProc(999, 1, "node.exe", ["node.exe", "mcp.js"], private_mb=50.0)

    all_procs = [root, claude, claude_child, agy, agy_cmd, agy_node, agy_plain, unrelated]
    tree = live_018.walk_process_tree([root], all_procs)
    by_pid = {e["pid"]: e for e in tree}

    assert set(by_pid.keys()) == {100, 101, 102, 103, 104, 105, 106}
    assert 999 not in by_pid

    # Under Claude, node.exe is NOT under AGY's tree, so mcp_suspect is False.
    assert by_pid[102]["under_agy"] is False
    assert by_pid[102]["mcp_suspect"] is False

    # agy.exe itself is the root of AGY's subtree, not a child MCP server.
    assert by_pid[103]["under_agy"] is False
    assert by_pid[103]["mcp_suspect"] is False

    # Descendants of agy.exe with MCP tokens are flagged.
    assert by_pid[104]["under_agy"] is True
    assert by_pid[104]["mcp_suspect"] is True
    assert by_pid[105]["under_agy"] is True
    assert by_pid[105]["mcp_suspect"] is True

    # Descendant of agy.exe without MCP tokens is under_agy=True, mcp_suspect=False.
    assert by_pid[106]["under_agy"] is True
    assert by_pid[106]["mcp_suspect"] is False


def test_walk_process_tree_skips_nosuchprocess_and_access_denied():
    root = _FakeProc(100, 1, "python.exe", ["python.exe", "src/main.py"])
    gone = _FakeProc(101, 100, "agy.exe", ["agy.exe"], exc=psutil.NoSuchProcess(101))
    denied = _FakeProc(102, 100, "secret.exe", ["secret.exe"], exc=psutil.AccessDenied(102))
    alive = _FakeProc(103, 100, "claude.exe", ["claude.exe"])

    tree = live_018.walk_process_tree([root], [root, gone, denied, alive])
    assert [e["pid"] for e in tree] == [100, 103]


def test_format_compare_includes_current_and_note_11_baselines():
    sample_idle = {
        "command": "idle",
        "timestamp": "2026-12-03T11:45:00",
        "tree_cpu_avg_pct": 0.21,
        "tree_cpu_peak_pct": 0.55,
        "total_private_mb": 240.5,
        "total_rss_mb": 310.2,
        "process_count": 3,
    }
    table = live_018.format_compare(sample_idle)
    assert "Current run (2026-12-03T11:45:00)" in table
    assert "0.210%" in table
    assert "240.5" in table
    assert "Note 11 (2026-09-17, lines 26-35" in table
    assert "Note 11 (2026-09-18, line 55" in table


@pytest.mark.medium
def test_write_json_and_cmd_compare_roundtrip(tmp_path):
    payload = {
        "command": "idle",
        "timestamp": "2026-12-03T11:50:00",
        "settle_seconds": 15.0,
        "duration_seconds": 60.0,
        "interval_seconds": 1.0,
        "logical_cpus": 12,
        "samples": 60,
        "tree_cpu_avg_pct": 0.15,
        "tree_cpu_peak_pct": 0.40,
        "total_private_mb": 200.0,
        "total_rss_mb": 250.0,
        "process_count": 2,
        "process_count_max": 2,
        "processes": [
            {
                "pid": 100,
                "ppid": 1,
                "name": "python.exe",
                "cmdline": ["python.exe", "src/main.py"],
                "cpu_avg_pct": 0.15,
                "cpu_peak_pct": 0.40,
                "private_mb": 90.0,
                "rss_mb": 110.0,
            }
        ],
    }
    out_path = live_018._write_json("idle", payload, out_dir=str(tmp_path))
    assert os.path.isfile(out_path)
    assert os.path.basename(out_path).startswith("018_idle_")

    with open(out_path, encoding="utf-8") as f:
        loaded = json.load(f)
    for key in (
        "command",
        "timestamp",
        "logical_cpus",
        "samples",
        "tree_cpu_avg_pct",
        "tree_cpu_peak_pct",
        "total_private_mb",
        "total_rss_mb",
        "process_count",
        "processes",
    ):
        assert key in loaded

    assert live_018.cmd_compare(out_path) == 0
    assert live_018.cmd_compare(str(tmp_path / "missing.json")) == 1


def test_no_app_running_returns_exit_code_1(capsys):
    assert live_018.collect_children(seconds=2.0, find_roots=lambda: []) == 1
    assert "No Shadow Cursor process running" in capsys.readouterr().out
    assert live_018.collect_idle(settle=0.0, seconds=1.0, find_roots=lambda: []) == 1
    assert "No Shadow Cursor process running" in capsys.readouterr().out
