"""
#038 O5b step G3 (internal notes decisions 8-10): `run_command`, AGY's shell;
approvals by construction; `plan_add` recording its request id in `open_tasks`' transaction.

- run_command is offered to an AGY worker only (tools_for, the bridge, the orchestrator);
- an allowed command runs in a real temp repository (`git status`, `git commit -m "a & b"`),
  with exactly the checked tokens and no shell;
- cwd confinement; refusals with the policy's reason (forbidden, approval, unlisted, chained,
  expanding, a path outside, a CLOSING worker), each also a work-log event;
- the timeout kills the process; a planted `git.exe`/`git.bat` never runs; no `SC_*` variable
  reaches the child; the output tail cap;
- approvals: an APPROVED ledger approval changes neither run_command nor check_command, and the
  hook never imports the ledger;
- the hook command from a generated worker settings.json, run through a shell;
- plan_add's replay after a crash window adds no second batch.

The scheduler with FakePortFactory/FakeWorktreeOps and FastAPI's TestClient (the O5a fakes); real
git only where a real command must run; two real hook spawns (the phase's sixth and seventh).
Run: python -m pytest tests/test_orchestration_run_command.py
"""

import contextlib
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG, ORCHESTRATION_CONFIG
from src.engine_profiles import claude_worker_settings_path, prepare_claude_worker_profile
from src.orchestration import command_hook, ledger, mcp_tools, planner, policy, tool_specs
from src.orchestration.mcp_tools import CommandOutcome, ToolService
from src.orchestration.models import ApprovalStatus, WorkerState
from scheduler_test_helpers import step4_enter
from test_orchestration_tools_transport import _call, _make, _run, _task

pytestmark = pytest.mark.medium

WINDOWS = os.name == "nt"
HOOK_PATH = os.path.abspath(command_hook.__file__)
GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git isn't installed")


# ---------------------------------------------------------------------------
# The environment
# ---------------------------------------------------------------------------


class Recorder:
    """A command runner that runs nothing: records each call and answers `outcome`."""

    def __init__(self, outcome=None):
        self.calls = []
        self.outcome = outcome or CommandOutcome(0, "ran", "", False)

    def __call__(self, argv, *, cwd, env, timeout, keep_chars=None):
        self.calls.append({"argv": list(argv), "cwd": cwd, "env": dict(env), "timeout": timeout,
                           "keep_chars": keep_chars})
        return self.outcome


@pytest.fixture
def make_env(tmp_path, request):
    def _factory(**config):
        e = _make(tmp_path, **config)

        def _done():
            e.tools.shutdown()
            e.sched.shutdown()
            e.sched.drain(5)

        request.addfinalizer(_done)
        return e

    return _factory


@pytest.fixture
def env(make_env):
    return make_env()


def _worker(env, run, *, engine="agy", title="a"):
    """A WORKING worker on `engine`: (worker id, its token, its worktree path)."""
    task = _task(env, run, title)
    result = env.sched.spawn(run.run_id, [task.id], engine=engine)
    assert "worker_id" in result, result
    assert env.sched.drain(5)
    wid = result["worker_id"]
    port = env.ports.port(wid)
    port.started()
    record = ledger.get_worker(run.run_id, wid, runs_root=env.root)
    assert record.state == WorkerState.WORKING and record.engine == engine
    return wid, port.spec.agent_token, record.worktree_path


def _result(response):
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _run_command(env, token, command, **args):
    return _result(_call(env, token, "run_command", {"command": command, **args}))


def _denials(env, run, wid):
    return [e.text for e in ledger.list_events(run.run_id, runs_root=env.root)
            if e.category == "tool" and e.text.startswith(f"{wid} was denied run_command")]


def _git(cwd, *args):
    subprocess.run([GIT, *args], cwd=str(cwd), check=True, capture_output=True, stdin=subprocess.DEVNULL)


_REPO_TEMPLATE: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def _run_command_repo_template(tmp_path_factory):
    global _REPO_TEMPLATE
    if GIT is None:
        return None
    root = tmp_path_factory.mktemp("run-command-template") / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    (root / "README").write_text("r\n", encoding="utf-8")
    _git(root, "add", "README")
    _git(root, "commit", "-q", "-m", "init")
    _REPO_TEMPLATE = root
    return root


def _init_repo(path):
    """A real repository in the worker's (fake-provisioned) worktree, with one commit."""
    if _REPO_TEMPLATE is not None:
        shutil.copytree(_REPO_TEMPLATE, path, dirs_exist_ok=True)
        return
    _git(path, "init", "-q")
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        _git(path, "config", key, value)
    (Path(path) / "README").write_text("r\n", encoding="utf-8")
    _git(path, "add", "README")
    _git(path, "commit", "-q", "-m", "init")


# ---------------------------------------------------------------------------
# Offered to an AGY worker only (decision 8)
# ---------------------------------------------------------------------------


