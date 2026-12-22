r"""#079 S4: shortcuts and `tools/install_launcher.py`.

A real .lnk is written to and read back from `tmp_path` (COM, no Start menu). The CLI tests run
`main()` in-process with `--root` and `--shortcut-dir` inside `tmp_path` and `build_launcher` replaced
by a stub that makes a fake launcher folder, so no 7 MB copy is made. An autouse fixture also points
%APPDATA% and %LOCALAPPDATA% at an empty folder, so a mistake could never reach the real ones."""

import importlib.util
import io
import os
import subprocess
import sys

import pytest

import src.launcher as launcher
from src.launcher import read_shortcut, repo_root, write_shortcut

pytestmark = pytest.mark.medium

TOOL = os.path.join(repo_root(), "tools", "install_launcher.py")
_spec = importlib.util.spec_from_file_location("install_launcher_tool", TOOL)
installer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(installer)

MAIN_PY = os.path.join(repo_root(), "src", "main.py")


@pytest.fixture(autouse=True)
def _no_real_folders(tmp_path, monkeypatch):
    guard = tmp_path / "guard"
    monkeypatch.setenv("APPDATA", str(guard / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(guard / "local"))
    yield guard
    # (The shell itself makes local/Microsoft/Windows/Caches when a link is saved; that is not ours.)
    written = [p for p in guard.rglob("*") if p.name in ("ShadowCursor", "Shadow Cursor", "Start Menu") or p.suffix == ".lnk"]
    assert not written, f"something wrote to the default %APPDATA%/%LOCALAPPDATA%: {written}"


@pytest.fixture(autouse=True)
def _as_the_base_python(monkeypatch):
    """The installer refuses to run from a virtual environment, and the suite may well be in one.
    The test of that refusal sets its own `sys.prefix` after this."""
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)


@pytest.fixture
def folders(tmp_path):
    return {"root": tmp_path / "root", "shortcuts": tmp_path / "Start" / "Shadow Cursor"}


@pytest.fixture
def builds(monkeypatch):
    """Replace build_launcher with a stub that lays out an empty launcher; records its calls."""
    calls = []

    def stub(root=None):
        calls.append(root)
        bin_dir = os.path.join(root, "launcher", "bin")
        os.makedirs(bin_dir, exist_ok=True)
        exe = os.path.join(bin_dir, "ShadowCursor.exe")
        open(exe, "wb").close()
        open(os.path.join(root, "launcher", "ShadowCursor.ico"), "wb").close()
        return exe

    monkeypatch.setattr(launcher, "build_launcher", stub)
    return calls


def run(folders, *extra):
    out = io.StringIO()
    code = installer.main(["--root", str(folders["root"]), "--shortcut-dir", str(folders["shortcuts"]), *extra], out=out)
    return code, out.getvalue()


def make_repo(path):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True, timeout=60)
    return path


# ---- write_shortcut / read_shortcut -----------------------------------------------------------

def test_a_shortcut_reads_back_what_was_written(tmp_path):
    exe = str(tmp_path / "bin dir" / "ShadowCursor.exe")
    icon = str(tmp_path / "ShadowCursor.ico")
    work = str(tmp_path / "work dir")
    arguments = [str(tmp_path / "some repo" / "src" / "main.py"), "--target-repo", str(tmp_path / "Work repo"),
                 "--set", "SHADOW_CURSOR_X=a b"]
    link = tmp_path / "out" / "Shadow Cursor (x).lnk"

    write_shortcut(str(link), exe, arguments, work, icon)

    info = read_shortcut(str(link))
    assert info["target"] == exe
    assert info["arguments"] == subprocess.list2cmdline(arguments)
    assert f'"{arguments[0]}"' in info["arguments"] and f'"{arguments[2]}"' in info["arguments"]  # spaces are quoted
    assert info["working_dir"] == work
    assert info["icon"] == icon
    assert info["app_id"] == "ShadowCursor.App"


def test_shortcut_functions_work_repeatedly_on_one_thread(tmp_path):
    """Each call initialises and releases COM itself, so call order doesn't matter."""
    for index in range(3):
        link = str(tmp_path / f"{index}.lnk")
        write_shortcut(link, "C:/x/ShadowCursor.exe", [MAIN_PY], str(tmp_path), "C:/x/i.ico")
        assert read_shortcut(link)["app_id"] == "ShadowCursor.App"


