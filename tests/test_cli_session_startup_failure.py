"""
Startup-failure bounding, CLI error propagation, recovery, and cancel tests for
BaseCliSession and its frontline subclasses (#162 part a).

Uses a tiny fake CLI script written under tmp_path with real threads and real subprocesses.
No real claude, agy, pi, or hermes binary, network, or display is used.
"""

import os
import re
import sys
import textwrap
import threading
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from src.cli_session import AgySession, ClaudeSession, EngineSignals, HermesSession, PiSession, TurnContext
from src.config import ENGINE_CONFIG
from test_agy_session import Recorder

# The fake CLIs run on the base interpreter: a virtual environment's python.exe only relays to it, and
# keeps the child's stdout open after the script has closed it, which these tests depend on.
PYTHON = getattr(sys, "_base_executable", None) or sys.executable

pytestmark = pytest.mark.medium


FAKE_CLI_SOURCE = textwrap.dedent("""\
    import json
    import os
    import sys
    import time

    mode_file = sys.argv[1]
    counter_file = sys.argv[2]

    with open(counter_file, "a", encoding="utf-8") as f:
        f.write("1\\n")

    with open(mode_file, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    mode = cfg["mode"]
    delay = cfg.get("delay", 0.0)
    if delay:
        time.sleep(delay)

    def emit(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    if mode == "agy_result_error":
        emit({
            "event": "result",
            "result": {
                "status": "ERROR",
                "response": "",
                "error": "model gemini-4-helium-medium is not recognized as a known model",
            },
        })
        sys.exit(1)

    if mode == "agy_stderr_only":
        sys.stderr.write("line1: invalid model name\\nline2: run agy models\\nline3: extra\\nline4: four\\nline5: five\\nline6: six\\n")
        sys.stderr.flush()
        sys.exit(2)

    if mode == "agy_result_status_only_with_stderr":
        emit({"event": "result", "result": {"status": "ERROR", "response": ""}})
        sys.stderr.write("stderr explains the real cause\\n")
        sys.stderr.flush()
        sys.exit(2)

    if mode == "agy_bare_exit":
        sys.exit(7)

    if mode == "agy_ok":
        emit({"event": "init", "conversation_id": "conv-ok", "init": {"permission_mode": "request-review"}})
        for line in sys.stdin:
            msg = json.loads(line)["message"]["content"].split("User question: ")[-1]
            if "die_after_ready" in msg:
                sys.exit(9)
            emit({"event": "result", "result": {"status": "SUCCESS", "response": f"ok: {msg}"}})
        sys.exit(0)

    if mode == "agy_slow_fail":
        # Wait briefly on attempt 2 so cancel_all() can hit during retry.
        with open(counter_file, "r", encoding="utf-8") as f:
            starts = len(f.readlines())
        if starts >= 2:
            time.sleep(5.0)
        emit({"event": "result", "result": {"status": "ERROR", "error": "bad model"}})
        sys.exit(1)

    if mode == "claude_stderr_exit":
        sys.stderr.write("Error: unknown model 'bad-claude'\\n")
        sys.stderr.flush()
        sys.exit(3)

    if mode == "claude_result_error_before_init":
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "Invalid model: bad-claude"})
        sys.exit(1)

    if mode == "claude_ok":
        for line in sys.stdin:
            emit({"type": "system", "subtype": "init", "model": "fake-sonnet"})
            emit({"type": "result", "subtype": "success", "is_error": False, "result": "claude ok"})
        sys.exit(0)

    if mode == "pi_stderr_exit":
        sys.stderr.write("Error: Ollama refused connection\\n")
        sys.stderr.flush()
        sys.exit(4)

    if mode == "pi_ok":
        for line in sys.stdin:
            req = json.loads(line)
            emit({"id": req.get("id", "r1"), "type": "response", "command": "prompt",
                  "success": True, "data": {"disposition": "started"}})
            emit({"type": "agent_start"})
            emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "pi ok"}})
            emit({"type": "agent_settled", "aborted": False})
        sys.exit(0)

    if mode == "hermes_stderr_exit":
        sys.stderr.write("Error: unknown hermes model\\n")
        sys.stderr.flush()
        sys.exit(5)

    if mode == "hermes_result_and_exit":
        emit({"type": "result", "exit_code": 1, "error": "bad hermes model", "text": ""})
        sys.exit(1)
""")