def test_run_command_is_offered_to_an_agy_worker_only(env):
    run = _run(env)
    _, agy, _ = _worker(env, run, engine="agy", title="a")
    _, claude, _ = _worker(env, run, engine="claude", title="b")
    orch = env.sched.issue_orchestrator_token(run.run_id)

    assert "run_command" in [s.name for s in env.tools.tools_for(agy)]
    listed = env.client.get("/orch/tools", headers={"Authorization": f"Bearer {agy}"}).json()["tools"]
    assert [t["name"] for t in listed] == list(tool_specs.worker_tools("agy"))

    assert "run_command" not in [s.name for s in env.tools.tools_for(claude)]
    listed = env.client.get("/orch/tools", headers={"Authorization": f"Bearer {claude}"}).json()["tools"]
    assert [t["name"] for t in listed] == list(tool_specs.worker_tools("claude"))
    response = _call(env, claude, "run_command", {"command": "git status"})
    assert response.status_code == 403
    assert "agy" in response.json()["error"] and response.json()["engine"] == "claude"

    # #038 O6 decision 7: this (claude) run's orchestrator doesn't get it either; the 403 is now
    # the engine's (was: 403 naming the worker role).
    assert "run_command" not in [s.name for s in env.tools.tools_for(orch)]
    response = _call(env, orch, "run_command", {"command": "git status"})
    assert response.status_code == 403
    assert "agy" in response.json()["error"] and response.json()["engine"] == "claude"


def test_run_command_arguments_are_checked(env):
    run = _run(env)
    _, token, _ = _worker(env, run)
    assert _call(env, token, "run_command", {}).status_code == 422
    assert _call(env, token, "run_command", {"command": "x" * 4001}).json()["field"] == "command"
    assert _call(env, token, "run_command", {"command": "ls", "timeout_sec": 0}).json()["field"] == "timeout_sec"
    assert _call(env, token, "run_command", {"command": "ls", "timeout_sec": 121}).json()["field"] == "timeout_sec"
    assert _call(env, token, "run_command", {"command": "ls", "shell": True}).json()["field"] == "shell"


def test_the_spec(env):
    spec = tool_specs.get_spec("run_command")
    assert spec.roles == ("orchestrator", "worker") and spec.engines == ("agy",)  # #038 O6: both roles
    assert spec.mutating and spec.timeout_sec == 145
    assert env.tools.wait_sec(spec) == 150
    assert "globs aren't expanded" in spec.description
    assert env.tools.config.run_command_timeout_sec == 120
    assert env.tools.config.run_command_output_chars == 20_000


# ---------------------------------------------------------------------------
# A real command in a real repository
# ---------------------------------------------------------------------------


@needs_git
def test_allowed_commands_run_in_a_real_repo_with_the_checked_tokens(env):
    run = _run(env)
    wid, token, worktree = _worker(env, run)
    _init_repo(worktree)

    status = _run_command(env, token, "git status --porcelain")
    assert status["exit_code"] == 0 and status["timed_out"] is False
    assert status["stdout"] == "" and "refused" not in status

    (Path(worktree) / "a.txt").write_text("a\n", encoding="utf-8")
    assert "?? a.txt" in _run_command(env, token, "git status --porcelain")["stdout"]
    assert _run_command(env, token, "git add a.txt")["exit_code"] == 0
    # The quoted & is literal: one segment, run without a shell, so git gets "a & b" whole.
    commit = _run_command(env, token, 'git commit -m "a & b"')
    assert commit["exit_code"] == 0, commit
    subject = _run_command(env, token, "git log -1 --format=%s")
    assert subject["stdout"].strip() == "a & b"
    assert _denials(env, run, wid) == []


@needs_git
def test_cwd_is_relative_to_the_worktree_and_confined(env):
    run = _run(env)
    wid, token, worktree = _worker(env, run)
    _init_repo(worktree)
    (Path(worktree) / "sub").mkdir()

    inside = _run_command(env, token, "git rev-parse --show-prefix", cwd="sub")
    assert inside["exit_code"] == 0 and inside["stdout"].strip() == "sub/"

    for cwd in ("..", "sub/../..", "../other"):
        refused = _run_command(env, token, "git status", cwd=cwd)
        assert "outside your worktree" in refused["refused"], cwd
    for cwd in (str(worktree), "/c/Windows", "C:/Windows", "\\x"):
        assert "relative to your worktree" in _run_command(env, token, "git status", cwd=cwd)["refused"]
    assert "isn't a folder" in _run_command(env, token, "git status", cwd="missing")["refused"]
    assert len(_denials(env, run, wid)) == 3


