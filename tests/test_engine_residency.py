"""
Only the active engine stays resident (#018 AC #2), against the fake CLIs.

Covers the switch releasing the engine being left, the next prompt bringing it back, the
setting that keeps both warm, and that shutdown still retires everything (#034's guarantee
that no engine process from an app instance survives, including one restarted by a switch).
Run: python -m pytest tests/test_engine_residency.py
"""

import os
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.cli_session import AgySession, ClaudeSession, EnginePool, TurnContext
from src.config import ENGINE_CONFIG
from test_agy_session import Recorder
import pytest

FAKE_AGY = os.path.join(os.path.dirname(__file__), "fake_agy.py")
FAKE_CLAUDE = os.path.join(os.path.dirname(__file__), "fake_claude.py")


class FakeAgySession(AgySession):
    def _command(self):
        return [sys.executable, FAKE_AGY]


class FakeClaudeSession(ClaudeSession):
    def _command(self):
        return [sys.executable, FAKE_CLAUDE]


class FakeEnginePool(EnginePool):
    """The real pool, wired to the fake CLIs."""

    def __init__(self, config):
        super().__init__(config)
        self.engines = {
            "agy": FakeAgySession(self.signals, config),
            "claude": FakeClaudeSession(self.signals, config),
        }


def make_pool(tmp_path, **overrides):
    config = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path / "agy"),
        claude_workspace_dir=str(tmp_path / "claude"),
        profiles_dir=str(tmp_path / "engines"),
        **overrides,
    )
    pool = FakeEnginePool(config)
    return pool, Recorder(pool.signals)


def running(session) -> bool:
    return session.proc is not None and session.proc.poll() is None