def _setup_fake(tmp_path, mode, delay=0.0):
    script = tmp_path / "fake_cli.py"
    mode_file = tmp_path / "mode.json"
    counter_file = tmp_path / "starts.txt"
    if not script.exists():
        script.write_text(FAKE_CLI_SOURCE, encoding="utf-8")
    mode_file.write_text(f'{{"mode": "{mode}", "delay": {delay}}}', encoding="utf-8")
    if counter_file.exists():
        counter_file.unlink()
    return [PYTHON, str(script), str(mode_file), str(counter_file)], mode_file, counter_file


def _set_mode(mode_file, mode, delay=0.0):
    mode_file.write_text(f'{{"mode": "{mode}", "delay": {delay}}}', encoding="utf-8")


def _read_starts(counter_file):
    if not counter_file.exists():
        return 0
    return len([line for line in counter_file.read_text(encoding="utf-8").splitlines() if line.strip()])


def _wait_starts(counter_file, expected, timeout=5.0):
    deadline = time.time() + timeout
    while _read_starts(counter_file) < expected:
        assert time.time() < deadline, f"timed out waiting for {expected} starts (got {_read_starts(counter_file)})"
        time.sleep(0.02)


class _CmdAgySession(AgySession):
    def __init__(self, signals, config, cmd):
        super().__init__(signals, config)
        self._cmd = cmd

    def _command(self):
        return list(self._cmd)


class _CmdClaudeSession(ClaudeSession):
    def __init__(self, signals, config, cmd):
        super().__init__(signals, config)
        self._cmd = cmd

    def _command(self):
        return list(self._cmd)


class _CmdPiSession(PiSession):
    def __init__(self, signals, config, cmd):
        super().__init__(signals, config)
        self._cmd = cmd

    def _command(self):
        return list(self._cmd)


class _CmdHermesSession(HermesSession):
    def __init__(self, signals, config, cmd):
        super().__init__(signals, config)
        self._cmd = cmd

    def _cli_prefix(self):
        return list(self._cmd)


class _NoRestartCmdAgySession(_CmdAgySession):
    auto_restart = False

    def __init__(self, signals, config, cmd):
        super().__init__(signals, config, cmd)
        self.lost = []
        self.lost_event = threading.Event()

    def _on_process_lost(self, reason):
        self.lost.append(reason)
        self.lost_event.set()


def _make_config(tmp_path):
    return replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path),
        claude_workspace_dir=str(tmp_path),
        hermes_workspace_dir=str(tmp_path),
        profiles_dir=str(tmp_path / "engines"),
    )