def test_default_folders_are_resolved_from_the_environment_at_call_time(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    assert launcher.default_shortcut_dir() == os.path.join(
        str(tmp_path / "roaming"), "Microsoft", "Windows", "Start Menu", "Programs", "Shadow Cursor")
    assert launcher.shortcut_file_name() == "Shadow Cursor.lnk"
    assert launcher.shortcut_file_name("Work") == "Shadow Cursor (Work).lnk"


# ---- the CLI ----------------------------------------------------------------------------------

def test_default_run_builds_and_writes_the_plain_shortcut(folders, builds):
    code, out = run(folders)

    assert code == 0
    assert builds == [str(folders["root"])]
    link = folders["shortcuts"] / "Shadow Cursor.lnk"
    info = read_shortcut(str(link))
    assert info["target"] == str(folders["root"] / "launcher" / "bin" / "ShadowCursor.exe")
    assert info["arguments"] == subprocess.list2cmdline([MAIN_PY])
    assert info["working_dir"] == repo_root()
    assert info["icon"] == str(folders["root"] / "launcher" / "ShadowCursor.ico")
    assert info["app_id"] == "ShadowCursor.App"
    assert [p.name for p in folders["shortcuts"].iterdir()] == ["Shadow Cursor.lnk"]
    # every file and shortcut it wrote is printed
    assert "ShadowCursor.exe" in out and "ShadowCursor.ico" in out and str(link) in out


def test_a_named_shortcut_carries_the_target_repo_and_settings(folders, builds, tmp_path):
    repo = make_repo(tmp_path / "Work repo")

    code, out = run(folders, "--name", "Work", "--target-repo", str(repo),
                    "--set", "SHADOW_CURSOR_ORCHESTRATOR_ENGINE=agy", "--set", "SHADOW_CURSOR_X=1")

    assert code == 0
    assert sorted(p.name for p in folders["shortcuts"].iterdir()) == ["Shadow Cursor (Work).lnk", "Shadow Cursor.lnk"]
    named = read_shortcut(str(folders["shortcuts"] / "Shadow Cursor (Work).lnk"))
    assert named["arguments"] == subprocess.list2cmdline(
        [MAIN_PY, "--target-repo", str(repo), "--set", "SHADOW_CURSOR_ORCHESTRATOR_ENGINE=agy", "--set", "SHADOW_CURSOR_X=1"])
    assert f'"{repo}"' in named["arguments"]                    # the path has a space, so it is quoted
    assert named["working_dir"] == repo_root() and named["app_id"] == "ShadowCursor.App"
    plain = read_shortcut(str(folders["shortcuts"] / "Shadow Cursor.lnk"))
    assert plain["arguments"] == subprocess.list2cmdline([MAIN_PY])    # the plain one carries no flags
    assert "Shadow Cursor (Work).lnk" in out


def test_a_set_only_shortcut_is_allowed(folders, builds):
    code, _ = run(folders, "--name", "Agy", "--set", "SHADOW_CURSOR_ORCHESTRATOR_ENGINE=agy")
    assert code == 0
    assert "SHADOW_CURSOR_ORCHESTRATOR_ENGINE=agy" in read_shortcut(
        str(folders["shortcuts"] / "Shadow Cursor (Agy).lnk"))["arguments"]


def test_a_target_that_is_not_a_git_repository_is_accepted_with_a_warning(folders, builds, tmp_path, capsys):
    plain_folder = tmp_path / "not a repo"
    plain_folder.mkdir()

    code, _ = run(folders, "--name", "X", "--target-repo", str(plain_folder))

    assert code == 0
    err = capsys.readouterr().err
    assert f"warning: {plain_folder} is not a git repository" in err
    assert "orchestration runs there will be refused" in err
    assert builds                                                # built after the warning, not refused
    named = read_shortcut(str(folders["shortcuts"] / "Shadow Cursor (X).lnk"))
    assert named["arguments"] == subprocess.list2cmdline([MAIN_PY, "--target-repo", str(plain_folder)])


def test_a_git_repository_target_gives_no_warning(folders, builds, tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    code, _ = run(folders, "--name", "X", "--target-repo", str(repo))
    assert code == 0 and "warning" not in capsys.readouterr().err


def test_set_of_the_target_is_stored_absolute_from_another_working_folder(folders, builds, tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path / "Work")
    monkeypatch.chdir(tmp_path)

    code, _ = run(folders, "--name", "X", "--set", "SHADOW_CURSOR_X=1", "--set", "SHADOW_CURSOR_TARGET_REPO=Work")

    assert code == 0 and "warning" not in capsys.readouterr().err
    named = read_shortcut(str(folders["shortcuts"] / "Shadow Cursor (X).lnk"))
    assert named["arguments"] == subprocess.list2cmdline(
        [MAIN_PY, "--set", "SHADOW_CURSOR_X=1", "--set", f"SHADOW_CURSOR_TARGET_REPO={repo}"])


def test_set_of_a_missing_target_folder_is_refused(folders, builds, tmp_path, capsys):
    code, _ = run(folders, "--name", "X", "--set", f"SHADOW_CURSOR_TARGET_REPO={tmp_path / 'nope'}")
    assert code == 2 and "existing folder" in capsys.readouterr().err
    assert builds == [] and not folders["shortcuts"].exists()


def test_set_of_a_non_repository_target_warns(folders, builds, tmp_path, monkeypatch, capsys):
    (tmp_path / "plain").mkdir()
    monkeypatch.chdir(tmp_path)

    code, _ = run(folders, "--name", "X", "--set", "SHADOW_CURSOR_TARGET_REPO=plain")

    assert code == 0
    assert f"warning: {tmp_path / 'plain'} is not a git repository" in capsys.readouterr().err


def test_set_of_an_empty_target_is_kept_without_a_warning(folders, builds, capsys):
    code, _ = run(folders, "--name", "X", "--set", "SHADOW_CURSOR_TARGET_REPO=")
    assert code == 0 and capsys.readouterr().err == ""
    assert "SHADOW_CURSOR_TARGET_REPO=" in read_shortcut(str(folders["shortcuts"] / "Shadow Cursor (X).lnk"))["arguments"]


def test_git_that_cannot_be_run_warns_and_carries_on(folders, builds, tmp_path, monkeypatch, capsys):
    plain_folder = tmp_path / "plain"
    plain_folder.mkdir()
    real_run = subprocess.run

    def fake_run(command, *args, **kwargs):
        if command and command[0] == "git":
            raise OSError("git not found")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(installer.subprocess, "run", fake_run)

    code, _ = run(folders, "--name", "X", "--target-repo", str(plain_folder))

    assert code == 0 and builds
    err = capsys.readouterr().err
    assert f"warning: couldn't check {plain_folder} with git (git not found)" in err
    assert "orchestration runs there may be refused" in err


def test_a_missing_target_folder_is_refused(folders, builds, tmp_path, capsys):
    code, _ = run(folders, "--name", "X", "--target-repo", str(tmp_path / "nope"))
    assert code == 2 and "existing folder" in capsys.readouterr().err
    assert builds == []


@pytest.mark.parametrize("setting", ["PATH=x", "shadow_cursor_x=1", "SHADOW_CURSOR_SKIP_DOTENV=1", "SHADOW_CURSOR_X"])
def test_a_bad_set_is_refused(folders, builds, setting, capsys):
    code, _ = run(folders, "--name", "X", "--set", setting)
    assert code == 2 and "--set" in capsys.readouterr().err
    assert builds == [] and not folders["shortcuts"].exists()


def test_target_repo_with_set_of_the_same_name_is_refused(folders, builds, tmp_path, capsys):
    repo = make_repo(tmp_path / "r")
    code, _ = run(folders, "--name", "X", "--target-repo", str(repo), "--set", f"SHADOW_CURSOR_TARGET_REPO={repo}")
    assert code == 2 and builds == []


def test_flags_without_a_name_are_refused(folders, builds, tmp_path, capsys):
    code, _ = run(folders, "--set", "SHADOW_CURSOR_X=1")
    assert code == 2 and "--name" in capsys.readouterr().err
    assert builds == []


@pytest.mark.parametrize("name", ["default", "Default", "a/b", "a\\b", "x:y", "", "  ", "bad?"])
def test_unusable_names_are_refused(folders, builds, name, capsys):
    code, _ = run(folders, "--name", name)
    assert code == 2
    assert builds == [] and not folders["shortcuts"].exists()


def test_list_prints_the_shortcuts_with_their_arguments(folders, builds, tmp_path):
    repo = make_repo(tmp_path / "repo")
    run(folders, "--name", "Work", "--target-repo", str(repo))

    code, out = run(folders, "--list")

    assert code == 0
    lines = out.strip().splitlines()
    assert lines[0].startswith("Shadow Cursor (Work).lnk: ") and "--target-repo" in lines[0]
    assert lines[1] == f"Shadow Cursor.lnk: {subprocess.list2cmdline([MAIN_PY])}"


def test_list_with_no_shortcut_folder_says_so(folders, builds):
    code, out = run(folders, "--list")
    assert code == 0 and "no shortcuts" in out


def test_remove_deletes_one_named_shortcut_and_default_removes_the_plain_one(folders, builds, tmp_path):
    run(folders, "--name", "Work", "--target-repo", str(make_repo(tmp_path / "repo")))
    run(folders, "--name", "Other")

    assert run(folders, "--remove", "Work")[0] == 0
    assert sorted(p.name for p in folders["shortcuts"].iterdir()) == ["Shadow Cursor (Other).lnk", "Shadow Cursor.lnk"]
    assert run(folders, "--remove", "default")[0] == 0
    assert [p.name for p in folders["shortcuts"].iterdir()] == ["Shadow Cursor (Other).lnk"]


def test_remove_of_a_missing_shortcut_fails(folders, builds, capsys):
    run(folders)
    assert run(folders, "--remove", "Nope")[0] == 1
    assert "no shortcut" in capsys.readouterr().err
    assert (folders["shortcuts"] / "Shadow Cursor.lnk").exists()


def test_uninstall_removes_only_the_launcher_and_shortcut_folders(folders, builds, tmp_path):
    run(folders, "--name", "X")
    (folders["root"] / "keep.txt").write_text("user data")
    (folders["root"] / "logs").mkdir()
    (folders["root"] / "logs" / "shadow-cursor.log").write_text("log")
    (folders["shortcuts"].parent / "Other App.lnk").write_text("not ours")

    code, out = run(folders, "--uninstall")

    assert code == 0
    assert not (folders["root"] / "launcher").exists() and not folders["shortcuts"].exists()
    assert (folders["root"] / "keep.txt").read_text() == "user data"
    assert (folders["root"] / "logs" / "shadow-cursor.log").exists()
    assert (folders["shortcuts"].parent / "Other App.lnk").exists()
    assert sorted(p.name for p in folders["root"].iterdir()) == ["keep.txt", "logs"]


def test_uninstall_refuses_a_folder_that_is_not_named_shadow_cursor(builds, tmp_path, capsys):
    shortcuts = tmp_path / "Programs"
    shortcuts.mkdir()
    (shortcuts / "precious.lnk").write_text("x")
    (tmp_path / "root" / "launcher").mkdir(parents=True)

    out = io.StringIO()
    code = installer.main(["--root", str(tmp_path / "root"), "--shortcut-dir", str(shortcuts), "--uninstall"], out=out)

    assert code == 2 and "refusing" in capsys.readouterr().err
    assert (shortcuts / "precious.lnk").exists() and (tmp_path / "root" / "launcher").exists()


def test_uninstall_with_nothing_installed_is_fine(folders, builds):
    code, out = run(folders, "--uninstall")
    assert code == 0 and "not there" in out


def test_modes_cannot_be_combined(folders, builds, capsys):
    assert run(folders, "--list", "--uninstall")[0] == 2
    assert run(folders, "--list", "--name", "X")[0] == 2
    assert builds == []


def test_the_installer_refuses_to_run_under_the_launcher(folders, builds, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "helper_python", lambda: "C:/base/python.exe")
    monkeypatch.setattr(sys, "executable", "C:/x/launcher/bin/ShadowCursor.exe")

    code, _ = run(folders)

    assert code == 2 and "not with the Shadow Cursor launcher" in capsys.readouterr().err
    assert builds == [] and not folders["shortcuts"].exists()


def test_a_build_failure_is_reported_and_writes_no_shortcut(folders, monkeypatch, capsys):
    def failing(root=None):
        raise PermissionError("access denied")

    monkeypatch.setattr(launcher, "build_launcher", failing)

    code, _ = run(folders)

    assert code == 1
    assert "quit it from its tray icon" in capsys.readouterr().err
    assert not folders["shortcuts"].exists()


def test_the_installer_refuses_to_run_from_a_venv(folders, builds, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))

    code, _ = run(folders)

    assert code == 2
    assert "virtual environment" in capsys.readouterr().err
    assert builds == [] and not folders["shortcuts"].exists()


def test_the_installer_refuses_while_an_instance_is_running(folders, builds, monkeypatch, capsys):
    from src import single_instance as si

    name = os.environ["SHADOW_CURSOR_INSTANCE_MUTEX"]
    assert si.claim_single_instance(name) == "claimed"
    try:
        code, _ = run(folders)
    finally:
        si.release_single_instance(name)

    assert code == 1
    assert "running" in capsys.readouterr().err.lower()
    assert builds == [] and not folders["shortcuts"].exists()


@pytest.mark.parametrize("exc_factory", [
    lambda: RuntimeError("bad language"),
    lambda: ValueError("not a PE"),
    lambda: __import__("pywintypes").error(5, "BeginUpdateResource", "Access is denied."),
])
def test_resource_edit_failures_report_cleanly(folders, monkeypatch, capsys, exc_factory):
    def failing(root=None):
        raise exc_factory()

    monkeypatch.setattr(launcher, "build_launcher", failing)

    code, _ = run(folders)

    assert code == 1
    assert "couldn't build the launcher" in capsys.readouterr().err
    assert not folders["shortcuts"].exists()


def test_a_target_inside_a_parent_repository_warns(folders, builds, tmp_path, capsys):
    parent = make_repo(tmp_path / "Projects")
    child = parent / "plain"
    child.mkdir()

    code, _ = run(folders, "--name", "X", "--target-repo", str(child))

    assert code == 0
    err = capsys.readouterr().err
    assert f"warning: {child} is inside the repository" in err
    assert "not one of its own: orchestration runs there will be refused" in err


def test_a_target_repo_via_short_path_or_junction_does_not_warn(folders, builds, tmp_path, capsys):
    import ctypes

    repo = make_repo(tmp_path / "Long Directory Name Repo")
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(repo), buf, 1024)
    alias = buf.value if n else str(repo)
    if os.path.normcase(alias) == os.path.normcase(str(repo)):
        junction = tmp_path / "repo_junction"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(repo)], check=True, capture_output=True)
        alias = str(junction)

    code, _ = run(folders, "--name", "X", "--target-repo", alias)

    assert code == 0
    assert capsys.readouterr().err == ""