def wait_until(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# ---- only one engine resident -------------------------------------------

@pytest.mark.medium
def test_launch_starts_only_the_active_engine(tmp_path):
    pool, _ = make_pool(tmp_path)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        assert not running(pool.engines["agy"]), "the inactive engine must not be started at launch"
    finally:
        pool.shutdown()


@pytest.mark.medium
def test_switching_suspends_the_engine_left_behind(tmp_path):
    pool, _ = make_pool(tmp_path)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        pool.set_active_engine("agy")
        assert wait_until(lambda: running(pool.engines["agy"]))
        assert not running(pool.engines["claude"]), "the engine left behind must be released"
    finally:
        pool.shutdown()


@pytest.mark.medium
def test_switching_back_restarts_and_still_answers(tmp_path):
    pool, rec = make_pool(tmp_path)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        pool.set_active_engine("agy")
        assert wait_until(lambda: not running(pool.engines["claude"]))

        pool.set_active_engine("claude")
        pool.send_prompt(TurnContext(prompt="where is the button"))
        rec.wait_for("done", 1)
        text, _ = rec.of("done")[0]
        assert "answer to where is the button" in text
        assert running(pool.engines["claude"]), "a suspended engine must come back on the next prompt"
    finally:
        pool.shutdown()


@pytest.mark.medium
def test_a_prompt_alone_restarts_a_suspended_engine(tmp_path):
    """submit() starts a stopped process, so the cold start is paid without an extra switch."""
    pool, rec = make_pool(tmp_path)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        assert pool.get_active_engine().suspend()
        assert not running(pool.engines["claude"])

        pool.send_prompt(TurnContext(prompt="still there"))
        rec.wait_for("done", 1)
        assert rec.of("done"), "the restarted engine must answer"
        assert running(pool.engines["claude"])
    finally:
        pool.shutdown()


@pytest.mark.medium
def test_setting_keeps_both_engines_warm(tmp_path):
    pool, _ = make_pool(tmp_path, keep_inactive_engine_resident=True)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        pool.set_active_engine("agy")
        assert wait_until(lambda: running(pool.engines["agy"]))
        time.sleep(0.2)
        assert running(pool.engines["claude"]), "with the setting on, the previous engine stays warm"
    finally:
        pool.shutdown()


# ---- suspend refuses to drop work ---------------------------------------

@pytest.mark.medium
def test_suspend_refuses_while_a_turn_is_running(tmp_path):
    pool, rec = make_pool(tmp_path)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        session = pool.get_active_engine()
        session.submit(TurnContext(prompt="slowend"))  # fake_claude delays its result
        assert wait_until(lambda: session.current is not None)
        assert session.suspend() is False
        assert running(session), "an engine mid-turn must not be released"
        rec.wait_for("done", 1)
    finally:
        pool.shutdown()


@pytest.mark.medium
def test_switching_mid_turn_leaves_the_busy_engine_alone(tmp_path):
    pool, rec = make_pool(tmp_path)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        claude = pool.engines["claude"]
        claude.submit(TurnContext(prompt="slowend"))
        assert wait_until(lambda: claude.current is not None)

        pool.set_active_engine("agy")
        assert running(claude), "a switch must not cancel a turn already running"
        rec.wait_for("done", 1)
        assert rec.of("done"), "the in-flight turn still answers after the switch"
    finally:
        pool.shutdown()


# ---- shutdown still retires everything (#034) ---------------------------

@pytest.mark.medium
def test_shutdown_stops_every_engine_including_restarted_ones(tmp_path):
    pool, _ = make_pool(tmp_path)
    pool.start()
    assert wait_until(lambda: running(pool.engines["claude"]))
    pool.set_active_engine("agy")
    assert wait_until(lambda: running(pool.engines["agy"]))
    pool.set_active_engine("claude")
    assert wait_until(lambda: running(pool.engines["claude"]))

    pool.shutdown()
    for name, session in pool.engines.items():
        assert wait_until(lambda: not running(session)), f"{name} survived shutdown"
        assert session.stopping, f"{name} must be retired, not merely suspended"


@pytest.mark.medium
def test_suspend_is_not_permanent_but_stop_is(tmp_path):
    pool, _ = make_pool(tmp_path)
    try:
        pool.start()
        session = pool.get_active_engine()
        assert wait_until(lambda: running(session))
        session.suspend()
        assert not session.stopping, "suspend must leave the session usable"
        session.start()
        assert wait_until(lambda: running(session))
        session.stop()
        assert session.stopping
        session.start()
        time.sleep(0.2)
        assert not running(session), "a stopped session must stay stopped"
    finally:
        pool.shutdown()


@pytest.mark.medium
def test_generation_increments_on_start_and_recycle_and_is_recorded_on_context(tmp_path):
    pool, rec = make_pool(tmp_path, claude_turns_per_session=2)
    try:
        claude = pool.engines["claude"]
        assert claude.generation == 0

        pool.start()
        assert wait_until(lambda: running(claude))
        assert claude.generation == 1

        ctx1 = TurnContext(prompt="first in gen 1")
        pool.send_prompt(ctx1)
        rec.wait_for("done", 1)
        assert ctx1.generation == 1
        assert claude.generation == 1

        # Second turn triggers a recycle at completion (claude_turns_per_session=2),
        # which increments claude.generation to 2, while ctx2 keeps generation 1.
        ctx2 = TurnContext(prompt="second in gen 1")
        pool.send_prompt(ctx2)
        rec.wait_for("done", 2)
        assert wait_until(lambda: claude.generation == 2)
        assert ctx2.generation == 1

        ctx3 = TurnContext(prompt="first in gen 2")
        pool.send_prompt(ctx3)
        rec.wait_for("done", 3)
        assert ctx3.generation == 2
        assert claude.generation == 2

        # Suspending and restarting begins generation 3.
        # Claude emits `done` on the assistant event before `result` clears
        # `current`, so wait until the turn finishes before calling suspend().
        assert wait_until(lambda: not claude.is_busy())
        assert claude.suspend() is True
        ctx4 = TurnContext(prompt="first in gen 3")
        pool.send_prompt(ctx4)
        rec.wait_for("done", 4)
        assert ctx4.generation == 3
        assert claude.generation == 3
    finally:
        pool.shutdown()


@pytest.mark.medium
def test_hermes_generation_recycle_and_resets_on_error_and_crash(tmp_path):
    from src.cli_session import EngineSignals, HermesSession

    fake_hermes = os.path.join(os.path.dirname(__file__), "fake_hermes.py")

    class FakeHermesSession(HermesSession):
        crash_next = False

        def _cli_prefix(self):
            if self.crash_next:
                return [sys.executable, "-c", "import sys; sys.exit(2)"]
            return [sys.executable, fake_hermes, "chat"]

    config = replace(
        ENGINE_CONFIG,
        hermes_workspace_dir=str(tmp_path / "hermes_ws"),
        profiles_dir=str(tmp_path / "engines"),
        hermes_turns_per_session=2,
    )
    signals = EngineSignals()
    session = FakeHermesSession(signals, config)
    rec = Recorder(signals)

    def idle():
        with session.lock:
            return session.proc is None and session.current is None

    try:
        assert session.generation == 0

        # Generation 1, turn 1
        c1 = TurnContext(prompt="gen1 turn1")
        session.submit(c1)
        rec.wait_for("done", 1)
        assert wait_until(idle)
        assert c1.generation == 1
        assert session.generation == 1
        assert session.turns_in_session == 1
        assert session.current_session_id == "session_auto_123"

        # Generation 1, turn 2 -> hits hermes_turns_per_session=2 and recycles to generation 2
        c2 = TurnContext(prompt="gen1 turn2")
        session.submit(c2)
        rec.wait_for("done", 2)
        assert wait_until(idle)
        assert c2.generation == 1
        assert session.generation == 2
        assert session.turns_in_session == 0
        assert session.current_session_id is None

        # Generation 2 gets a full 2 turns before recycling to generation 3
        c3 = TurnContext(prompt="gen2 turn1")
        session.submit(c3)
        rec.wait_for("done", 3)
        assert wait_until(idle)
        assert c3.generation == 2
        assert session.generation == 2
        assert session.turns_in_session == 1
        assert session.current_session_id == "session_auto_123"

        c4 = TurnContext(prompt="gen2 turn2")
        session.submit(c4)
        rec.wait_for("done", 4)
        assert wait_until(idle)
        assert c4.generation == 2
        assert session.generation == 3
        assert session.turns_in_session == 0
        assert session.current_session_id is None

        # Generation 3: error result in _handle_event resets session and increments generation once
        c5 = TurnContext(prompt="error query")
        session.submit(c5)
        rec.wait_for("error", 1)
        assert wait_until(idle)
        assert c5.generation == 3
        assert session.generation == 4
        assert session.turns_in_session == 0
        assert session.current_session_id is None

        # Generation 4: crash exit (_on_exit with code != 0 and no result event) increments generation
        session.crash_next = True
        c6 = TurnContext(prompt="crash query")
        session.submit(c6)
        rec.wait_for("error", 2)
        assert wait_until(idle)
        assert c6.generation == 4
        assert session.generation == 5
        assert session.turns_in_session == 0
        assert session.current_session_id is None
    finally:
        session.stop()




# ---- recycle_when_idle (P5 S2 Decision 8) --------------------------------

class DummyRecycleSession:
    def __init__(self, busy=False):
        self._busy = busy
        self.suspended = 0
        self.submitted = []

    def is_busy(self):
        return self._busy

    def suspend(self):
        self.suspended += 1
        return True

    def submit(self, context):
        self.submitted.append(context)
        return True


def test_recycle_when_idle_on_idle_session_calls_suspend():
    pool = EnginePool()
    session = DummyRecycleSession(busy=False)
    pool.engines = {"claude": session}
    assert pool.recycle_when_idle("claude") is True
    assert session.suspended == 1
    assert "claude" not in pool._recycle_pending


def test_recycle_when_idle_on_busy_session_defers_and_handles_send_prompt():
    pool = EnginePool()
    session = DummyRecycleSession(busy=True)
    pool.engines = {"claude": session}
    pool.active_engine_key = "claude"

    # Busy: doesn't call suspend, returns False, records pending
    assert pool.recycle_when_idle("claude") is False
    assert session.suspended == 0
    assert "claude" in pool._recycle_pending

    # If still busy when send_prompt called: does not suspend or drop turn
    ctx1 = TurnContext(prompt="turn while busy")
    assert pool.send_prompt(ctx1) is True
    assert session.suspended == 0
    assert session.submitted == [ctx1]
    assert "claude" not in pool._recycle_pending

    # Re-queue recycle; once idle, the next prompt suspends first, then submits
    assert pool.recycle_when_idle("claude") is False
    assert "claude" in pool._recycle_pending
    session._busy = False

    ctx2 = TurnContext(prompt="turn after idle")
    assert pool.send_prompt(ctx2) is True
    assert session.suspended == 1
    assert session.submitted == [ctx1, ctx2]
    assert "claude" not in pool._recycle_pending


def test_recycle_when_idle_unknown_key_returns_false():
    pool = EnginePool()
    assert pool.recycle_when_idle("nonexistent") is False
    assert len(pool._recycle_pending) == 0


@pytest.mark.medium
def test_recycle_when_idle_live_fake_process(tmp_path):
    pool, _ = make_pool(tmp_path)
    try:
        pool.start()
        assert wait_until(lambda: running(pool.engines["claude"]))
        assert not pool.engines["claude"].is_busy()
        assert pool.recycle_when_idle("claude") is True
        assert not running(pool.engines["claude"])
    finally:
        pool.shutdown()
