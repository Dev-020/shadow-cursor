"""
#063 MM1 step 3: `MiddlemanSession` (src/middleman/session.py) and `MiddlemanEvents`, against
tests/fake_middleman.py (Claude) and tests/fake_middleman_agy.py (AGY): the command line, the start
check, the payload, streamed text arriving once and in order, the context size on both engines,
compaction, denials, not signed in, exit and timeout, the raw stream file, and that a session built
with `run=None` runs every path without touching a run or the ledger.

No real claude or agy, no network, and every folder is a temp dir: profiles, workspace and streams.
Run: python -m pytest tests/test_middleman_session.py
"""

import base64
import json
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("orchestrator_on")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.cli_session import CliTurn, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG, MiddlemanConfig
from src.engine_profiles import AGENTS_LOGIN_COMMAND, claude_middleman_settings_path, middleman_profile_dir
from src.middleman import session as session_module
from src.middleman.access import DeniedPath, ReadAccess
from src.middleman.instructions import (
    MIDDLEMAN_INSTRUCTIONS_V0,
    agy_roots_line,
    middleman_instructions,
    middleman_pointing_paragraph,
    middleman_web_paragraph,
)
from src.middleman.session import (
    MIDDLEMAN_CLAUDE_TOOLS,
    MiddlemanEvents,
    MiddlemanSession,
    MiddlemanStartError,
    agy_context_tokens,
    claude_context_tokens,
)
from src.orchestration import ledger
from src.pointing import ScreenCapture

FAKE_MIDDLEMAN = os.path.join(os.path.dirname(__file__), "fake_middleman.py")
FAKE_MIDDLEMAN_AGY = os.path.join(os.path.dirname(__file__), "fake_middleman_agy.py")
FAKE_PI = os.path.join(os.path.dirname(__file__), "fake_pi.py")

NORMAL_PARTS = ["Hello from ", "the middle-man, ", "in three parts."]
NORMAL_TEXT = "".join(NORMAL_PARTS)
AGY_PARTS = ["Hello ", "from AGY, ", "done."]


class FakeClaudeMiddleman(MiddlemanSession):
    """The real command line, run by the fake: its flags are checked by the fake."""

    def _command(self):
        return [sys.executable, FAKE_MIDDLEMAN, *super()._command()[1:]]


class FakeAgyMiddleman(MiddlemanSession):
    def _command(self):
        return [sys.executable, FAKE_MIDDLEMAN_AGY, *super()._command()[1:]]


class FakePiMiddleman(MiddlemanSession):
    _launcher_tokens = 2

    def _command(self):
        return [sys.executable, FAKE_PI, *super()._command()[1:]]


class Recording(MiddlemanEvents):
    """Every call as (name, *args), with the calling thread, and a way to wait for one."""

    def __init__(self):
        self.calls = []
        self.threads = {}
        self.changed = threading.Condition()

    def _add(self, *call):
        with self.changed:
            self.calls.append(call)
            self.threads.setdefault(call[0], threading.get_ident())
            self.changed.notify_all()

    def on_started(self):
        self._add("on_started")

    def on_model_turn(self):
        self._add("on_model_turn")

    def on_tool_call(self, name):
        self._add("on_tool_call", name)

    def on_usage(self, tokens):
        self._add("on_usage", tokens)

    def on_turn_ended(self, text, error):
        self._add("on_turn_ended", text, error)

    def on_process_exit(self, reason):
        self._add("on_process_exit", reason)

    def on_stream_line(self, raw):
        self._add("on_stream_line", raw)

    def on_text(self, delta):
        self._add("on_text", delta)

    def on_context(self, tokens):
        self._add("on_context", tokens)

    def on_denial(self, tool, detail):
        self._add("on_denial", tool, detail)

    def on_status(self, text):
        self._add("on_status", text)

    def on_compacted(self, pre_tokens, post_tokens):
        self._add("on_compacted", pre_tokens, post_tokens)

    def on_not_logged_in(self, message):
        self._add("on_not_logged_in", message)

    def of(self, name):
        with self.changed:
            return [c[1:] for c in self.calls if c[0] == name]

    def names(self):
        with self.changed:
            return [c[0] for c in self.calls if c[0] != "on_stream_line"]

    def texts(self):
        return [c[0] for c in self.of("on_text")]

    def wait_for(self, name, count=1, timeout=15.0):
        deadline = time.time() + timeout
        with self.changed:
            while len([c for c in self.calls if c[0] == name]) < count:
                remaining = deadline - time.time()
                assert remaining > 0, f"timed out waiting for {count} {name}: {self.calls}"
                self.changed.wait(remaining)


@pytest.fixture(autouse=True)
def no_ledger(monkeypatch):
    """The middle-man has no run: nothing it does may reach the ledger."""
    def boom(*args, **kwargs):
        raise AssertionError("the middle-man's session reached the ledger")

    for name in ("append_event", "update_worker_telemetry", "notify", "append_message", "get_run", "get_worker"):
        if hasattr(ledger, name):
            monkeypatch.setattr(ledger, name, boom)


@pytest.fixture
def folders(tmp_path):
    repo = tmp_path / "work" / "repo"
    repo.mkdir(parents=True)
    (repo / "notes.txt").write_text("hello", encoding="utf-8")
    return repo


def make_access(repo: Path, *, roots=None) -> ReadAccess:
    return ReadAccess(
        roots=tuple(roots if roots is not None else [str(repo)]),
        denied=(DeniedPath(str(repo / ".env"), False), DeniedPath(str(repo / "secrets"), True)),
    )


def make(tmp_path, repo, *, engine="claude", cls=None, access=None, events=None, instance=None,
         **config_overrides):
    config = MiddlemanConfig(
        workspace_dir=str(tmp_path / "mm" / "workspace"),
        streams_dir=str(tmp_path / "mm" / "streams"),
        read_roots=(),
        **{"turn_timeout_sec": 30.0, **config_overrides},
    )
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"),
                            workspace_dir=str(tmp_path / "agy-captures"))
    if cls is None:
        if engine == "claude":
            cls = FakeClaudeMiddleman
        elif engine == "pi":
            cls = FakePiMiddleman
        else:
            cls = FakeAgyMiddleman
    events = events or Recording()
    extra = {} if instance is None else {"instance": instance}
    session = cls(engine, access or make_access(repo), events, config=config, engine_config=engine_config,
                  signals=EngineSignals(), **extra)
    return session, events


def start_and_wait(session, events):
    session.start()
    events.wait_for("on_started")


def ask(session, events, prompt, *, capture=None, ended=None):
    """Submits one prompt (starting the session if needed) and waits for that turn to end."""
    before = len(events.of("on_turn_ended")) if ended is None else ended
    if not events.of("on_started"):
        start_and_wait(session, events)
    assert session.submit(TurnContext(prompt=prompt, capture=capture)) is True
    events.wait_for("on_turn_ended", before + 1)
    return events.of("on_turn_ended")[before]


@pytest.fixture
def capture_file(tmp_path):
    path = tmp_path / "shot.jpg"
    path.write_bytes(b"\xff\xd8\xff\xe0 pretend jpeg bytes")
    return ScreenCapture(str(path), 1280, 800, 0, 0, 1920, 1200)


# ---- the context helpers ---------------------------------------------------------------------


def test_claude_context_is_the_last_iteration():
    usage = {"input_tokens": 12, "cache_creation_input_tokens": 400, "cache_read_input_tokens": 19000,
             "output_tokens": 110,
             "iterations": [{"input_tokens": 1, "output_tokens": 2},
                            {"input_tokens": 5, "cache_creation_input_tokens": 200,
                             "cache_read_input_tokens": 9500, "output_tokens": 55}]}
    assert claude_context_tokens(usage) == 5 + 200 + 9500 + 55


def test_claude_context_without_iterations_is_the_usage_sum():
    usage = {"input_tokens": 12, "cache_creation_input_tokens": 400, "cache_read_input_tokens": 19000,
             "output_tokens": 110}
    assert claude_context_tokens(usage) == 12 + 400 + 19000 + 110
    assert claude_context_tokens({**usage, "iterations": []}) == 12 + 400 + 19000 + 110
    assert claude_context_tokens({**usage, "iterations": ["junk"]}) == 12 + 400 + 19000 + 110


def test_claude_context_is_none_without_usage():
    for usage in (None, {}, "x", {"input_tokens": 0}, {"iterations": [{}]}):
        assert claude_context_tokens(usage) is None


def test_agy_context_is_input_cache_read_and_output():
    assert agy_context_tokens({"input_tokens": 2000, "cache_read_tokens": 9000, "output_tokens": 40,
                               "thinking_tokens": 5}) == 11040
    assert agy_context_tokens({"input_tokens": 7}) == 7
    for usage in (None, {}, {"thinking_tokens": 5}):
        assert agy_context_tokens(usage) is None


# ---- the instructions --------------------------------------------------------------------------


def test_the_instructions_are_short_and_say_what_they_must():
    text = MIDDLEMAN_INSTRUCTIONS_V0
    assert 50 < len(text.split()) < 250
    for needle in ("Markdown", "$...$", "$$...$$", "read files, list folders and search them", "refused"):
        assert needle in text
    assert "[POINT" not in text and "[CARD" not in text  # no reply tags yet (MM5)
    assert "Glob" not in text and "Grep" not in text  # engine-neutral: AGY's tools are named differently


def test_the_instructions_say_it_writes_its_own_documents_and_figures_on_both_engines():
    sentence = ("You can't run commands or change the user's files. "
                "The only things you write are your own documents and figures, with the tools for them.")
    for eng in ("claude", "agy"):
        text = middleman_instructions(eng)
        assert sentence in text
        assert "change files or" not in text


def test_claude_system_prompt_contains_web_paragraph():
    from src.middleman.instructions import middleman_web_paragraph
    prompt = middleman_instructions("claude")
    web = middleman_web_paragraph("claude")
    assert web in prompt
    assert prompt.endswith(web)
    assert "WebSearch" in prompt and "WebFetch" in prompt


@pytest.mark.medium
def test_pi_system_prompt_has_its_web_paragraph_and_no_doubled_blank_line(tmp_path):
    from src.middleman.instructions import pi_system_prompt, middleman_web_paragraph
    prompt = pi_system_prompt([str(tmp_path)])
    assert "WebSearch" not in prompt and "WebFetch" not in prompt
    web = middleman_web_paragraph("pi")
    assert web == (
        "You can search the web with `web_search` and read a page with `fetch_url` "
        "when a question needs current or outside information. Say which pages you used."
    )
    assert web in prompt
    assert prompt.index(web) < prompt.index("The app's tools are the only tools")
    assert "\n\n\n" not in prompt


# ---- the command line ------------------------------------------------------------------------


