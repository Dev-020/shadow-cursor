"""#079 S2: what the running app needs from the launcher: output to a log file when there is no
console, `helper_python()` on the base interpreter, `launcher_status()`, the stale-launcher line, and
the three launch points that use `helper_python()`. Fakes and `tmp_path` only: nothing here touches
the real %LOCALAPPDATA%, %APPDATA% or a real launcher."""

import io
import os
import re
import subprocess
import sys
import time

import pytest

import src.launcher as launcher
from src import engine_profiles
from src.launch_args import redirect_output_if_no_console
from src.launcher import helper_python, launcher_status
from src.middleman import figures
from src.orchestration import command_hook


# ---- helper_python ---------------------------------------------------------------------------

@pytest.fixture
def base_prefix(tmp_path, monkeypatch):
    base = tmp_path / "Python312"
    base.mkdir()
    monkeypatch.setattr(sys, "base_prefix", str(base))
    return base


@pytest.mark.medium
@pytest.mark.parametrize("name", ["python.exe", "PYTHONW.EXE", "Python.Exe", "pythonw.exe"])
def test_helper_python_keeps_a_normal_interpreter(monkeypatch, base_prefix, name):
    (base_prefix / "python.exe").write_text("")
    exe = os.path.join("C:\\somewhere", "venv", "Scripts", name)
    monkeypatch.setattr(sys, "executable", exe)
    assert helper_python() == exe


@pytest.mark.medium
def test_helper_python_under_the_launcher_uses_the_base_python_exe(monkeypatch, base_prefix):
    (base_prefix / "python.exe").write_text("")
    monkeypatch.setattr(sys, "executable", str(base_prefix / ".." / "launcher" / "bin" / "ShadowCursor.exe"))
    assert helper_python() == os.path.join(str(base_prefix), "python.exe")


@pytest.mark.medium
def test_helper_python_falls_back_to_sys_executable_without_a_base_python_exe(monkeypatch, base_prefix):
    exe = str(base_prefix / "launcher" / "bin" / "ShadowCursor.exe")
    monkeypatch.setattr(sys, "executable", exe)
    assert not (base_prefix / "python.exe").exists()
    assert helper_python() == exe


def test_helper_python_is_sys_executable_in_the_test_run():
    assert helper_python() == sys.executable


# ---- the three launch points -----------------------------------------------------------------

def test_the_mcp_entry_uses_helper_python(monkeypatch):
    monkeypatch.setattr(engine_profiles, "helper_python", lambda: "C:/base/python.exe")
    entry = engine_profiles.agent_mcp_server_entry("tok", "orchestrator", bridge_url="http://127.0.0.1:1")
    assert entry["command"] == "C:/base/python.exe"


@pytest.mark.medium
def test_the_figure_renderer_command_uses_helper_python(tmp_path, monkeypatch):
    seen = []

    def popen(cmd, *args, **kwargs):
        seen.append(cmd)
        raise OSError("stop here: only the command line is under test")

    monkeypatch.setattr(figures, "helper_python", lambda: "C:/base/python.exe")
    monkeypatch.setattr(figures.subprocess, "Popen", popen)
    spec = {"x": {"min": 0, "max": 5}, "functions": [{"expr": "x^2"}]}

    result = figures.draw_figure(spec, str(tmp_path / "f.png"), str(tmp_path / "f.thumb.png"))

    assert result["ok"] is False
    assert seen == [["C:/base/python.exe", "-m", "src.middleman.figure_render"]]


def test_the_hook_command_uses_helper_python(monkeypatch):
    """`command_hook.py` imports no `src` module (a test pins that: the hook runs as a standalone
    script), so the app side, `agent_claude_settings`, hands it `helper_python()` for both forms."""
    monkeypatch.setattr(engine_profiles, "helper_python", lambda: "C:/base/python.exe")
    worker = engine_profiles.agent_claude_settings(roots=["C:/work"])
    orchestrator = engine_profiles.agent_claude_settings(roots_file="C:/work/roots.json")
    for settings in (worker, orchestrator):
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        assert command.startswith('"C:/base/python.exe" "')
    # hook_command itself still defaults to sys.executable and accepts an explicit interpreter.
    assert command_hook.hook_command(["C:/work"]).startswith('"' + sys.executable.replace("\\", "/") + '"')


# ---- redirect_output_if_no_console -----------------------------------------------------------