# ---------------------------------------------------------------------------
# Refusals (decision 8)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, cause",
    [
        ("git push", "forbidden"),
        ("git checkout -b feature", "there is no approval path yet"),
        ("curl https://example.com", "not on the allowlist"),
        ("git status && git push", "forbidden"),
        ("git status && git log", "chained"),
        ("git status | cat", "chained"),
        ("git log > out.txt", "chained"),
        ("echo $HOME", "expansion"),
        ("cat $(echo a.txt)", "expansion"),
        ("cat ~/.ssh/id_rsa", "expansion"),
        ("cat ../outside.txt", "outside your folder"),
        ("git commit --no-verify -m x", "skips the repository's git hooks"),
    ],
)
def test_refused_with_the_policys_reason_and_recorded(env, command, cause):
    run = _run(env)
    wid, token, worktree = _worker(env, run)
    runner = env.tools.command_runner = Recorder()
    result = _run_command(env, token, command)
    assert cause in result["refused"]
    assert result["refused"] == policy.check_command(command, roots=[worktree], cwd=worktree).reason
    assert result["refused"].endswith(policy.REASON_TAIL)
    assert runner.calls == []
    [event] = _denials(env, run, wid)
    assert event == f"{wid} was denied run_command: {result['refused'][:120]}"


def test_a_refusal_is_not_recorded_under_its_request_id(env):
    run = _run(env)
    _, token, _ = _worker(env, run)
    env.tools.command_runner = Recorder()
    first = _result(_call(env, token, "run_command", {"command": "curl x"}, request_id="r1"))
    assert "refused" in first
    assert ledger.lookup_request(run.run_id, "w-run-0001-1:r1", runs_root=env.root) is None


def test_a_closing_worker_is_refused(env):
    run = _run(env)
    wid, token, _ = _worker(env, run)
    runner = env.tools.command_runner = Recorder()
    assert step4_enter(run.run_id, wid, env.root) is None
    assert ledger.get_worker(run.run_id, wid, runs_root=env.root).state == WorkerState.CLOSING
    assert "your work is being closed" in _run_command(env, token, "git status")["refused"]
    assert runner.calls == []


def test_the_roots_come_from_the_ledger_never_the_arguments(env):
    run = _run(env)
    _, token, worktree = _worker(env, run)
    runner = env.tools.command_runner = Recorder()
    outside = Path(env.root) / "elsewhere"
    outside.mkdir()
    (outside / "x.txt").write_text("x", encoding="utf-8")
    assert _call(env, token, "run_command", {"command": "cat x.txt", "roots": [str(outside)]}).status_code == 422
    assert "outside your folder" in _run_command(env, token, f"cat {outside / 'x.txt'}")["refused"]
    assert runner.calls == []


# ---------------------------------------------------------------------------
# Execution: the runner, the timeout, the program, the environment, the output
# ---------------------------------------------------------------------------


@needs_git
def test_the_runner_gets_the_verdicts_tokens_an_absolute_program_and_the_worktree(env):
    run = _run(env)
    _, token, worktree = _worker(env, run)
    runner = env.tools.command_runner = Recorder(CommandOutcome(0, "out", "err", False))
    result = _run_command(env, token, 'git commit -m "a & b; c"')
    assert {k: result[k] for k in ("exit_code", "stdout", "stderr", "timed_out")} == {
        "exit_code": 0, "stdout": "out", "stderr": "err", "timed_out": False}
    [call] = runner.calls
    assert os.path.isabs(call["argv"][0])
    assert Path(call["argv"][0]).stem.lower() == "git"
    assert call["argv"][1:] == ["commit", "-m", "a & b; c"]
    assert call["cwd"] == os.path.normpath(os.path.abspath(worktree))
    assert call["timeout"] == 120
    # N1: the runner keeps each stream's tail only, a margin beyond what the reply keeps.
    assert call["keep_chars"] == env.tools.config.run_command_output_chars + mcp_tools.RUN_OUTPUT_MARGIN_CHARS


@needs_git
def test_the_timeout_is_capped_by_the_config_and_reported(make_env):
    env = make_env(run_command_timeout_sec=3)
    run = _run(env)
    _, token, _ = _worker(env, run)
    runner = env.tools.command_runner = Recorder(CommandOutcome(None, "partial", "", True))
    result = _run_command(env, token, "git status", timeout_sec=100)
    assert result["timed_out"] is True and result["exit_code"] is None and result["stdout"] == "partial"
    assert _run_command(env, token, "git status", timeout_sec=2)["timed_out"] is True
    assert [c["timeout"] for c in runner.calls] == [3, 2]


def test_run_argv_kills_the_process_on_timeout(tmp_path):
    start = time.monotonic()
    outcome = mcp_tools.run_argv(
        [sys.executable, "-c", "import sys, time; print('started', flush=True); time.sleep(30)"],
        cwd=str(tmp_path), env=mcp_tools.command_env(), timeout=0.5,
    )
    assert outcome.timed_out is True and outcome.exit_code is None
    assert time.monotonic() - start < 5  # killed, not waited out
    done = mcp_tools.run_argv([sys.executable, "-c", "import sys; print('x'); sys.exit(3)"],
                              cwd=str(tmp_path), env=mcp_tools.command_env(), timeout=10)
    assert (done.exit_code, done.stdout.strip(), done.timed_out) == (3, "x", False)
    assert (done.stdout_cut, done.stderr_cut) == (0, 0)