@pytest.mark.medium
def test_the_claude_command_line_is_exactly_this(tmp_path, folders):
    other = tmp_path / "work" / "docs"
    other.mkdir()
    session, _ = make(tmp_path, folders, access=make_access(folders, roots=[str(folders), str(other)]),
                      cls=MiddlemanSession)
    assert session._command() == [
        "claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--model", "claude-opus-5-5", "--effort", "high",
        "--restricted",
        "--tools", "Read,Glob,Grep,WebSearch,WebFetch",
        "--settings", claude_middleman_settings_path(session.config),
        "--permission-prompts", "none",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--include-partial-messages",
        "--system-prompt", middleman_instructions("claude"),
        "--add-dir", str(folders),
        "--add-dir", str(other),
    ]
    assert MIDDLEMAN_CLAUDE_TOOLS == ("Read", "Glob", "Grep", "WebSearch", "WebFetch")


@pytest.mark.medium
def test_no_flag_carries_a_write_edit_or_shell_tool(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    command = session._command()
    system_prompt = command.index("--system-prompt") + 1
    flags = [part for i, part in enumerate(command) if i != system_prompt and part.startswith("--")]
    for flag in flags:
        assert flag.lower() not in ("--allowedtools", "--allowed-tools", "--dangerously-skip-permissions",
                                    "--mcp-config", "--max-turns", "--resume", "--continue")
    tools = command[command.index("--tools") + 1].split(",")
    assert set(tools) == {"Read", "Glob", "Grep", "WebSearch", "WebFetch"}
    for forbidden in ("Bash", "Edit", "Write", "PowerShell", "NotebookEdit", "Task"):
        assert forbidden not in tools
        assert not any(forbidden in part for i, part in enumerate(command) if i != system_prompt)


@pytest.mark.medium
def test_the_agy_command_line_is_exactly_this(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession)
    assert session._command() == [
        "agy.exe", "--input-format", "stream-json", "--output-format", "stream-json",
        "--model", "gemini-helium-medium",
    ]


@pytest.mark.medium
def test_the_model_and_effort_come_from_the_middleman_config(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession, claude_model="claude-opus-5-5",
                      claude_effort="medium", agy_model="gemini-3.8-flash-low")
    assert (session.model, session.effort) == ("claude-opus-5-5", "medium")
    command = session._command()
    assert command[command.index("--model") + 1] == "claude-opus-5-5"
    assert command[command.index("--effort") + 1] == "medium"
    agy, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession, agy_model="gemini-3.8-flash-low")
    assert (agy.model, agy.effort) == ("gemini-3.8-flash-low", None)
    assert agy._command()[-1] == "gemini-3.8-flash-low"


@pytest.mark.medium
def test_an_unknown_engine_is_refused(tmp_path, folders):
    with pytest.raises(ValueError, match="hermes"):
        MiddlemanSession("hermes", make_access(folders), Recording(), config=MiddlemanConfig(), signals=EngineSignals())


# ---- the start check ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_start_check_passes_for_the_real_command_line(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    session._start_check()


@pytest.mark.medium
@pytest.mark.parametrize("tools", ["Read,Glob,Grep,WebSearch,WebFetch,Bash", "Read,Glob,Grep", "Read,Glob", "Bash", "Read,Glob,Grep,Write", "", "Grep,Glob,Read"])
def test_the_start_check_refuses_any_other_tools(tmp_path, folders, tools):
    class Wrong(FakeClaudeMiddleman):
        def _command(self):
            command = super()._command()
            command[command.index("--tools") + 1] = tools
            return command

    session, events = make(tmp_path, folders, cls=Wrong)
    with pytest.raises(MiddlemanStartError, match="start check"):
        session.start()
    assert session.pid() is None and session.proc is None
    assert events.names() == []
    assert not os.path.exists(claude_middleman_settings_path(session.config))  # refused before any profile write


@pytest.mark.medium
def test_the_start_check_refuses_a_second_or_missing_tools_flag(tmp_path, folders):
    class Doubled(FakeClaudeMiddleman):
        def _command(self):
            return [*super()._command(), "--tools", "Bash"]

    class Missing(FakeClaudeMiddleman):
        def _command(self):
            command = super()._command()
            i = command.index("--tools")
            return command[:i] + command[i + 2:]

    for cls in (Doubled, Missing):
        session, _ = make(tmp_path, folders, cls=cls)
        with pytest.raises(MiddlemanStartError):
            session.start()
        assert session.proc is None


@pytest.mark.medium
def test_a_path_the_rules_cannot_carry_refuses_the_start_naming_it(tmp_path, folders):
    weird = tmp_path / "work" / "we*ird"
    session, events = make(tmp_path, folders, access=make_access(folders, roots=[str(weird)]))
    with pytest.raises(MiddlemanStartError) as info:
        session.start()
    assert "we*ird" in str(info.value)
    assert session.proc is None and events.names() == []
    agy, _ = make(tmp_path, folders, engine="agy", access=make_access(folders, roots=[str(weird)]))
    with pytest.raises(MiddlemanStartError, match=r"we\*ird"):
        agy.start()


# ---- the working folder, the profile and the environment ---------------------------------------


@pytest.mark.medium
def test_the_working_folder_is_created_and_stays_empty(tmp_path, folders):
    session, events = make(tmp_path, folders)
    assert session._workspace_dir() == str(tmp_path / "mm" / "workspace")
    try:
        ask(session, events, "hello")
    finally:
        session.stop()
    assert os.listdir(session._workspace_dir()) == []


@pytest.mark.medium
def test_the_profile_is_written_at_start_and_the_environment_is_the_middlemans(tmp_path, folders):
    session, events = make(tmp_path, folders)
    env = session._prepare_environment()
    settings = json.loads(Path(claude_middleman_settings_path(session.config)).read_text(encoding="utf-8"))
    assert settings["permissions"]["defaultMode"] == "dontAsk"
    assert settings["autoMemoryEnabled"] is False and "hooks" not in settings
    assert env["CLAUDE_CONFIG_DIR"] == session.config.agents_claude_profile_dir
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert os.listdir(session.config.agents_claude_profile_dir) == []  # the shared login is never written to


@pytest.mark.medium
def test_the_sessions_profile_folder_is_its_instances(tmp_path, folders):
    """Finding F13: the app's session and the smoke tool's must not share a profile folder."""
    app, _ = make(tmp_path, folders)
    smoke, _ = make(tmp_path, folders, instance="smoke-77")
    assert app.instance == "app" and smoke.instance == "smoke-77"
    assert claude_middleman_settings_path(app.config) in app._command()
    assert claude_middleman_settings_path(smoke.config, "smoke-77") in smoke._command()
    assert claude_middleman_settings_path(app.config) not in smoke._command()
    app._prepare_environment()
    other_access = make_access(folders, roots=[str(folders.parent / "docs")])
    smoke_other, _ = make(tmp_path, folders, instance="smoke-77", access=other_access)
    smoke_other._prepare_environment()
    from_app = json.loads(Path(claude_middleman_settings_path(app.config)).read_text(encoding="utf-8"))
    from_smoke = json.loads(Path(claude_middleman_settings_path(app.config, "smoke-77")).read_text(encoding="utf-8"))
    assert from_app != from_smoke  # neither overwrote the other
    agy_app, _ = make(tmp_path, folders, engine="agy")
    agy_smoke, _ = make(tmp_path, folders, engine="agy", instance="smoke-77")
    assert agy_app._prepare_environment()["USERPROFILE"] == middleman_profile_dir(agy_app.config, "agy", "app")
    assert agy_smoke._prepare_environment()["USERPROFILE"] == middleman_profile_dir(agy_app.config, "agy", "smoke-77")


@pytest.mark.medium
def test_a_bad_instance_name_refuses_the_session_before_anything_is_built(tmp_path, folders):
    for bad in ("", "a/b", "..", "has space"):
        with pytest.raises(ValueError, match="instance"):
            make(tmp_path, folders, instance=bad)