@pytest.fixture
def streams(tmp_path, monkeypatch):
    """Restores sys.stdout/sys.stderr and closes any log file a test opened, so Windows can delete
    tmp_path afterwards. `tmp_path` is requested first, so this tears down before it."""
    real_out, real_err = sys.stdout, sys.stderr
    yield
    opened = {id(s): s for s in (sys.stdout, sys.stderr) if s is not None and s not in (real_out, real_err)}
    sys.stdout, sys.stderr = real_out, real_err
    for stream in opened.values():
        stream.close()


HEADER_PATTERN = re.compile(
    r"\[Shadow Cursor\] Log of pid (\d+), started (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \((.+?)\): (.*)\Z", re.S)


def log_body(path):
    """A redirected log's text after its first (header) line, which is checked on the way."""
    header, newline, body = path.read_text(encoding="utf-8").partition("\n")
    assert newline and HEADER_PATTERN.match(header), header
    return body


@pytest.mark.medium
def test_redirect_writes_stdout_and_stderr_to_the_log(tmp_path, monkeypatch, streams):
    logs = tmp_path / "logs"
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    assert redirect_output_if_no_console(str(logs)) is True
    assert sys.stdout is sys.stderr and sys.stdout is not None
    print("hello out")
    print("hello err", file=sys.stderr)
    sys.stdout.flush()

    assert log_body(logs / "shadow-cursor.log") == "hello out\nhello err\n"


@pytest.mark.medium
def test_redirect_triggers_when_only_one_stream_is_missing(tmp_path, monkeypatch, streams):
    monkeypatch.setattr(sys, "stderr", None)
    assert redirect_output_if_no_console(str(tmp_path / "logs")) is True
    assert sys.stdout is sys.stderr


@pytest.mark.medium
def test_redirect_rotates_the_previous_log(tmp_path, monkeypatch, streams):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "shadow-cursor.log").write_text("run two", encoding="utf-8")
    (logs / "shadow-cursor.log.1").write_text("run one", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    redirect_output_if_no_console(str(logs))
    print("run three")
    sys.stdout.flush()

    assert (logs / "shadow-cursor.log.1").read_text(encoding="utf-8") == "run two"
    assert log_body(logs / "shadow-cursor.log") == "run three\n"


@pytest.mark.medium
def test_redirect_log_survives_text_a_file_cannot_encode(tmp_path, monkeypatch, streams):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    redirect_output_if_no_console(str(tmp_path / "logs"))
    print("lone surrogate: \udc80")  # strict UTF-8 would raise here
    sys.stdout.flush()
    assert "lone surrogate" in (tmp_path / "logs" / "shadow-cursor.log").read_text(encoding="utf-8")


@pytest.mark.medium
def test_a_log_another_instance_holds_is_never_truncated(tmp_path, monkeypatch, streams):
    """B1: instance one holds shadow-cursor.log open (Python's open() allows no delete/rename), so
    the rotation fails. Instance two must not open that file with "w"; it writes to its own
    shadow-cursor-<pid>.log."""
    logs = tmp_path / "logs"
    logs.mkdir()
    held = open(logs / "shadow-cursor.log", "w", encoding="utf-8")
    try:
        held.write("instance one: startup line\n" * 50)
        held.flush()
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        assert redirect_output_if_no_console(str(logs)) is True
        print("instance two: port already in use")
        sys.stdout.flush()
    finally:
        held.close()

    assert (logs / "shadow-cursor.log").read_text(encoding="utf-8") == "instance one: startup line\n" * 50
    own = logs / f"shadow-cursor-{os.getpid()}.log"
    assert log_body(own) == "instance two: port already in use\n"
    assert not (logs / "shadow-cursor.log.1").exists()  # nothing was rotated


@pytest.mark.medium
def test_leftover_pid_logs_are_swept_after_a_successful_rotation(tmp_path, monkeypatch, streams):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "shadow-cursor.log").write_text("previous run", encoding="utf-8")
    (logs / "shadow-cursor-111.log").write_text("dead second instance", encoding="utf-8")
    (logs / "notes.log").write_text("not ours", encoding="utf-8")
    still_running = open(logs / "shadow-cursor-222.log", "w", encoding="utf-8")  # held: its delete fails
    still_running.write("a running second instance")
    still_running.flush()
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        assert redirect_output_if_no_console(str(logs)) is True
        sys.stdout.flush()
    finally:
        still_running.close()

    assert (logs / "shadow-cursor.log.1").read_text(encoding="utf-8") == "previous run"
    assert not (logs / "shadow-cursor-111.log").exists()
    assert (logs / "shadow-cursor-222.log").read_text(encoding="utf-8") == "a running second instance"
    assert (logs / "notes.log").exists()


