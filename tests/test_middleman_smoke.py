"""
#063 MM1 step 5: the smoke command (src/middleman/smoke.py). `--show-access` and `--show-command`
against a temporary root (no engine starts), turns through tests/fake_middleman.py (streamed text,
tool lines, denials, the context size, notices, errors that don't stop the run, a refused start,
not signed in), `--image`, `--idle-stop-sec`, standard-input prompts, Ctrl+C, and that it starts no
QApplication.

LOCALAPPDATA is redirected by tests/conftest.py, and every folder here is a temp dir.
Run: python -m pytest tests/test_middleman_smoke.py
"""

import io
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("orchestrator_on")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG, MiddlemanConfig, OrchestrationConfig
from src.engine_profiles import AGENTS_LOGIN_COMMAND
from src.middleman import smoke
from src.middleman.smoke import SmokeError, make_capture

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "work" / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text("[core]", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hi')", encoding="utf-8")
    (root / ".env").write_text("SECRET=1", encoding="utf-8")
    (root / "private").mkdir()
    (root / "private" / "notes.txt").write_text("x", encoding="utf-8")
    (root / ".shadowcursorignore").write_text("# mine\nprivate/\n", encoding="utf-8")
    return root


@pytest.fixture
def setup(tmp_path):
    config = MiddlemanConfig(
        enabled=True, engine="claude", read_roots=(), idle_stop_sec=1800.0, turn_timeout_sec=30.0,
        workspace_dir=str(tmp_path / "mm" / "workspace"), streams_dir=str(tmp_path / "mm" / "streams"),
    )
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"),
                            workspace_dir=str(tmp_path / "captures"))
    return config, engine_config


class Stdin:
    def __init__(self, text="", *, interrupt_after=None):
        self._lines = io.StringIO(text)
        self._interrupt_after = interrupt_after
        self._reads = 0

    def isatty(self):
        return False

    def readline(self):
        if self._interrupt_after is not None and self._reads >= self._interrupt_after:
            raise KeyboardInterrupt
        self._reads += 1
        return self._lines.readline()


class Sessions:
    """A session factory that builds the fake-CLI sessions and remembers them."""

    def __init__(self, config, engine_config):
        self.config = config
        self.engine_config = engine_config
        self.built = []

    def __call__(self, engine, access, events, agent_token=None, bridge_url=None):
        from test_middleman_session import FakeAgyMiddleman, FakeClaudeMiddleman

        cls = FakeClaudeMiddleman if engine == "claude" else FakeAgyMiddleman
        extra = {} if agent_token is None else {"agent_token": agent_token, "bridge_url": bridge_url}
        session = cls(engine, access, events, config=self.config, engine_config=self.engine_config, **extra)
        self.built.append(session)
        return session


def refuse_to_build(engine, access, events):
    raise AssertionError("an engine session was built")


def go(setup, argv, *, stdin="", sessions=None, factory=None, **kwargs):
    config, engine_config = setup
    out = io.StringIO()
    sessions = sessions or Sessions(config, engine_config)
    code = smoke.main(
        argv, stdin=stdin if hasattr(stdin, "readline") else Stdin(stdin), stdout=out, config=config,
        engine_config=engine_config, orchestration_config=OrchestrationConfig(target_repo=None),
        session_factory=factory or sessions, **kwargs,
    )
    return code, out.getvalue(), sessions


def lines_of(text):
    return text.splitlines()


# ---- --show-access ---------------------------------------------------------------------------------