@pytest.mark.medium
def test_the_agy_profile_is_written_with_its_deny_rules(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    env = session._prepare_environment()
    home = middleman_profile_dir(session.config, "agy")
    assert env["USERPROFILE"] == home
    settings = json.loads((Path(home) / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"]["deny"] == [
        f"read_file({str(folders / '.env').replace(os.sep, '/')})",
        f"read_file({str(folders / 'secrets').replace(os.sep, '/')})",
    ]
    assert not any(s.startswith(("command(", "write_file(")) for s in settings["permissions"]["allow"])


# ---- the payload -------------------------------------------------------------------------------


def turn(prompt, capture=None):
    return CliTurn(context=TurnContext(prompt=prompt, capture=capture))


@pytest.mark.medium
def test_the_claude_payload_without_a_capture_is_the_text_alone(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    payload = session._payload(turn("Why is the sky blue?"))
    assert payload == {"type": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": "Why is the sky blue?"}]}}
    assert "POINT" not in json.dumps(payload)


@pytest.mark.medium
def test_the_claude_payload_with_a_capture_is_the_image_then_the_text(tmp_path, folders, capture_file):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    content = session._payload(turn("What is this?", capture_file))["message"]["content"]
    assert [block["type"] for block in content] == ["image", "text"]
    assert content[0]["source"] == {
        "type": "base64", "media_type": "image/jpeg",
        "data": base64.standard_b64encode(Path(capture_file.path).read_bytes()).decode("ascii")}
    assert content[1] == {
        "type": "text",
        "text": f"Screenshot size: {capture_file.image_width}x{capture_file.image_height} pixels.\n\nWhat is this?",
    }


@pytest.mark.medium
def test_an_unreadable_capture_is_left_out_and_said(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    missing = ScreenCapture(str(tmp_path / "gone.jpg"), 10, 10, 0, 0, 10, 10)
    content = session._payload(turn("What is this?", missing))["message"]["content"]
    assert len(content) == 1 and content[0]["type"] == "text"
    assert "couldn't be attached" in content[0]["text"] and content[0]["text"].endswith("What is this?")


@pytest.mark.medium
def test_the_agy_payload_is_the_text_with_the_instructions_on_the_first_turn_only(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession)
    first = session._payload(turn("First question"))
    roots = agy_roots_line(session.access.roots)  # AGY's first turn also names its folders (MM4)
    web = middleman_web_paragraph("agy")
    assert first == {"event": "user", "message": {
        "role": "user", "content": MIDDLEMAN_INSTRUCTIONS_V0.strip() + "\n\n" + middleman_pointing_paragraph("agy") + "\n\n" + roots + "\n\n" + web + "\n\nFirst question"}}
    second = session._payload(turn("Second question"))
    assert second == {"event": "user", "message": {"role": "user", "content": "Second question"}}


@pytest.mark.medium
def test_the_agy_payload_with_a_capture_names_its_path(tmp_path, folders, capture_file):
    session, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession)
    session._payload(turn("warm up"))
    content = session._payload(turn("What is this?", capture_file))["message"]["content"]
    assert content == f"Screenshot taken when the user asked: {capture_file.path}\n\nWhat is this?"
    assert "POINT" not in content


# ---- Claude, end to end ------------------------------------------------------------------------


@pytest.mark.medium
def test_claude_answers_with_the_text_streamed_once_and_in_order(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, error = ask(session, events, "Explain eigenvalues")
    finally:
        session.stop()
    assert (text, error) == (NORMAL_TEXT, None)
    assert events.texts() == NORMAL_PARTS  # the deltas, and the whole assistant message not again
    assert events.of("on_started") == [()]
    names = events.names()
    assert names.index("on_text") < names.index("on_context") < names.index("on_turn_ended")
    assert events.of("on_denial") == [] and events.of("on_not_logged_in") == []


@pytest.mark.medium
def test_claude_events_arrive_on_the_sessions_threads_not_the_callers(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        ask(session, events, "hello")
    finally:
        session.stop()
    main = threading.get_ident()
    assert all(events.threads[name] != main for name in ("on_started", "on_text", "on_context", "on_turn_ended"))


@pytest.mark.medium
def test_a_claude_text_with_no_deltas_before_it_arrives_once(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, _ = ask(session, events, "NO_DELTAS please")
    finally:
        session.stop()
    assert text == NORMAL_TEXT and events.texts() == [NORMAL_TEXT]


@pytest.mark.medium
def test_deltas_then_a_tool_then_deltas_arrive_once_and_in_order(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, _ = ask(session, events, "TWO_MESSAGES please")
    finally:
        session.stop()
    assert text == "Let me look. It says hello."
    assert events.texts() == ["Let me ", "look.", "It says ", "hello."]
    assert events.of("on_tool_call") == [("Read",)]


@pytest.mark.medium
def test_a_streamed_message_split_into_two_assistant_events_arrives_once(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        ask(session, events, "SPLIT please")
    finally:
        session.stop()
    assert events.texts() == NORMAL_PARTS


@pytest.mark.medium
def test_deltas_with_no_message_ids_still_arrive_once(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, _ = ask(session, events, "NO_IDS please")
    finally:
        session.stop()
    assert text == NORMAL_TEXT and events.texts() == NORMAL_PARTS


@pytest.mark.medium
def test_the_next_turn_after_a_no_delta_turn_streams_normally(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        ask(session, events, "NO_DELTAS please")
        ask(session, events, "a normal question")
    finally:
        session.stop()
    assert events.texts() == [NORMAL_TEXT, *NORMAL_PARTS]


@pytest.mark.medium
def test_claude_context_size_is_the_last_iteration(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        ask(session, events, "hello")
        ask(session, events, "hello again")
    finally:
        session.stop()
    # 5 + 200 + 9,500 + 55; the totals in `usage` (19,522) are cumulative and not used
    assert events.of("on_context") == [(9760,), (9760,)]


@pytest.mark.medium
def test_claude_context_size_without_iterations_is_the_usage_sum(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        ask(session, events, "NO_ITERATIONS")
    finally:
        session.stop()
    assert events.of("on_context") == [(12 + 400 + 19000 + 110,)]


@pytest.mark.medium
def test_claude_compaction_is_reported_before_the_answer(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, _ = ask(session, events, "COMPACT now")
    finally:
        session.stop()
    assert text == NORMAL_TEXT
    assert events.of("on_status") == [("compacting",)]  # the closing `status: null` isn't a status
    assert events.of("on_compacted") == [(195223, 50204)]
    names = events.names()
    assert names.index("on_status") < names.index("on_compacted") < names.index("on_text")


@pytest.mark.medium
def test_a_refused_read_reaches_on_denial(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, error = ask(session, events, "READ_DENIED please")
    finally:
        session.stop()
    assert (text, error) == ("I can't read that file.", None)
    assert events.of("on_denial") == [("Read", "C:/outside/secret.txt")]
    assert events.of("on_tool_call") == [("Read",)]


@pytest.mark.medium
def test_not_signed_in_reaches_on_not_logged_in_naming_the_login_command(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, error = ask(session, events, "NOT_LOGGED_IN")
    finally:
        session.stop()
    assert text is None and error.lower().startswith("not logged in")
    [(message,)] = events.of("on_not_logged_in")
    assert AGENTS_LOGIN_COMMAND in message


@pytest.mark.medium
def test_an_image_block_reaches_the_model(tmp_path, folders, capture_file):
    session, events = make(tmp_path, folders)
    try:
        text, error = ask(session, events, "What is in this image?", capture=capture_file)
    finally:
        session.stop()
    assert (text, error) == ("IMAGE_SEEN", None)
    assert events.texts() == ["IMAGE_", "SEEN"]


@pytest.mark.medium
def test_the_payload_reaches_the_cli_as_blocks(tmp_path, folders, capture_file):
    session, events = make(tmp_path, folders)
    try:
        without, _ = ask(session, events, "ECHO one")
        text, _ = ask(session, events, "ECHO two", capture=capture_file)
    finally:
        session.stop()
    assert without == "blocks=text; text=ECHO one"
    assert text == "IMAGE_SEEN"  # an image block always answers IMAGE_SEEN in the fake


@pytest.mark.medium
def test_prompts_queue_and_are_answered_in_order(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        start_and_wait(session, events)
        for prompt in ("ECHO one", "ECHO two", "ECHO three"):
            assert session.submit(TurnContext(prompt=prompt)) is True
        events.wait_for("on_turn_ended", 3)
    finally:
        session.stop()
    assert [call[0] for call in events.of("on_turn_ended")] == [
        "blocks=text; text=ECHO one", "blocks=text; text=ECHO two", "blocks=text; text=ECHO three"]


@pytest.mark.medium
def test_a_prompt_sent_before_the_session_is_ready_is_answered(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        session.start()
        assert session.submit(TurnContext(prompt="hello")) is True
        events.wait_for("on_turn_ended")
    finally:
        session.stop()
    assert events.of("on_turn_ended") == [(NORMAL_TEXT, None)]


# ---- exit, timeout, no restart -----------------------------------------------------------------


@pytest.mark.medium
def test_an_exit_ends_the_session_with_one_on_process_exit_and_no_restart(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        start_and_wait(session, events)
        assert session.submit(TurnContext(prompt="EXIT now")) is True
        events.wait_for("on_process_exit")
        time.sleep(0.3)
        assert events.of("on_process_exit") == [("exit",)]
        assert session.pid() is None
        assert session.submit(TurnContext(prompt="again")) is False  # never restarts
        time.sleep(0.3)
    finally:
        session.stop()
    assert events.of("on_process_exit") == [("exit",)]
    assert events.of("on_started") == [()] and events.of("on_turn_ended") == []
    assert session.pid() is None


@pytest.mark.medium
def test_a_timeout_ends_the_session_with_one_on_process_exit_and_no_restart(tmp_path, folders):
    session, events = make(tmp_path, folders, turn_timeout_sec=1.0)
    try:
        start_and_wait(session, events)
        assert session.submit(TurnContext(prompt="HANG now")) is True
        events.wait_for("on_process_exit", timeout=10)
        time.sleep(0.3)
        assert events.of("on_process_exit") == [("timeout",)]
        assert session.pid() is None
        assert session.submit(TurnContext(prompt="again")) is False
    finally:
        session.stop()
    assert events.of("on_process_exit") == [("timeout",)] and events.of("on_started") == [()]


@pytest.mark.medium
def test_no_event_follows_an_explicit_stop(tmp_path, folders):
    session, events = make(tmp_path, folders)
    start_and_wait(session, events)
    assert session.submit(TurnContext(prompt="HANG now")) is True
    session.stop()
    time.sleep(0.5)
    assert events.of("on_process_exit") == [] and events.of("on_turn_ended") == []
    assert session.submit(TurnContext(prompt="again")) is False
    with pytest.raises(MiddlemanStartError):
        session.start()


@pytest.mark.medium
def test_a_handler_that_raises_never_stops_the_session(tmp_path, folders):
    class Broken(Recording):
        def on_text(self, delta):
            raise RuntimeError("a listener bug")

        def on_context(self, tokens):
            raise RuntimeError("a listener bug")

    session, events = make(tmp_path, folders, events=Broken())
    try:
        text, error = ask(session, events, "hello")
        assert (text, error) == (NORMAL_TEXT, None)
        assert ask(session, events, "hello again") == (NORMAL_TEXT, None)
    finally:
        session.stop()


# ---- AGY, end to end ---------------------------------------------------------------------------


@pytest.mark.medium
def test_agy_answers_with_the_text_streamed_in_order(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        text, error = ask(session, events, "Explain eigenvalues")
    finally:
        session.stop()
    assert (text, error) == ("".join(AGY_PARTS), None)
    assert events.texts() == AGY_PARTS
    assert events.of("on_tool_call") == [("list_dir",)]
    assert events.of("on_started") == [()]


@pytest.mark.medium
def test_agy_context_size_is_the_last_done_response_step_not_the_cumulative_usage(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        ask(session, events, "hello")
        ask(session, events, "hello again")
    finally:
        session.stop()
    # 2,000 + 9,000 + 40 from the last DONE agent_response; result.usage (3 x 99,999) isn't used
    assert events.of("on_context") == [(11040,), (11040,)]


@pytest.mark.medium
def test_agy_gets_the_instructions_on_the_first_turn_only(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        first, _ = ask(session, events, "ECHO one")
        second, _ = ask(session, events, "ECHO two")
    finally:
        session.stop()
    web = middleman_web_paragraph("agy")
    assert first == MIDDLEMAN_INSTRUCTIONS_V0.strip() + "\n\n" + middleman_pointing_paragraph("agy") + "\n\n" + agy_roots_line(session.access.roots) + "\n\n" + web + "\n\nECHO one"
    assert second == "ECHO two"


@pytest.mark.medium
def test_an_agy_read_refused_by_a_deny_rule_reaches_on_denial(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        text, error = ask(session, events, "READ_DENIED please")
    finally:
        session.stop()
    assert (text, error) == ("I can't read that file.", None)
    [(tool, detail)] = events.of("on_denial")
    assert tool == "read_file" and detail.startswith("Permission denied for read_file(")


@pytest.mark.medium
def test_agy_exit_and_timeout_end_the_session_without_a_restart(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        start_and_wait(session, events)
        session.submit(TurnContext(prompt="EXIT now"))
        events.wait_for("on_process_exit")
        time.sleep(0.3)
        assert events.of("on_process_exit") == [("exit",)]
        assert session.submit(TurnContext(prompt="again")) is False
    finally:
        session.stop()
    timed, timed_events = make(tmp_path, folders, engine="agy", turn_timeout_sec=1.0)
    try:
        start_and_wait(timed, timed_events)
        timed.submit(TurnContext(prompt="HANG now"))
        timed_events.wait_for("on_process_exit", timeout=10)
        time.sleep(0.3)
        assert timed_events.of("on_process_exit") == [("timeout",)]
        assert timed.submit(TurnContext(prompt="again")) is False
    finally:
        timed.stop()


# ---- the raw stream ----------------------------------------------------------------------------


def read_stream(session):
    return Path(session.raw_stream_path).read_text(encoding="utf-8").splitlines()


@pytest.mark.medium
def test_the_raw_stream_has_a_header_then_every_stdout_line(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        ask(session, events, "hello")
    finally:
        session.stop()
    assert os.path.dirname(session.raw_stream_path) == str(tmp_path / "mm" / "streams")
    assert os.path.basename(session.raw_stream_path) == f"{session.session_id}.jsonl"
    lines = read_stream(session)
    header = json.loads(lines[0])
    assert header["type"] == "shadow_cursor_session" and header["agent"] == "middleman"
    assert (header["engine"], header["model"], header["effort"]) == ("claude", "claude-opus-5-5", "high")
    assert header["started_at"] and header["session_id"] == session.session_id
    types = [json.loads(line).get("type") for line in lines[1:]]
    assert types[0] == "system" and "stream_event" in types and types[-2:] == ["assistant", "result"]
    assert len(lines) - 1 == len(events.of("on_stream_line"))  # the same lines the events saw


@pytest.mark.medium
def test_the_header_names_agy_and_has_no_secret(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        ask(session, events, "hello")
    finally:
        session.stop()
    header = json.loads(read_stream(session)[0])
    assert (header["engine"], header["model"], header["effort"]) == ("agy", "gemini-helium-medium", None)
    assert set(header) == {"type", "agent", "session_id", "engine", "model", "effort", "started_at"}
    assert [json.loads(line).get("event") for line in read_stream(session)[1:]][0] == "init"


@pytest.mark.medium
def test_two_sessions_write_two_files(tmp_path, folders):
    first, first_events = make(tmp_path, folders)
    second, second_events = make(tmp_path, folders)
    try:
        ask(first, first_events, "hello")
        ask(second, second_events, "hello")
    finally:
        first.stop()
        second.stop()
    assert first.raw_stream_path != second.raw_stream_path
    assert len(os.listdir(tmp_path / "mm" / "streams")) == 2


@pytest.mark.medium
def test_a_raw_stream_that_cannot_be_written_never_stops_the_session(tmp_path, folders):
    streams = tmp_path / "mm" / "streams"
    streams.parent.mkdir(parents=True, exist_ok=True)
    streams.write_text("a file where the folder should be", encoding="utf-8")
    session, events = make(tmp_path, folders)
    try:
        assert ask(session, events, "hello") == (NORMAL_TEXT, None)
    finally:
        session.stop()
    assert not os.path.exists(session.raw_stream_path)


class RealFolderTrap:
    """Watches the folder the test treats as the real `%LOCALAPPDATA%\\ShadowCursor`: every open,
    create, rename, delete or listing of a path under it, by anything in this process, is recorded.
    (It observes the folder itself, so a session that writes there fails a test that uses it,
    whatever the session's configured paths say.)"""

    def __init__(self, folder):
        self.folder = os.path.normcase(os.path.abspath(folder))
        self.hits = []

    def _under(self, path):
        if isinstance(path, int) or path is None:  # a file descriptor, or no path
            return False
        try:
            full = os.path.normcase(os.path.abspath(os.fsdecode(os.fspath(path))))
        except (TypeError, ValueError):
            return False
        return full == self.folder or full.startswith(self.folder + os.sep)

    def install(self, monkeypatch):
        import builtins
        import io
        import shutil

        trap = self

        def watch(owner, name, paths=1):
            original = getattr(owner, name)

            def wrapper(*args, **kwargs):
                for path in args[:paths]:
                    if trap._under(path):
                        trap.hits.append((name, os.fspath(path)))
                return original(*args, **kwargs)

            monkeypatch.setattr(owner, name, wrapper)

        for owner, name, paths in ((builtins, "open", 1), (io, "open", 1), (os, "open", 1),
                                   (os, "makedirs", 1), (os, "mkdir", 1), (os, "replace", 2), (os, "rename", 2),
                                   (os, "remove", 1), (os, "unlink", 1), (os, "scandir", 1), (os, "listdir", 1),
                                   (shutil, "rmtree", 1)):
            watch(owner, name, paths)
        return self


def run_a_session_and_collect_hits_under(real_folder, tmp_path, folders):
    """A turn through the fake CLI, with every touch of `real_folder` recorded; returns the hits."""
    trap = RealFolderTrap(real_folder)
    monkeypatch = pytest.MonkeyPatch()
    try:
        session, events = make(tmp_path, folders)
        trap.install(monkeypatch)
        try:
            ask(session, events, "hello")
        finally:
            session.stop()
    finally:
        monkeypatch.undo()
    return trap.hits, session


@pytest.mark.medium
def test_nothing_is_written_under_the_real_local_app_data(tmp_path, folders):
    from conftest import REAL_LOCALAPPDATA

    if not REAL_LOCALAPPDATA:
        pytest.skip("no real %LOCALAPPDATA% to watch")
    real = os.path.join(REAL_LOCALAPPDATA, "ShadowCursor")
    hits, session = run_a_session_and_collect_hits_under(real, tmp_path, folders)
    assert hits == [], f"the session touched the real app data folder: {hits}"
    # and its own folders are all elsewhere
    paths = [session.raw_stream_path, session._workspace_dir(), claude_middleman_settings_path(session.config),
             session.config.agents_claude_profile_dir]
    for path in paths:
        assert not os.path.normcase(os.path.abspath(path)).startswith(os.path.normcase(os.path.abspath(real)))


@pytest.mark.medium
def test_the_real_folder_check_fails_for_a_session_that_does_write_there(tmp_path, folders, monkeypatch):
    """Finding 11: the check above must be able to fail. Here the folder it watches is a stand-in
    for the real one, and the session is made to write a file under it, which is caught."""
    stand_in = tmp_path / "pretend-real" / "ShadowCursor"
    original = MiddlemanSession._open_raw_stream

    def leaky(session):
        (stand_in / "middleman").mkdir(parents=True, exist_ok=True)
        (stand_in / "middleman" / "leak.txt").write_text("written under the real folder", encoding="utf-8")
        return original(session)

    monkeypatch.setattr(MiddlemanSession, "_open_raw_stream", leaky)
    hits, _ = run_a_session_and_collect_hits_under(str(stand_in), tmp_path, folders)
    assert ("open", str(stand_in / "middleman" / "leak.txt")) in hits, hits


@pytest.mark.medium
def test_the_real_folder_check_sees_a_read_a_listing_and_a_rename_too(tmp_path):
    watched = tmp_path / "ShadowCursor"
    watched.mkdir()
    (watched / "a.txt").write_text("x", encoding="utf-8")
    trap = RealFolderTrap(str(watched))
    monkeypatch = pytest.MonkeyPatch()
    try:
        trap.install(monkeypatch)
        open(watched / "a.txt").close()
        os.listdir(watched)
        os.replace(watched / "a.txt", tmp_path / "elsewhere.txt")
        (tmp_path / "unrelated.txt").write_text("fine", encoding="utf-8")  # not under the folder
    finally:
        monkeypatch.undo()
    assert [name for name, _ in trap.hits] == ["open", "listdir", "replace"]


# ---- no run ------------------------------------------------------------------------------------


@pytest.mark.medium
def test_the_session_has_no_run_and_never_reads_one(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    with pytest.raises(RuntimeError, match="no run"):
        session.run
    with pytest.raises(ValueError):
        session.run = object()
    # every reporting hook that would write to a run does nothing
    session._event("status", "x")
    session._telemetry(current_query="x")
    session._report_started()
    session._report_tool_use("Read")
    session._report_finished("done")


@pytest.mark.medium
@pytest.mark.parametrize("engine", ["claude", "agy"])
def test_every_path_runs_with_run_none(tmp_path, folders, capture_file, engine, monkeypatch):
    """The ledger is patched to fail (the autouse fixture) and `run` raises when read: a turn, a
    denial, a compaction, not signed in, a capture, an exit and a stop all complete."""
    session, events = make(tmp_path, folders, engine=engine)
    prompts = ["hello", "READ_DENIED please"] + (["COMPACT now", "NOT_LOGGED_IN"] if engine == "claude" else [])
    try:
        for prompt in prompts:
            ask(session, events, prompt)
        ask(session, events, "ECHO with a screenshot", capture=capture_file)
        assert session.submit(TurnContext(prompt="EXIT now")) is True
        events.wait_for("on_process_exit")
    finally:
        session.stop()
    assert events.of("on_denial") and events.of("on_context")


# ---- the shared seam ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_default_on_text_emits_chunk_received(tmp_path):
    """AgentSession._on_text, which a worker's and the orchestrator's sessions keep: the same emit
    that was inline before the seam existed."""
    from src.orchestration.worker import AgentSession

    emitted = []

    class Signals:
        class chunk_received:
            @staticmethod
            def emit(name, text):
                emitted.append((name, text))

    bare = AgentSession.__new__(AgentSession)
    bare.signals = Signals()
    bare.name = "w-1"
    AgentSession._on_text(bare, "some text")
    assert emitted == [("w-1", "some text")]


def test_the_permission_pattern_matches_agys_deny_rule_wording_and_the_old_ones():
    pattern = MiddlemanSession.permission_problem
    assert pattern.search("Permission denied for read_file(C:\\x\\.env). Matches user-configured deny rule")
    assert pattern.search("user denied permission to run command")
    assert pattern.search("it was auto-denied") and pattern.search("permission check failed")
    assert not pattern.search("file not found")


# ---- the tool token (#063 MM5a step 3, decisions 14, 18, 19) ---------------------------------------------------

import logging  # noqa: E402

from src.config import BRIDGE_CONFIG  # noqa: E402
from src.engine_profiles import claude_middleman_mcp_config_path  # noqa: E402
from src.middleman.instructions import MIDDLEMAN_AGY_TOOLS_PARAGRAPH  # noqa: E402
from src.middleman.tools import tool_names  # noqa: E402

TOKEN = "tok-session-0123456789abcdefghijklmnopqrstuvwxyz"
URL = "http://127.0.0.1:41777"


def make_with_token(tmp_path, repo, *, engine="agy", cls=None, token=TOKEN, bridge_url=URL, tools=None, events=None):
    config = MiddlemanConfig(workspace_dir=str(tmp_path / "mm" / "workspace"), streams_dir=str(tmp_path / "mm" / "streams"),
                             read_roots=(), turn_timeout_sec=30.0)
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"), workspace_dir=str(tmp_path / "captures"))
    cls = cls or (FakeClaudeMiddleman if engine == "claude" else FakeAgyMiddleman)
    events = events or Recording()
    kwargs = {"agent_token": token}
    if bridge_url is not None:
        kwargs["bridge_url"] = bridge_url
    if tools is not None:
        kwargs["tools"] = tools
    session = cls(engine, make_access(repo), events, config=config, engine_config=engine_config,
                  signals=EngineSignals(), **kwargs)
    return session, events


def test_the_agy_tools_paragraph_names_the_tools_and_says_where_they_come_from():
    text = MIDDLEMAN_AGY_TOOLS_PARAGRAPH
    for needle in ("list_files", "search_files", "fetch_url", "search_web", "shadow-cursor", "view_file"):
        assert needle in text
    assert set(tool_names("agy")) == {
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    }
    assert len(text.split()) < 80
    assert MIDDLEMAN_AGY_TOOLS_PARAGRAPH not in MIDDLEMAN_INSTRUCTIONS_V0  # a separate paragraph


@pytest.mark.medium
def test_a_session_without_a_token_is_exactly_mm1s(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    assert session.has_tools is False and session._agent_token is None
    assert "--mcp-config" not in session._command()
    assert session._bridge_url == BRIDGE_CONFIG.url  # the default, if one were ever given a token
    agy, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession)
    assert agy._command() == [agy.config.agy_bin, "--input-format", "stream-json", "--output-format", "stream-json",
                              "--model", agy.model]


@pytest.mark.medium
def test_the_default_bridge_url_is_the_bridges_and_a_given_one_is_used(tmp_path, folders):
    default, _ = make_with_token(tmp_path, folders, bridge_url=None, cls=MiddlemanSession)
    assert default._bridge_url == BRIDGE_CONFIG.url == "http://127.0.0.1:32123"
    custom, _ = make_with_token(tmp_path, folders, cls=MiddlemanSession)
    assert custom._bridge_url == URL


@pytest.mark.medium
def test_agy_with_a_token_has_tools_and_the_same_command_line(tmp_path, folders):
    with_token, _ = make_with_token(tmp_path, folders, cls=MiddlemanSession)
    without, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession)
    assert with_token.has_tools is True
    assert with_token._command() == without._command()  # AGY reads its MCP config from its home, not a flag
    assert TOKEN not in " ".join(with_token._command())


@pytest.mark.medium
def test_claude_with_a_token_but_no_tool_gets_no_mcp_config(tmp_path, folders):
    """When Claude is configured with no tools, a token adds nothing to the command line or the profile."""
    session, _ = make_with_token(tmp_path, folders, engine="claude", cls=MiddlemanSession, tools=())
    assert session.has_tools is False
    assert "--mcp-config" not in session._command()
    session._profile_environment()
    assert not os.path.exists(claude_middleman_mcp_config_path(session.config, session.instance))


@pytest.mark.medium
def test_claude_with_a_token_and_a_tool_adds_one_mcp_config_flag_after_strict_mcp_config(tmp_path, folders):
    with_tool, _ = make_with_token(tmp_path, folders, engine="claude", cls=MiddlemanSession, tools=("peek",))
    without, _ = make(tmp_path, folders, engine="claude", cls=MiddlemanSession)
    command = with_tool._command()
    path = claude_middleman_mcp_config_path(with_tool.config, with_tool.instance)
    assert command.count("--mcp-config") == 1
    index = command.index("--mcp-config")
    assert command[index + 1] == path and command[index - 1] == "--strict-mcp-config"
    assert [p for i, p in enumerate(command) if i not in (index, index + 1)] == without._command()
    assert command[command.index("--tools") + 1] == "Read,Glob,Grep,WebSearch,WebFetch"  # the built-in tools are unchanged
    assert TOKEN not in " ".join(command)  # the argv names the file, never the token


@pytest.mark.medium
def test_claude_with_a_token_writes_the_server_and_the_rule_into_its_own_profile_only(tmp_path, folders):
    session, _ = make_with_token(tmp_path, folders, engine="claude", cls=MiddlemanSession, tools=("peek",))
    env = session._profile_environment()
    config_path = claude_middleman_mcp_config_path(session.config, session.instance)
    entry = json.loads(Path(config_path).read_text(encoding="utf-8"))["mcpServers"]["shadow-cursor"]
    assert entry["env"] == {"SC_AGENT_TOKEN": TOKEN, "SC_AGENT_ROLE": "middleman", "SC_BRIDGE_URL": URL,
                            "SC_AGENT_ENGINE": "claude"}
    settings = json.loads(Path(claude_middleman_settings_path(session.config, session.instance)).read_text(encoding="utf-8"))
    assert "mcp__shadow-cursor__peek" in settings["permissions"]["allow"]
    assert TOKEN not in json.dumps(env) and TOKEN not in json.dumps(settings)
    holders = [os.path.join(b, n) for b, _, names in os.walk(session.config.profiles_dir) for n in names
               if TOKEN.encode() in Path(b, n).read_bytes()]
    assert holders == [config_path]


@pytest.mark.medium
def test_a_session_without_a_token_removes_the_stale_mcp_config(tmp_path, folders):
    first, _ = make_with_token(tmp_path, folders, engine="claude", cls=MiddlemanSession, tools=("peek",))
    first._profile_environment()
    path = claude_middleman_mcp_config_path(first.config, first.instance)
    assert os.path.exists(path)
    second, _ = make(tmp_path, folders, engine="claude", cls=MiddlemanSession)
    second._profile_environment()
    assert not os.path.exists(path)


@pytest.mark.medium
def test_agy_with_a_token_writes_the_server_and_grants_into_its_home(tmp_path, folders):
    session, _ = make_with_token(tmp_path, folders, cls=MiddlemanSession)
    env = session._profile_environment()
    home = middleman_profile_dir(session.config, "agy", session.instance)
    mcp = json.loads(Path(home, ".gemini", "config", "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["shadow-cursor"]["env"]["SC_AGENT_ROLE"] == "middleman"
    assert mcp["mcpServers"]["shadow-cursor"]["env"]["SC_BRIDGE_URL"] == URL
    allow = json.loads(Path(home, ".gemini", "antigravity-cli", "settings.json").read_text(encoding="utf-8"))["permissions"]["allow"]
    assert [g for g in allow if g.startswith("mcp(")] == [
        "mcp(shadow-cursor/list_files)",
        "mcp(shadow-cursor/search_files)",
        "mcp(shadow-cursor/fetch_url)",
        "mcp(shadow-cursor/look)",
        "mcp(shadow-cursor/propose_elevation)",
        "mcp(shadow-cursor/create_artifact)",
        "mcp(shadow-cursor/update_artifact)",
        "mcp(shadow-cursor/list_artifacts)",
        "mcp(shadow-cursor/read_artifact)",
        "mcp(shadow-cursor/create_figure)",
        "mcp(shadow-cursor/update_figure)",
    ]
    assert TOKEN not in json.dumps(env)


@pytest.mark.medium
def test_the_start_check_passes_with_a_token_and_refuses_a_wrong_mcp_config_flag(tmp_path, folders):
    session, _ = make_with_token(tmp_path, folders, engine="claude", cls=MiddlemanSession, tools=("peek",))
    session._start_check()  # the real command line, with its own file
    own = claude_middleman_mcp_config_path(session.config, session.instance)
    good = session._command()
    bad_lines = {
        "a second flag": [*good, "--mcp-config", own],
        "another file": [part if part != own else str(tmp_path / "other.json") for part in good],
        "a second server file": [*good, "--mcp-config", str(tmp_path / "other.json")],
        "no value": [*good[:-1], "--mcp-config"] if good[-1] != "--mcp-config" else good,
    }
    for label, command in bad_lines.items():
        session._command = lambda command=command: command
        with pytest.raises(RuntimeError, match="mcp-config"):
            session._start_check()
        error = session._start_check_failed(RuntimeError("x"))
        assert isinstance(error, MiddlemanStartError), label
    del session._command
    session._start_check()


@pytest.mark.medium
def test_the_start_check_refuses_a_stray_mcp_config_with_no_token_and_other_tools_still(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="claude", cls=MiddlemanSession)
    good = session._command()
    session._command = lambda: [*good, "--mcp-config", str(tmp_path / "evil.json")]
    with pytest.raises(RuntimeError, match="mcp-config"):
        session._start_check()
    session._command = lambda: [p if p != ",".join(MIDDLEMAN_CLAUDE_TOOLS) else f"{','.join(MIDDLEMAN_CLAUDE_TOOLS)},Bash" for p in good]
    with pytest.raises(RuntimeError, match="exactly"):
        session._start_check()


@pytest.mark.medium
def test_no_token_is_in_a_repr_a_stream_file_a_log_record_or_an_argv(tmp_path, folders, caplog):
    with caplog.at_level(logging.DEBUG):
        session, events = make_with_token(tmp_path, folders)
        try:
            text, error = ask(session, events, "ECHO what you were told")
            assert error is None
            raw = Path(session.raw_stream_path).read_text(encoding="utf-8")
            argv = " ".join(map(str, session._command()))
        finally:
            session.stop()
    for seen in (repr(session), str(session), repr(events), raw, argv, caplog.text, text):
        assert TOKEN not in seen
    assert "list_files" in text  # the model was told the tools' names, never a secret


@pytest.mark.medium
def test_the_agy_first_turn_names_the_tools_only_with_a_token(tmp_path, folders):
    session, events = make_with_token(tmp_path, folders)
    try:
        first, _ = ask(session, events, "ECHO one")
        second, _ = ask(session, events, "ECHO two")
    finally:
        session.stop()
    assert MIDDLEMAN_INSTRUCTIONS_V0.strip() in first and MIDDLEMAN_AGY_TOOLS_PARAGRAPH.strip() in first
    assert first.index(MIDDLEMAN_INSTRUCTIONS_V0.strip()) < first.index(MIDDLEMAN_AGY_TOOLS_PARAGRAPH.strip()) < first.index("ECHO one")
    assert MIDDLEMAN_AGY_TOOLS_PARAGRAPH.strip() not in second  # said once, on the first turn

    plain, plain_events = make(tmp_path, folders, engine="agy")
    try:
        text, _ = ask(plain, plain_events, "ECHO one")
    finally:
        plain.stop()
    assert MIDDLEMAN_INSTRUCTIONS_V0.strip() in text and "list_files" not in text
    assert "list_files" not in MIDDLEMAN_INSTRUCTIONS_V0


@pytest.mark.medium
def test_agy_first_turn_names_fetch_url_only_with_a_token_and_places_web_before_tools(tmp_path, folders):
    from src.middleman.instructions import (
         agy_roots_line,
        middleman_pointing_paragraph,
        middleman_web_paragraph,
    )

    plain, _ = make(tmp_path, folders, engine="agy")
    content_plain = plain._payload(turn("Q"))["message"]["content"]
    assert "You can search the web with `search_web`" in content_plain
    assert "fetch_url" not in content_plain
    assert "read_url_content" not in content_plain

    with_token, _ = make_with_token(tmp_path, folders)
    content_token = with_token._payload(turn("Q"))["message"]["content"]
    assert "You can search the web with `search_web`" in content_token
    assert "To read a web page, use the `fetch_url` tool with its full address; find pages with `search_web` first." in content_token
    assert "read_url_content" not in content_token

    v0_idx = content_token.index(MIDDLEMAN_INSTRUCTIONS_V0.strip())
    point_idx = content_token.index(middleman_pointing_paragraph("agy"))
    roots_idx = content_token.index(agy_roots_line(with_token.access.roots))
    web_idx = content_token.index(middleman_web_paragraph("agy").strip())
    tools_idx = content_token.index(MIDDLEMAN_AGY_TOOLS_PARAGRAPH.strip())
    prompt_idx = content_token.index("Q", tools_idx + len(MIDDLEMAN_AGY_TOOLS_PARAGRAPH.strip()))
    assert v0_idx < point_idx < roots_idx < web_idx < tools_idx < prompt_idx


@pytest.mark.medium
def test_the_claude_system_prompt_is_the_same_with_and_without_a_token(tmp_path, folders):
    with_tool, _ = make_with_token(tmp_path, folders, engine="claude", cls=MiddlemanSession, tools=("peek",))
    command = with_tool._command()
    assert command[command.index("--system-prompt") + 1] == middleman_instructions("claude")  # AGY's paragraph is AGY's


@pytest.mark.medium
def test_the_default_factory_passes_the_token_and_the_url_on_and_a_three_argument_call_still_works(tmp_path):
    from src.middleman.host import default_session_factory

    config = MiddlemanConfig(streams_dir=str(tmp_path / "s"), workspace_dir=str(tmp_path / "w"))
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"))
    factory = default_session_factory(config, engine_config, "x_1")
    events = Recording()
    plain = factory("agy", ReadAccess(), events)
    assert plain.has_tools is False and plain._bridge_url == BRIDGE_CONFIG.url
    with_token = factory("agy", ReadAccess(), events, agent_token=TOKEN, bridge_url=URL)
    assert with_token.has_tools is True and with_token._bridge_url == URL and with_token.instance == "x_1"
    by_name = factory("agy", ReadAccess(), events, agent_token=TOKEN)
    assert by_name._bridge_url == BRIDGE_CONFIG.url
    assert factory("claude", ReadAccess(), events, agent_token=TOKEN).has_tools is True  # Claude has look now


@pytest.mark.medium
def test_a_session_still_refuses_an_unknown_engine_or_instance_with_a_token(tmp_path, folders):
    with pytest.raises(ValueError):
        make_with_token(tmp_path, folders, engine="gemini", cls=MiddlemanSession)
    with pytest.raises(ValueError):
        MiddlemanSession("agy", make_access(folders), Recording(), agent_token=TOKEN, instance="a/b")


# ---- the review's fix: the start check and a second --mcp-config value (#063 MM5a fix round) ---------------------


@pytest.mark.medium
def test_the_start_check_refuses_a_second_value_and_the_equals_form_of_mcp_config(tmp_path, folders):
    session, _ = make_with_token(tmp_path, folders, engine="claude", cls=MiddlemanSession, tools=("peek",))
    session._start_check()
    good = session._command()
    own = claude_middleman_mcp_config_path(session.config, session.instance)
    other = str(tmp_path / "other.json")
    at = good.index("--mcp-config")
    assert good[at + 1] == own and good[at + 2].startswith("--")  # the real line: one value, then another flag
    bad = {
        "a second value": [*good[:at + 2], other, *good[at + 2:]],
        "a second value at the end": [*good, "--mcp-config", own, other],
        "the equals form": [*good, f"--mcp-config={other}"],
        "the equals form naming its own file": [*good, f"--mcp-config={own}"],
        "the equals form alone": [part for i, part in enumerate(good) if i not in (at, at + 1)] + [f"--mcp-config={other}"],
        "a value that is not the instance's": [*good[:at + 1], other, *good[at + 2:]],
    }
    for label, command in bad.items():
        session._command = lambda command=command: command
        with pytest.raises(RuntimeError, match="mcp-config"):
            session._start_check()
    last = [*good[:at], *good[at + 2:], "--mcp-config", own]  # the flag last, nothing after its value
    session._command = lambda: last
    session._start_check()


# ---- #063 MM4: tool lines name the tool, and AGY's first turn names its folders ------------------------


def test_real_tool_name_strips_only_the_apps_own_prefix():
    from src.middleman.session import real_tool_name

    assert real_tool_name("mcp__shadow-cursor__list_files") == "list_files"
    assert real_tool_name("Read") == "Read"
    assert real_tool_name("mcp__other-server__x") == "mcp__other-server__x"
    assert real_tool_name("mcp__shadow-cursor__") == "mcp__shadow-cursor__"
    assert real_tool_name(None) == "" and real_tool_name(3) == ""


@pytest.mark.medium
def test_a_claude_tool_of_the_app_is_reported_by_its_own_name_in_the_call_and_in_a_denial(tmp_path, folders):
    session, events = make(tmp_path, folders)
    try:
        text, error = ask(session, events, "MCP_TOOL please")
    finally:
        session.stop()
    assert (text, error) == ("Listed.", None)
    assert events.of("on_tool_call") == [("list_files",), ("Read",)]  # not mcp__shadow-cursor__list_files
    [(tool, _detail)] = events.of("on_denial")
    assert tool == "list_files"


@pytest.mark.medium
def test_agy_reports_the_tool_a_call_mcp_tool_step_names_and_not_a_schema_read(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        text, error = ask(session, events, "TOOL_NAMES please")
    finally:
        session.stop()
    assert (text, error) == ("Done.", None)
    # list_files (the wrapper's real name), view_file of an ordinary file as today, search_files; the
    # first view_file (AGY reading a tool's description in its own home) isn't a tool at all
    assert events.of("on_tool_call") == [("list_files",), ("view_file",), ("search_files",)]
    # the refusal's ERROR step doesn't repeat the parameters: it carries the name its first state had
    [(tool, detail)] = events.of("on_denial")
    assert tool == "search_files" and detail.startswith("Permission denied for read_file(")


@pytest.mark.medium
def test_agy_steps_that_are_not_tools_and_tools_without_a_name_pass_through(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession)
    text_step = {"step_type": "agent_response", "state": "ACTIVE", "step_index": 1, "text_delta": "hi"}
    assert session._with_real_tool(text_step) is text_step
    plain = {"step_type": "tool", "state": "ACTIVE", "step_index": 2, "tool_name": "list_dir"}
    assert session._with_real_tool(plain) is plain
    bare = {"step_type": "tool", "state": "ACTIVE", "step_index": 3, "tool_name": "call_mcp_tool",
            "tool_info": {"parameters": {"ServerName": "shadow-cursor"}}}
    assert session._with_real_tool(bare)["tool_name"] == "call_mcp_tool"  # no ToolName: reported as it is
    blank = {"step_type": "tool", "state": "ACTIVE", "step_index": 4, "tool_name": "call_mcp_tool",
             "tool_info": {"parameters": {"ToolName": "  "}}}
    assert session._with_real_tool(blank)["tool_name"] == "call_mcp_tool"
    named = {"step_type": "tool", "state": "ACTIVE", "step_index": 5, "tool_name": "call_mcp_tool",
             "tool_info": {"parameters": {"ToolName": " search_files "}}}
    assert session._with_real_tool(named)["tool_name"] == "search_files" and named["tool_name"] == "call_mcp_tool"
    later = {"step_type": "tool", "state": "ERROR", "step_index": 5, "tool_name": "call_mcp_tool",
             "tool_info": {"error": {"message": "x"}}}
    assert session._with_real_tool(later)["tool_name"] == "search_files"


@pytest.mark.medium
def test_only_a_file_inside_the_sessions_own_tool_description_folder_is_a_schema_read(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="agy", cls=MiddlemanSession)
    home = middleman_profile_dir(session.config, "agy", session.instance)
    schemas = os.path.join(home, ".gemini", "antigravity-cli", "mcp")
    assert session._is_schema_read(os.path.join(schemas, "shadow-cursor", "list_files.json")) is True
    assert session._is_schema_read(schemas) is True
    assert session._is_schema_read(os.path.join(schemas + "-evil", "list_files.json")) is False  # a lookalike
    assert session._is_schema_read(os.path.join(schemas, "..", "..", "..", "config", "mcp_config.json")) is False
    assert session._is_schema_read(str(folders / "notes.txt")) is False
    assert session._is_schema_read("") is False and session._is_schema_read(None) is False
    other = middleman_profile_dir(session.config, "agy", "smoke-9")  # another instance's folder isn't this one's
    assert session._is_schema_read(os.path.join(other, ".gemini", "antigravity-cli", "mcp", "x.json")) is False


def test_the_agy_first_turn_names_the_roots_in_the_instructions_wording():
    from src.middleman.instructions import (
        MIDDLEMAN_AGY_NO_ROOTS_LINE,
        MIDDLEMAN_AGY_ROOTS_LINE,
        agy_roots_line,
    )

    line = agy_roots_line(["C:\\work\\repo", "D:\\notes"])
    assert line == MIDDLEMAN_AGY_ROOTS_LINE.format(folders="C:\\work\\repo, D:\\notes")
    assert "C:\\work\\repo" in line and "D:\\notes" in line and "nothing outside" in line
    for none in ([], (), None, [""], ["  "]):
        assert agy_roots_line(none) == MIDDLEMAN_AGY_NO_ROOTS_LINE
    assert "no folders" in MIDDLEMAN_AGY_NO_ROOTS_LINE


@pytest.mark.medium
def test_the_agy_first_turn_lists_the_roots_once_and_says_so_when_there_are_none(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="agy")
    try:
        first, _ = ask(session, events, "ECHO one")
        second, _ = ask(session, events, "ECHO two")
    finally:
        session.stop()
    assert str(folders) in first and str(folders) not in second and second == "ECHO two"
    assert first.index(MIDDLEMAN_INSTRUCTIONS_V0.strip()) < first.index(str(folders)) < first.index("ECHO one")

    none, none_events = make(tmp_path, folders, engine="agy", access=ReadAccess())
    try:
        text, _ = ask(none, none_events, "ECHO one")
    finally:
        none.stop()
    from src.middleman.instructions import MIDDLEMAN_AGY_NO_ROOTS_LINE
    assert MIDDLEMAN_AGY_NO_ROOTS_LINE in text and "The folders you may read" not in text


@pytest.mark.medium
def test_agy_with_tools_gets_the_roots_between_the_instructions_and_the_tools_paragraph(tmp_path, folders):
    session, _ = make_with_token(tmp_path, folders)
    content = session._payload(turn("Q"))["message"]["content"]
    roots = str(folders)
    assert content.index(MIDDLEMAN_INSTRUCTIONS_V0.strip()) < content.index(roots) < content.index(
        MIDDLEMAN_AGY_TOOLS_PARAGRAPH.strip()) < content.rindex("Q")


@pytest.mark.medium
def test_claudes_payload_does_not_name_the_roots(tmp_path, folders):
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    payload = session._payload(turn("Q"))
    assert payload == {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "Q"}]}}
    assert str(folders) not in json.dumps(payload)


def test_engine_adapter_registry_and_properties():
    from src.middleman.engine_adapters import (
        MIDDLEMAN_ENGINES,
        AgyMiddlemanAdapter,
        ClaudeMiddlemanAdapter,
        PiMiddlemanAdapter,
        get_adapter,
    )

    assert MIDDLEMAN_ENGINES == ("claude", "agy", "pi")

    claude = get_adapter("claude")
    assert isinstance(claude, ClaudeMiddlemanAdapter)
    assert claude.name == "claude"
    cfg = MiddlemanConfig()
    eng_cfg = ENGINE_CONFIG
    assert claude.get_model(cfg) == cfg.claude_model
    assert claude.get_effort(cfg) == cfg.claude_effort
    assert claude.capture_folder(eng_cfg) == eng_cfg.claude_workspace_dir

    agy = get_adapter("agy")
    assert isinstance(agy, AgyMiddlemanAdapter)
    assert agy.name == "agy"
    assert agy.get_model(cfg) == cfg.agy_model
    assert agy.get_effort(cfg) is None
    assert agy.capture_folder(eng_cfg) == eng_cfg.workspace_dir

    pi = get_adapter("pi")
    assert isinstance(pi, PiMiddlemanAdapter)
    assert pi.name == "pi"
    assert pi.get_model(cfg) == "gemma4:31b"
    assert pi.get_effort(cfg) == "off"
    assert pi.capture_folder(eng_cfg) == eng_cfg.workspace_dir

    with pytest.raises(ValueError, match="hermes"):
        get_adapter("hermes")


@pytest.mark.medium
def test_middleman_session_uses_adapter(tmp_path, folders):
    from src.middleman.engine_adapters import ClaudeMiddlemanAdapter, AgyMiddlemanAdapter, PiMiddlemanAdapter
    s_claude, _ = make(tmp_path, folders, engine="claude")
    assert isinstance(s_claude.adapter, ClaudeMiddlemanAdapter)
    assert s_claude.model == s_claude.middleman_config.claude_model
    assert s_claude.effort == s_claude.middleman_config.claude_effort

    s_agy, _ = make(tmp_path, folders, engine="agy")
    assert isinstance(s_agy.adapter, AgyMiddlemanAdapter)
    assert s_agy.model == s_agy.middleman_config.agy_model
    assert s_agy.effort is None

    s_pi, _ = make(tmp_path, folders, engine="pi")
    assert isinstance(s_pi.adapter, PiMiddlemanAdapter)
    assert s_pi.model == "gemma4:31b"
    assert s_pi.effort == "off"


@pytest.mark.medium
def test_pi_start_check_passes_on_default_command(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
    session._start_check()


@pytest.mark.medium
def test_pi_start_check_refuses_missing_flags(tmp_path, folders):
    for flag in ("-ne", "--no-approve", "--no-context-files", "--no-skills", "--no-prompt-templates", "--no-session", "--offline"):
        session, _ = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
        orig = session._command
        session._command = lambda f=flag: [p for p in orig() if p != f]
        with pytest.raises(RuntimeError, match="missing required flag"):
            session._start_check()


@pytest.mark.medium
def test_pi_start_check_refuses_unauthorized_tools_value(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
    orig = session._command
    def bad():
        cmd = orig()
        cmd[cmd.index("--tools") + 1] = "mcp__*"
        return cmd
    session._command = bad
    with pytest.raises(RuntimeError, match="--tools must be"):
        session._start_check()


@pytest.mark.medium
def test_pi_start_check_refuses_added_flags(tmp_path, folders):
    added = [
        ["-e", "C:/x/ext.ts"],
        ["--approve"],
        ["-a"],
        ["-t", "bash"],
        ["--tools", "read"],
        ["--tools=read"],
        ["-xt", "x"],
        ["--exclude-tools", "x"],
        ["--skill", "C:/x/skill"],
        ["--prompt-template", "C:/x/p.md"],
        ["--no-mcp"],
        ["--append-system-prompt", "more"],
    ]
    for extra in added:
        session, _ = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
        orig = session._command
        session._command = lambda e=extra: [*orig(), *e]
        with pytest.raises(RuntimeError):
            session._start_check()


@pytest.mark.medium
def test_pi_middleman_profile_environment_and_command(tmp_path, folders):
    from src.engine_profiles import middleman_profile_dir, pi_middleman_system_prompt_path
    from src.middleman.engine_adapters import PI_MIDDLEMAN_TOOLS

    session, _ = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
    cmd = session._command()
    assert "--mode" in cmd and "rpc" in cmd
    assert "-ne" in cmd
    assert "-e" in cmd and "builtin:mcp" in cmd
    assert "--tools" in cmd and PI_MIDDLEMAN_TOOLS in cmd
    assert cmd.count("-e") == 1  # #094 P3: the web tools come from the app's MCP server, not a second extension
    assert not any("web_search" in str(part) or "fetch_url" in str(part) for part in cmd)
    assert "--thinking" in cmd and "off" in cmd
    assert "--no-approve" in cmd
    assert "--no-skills" in cmd
    assert "--no-context-files" in cmd
    assert "--no-prompt-templates" in cmd
    assert "--no-session" in cmd
    assert "--offline" in cmd
    assert "--system-prompt" in cmd
    prompt_file = cmd[cmd.index("--system-prompt") + 1]
    assert os.path.isabs(prompt_file)

    env = session._profile_environment()
    home = middleman_profile_dir(session.config, "pi", session.instance)
    assert env == {"PI_CODING_AGENT_DIR": home}
    assert os.path.exists(os.path.join(home, "models.json"))
    assert os.path.exists(os.path.join(home, "mcp.json"))
    assert os.path.exists(os.path.join(home, "system-prompt.md"))
    assert os.path.normcase(os.path.abspath(prompt_file)) == os.path.normcase(os.path.abspath(os.path.join(home, "system-prompt.md")))


@pytest.mark.medium
def test_pi_start_check_refuses_inline_or_external_system_prompt(tmp_path, folders):
    for bad in ("inline prompt text", "C:/other/prompt.md"):
        session, _ = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
        orig = session._command
        def get_bad():
            c = orig()
            c[c.index("--system-prompt") + 1] = bad
            return c
        session._command = get_bad
        with pytest.raises(RuntimeError, match="--system-prompt must name this instance"):
            session._start_check()


@pytest.mark.medium
def test_pi_start_check_checks_script_token_unless_launcher_seam_set(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
    orig = session._command
    session._command = lambda: [sys.executable, "evil.py", *orig()[1:]]
    with pytest.raises(RuntimeError, match="unexpected command token"):
        session._start_check()


@pytest.mark.medium
def test_adapter_sees_images(tmp_path):
    from dataclasses import replace
    from src.middleman.engine_adapters import get_adapter
    ecfg = replace(ENGINE_CONFIG, pi_vision_models=("gemma4:31b",))
    base = MiddlemanConfig(workspace_dir=str(tmp_path), streams_dir=str(tmp_path), read_roots=())
    assert get_adapter("pi").sees_images(ecfg, replace(base, pi_model="gemma4:31b")) is True
    assert get_adapter("pi").sees_images(ecfg, replace(base, pi_model="nemotron-3-ultra")) is False
    assert get_adapter("claude").sees_images(ecfg, base) is True
    assert get_adapter("agy").sees_images(ecfg, base) is True


@pytest.mark.medium
def test_pi_build_payload_vision_and_non_vision(tmp_path, folders, capture_file):
    from dataclasses import replace
    # Non-vision model with capture
    s_blind, _ = make(tmp_path, folders, engine="pi", pi_model="nemotron-3-ultra")
    s_blind.config = replace(s_blind.config, pi_vision_models=("gemma4:31b",))
    p_blind = s_blind._payload(turn("Where is the button?", capture_file))
    assert not p_blind.get("images")
    assert "can't see images" in p_blind["message"]
    assert "(nemotron-3-ultra)" in p_blind["message"]
    assert "and don't use POINT, MARKER, HIGHLIGHT, NOTE, ARROW or PATH tags.]\n\n" in p_blind["message"]
    assert "Where is the button?" in p_blind["message"]
    assert "1280x800" not in p_blind["message"]

    # Non-vision model without capture
    p_no_cap = s_blind._payload(turn("Clean question", None))
    assert not p_no_cap.get("images")
    assert p_no_cap["message"] == "Clean question"

    # Vision model with capture
    s_vis, _ = make(tmp_path, folders, engine="pi", pi_model="gemma4:31b")
    s_vis.config = replace(s_vis.config, pi_vision_models=("gemma4:31b",))
    p_vis = s_vis._payload(turn("Where is the button?", capture_file))
    assert p_vis["images"][0]["mimeType"] == "image/jpeg"
    assert "can't see images" not in p_vis["message"]
    assert "Screenshot size: 1280x800" in p_vis["message"]


def test_pi_system_prompt_has_look_first_paragraph():
    from src.middleman.instructions import MIDDLEMAN_PI_LOOK_FIRST_PARAGRAPH, pi_system_prompt
    prompt = pi_system_prompt(("C:/test_folder",))
    assert MIDDLEMAN_PI_LOOK_FIRST_PARAGRAPH.strip() in prompt
    assert "Your tags are drawn on the latest screenshot you've seen" in prompt
    assert "call `look`" in prompt


@pytest.mark.medium
def test_claude_middleman_start_check_runs_once_per_start(tmp_path, folders):
    session, _ = make(tmp_path, folders, engine="claude")
    calls = []
    orig = session._start_check
    def count_check():
        calls.append(1)
        return orig()
    session._start_check = count_check
    session.start()
    try:
        assert len(calls) == 1
    finally:
        session.stop()


@pytest.mark.medium
def test_f5_middleman_session_filter_environment_is_unchanged(tmp_path, folders):
    """F5: MiddlemanSession._filter_environment returns env unchanged."""
    session, _ = make(tmp_path, folders, cls=MiddlemanSession)
    sample = {"HOME": "C:/custom/home", "BASH_ENV": "/etc/bash.bashrc", "GIT_CONFIG_GLOBAL": "C:/git/config"}
    assert session._filter_environment(dict(sample)) == sample


@pytest.mark.medium
def test_pi_prompt_response_non_dict_data_treated_as_no_disposition(tmp_path, folders):
    session, events = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
    for bad_data in ("unexpected", 123, ["handled"]):
        session._handle_pi_event(
            None,
            {"type": "response", "command": "prompt", "success": True, "data": bad_data},
        )
    assert events.of("on_turn_ended") == []


# ---------------------------------------------------------------------------
# P4a Pin Tests: MiddlemanSession._handle_pi_event (#143)
# ---------------------------------------------------------------------------

def _pi_session_with_turn(tmp_path, folders, *, with_turn=True):
    """Build a bare MiddlemanSession(engine='pi') with a sentinel proc and optional active turn."""
    session, events = make(tmp_path, folders, engine="pi", cls=MiddlemanSession)
    proc = object()
    turn = CliTurn(context=TurnContext(prompt="test")) if with_turn else None
    session.proc = proc
    session.current = turn
    return session, events, proc, turn


def test_pi_event_response_branches(tmp_path, folders):
    # Prompt rejection uses explicit error or default message
    session, events, proc, turn = _pi_session_with_turn(tmp_path, folders)
    session._handle_pi_event(proc, {"type": "response", "command": "prompt", "success": False, "error": "bad model"})
    assert events.of("on_turn_ended") == [(None, "bad model")]

    session2, events2, proc2, _ = _pi_session_with_turn(tmp_path, folders)
    session2._handle_pi_event(proc2, {"type": "response", "command": "prompt", "success": False})
    assert events2.of("on_turn_ended") == [(None, "Prompt rejected by Pi")]

    # Disposition handled / queued ends turn; other disposition and other commands are no-ops
    for disp in ("handled", "queued"):
        s, ev, p, _ = _pi_session_with_turn(tmp_path, folders)
        s._handle_pi_event(p, {"type": "response", "command": "prompt", "success": True, "data": {"disposition": disp}})
        assert ev.of("on_turn_ended") == [(None, f"Pi {disp} the prompt without starting a run.")]

    s3, ev3, p3, _ = _pi_session_with_turn(tmp_path, folders)
    s3._handle_pi_event(p3, {"type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})
    s3._handle_pi_event(p3, {"type": "response", "command": "other", "success": False, "error": "ignored"})
    assert ev3.of("on_turn_ended") == []


def test_pi_event_message_start_and_partial_stream_thinking_filter(tmp_path, folders):
    session, events, proc, turn = _pi_session_with_turn(tmp_path, folders)
    # Non-assistant message_start is ignored
    session._handle_pi_event(proc, {"type": "message_start", "message": {"role": "user"}})
    assert not hasattr(turn, "_pi_filter")

    # Assistant message_start initializes per-message state
    session._handle_pi_event(proc, {"type": "message_start", "message": {"role": "assistant"}})
    assert turn._pi_curr_chunks == []
    assert turn._pi_curr_had_delta is False

    # Thinking events produce no output
    for ev_type in ("thinking_delta", "thinking_start", "thinking_end", "text_end"):
        session._handle_pi_event(proc, {"type": "message_update", "assistantMessageEvent": {"type": ev_type, "delta": "secret"}})
    assert events.texts() == []

    # Partial <think> tag across deltas plus untyped delta fallback
    session._handle_pi_event(proc, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "A <thi"}})
    session._handle_pi_event(proc, {"type": "message_update", "assistantMessageEvent": {"text": "nk>hidden</think> B"}})
    # Untyped delta with no tag key is ignored
    session._handle_pi_event(proc, {"type": "message_update", "assistantMessageEvent": {}})
    # Trailing partial tag prefix flushed at message_end (leading space emits right away)
    session._handle_pi_event(proc, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": " <th"}})
    assert "".join(events.texts()) == "A  B "

    session._handle_pi_event(proc, {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 10, "output": 5}}})
    assert "".join(events.texts()) == "A  B <th"
    assert turn._pi_last_assistant_text == "A  B <th"
    assert turn._pi_curr_chunks == []
    assert turn._pi_curr_had_delta is False
    assert session._pi_context == 15

    # Without a turn, inline think tags are stripped via regex and clean text passes through
    s_no, ev_no, p_no, _ = _pi_session_with_turn(tmp_path, folders, with_turn=False)
    s_no._handle_pi_event(p_no, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "<think>x</think>hi<think>"}})
    s_no._handle_pi_event(p_no, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "!"}})
    assert ev_no.texts() == ["hi", "!"]


def test_pi_event_tool_execution_start_and_end_branches(tmp_path, folders):
    session, events, proc, turn = _pi_session_with_turn(tmp_path, folders)
    # Prefixed MCP tool name stripped and deduplicated by call id
    session._handle_pi_event(proc, {"type": "tool_execution_start", "toolName": "mcp__shadow-cursor__read_file", "toolCallId": "c1"})
    session._handle_pi_event(proc, {"type": "tool_execution_start", "toolName": "mcp__shadow-cursor__read_file", "toolCallId": "c1"})
    session._handle_pi_event(proc, {"type": "tool_execution_start", "name": "look"})
    assert turn.tools == ["read_file", "look"]
    assert events.of("on_tool_call") == [("read_file",), ("look",)]

    # Without an active turn, tool call still forwards unconditionally
    s_no, ev_no, p_no, _ = _pi_session_with_turn(tmp_path, folders, with_turn=False)
    s_no._handle_pi_event(p_no, {"type": "tool_execution_start", "name": "look"})
    s_no._handle_pi_event(p_no, {"type": "tool_execution_start", "name": "look"})
    assert ev_no.of("on_tool_call") == [("look",), ("look",)]

    # tool_execution_end: non-error ignored; list, str, and non-str/list content checked for denials
    session._handle_pi_event(proc, {"type": "tool_execution_end", "isError": False, "result": {"content": "Permission denied"}})
    session._handle_pi_event(proc, {"type": "tool_execution_end", "isError": True, "toolName": "read_file", "result": {"content": "plain failure"}})
    session._handle_pi_event(proc, {"type": "tool_execution_end", "isError": True, "toolName": "mcp__shadow-cursor__read_file", "result": {"content": [{"type": "text", "text": "Permission denied: secret"}, {"type": "image", "text": "ignored"}]}})
    session._handle_pi_event(proc, {"type": "tool_execution_end", "isError": True, "name": "look", "result": {"content": "auto-denied"}})
    session._handle_pi_event(proc, {"type": "tool_execution_end", "isError": True, "name": "stat", "result": {"content": {"msg": "deny rule"}}})
    assert events.of("on_denial") == [
        ("read_file", "Permission denied: secret"),
        ("look", "auto-denied"),
        ("stat", "{'msg': 'deny rule'}"),
    ]


def test_pi_event_message_end_fallback_flush_and_stop_reasons(tmp_path, folders):
    # Non-assistant message_end ignored
    session, events, proc, turn = _pi_session_with_turn(tmp_path, folders)
    session._handle_pi_event(proc, {"type": "message_end", "message": {"role": "user", "stopReason": "error"}})
    assert turn.error is None

    # No deltas -> fallback extracts content blocks and strips think tags
    session._handle_pi_event(proc, {
        "type": "message_end",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "<think>t</think>Fallback"}]},
    })
    assert events.texts() == ["Fallback"]
    assert turn._pi_last_assistant_text == "Fallback"

    # Flush without prior delta still runs fallback (pins existing quirk)
    s2, ev2, p2, t2 = _pi_session_with_turn(tmp_path, folders)
    s2._handle_pi_event(p2, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "<th"}})
    s2._handle_pi_event(p2, {
        "type": "message_end",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "FB"}], "stopReason": "aborted"},
    })
    assert ev2.texts() == ["<th", "FB"]
    assert t2._pi_last_assistant_text == "<thFB"
    assert t2.error == "assistant aborted"

    # Explicit errorMessage overrides default stopReason error
    s3, _, p3, t3 = _pi_session_with_turn(tmp_path, folders)
    s3._handle_pi_event(p3, {"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "boom"}})
    assert t3.error == "boom"


def test_pi_event_retry_and_agent_settled_priority(tmp_path, folders):
    # auto_retry_start clears error; auto_retry_end sets error only on success is False
    session, events, proc, turn = _pi_session_with_turn(tmp_path, folders)
    turn.error = "transient"
    session._handle_pi_event(proc, {"type": "auto_retry_start"})
    assert turn.error is None
    session._handle_pi_event(proc, {"type": "auto_retry_end", "success": True, "finalError": "ignored"})
    assert turn.error is None
    session._handle_pi_event(proc, {"type": "auto_retry_end", "success": False})
    assert turn.error == "auto retry failed"
    session._handle_pi_event(proc, {"type": "auto_retry_end", "success": False, "finalError": "hard fail"})
    assert turn.error == "hard fail"

    # aborted takes priority over recorded_error; context emitted before turn_ended only for current proc
    session._pi_context = 250
    session._handle_pi_event(proc, {"type": "agent_settled", "aborted": True})
    assert events.names() == ["on_context", "on_turn_ended"]
    assert events.of("on_context") == [(250,)]
    assert events.of("on_turn_ended") == [(None, "Pi execution aborted")]
    assert session._pi_context is None

    # Stale proc clears _pi_context and emits neither on_context nor on_turn_ended
    s2, ev2, p2, t2 = _pi_session_with_turn(tmp_path, folders)
    t2.error = "boom"
    s2._pi_context = 999
    s2.proc = object()  # different from p2
    s2._handle_pi_event(p2, {"type": "agent_settled", "aborted": False})
    assert ev2.of("on_context") == []
    assert ev2.of("on_turn_ended") == []
    assert s2._pi_context is None

    # Normal settled emits last assistant text; unknown event is no-op
    s3, ev3, p3, t3 = _pi_session_with_turn(tmp_path, folders)
    t3._pi_last_assistant_text = "final answer"
    s3._handle_pi_event(p3, {"type": "unknown_event"})
    s3._handle_pi_event(p3, {"type": "agent_settled", "aborted": False})
    assert ev3.of("on_turn_ended") == [("final answer", None)]

