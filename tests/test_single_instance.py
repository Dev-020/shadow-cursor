"""#099: only one Shadow Cursor at a time (src/single_instance.py and the early block of src/main.py)."""

import os
import subprocess
import sys
import uuid

import pytest

from src import single_instance as si
from src.single_instance import (
    ALREADY_RUNNING_EXIT_CODE, ALREADY_RUNNING_MESSAGE, ERROR_ACCESS_DENIED, ERROR_ALREADY_EXISTS, MUTEX_NAME,
    MutexCalls, claim_single_instance, guard_single_instance, is_instance_running, release_single_instance,
)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="named mutexes are a Windows API")


class FakeCalls:
    """A fake kernel: records the calls; `create` answers from `answers` (handle, last_error)."""

    def __init__(self, handle=101, last_error=0, raises=None):
        self.handle, self.last_error, self.raises = handle, last_error, raises
        self.created, self.closed = [], []
        self.calls = MutexCalls(create=self._create, close=self.closed.append)

    def _create(self, name):
        self.created.append(name)
        if self.raises:
            raise self.raises
        return self.handle, self.last_error


@pytest.fixture(autouse=True)
def _clean_held():
    saved = dict(si._held)
    si._held.clear()
    yield
    si._held.clear()
    si._held.update(saved)


# ---- claim / release with fake calls ---------------------------------------------------------

def test_claim_keeps_the_handle_and_returns_claimed():
    fake = FakeCalls(handle=7)
    assert claim_single_instance("N", fake.calls) == "claimed"
    assert fake.created == ["N"] and fake.closed == []
    assert si._held == {"N": 7}


def test_claim_of_a_taken_mutex_closes_the_handle_and_returns_running():
    fake = FakeCalls(handle=8, last_error=ERROR_ALREADY_EXISTS)
    assert claim_single_instance("N", fake.calls) == "running"
    assert fake.closed == [8]
    assert si._held == {}


def test_a_second_claim_of_a_name_this_process_holds_is_running():
    fake = FakeCalls(handle=9)
    assert claim_single_instance("N", fake.calls) == "claimed"
    assert claim_single_instance("N", fake.calls) == "running"
    assert fake.created == ["N"]  # the second never reached the kernel
    assert si._held == {"N": 9}


def test_handle_zero_is_unavailable():
    fake = FakeCalls(handle=0, last_error=87)
    assert claim_single_instance("N", fake.calls) == "unavailable"
    assert si._held == {} and fake.closed == []


def test_handle_zero_with_access_denied_is_running():
    fake = FakeCalls(handle=0, last_error=ERROR_ACCESS_DENIED)
    assert claim_single_instance("N", fake.calls) == "running"
    assert si._held == {} and fake.closed == []


def test_create_raising_is_unavailable():
    fake = FakeCalls(raises=OSError("boom"))
    assert claim_single_instance("N", fake.calls) == "unavailable"
    assert si._held == {}


def test_a_non_windows_platform_is_unavailable(monkeypatch):
    monkeypatch.setattr(si.sys, "platform", "linux")
    assert claim_single_instance("N") == "unavailable"


def test_release_closes_and_forgets_the_handle():
    fake = FakeCalls(handle=11)
    claim_single_instance("N", fake.calls)
    release_single_instance("N", fake.calls)
    assert fake.closed == [11] and si._held == {}
    release_single_instance("N", fake.calls)  # nothing held: does nothing
    assert fake.closed == [11]
    assert claim_single_instance("N", fake.calls) == "claimed"  # and the name can be claimed again


def test_the_settled_constants():
    assert MUTEX_NAME == r"Local\ShadowCursor.App"
    assert ALREADY_RUNNING_EXIT_CODE == 3
    assert ERROR_ALREADY_EXISTS == 183


# ---- guard_single_instance with fakes --------------------------------------------------------

@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_skips_without_claiming(flag):
    def claim():
        raise AssertionError("must not claim")
    assert guard_single_instance(["--set", "X=1", flag], False, claim=claim) == "skipped"


def test_running_prints_the_message_and_exits_3_without_a_box_when_there_is_a_console():
    lines, boxes = [], []
    with pytest.raises(SystemExit) as exit_info:
        guard_single_instance([], False, claim=lambda: "running", out=lines.append, show_box=boxes.append)
    assert exit_info.value.code == ALREADY_RUNNING_EXIT_CODE == 3
    assert lines == [f"[Shadow Cursor] {ALREADY_RUNNING_MESSAGE}"]
    assert boxes == []