_FLOOD = r"""
import sys
out, err = sys.stdout.buffer, sys.stderr.buffer
for _ in range(64):
    out.write(("é" * 16384 + "\n").encode("utf-8"))  # 32 KiB of two-byte characters
    err.write(b"e" * 32768)
out.write(b"END-OUT")
err.write(b"END-ERR")
"""


def test_run_argv_keeps_only_a_bounded_tail_of_several_megabytes(tmp_path, monkeypatch):
    """N1: 4 MB through the pipes; each stream keeps its last `keep_chars` characters and the count
    of those dropped, and never holds much more while reading."""
    peak = {"n": 0}
    add = mcp_tools._TailReader._add

    def measured(self, text):
        add(self, text)
        peak["n"] = max(peak["n"], len(self._text))

    monkeypatch.setattr(mcp_tools._TailReader, "_add", measured)
    keep = 1_000
    outcome = mcp_tools.run_argv([sys.executable, "-c", _FLOOD], cwd=str(tmp_path), env=mcp_tools.command_env(),
                                 timeout=60, keep_chars=keep)
    assert (outcome.exit_code, outcome.timed_out) == (0, False)
    out_total = 64 * 16385 + len("END-OUT")
    err_total = 64 * 32768 + len("END-ERR")
    assert len(outcome.stdout) == keep and outcome.stdout_cut == out_total - keep
    assert len(outcome.stderr) == keep and outcome.stderr_cut == err_total - keep
    assert outcome.stdout.endswith("é\nEND-OUT") and "�" not in outcome.stdout
    assert outcome.stderr.endswith("e" * 100 + "END-ERR")
    assert peak["n"] <= 2 * keep + mcp_tools._READ_CHUNK
    # cap_output's cut notes count what the reader dropped too.
    out, err = mcp_tools.cap_output(outcome.stdout, outcome.stderr, 100,
                                    stdout_cut=outcome.stdout_cut, stderr_cut=outcome.stderr_cut)
    assert out == f"[... {out_total - 50:,} earlier characters cut ...]\n" + outcome.stdout[-50:]
    assert err == f"[... {err_total - 50:,} earlier characters cut ...]\n" + outcome.stderr[-50:]


@needs_git
def test_a_git_planted_in_the_worktree_never_runs(env, monkeypatch):
    run = _run(env)
    _, token, worktree = _worker(env, run)
    _init_repo(worktree)
    for name in ("git.exe", "git.bat", "git.cmd", "git"):
        (Path(worktree) / name).write_text("@echo PLANTED\necho PLANTED\n", encoding="utf-8")
    # The worktree first on PATH, `.` too, and the worktree as the app's own cwd.
    monkeypatch.setenv("PATH", os.pathsep.join([str(worktree), ".", os.environ.get("PATH", "")]))
    monkeypatch.chdir(worktree)

    exe, why = mcp_tools.resolve_executable("git", [worktree])
    assert exe is not None, why
    assert not policy.path_inside(exe, [worktree])
    result = _run_command(env, token, "git rev-parse --is-inside-work-tree")
    assert result["exit_code"] == 0 and result["stdout"].strip() == "true"
    assert "PLANTED" not in result["stdout"] + result["stderr"]
    assert "not on the allowlist" in _run_command(env, token, "git.bat status")["refused"]


def test_resolve_executable_skips_roots_dot_and_relative_entries(tmp_path):
    root = tmp_path / "wt"
    (root / "bin").mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    name = "tool.exe" if WINDOWS else "tool"
    for folder in (root, root / "bin", tools):
        (folder / name).write_bytes(b"x")
        os.chmod(folder / name, 0o755)
    path = os.pathsep.join([str(root), str(root / "bin"), ".", "relative", str(tools)])
    exe, _ = mcp_tools.resolve_executable("tool", [str(root)], path=path)
    assert exe == str(tools / name)
    assert mcp_tools.resolve_executable("tool", [str(root)], path=str(root))[0] is None
    assert "isn't available" in mcp_tools.resolve_executable("nope", [str(root)], path=path)[1]
    assert mcp_tools.resolve_executable("bin/tool", [str(root)], path=path)[0] is None


@pytest.mark.skipif(not WINDOWS, reason="batch files and PATHEXT are Windows")
def test_only_a_real_exe_runs_on_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    batches, exes = tmp_path / "batches", tmp_path / "exes"
    batches.mkdir()
    exes.mkdir()
    for ext in (".bat", ".cmd", ".ps1"):
        (batches / f"tool{ext}").write_text("@echo x\n", encoding="utf-8")
    (exes / "tool.exe").write_bytes(b"x")
    roots = [str(tmp_path / "wt")]
    exe, why = mcp_tools.resolve_executable("tool", roots, path=os.pathsep.join([str(batches), str(exes)]))
    assert exe is None and "tool.bat" in why and "only real executables (.exe)" in why
    exe, why = mcp_tools.resolve_executable("tool", roots, path=str(exes))
    assert exe == str(exes / "tool.exe")
    (batches / "tool.bat").unlink()
    (batches / "tool.cmd").unlink()
    exe, why = mcp_tools.resolve_executable("tool", roots, path=str(batches))
    assert exe is None and "tool.ps1" in why