@pytest.mark.medium
def test_leftover_pid_logs_are_kept_when_the_rotation_failed(tmp_path, monkeypatch, streams):
    """The sweep runs only after a successful rotation: while another instance holds the main log,
    a sibling's -<pid> log may be live."""
    logs = tmp_path / "logs"
    logs.mkdir()
    held = open(logs / "shadow-cursor.log", "w", encoding="utf-8")
    (logs / "shadow-cursor-111.log").write_text("x", encoding="utf-8")
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        redirect_output_if_no_console(str(logs))
        sys.stdout.flush()
    finally:
        held.close()
    assert (logs / "shadow-cursor-111.log").exists()


@pytest.mark.medium
def test_redirect_is_a_no_op_when_the_streams_exist(tmp_path, monkeypatch, streams):
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    logs = tmp_path / "logs"

    assert redirect_output_if_no_console(str(logs)) is False
    assert sys.stdout is out and sys.stderr is err
    assert not logs.exists()


@pytest.mark.medium
def test_redirect_default_folder_is_under_localappdata_resolved_at_call_time(tmp_path, monkeypatch, streams):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    assert redirect_output_if_no_console() is True
    sys.stdout.flush()

    assert (tmp_path / "local" / "ShadowCursor" / "logs" / "shadow-cursor.log").is_file()


# ---- the log header (#079 round 2) -----------------------------------------------------------

@pytest.mark.medium
def test_the_first_line_of_a_redirected_log_says_whose_it_is(tmp_path, monkeypatch, streams):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "argv", ["C:/repo/src/main.py", "--name", "two words", "--set", "SHADOW_CURSOR_X=1"])
    before = time.time()

    redirect_output_if_no_console(str(tmp_path / "logs"))
    sys.stdout.flush()

    first = (tmp_path / "logs" / "shadow-cursor.log").read_text(encoding="utf-8").splitlines()[0]
    match = HEADER_PATTERN.match(first)
    assert match, first
    pid, started, executable, arguments = match.groups()
    assert int(pid) == os.getpid()
    assert before - 2 <= time.mktime(time.strptime(started, "%Y-%m-%d %H:%M:%S")) <= time.time() + 2
    assert executable == os.path.basename(sys.executable)
    assert arguments == subprocess.list2cmdline(sys.argv) == 'C:/repo/src/main.py --name "two words" --set SHADOW_CURSOR_X=1'
    assert re.search(r"pid (\d+)", first).group(1) == str(os.getpid())  # the helper's pattern


@pytest.mark.medium
def test_log_header_masks_secret_set_values(tmp_path, monkeypatch, streams):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "argv", [
        "C:/repo/src/main.py",
        "--set", "SHADOW_CURSOR_PI_OLLAMA_API_KEY=secret-key-1",
        "--set=SHADOW_CURSOR_AUTH_TOKEN=secret-token-2",
        "--set", "SHADOW_CURSOR_CLIENT_SECRET=secret-3",
        "--set", "SHADOW_CURSOR_DB_PASSWORD=secret-4",
        "--set", "--set", "SHADOW_CURSOR_REPEAT_SECRET=secret-5",
        "--set", "--set=SHADOW_CURSOR_REPEAT_TOKEN=secret-6",
        "--set", "SHADOW_CURSOR_X=visible",
    ])

    redirect_output_if_no_console(str(tmp_path / "logs"))
    sys.stdout.flush()

    first = (tmp_path / "logs" / "shadow-cursor.log").read_text(encoding="utf-8").splitlines()[0]
    assert re.search(r"pid (\d+)", first).group(1) == str(os.getpid())
    for secret in ("secret-key-1", "secret-token-2", "secret-3", "secret-4", "secret-5", "secret-6"):
        assert secret not in first
    assert "SHADOW_CURSOR_PI_OLLAMA_API_KEY=***" in first
    assert "--set=SHADOW_CURSOR_AUTH_TOKEN=***" in first
    assert "SHADOW_CURSOR_CLIENT_SECRET=***" in first
    assert "SHADOW_CURSOR_DB_PASSWORD=***" in first
    assert "SHADOW_CURSOR_REPEAT_SECRET=***" in first
    assert "--set=SHADOW_CURSOR_REPEAT_TOKEN=***" in first
    assert "SHADOW_CURSOR_X=visible" in first


@pytest.mark.medium
def test_live_helper_instance_reports_access_denied(monkeypatch, capsys):
    import ctypes
    import importlib.util

    helper_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tools", "live", "079.py"))
    spec = importlib.util.spec_from_file_location("live_079_helper", helper_path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    class FakeKernel32:
        class OpenMutexW:
            argtypes = []
            restype = None

            def __new__(cls, *args):
                return 0

        class CloseHandle:
            argtypes = []

    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: FakeKernel32())
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)
    helper.cmd_instance()
    assert "exists (access denied)" in capsys.readouterr().out