def test_running_without_a_console_also_shows_the_box():
    lines, boxes = [], []
    with pytest.raises(SystemExit) as exit_info:
        guard_single_instance(["--demo"], True, claim=lambda: "running", out=lines.append, show_box=boxes.append)
    assert exit_info.value.code == 3
    assert lines == [f"[Shadow Cursor] {ALREADY_RUNNING_MESSAGE}"]
    assert boxes == [ALREADY_RUNNING_MESSAGE]


@pytest.mark.parametrize("result", ["claimed", "unavailable"])
def test_claimed_and_unavailable_return_silently(result):
    lines, boxes = [], []
    assert guard_single_instance([], True, claim=lambda: result, out=lines.append, show_box=boxes.append) == result
    assert lines == [] and boxes == []


# ---- the real kernel calls, with a unique name -----------------------------------------------

def _child_claim(name):
    """Run `claim_single_instance(name)` in a fresh process; return what it printed."""
    code = "import sys; from src.single_instance import claim_single_instance; print(claim_single_instance(sys.argv[1]))"
    result = subprocess.run([sys.executable, "-c", code, name], capture_output=True, text=True,
                            timeout=60, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.medium
@windows_only
def test_the_real_mutex_is_claimed_once_and_seen_by_a_child_process():
    name = rf"Local\ShadowCursor.Test-{uuid.uuid4().hex}"
    try:
        assert claim_single_instance(name) == "claimed"
        assert claim_single_instance(name) == "running"
        assert _child_claim(name) == "running"
    finally:
        release_single_instance(name)
    assert _child_claim(name) == "claimed"  # released: a child claims it (and frees it on exit)


@pytest.mark.medium
@windows_only
def test_is_instance_running_detects_mutex_held_by_child_process():
    """Real OpenMutexW path: _held is empty in this process while a child holds the mutex."""
    name = rf"Local\ShadowCursor.Test-{uuid.uuid4().hex}"
    assert is_instance_running(name) is False
    code = (
        "import sys\n"
        f"sys.path.insert(0, {ROOT!r})\n"
        "from src.single_instance import claim_single_instance\n"
        "print(claim_single_instance(sys.argv[1]), flush=True)\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "claimed"
        assert is_instance_running(name) is True
    finally:
        proc.stdin.close()
        proc.wait(timeout=30)
    assert proc.returncode == 0, proc.stderr.read()
    assert is_instance_running(name) is False


def test_is_instance_running_openmutex_access_denied_and_handle_close(monkeypatch):
    """Fake kernel32: ERROR_ACCESS_DENIED (5) is unreachable from an unelevated test, and we
    verify CloseHandle is called whenever OpenMutexW returns a non-zero handle."""
    import ctypes

    closed = []

    class FakeWinCall:
        def __init__(self, fn):
            self._fn = fn
            self.argtypes = []
            self.restype = None

        def __call__(self, *args):
            return self._fn(*args)

    class FakeKernel32:
        def __init__(self, handle):
            self.OpenMutexW = FakeWinCall(lambda access, inherit, name: handle)
            self.CloseHandle = FakeWinCall(lambda h: closed.append(h))

    def setup(handle, last_error):
        fk = FakeKernel32(handle)
        monkeypatch.setattr(si.sys, "platform", "win32")
        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: fk)
        monkeypatch.setattr(ctypes, "set_last_error", lambda err: None)
        monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error)

    setup(0, ERROR_ACCESS_DENIED)
    assert is_instance_running(r"Local\ShadowCursor.Test-fake-denied") is True
    assert closed == []

    setup(0, 2)
    assert is_instance_running(r"Local\ShadowCursor.Test-fake-missing") is False
    assert closed == []

    setup(42, 0)
    assert is_instance_running(r"Local\ShadowCursor.Test-fake-handle") is True
    assert closed == [42]


# ---- the name the guard claims ---------------------------------------------------------------

def test_the_guard_claims_the_override_name_when_it_is_set(monkeypatch):
    seen = []
    monkeypatch.setattr(si, "claim_single_instance", lambda name=MUTEX_NAME, calls=None: seen.append(name) or "claimed")
    monkeypatch.setenv("SHADOW_CURSOR_INSTANCE_MUTEX", r"Local\ShadowCursor.Test-override")
    assert guard_single_instance([], False) == "claimed"
    assert seen == [r"Local\ShadowCursor.Test-override"]