def test_a_missing_program_is_refused_and_recorded(env, monkeypatch):
    run = _run(env)
    wid, token, _ = _worker(env, run)
    runner = env.tools.command_runner = Recorder()
    monkeypatch.setenv("PATH", str(Path(env.root) / "empty-bin"))
    result = _run_command(env, token, "git status")
    assert result["refused"] == "`git` isn't available on this machine."
    assert runner.calls == []
    assert _denials(env, run, wid) == [f"{wid} was denied run_command: `git` isn't available on this machine."]


@needs_git
def test_no_sc_variable_reaches_the_child(env, monkeypatch):
    run = _run(env)
    _, token, _ = _worker(env, run)
    monkeypatch.setenv("SC_AGENT_TOKEN", "tok-secret-7")
    monkeypatch.setenv("sc_lower", "1")
    monkeypatch.setenv("KEEP_ME", "1")
    runner = env.tools.command_runner = Recorder()
    _run_command(env, token, "git status")
    child_env = runner.calls[0]["env"]
    assert not [k for k in child_env if k.upper().startswith("SC_")]
    assert child_env["GIT_TERMINAL_PROMPT"] == "0" and child_env["KEEP_ME"] == "1"
    assert child_env["GIT_OPTIONAL_LOCKS"] == "0"  # #038 O6: git status never takes index.lock
    assert "tok-secret-7" not in json.dumps(child_env)


@needs_git
def test_the_output_keeps_its_tail_within_a_shared_cap(make_env):
    env = make_env(run_command_output_chars=100)
    run = _run(env)
    _, token, _ = _worker(env, run)
    out = "o" * 400 + "END-OUT"
    env.tools.command_runner = Recorder(CommandOutcome(1, out, "short err", False))
    result = _run_command(env, token, "git status")
    assert result["stderr"] == "short err"
    assert result["stdout"].startswith("[... ") and "earlier characters cut" in result["stdout"]
    assert result["stdout"].endswith("END-OUT")
    assert len(result["stdout"].split("\n", 1)[1]) == 100 - len("short err")
    assert result["exit_code"] == 1


def test_cap_output_shares_the_cap():
    assert mcp_tools.cap_output("a" * 10, "b" * 10, 100) == ("a" * 10, "b" * 10)
    out, err = mcp_tools.cap_output("a" * 300 + "X", "b" * 300 + "Y", 100)
    assert out.endswith("a" * 49 + "X") and err.endswith("b" * 49 + "Y")
    assert out.split("\n", 1)[1] == "a" * 49 + "X" and "251 earlier characters cut" in out
    out, err = mcp_tools.cap_output("a" * 10, "b" * 300, 100)
    assert out == "a" * 10 and len(err.split("\n", 1)[1]) == 90


def test_cap_output_counts_what_the_runner_already_dropped():
    # A short kept tail with a cut before it: the note says how much in all, the tail stays whole.
    out, err = mcp_tools.cap_output("x" * 10, "", 50, stdout_cut=100)
    assert (out, err) == ("[... 100 earlier characters cut ...]\n" + "x" * 10, "")
    out, err = mcp_tools.cap_output("x" * 80, "y" * 10, 50, stdout_cut=1_000)
    assert out == "[... 1,040 earlier characters cut ...]\n" + "x" * 40 and err == "y" * 10
    # The sharing uses the streams' whole lengths: a big stdout doesn't crowd out a cut stderr's half.
    out, err = mcp_tools.cap_output("x" * 60, "y" * 60, 100, stdout_cut=5, stderr_cut=500)
    assert out.endswith("\n" + "x" * 50) and "15 earlier" in out
    assert err.endswith("\n" + "y" * 50) and "510 earlier" in err


def test_run_commands_budget_fits_the_bridges_wait():
    """N4: the longest command, the kill's wait and the output drain's wait end before the bridge
    stops waiting for the call, and the bridge's wait is at most 150 s."""
    from types import SimpleNamespace

    spec = tool_specs.get_spec("run_command")
    config = ORCHESTRATION_CONFIG
    bridge_wait = ToolService.wait_sec(SimpleNamespace(config=config), spec)
    assert bridge_wait == min(spec.timeout_sec + 5, config.tool_call_hard_cap_sec) <= 150
    effective_cap = max(1, min(int(config.run_command_timeout_sec), mcp_tools.RUN_COMMAND_TIMEOUT_CAP_SEC))
    waits = mcp_tools.RUN_KILL_WAIT_SEC + mcp_tools.RUN_DRAIN_WAIT_SEC
    assert effective_cap + waits < bridge_wait
    # Whatever the config says, the cap holds: the most a command can be given still fits.
    assert mcp_tools.RUN_COMMAND_TIMEOUT_CAP_SEC + waits < bridge_wait
    assert spec.input_schema["properties"]["timeout_sec"]["maximum"] <= mcp_tools.RUN_COMMAND_TIMEOUT_CAP_SEC