def test_relative_target_repo_is_rewritten_to_absolute_in_shortcut_and_warning(
    folders, builds, tmp_path, monkeypatch, capsys
):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(tmp_path)

    code, _ = run(folders, "--name", "X", "--target-repo", "plain", "--set", "SHADOW_CURSOR_X=1")

    assert code == 0
    err = capsys.readouterr().err
    assert f"warning: {plain} is not a git repository" in err
    named = read_shortcut(str(folders["shortcuts"] / "Shadow Cursor (X).lnk"))
    assert named["arguments"] == subprocess.list2cmdline(
        [MAIN_PY, "--target-repo", str(plain), "--set", "SHADOW_CURSOR_X=1"]
    )


def test_warning_is_printed_before_a_failed_build(folders, monkeypatch, tmp_path, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()

    def failing(root=None):
        raise PermissionError("access denied")

    monkeypatch.setattr(launcher, "build_launcher", failing)

    code, _ = run(folders, "--name", "X", "--target-repo", str(plain))

    assert code == 1
    err = capsys.readouterr().err
    assert f"warning: {plain} is not a git repository" in err
    assert "couldn't build the launcher" in err


def test_the_tool_runs_as_a_script_and_prints_its_help():
    """`python tools/install_launcher.py --help` starts from outside the repo and documents every flag."""
    result = subprocess.run([sys.executable, TOOL, "--help"], capture_output=True, text=True, timeout=60, cwd=os.path.dirname(TOOL))
    assert result.returncode == 0, result.stderr
    for flag in ("--name", "--target-repo", "--set", "--list", "--remove", "--uninstall", "--root", "--shortcut-dir"):
        assert flag in result.stdout