def test_the_guard_claims_the_real_name_when_the_override_is_unset_or_empty(monkeypatch):
    seen = []
    monkeypatch.setattr(si, "claim_single_instance", lambda name=MUTEX_NAME, calls=None: seen.append(name) or "claimed")
    monkeypatch.delenv("SHADOW_CURSOR_INSTANCE_MUTEX", raising=False)
    guard_single_instance([], False)
    monkeypatch.setenv("SHADOW_CURSOR_INSTANCE_MUTEX", "")
    guard_single_instance([], False)
    assert seen == [MUTEX_NAME, MUTEX_NAME]


def test_the_test_run_has_its_own_mutex_name():
    """conftest points every test (and every subprocess it starts) away from the real mutex."""
    name = os.environ.get("SHADOW_CURSOR_INSTANCE_MUTEX", "")
    assert name.startswith(r"Local\ShadowCursor.Tests-") and name != MUTEX_NAME


def test_set_refuses_the_override():
    from src.launch_args import LaunchArgumentError, apply_launch_overrides
    environ = {}
    with pytest.raises(LaunchArgumentError):
        apply_launch_overrides(["--set", "SHADOW_CURSOR_INSTANCE_MUTEX=x"], environ)
    assert environ == {}


# ---- main.py, in a subprocess, with the test mutex held ---------------------------------------

@pytest.fixture
def test_mutex_held():
    """This test process holds the run's own test mutex (conftest's name, which the subprocess
    inherits). It always can, so these tests never skip, and never touch the real mutex."""
    name = os.environ["SHADOW_CURSOR_INSTANCE_MUTEX"]
    assert name != MUTEX_NAME
    claimed = claim_single_instance(name)
    try:
        assert claimed == "claimed"
        yield name
    finally:
        release_single_instance(name)


def _run_main(tmp_path, *args):
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "local"), APPDATA=str(tmp_path / "roaming"))
    return subprocess.run([sys.executable, os.path.join(ROOT, "src", "main.py"), *args],
                          capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp_path))


@pytest.mark.medium
@windows_only
def test_a_second_start_exits_3_with_the_message_and_touches_nothing(tmp_path, test_mutex_held):
    result = _run_main(tmp_path, "--set", "PATH=x")
    assert result.returncode == 3, result.stderr
    assert f"[Shadow Cursor] {ALREADY_RUNNING_MESSAGE}" in result.stdout
    assert not any("ShadowCursor" in p for p in map(str, tmp_path.rglob("*")))
    assert not (tmp_path / "local").exists() and not (tmp_path / "roaming").exists()


@pytest.mark.medium
@windows_only
def test_no_console_second_start_shows_box_before_redirect(tmp_path, test_mutex_held):
    box_file = tmp_path / "box.txt"
    user32_file = tmp_path / "user32_box.txt"
    code = (
        "import ctypes, runpy, sys\n"
        f"sys.path.insert(0, {ROOT!r})\n"
        "import src.single_instance as si\n"
        f"si._message_box = lambda msg: open({str(box_file)!r}, 'w', encoding='utf-8').write(msg)\n"
        f"ctypes.windll.user32.MessageBoxW = lambda hwnd, text, title, flags: (open({str(user32_file)!r}, 'w', encoding='utf-8').write(f'{{title}}: {{text}}'), 0)[1]\n"
        "sys.stdout = None\n"
        "sys.stderr = None\n"
        "main_py = sys.argv[1]\n"
        "sys.argv = [main_py, '--set', 'PATH=x']\n"
        "runpy.run_path(main_py, run_name='__main__')\n"
    )
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "local"), APPDATA=str(tmp_path / "roaming"))
    result = subprocess.run(
        [sys.executable, "-c", code, os.path.join(ROOT, "src", "main.py")],
        capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp_path),
    )
    assert result.returncode == 3, result.stderr
    assert box_file.read_text(encoding="utf-8") == ALREADY_RUNNING_MESSAGE
    assert not user32_file.exists()
    assert not (tmp_path / "local" / "ShadowCursor").exists()


@pytest.mark.medium
@windows_only
def test_help_still_works_while_another_instance_runs(tmp_path, test_mutex_held):
    result = _run_main(tmp_path, "--help")
    assert result.returncode == 0, result.stderr
    assert "--target-repo" in result.stdout and "--set" in result.stdout
    assert ALREADY_RUNNING_MESSAGE not in result.stdout