# ---------------------------------------------------------------------------
# Approvals by construction (decision 9)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["git checkout -b feature", "git push", "curl https://example.com"])
def test_an_approved_ledger_approval_changes_no_verdict(env, monkeypatch, command):
    run = _run(env)
    wid, token, worktree = _worker(env, run)
    runner = env.tools.command_runner = Recorder()
    before = policy.check_command(command, roots=[worktree], cwd=worktree)
    first = _run_command(env, token, command)

    approval = ledger.request_approval(run.run_id, command, "please", wid, runs_root=env.root)
    ledger.resolve_approval(run.run_id, approval, ApprovalStatus.APPROVED, runs_root=env.root)
    assert ledger.get_approval(run.run_id, approval, runs_root=env.root).status == ApprovalStatus.APPROVED

    # Nothing may read the approvals table to decide: not through a ledger function, and not by
    # any SQL on the ledger's connections on the thread doing the call (N2).
    reads = _ApprovalReads(monkeypatch)
    with reads.watching():
        ledger.get_approval(run.run_id, approval, runs_root=env.root)
    assert reads.hits, "the detector must see a read of the approvals table"
    reads.hits.clear()

    def no_reads(*a, **k):
        raise AssertionError("the approvals table was read")

    monkeypatch.setattr(ledger, "get_approval", no_reads)
    monkeypatch.setattr(ledger, "list_approvals", no_reads)
    call = env.tools.call
    calls = []

    def watched_call(*a, **k):
        calls.append(threading.get_ident())
        with reads.watching():
            return call(*a, **k)

    monkeypatch.setattr(env.tools, "call", watched_call)
    with reads.watching():
        after = policy.check_command(command, roots=[worktree], cwd=worktree)
    second = _run_command(env, token, command)
    assert len(calls) == 1 and reads.connections  # the call ran watched, on ledger connections
    assert reads.hits == []
    assert not before.allowed and after == before
    assert second["refused"] == first["refused"] == before.reason
    assert runner.calls == []


class _ApprovalReads:
    """Catches any statement on a ledger connection that touches the `approvals` table while the
    current thread is watching: a trace callback (every execution, cached statements included)
    and an authorizer (SQLITE_READ on the table). Installed on every connection the ledger hands
    out (`_get_connection`, cached ones included) and every new sqlite3 connection."""

    def __init__(self, monkeypatch):
        import sqlite3

        self.hits: list[str] = []
        self.connections = 0
        self._local = threading.local()
        get_connection = ledger._get_connection
        connect = sqlite3.connect

        def install(conn):
            self.connections += 1

            def trace(sql):
                if self._on() and re.search(r"\bapprovals\b", sql or "", re.IGNORECASE):
                    self.hits.append(sql)

            def authorizer(action, arg1, arg2, dbname, source):
                if self._on() and action == sqlite3.SQLITE_READ and arg1 == "approvals":
                    self.hits.append(f"read approvals.{arg2}")
                return sqlite3.SQLITE_OK

            conn.set_trace_callback(trace)
            conn.set_authorizer(authorizer)
            return conn

        monkeypatch.setattr(ledger, "_get_connection", lambda path: install(get_connection(path)))
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: install(connect(*a, **k)))

    def _on(self) -> bool:
        return getattr(self._local, "on", False)

    @contextlib.contextmanager
    def watching(self):
        self._local.on = True
        try:
            yield
        finally:
            self._local.on = False


# ---------------------------------------------------------------------------
# The hook, spawned: two of the phase's eight (G1 has five)
# ---------------------------------------------------------------------------


def _bash_for_hooks():
    """Git Bash on Windows (as Claude Code runs hooks there), bash elsewhere; None: use the
    platform shell. WSL's bash (System32, WindowsApps) can't run Windows paths."""
    candidates = [shutil.which("bash")]
    if WINDOWS and GIT:
        git = Path(GIT).resolve()
        candidates += [p / "bin" / "bash.exe" for p in list(git.parents)[:3]]
    for c in candidates:
        if c and os.path.isfile(c) and not any(s in str(c).lower() for s in ("system32", "windowsapps")):
            return str(c)
    return None


def test_the_generated_settings_hook_command_runs_through_a_shell(tmp_path):
    """The exact `command` string of a worker's settings.json, run as a shell runs a hook, with a
    Bash PreToolUse input on stdin: a well-formed allow, and quoting that survives the shell."""
    worktree = tmp_path / "wt dir"  # a space in the path, as under a user folder
    worktree.mkdir()
    config = dataclasses.replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
    prepare_claude_worker_profile(config, "w-1", str(worktree))
    settings = json.loads(Path(claude_worker_settings_path(config, "w-1")).read_text(encoding="utf-8"))
    [hook] = settings["hooks"]["PreToolUse"][0]["hooks"]
    command = hook["command"]
    payload = json.dumps({
        "hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(worktree),
        "tool_input": {"command": 'git commit -m "a & b"'},
    })
    bash = _bash_for_hooks()
    argv, shell = ([bash, "-c", command], False) if bash else (command, True)
    proc = subprocess.run(argv, shell=shell, input=payload.encode("utf-8"), capture_output=True,
                          cwd=str(tmp_path), timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "allow",
        "permissionDecisionReason": "allowed by the command policy"}}