def test_agy_exit_before_ready_with_result_error_stops_after_two_starts(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_result_error")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        p2 = TurnContext(prompt="second")
        session.submit(p1)
        session.submit(p2)
        rec.wait_for("error", 2, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        errors = rec.of("error")
        assert [ctx for _, ctx in errors] == [p1, p2]
        for text, _ in errors:
            assert "gemini-4-helium-medium" in text
            assert "not recognized" in text
        assert (p1.outcome, p2.outcome) == ("error", "error")
        assert rec.of("queue")[-1][0] == 0
        assert not session.is_busy()
    finally:
        session.stop()


def test_agy_exit_before_ready_with_only_stderr_surfaces_clipped_stderr(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_stderr_only")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        text, ctx = rec.of("error")[0]
        assert ctx is p1
        assert "invalid model name" in text
        assert "run agy models" in text
        # Capped to a few lines (not all 6 stderr lines)
        assert "line6" not in text
        assert len(text.splitlines()) <= 5
        assert rec.of("queue")[-1][0] == 0
    finally:
        session.stop()


def test_agy_result_status_only_falls_back_to_stderr(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_result_status_only_with_stderr")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)

        assert _read_starts(counter_file) == 2
        assert "stderr explains the real cause" in rec.of("error")[0][0]
    finally:
        session.stop()


def test_agy_exit_before_ready_without_message_uses_exit_code(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_bare_exit")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        text, ctx = rec.of("error")[0]
        assert ctx is p1
        assert "code 7" in text
        assert rec.of("queue")[-1][0] == 0
    finally:
        session.stop()


def test_next_prompt_succeeds_after_fake_is_fixed(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_result_error")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)
        assert _read_starts(counter_file) == 2

        _set_mode(mode_file, "agy_ok")
        p2 = TurnContext(prompt="hello")
        session.submit(p2)
        rec.wait_for("done", 1, timeout=5.0)
        assert rec.of("done")[0] == ("ok: hello", p2)
        assert _read_starts(counter_file) == 3
    finally:
        session.stop()


def test_failed_warmup_does_not_loop_and_next_prompt_shows_reason(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_result_error")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        session.start()
        _wait_starts(counter_file, 1)
        time.sleep(0.4)
        assert _read_starts(counter_file) == 1
        assert not session.is_busy()

        p1 = TurnContext(prompt="after warmup")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        text, ctx = rec.of("error")[0]
        assert ctx is p1
        assert "gemini-4-helium-medium" in text
    finally:
        session.stop()


def test_cancel_during_retry_stops_it(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_slow_fail")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="waiting")
        session.submit(p1)
        _wait_starts(counter_file, 2, timeout=5.0)

        session.cancel_all()
        time.sleep(0.4)

        assert _read_starts(counter_file) == 2
        assert [ctx for _, ctx in rec.of("discarded")] == [p1]
        assert p1.outcome == "cancelled"
        assert rec.of("queue")[-1][0] == 0
        assert not session.is_busy()
    finally:
        session.stop()


def test_death_after_ready_still_restarts_as_before(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_ok")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="die_after_ready")
        p2 = TurnContext(prompt="after crash")
        session.submit(p1)
        session.submit(p2)
        rec.wait_for("error", 1, timeout=5.0)
        rec.wait_for("done", 1, timeout=5.0)

        # Death-after-ready keeps the existing non-blocking poll() path, which on Windows may
        # report None if stdout closes just before the process exit status is reaped.
        assert re.search(r"exited before answering \(code (?:9|None)\)\.", rec.of("error")[0][0])
        assert rec.of("done")[0] == ("ok: after crash", p2)
        assert _read_starts(counter_file) == 2
    finally:
        session.stop()


def test_successful_start_resets_failure_count(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_result_error")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        # Warm-up fails once (start #1)
        session.start()
        _wait_starts(counter_file, 1)
        time.sleep(0.3)
        assert _read_starts(counter_file) == 1

        # Fix fake: start #2 succeeds and resets the failure count
        _set_mode(mode_file, "agy_ok")
        p1 = TurnContext(prompt="recovered")
        session.submit(p1)
        rec.wait_for("done", 1, timeout=5.0)
        assert _read_starts(counter_file) == 2

        # Suspend and break fake again: must get a fresh 2 attempts (#3 and #4)
        assert session.suspend() is True
        _set_mode(mode_file, "agy_result_error")
        p2 = TurnContext(prompt="broken again")
        session.submit(p2)
        rec.wait_for("error", 1, timeout=5.0)
        time.sleep(0.3)
        assert _read_starts(counter_file) == 4
        assert "gemini-4-helium-medium" in rec.of("error")[0][0]
    finally:
        session.stop()


def test_claude_stderr_exit_before_init_is_bounded_and_shows_stderr(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "claude_stderr_exit")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdClaudeSession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        p2 = TurnContext(prompt="second")
        session.submit(p1)
        session.submit(p2)
        rec.wait_for("error", 2, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        for text, _ in rec.of("error"):
            assert "unknown model 'bad-claude'" in text
        assert rec.of("queue")[-1][0] == 0
        assert not session.is_busy()

        _set_mode(mode_file, "claude_ok")
        p3 = TurnContext(prompt="fixed")
        session.submit(p3)
        rec.wait_for("done", 1, timeout=5.0)
        assert rec.of("done")[0] == ("claude ok", p3)
    finally:
        session.stop()


def test_claude_result_error_before_init_is_bounded(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "claude_result_error_before_init")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdClaudeSession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        p2 = TurnContext(prompt="second")
        session.submit(p1)
        session.submit(p2)
        rec.wait_for("error", 2, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        for text, _ in rec.of("error"):
            assert "Invalid model: bad-claude" in text
        assert rec.of("queue")[-1][0] == 0
        assert session._start_failures == 0
    finally:
        session.stop()


def test_pi_stderr_exit_before_ready_is_bounded_and_shows_stderr(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "pi_stderr_exit")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdPiSession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        assert "Ollama refused connection" in rec.of("error")[0][0]
        assert rec.of("queue")[-1][0] == 0

        _set_mode(mode_file, "pi_ok")
        p2 = TurnContext(prompt="fixed")
        session.submit(p2)
        rec.wait_for("done", 1, timeout=5.0)
        assert rec.of("done")[0] == ("pi ok", p2)
    finally:
        session.stop()


def test_hermes_stderr_exit_surfaces_cli_message(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "hermes_stderr_exit")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdHermesSession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)

        assert _read_starts(counter_file) == 1
        assert "unknown hermes model" in rec.of("error")[0][0]
    finally:
        session.stop()


def test_auto_restart_false_unchanged_on_exit_before_ready(tmp_path):
    cmd, mode_file, counter_file = _setup_fake(tmp_path, "agy_result_error")
    signals = EngineSignals()
    rec = Recorder(signals)
    session = _NoRestartCmdAgySession(signals, _make_config(tmp_path), cmd)
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        assert session.lost_event.wait(timeout=5.0)
        rec.wait_for("discarded", 1, timeout=5.0)
        assert session.lost == ["exit"]
        assert _read_starts(counter_file) == 1
        assert rec.of("discarded")[0][1] is p1
    finally:
        session.stop()


def test_submit_during_on_exit_wait_respects_start_cap(tmp_path):
    """H4a: submit(p2) while _on_exit(proc2) joins stderr must not spawn a 3rd process."""
    script = tmp_path / "fake_agy_slow_stderr.py"
    counter_file = tmp_path / "starts.txt"
    script.write_text(textwrap.dedent("""\
        import json, os, sys, time
        counter = sys.argv[1]
        with open(counter, "a", encoding="utf-8") as cf:
            cf.write("1\\n")
        with open(counter, "r", encoding="utf-8") as cf:
            n = len(cf.readlines())
        sys.stdout.write(json.dumps({"event": "result", "result": {"status": "ERROR", "error": f"bad model attempt {n}"}}) + "\\n")
        sys.stdout.flush()
        sys.stdout.close()
        os.close(1)
        sys.stderr.write(f"stderr attempt {n}\\n")
        sys.stderr.flush()
        if n == 2:
            time.sleep(0.5)
        sys.exit(1)
    """), encoding="utf-8")

    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdAgySession(signals, _make_config(tmp_path), [PYTHON, str(script), str(counter_file)])
    try:
        p1 = TurnContext(prompt="p1")
        p2 = TurnContext(prompt="p2")
        session.submit(p1)

        deadline = time.time() + 5.0
        while time.time() < deadline:
            with session.lock:
                if session._start_failures == 2 and session.proc is None:
                    break
            time.sleep(0.01)
        assert session._start_failures == 2 and session.proc is None

        session.submit(p2)
        rec.wait_for("error", 2, timeout=5.0)
        time.sleep(0.4)

        assert _read_starts(counter_file) == 2
        assert [ctx for _, ctx in rec.of("error")] == [p1, p2]
        assert rec.of("queue")[-1][0] == 0
        assert session._start_failures == 0
    finally:
        session.stop()


def test_cancel_during_on_exit_wait_ready_on_spawn_cancels_turn(tmp_path):
    """H2: on ready_on_spawn engines, is_busy() stays True and cancel_all() cancels the turn during _on_exit wait."""
    from src.cli_session import EnginePool

    script = tmp_path / "fake_claude_wait.py"
    counter_file = tmp_path / "starts.txt"
    script.write_text(textwrap.dedent("""\
        import os, sys, time
        counter = sys.argv[1]
        with open(counter, "a", encoding="utf-8") as cf:
            cf.write("1\\n")
        sys.stdout.close()
        os.close(1)
        sys.stderr.write("Error: bad claude model\\n")
        sys.stderr.flush()
        time.sleep(0.5)
        sys.exit(3)
    """), encoding="utf-8")

    cfg = _make_config(tmp_path)
    pool = EnginePool(cfg)
    rec = Recorder(pool.signals)
    session = _CmdClaudeSession(pool.signals, cfg, [PYTHON, str(script), str(counter_file)])
    pool.engines["claude"] = session
    try:
        p1 = TurnContext(prompt="p1-only")
        session.submit(p1)

        deadline = time.time() + 5.0
        while time.time() < deadline:
            with session.lock:
                if session._start_failures == 1 and session.proc is None:
                    break
            time.sleep(0.01)
        assert session._start_failures == 1 and session.proc is None

        assert session.is_busy() is True
        assert pool.any_busy() is True
        assert pool.cancel_all() == 1
        time.sleep(0.8)

        assert _read_starts(counter_file) == 1
        assert p1.outcome == "cancelled"
        assert [ctx for _, ctx in rec.of("error")] == [p1]
        assert not session.is_busy()
    finally:
        session.stop()


def test_payload_error_on_ready_on_spawn_emits_error_and_unblocks_queue(tmp_path):
    """H3: _payload() raising on a healthy ready_on_spawn process must emit an error instead of wedging."""
    from src.pointing import ScreenCapture

    script = tmp_path / "healthy_claude.py"
    script.write_text(textwrap.dedent("""\
        import json, sys
        for line in sys.stdin:
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "model": "ok"}) + "\\n")
            sys.stdout.write(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok"}) + "\\n")
            sys.stdout.flush()
    """), encoding="utf-8")

    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdClaudeSession(signals, _make_config(tmp_path), [PYTHON, str(script)])
    try:
        missing_cap = ScreenCapture(
            path=str(tmp_path / "does_not_exist.jpg"),
            image_width=100, image_height=100,
            monitor_left=0, monitor_top=0, monitor_width=100, monitor_height=100,
        )
        p1 = TurnContext(prompt="bad-cap", capture=missing_cap)
        p2 = TurnContext(prompt="good-prompt", capture=None)
        session.submit(p1)
        rec.wait_for("error", 1, timeout=3.0)
        session.submit(p2)
        rec.wait_for("done", 1, timeout=3.0)

        assert [ctx for _, ctx in rec.of("error")] == [p1]
        assert rec.of("done")[0] == ("ok", p2)
        assert len(session.pending) == 0
        assert not session.is_busy()
    finally:
        session.stop()


def test_submit_after_exit_before_on_exit_respects_cap_and_no_leak(tmp_path):
    """H4b: submit(p2) while proc1.poll() is not None before _on_exit must not bypass cap or leak _proc_states."""
    script = tmp_path / "fast_die.py"
    counter_file = tmp_path / "starts.txt"
    script.write_text(textwrap.dedent("""\
        import sys
        with open(sys.argv[1], "a", encoding="utf-8") as cf:
            cf.write("1\\n")
        sys.stderr.write("bad model\\n")
        sys.stderr.flush()
        sys.exit(1)
    """), encoding="utf-8")

    gate = threading.Event()
    entered_loop = threading.Event()

    class _SlowExitAgy(_CmdAgySession):
        def _stdout_loop(self, proc):
            if not entered_loop.is_set():
                entered_loop.set()
                gate.wait(timeout=2.0)
            super()._stdout_loop(proc)

    signals = EngineSignals()
    rec = Recorder(signals)
    session = _SlowExitAgy(signals, _make_config(tmp_path), [PYTHON, str(script), str(counter_file)])
    try:
        p1 = TurnContext(prompt="p1")
        p2 = TurnContext(prompt="p2")
        session.submit(p1)
        assert entered_loop.wait(timeout=3.0)
        proc1 = session.proc
        proc1.wait(timeout=3.0)
        assert proc1.poll() is not None

        session.submit(p2)
        gate.set()

        rec.wait_for("error", 2, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        assert len(session._proc_states) == 0
        assert [ctx for _, ctx in rec.of("error")] == [p1, p2]
    finally:
        gate.set()
        session.stop()


def test_on_exit_retry_calls_start_under_lock(tmp_path):
    """M1: _on_exit() must hold self.lock across the _cancel_gen check and self.start() retry call."""
    cmd, _, counter_file = _setup_fake(tmp_path, "agy_result_error")
    lock_held_from_other_thread = []

    class _LockCheckAgy(_CmdAgySession):
        def start(self):
            if _read_starts(counter_file) == 1:
                result = []
                def probe():
                    got = self.lock.acquire(blocking=False)
                    if got:
                        self.lock.release()
                    result.append(not got)
                t = threading.Thread(target=probe)
                t.start()
                t.join(timeout=2.0)
                lock_held_from_other_thread.append(result[0])
            super().start()

    signals = EngineSignals()
    rec = Recorder(signals)
    session = _LockCheckAgy(signals, _make_config(tmp_path), cmd)
    try:
        session.submit(TurnContext(prompt="p1"))
        rec.wait_for("error", 1, timeout=5.0)
        assert lock_held_from_other_thread == [True]
    finally:
        session.stop()


def test_claude_subtype_only_result_surfaces_stderr_and_resets_failures(tmp_path):
    """M2: pre-ready subtype-only error result must surface stderr instead of bare subtype and reset _start_failures."""
    script = tmp_path / "claude_subtype.py"
    counter_file = tmp_path / "starts.txt"
    script.write_text(textwrap.dedent("""\
        import json, sys
        with open(sys.argv[1], "a", encoding="utf-8") as cf:
            cf.write("1\\n")
        sys.stderr.write("Error: model 'bad-claude' is not available\\n")
        sys.stderr.flush()
        sys.stdout.write(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True}) + "\\n")
        sys.stdout.flush()
        sys.exit(1)
    """), encoding="utf-8")

    signals = EngineSignals()
    rec = Recorder(signals)
    session = _CmdClaudeSession(signals, _make_config(tmp_path), [PYTHON, str(script), str(counter_file)])
    try:
        p1 = TurnContext(prompt="first")
        session.submit(p1)
        rec.wait_for("error", 1, timeout=5.0)
        time.sleep(0.4)

        assert _read_starts(counter_file) == 2
        text, ctx = rec.of("error")[0]
        assert ctx is p1
        assert "model 'bad-claude' is not available" in text
        assert session._start_failures == 0
    finally:
        session.stop()


def test_double_cancel_during_on_exit_wait_does_not_drop_p2(tmp_path):
    """R1 (recheck_2): double cancel during _on_exit(proc1)'s wait must not spawn proc2 or drop p2."""
    from src.cli_session import EnginePool

    script = tmp_path / "fake_claude_staggered.py"
    counter_file = tmp_path / "starts.txt"
    script.write_text(textwrap.dedent("""\
        import os, sys, time
        counter = sys.argv[1]
        with open(counter, "a", encoding="utf-8") as cf:
            cf.write("1\\n")
        with open(counter, "r", encoding="utf-8") as cf:
            n = len(cf.readlines())
        if n == 2:
            # Wait for p2 to be written to stdin so p2 becomes self.current.
            sys.stdin.readline()
        sys.stdout.close()
        os.close(1)
        sys.stderr.write(f"Error: bad model attempt {n}\\n")
        sys.stderr.flush()
        # proc1 waits 0.45s; proc2 waits 0.8s so an unguarded proc1 wakes up during proc2's wait.
        time.sleep(0.45 if n == 1 else (0.8 if n == 2 else 0.1))
        sys.exit(3)
    """), encoding="utf-8")

    cfg = _make_config(tmp_path)
    pool = EnginePool(cfg)
    rec = Recorder(pool.signals)
    session = _CmdClaudeSession(pool.signals, cfg, [PYTHON, str(script), str(counter_file)])
    pool.engines["claude"] = session
    try:
        p1 = TurnContext(prompt="p1")
        p2 = TurnContext(prompt="p2")
        session.submit(p1)

        deadline = time.time() + 5.0
        while time.time() < deadline:
            with session.lock:
                if session._start_failures == 1 and session.proc is None:
                    break
            time.sleep(0.01)
        assert session._start_failures == 1 and session.proc is None

        pool.cancel_all()
        session.cancel_all()
        session.submit(p2)

        rec.wait_for("error", 2, timeout=5.0)
        time.sleep(0.3)

        outcomes_p1 = [(text, ctx) for text, ctx in rec.of("error") if ctx is p1]
        outcomes_p2 = [(text, ctx) for text, ctx in rec.of("error") if ctx is p2]
        assert len(outcomes_p1) == 1 and p1.outcome == "cancelled"
        assert outcomes_p1[0][0] == "Cancelled."
        assert len(outcomes_p2) == 1 and p2.outcome == "error"
        assert "bad model" in outcomes_p2[0][0]
        assert _read_starts(counter_file) == 3
        assert not session.is_busy()
    finally:
        session.stop()


def test_engine_switch_during_on_exit_wait_keeps_p1_and_caps_starts(tmp_path):
    """R1 (recheck_3): switching engine away and back during _on_exit(proc1)'s wait must not spawn proc2/proc3 or drop p1."""
    from src.cli_session import EnginePool

    script = tmp_path / "fake_claude_switch.py"
    counter_file = tmp_path / "starts.txt"
    script.write_text(textwrap.dedent("""\
        import os, sys, time
        counter = sys.argv[1]
        with open(counter, "a", encoding="utf-8") as cf:
            cf.write("1\\n")
        with open(counter, "r", encoding="utf-8") as cf:
            n = len(cf.readlines())
        if n == 2:
            sys.stdin.readline()
        sys.stdout.close()
        os.close(1)
        sys.stderr.write(f"Error: bad model attempt {n}\\n")
        sys.stderr.flush()
        time.sleep(0.45 if n == 1 else 0.7)
        sys.exit(3)
    """), encoding="utf-8")

    # Stub agy so set_active_engine does not launch a real agy binary (test isolation).
    class _NoopAgy:
        def start(self):
            pass

        def suspend(self):
            return False

        def stop(self):
            pass

        def is_busy(self):
            return False

    cfg = _make_config(tmp_path)
    pool = EnginePool(cfg)
    rec = Recorder(pool.signals)
    session = _CmdClaudeSession(pool.signals, cfg, [PYTHON, str(script), str(counter_file)])
    pool.engines["claude"] = session
    pool.engines["agy"] = _NoopAgy()
    try:
        p1 = TurnContext(prompt="p1")
        p2 = TurnContext(prompt="p2")
        session.submit(p1)

        deadline = time.time() + 5.0
        while time.time() < deadline:
            with session.lock:
                if session._start_failures == 1 and session.proc is None:
                    break
            time.sleep(0.01)
        assert session._start_failures == 1 and session.proc is None

        pool.set_active_engine("agy")
        pool.set_active_engine("claude")
        session.submit(p2)

        rec.wait_for("error", 2, timeout=5.0)
        time.sleep(0.3)

        assert _read_starts(counter_file) == 2
        assert [ctx for _, ctx in rec.of("error")] == [p1, p2]
        assert (p1.outcome, p2.outcome) == ("error", "error")
        assert len(session._proc_states) == 0
        assert not session.is_busy()
    finally:
        session.stop()