@pytest.mark.medium
def test_show_access_prints_the_roots_and_every_denied_path_and_starts_no_engine(setup, repo, monkeypatch):
    monkeypatch.setenv("SMOKE_SECRET_VALUE", "hunter2-hunter2")
    code, out, _ = go(setup, ["--show-access", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0
    assert f"roots (1):\n  {repo}" in out
    assert f"[file] {repo / '.env'}" in out
    assert f"[folder] {repo / '.git'}" in out
    assert f"[folder] {repo / 'private'}" in out  # from .shadowcursorignore
    assert "denied (3):" in out
    assert "hunter2" not in out
    assert not os.path.exists(setup[0].streams_dir) and not os.path.exists(setup[0].workspace_dir)


@pytest.mark.medium
def test_show_access_with_no_roots_says_it_reads_nothing(setup, monkeypatch):
    from src.middleman import access as access_module

    monkeypatch.setattr(access_module, "_cwd_repo", lambda: None)  # no repo at the working directory
    code, out, _ = go(setup, ["--show-access"], factory=refuse_to_build)
    assert code == 0 and "roots: none" in out and "denied (0):" in out


@pytest.mark.medium
def test_show_access_reports_a_refused_root_and_exits_non_zero(setup, tmp_path):
    code, out, _ = go(setup, ["--show-access", "--root", str(tmp_path / "work" / "missing")], factory=refuse_to_build)
    assert code == 1 and out.startswith("refused: ") and "doesn't exist" in out


@pytest.mark.medium
def test_show_access_reports_a_bad_ignore_line_and_exits_non_zero(setup, repo):
    (repo / ".shadowcursorignore").write_text("ok.txt\n!keep.txt\n", encoding="utf-8")
    code, out, _ = go(setup, ["--show-access", "--root", str(repo)], factory=refuse_to_build)
    assert code == 1 and "line 2" in out and "!keep.txt" in out


@pytest.mark.medium
def test_roots_come_from_the_arguments_and_replace_the_configs(setup, repo, tmp_path):
    other = tmp_path / "work" / "other"
    other.mkdir()
    code, out, _ = go(setup, ["--show-access", "--root", str(repo), "--root", str(other)], factory=refuse_to_build)
    assert code == 0 and "roots (2):" in out and str(other) in out


# ---- --show-command ---------------------------------------------------------------------------------


@pytest.mark.medium
def test_show_command_prints_the_claude_command_and_settings_and_writes_no_profile(setup, repo, monkeypatch):
    monkeypatch.setenv("SMOKE_SECRET_VALUE", "hunter2-hunter2")
    config, engine_config = setup
    code, out, _ = go(setup, ["--show-command", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0
    for needle in ("command (claude):", "  claude", "  -p", "  --restricted", "  --tools Read,Glob,Grep,WebSearch,WebFetch",
                   "  --permission-prompts none", "  --strict-mcp-config", "  --include-partial-messages",
                   "  --model claude-opus-5-5", "  --effort high", f"  --add-dir {repo}", "  --system-prompt \"You are the middle-man"):
        assert needle in out, needle
    assert f"working folder: {config.workspace_dir}" in out
    assert '"defaultMode": "dontAsk"' in out and '"autoMemoryEnabled": false' in out
    assert "Read(//" in out and "/.env)" in out and "/.git/**)" in out
    assert "environment variables set (names only):" in out
    assert "CLAUDE_CODE_DISABLE_AUTO_MEMORY" in out and "CLAUDE_CONFIG_DIR" in out
    assert "hunter2" not in out and engine_config.agents_claude_profile_dir not in out
    assert not os.path.exists(engine_config.profiles_dir)  # nothing written to the real profile
    assert not os.path.exists(config.workspace_dir)


@pytest.mark.medium
def test_show_command_prints_agys_grants_and_deny_list(setup, repo):
    config, engine_config = setup
    code, out, _ = go(setup, ["--show-command", "--engine", "agy", "--no-tools", "--root", str(repo)],
                      factory=refuse_to_build)  # (--no-tools: MM1's grants, without the app's tools)
    assert code == 0
    assert "command (agy):" in out and "  --model gemini-helium-medium" in out and "--tools" not in out
    posix = str(repo).replace(os.sep, "/")
    assert f"    read_file({posix})" in out
    assert f"    read_file({posix}/.env)" in out and f"    read_file({posix}/private)" in out
    assert "grants (2):" in out and "deny (3):" in out
    assert "command(" not in out and "write_file(" not in out and "read_url" not in out
    assert not os.path.exists(engine_config.profiles_dir)


@pytest.mark.medium
def test_both_show_flags_print_both(setup, repo):
    code, out, _ = go(setup, ["--show-access", "--show-command", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and "roots (1):" in out and "command (claude):" in out


@pytest.mark.medium
def test_show_command_refuses_a_path_the_rules_cannot_carry(setup, tmp_path):
    odd = tmp_path / "work" / "we(ird)"
    odd.mkdir(parents=True)
    code, out, _ = go(setup, ["--show-command", "--root", str(odd)], factory=refuse_to_build)
    assert code == 1 and out.startswith("refused: ") and "we(ird)" in out  # nothing printed before the refusal


# ---- turns ------------------------------------------------------------------------------------------------


@pytest.mark.medium
def test_a_turn_streams_the_text_and_reports_the_context_and_the_raw_stream(setup, repo):
    code, out, sessions = go(setup, ["--root", str(repo), "Explain eigenvalues"])
    assert code == 0
    lines = lines_of(out)
    assert any(l.startswith("[session] claude / claude-opus-5-5, effort high; reads: ") and str(repo) in l for l in lines)
    assert "> Explain eigenvalues" in lines
    assert "Hello from the middle-man, in three parts." in lines  # streamed as one line of text
    assert any(l.startswith("[context] 9,760 tokens (8% of 120,000)") for l in lines)
    assert lines[-1] == f"Raw stream: {sessions.built[0].raw_stream_path}"
    assert out.index("> Explain") < out.index("Hello from") < out.index("[context]") < out.index("Raw stream:")
    assert os.path.isfile(sessions.built[0].raw_stream_path)
    assert sessions.built[0].pid() is None  # shut down at the end: no engine left behind


@pytest.mark.medium
def test_each_positional_argument_is_one_turn_in_order(setup, repo):
    code, out, sessions = go(setup, ["--root", str(repo), "ECHO one", "ECHO two"])
    assert code == 0 and len(sessions.built) == 1
    assert out.index("> ECHO one") < out.index("blocks=text; text=ECHO one") < out.index("> ECHO two") \
        < out.index("blocks=text; text=ECHO two")


@pytest.mark.medium
def test_prompts_come_from_standard_input_until_quit(setup, repo):
    code, out, _ = go(setup, ["--root", str(repo)], stdin="ECHO first\n\n   \nECHO second\n/quit\nECHO never\n")
    assert code == 0
    assert "text=ECHO first" in out and "text=ECHO second" in out and "never" not in out


@pytest.mark.medium
def test_standard_input_ending_ends_the_run(setup, repo):
    code, out, _ = go(setup, ["--root", str(repo)], stdin="ECHO only\n")
    assert code == 0 and "text=ECHO only" in out and "Raw stream:" in out


@pytest.mark.medium
def test_no_prompts_at_all_starts_no_engine(setup, repo):
    code, out, sessions = go(setup, ["--root", str(repo)], stdin="")
    assert code == 0 and sessions.built == [] and "Raw stream:" not in out


@pytest.mark.medium
def test_tool_calls_and_denials_are_marked_lines(setup, repo):
    code, out, _ = go(setup, ["--root", str(repo), "READ_DENIED please", "TWO_MESSAGES please"])
    assert code == 0
    lines = lines_of(out)
    assert "[tool] Read" in lines
    assert "[DENIED] Read: C:/outside/secret.txt" in lines
    assert "I can't read that file." in out
    assert lines.index("[DENIED] Read: C:/outside/secret.txt") > lines.index("[tool] Read")
    # a tool line never lands in the middle of streamed text
    assert "Let me look." in lines and "[tool] Read" in lines[lines.index("Let me look.") + 1:]
    assert "It says hello." in lines


@pytest.mark.medium
def test_status_and_notices_are_marked(setup, repo):
    code, out, _ = go(setup, ["--root", str(repo), "COMPACT now"])
    assert code == 0
    assert "[status] compacting" in lines_of(out)
    assert any(l.startswith("[notice] The engine compacted its context (195,223 to 50,204 tokens)") for l in lines_of(out))


@pytest.mark.medium
def test_a_turn_that_ends_in_an_error_prints_it_and_the_next_prompt_runs(setup, repo):
    code, out, sessions = go(setup, ["--root", str(repo), "EXIT now", "ECHO after"])
    assert code == 0
    lines = lines_of(out)
    assert any(l.startswith("[error] The middle-man's process exited") for l in lines)
    assert "[session ended] exit" in lines
    assert "[notice] A new session started; it doesn't remember the earlier conversation yet." in lines
    assert "blocks=text; text=ECHO after" in out
    assert len(sessions.built) == 2


@pytest.mark.medium
def test_not_signed_in_prints_the_login_command_and_exits_non_zero(setup, repo):
    code, out, sessions = go(setup, ["--root", str(repo), "NOT_LOGGED_IN", "ECHO never"])
    assert code == 1
    assert "[error] Not logged in" in out
    assert any(l.startswith("[refused]") and AGENTS_LOGIN_COMMAND in l for l in lines_of(out))
    assert "ECHO never" not in out
    assert sessions.built[0].pid() is None


@pytest.mark.medium
def test_a_refused_start_prints_the_reason_and_exits_non_zero(setup, tmp_path):
    code, out, sessions = go(setup, ["--root", str(tmp_path / "work" / "missing"), "hello"])
    assert code == 1 and "[refused]" in out and "doesn't exist" in out
    assert sessions.built == [] and "Raw stream:" not in out


@pytest.mark.medium
def test_a_bad_ignore_file_refuses_the_start(setup, repo):
    (repo / ".shadowcursorignore").write_text("[abc]\n", encoding="utf-8")
    code, out, sessions = go(setup, ["--root", str(repo), "hello"])
    assert code == 1 and "[refused]" in out and "line 1" in out and sessions.built == []


@pytest.mark.medium
def test_a_start_check_failure_prints_the_reason_and_exits_non_zero(setup, repo):
    from test_middleman_session import FakeClaudeMiddleman

    config, engine_config = setup

    class Wrong(FakeClaudeMiddleman):
        def _command(self):
            command = super()._command()
            command[command.index("--tools") + 1] = "Read,Bash"
            return command

    def factory(engine, access, events, **kwargs):
        return Wrong(engine, access, events, config=config, engine_config=engine_config, **kwargs)

    code, out, _ = go(setup, ["--root", str(repo), "hello"], factory=factory)
    assert code == 1 and "[refused]" in out and "start check" in out


@pytest.mark.medium
def test_with_the_middleman_turned_off_the_prompt_is_refused(setup, repo):
    config, engine_config = setup
    code, out, _ = go((replace(config, enabled=False), engine_config), ["--root", str(repo), "hello"],
                      factory=refuse_to_build)
    assert code == 1 and "turned off" in out


@pytest.mark.medium
def test_agy_answers_through_the_same_tool(setup, repo):
    code, out, sessions = go(setup, ["--engine", "agy", "--root", str(repo), "Explain eigenvalues"])
    assert code == 0 and sessions.built[0].engine == "agy"
    assert "Hello from AGY, " + chr(10) + "[tool] list_dir" + chr(10) + "done." in out  # the tool line breaks the text
    assert "[session] agy / gemini-helium-medium; reads: " in out
    assert "[tool] list_dir" in out and "[context] 11,040 tokens" in out


# ---- --image ------------------------------------------------------------------------------------------------


def make_png(path: Path, size=(40, 30)):
    from PIL import Image

    Image.new("RGB", size, (10, 120, 200)).save(path, "PNG")
    return path


def make_jpeg(path: Path, size=(64, 48)):
    from PIL import Image

    Image.new("RGB", size, (200, 30, 30)).save(path, "JPEG")
    return path


@pytest.mark.medium
def test_the_image_goes_with_the_first_prompt_only(setup, repo, tmp_path):
    image = make_png(tmp_path / "shot.png")
    code, out, _ = go(setup, ["--root", str(repo), "--image", str(image), "What is in this image?", "ECHO second"])
    assert code == 0
    assert "> What is in this image?  (with an image)" in out
    assert "IMAGE_SEEN" in out
    assert "> ECHO second\n" in out and "> ECHO second  (with an image)" not in out
    assert "blocks=text; text=ECHO second" in out  # no image block on the second prompt


@pytest.mark.medium
def test_a_missing_file_or_a_file_that_is_not_an_image_is_reported_before_any_engine_starts(setup, repo, tmp_path):
    text = tmp_path / "notes.txt"
    text.write_text("not an image", encoding="utf-8")
    for bad, reason in ((tmp_path / "gone.png", "no such file"), (text, "not an image")):
        code, out, sessions = go(setup, ["--root", str(repo), "--image", str(bad), "hello"], factory=refuse_to_build)
        assert code == 2 and out.startswith("error: --image") and reason in out
        assert sessions.built == []
    code, out, _ = go(setup, ["--root", str(repo), "--image", str(tmp_path), "hello"], factory=refuse_to_build)
    assert code == 2 and out.startswith("error: --image")


@pytest.mark.medium
def test_make_capture_reads_the_size_and_sends_a_jpeg(setup, tmp_path):
    from PIL import Image

    config, engine_config = setup
    scratch = str(tmp_path / "scratch")
    png = make_png(tmp_path / "a.png", (40, 30))
    capture = make_capture(str(png), "claude", engine_config, scratch)
    assert (capture.image_width, capture.image_height) == (40, 30)
    assert (capture.monitor_width, capture.monitor_height, capture.monitor_left, capture.monitor_top) == (40, 30, 0, 0)
    assert capture.path.startswith(scratch) and capture.path.endswith(".jpg")
    with Image.open(capture.path) as image:
        assert image.format == "JPEG"
    jpeg = make_jpeg(tmp_path / "b.jpg", (64, 48))
    assert make_capture(str(jpeg), "claude", engine_config, scratch).path == str(jpeg)  # a JPEG is used as it is


@pytest.mark.medium
def test_for_agy_the_image_is_put_in_the_capture_folder_it_may_read(setup, tmp_path):
    config, engine_config = setup
    png = make_png(tmp_path / "a.png")
    capture = make_capture(str(png), "agy", engine_config, str(tmp_path / "scratch"))
    assert os.path.dirname(capture.path) == engine_config.workspace_dir and capture.path.endswith(".jpg")
    jpeg = make_jpeg(tmp_path / "b.jpg")
    copied = make_capture(str(jpeg), "agy", engine_config, str(tmp_path / "scratch"))
    assert os.path.dirname(copied.path) == engine_config.workspace_dir
    assert Path(copied.path).read_bytes() == jpeg.read_bytes()


@pytest.mark.medium
def test_a_truncated_image_is_refused(setup, tmp_path):
    bad = tmp_path / "cut.jpg"
    good = make_jpeg(tmp_path / "good.jpg", (200, 200))
    bad.write_bytes(good.read_bytes()[:60])
    with pytest.raises(SmokeError, match="--image"):
        make_capture(str(bad), "claude", setup[1], str(tmp_path / "scratch"))


# ---- --image: nothing is written until a session starts, and the run's copy is removed (finding 10) ------------------


def capture_files(engine_config):
    folder = engine_config.workspace_dir
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def spy_on_make_capture(monkeypatch):
    """Records each call of `make_capture` and whether the capture file existed right after it."""
    calls = []
    real = smoke.make_capture

    def spy(path, engine, engine_config, scratch):
        capture = real(path, engine, engine_config, scratch)
        calls.append((capture.path, os.path.isfile(capture.path)))
        return capture

    monkeypatch.setattr(smoke, "make_capture", spy)
    return calls


@pytest.mark.medium
@pytest.mark.parametrize("flags", [["--show-access"], ["--show-command"], ["--show-access", "--show-command"]])
@pytest.mark.parametrize("engine", ["agy", "claude"])
def test_the_show_flags_with_an_image_write_no_capture_file(setup, repo, tmp_path, monkeypatch, flags, engine):
    config, engine_config = setup
    calls = spy_on_make_capture(monkeypatch)
    for image in (make_png(tmp_path / "shot.png"), make_jpeg(tmp_path / "shot.jpg")):
        code, out, _ = go(setup, [*flags, "--engine", engine, "--image", str(image), "--root", str(repo)],
                          factory=refuse_to_build)
        assert code == 0, out
    assert calls == []  # no capture was built
    assert capture_files(engine_config) == [] and not os.path.exists(engine_config.workspace_dir)


@pytest.mark.medium
def test_a_bad_image_is_still_reported_before_a_show_flag_prints_anything(setup, repo, tmp_path):
    code, out, _ = go(setup, ["--show-access", "--image", str(tmp_path / "gone.png"), "--root", str(repo)],
                      factory=refuse_to_build)
    assert code == 2 and out.startswith("error: --image") and "roots" not in out


@pytest.mark.medium
def test_the_capture_is_built_when_a_session_is_about_to_start_and_its_copy_is_removed_at_exit(setup, repo, tmp_path,
                                                                                               monkeypatch):
    config, engine_config = setup
    calls = spy_on_make_capture(monkeypatch)
    image = make_png(tmp_path / "shot.png")
    code, out, _ = go(setup, ["--engine", "agy", "--root", str(repo), "--image", str(image), "hello", "ECHO two"])
    assert code == 0 and "> hello  (with an image)" in out
    [(path, existed)] = calls  # built once, for the first prompt
    assert existed and os.path.dirname(path) == engine_config.workspace_dir
    assert not os.path.exists(path) and capture_files(engine_config) == []  # this run's copy is gone
    assert image.exists()  # the user's own file is never touched


@pytest.mark.medium
def test_a_jpeg_the_user_gave_is_used_as_it_is_and_never_removed(setup, repo, tmp_path, monkeypatch):
    calls = spy_on_make_capture(monkeypatch)
    jpeg = make_jpeg(tmp_path / "mine.jpg")
    code, out, _ = go(setup, ["--root", str(repo), "--image", str(jpeg), "hello"])
    assert code == 0 and calls == [(str(jpeg), True)]
    assert jpeg.exists()


@pytest.mark.medium
def test_no_prompt_means_no_capture(setup, repo, tmp_path, monkeypatch):
    config, engine_config = setup
    calls = spy_on_make_capture(monkeypatch)
    image = make_png(tmp_path / "shot.png")
    code, _, _ = go(setup, ["--engine", "agy", "--root", str(repo), "--image", str(image)], stdin=Stdin(""))
    assert code == 0 and calls == [] and capture_files(engine_config) == []


@pytest.mark.medium
def test_the_capture_copy_is_removed_however_the_run_ends(setup, repo, tmp_path, monkeypatch):
    config, engine_config = setup
    calls = spy_on_make_capture(monkeypatch)
    image = make_png(tmp_path / "shot.png")
    # Ctrl+C
    code, out, _ = go(setup, ["--engine", "agy", "--root", str(repo), "--image", str(image)],
                      stdin=Stdin("ECHO one\n", interrupt_after=1))
    assert code == 130 and len(calls) == 1 and calls[0][1] is True
    assert capture_files(engine_config) == []
    # a refused first prompt (the middle-man is off)
    calls.clear()
    off = replace(config, enabled=False)
    out_text = io.StringIO()
    code = smoke.main(["--engine", "agy", "--root", str(repo), "--image", str(image), "hello"], stdin=Stdin(""),
                      stdout=out_text, config=off, engine_config=engine_config,
                      orchestration_config=OrchestrationConfig(target_repo=None), session_factory=refuse_to_build)
    assert code == 1 and "[refused]" in out_text.getvalue() and len(calls) == 1
    assert capture_files(engine_config) == []


# ---- --idle-stop-sec ----------------------------------------------------------------------------------------


class RecordingTimers:
    def __init__(self):
        self.intervals = []

    def __call__(self, interval, function):
        self.intervals.append(interval)

        class Timer:
            def start(self):
                pass

            def cancel(self):
                pass

        return Timer()


@pytest.mark.medium
def test_the_idle_stop_can_be_set_for_this_run(setup, repo):
    timers = RecordingTimers()
    code, out, _ = go(setup, ["--root", str(repo), "--idle-stop-sec", "7.5", "hello"], timer_factory=timers)
    assert code == 0
    assert 7.5 in timers.intervals  # armed after the turn
    timers = RecordingTimers()
    go(setup, ["--root", str(repo), "hello"], timer_factory=timers)
    assert 1800.0 in timers.intervals


@pytest.mark.medium
def test_a_non_positive_idle_stop_is_a_usage_error(setup, repo):
    code, out, _ = go(setup, ["--root", str(repo), "--idle-stop-sec", "0", "hello"], factory=refuse_to_build)
    assert code == 2 and "--idle-stop-sec" in out


@pytest.mark.medium
def test_an_unknown_engine_is_a_usage_error(setup, repo):
    with pytest.raises(SystemExit) as info:
        go(setup, ["--engine", "hermes", "hello"], factory=refuse_to_build)
    assert info.value.code == 2


# ---- Ctrl+C -------------------------------------------------------------------------------------------------


@pytest.mark.medium
def test_ctrl_c_while_waiting_for_a_prompt_shuts_down_cleanly(setup, repo):
    code, out, sessions = go(setup, ["--root", str(repo)], stdin=Stdin("ECHO one\n", interrupt_after=1))
    assert code == 130 and "[interrupted]" in out and "text=ECHO one" in out
    assert sessions.built[0].pid() is None
    assert out.splitlines()[-1].startswith("Raw stream: ")


@pytest.mark.medium
def test_ctrl_c_during_a_turn_kills_the_engine_process(setup, repo, monkeypatch):
    config, engine_config = setup
    sessions = Sessions(replace(config, turn_timeout_sec=600.0), engine_config)

    def interrupted(event):
        # wait until the engine really is in the middle of the turn, then press Ctrl+C
        for _ in range(100):
            if sessions.built and sessions.built[0].current is not None:
                break
            event.wait(0.05)
        raise KeyboardInterrupt

    monkeypatch.setattr(smoke, "_wait", interrupted)
    code, out, _ = go(setup, ["--root", str(repo), "HANG now"], sessions=sessions)
    assert code == 130 and "[interrupted]" in out
    process = sessions.built[0].proc
    assert process is None or process.poll() is not None
    assert sessions.built[0].pid() is None


# ---- the profile folder (finding F13) -----------------------------------------------------------------------------


def smoke_profile_dirs(engine_config, instance):
    from src.engine_profiles import middleman_profile_dir

    return [middleman_profile_dir(engine_config, engine, instance) for engine in ("claude", "agy")]


def use_real_factory_with_fake_sessions(monkeypatch, setup, seen):
    """The smoke tool builds its sessions through the host's default factory when it is given none;
    this makes that factory build the fake-CLI sessions, and records the instance it was given."""
    from src.middleman import host as host_module
    from test_middleman_session import FakeClaudeMiddleman

    def fake_default(config, engine_config, instance="app"):
        seen.append(instance)

        def factory(engine, access, events, **kwargs):
            return FakeClaudeMiddleman(engine, access, events, config=config, engine_config=engine_config,
                                       instance=instance, **kwargs)

        return factory

    monkeypatch.setattr(host_module, "default_session_factory", fake_default)


def run_without_factory(setup, argv):
    config, engine_config = setup
    out = io.StringIO()
    code = smoke.main(argv, stdin=Stdin(""), stdout=out, config=config, engine_config=engine_config,
                      orchestration_config=OrchestrationConfig(target_repo=None), session_factory=None)
    return code, out.getvalue()


@pytest.mark.medium
def test_the_smoke_tool_has_its_own_profile_instance_and_removes_it_at_exit(setup, repo, monkeypatch):
    config, engine_config = setup
    seen = []
    use_real_factory_with_fake_sessions(monkeypatch, setup, seen)
    instance = f"smoke-{os.getpid()}"
    claude_dir, _ = smoke_profile_dirs(engine_config, instance)
    existed_while_running = []
    real_remove = smoke.remove_profiles
    monkeypatch.setattr(smoke, "remove_profiles", lambda cfg, name: (
        existed_while_running.append(os.path.isfile(os.path.join(claude_dir, "settings.json"))),
        real_remove(cfg, name))[-1])
    app_marker = os.path.join(smoke_profile_dirs(engine_config, "app")[0], "keep.txt")
    os.makedirs(os.path.dirname(app_marker))
    open(app_marker, "w").close()
    code, out = run_without_factory(setup, ["--root", str(repo), "ECHO one"])
    assert code == 0 and "text=ECHO one" in out
    assert seen == [instance] == [smoke.smoke_instance()]
    assert existed_while_running == [True]  # the rules were written to its own folder during the run
    assert not any(os.path.exists(path) for path in smoke_profile_dirs(engine_config, instance))
    assert os.path.isfile(app_marker)  # the app's folder is untouched


@pytest.mark.medium
def test_the_smoke_profile_is_removed_however_the_run_ends(setup, repo, tmp_path, monkeypatch):
    config, engine_config = setup
    instance = smoke.smoke_instance()

    def leftover():
        for path in smoke_profile_dirs(engine_config, instance):
            os.makedirs(path, exist_ok=True)
            open(os.path.join(path, "settings.json"), "w").close()

    gone = lambda: not any(os.path.exists(p) for p in smoke_profile_dirs(engine_config, instance))  # noqa: E731
    leftover()
    code, _, _ = go(setup, ["--root", str(tmp_path / "missing"), "hello"])  # a refused start
    assert code == 1 and gone()
    leftover()
    code, _, _ = go(setup, ["--idle-stop-sec", "0", "hello"])  # a usage error (a SmokeError)
    assert code == 2 and gone()
    leftover()
    code, _, _ = go(setup, ["--show-access", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and gone()
    leftover()
    code, out, _ = go(setup, ["--root", str(repo)], stdin=Stdin("ECHO one\n", interrupt_after=1))  # Ctrl+C
    assert code == 130 and gone()
    leftover()

    def explode(*args, **kwargs):
        raise RuntimeError("the run failed in an unexpected way")

    monkeypatch.setattr(smoke, "_run", explode)
    with pytest.raises(RuntimeError):
        go(setup, ["--root", str(repo), "hello"])
    assert gone()


@pytest.mark.medium
def test_show_command_names_the_smoke_instance_in_the_settings_path(setup, repo):
    config, engine_config = setup
    code, out, _ = go(setup, ["--show-command", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and f"smoke-{os.getpid()}" in out
    code, out, _ = go(setup, ["--show-command", "--engine", "agy", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and f"smoke-{os.getpid()}" in out


# ---- the real command -----------------------------------------------------------------------------------------


@pytest.mark.medium
def test_python_dash_m_runs_and_starts_no_qapplication(tmp_path, repo):
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "local"))
    result = subprocess.run(
        [sys.executable, "-m", "src.middleman.smoke", "--show-access", "--root", str(repo)],
        capture_output=True, text=True, cwd=REPO_ROOT, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert f"roots (1):\n  {repo}" in result.stdout
    code = (
        "import io, sys\n"
        "from src.middleman import smoke\n"
        "from PyQt6.QtGui import QGuiApplication\n"
        f"rc = smoke.main(['--show-command', '--root', {str(repo)!r}], stdout=io.StringIO())\n"
        "assert rc == 0, rc\n"
        "assert QGuiApplication.instance() is None, 'a QApplication was started'\n"
        "assert 'PyQt6.QtWidgets' not in sys.modules, 'QtWidgets was imported'\n"
    )
    checked = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=REPO_ROOT, env=env)
    assert checked.returncode == 0, checked.stderr or checked.stdout


# ---- the app's tools (#063 MM5a step 4, decisions 20 and 21) ----------------------------------------------------
#
# AGY is the engine with tools in this phase. These runs use the fake engine (tests/fake_middleman_agy.py,
# which calls a tool through the real MCP server) and the real tool server on a free port of 127.0.0.1; no
# test binds the app's port 32123.

import json  # noqa: E402
import socket  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

from src.middleman.service import MiddlemanToolService  # noqa: E402
from src.middleman.tools import tool_names  # noqa: E402

ELSEWHERE = "C:\\elsewhere-not-a-root"


@pytest.fixture
def issued(monkeypatch):
    """Every token the middle-man's tool service issues during the test."""
    tokens = []
    real = MiddlemanToolService.open_session

    def recording(self, *args, **kwargs):
        token = real(self, *args, **kwargs)
        if token is not None:
            tokens.append(token)
        return token

    monkeypatch.setattr(MiddlemanToolService, "open_session", recording)
    return tokens


@pytest.fixture
def servers(monkeypatch):
    """Every ToolServer the command builds, with the thread it started."""
    built = []
    real_init = smoke.ToolServer.__init__
    real_start = smoke.ToolServer.start

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        self.threads = []
        built.append(self)

    def start(self):
        url = real_start(self)
        self.threads.append(self._thread)
        return url

    monkeypatch.setattr(smoke.ToolServer, "__init__", init)
    monkeypatch.setattr(smoke.ToolServer, "start", start)
    return built


def refuses_connection(url) -> bool:
    try:
        urllib.request.urlopen(f"{url}/mm/tools", timeout=2).close()
    except urllib.error.HTTPError:
        return False  # something answered
    except OSError:
        return True
    return False


def never_built(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("the tools' server was built")

    monkeypatch.setattr(smoke, "ToolServer", boom)


def server_threads():
    return [t for t in threading.enumerate() if t.name == "middleman-smoke-tools"]


@pytest.mark.medium
def test_show_command_with_tools_prints_the_servers_config_command_and_variable_names_only(setup, repo, monkeypatch):
    never_built(monkeypatch)  # --show-command starts no server and issues no token
    config, engine_config = setup
    code, out, _ = go(setup, ["--show-command", "--engine", "agy", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0
    instance = smoke.smoke_instance()
    config_file = os.path.join(engine_config.profiles_dir, "middleman", "agy", instance, ".gemini", "config", "mcp_config.json")
    assert f"MCP server (shadow-cursor), config file ({config_file}):" in out
    from src.engine_profiles import MCP_SERVER_SCRIPT

    assert f"  command: {sys.executable} {os.path.abspath(MCP_SERVER_SCRIPT)}" in out
    assert "  environment variables it sets (names only): SC_AGENT_ENGINE, SC_AGENT_ROLE, SC_AGENT_TOKEN, SC_BRIDGE_URL" in out
    posix = str(repo).replace(os.sep, "/")
    assert "grants (14):" in out and "deny (3):" in out  # the root, the screenshot folder, the schema folder, eleven tools
    assert "    mcp(shadow-cursor/list_files)" in out and "    mcp(shadow-cursor/search_files)" in out
    assert "    mcp(shadow-cursor/fetch_url)" in out and "read_url" not in out
    assert "    mcp(shadow-cursor/look)" in out and "    mcp(shadow-cursor/propose_elevation)" in out
    assert f"    read_file({posix}/.env)" in out and f"    read_file({posix}/private)" in out
    assert "command(" not in out and "write_file(" not in out and "mcp(shadow-cursor)" not in out
    # no value of any variable, and not the placeholder the profile was rendered with
    assert smoke.SHOW_PLACEHOLDER_TOKEN not in out and "SC_AGENT_TOKEN=" not in out and "http://127.0.0.1:<port>" not in out
    assert not os.path.exists(engine_config.profiles_dir)  # nothing written to the real profile


@pytest.mark.medium
def test_show_access_with_tools_starts_no_server_and_prints_no_token(setup, repo, monkeypatch, issued):
    never_built(monkeypatch)
    code, out, _ = go(setup, ["--show-access", "--engine", "agy", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and "roots (1):" in out and "[tools]" not in out and issued == []


@pytest.mark.medium
def test_show_command_for_claude_and_with_no_tools_shows_no_mcp_config(setup, repo, monkeypatch):
    never_built(monkeypatch)
    code, claude, _ = go(setup, ["--show-command", "--no-tools", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and "--mcp-config" not in claude and "MCP server" not in claude and "mcp__" not in claude
    code, plain_agy, _ = go(setup, ["--show-command", "--engine", "agy", "--no-tools", "--root", str(repo)],
                            factory=refuse_to_build)
    assert code == 0 and "MCP server" not in plain_agy and "mcp(" not in plain_agy and "grants (2):" in plain_agy


@pytest.mark.medium
def test_show_command_for_claude_with_tools_shows_mcp_config(setup, repo, monkeypatch):
    never_built(monkeypatch)
    code, claude, _ = go(setup, ["--show-command", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and "--mcp-config" in claude and "mcp__shadow-cursor__look" in claude


@pytest.mark.medium
def test_with_tools_the_run_serves_them_on_a_private_port_and_a_listing_comes_back(setup, repo, issued, servers, capsys):
    code, out, sessions = go(setup, ["--engine", "agy", "--root", str(repo), f"MCP_LIST {repo}"])
    assert code == 0
    [server] = servers
    port = int(server.url.rsplit(":", 1)[1])
    assert server.url.startswith("http://127.0.0.1:") and port not in (0, 32123)
    assert f"[tools] list_files, search_files, fetch_url, look, propose_elevation, create_artifact, update_artifact, list_artifacts, read_artifact, create_figure, update_figure (served on {server.url}, this run's own port)" in out
    assert out.index("[tools]") < out.index("[session]")  # the server is up before the session starts
    assert "[tool] list_files" in out  # the engine's stream reported the call
    [token] = issued
    assert sessions.built[0]._agent_token == token and sessions.built[0]._bridge_url == server.url
    assert "notes.txt" in out or "app.py" in out or "src" in out  # the listing came through the real MCP server
    assert ".env" not in out.replace(".envrc", "") and "SECRET=1" not in out and "private" not in out.split("[tool]")[1]


@pytest.mark.medium
def test_a_tools_refusal_is_a_denied_line_like_an_engines_own(setup, repo, issued):
    code, out, _ = go(setup, ["--engine", "agy", "--root", str(repo), f"MCP_LIST {ELSEWHERE}"])
    assert code == 0
    assert f"[DENIED] list_files: {ELSEWHERE}" in out
    assert "Nothing readable at that path" in out  # and the model got the reason as the tool's result


@pytest.mark.medium
def test_a_refused_fetch_url_is_printed_as_a_denied_line(setup, repo, issued):
    code, out, _ = go(setup, ["--engine", "agy", "--root", str(repo), "MCP_FETCH http://127.0.0.1:32123/"])
    assert code == 0
    assert "[DENIED] fetch_url: http://127.0.0.1:32123/" in out


@pytest.mark.medium
def test_no_token_is_in_any_output_of_a_run_with_tools(setup, repo, issued, capsys):
    code, out, sessions = go(setup, ["--engine", "agy", "--root", str(repo), f"MCP_LIST {repo}", f"MCP_LIST {ELSEWHERE}",
                                     "Explain eigenvalues", "ECHO what you were told"])
    assert code == 0 and issued
    seen = capsys.readouterr()
    for token in issued:
        for text in (out, seen.out, seen.err, repr(sessions.built[0]), " ".join(sessions.built[0]._command()),
                     Path(sessions.built[0].raw_stream_path).read_text(encoding="utf-8")):
            assert token not in text


@pytest.mark.medium
def test_the_server_and_the_service_stop_with_the_run_on_every_way_it_ends(setup, repo, monkeypatch, servers, issued, tmp_path):
    def stopped(server):
        # (the thread is gone and the listening socket is closed; the refused connection itself is
        # checked once, in the ToolServer test below: a refused connect takes seconds on Windows)
        assert all(not thread.is_alive() for thread in server.threads) and server.threads
        assert server._server is None and server._socket is None and server._thread is None
        assert server_threads() == []

    agy = ["--engine", "agy", "--root", str(repo)]
    code, out, _ = go(setup, [*agy, "ECHO one"])  # a normal end
    assert code == 0
    stopped(servers[-1])
    code, out, _ = go(setup, agy, stdin="ECHO one\n/quit\n")  # /quit
    assert code == 0
    stopped(servers[-1])
    code, out, _ = go(setup, ["--engine", "agy", "--root", str(tmp_path / "missing"), "hello"])  # a refused start
    assert code == 1 and "[refused]" in out
    stopped(servers[-1])
    code, out, _ = go(setup, agy, stdin=Stdin("ECHO one\n", interrupt_after=1))  # Ctrl+C
    assert code == 130
    stopped(servers[-1])

    def explode(*args, **kwargs):
        raise RuntimeError("the run failed in an unexpected way")

    monkeypatch.setattr(smoke, "_wait", explode)  # an error in the middle of the run
    with pytest.raises(RuntimeError):
        go(setup, [*agy, "ECHO one"])
    stopped(servers[-1])
    assert len(servers) == 5


@pytest.mark.medium
def test_the_server_thread_is_a_daemon_and_the_port_is_never_the_apps(setup, repo, servers):
    go(setup, ["--engine", "agy", "--root", str(repo), "ECHO one"])
    [server] = servers
    assert all(thread.daemon for thread in server.threads) and server.threads
    assert not server.url.endswith(":32123")


@pytest.mark.medium
def test_the_tools_token_is_closed_when_the_run_ends(setup, repo, issued, monkeypatch):
    seen = []
    real_shutdown = MiddlemanToolService.shutdown

    def spy(self):
        seen.append([self._sessions.copy()])
        real_shutdown(self)

    monkeypatch.setattr(MiddlemanToolService, "shutdown", spy)
    code, _, _ = go(setup, ["--engine", "agy", "--root", str(repo), "ECHO one"])
    assert code == 0 and len(issued) == 1
    assert seen == [[{}]]  # the host had closed the session's token before the service was shut down


@pytest.mark.medium
def test_no_tools_runs_exactly_as_mm1_did(setup, repo, monkeypatch, issued, capsys):
    never_built(monkeypatch)
    code, out, sessions = go(setup, ["--engine", "agy", "--no-tools", "--root", str(repo), "Explain eigenvalues"])
    assert code == 0 and "[tools]" not in out and issued == []
    session = sessions.built[0]
    assert session._agent_token is None and session.has_tools is False
    home = os.path.join(setup[1].profiles_dir, "middleman", "agy", smoke.smoke_instance())
    assert not os.path.exists(home)  # removed at the end, as in MM1


@pytest.mark.medium
def test_no_tools_leaves_no_mcp_config_in_the_sessions_profile(setup, repo):
    from src.engine_profiles import middleman_profile_dir

    code, _, sessions = go(setup, ["--engine", "agy", "--no-tools", "--root", str(repo), "ECHO one"])
    assert code == 0
    # (the fake sessions use the default profile instance, which the run doesn't remove)
    home = middleman_profile_dir(setup[1], "agy", sessions.built[0].instance)
    with open(os.path.join(home, ".gemini", "config", "mcp_config.json"), encoding="utf-8") as handle:
        assert json.load(handle) == {"mcpServers": {}}


@pytest.mark.medium
def test_with_tools_the_sessions_profile_holds_the_server_and_its_token_only_there(setup, repo, issued):
    from src.engine_profiles import middleman_profile_dir

    code, _, sessions = go(setup, ["--engine", "agy", "--root", str(repo), "ECHO one"])
    assert code == 0
    home = middleman_profile_dir(setup[1], "agy", sessions.built[0].instance)
    holders = [os.path.join(b, n) for b, _, names in os.walk(setup[1].profiles_dir) for n in names
               if issued[0].encode() in Path(b, n).read_bytes()]
    assert holders == [os.path.join(home, ".gemini", "config", "mcp_config.json")]


@pytest.mark.medium
def test_claude_with_no_tools_builds_no_service_and_no_server(setup, repo, monkeypatch, issued, capsys):
    never_built(monkeypatch)
    code, out, sessions = go(setup, ["--root", str(repo), "--no-tools", "Explain eigenvalues"])
    assert code == 0 and "[tools]" not in out and issued == []
    assert sessions.built[0]._agent_token is None and "--mcp-config" not in sessions.built[0]._command()


@pytest.mark.medium
def test_claude_with_tools_serves_look_on_a_private_port(setup, repo, issued, servers):
    code, out, sessions = go(setup, ["--root", str(repo), "Explain eigenvalues"])
    assert code == 0
    [server] = servers
    assert f"[tools] look, propose_elevation, create_artifact, update_artifact, list_artifacts, read_artifact, create_figure, update_figure (served on {server.url}, this run's own port)" in out
    assert "--mcp-config" in sessions.built[0]._command()
    [token] = issued
    assert sessions.built[0]._agent_token == token


@pytest.mark.medium
def test_a_server_that_does_not_come_up_stops_the_run_with_a_reason_and_runs_nothing(setup, repo, monkeypatch, issued):
    def refuse(self):
        raise SmokeError("the tools' server didn't come up within 10 seconds. Use --no-tools.", 1)

    monkeypatch.setattr(smoke.ToolServer, "start", refuse)
    code, out, _ = go(setup, ["--engine", "agy", "--root", str(repo), "hello"], factory=refuse_to_build)
    assert code == 1 and out.startswith("error: ") and "--no-tools" in out
    assert "[session]" not in out and issued == []


@pytest.mark.medium
def test_the_server_start_is_bounded_and_fails_closed(monkeypatch):
    import uvicorn

    service = MiddlemanToolService()
    try:
        # the server's thread ends at once: it never starts
        monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: None)
        server = smoke.ToolServer(service, wait_sec=5.0)
        with pytest.raises(SmokeError) as info:
            server.start()
        assert info.value.code == 1 and "--no-tools" in str(info.value) and server._socket is None
        server.stop()  # safe after a failed start, and twice

        # the server's thread lives but never says it started
        release = threading.Event()
        monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: release.wait(10))
        monkeypatch.setattr(smoke, "TOOL_SERVER_STOP_SEC", 0.3)
        server = smoke.ToolServer(service, wait_sec=0.4)
        started = time.monotonic()
        try:
            with pytest.raises(SmokeError, match="didn't come up within 0.4 seconds"):
                server.start()
            assert time.monotonic() - started < 3.0
        finally:
            release.set()
    finally:
        service.shutdown()


@pytest.mark.medium
def test_the_tool_server_serves_the_middleman_routes_only_for_its_service_and_stops_clean():
    service = MiddlemanToolService()
    server = smoke.ToolServer(service)
    url = server.start()
    try:
        host, port = url.removeprefix("http://").split(":")
        assert host == "127.0.0.1" and int(port) != 32123
        with pytest.raises(urllib.error.HTTPError) as info:
            urllib.request.urlopen(f"{url}/mm/tools", timeout=5)
        assert info.value.code == 401  # no token: refused by the middle-man's own route
        with pytest.raises(urllib.error.HTTPError) as info:
            urllib.request.urlopen(f"{url}/orch/tools", timeout=5)
        assert info.value.code == 503  # orchestration isn't part of this server
    finally:
        server.stop()
        service.shutdown()
    assert refuses_connection(url) and server_threads() == []
    server.stop()  # twice is safe


def test_the_session_factory_wrapper_gives_a_token_its_url_and_a_missing_one_nothing():
    calls = []

    def base(engine, access, events, **kwargs):
        calls.append((engine, kwargs))
        return "session"

    factory = smoke.with_tool_arguments(base, "http://127.0.0.1:41000")
    assert factory("agy", "access", "events") == "session"
    assert factory("agy", "access", "events", agent_token="t-1") == "session"
    assert calls == [("agy", {}), ("agy", {"agent_token": "t-1", "bridge_url": "http://127.0.0.1:41000"})]


@pytest.mark.medium
def test_the_default_factory_gets_the_bridge_url_through_the_wrapper(setup, repo, monkeypatch, servers):
    """With no session factory given, the host's default factory builds the session (here the fake-CLI
    one, through the monkeypatch the other profile tests use) and receives the token and the private URL."""
    from src.middleman import host as host_module
    from test_middleman_session import FakeAgyMiddleman

    received = []

    def fake_default(config, engine_config, instance="app"):
        def factory(engine, access, events, agent_token=None, bridge_url=None):
            received.append((agent_token is not None, bridge_url))
            return FakeAgyMiddleman(engine, access, events, config=config, engine_config=engine_config,
                                    instance=instance, agent_token=agent_token, bridge_url=bridge_url)

        return factory

    monkeypatch.setattr(host_module, "default_session_factory", fake_default)
    config, engine_config = setup
    out = io.StringIO()
    code = smoke.main(["--engine", "agy", "--root", str(repo), f"MCP_LIST {repo}"], stdin=Stdin(""), stdout=out,
                      config=config, engine_config=engine_config,
                      orchestration_config=OrchestrationConfig(target_repo=None), session_factory=None)
    assert code == 0 and received == [(True, servers[0].url)]
    assert "[tool] list_files" in out.getvalue()


@pytest.mark.medium
def test_python_dash_m_with_show_command_prints_the_tools_and_no_token(tmp_path, repo):
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "local"))
    result = subprocess.run(
        [sys.executable, "-m", "src.middleman.smoke", "--show-command", "--engine", "agy", "--root", str(repo)],
        capture_output=True, text=True, cwd=REPO_ROOT, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "MCP server (shadow-cursor)" in result.stdout and "mcp(shadow-cursor/list_files)" in result.stdout
    assert smoke.SHOW_PLACEHOLDER_TOKEN not in result.stdout + result.stderr


# ---- the review's fixes (#063 MM5a fix round) ------------------------------------------------------------------------


@pytest.mark.medium
def test_show_command_prints_the_runs_own_schema_folder_grant_not_the_scratch_render_folder(setup, repo):
    config, engine_config = setup
    code, out, _ = go(setup, ["--show-command", "--engine", "agy", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0
    assert "middleman-show-" not in out  # the scratch render folder
    home = os.path.join(engine_config.profiles_dir, "middleman", "agy", smoke.smoke_instance())
    schema = "read_file(" + os.path.join(home, ".gemini", "antigravity-cli", "mcp").replace(os.sep, "/") + ")"
    assert f"    {schema}" in out
    assert "    mcp(shadow-cursor/list_files)" in out and "grants (14):" in out and "deny (3):" in out
    assert smoke.SHOW_PLACEHOLDER_TOKEN not in out
    assert not os.path.exists(engine_config.profiles_dir)  # still nothing written to the real profile


@pytest.mark.medium
def test_the_docstring_promises_the_mcp_server_lines_to_show_command_only(setup, repo):
    doc = " ".join((smoke.__doc__ or "").split())
    assert "`--show-access` prints the roots and the denied paths only" in doc
    assert "`--show-command` and `--show-access` also print the MCP server" not in doc
    code, out, _ = go(setup, ["--show-access", "--engine", "agy", "--root", str(repo)], factory=refuse_to_build)
    assert code == 0 and "MCP server" not in out and "mcp(" not in out  # and the output says what the docstring says


@pytest.mark.medium
def test_a_refusal_by_a_tool_prints_the_single_reason_line(setup, repo, issued):
    code, out, _ = go(setup, ["--engine", "agy", "--root", str(repo), f"MCP_LIST {ELSEWHERE}"])
    assert code == 0 and f"[DENIED] list_files: {ELSEWHERE}" in out
    assert "Nothing readable at that path" in out


def test_printer_on_look_prints_look_and_look_refused(capsys):
    from src.pointing import ScreenCapture

    printer = smoke.Printer(smoke.Console(sys.stdout), MiddlemanConfig())
    cap = ScreenCapture(path="C:\\shot.jpg", image_width=1280, image_height=720,
                        monitor_left=0, monitor_top=0, monitor_width=1280, monitor_height=720)
    printer.on_look(None, cap, None)
    out = capsys.readouterr().out
    assert "[LOOK] 1280×720 C:\\shot.jpg" in out

    printer.on_look(None, None, "Camera disabled")
    out = capsys.readouterr().out
    assert "[LOOK REFUSED] Camera disabled" in out


def test_printer_on_elevation_prints_elevation_and_refusal(capsys):
    printer = smoke.Printer(smoke.Console(sys.stdout), MiddlemanConfig())

    # Successful proposal: start mode
    target_start = {"repo": "C:/repo/project-a", "live_run_id": None}
    printer.on_elevation(None, "Implement auth module", "Notes here", target_start, None)
    out = capsys.readouterr().out
    assert "[ELEVATION] start C:/repo/project-a: Implement auth module" in out

    # Successful proposal: add mode
    target_add = {"repo": "C:/repo/project-b", "live_run_id": "r-42"}
    printer.on_elevation(None, "Fix edge case in auth", "", target_add, None)
    out = capsys.readouterr().out
    assert "[ELEVATION] add C:/repo/project-b: Fix edge case in auth" in out

    # Refusal
    printer.on_elevation(None, None, None, None, "You already proposed one in this answer.")
    out = capsys.readouterr().out
    assert "[ELEVATION REFUSED] You already proposed one in this answer." in out


def test_printer_on_artifact_prints_artifact_and_refusal(capsys):
    printer = smoke.Printer(smoke.Console(sys.stdout), MiddlemanConfig())
    from types import SimpleNamespace

    record = SimpleNamespace(title="Design Doc", version=2, path="C:/path/v2.md")
    printer.on_artifact(None, record)
    out = capsys.readouterr().out
    assert "[ARTIFACT] Design Doc v2 C:/path/v2.md" in out

    printer.on_artifact(None, None, "Daily limit reached")
    out = capsys.readouterr().out
    assert "[ARTIFACT REFUSED] Daily limit reached" in out


def test_printer_on_figure_prints_figure_and_refusal(capsys):
    printer = smoke.Printer(smoke.Console(sys.stdout), MiddlemanConfig())
    from types import SimpleNamespace

    record = SimpleNamespace(title="Sine Curve", version=1, path="C:/path/v1.png", kind="figure")
    printer.on_artifact(None, record)
    out = capsys.readouterr().out
    assert "[FIGURE] Sine Curve v1 C:/path/v1.png" in out

    printer.on_figure(None, record)
    out = capsys.readouterr().out
    assert "[FIGURE] Sine Curve v1 C:/path/v1.png" in out

    printer.on_figure(None, None, "x: min must be less than max")
    out = capsys.readouterr().out
    assert "[FIGURE REFUSED] x: min must be less than max" in out



@pytest.mark.medium
def test_smoke_reports_temporary_artifacts_and_ledger(setup, repo):
    code, out, _ = go(setup, ["--root", str(repo), "Explain eigenvalues"])
    assert code == 0
    assert "[artifacts] folder:" in out and "ledger:" in out
    assert "middleman-smoke-" in out