@pytest.mark.medium
def test_live_helper_log_survives_oserror_in_sort_and_header(tmp_path, monkeypatch, capsys):
    import importlib.util

    helper_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tools", "live", "079.py"))
    spec = importlib.util.spec_from_file_location("live_079_helper", helper_path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    logs = tmp_path / "logs"
    logs.mkdir()
    good = logs / "shadow-cursor.log"
    good.write_text("[Shadow Cursor] Log of pid 999999, started 2026-01-01 00:00:00 (python.exe): main.py\nline1\n", encoding="utf-8")
    vanished = logs / "shadow-cursor-123.log"
    vanished.write_text("x", encoding="utf-8")

    real_getmtime = os.path.getmtime

    def fake_getmtime(path):
        if os.path.basename(path) == "shadow-cursor-123.log":
            raise FileNotFoundError("vanished")
        return real_getmtime(path)

    real_open = open

    def fake_open(path, *args, **kwargs):
        if os.path.basename(str(path)) == "shadow-cursor-123.log":
            raise PermissionError("locked")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(helper, "default_log_dir", lambda: str(logs))
    monkeypatch.setattr(helper.os.path, "getmtime", fake_getmtime)
    monkeypatch.setattr("builtins.open", fake_open)

    assert helper._header_pid(str(vanished)) is None
    helper.cmd_log(lines=5)
    out = capsys.readouterr().out
    assert "shadow-cursor.log" in out and "line1" in out


@pytest.mark.medium
def test_the_pid_fallback_log_has_the_header_too(tmp_path, monkeypatch, streams):
    logs = tmp_path / "logs"
    logs.mkdir()
    held = open(logs / "shadow-cursor.log", "w", encoding="utf-8")
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        redirect_output_if_no_console(str(logs))
        sys.stdout.flush()
    finally:
        held.close()
    own = logs / f"shadow-cursor-{os.getpid()}.log"
    assert HEADER_PATTERN.match(own.read_text(encoding="utf-8").splitlines()[0])
    assert (logs / "shadow-cursor.log").read_text(encoding="utf-8") == ""  # the held log is untouched


@pytest.mark.medium
def test_nothing_is_written_when_the_streams_exist(tmp_path, monkeypatch, streams):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    assert redirect_output_if_no_console(str(tmp_path / "logs")) is False
    assert out.getvalue() == "" and not (tmp_path / "logs").exists()


@pytest.mark.medium
def test_no_header_goes_to_devnull_when_there_is_no_log_folder(tmp_path, monkeypatch, streams):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the folder should be", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert redirect_output_if_no_console(str(blocker / "logs")) is True
    assert sys.stdout.name == os.devnull


# ---- launcher_status -------------------------------------------------------------------------

def make_base(tmp_path, monkeypatch, dlls=("python312.dll", "python3.dll")):
    base = tmp_path / "Python312"
    base.mkdir()
    for name in dlls:
        (base / name).write_text("")
    monkeypatch.setattr(sys, "base_prefix", str(base))
    return base


def make_bin(root, home, dlls=("python312.dll", "python3.dll"), exe=True, cfg=True):
    bin_dir = root / "launcher" / "bin"
    bin_dir.mkdir(parents=True)
    if exe:
        (bin_dir / "ShadowCursor.exe").write_text("")
    for name in dlls:
        (bin_dir / name).write_text("")
    if cfg:
        (bin_dir / "pyvenv.cfg").write_text(f"home = {home}\ninclude-system-site-packages = true\n", encoding="utf-8")
    return bin_dir


@pytest.mark.medium
def test_status_missing_without_a_launcher(tmp_path, monkeypatch):
    make_base(tmp_path, monkeypatch)
    assert launcher_status(str(tmp_path / "root")) == "missing"


@pytest.mark.medium
def test_status_missing_without_the_exe(tmp_path, monkeypatch):
    base = make_base(tmp_path, monkeypatch)
    make_bin(tmp_path / "root", base, exe=False)
    assert launcher_status(str(tmp_path / "root")) == "missing"


@pytest.mark.medium
def test_status_current(tmp_path, monkeypatch):
    base = make_base(tmp_path, monkeypatch)
    make_bin(tmp_path / "root", base)
    assert launcher_status(str(tmp_path / "root")) == "current"


@pytest.mark.medium
def test_status_current_ignores_case_and_slash_style_of_home(tmp_path, monkeypatch):
    base = make_base(tmp_path, monkeypatch)
    make_bin(tmp_path / "root", str(base).upper().replace("\\", "/") + "/")
    assert launcher_status(str(tmp_path / "root")) == "current"


@pytest.mark.medium
def test_status_stale_when_home_names_another_python(tmp_path, monkeypatch):
    make_base(tmp_path, monkeypatch)
    make_bin(tmp_path / "root", tmp_path / "Python311")
    assert launcher_status(str(tmp_path / "root")) == "stale"


@pytest.mark.medium
def test_status_stale_when_the_python_dll_differs(tmp_path, monkeypatch):
    base = make_base(tmp_path, monkeypatch, dlls=("python313.dll", "python3.dll"))
    make_bin(tmp_path / "root", base, dlls=("python312.dll", "python3.dll"))
    assert launcher_status(str(tmp_path / "root")) == "stale"


@pytest.mark.medium
def test_status_stale_when_a_python_dll_is_upgraded_in_place(tmp_path, monkeypatch):
    base = make_base(tmp_path, monkeypatch)
    make_bin(tmp_path / "root", base)
    (base / "python312.dll").write_bytes(b"new-patch-bytes")
    assert launcher_status(str(tmp_path / "root")) == "stale"


@pytest.mark.medium
def test_python_dlls_match_lists_each_folder_once(tmp_path, monkeypatch):
    import glob

    base = make_base(tmp_path, monkeypatch)
    make_bin(tmp_path / "root", base)
    calls = []
    real_glob = glob.glob

    def counting_glob(pattern, *args, **kwargs):
        calls.append(pattern)
        return real_glob(pattern, *args, **kwargs)

    monkeypatch.setattr(launcher.glob, "glob", counting_glob)
    assert launcher_status(str(tmp_path / "root")) == "current"
    assert len(calls) == 2


@pytest.mark.medium
def test_status_stale_without_a_readable_pyvenv_cfg(tmp_path, monkeypatch):
    make_base(tmp_path, monkeypatch)
    make_bin(tmp_path / "root", "unused", cfg=False)
    assert launcher_status(str(tmp_path / "root")) == "stale"


@pytest.mark.medium
def test_status_default_root_is_resolved_from_localappdata_at_call_time(tmp_path, monkeypatch):
    base = make_base(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    make_bin(tmp_path / "local" / "ShadowCursor", base)
    assert launcher_status() == "current"


# ---- the stale line in main() ----------------------------------------------------------------

def test_stale_line_printed_once_on_a_normal_interpreter(monkeypatch, capsys):
    import src.main as main_module

    monkeypatch.setattr(launcher, "launcher_status", lambda root=None: "stale")
    assert main_module.report_stale_launcher() is True
    out = capsys.readouterr().out
    assert out == (
        "[Shadow Cursor] The Start-menu launcher was built for another Python; "
        "run: python tools/install_launcher.py\n"
    )


@pytest.mark.parametrize("status", ["missing", "current"])
def test_no_stale_line_when_missing_or_current(monkeypatch, capsys, status):
    import src.main as main_module

    monkeypatch.setattr(launcher, "launcher_status", lambda root=None: status)
    assert main_module.report_stale_launcher() is False
    assert capsys.readouterr().out == ""


def test_no_stale_line_under_the_launcher_itself(monkeypatch, capsys):
    import src.main as main_module

    monkeypatch.setattr(launcher, "launcher_status", lambda root=None: "stale")
    monkeypatch.setattr(launcher, "helper_python", lambda: "C:/base/python.exe")
    monkeypatch.setattr(sys, "executable", "C:/launcher/bin/ShadowCursor.exe")
    assert main_module.report_stale_launcher() is False
    assert capsys.readouterr().out == ""


def test_the_stale_check_swallows_every_error(monkeypatch, capsys):
    import src.main as main_module

    def boom(root=None):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(launcher, "launcher_status", boom)
    assert main_module.report_stale_launcher() is False
    assert capsys.readouterr().out == ""


# ---- the early block of main.py, in a subprocess ---------------------------------------------

@pytest.mark.medium
def test_a_normal_start_with_a_bad_flag_prints_and_exits_2_without_a_message_box(tmp_path):
    """With a console (this subprocess has pipes) the redirect does nothing and no box is shown;
    the log folder stays empty. Exit code 2 and the message are S1's; this checks the guard."""
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "local"))
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    result = subprocess.run(
        [sys.executable, os.path.join(root, "src", "main.py"), "--set", "PATH=x"],
        capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp_path),
    )
    assert result.returncode == 2
    assert "[Shadow Cursor] --set accepts only" in result.stdout
    assert not (tmp_path / "local").exists()