_IMPORT_PROBE = r"""
import json, runpy, sys
sys.argv = [sys.argv[1], "--root", sys.argv[2]]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit:
    pass
sys.stderr.write("MODULES=" + json.dumps(sorted(sys.modules)))
"""


def test_the_hook_never_imports_the_ledger(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(root),
                          "tool_input": {"command": "git checkout -b feature"}})
    proc = subprocess.run([sys.executable, "-c", _IMPORT_PROBE, HOOK_PATH, str(root)],
                          input=payload.encode("utf-8"), capture_output=True, cwd=str(tmp_path), timeout=60)
    assert proc.returncode == 0, proc.stderr
    decision = json.loads(proc.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "there is no approval path yet" in decision["permissionDecisionReason"]
    modules = json.loads(proc.stderr.decode("utf-8").split("MODULES=", 1)[1])
    assert "src.orchestration.policy" in modules
    for banned in ("src.orchestration.ledger", "src.config", "src.orchestration.mcp_tools", "sqlite3"):
        assert banned not in modules, banned
    assert not [m for m in modules if m.startswith(("PySide", "PyQt"))]


# ---------------------------------------------------------------------------
# plan_add records its request id in open_tasks' transaction (decision 10)
# ---------------------------------------------------------------------------

BATCH = {"tasks": [{"label": "a", "title": "first", "touches": ["a/**"]},
                   {"label": "b", "title": "second", "depends_on": ["a"], "touches": ["b/**"]}]}


def test_plan_add_replayed_after_a_crash_window_adds_no_second_batch(env, monkeypatch):
    """The crash window: the task rows are written and the response is lost before the service's
    after-call record (patched out here). The retry with the same id finds the request row the
    batch's own transaction wrote, and adds nothing."""
    run = _run(env)
    orch = env.sched.issue_orchestrator_token(run.run_id)
    monkeypatch.setattr(mcp_tools.ledger, "record_request", lambda *a, **k: None)
    first = _result(_call(env, orch, "plan_add", BATCH, request_id="batch-1"))
    assert set(first["added"]) == {"a", "b"}
    recorded = ledger.lookup_request(run.run_id, "orchestrator:batch-1", runs_root=env.root)
    assert recorded["kind"] == "plan_add"
    assert recorded["result"] == {k: first[k] for k in ("added", "tasks")}

    # Neither the service's own lookup nor planner's early one: the transaction's check.
    monkeypatch.setattr(ToolService, "_lookup", lambda self, run_id, rid: None)
    monkeypatch.setattr(planner.ledger, "lookup_request", lambda *a, **k: None)
    second = _result(_call(env, orch, "plan_add", BATCH, request_id="batch-1"))
    assert second["replayed"] is True
    assert second["added"] == first["added"] and second["tasks"] == first["tasks"]
    assert len(ledger.list_tasks(run.run_id, runs_root=env.root)) == 2


def test_plan_add_replay_skips_validation_the_first_batch_would_now_fail(env, monkeypatch):
    """A replay isn't refused by the run's task bound that the first call's own tasks now fill."""
    run = _run(env)
    orch = env.sched.issue_orchestrator_token(run.run_id)
    first = _result(_call(env, orch, "plan_add", BATCH, request_id="b"))
    bound = len(ledger.list_tasks(run.run_id, runs_root=env.root))
    monkeypatch.setattr(planner, "ORCHESTRATION_CONFIG",
                        dataclasses.replace(planner.ORCHESTRATION_CONFIG, max_run_tasks=bound))
    with pytest.raises(planner.PlannerError):  # a fresh batch now exceeds the bound
        planner.add_tasks(run.run_id, BATCH["tasks"], repo_root=env.repo, runs_root=env.root)
    with pytest.raises(ledger.RequestSeen):
        planner.add_tasks(run.run_id, BATCH["tasks"], repo_root=env.repo, request_id="orchestrator:b",
                          request_kind="plan_add", runs_root=env.root)
    monkeypatch.setattr(ToolService, "_lookup", lambda self, run_id, rid: None)
    replay = _result(_call(env, orch, "plan_add", BATCH, request_id="b"))
    assert replay["replayed"] is True and replay["added"] == first["added"]
    assert len(ledger.list_tasks(run.run_id, runs_root=env.root)) == bound


def test_open_tasks_records_the_request_in_its_transaction(env):
    run = _run(env)
    entries = [{"title": "x", "label": "x"}, {"title": "y", "depends_on": ["@0"]}]
    records = ledger.open_tasks(run.run_id, entries, request_id="orchestrator:r", request_kind="plan_add",
                                request_result=lambda recs: {"ids": [r.id for r in recs]}, runs_root=env.root)
    seen = ledger.lookup_request(run.run_id, "orchestrator:r", runs_root=env.root)
    assert seen["result"] == {"ids": [r.id for r in records]} and seen["kind"] == "plan_add"
    with pytest.raises(ledger.RequestSeen) as exc:
        ledger.open_tasks(run.run_id, entries, request_id="orchestrator:r", request_kind="plan_add",
                          request_result=lambda recs: {"ids": []}, runs_root=env.root)
    assert exc.value.request["result"] == {"ids": [r.id for r in records]}
    assert len(ledger.list_tasks(run.run_id, runs_root=env.root)) == 2
    with pytest.raises(ledger.LedgerError):
        ledger.open_tasks(run.run_id, entries, request_id="orchestrator:s", request_kind=None, runs_root=env.root)
    assert len(ledger.list_tasks(run.run_id, runs_root=env.root)) == 2


# ---------------------------------------------------------------------------
# #058 P2 S3: MSYS @file response-file expansion in run_command (decision 9, F6)
# ---------------------------------------------------------------------------


def test_f6_msys_at_file_argument_is_refused_and_native_git_at_ref_runs(env, tmp_path, monkeypatch):
    run = _run(env)
    wid, token, worktree = _worker(env, run)
    _init_repo(worktree)

    msys_bin = tmp_path / "msys_bin"
    msys_bin.mkdir()
    (msys_bin / "msys-2.0.dll").write_bytes(b"dll")
    for prog in ("echo.exe", "cat.exe", "grep.exe"):
        p = msys_bin / prog
        p.write_bytes(b"exe")
        os.chmod(p, 0o755)

    monkeypatch.setenv("PATH", os.pathsep.join([str(msys_bin), os.environ.get("PATH", "")]))
    runner = env.tools.command_runner = Recorder(CommandOutcome(0, "ok", "", False))

    for cmd in ("echo @../outside/marker.txt", "cat @list.txt", "grep foo @files.txt"):
        res = _run_command(env, token, cmd)
        assert "refused" in res, cmd
        assert (
            "an argument starting with @ is read as a file of arguments by this program; "
            "quote it differently or use a path"
        ) in res["refused"]
        assert res["refused"].endswith(policy.REASON_TAIL)
    assert runner.calls == []
    assert len(_denials(env, run, wid)) == 3

    # Arguments without a leading `@` on MSYS programs still run:
    ok_echo = _run_command(env, token, "echo user@example.com")
    assert ok_echo["exit_code"] == 0 and len(runner.calls) == 1

    # Native programs (git.exe, whose folder has no msys-2.0.dll) still allow `@` arguments:
    if GIT is not None:
        ok_git = _run_command(env, token, "git log @{u}")
        assert "refused" not in ok_git and len(runner.calls) == 2


def test_f2_msys_noglob_in_run_command(env, monkeypatch):
    """F2: an MSYS program started by run_command gets MSYS=noglob so it does not expand
    braces or globs like .{.}/outside/marker.txt and read outside the worktree."""
    msys_cat = None
    for candidate in [
        shutil.which("cat"),
        *(
            [str(Path(GIT).resolve().parents[1] / "usr" / "bin" / ("cat.exe" if WINDOWS else "cat"))]
            if GIT
            else []
        ),
        r"C:\Program Files\Git\usr\bin\cat.exe",
    ]:
        if candidate and os.path.isfile(candidate):
            p = Path(candidate)
            if (p.parent / "msys-2.0.dll").is_file():
                msys_cat = p
                break
    if msys_cat is None:
        pytest.skip("MSYS cat isn't installed")

    run = _run(env)
    wid, token, worktree = _worker(env, run)
    _init_repo(worktree)

    outside = Path(worktree).parent / "outside"
    outside.mkdir(exist_ok=True)
    marker = outside / "marker.txt"
    marker.write_text("OUTSIDE_F2_MARKER\n", encoding="utf-8")

    monkeypatch.setenv("PATH", os.pathsep.join([str(msys_cat.parent), os.environ.get("PATH", "")]))

    for cmd in ("cat .{.}/outside/marker.txt", "cat .*/outside/marker.txt"):
        res = _run_command(env, token, cmd)
        stdout = res.get("stdout") or ""
        assert "OUTSIDE_F2_MARKER" not in stdout, f"leaked marker via {cmd}: {res}"



def test_run_command_refuses_settings_file(env, monkeypatch):
    """Decision 11: run_command refuses cat <settings path>."""
    from src.settings_store import settings_path

    run = _run(env)
    wid, token, worktree = _worker(env, run)
    runner = env.tools.command_runner = Recorder()

    sp = settings_path(os.environ)
    command = f"cat {sp}"
    result = _run_command(env, token, command)

    assert "refused" in result
    assert "Shadow Cursor's settings file" in result["refused"]
    assert runner.calls == []
