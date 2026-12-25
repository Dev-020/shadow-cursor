"""
#063 MM1 step 4: `MiddlemanHost` (src/middleman/host.py) with a fake session factory: the lazy
start, the queue, the idle stop (injected clock and timer, no real sleeps), a lost session and the
next start, cancel, the engine switch, `enabled` off, a start failure, a listener that raises,
shutdown twice, and the locking rule (no session method, timer call or listener call while the host's
lock is held). One test runs the real MiddlemanSession against tests/fake_middleman.py end to end.

Run: python -m pytest tests/test_middleman_host.py
"""

import os
import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest

pytestmark = pytest.mark.usefixtures("orchestrator_on")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ENGINE_CONFIG, MiddlemanConfig, OrchestrationConfig
from src.middleman import host as host_module
from src.middleman.access import AccessError, ReadAccess
from src.middleman.host import (
    NEW_SESSION_NOTICE,
    NO_ROOTS_NOTICE,
    MiddlemanHost,
    failure_reason,
)
from src.pointing import ScreenCapture

REPO = "C:/work/repo"


class Ctx:
    """What the fake context factory makes: identity matters, nothing else does."""

    def __init__(self, prompt, capture, exchange_id):
        self.prompt = prompt
        self.capture = capture
        self.exchange_id = exchange_id

    def __repr__(self):
        return f"Ctx({self.prompt!r})"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeTimer:
    def __init__(self, owner, interval, function):
        self.owner = owner
        self.interval = interval
        self.function = function
        self.started = False
        self.cancelled = False

    def start(self):
        self.owner.check_unlocked("timer.start")
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        """What the timer thread does, even when the timer was cancelled (a late firing)."""
        self.function()


class FakeTimers:
    def __init__(self):
        self.timers = []
        self.host = None
        self.violations = []

    def create(self, interval, function):
        timer = FakeTimer(self, interval, function)
        self.timers.append(timer)
        return timer

    def check_unlocked(self, what, *, listener=False):
        """Records a violation when the host's `_lock` is held. A listener call must also be made
        without `_start_lock` (finding 12); the session's `start` and the factory legitimately run
        inside it, so only listener calls are held to that."""
        if self.host is None:
            return
        if self.host._lock._is_owned() or (listener and self.host._start_lock._is_owned()):
            self.violations.append(what)

    @property
    def last(self):
        return self.timers[-1]

    @property
    def idle(self):
        """The idle timers (100 s in these tests), apart from the start timeout's (60 s)."""
        return [t for t in self.timers if t.interval == 100.0]

    @property
    def start_timeouts(self):
        return [t for t in self.timers if t.interval == 60.0]


class FakeSession:
    """The session the host drives: records what it was asked, and lets a test report events
    through `self.events`, the way the real session's threads do."""

    def __init__(self, engine, access, events, owner):
        self.engine = engine
        self.access = access
        self.events = events
        self.owner = owner
        self.model = f"model-{engine}"
        self.effort = "high" if engine == "claude" else None
        self.session_id = f"s-{len(owner.sessions) + 1}"
        self.raw_stream_path = f"C:/streams/{self.session_id}.jsonl"
        self.start_error = None
        self.on_start = None
        self.accept = True
        self.started = 0
        self.stopped = 0
        self.submitted = []
        self.stop_gate = None  # a threading.Event: stop() waits for it (to hold a thread inside stop)
        self.in_stop = threading.Event()

    def start(self):
        self.owner.check_unlocked("session.start")
        self.started += 1
        if self.on_start:
            self.on_start(self)
        if self.start_error is not None:
            raise self.start_error

    def submit(self, context):
        self.owner.check_unlocked("session.submit")
        self.submitted.append(context)
        return self.accept

    def stop(self):
        self.owner.check_unlocked("session.stop")
        self.stopped += 1
        self.in_stop.set()
        if self.stop_gate is not None:
            self.stop_gate.wait(10)


class Listener:
    """Records every call; wait_for blocks until one arrives (for the threaded tests)."""

    def __init__(self, owner):
        self.owner = owner
        self.calls = []
        self.changed = threading.Condition()

    def _add(self, *call):
        self.owner.check_unlocked(call[0], listener=True)
        with self.changed:
            self.calls.append(call)
            self.changed.notify_all()

    def on_session_started(self, info):
        self._add("on_session_started", info)

    def on_session_ended(self, reason):
        self._add("on_session_ended", reason)

    def on_turn_started(self, context):
        self._add("on_turn_started", context)

    def on_text(self, context, delta):
        self._add("on_text", context, delta)

    def on_tool(self, context, name):
        self._add("on_tool", context, name)

    def on_denial(self, context, tool, detail):
        self._add("on_denial", context, tool, detail)

    def on_status(self, context, text):
        self._add("on_status", context, text)

    def on_turn_ended(self, context, text, error):
        self._add("on_turn_ended", context, text, error)

    def on_context(self, tokens):
        self._add("on_context", tokens)

    def on_notice(self, text):
        self._add("on_notice", text)

    def on_look(self, context, capture, refused):
        self._add("on_look", context, capture, refused)

    def on_elevation(self, context, goal, notes, target):
        self._add("on_elevation", context, goal, notes, target)

    def on_artifact(self, context, record):
        self._add("on_artifact", context, record)

    def of(self, name):
        with self.changed:
            return [c[1:] for c in self.calls if c[0] == name]

    def names(self):
        with self.changed:
            return [c[0] for c in self.calls]

    def wait_for(self, name, count=1, timeout=15.0):
        deadline = time.time() + timeout
        with self.changed:
            while len([c for c in self.calls if c[0] == name]) < count:
                remaining = deadline - time.time()
                assert remaining > 0, f"timed out waiting for {count} {name}: {self.calls}"
                self.changed.wait(remaining)


class Rig:
    """A host with a fake session factory, listener, clock and timers."""

    def __init__(self, *, access=None, listener=None, **config_fields):
        self.sessions = []
        self.clock = FakeClock()
        self.timers = FakeTimers()
        self.listener = listener or Listener(self.timers)
        self.access = access if access is not None else ReadAccess(roots=(REPO,))
        self.access_calls = 0
        self.fail_factory = None
        fields = {"enabled": True, "engine": "claude", "idle_stop_sec": 100.0, "read_roots": ()}
        fields.update(config_fields)
        self.config = MiddlemanConfig(**fields)
        self.host = MiddlemanHost(
            self.listener, config=self.config, orchestration_config=OrchestrationConfig(target_repo=None),
            session_factory=self._factory, access_builder=self._access,
            context_factory=Ctx, clock=self.clock, timer_factory=self.timers.create,
        )
        self.timers.host = self.host

    def check_unlocked(self, what):
        self.timers.check_unlocked(what)

    def _access(self, config, orchestration_config):
        self.check_unlocked("access_builder")
        self.access_calls += 1
        if isinstance(self.access, Exception):
            raise self.access
        return self.access

    def _factory(self, engine, access, events):
        self.check_unlocked("session_factory")
        if self.fail_factory is not None:
            raise self.fail_factory
        session = FakeSession(engine, access, events, self)
        self.sessions.append(session)
        return session

    @property
    def session(self):
        return self.sessions[-1]

    def start(self, prompt="first"):
        """Submits a prompt and makes the session ready."""
        result = self.host.submit(prompt)
        assert result == {"queued": True}, result
        self.session.events.on_started()
        return result

    def finish_turn(self, text="answer", error=None, session=None):
        (session or self.session).events.on_turn_ended(text, error)

    def assert_clean_locking(self):
        assert self.timers.violations == []


@pytest.fixture
def rig():
    return Rig()


# ---- import ------------------------------------------------------------------------------------


@pytest.mark.medium
def test_importing_the_host_imports_no_qt():
    code = ("import sys; import src.middleman.host; "
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('PyQt6', 'PyQt5', 'PySide6', 'PySide2')); "
            "sys.exit(0 if not bad else 'imported: ' + repr(bad))")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            cwd=os.path.join(os.path.dirname(__file__), ".."))
    assert result.returncode == 0, result.stderr or result.stdout


def test_the_hosts_events_object_has_every_method_the_session_calls():
    from src.middleman.session import MiddlemanEvents

    wanted = {name for name in dir(MiddlemanEvents) if name.startswith("on_")}
    assert wanted <= {name for name in dir(host_module._SessionEvents) if name.startswith("on_")}


# ---- lazy start and the queue --------------------------------------------------------------------


def test_nothing_starts_until_the_first_prompt(rig):
    assert rig.sessions == [] and rig.access_calls == 0
    assert rig.host.state()["session"] is False


def test_the_first_prompt_builds_the_access_and_session_and_starts_it(rig):
    result = rig.host.submit("hello", capture="CAP", exchange_id="ex-1")
    assert result == {"queued": True}
    assert rig.access_calls == 1 and len(rig.sessions) == 1
    session = rig.session
    assert session.engine == "claude" and session.access is rig.access and session.started == 1
    assert session.submitted == []  # handed over once the session says it is ready
    assert rig.listener.names() == []
    session.events.on_started()
    [ctx] = session.submitted
    assert (ctx.prompt, ctx.capture, ctx.exchange_id) == ("hello", "CAP", "ex-1")
    assert rig.listener.of("on_turn_started") == [(ctx,)]
    [(info,)] = rig.listener.of("on_session_started")
    assert info["engine"] == "claude" and info["model"] == "model-claude" and info["effort"] == "high"
    assert info["roots"] == [REPO] and info["reads_nothing"] is False
    assert info["session_id"] == "s-1" and info["raw_stream_path"].endswith("s-1.jsonl")
    assert rig.listener.names() == ["on_session_started", "on_turn_started"]
    assert rig.listener.of("on_notice") == []  # the very first session sends no notice
    rig.assert_clean_locking()


def test_a_prompt_while_a_session_exists_queues_behind_the_running_turn(rig):
    rig.start("one")
    for prompt in ("two", "three"):
        assert rig.host.submit(prompt) == {"queued": True}
    assert len(rig.sessions) == 1 and rig.access_calls == 1
    assert [c.prompt for c in rig.session.submitted] == ["one"]  # one turn in flight
    state = rig.host.state()
    assert state["running"] is True and state["queued"] == 2
    rig.finish_turn("a1")
    assert [c.prompt for c in rig.session.submitted] == ["one", "two"]
    rig.finish_turn("a2")
    rig.finish_turn("a3")
    assert [c.prompt for c in rig.session.submitted] == ["one", "two", "three"]
    ended = rig.listener.of("on_turn_ended")
    assert [(c.prompt, text, error) for c, text, error in ended] == [("one", "a1", None), ("two", "a2", None),
                                                                      ("three", "a3", None)]
    started = [c.prompt for (c,) in rig.listener.of("on_turn_started")]
    assert started == ["one", "two", "three"]
    assert rig.host.state()["running"] is False and rig.host.state()["queued"] == 0
    rig.assert_clean_locking()


def test_turn_started_comes_before_the_turns_events_and_ended_before_the_next_start(rig):
    rig.start("one")
    rig.host.submit("two")
    events = rig.session.events
    events.on_text("hel")
    events.on_text("lo")
    rig.finish_turn("hello")
    names = rig.listener.names()
    assert names == ["on_session_started", "on_turn_started", "on_text", "on_text", "on_turn_ended",
                     "on_turn_started"]


def test_events_carry_the_running_turns_context(rig):
    rig.start("one")
    [ctx] = rig.session.submitted
    events = rig.session.events
    events.on_text("hi")
    events.on_tool_call("Read")
    events.on_denial("Read", "C:/x/.env")
    events.on_status("compacting")
    assert rig.listener.of("on_text") == [(ctx, "hi")]
    assert rig.listener.of("on_tool") == [(ctx, "Read")]
    assert rig.listener.of("on_denial") == [(ctx, "Read", "C:/x/.env")]
    assert rig.listener.of("on_status") == [(ctx, "compacting")]


def test_events_with_no_running_turn_are_dropped(rig):
    rig.start("one")
    rig.finish_turn()
    rig.session.events.on_text("stray")
    rig.session.events.on_tool_call("Read")
    assert rig.listener.of("on_text") == [] and rig.listener.of("on_tool") == []


def test_the_context_size_is_reported_and_kept_for_state(rig):
    rig.start("one")
    assert rig.host.state()["context"] is None
    rig.session.events.on_context(9760)
    assert rig.listener.of("on_context") == [(9760,)]
    assert rig.host.state()["context"] == 9760


def test_a_turn_that_ends_in_an_error_leaves_the_session_running(rig):
    rig.start("one")
    rig.host.submit("two")
    rig.finish_turn(None, "Not logged in")
    assert rig.listener.of("on_turn_ended")[0][1:] == (None, "Not logged in")
    assert [c.prompt for c in rig.session.submitted] == ["one", "two"]
    assert rig.session.stopped == 0


def test_compaction_and_not_signed_in_become_notices(rig):
    rig.start("one")
    rig.session.events.on_compacted(195223, 50204)
    rig.session.events.on_not_logged_in("Run once: python -m src.engine_profiles login agents")
    notices = [text for (text,) in rig.listener.of("on_notice")]
    assert notices[0] == "The engine compacted its context (195,223 to 50,204 tokens)."
    assert notices[1].endswith("login agents")
    assert rig.host.state()["context"] == 50204


def test_state_reports_the_engine_model_effort_and_roots(rig):
    state = rig.host.state()
    assert state == {"engine": "claude", "model": "claude-opus-5-5", "effort": "high", "running": False,
                     "queued": 0, "context": None, "roots": [], "session": False}
    rig.start("one")
    assert rig.host.state()["roots"] == [REPO] and rig.host.state()["session"] is True
    agy = Rig(engine="agy")
    assert agy.host.state()["model"] == "gemini-helium-medium" and agy.host.state()["effort"] is None


# ---- notices -------------------------------------------------------------------------------------


def test_no_roots_sends_one_notice_per_session_start_before_the_session_started(rig):
    rig = Rig(access=ReadAccess())
    rig.start("one")
    assert rig.listener.names()[:3] == ["on_notice", "on_session_started", "on_turn_started"]
    assert rig.listener.of("on_notice") == [(NO_ROOTS_NOTICE,)]
    assert rig.listener.of("on_session_started")[0][0]["reads_nothing"] is True
    rig.finish_turn()
    rig.host.submit("two")  # same session: no second notice
    assert rig.listener.of("on_notice") == [(NO_ROOTS_NOTICE,)]
    rig.host.cancel()
    rig.start("three")
    assert [t for (t,) in rig.listener.of("on_notice")] == [NO_ROOTS_NOTICE, NEW_SESSION_NOTICE, NO_ROOTS_NOTICE]


def test_the_notice_text_is_exactly_the_briefs():
    assert NEW_SESSION_NOTICE == "A new session started; it doesn't remember the earlier conversation yet."


# ---- the idle stop -------------------------------------------------------------------------------


def test_an_idle_timer_is_armed_when_a_turn_ends_with_nothing_queued(rig):
    rig.start("one")
    assert rig.timers.idle == []  # nothing yet: a turn is running
    rig.finish_turn()
    [timer] = rig.timers.idle
    assert timer.interval == 100.0 and timer.started and not timer.cancelled
    rig.assert_clean_locking()


def test_the_idle_stop_ends_the_session_and_the_next_prompt_starts_a_new_one(rig):
    rig.start("one")
    rig.finish_turn()
    rig.clock.advance(100)
    rig.timers.last.fire()
    first = rig.session
    assert first.stopped == 1
    assert rig.listener.of("on_session_ended") == [("idle",)]
    assert rig.host.state()["session"] is False
    rig.start("two")
    assert len(rig.sessions) == 2 and rig.session is not first
    assert rig.listener.of("on_notice") == [(NEW_SESSION_NOTICE,)]
    assert rig.host.state()["context"] is None  # a new session starts with an empty context
    rig.assert_clean_locking()


def test_no_idle_stop_while_a_turn_is_running_or_queued(rig):
    rig.start("one")
    rig.finish_turn()
    old = rig.timers.last
    rig.host.submit("two")  # a new turn begins: the timer is disarmed
    assert old.cancelled
    rig.clock.advance(500)
    old.fire()  # a late firing of the cancelled timer
    assert rig.session.stopped == 0 and rig.listener.of("on_session_ended") == []
    rig.host.submit("three")  # queued behind the running one
    old.fire()
    assert rig.session.stopped == 0
    rig.finish_turn()  # "two" ends with "three" still queued: no timer for that
    assert len(rig.timers.idle) == 1
    rig.finish_turn()  # "three" ends, nothing left: armed again
    assert len(rig.timers.idle) == 2 and rig.timers.last.interval == 100.0
    old.fire()  # the first timer is stale now
    rig.clock.advance(100)
    assert rig.session.stopped == 0
    rig.timers.last.fire()
    assert rig.session.stopped == 1


def test_a_timer_that_fires_early_waits_out_the_rest(rig):
    rig.start("one")
    rig.finish_turn()
    rig.clock.advance(60)
    rig.timers.last.fire()
    assert rig.session.stopped == 0
    again = rig.timers.last
    assert again.interval == pytest.approx(40.0) and again.started
    rig.clock.advance(40)
    again.fire()
    assert rig.session.stopped == 1 and rig.listener.of("on_session_ended") == [("idle",)]


def test_a_timer_that_fires_after_a_loss_or_shutdown_does_nothing(rig):
    rig.start("one")
    rig.finish_turn()
    timer = rig.timers.last
    rig.clock.advance(100)
    rig.session.events.on_process_exit("exit")
    ended = len(rig.listener.of("on_session_ended"))
    timer.fire()
    assert len(rig.listener.of("on_session_ended")) == ended
    rig.start("two")
    rig.finish_turn()
    timer = rig.timers.last
    rig.clock.advance(100)
    rig.host.shutdown()
    calls = len(rig.listener.calls)
    timer.fire()
    assert len(rig.listener.calls) == calls and rig.session.stopped == 1


def test_the_idle_stop_leaves_a_later_late_timer_for_a_replaced_session_alone(rig):
    rig.start("one")
    rig.finish_turn()
    stale = rig.timers.last
    rig.host.cancel()
    rig.start("two")
    rig.clock.advance(1000)
    stale.fire()
    assert rig.session.stopped == 0 and rig.host.state()["session"] is True


# ---- a lost session --------------------------------------------------------------------------------


def test_a_lost_session_ends_and_fails_the_running_and_queued_turns(rig):
    rig.start("one")
    rig.host.submit("two")
    rig.host.submit("three")
    first = rig.session
    first.events.on_process_exit("exit")
    assert rig.listener.of("on_session_ended") == [("exit",)]
    ended = rig.listener.of("on_turn_ended")
    assert [(c.prompt, text) for c, text, _ in ended] == [("one", None), ("two", None), ("three", None)]
    assert all(error and "exited" in error for _, _, error in ended)
    names = rig.listener.names()
    assert names.index("on_session_ended") < names.index("on_turn_ended")
    assert first.stopped == 1
    assert rig.host.state() == {**rig.host.state(), "session": False, "running": False, "queued": 0}
    rig.assert_clean_locking()


def test_the_next_prompt_after_a_loss_starts_a_new_session_with_the_notice(rig):
    rig.start("one")
    rig.session.events.on_process_exit("timeout")
    assert "in time" in rig.listener.of("on_turn_ended")[0][2]
    rig.start("two")
    assert len(rig.sessions) == 2
    assert rig.listener.of("on_notice") == [(NEW_SESSION_NOTICE,)]
    assert [c.prompt for c in rig.session.submitted] == ["two"]


def test_events_from_a_dead_session_are_ignored(rig):
    rig.start("one")
    dead = rig.session
    dead.events.on_process_exit("exit")
    rig.start("two")
    before = len(rig.listener.calls)
    dead.events.on_text("ghost")
    dead.events.on_context(5)
    dead.events.on_turn_ended("ghost", None)
    dead.events.on_process_exit("exit")
    assert len(rig.listener.calls) == before
    assert rig.host.state()["running"] is True and rig.host.state()["context"] is None


def test_a_session_that_refuses_the_prompt_counts_as_lost(rig):
    rig.host.submit("one")
    rig.session.accept = False
    rig.session.events.on_started()
    assert rig.listener.of("on_session_ended") == [("ended",)]
    [(ctx, text, error)] = rig.listener.of("on_turn_ended")
    assert ctx.prompt == "one" and text is None and "ended" in error


# ---- cancel ----------------------------------------------------------------------------------------


def test_cancel_ends_the_running_turn_and_the_queue_and_the_session(rig):
    rig.start("one")
    rig.host.submit("two")
    rig.host.submit("three")
    first = rig.session
    assert rig.host.cancel() == 3
    assert first.stopped == 1
    assert rig.listener.of("on_session_ended") == [("cancelled",)]
    assert [(c.prompt, t, e) for c, t, e in rig.listener.of("on_turn_ended")] == [
        ("one", None, "Cancelled."), ("two", None, "Cancelled."), ("three", None, "Cancelled.")]
    first.events.on_turn_ended("late", None)  # nothing from the stopped session counts
    assert len(rig.listener.of("on_turn_ended")) == 3
    rig.start("four")
    assert len(rig.sessions) == 2 and rig.listener.of("on_notice") == [(NEW_SESSION_NOTICE,)]
    rig.assert_clean_locking()


def test_cancel_with_no_session_does_nothing(rig):
    assert rig.host.cancel() == 0
    assert rig.listener.calls == []

# ---- target change ---------------------------------------------------------------------------------


def test_end_session_for_target_change_ends_running_and_queued_turns(rig):
    from src.middleman.host import TARGET_CHANGED_NOTICE

    rig.start("one")
    rig.host.submit("two")
    rig.host.submit("three")
    first = rig.session
    assert rig.host.end_session_for_target_change() == 3
    assert first.stopped == 1
    assert rig.listener.of("on_session_ended") == [("target_changed",)]
    assert rig.listener.of("on_notice") == [(TARGET_CHANGED_NOTICE,)]
    assert [(c.prompt, t, e) for c, t, e in rig.listener.of("on_turn_ended")] == [
        ("one", None, "Cancelled: the target folder changed."),
        ("two", None, "Cancelled: the target folder changed."),
        ("three", None, "Cancelled: the target folder changed."),
    ]
    rig.assert_clean_locking()


def test_end_session_for_target_change_with_no_session_does_nothing(rig):
    assert rig.host.end_session_for_target_change() == 0
    assert rig.listener.of("on_notice") == []
    assert rig.listener.calls == []


@pytest.mark.medium
def test_target_switch_ends_session_and_subsequent_turn_reads_updated_target_repo(tmp_path):
    import subprocess
    from src.middleman.access import build_read_access
    from src.orchestration.target import TargetState
    from src.config import OrchestrationConfig

    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    repo1.mkdir()
    repo2.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo1), check=True, capture_output=True)
    subprocess.run(["git", "init"], cwd=str(repo2), check=True, capture_output=True)

    orch_config = OrchestrationConfig(target_repo=str(repo1))
    target_state = TargetState(
        settings_file=str(tmp_path / "settings.json"),
        config=orch_config,
        cwd_repo=lambda: str(repo1),
    )

    rig = Rig()
    rig.host._orchestration_config = orch_config
    rig.host._access_builder = lambda config, oc: build_read_access(config, oc, cwd_repo=lambda: None)
    target_state.add_listener(lambda old, new: rig.host.end_session_for_target_change())

    rig.start("turn-one")
    assert str(repo1.resolve()) in [os.path.realpath(r) for r in rig.session.access.roots]

    res = target_state.switch(str(repo2))
    assert res.get("switched") == os.path.realpath(str(repo2))
    assert rig.listener.of("on_session_ended") == [("target_changed",)]
    assert not target_state.is_trusted(str(repo2))

    rig.start("turn-two")
    assert str(repo2.resolve()) in [os.path.realpath(r) for r in rig.session.access.roots]


# ---- the engine switch -----------------------------------------------------------------------------


def test_switch_engine_stops_the_session_and_the_next_prompt_starts_on_the_new_engine(rig):
    rig.start("one")
    first = rig.session
    assert rig.host.switch_engine("AGY") == {"engine": "agy"}
    assert first.stopped == 1
    assert rig.listener.of("on_session_ended") == [("switched",)]
    assert rig.listener.of("on_turn_ended")[0][1:] == (None, "Cancelled: the engine was switched.")
    assert rig.host.state()["engine"] == "agy" and rig.host.state()["model"] == "gemini-helium-medium"
    rig.start("two")
    assert rig.session.engine == "agy" and rig.listener.of("on_notice") == [(NEW_SESSION_NOTICE,)]
    assert rig.host.switch_engine("claude") == {"engine": "claude"}
    rig.start("three")
    assert rig.session.engine == "claude"
    assert rig.host.switch_engine("PI") == {"engine": "pi"}
    assert rig.host.state()["engine"] == "pi" and rig.host.state()["model"] == "gemma4:31b"
    rig.start("four")
    assert rig.session.engine == "pi"


def test_switch_engine_refuses_anything_but_claude_and_agy(rig):
    for engine in ("hermes", "", "gemini", None):
        assert "refused" in rig.host.switch_engine(engine)
    assert rig.host.state()["engine"] == "claude"
    rig.start("one")
    assert "refused" in rig.host.switch_engine("hermes")
    assert rig.session.stopped == 0


def test_switching_to_the_same_engine_changes_nothing(rig):
    rig.start("one")
    assert rig.host.switch_engine("claude") == {"engine": "claude"}
    assert rig.session.stopped == 0 and rig.host.state()["running"] is True


def test_the_configured_engine_is_the_start(rig):
    rig = Rig(engine="AGY")
    rig.start("one")
    assert rig.session.engine == "agy"


# ---- the start timeout -----------------------------------------------------------------------------


def test_a_start_timer_is_armed_with_the_session_and_cancelled_when_it_reports_ready(rig):
    assert rig.host.submit("one") == {"queued": True}
    [timer] = rig.timers.start_timeouts
    assert timer.interval == 60.0 and timer.started and not timer.cancelled
    rig.session.events.on_started()
    assert timer.cancelled
    rig.assert_clean_locking()


def test_a_session_that_never_reports_ready_is_stopped_and_its_prompts_fail(rig):
    rig.host.submit("one")
    rig.host.submit("two")
    session = rig.session
    rig.clock.advance(60)
    rig.timers.start_timeouts[0].fire()
    assert session.stopped == 1 and session.submitted == []
    assert rig.listener.of("on_session_ended") == [("start timeout",)]
    ended = rig.listener.of("on_turn_ended")
    assert [(c.prompt, text) for c, text, _ in ended] == [("one", None), ("two", None)]
    assert all("didn't start" in error and "60 seconds" in error for _, _, error in ended)
    names = rig.listener.names()
    assert names.index("on_session_ended") < names.index("on_turn_ended")
    assert rig.host.state()["session"] is False and rig.host.state()["queued"] == 0
    assert rig.listener.of("on_session_started") == []
    rig.assert_clean_locking()


def test_the_next_prompt_after_a_start_timeout_starts_a_new_session(rig):
    rig.host.submit("one")
    rig.clock.advance(60)
    rig.timers.start_timeouts[0].fire()
    rig.start("two")
    assert len(rig.sessions) == 2
    assert rig.listener.of("on_notice") == [(NEW_SESSION_NOTICE,)]
    assert [c.prompt for c in rig.session.submitted] == ["two"]


def test_a_start_timeout_that_fires_after_the_session_started_does_nothing(rig):
    rig.start("one")
    rig.clock.advance(600)
    rig.timers.start_timeouts[0].fire()
    assert rig.session.stopped == 0 and rig.listener.of("on_session_ended") == []
    assert rig.host.state()["running"] is True


def test_a_start_timeout_that_fires_after_the_session_was_replaced_does_nothing(rig):
    rig.host.submit("one")
    old = rig.timers.start_timeouts[0]
    rig.host.cancel()
    rig.host.submit("two")
    new_session = rig.session
    rig.clock.advance(600)
    old.fire()  # the first session's timer: that session is gone
    assert new_session.stopped == 0 and rig.host.state()["session"] is True
    assert rig.listener.of("on_session_ended") == [("cancelled",)]


def test_a_start_timeout_that_fires_after_shutdown_does_nothing(rig):
    rig.host.submit("one")
    timer = rig.timers.start_timeouts[0]
    session = rig.session
    rig.host.shutdown()
    assert timer.cancelled
    calls = len(rig.listener.calls)
    rig.clock.advance(600)
    timer.fire()
    assert len(rig.listener.calls) == calls and session.stopped == 1


def test_a_start_timer_that_fires_early_waits_out_the_rest(rig):
    rig.host.submit("one")
    rig.clock.advance(20)
    rig.timers.start_timeouts[0].fire()
    assert rig.session.stopped == 0
    again = rig.timers.last
    assert again.interval == pytest.approx(40.0) and again.started
    rig.clock.advance(40)
    again.fire()
    assert rig.session.stopped == 1 and rig.listener.of("on_session_ended") == [("start timeout",)]


def test_a_start_that_fails_or_a_session_lost_before_ready_leaves_no_live_start_timer(rig):
    rig.host.submit("one")
    timer = rig.timers.start_timeouts[0]
    rig.session.events.on_process_exit("exit")
    assert timer.cancelled
    rig.clock.advance(600)
    timer.fire()
    assert rig.listener.of("on_session_ended") == [("exit",)]


def test_the_start_timeout_is_a_config_field_with_no_environment_override(monkeypatch):
    assert MiddlemanConfig().start_timeout_sec == 60.0
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_START_TIMEOUT_SEC", "5")
    assert MiddlemanConfig().start_timeout_sec == 60.0


# ---- disabled and refusals ------------------------------------------------------------------------


def test_with_enabled_off_every_prompt_is_refused_and_nothing_starts():
    rig = Rig(enabled=False)
    result = rig.host.submit("hello")
    assert "refused" in result and "turned off" in result["refused"]
    assert rig.sessions == [] and rig.access_calls == 0 and rig.listener.calls == []


def test_enabled_is_read_at_each_prompt(rig):
    rig.config.enabled = False
    assert "refused" in rig.host.submit("hello")
    rig.config.enabled = True
    assert rig.host.submit("hello") == {"queued": True}


def test_an_unknown_engine_in_the_config_refuses_with_the_reason():
    rig = Rig(engine="gemini")
    result = rig.host.submit("hello")
    assert "gemini" in result["refused"] and rig.sessions == []
    assert rig.host.switch_engine("claude") == {"engine": "claude"}
    assert rig.host.submit("hello") == {"queued": True}


# ---- start failures ----------------------------------------------------------------------------------


def test_a_session_that_cannot_start_is_a_refusal_with_the_reason_and_the_next_prompt_retries(rig):
    class Boom(FakeSession):
        pass

    original = rig._factory

    def failing_factory(engine, access, events):
        session = original(engine, access, events)
        session.start_error = RuntimeError("could not start claude: [WinError 2] The system cannot find the file")
        return session

    rig.host._session_factory = failing_factory
    result = rig.host.submit("hello")
    assert "refused" in result and "WinError 2" in result["refused"]
    assert "\n" not in result["refused"]
    assert rig.session.stopped == 1 and rig.host.state()["session"] is False
    assert rig.listener.calls == []  # a refusal reaches the caller, not the listener
    rig.host._session_factory = original
    assert rig.host.submit("again") == {"queued": True}
    rig.session.events.on_started()
    assert rig.listener.of("on_notice") == []  # the failed start wasn't an earlier session
    assert len(rig.sessions) == 2


def test_prompts_queued_while_a_start_fails_are_failed_with_the_same_reason(rig):
    holder = {}

    def queue_two_more(session):
        holder["second"] = rig.host.submit("second")  # arrives during start(), from the same thread

    original = rig._factory

    def factory(engine, access, events):
        session = original(engine, access, events)
        session.on_start = queue_two_more
        session.start_error = RuntimeError("boom")
        return session

    rig.host._session_factory = factory
    result = rig.host.submit("first")
    assert holder["second"] == {"queued": True}
    assert "refused" in result and "boom" in result["refused"]
    [(ctx, text, error)] = rig.listener.of("on_turn_ended")
    assert ctx.prompt == "second" and text is None and "boom" in error
    rig.assert_clean_locking()  # the listener was told with neither `_lock` nor `_start_lock` held (finding 12)


def test_an_access_error_is_passed_on_as_its_own_message():
    message = ("C:/work/repo/.shadowcursorignore, line 3: '!keep.txt': a ! negation isn't supported. "
               "A rule the app can't enforce is never skipped, so the middle-man doesn't start.")
    rig = Rig(access=AccessError(message))
    result = rig.host.submit("hello")
    assert result == {"refused": message}
    assert rig.sessions == [] and rig.listener.calls == []
    rig.access = ReadAccess(roots=(REPO,))
    assert rig.host.submit("hello") == {"queued": True}  # fixed: the next prompt starts


def test_a_factory_failure_is_a_refusal(rig):
    rig.fail_factory = ValueError("unknown middle-man engine")
    assert "unknown middle-man engine" in rig.host.submit("hello")["refused"]
    rig.fail_factory = None
    assert rig.host.submit("hello") == {"queued": True}


def test_failure_reasons_never_quote_more_than_the_error_says():
    assert failure_reason(AccessError("Can't read from 'C:/x': it doesn't exist.")) == (
        "Can't read from 'C:/x': it doesn't exist.")
    assert failure_reason(KeyError("SECRET_VALUE")) == "The middle-man couldn't start (KeyError)."
    long = failure_reason(RuntimeError("word " * 500))
    assert "\n" not in long and len(long) <= host_module.REFUSAL_TEXT_CAP + len("The middle-man couldn't start: ") + 5


# ---- listeners that raise ---------------------------------------------------------------------------


def test_a_listener_that_raises_never_reaches_the_session_or_the_caller():
    class Raising:
        def __getattr__(self, name):
            if not name.startswith("on_"):
                raise AttributeError(name)

            def boom(*args):
                raise RuntimeError(f"a listener bug in {name}")

            return boom

    rig = Rig(listener=Raising())
    assert rig.host.submit("one") == {"queued": True}
    rig.host.submit("two")
    session = rig.session
    session.events.on_started()
    session.events.on_text("x")
    session.events.on_context(5)
    session.events.on_turn_ended("a", None)  # still moves on to the next prompt
    assert [c.prompt for c in session.submitted] == ["one", "two"]
    session.events.on_process_exit("exit")
    assert rig.host.cancel() == 0
    rig.host.shutdown()


def test_a_listener_missing_methods_is_fine():
    class Partial:
        def __init__(self):
            self.ended = []

        def on_turn_ended(self, context, text, error):
            self.ended.append((context.prompt, text, error))

    partial = Partial()
    rig = Rig(listener=partial)
    rig.start("one")
    rig.finish_turn("a")
    assert partial.ended == [("one", "a", None)]


# ---- shutdown --------------------------------------------------------------------------------------------


def test_shutdown_stops_the_session_and_the_timer_and_can_be_called_twice(rig):
    rig.start("one")
    rig.finish_turn()
    timer = rig.timers.last
    session = rig.session
    rig.host.shutdown()
    rig.host.shutdown()
    assert session.stopped == 1 and timer.cancelled
    assert rig.host.state()["session"] is False
    assert "refused" in rig.host.submit("again") and "shut down" in rig.host.submit("again")["refused"]
    assert rig.host.cancel() == 0
    assert "refused" in rig.host.switch_engine("agy")


def test_no_listener_call_follows_shutdown(rig):
    rig.start("one")
    rig.host.submit("two")
    session = rig.session
    calls = len(rig.listener.calls)
    rig.host.shutdown()
    assert len(rig.listener.calls) == calls  # not even for what was running or queued
    session.events.on_text("late")
    session.events.on_context(1)
    session.events.on_turn_ended("late", None)
    session.events.on_process_exit("exit")
    session.events.on_started()
    assert len(rig.listener.calls) == calls
    rig.assert_clean_locking()


def test_shutdown_with_no_session_is_fine(rig):
    rig.host.shutdown()
    rig.host.shutdown()
    assert rig.sessions == []


# ---- locking and threads -------------------------------------------------------------------------------


def test_the_host_never_holds_its_lock_across_a_session_listener_or_timer_call(rig):
    """Every fake checks `host._lock._is_owned()` when it is called; any call made under the lock
    is recorded as a violation."""
    rig.start("one")
    rig.host.submit("two")
    rig.session.events.on_text("x")
    rig.session.events.on_denial("Read", "p")
    rig.session.events.on_context(3)
    rig.finish_turn()
    rig.finish_turn()
    rig.clock.advance(100)
    rig.timers.last.fire()
    rig.start("three")
    rig.host.cancel()
    rig.start("four")
    rig.host.switch_engine("agy")
    rig.start("five")
    rig.session.events.on_process_exit("exit")
    rig.start("six")
    rig.host.shutdown()
    assert rig.timers.violations == []
    assert len(rig.sessions) >= 5


@pytest.mark.medium
def test_concurrent_first_prompts_start_one_session():
    rig = Rig()
    barrier = threading.Barrier(6)
    results = []

    def go(n):
        barrier.wait()
        results.append(rig.host.submit(f"p{n}"))

    threads = [threading.Thread(target=go, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [{"queued": True}] * 6
    assert len(rig.sessions) == 1 and rig.access_calls == 1
    rig.session.events.on_started()
    assert len(rig.session.submitted) == 1 and rig.host.state()["queued"] == 5


# ---- the listener hears the state's order (findings 9 and 12) ---------------------------------------------------


@pytest.mark.medium
def test_a_session_end_is_delivered_before_the_next_sessions_start(rig):
    """Probe 9, check A: the idle timer's thread has taken the session out and is still stopping
    it when another thread's prompt starts the next session."""
    rig.start("one")
    first = rig.session
    rig.finish_turn()
    rig.clock.advance(100)
    first.stop_gate = threading.Event()
    idle = rig.timers.idle[-1]
    firing = threading.Thread(target=idle.fire)
    firing.start()
    assert first.in_stop.wait(10)  # the idle thread is inside the old session's stop()
    assert rig.host.submit("two") == {"queued": True}
    rig.session.events.on_started()
    first.stop_gate.set()
    firing.join(10)
    assert not firing.is_alive()
    names = [c[0] for c in rig.listener.calls]
    assert names == ["on_session_started", "on_turn_started", "on_turn_ended", "on_session_ended",
                     "on_notice", "on_session_started", "on_turn_started"], names
    assert rig.listener.of("on_session_ended") == [("idle",)]
    rig.assert_clean_locking()


def hook_before_the_first_drain(rig, action):
    """Runs `action` once, on another thread that is joined, between the host's state change and
    its first delivery to the listener: the gap probe 9's check B puts a cancel in."""
    real = rig.host._drain
    state = {"armed": True}

    def drain():
        if state["armed"]:
            state["armed"] = False
            other = threading.Thread(target=action)
            other.start()
            other.join(10)
            assert not other.is_alive(), "the other thread is stuck: the host held something across the listener"
        real()

    rig.host._drain = drain


@pytest.mark.medium
def test_a_cancel_in_the_gap_never_puts_a_turns_end_before_its_start(rig):
    """Probe 9, check B: `_pump` has marked the prompt running and a cancel ends it before the
    listener was told it started."""
    rig.host.submit("one")
    hook_before_the_first_drain(rig, rig.host.cancel)  # fires at the next delivery: _on_started's
    rig.session.events.on_started()
    names = [c[0] for c in rig.listener.calls]
    assert names.index("on_turn_started") < names.index("on_turn_ended")
    assert names == ["on_session_started", "on_turn_started", "on_session_ended", "on_turn_ended"], names
    [(ctx, text, error)] = rig.listener.of("on_turn_ended")
    assert (ctx.prompt, text, error) == ("one", None, "Cancelled.")
    rig.assert_clean_locking()


class Reentrant(Listener):
    """A listener that runs `reactions[name](*args)` once, from inside the callback."""

    def __init__(self, owner):
        super().__init__(owner)
        self.reactions = {}
        self.depth = 0
        self.max_depth = 0

    def _add(self, *call):
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        try:
            super()._add(*call)
            reaction = self.reactions.pop(call[0], None)
            if reaction is not None:
                reaction(*call[1:])
        finally:
            self.depth -= 1


def reentrant_rig():
    timers = FakeTimers()
    listener = Reentrant(timers)
    rig = Rig(listener=listener)
    return rig, listener


def run_with_timeout(function, seconds=10):
    box = {}

    def target():
        box["result"] = function()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "deadlock: the call never returned"
    return box.get("result")


@pytest.mark.medium
def test_a_listener_that_submits_from_inside_a_callback_does_not_deadlock_and_is_delivered_in_order():
    rig, listener = reentrant_rig()
    listener.reactions["on_turn_ended"] = lambda ctx, text, error: rig.host.submit("follow-up")
    rig.start("one")
    run_with_timeout(lambda: rig.finish_turn("a1"))
    assert [c.prompt for c in rig.session.submitted] == ["one", "follow-up"]
    names = [c[0] for c in listener.calls]
    assert names == ["on_session_started", "on_turn_started", "on_turn_ended", "on_turn_started"], names
    assert listener.max_depth == 1  # the follow-up's calls waited for the current one: no nesting
    rig.finish_turn("a2")
    assert [c[0] for c in listener.calls][-1] == "on_turn_ended"
    rig.assert_clean_locking()


@pytest.mark.medium
def test_a_listener_that_submits_a_second_prompt_from_the_session_started_callback():
    rig, listener = reentrant_rig()
    rig.host.submit("one")
    listener.reactions["on_session_started"] = lambda info: rig.host.submit("two")
    run_with_timeout(lambda: rig.session.events.on_started())
    assert [c.prompt for c in rig.session.submitted] == ["one"]
    rig.finish_turn()
    assert [c.prompt for c in rig.session.submitted] == ["one", "two"]
    assert listener.max_depth == 1
    rig.assert_clean_locking()


@pytest.mark.medium
def test_a_listener_that_cancels_from_inside_a_callback_gets_the_end_after_the_start():
    rig, listener = reentrant_rig()
    listener.reactions["on_turn_started"] = lambda ctx: rig.host.cancel()
    rig.host.submit("one")
    run_with_timeout(lambda: rig.session.events.on_started())
    assert [c[0] for c in listener.calls] == ["on_session_started", "on_turn_started", "on_session_ended",
                                              "on_turn_ended"]
    assert listener.of("on_turn_ended")[0][2:] == ("Cancelled.",)
    assert listener.max_depth == 1
    assert rig.session.stopped == 1
    rig.assert_clean_locking()


@pytest.mark.medium
def test_a_listener_that_switches_the_engine_from_inside_a_callback():
    rig, listener = reentrant_rig()
    listener.reactions["on_turn_ended"] = lambda ctx, text, error: rig.host.switch_engine("agy")
    rig.start("one")
    run_with_timeout(lambda: rig.finish_turn("a1"))
    names = [c[0] for c in listener.calls]
    assert names == ["on_session_started", "on_turn_started", "on_turn_ended", "on_session_ended"], names
    assert listener.of("on_session_ended") == [("switched",)]
    assert rig.host.state()["engine"] == "agy"
    rig.assert_clean_locking()


@pytest.mark.medium
def test_a_listener_that_shuts_the_host_down_from_inside_a_callback_gets_nothing_more():
    rig, listener = reentrant_rig()
    rig.host.submit("one")
    rig.host.submit("two")  # queued behind the first
    listener.reactions["on_session_started"] = lambda info: rig.host.shutdown()
    run_with_timeout(lambda: rig.session.events.on_started())
    assert [c[0] for c in listener.calls] == ["on_session_started"]  # the turn start queued behind it was dropped
    assert rig.session.stopped == 1
    rig.finish_turn()
    rig.session.events.on_process_exit("exit")
    assert [c[0] for c in listener.calls] == ["on_session_started"]
    assert rig.host.submit("three") == {"refused": "The middle-man has been shut down."}


@pytest.mark.medium
def test_nothing_is_delivered_after_shutdown_even_when_a_slow_listener_was_mid_call():
    rig = Rig()
    inside, release = threading.Event(), threading.Event()
    real_add = rig.listener._add

    def slow(*call):
        real_add(*call)
        if call[0] == "on_session_started":
            inside.set()
            release.wait(10)

    rig.listener._add = slow
    rig.host.submit("one")
    rig.host.submit("two")
    thread = threading.Thread(target=rig.session.events.on_started)
    thread.start()
    assert inside.wait(10)  # the drain is inside the listener's on_session_started
    run_with_timeout(lambda: rig.host.submit("three"))  # returns at once: no lock is held across the listener
    run_with_timeout(rig.host.state)
    rig.host.shutdown()
    release.set()
    thread.join(10)
    assert not thread.is_alive()
    assert rig.listener.names() == ["on_session_started"]  # what was queued behind it was dropped
    rig.assert_clean_locking()


@pytest.mark.medium
def test_a_call_returns_while_another_thread_is_inside_the_listener():
    """The host holds no lock across a listener call, so a slow listener blocks only the thread
    that is draining."""
    rig = Rig()
    inside, release = threading.Event(), threading.Event()
    real_add = rig.listener._add

    def slow(*call):
        real_add(*call)
        if call[0] == "on_turn_started":
            inside.set()
            release.wait(10)

    rig.listener._add = slow
    rig.host.submit("one")
    thread = threading.Thread(target=rig.session.events.on_started)
    thread.start()
    assert inside.wait(10)
    assert run_with_timeout(lambda: rig.host.submit("two")) == {"queued": True}
    assert run_with_timeout(rig.host.state)["queued"] == 1
    run_with_timeout(lambda: rig.session.events.on_text("typed while the listener is busy"))
    release.set()
    thread.join(10)
    names = rig.listener.names()
    assert names == ["on_session_started", "on_turn_started", "on_text"], names  # in the order they happened
    rig.assert_clean_locking()


@pytest.mark.medium
def test_the_listener_hears_the_state_order_under_several_threads_submitting_and_cancelling():
    rig = Rig()
    stop = threading.Event()
    errors = []

    def guarded(function):
        def run():
            try:
                function()
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
        return run

    def submitter(n):
        for i in range(80):
            rig.host.submit(f"p{n}-{i}")
            if i % 9 == 0:
                rig.host.cancel()
            time.sleep(0.001)

    def canceller():
        while not stop.is_set():
            rig.host.cancel()
            time.sleep(0.004)

    def driver():
        # the session's side: becomes ready, answers, now and then is lost
        count = 0
        while not stop.is_set():
            sessions = list(rig.sessions)
            if sessions:
                events = sessions[-1].events
                events.on_started()
                events.on_text("t")
                events.on_turn_ended("answer", None)
                count += 1
                if count % 5 == 0:
                    events.on_process_exit("exit")
            time.sleep(0.0003)

    threads = [threading.Thread(target=guarded(lambda n=n: submitter(n))) for n in range(4)]
    helpers = [threading.Thread(target=guarded(canceller)), threading.Thread(target=guarded(driver))]
    for t in threads + helpers:
        t.start()
    for t in threads:
        t.join(60)
    stop.set()
    for t in helpers:
        t.join(10)
    assert not any(t.is_alive() for t in threads + helpers), "a thread is stuck"
    rig.host.shutdown()
    assert errors == []
    rig.assert_clean_locking()
    with rig.listener.changed:
        calls = list(rig.listener.calls)
    started, ended = {}, {}
    for index, call in enumerate(calls):
        if call[0] == "on_turn_started":
            assert id(call[1]) not in started, f"{call[1]} started twice"
            started[id(call[1])] = index
        elif call[0] == "on_turn_ended":
            assert id(call[1]) not in ended, f"{call[1]} ended twice"
            ended[id(call[1])] = index
    for key, end in ended.items():
        if key in started:
            assert started[key] < end, "a turn's end was delivered before its start"
    # a session that was announced is ended before the next one is announced
    open_session = False
    for call in calls:
        if call[0] == "on_session_started":
            assert not open_session, "a session started while the last one had not ended"
            open_session = True
        elif call[0] == "on_session_ended":
            open_session = False
    assert started, "the stress run never started a turn"


# ---- the profile instance (finding F13) ------------------------------------------------------------------------


@pytest.mark.medium
def test_the_default_factory_builds_sessions_for_the_hosts_instance(tmp_path):
    from src.middleman.host import default_session_factory

    events = object()
    app = MiddlemanHost(config=MiddlemanConfig(), engine_config=ENGINE_CONFIG)
    smoke = MiddlemanHost(config=MiddlemanConfig(), engine_config=ENGINE_CONFIG, instance="smoke-5")
    assert app._session_factory("claude", ReadAccess(), events).instance == "app"
    assert smoke._session_factory("claude", ReadAccess(), events).instance == "smoke-5"
    assert default_session_factory(MiddlemanConfig(), ENGINE_CONFIG)("agy", ReadAccess(), events).instance == "app"
    assert default_session_factory(MiddlemanConfig(), ENGINE_CONFIG, "x_1")("agy", ReadAccess(), events).instance == "x_1"


@pytest.mark.medium
def test_a_bad_instance_refuses_the_start_with_a_reason(tmp_path):
    host = MiddlemanHost(config=MiddlemanConfig(read_roots=()), engine_config=ENGINE_CONFIG, instance="a/b",
                         access_builder=lambda c, o: ReadAccess())
    result = host.submit("hello")
    assert "refused" in result and "instance" in result["refused"]
    host.shutdown()


# ---- the real session, end to end ------------------------------------------------------------------------


@pytest.mark.medium
def test_the_real_session_through_the_host_against_the_fake_cli(tmp_path):
    from middleman_test_helpers import make_real_middleman_setup

    repo, config, engine_config, built, factory = make_real_middleman_setup(tmp_path)

    class Real(Listener):
        pass

    timers = FakeTimers()
    listener = Real(timers)
    host = MiddlemanHost(listener, config=config, orchestration_config=OrchestrationConfig(target_repo=None),
                         engine_config=engine_config, session_factory=factory, timer_factory=timers.create)
    timers.host = host
    try:
        assert host.submit("Explain eigenvalues", exchange_id="ex-42") == {"queued": True}
        listener.wait_for("on_turn_ended")
        [(ctx, text, error)] = listener.of("on_turn_ended")
        assert (text, error) == ("Hello from the middle-man, in three parts.", None)
        assert ctx.exchange_id == "ex-42" and ctx.prompt == "Explain eigenvalues"
        assert [d for _, d in listener.of("on_text")] == ["Hello from ", "the middle-man, ", "in three parts."]
        assert listener.of("on_context") == [(9760,)]
        [(info,)] = listener.of("on_session_started")
        assert info["roots"] == [str(repo)] and info["engine"] == "claude"
        assert os.path.isfile(info["raw_stream_path"])
        assert host.state()["context"] == 9760 and host.state()["running"] is False
        assert timers.last.interval == 1800.0  # armed once the turn ended
        process = built[0].proc
        assert process is not None and process.poll() is None
    finally:
        host.shutdown()
    deadline = time.time() + 10
    while process.poll() is None and time.time() < deadline:
        time.sleep(0.05)
    assert process.poll() is not None  # the CLI process is gone
    calls = len(listener.calls)
    time.sleep(0.2)
    assert len(listener.calls) == calls  # and nothing is reported after shutdown
    assert timers.violations == []


# ---- the tool service (#063 MM5a step 3, decisions 3 and 4) ----------------------------------------------------

import json  # noqa: E402
import logging  # noqa: E402
import queue as queue_module  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
from pathlib import Path  # noqa: E402

from src.middleman.host import TOOLS_UNAVAILABLE_TEXT  # noqa: E402
from src.middleman.service import DENIAL_DETAIL_CHARS, MiddlemanToolService, ToolServiceClosed, Unauthorized  # noqa: E402

ELSEWHERE = "C:\\elsewhere\\not-a-root"


class RecordingService(MiddlemanToolService):
    """The real service, recording each token it issued, each `on_refusal` it was given and each call the
    host made to it (checked for the host's lock)."""

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        self.tokens = []
        self.refusals = []
        self.opened_for = []

    def open_session(self, engine, access, on_refusal=None, *args, **kwargs):
        self.owner.check_unlocked("service.open_session")
        token = super().open_session(engine, access, on_refusal, *args, **kwargs)
        self.opened_for.append(engine)
        if token is not None:
            self.tokens.append(token)
            self.refusals.append(on_refusal)
        return token

    def close_session(self, token):
        self.owner.check_unlocked("service.close_session")
        gate = getattr(self, "slow_closer_gate", None)
        if gate is not None and threading.current_thread().name == "slow-closer":
            gate.wait(10)  # this thread's own close is held back (see the delivery-order test)
        super().close_session(token)

    def resolves(self, token) -> bool:
        try:
            self.tools_for(token)
            return True
        except Unauthorized:
            return False


class EndRecordingListener(Listener):
    """Records, inside `on_session_ended`, whether the session's token still resolved."""

    def __init__(self, owner):
        super().__init__(owner)
        self.service = None
        self.at_end = []

    def on_session_ended(self, reason):
        tokens = list(self.service.tokens) if self.service is not None else []
        self.at_end.append((reason, [self.service.resolves(t) for t in tokens]))
        super().on_session_ended(reason)


class ToolRig(Rig):
    """A Rig whose host has a real tool service."""

    def __init__(self, *, service_class=RecordingService, engine="agy", capture_fn=None, elevation_target=None, artifacts=None, **config_fields):
        self._engine_for_rig = engine
        listener = EndRecordingListener(FakeTimers())
        super().__init__(engine=engine, listener=listener, start_timeout_sec=60.0, **config_fields)
        self.service = service_class(self)
        listener.service = self.service
        self.factory_calls = []
        self.capture_fn = capture_fn
        self.elevation_target = elevation_target
        self.artifacts = artifacts
        self.host = MiddlemanHost(
            self.listener, config=self.config, orchestration_config=OrchestrationConfig(target_repo=None),
            session_factory=self._factory, access_builder=self._access, context_factory=Ctx, clock=self.clock,
            timer_factory=self.timers.create, tools=self.service, capture_fn=self.capture_fn,
            elevation_target=self.elevation_target, artifacts=self.artifacts,
        )
        self.timers.host = self.host

    def _factory(self, engine, access, events, agent_token=None):
        self.factory_calls.append((engine, agent_token))
        return super()._factory(engine, access, events)

    @property
    def token(self):
        return self.service.tokens[-1]

    def close(self):
        self.host.shutdown()
        self.service.shutdown()


@pytest.fixture
def tool_rig():
    rig = ToolRig()
    yield rig
    rig.close()


def test_without_a_service_the_factory_is_called_with_its_three_arguments_only():
    rig = Rig()
    calls = []
    original = rig._factory
    rig.host._session_factory = lambda *args, **kwargs: (calls.append((args, kwargs)), original(*args[:3]))[1]
    rig.start()
    assert [(len(args), kwargs) for args, kwargs in calls] == [(3, {})]


class NoToolsService(RecordingService):
    def __init__(self, owner, *args, **kwargs):
        super().__init__(owner, specs=(), *args, **kwargs)


def test_a_three_argument_factory_still_works_with_a_service_that_has_no_tool_for_the_engine():
    rig = ToolRig(service_class=NoToolsService, engine="claude")  # catalogue with no tools: open_session gives None
    try:
        rig.start()
        assert rig.service.opened_for == ["claude"] and rig.service.tokens == []
        assert rig.factory_calls == [("claude", None)]  # the factory got no token argument
        assert rig.host.state()["session"] is True
    finally:
        rig.close()


def test_a_session_on_agy_gets_a_token_that_resolves_and_each_session_its_own(tool_rig):
    rig = tool_rig
    rig.start()
    first = rig.token
    assert rig.factory_calls == [("agy", first)] and rig.service.resolves(first)
    assert [spec.name for spec in rig.service.tools_for(first)] == [
        "list_files", "search_files", "fetch_url", "look", "propose_elevation",
        "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
        "create_figure", "update_figure",
    ]
    rig.host.cancel()
    rig.start()
    second = rig.token
    assert second != first and rig.service.resolves(second) and not rig.service.resolves(first)
    assert rig.host.state()["session"] is True


def test_the_hosts_calls_to_the_service_hold_no_lock(tool_rig):
    rig = tool_rig
    rig.start()
    rig.host.cancel()
    rig.start()
    rig.session.events.on_process_exit("exit")
    rig.start()
    rig.host.shutdown()
    rig.assert_clean_locking()


def end_and_check(rig, end):
    """Runs `end()` and asserts the token stopped resolving before `on_session_ended` was heard."""
    token = rig.token
    assert rig.service.resolves(token)
    end()
    assert not rig.service.resolves(token)
    ended = rig.listener.at_end
    assert len(ended) == 1, ended
    assert ended[0][1] == [False] * len(rig.service.tokens), ended  # not one token resolved at that moment
    rig.assert_clean_locking()
    return ended[0][0]


def test_the_token_is_closed_before_a_cancel_is_heard(tool_rig):
    tool_rig.start()
    assert end_and_check(tool_rig, tool_rig.host.cancel) == "cancelled"


def test_the_token_is_closed_before_an_engine_switch_is_heard(tool_rig):
    tool_rig.start()
    assert end_and_check(tool_rig, lambda: tool_rig.host.switch_engine("claude")) == "switched"


def test_the_token_is_closed_before_an_idle_stop_is_heard(tool_rig):
    tool_rig.start()
    tool_rig.finish_turn()
    assert end_and_check(tool_rig, lambda: (tool_rig.clock.advance(100.0), tool_rig.timers.idle[-1].fire())) == "idle"


def test_the_token_is_closed_before_a_lost_session_is_heard(tool_rig):
    tool_rig.start()
    assert end_and_check(tool_rig, lambda: tool_rig.session.events.on_process_exit("exit")) == "exit"


def test_the_token_is_closed_before_a_start_timeout_is_heard(tool_rig):
    rig = tool_rig
    assert rig.host.submit("first") == {"queued": True}  # started, never ready
    assert end_and_check(rig, lambda: (rig.clock.advance(61.0), rig.timers.start_timeouts[-1].fire())) == "start timeout"


def test_the_token_is_closed_when_the_start_is_refused(tool_rig):
    rig = tool_rig
    original = rig._factory

    def failing(engine, access, events, agent_token=None):
        session = original(engine, access, events, agent_token)
        session.start_error = RuntimeError("the engine wouldn't start")
        return session

    rig.host._session_factory = failing
    result = rig.host.submit("first")
    assert "refused" in result and "wouldn't start" in result["refused"]
    assert rig.service.tokens and not rig.service.resolves(rig.token)
    assert rig.host.state()["session"] is False and rig.listener.at_end == []  # a refused start is no session end
    rig.assert_clean_locking()


def test_the_token_is_closed_at_shutdown(tool_rig):
    rig = tool_rig
    rig.start()
    token = rig.token
    rig.host.shutdown()
    assert not rig.service.resolves(token)
    assert rig.listener.at_end == []  # the listener is not called after shutdown
    rig.host.shutdown()  # twice is safe
    rig.assert_clean_locking()


def test_the_token_is_closed_when_the_factory_raises_after_it_was_issued(tool_rig):
    rig = tool_rig
    rig.fail_factory = RuntimeError("no session for you")
    result = rig.host.submit("first")
    assert "refused" in result
    assert rig.service.tokens == [] or not rig.service.resolves(rig.token)
    assert len(rig.service.opened_for) == 1  # a token was asked for, and is gone
    assert rig.host.state()["session"] is False


def test_the_token_is_closed_when_the_host_is_shut_down_while_the_session_is_being_built(tool_rig):
    rig = tool_rig
    original = rig._factory

    def factory(engine, access, events, agent_token=None):
        session = original(engine, access, events, agent_token)
        rig.host.shutdown()  # another thread's shutdown, between the token and the install
        return session

    rig.host._session_factory = factory
    result = rig.host.submit("first")
    assert result == {"refused": "The middle-man has been shut down."}
    assert not rig.service.resolves(rig.token)


@pytest.mark.medium
def test_the_token_is_closed_before_the_end_is_heard_even_when_another_thread_is_delivering(tool_rig):
    """The ending thread's own close is held back, and a drain on another thread delivers the end: the
    close was queued ahead of it in the same critical section, so the token is already dead when the end
    is heard."""
    rig = tool_rig
    entered, release, gate = threading.Event(), threading.Event(), threading.Event()
    rig.service.slow_closer_gate = gate
    original = rig.listener.on_turn_started

    def blocking(context):
        original(context)
        entered.set()
        release.wait(10)

    rig.listener.on_turn_started = blocking
    assert rig.host.submit("first") == {"queued": True}
    starter = threading.Thread(target=rig.session.events.on_started)
    starter.start()  # drains on this thread, and blocks in on_turn_started
    assert entered.wait(10)
    ender = threading.Thread(target=rig.host.cancel, name="slow-closer")
    ender.start()  # queues the end, then waits in its own close: the first thread is draining
    time.sleep(0.2)
    release.set()
    starter.join(10)  # delivers the queued close, then the end
    assert rig.listener.at_end == [("cancelled", [False])]
    assert not rig.service.resolves(rig.token)
    gate.set()
    ender.join(10)


def test_the_token_is_closed_on_an_end_even_when_nobody_listens(tool_rig):
    rig = tool_rig
    rig.host._listener = None  # no listener: nothing is queued, the ending thread's own close must do it
    rig.start()
    token = rig.token
    rig.host.cancel()
    assert not rig.service.resolves(token)
    rig.start()
    token = rig.token
    rig.session.events.on_process_exit("exit")
    assert not rig.service.resolves(token)


def test_a_service_that_cannot_issue_a_token_refuses_the_start_with_a_plain_reason(tool_rig):
    rig = tool_rig
    rig.service.shutdown()  # open_session now raises ToolServiceClosed
    result = rig.host.submit("first")
    assert result == {"refused": TOOLS_UNAVAILABLE_TEXT}
    assert rig.sessions == [] and rig.factory_calls == [] and rig.host.state()["session"] is False


def test_an_exception_text_from_the_service_never_reaches_the_refusal_or_the_log(capsys):
    rig = Rig()

    class Angry:
        def open_session(self, engine, access, on_refusal=None):
            raise RuntimeError("SECRET-DETAIL token=abc123")

        def close_session(self, token):
            pass

    rig.host._tools = Angry()
    result = rig.host.submit("first")
    assert result == {"refused": TOOLS_UNAVAILABLE_TEXT}
    assert "SECRET-DETAIL" not in json.dumps(result) and "abc123" not in capsys.readouterr().out
    assert rig.sessions == []


def test_a_refusal_by_a_tool_is_a_denial_for_the_running_turn(tool_rig):
    rig = tool_rig
    rig.start("read it")
    result = rig.service.call(rig.token, "list_files", {"folder": ELSEWHERE})
    assert list(result) == ["refused"]
    [(ctx, tool, detail)] = rig.listener.of("on_denial")
    assert (ctx.prompt, tool, detail) == ("read it", "list_files", ELSEWHERE)
    rig.assert_clean_locking()
    rig.service.call(rig.token, "search_files", {"folder": ELSEWHERE, "text": "x"})
    assert [(t, d) for _, t, d in rig.listener.of("on_denial")] == [("list_files", ELSEWHERE), ("search_files", ELSEWHERE)]


def test_a_denial_goes_through_the_same_path_as_an_engines_own(tool_rig):
    rig = tool_rig
    rig.start()
    rig.session.events.on_denial("read_file", "C:/work/repo/.env")
    rig.service.call(rig.token, "list_files", {"folder": ELSEWHERE})
    assert [(t, d) for _, t, d in rig.listener.of("on_denial")] == [("read_file", "C:/work/repo/.env"), ("list_files", ELSEWHERE)]


def test_a_refusal_with_no_turn_running_or_from_a_stale_session_is_dropped(tool_rig):
    rig = tool_rig
    rig.start()
    notify = rig.service.refusals[-1]
    rig.finish_turn()  # no turn is running now
    rig.service.call(rig.token, "list_files", {"folder": ELSEWHERE})
    assert rig.listener.of("on_denial") == []
    rig.host.cancel()
    rig.start()  # a new session, its own generation
    notify("list_files", "C:\\old\\session")  # the old session's callback
    assert rig.listener.of("on_denial") == []
    rig.service.call(rig.token, "list_files", {"folder": ELSEWHERE})
    assert [d for _, _, d in rig.listener.of("on_denial")] == [ELSEWHERE]


def test_no_token_is_in_a_repr_the_listener_or_the_log_of_the_host(tool_rig, capsys, caplog):
    rig = tool_rig
    with caplog.at_level(logging.DEBUG):
        rig.start()
        token = rig.token
        rig.service.call(token, "list_files", {"folder": ELSEWHERE})
        rig.host.cancel()
        rig.start()
        rig.session.events.on_process_exit("exit")
        rig.host.shutdown()
    seen = [repr(rig.host), repr(rig.service), repr(rig.session), caplog.text, capsys.readouterr().out,
            repr(rig.listener.calls), repr(rig.host.state())]
    for text in seen:
        for issued in rig.service.tokens:
            assert issued not in text


def test_the_host_without_a_service_is_unchanged_for_a_caller_that_passes_none():
    rig = Rig()
    assert rig.host._tools is None
    rig.start()
    rig.host.cancel()
    rig.start()
    rig.session.events.on_process_exit("exit")
    assert rig.listener.names().count("on_session_ended") == 2
    rig.host.shutdown()


# ---- the real host, session and service, with the fake AGY calling a tool through the real MCP server ----------


class BridgeAdapter:
    """A tiny HTTP server on a free local port (never 32123) that hands each request to the real bridge
    app through FastAPI's test client, so the real MCP server process can reach it over the network."""

    def __init__(self, service):
        from fastapi.testclient import TestClient

        from src.bridge import create_bridge_app

        self.client = TestClient(create_bridge_app(queue_module.Queue(), monitor_source=lambda: [], middleman_tools=service))
        self.requests = []
        adapter = self

        class Handler(BaseHTTPRequestHandler):
            def _relay(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                headers = {k: v for k, v in self.headers.items() if k.lower() == "authorization"}
                adapter.requests.append((method, self.path))
                response = adapter.client.request(method, self.path, content=body, headers={
                    **headers, "Content-Type": "application/json"})
                payload = response.content
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._relay("GET")

            def do_POST(self):
                self._relay("POST")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.medium
def test_a_listing_through_the_real_host_session_service_and_mcp_server_and_the_token_dies_with_the_session(
        tmp_path, monkeypatch, caplog):
    from test_middleman_session import FakeAgyMiddleman

    user = tmp_path / "users" / "dev"
    (user / "AppData" / "Local" / "ShadowCursor").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("HOME", str(user))
    repo = Path(os.path.realpath(tmp_path)) / "work" / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "notes.txt").write_text("hello TODO world\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET_E2E_VALUE=1\n", encoding="utf-8")
    config = MiddlemanConfig(
        enabled=True, engine="agy", read_roots=(str(repo),), idle_stop_sec=1800.0, turn_timeout_sec=60.0,
        workspace_dir=str(tmp_path / "mm" / "workspace"), streams_dir=str(tmp_path / "mm" / "streams"),
    )
    engine_config = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "engines"), workspace_dir=str(tmp_path / "captures"))
    timers = FakeTimers()
    service = RecordingService(timers)
    bridge = BridgeAdapter(service)
    built = []

    def factory(engine, access, events, agent_token=None):
        session = FakeAgyMiddleman(engine, access, events, config=config, engine_config=engine_config,
                                   agent_token=agent_token, bridge_url=bridge.url)
        built.append(session)
        return session

    listener = EndRecordingListener(timers)
    listener.service = service
    host = MiddlemanHost(listener, config=config, orchestration_config=OrchestrationConfig(target_repo=None),
                         engine_config=engine_config, session_factory=factory, timer_factory=timers.create, tools=service)
    timers.host = host
    try:
        with caplog.at_level(logging.DEBUG):
            assert host.submit(f"MCP_LIST {repo}") == {"queued": True}
            listener.wait_for("on_turn_ended")
            [(ctx, text, error)] = listener.of("on_turn_ended")
            assert error is None
            answer = json.loads(text)
            assert answer["tools"] == [
                "list_files", "search_files", "fetch_url", "look", "propose_elevation",
                "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
                "create_figure", "update_figure",
            ] and answer["is_error"] is False
            listing = json.loads(answer["text"])
            names = sorted(Path(entry["path"]).relative_to(repo).as_posix() for entry in listing["entries"])
            assert names == ["notes.txt", "src", "src/app.py"]
            assert listing["hidden"] is True and ".env" not in answer["text"] and "SECRET_E2E" not in answer["text"]
            assert ("GET", "/mm/tools") not in bridge.requests and ("POST", "/mm/call") in bridge.requests

            # a search in the same session, and a refused path, which reaches the listener as a denial
            assert host.submit(f"MCP_SEARCH {repo}|TODO") == {"queued": True}
            listener.wait_for("on_turn_ended", 2)
            search = json.loads(json.loads(listener.of("on_turn_ended")[1][1])["text"])
            assert [m["line"] for m in search["matches"]] == [1] and search["hidden"] is True
            assert host.submit(f"MCP_LIST {tmp_path / 'work'}") == {"queued": True}
            listener.wait_for("on_turn_ended", 3)
            refused = json.loads(json.loads(listener.of("on_turn_ended")[2][1])["text"])
            assert list(refused) == ["refused"]
            denials = listener.of("on_denial")
            assert [(tool, detail) for _, tool, detail in denials] == [("list_files", str(tmp_path / "work")[:DENIAL_DETAIL_CHARS])]

            token = service.tokens[-1]
            assert service.resolves(token) and len(service.tokens) == 1
            tokens_file = engine_config.profiles_dir
            argv = " ".join(map(str, built[0]._command()))
            assert token not in argv and token not in repr(built[0]) and token not in repr(host)
            assert token not in Path(built[0].raw_stream_path).read_text(encoding="utf-8")
            assert token in (Path(tokens_file) / "middleman" / "agy" / "app" / ".gemini" / "config" / "mcp_config.json").read_text(
                encoding="utf-8")

            # the token works over the bridge while the session lives, and not after it ends
            headers = {"Authorization": f"Bearer {token}"}
            assert bridge.client.get("/mm/tools", headers=headers).status_code == 200
            host.cancel()
            assert listener.at_end == [("cancelled", [False])]
            assert not service.resolves(token)
            assert bridge.client.get("/mm/tools", headers=headers).status_code == 401
            assert bridge.client.post("/mm/call", json={"tool": "list_files", "args": {"folder": str(repo)}},
                                      headers=headers).status_code == 401
        assert token not in caplog.text
    finally:
        host.shutdown()
        bridge.close()
        service.shutdown()


# ---- #063 MM5b (decisions 2, 4, 8): look tool host handling -----------------------------------------


def test_a_session_on_claude_gets_a_token_that_resolves():
    rig = ToolRig(engine="claude")
    try:
        rig.start()
        token = rig.token
        assert rig.factory_calls == [("claude", token)] and rig.service.resolves(token)
        assert [spec.name for spec in rig.service.tools_for(token)] == [
            "look", "propose_elevation",
            "create_artifact", "update_artifact", "list_artifacts", "read_artifact",
            "create_figure", "update_figure",
        ]
    finally:
        rig.close()


def test_look_refused_when_no_turn_is_running(tool_rig):
    rig = tool_rig
    rig.start()
    rig.finish_turn()
    token = rig.token
    # No turn running:
    res = rig.service.call(token, "look", {})
    assert res == {"refused": "No question is being answered, so no screenshot was taken."}
    assert rig.listener.of("on_look") == []
    rig.assert_clean_locking()


def test_look_refused_when_session_is_stale(tool_rig):
    rig = tool_rig
    rig.start()
    token = rig.token
    rig.host.submit("Prompt 1")
    # Cancel ends the session:
    rig.host.cancel()
    # Calling look directly with stale generation:
    res = rig.host._do_look(generation=1, engine="agy")
    assert res == {"refused": "No question is being answered, so no screenshot was taken."}
    assert rig.listener.of("on_look") == []


def test_look_camera_rule_on_refused_without_capture():
    captured = []
    fake_capture = lambda *a, **kw: (captured.append((a, kw)), ScreenCapture("C:/fake.jpg", 100, 100, 0, 0, 100, 100))[1]
    rig = ToolRig(engine="agy", capture_fn=fake_capture, look_requires_toggle=True)
    try:
        rig.start()
        rig.finish_turn()
        token = rig.token
        rig.host.submit("Prompt without camera", capture=None)
        res = rig.service.call(token, "look", {})
        expected_refusal = "The user hasn't allowed screenshots for this question. Ask them to turn the HUD's camera on and ask again."
        assert res == {"refused": expected_refusal}
        assert captured == []
        [(ctx, cap, ref)] = rig.listener.of("on_look")
        assert ctx.prompt == "Prompt without camera" and cap is None and ref == expected_refusal
        rig.assert_clean_locking()
    finally:
        rig.close()


@pytest.mark.medium
@pytest.mark.parametrize(
    "look_requires_toggle,prompt,with_initial_capture",
    [
        (True, "Prompt with camera", True),
        (False, "Prompt without camera", False),
    ],
    ids=["rule_on_with_capture", "rule_off_without_capture"],
)
def test_look_camera_rule_succeeds(tmp_path, look_requires_toggle, prompt, with_initial_capture):
    img_file = tmp_path / "look_shot.jpg"
    img_file.write_bytes(b"\xff\xd8\xfffakejpeg")
    cap_obj = ScreenCapture(str(img_file), 1280, 720, 0, 0, 1280, 720)
    rig = ToolRig(engine="agy", capture_fn=lambda *a, **kw: cap_obj, look_requires_toggle=look_requires_toggle)
    try:
        rig.start()
        rig.finish_turn()
        token = rig.token
        initial_cap = ScreenCapture("C:/init.jpg", 1280, 720, 0, 0, 1280, 720) if with_initial_capture else None
        rig.host.submit(prompt, capture=initial_cap)
        res = rig.service.call(token, "look", {})
        assert res == {"path": str(img_file)}
        [(ctx, cap, ref)] = rig.listener.of("on_look")
        assert ctx.prompt == prompt and cap == cap_obj and ref is None
        rig.assert_clean_locking()
    finally:
        rig.close()


def test_look_capture_failure_told_to_listener():
    def failing_capture(*a, **kw):
        raise OSError("display capture device unavailable")

    rig = ToolRig(engine="agy", capture_fn=failing_capture)
    try:
        rig.start()
        rig.finish_turn()
        token = rig.token
        rig.host.submit("Prompt")
        res = rig.service.call(token, "look", {})
        assert res == {"refused": "The screenshot failed: display capture device unavailable"}
        [(ctx, cap, ref)] = rig.listener.of("on_look")
        assert ctx.prompt == "Prompt" and cap is None and ref == "The screenshot failed: display capture device unavailable"
        rig.assert_clean_locking()
    finally:
        rig.close()


def test_look_capture_none_failure_told_to_listener():
    rig = ToolRig(engine="agy", capture_fn=lambda *a, **kw: None)
    try:
        rig.start()
        rig.finish_turn()
        token = rig.token
        rig.host.submit("Prompt")
        res = rig.service.call(token, "look", {})
        assert res == {"refused": "The screenshot failed: no screenshot captured"}
        [(ctx, cap, ref)] = rig.listener.of("on_look")
        assert ctx.prompt == "Prompt" and cap is None and "no screenshot captured" in ref
        rig.assert_clean_locking()
    finally:
        rig.close()


@pytest.mark.medium
def test_look_for_claude_returns_base64_image_and_notifies_listener(tmp_path):
    img_file = tmp_path / "claude_shot.jpg"
    raw_bytes = b"\xff\xd8\xff\xe0claude_jpeg_data"
    img_file.write_bytes(raw_bytes)
    import base64
    expected_b64 = base64.b64encode(raw_bytes).decode("ascii")

    cap_obj = ScreenCapture(str(img_file), 1024, 768, 0, 0, 1024, 768)
    rig = ToolRig(engine="claude", capture_fn=lambda *a, **kw: cap_obj)
    try:
        rig.start()
        rig.finish_turn()
        token = rig.token
        rig.host.submit("What is on screen?")
        res = rig.service.call(token, "look", {})
        assert res == {
            "image_base64": expected_b64,
            "mime_type": "image/jpeg",
            "width": 1024,
            "height": 768,
        }
        [(ctx, cap, ref)] = rig.listener.of("on_look")
        assert ctx.prompt == "What is on screen?" and cap == cap_obj and ref is None
        rig.assert_clean_locking()
    finally:
        rig.close()


@pytest.mark.medium
def test_look_non_vision_model_returns_note_and_notifies_listener(tmp_path):
    img_file = tmp_path / "pi_shot.jpg"
    raw_bytes = b"\xff\xd8\xff\xe0pi_jpeg_data"
    img_file.write_bytes(raw_bytes)

    cap_obj = ScreenCapture(str(img_file), 1024, 768, 0, 0, 1024, 768)
    rig = ToolRig(engine="pi", pi_model="nemotron-3-ultra", capture_fn=lambda *a, **kw: cap_obj)
    try:
        rig.start()
        rig.finish_turn()
        token = rig.token
        rig.host.submit("What is on screen?")
        res = rig.service.call(token, "look", {})
        assert res == {"note": "The model in use can't see images, so this screenshot can't be shown to you."}
        [(ctx, cap, ref)] = rig.listener.of("on_look")
        assert ctx.prompt == "What is on screen?" and cap == cap_obj and ref is None
        rig.assert_clean_locking()
    finally:
        rig.close()


@pytest.mark.medium
def test_look_capture_arguments_and_folder_per_engine(tmp_path):
    calls = []

    def recording_capture(folder, **kwargs):
        calls.append((folder, kwargs))
        f = tmp_path / "dummy.jpg"
        f.write_bytes(b"data")
        return ScreenCapture(str(f), 800, 600, 0, 0, 800, 600)

    # Test AGY
    rig_agy = ToolRig(engine="agy", capture_fn=recording_capture)
    try:
        rig_agy.start()
        rig_agy.finish_turn()
        rig_agy.host.submit("AGY Q")
        rig_agy.service.call(rig_agy.token, "look", {})
        assert len(calls) == 1
        folder, kw = calls[0]
        assert folder == rig_agy.host._engine_config.workspace_dir
        assert kw["max_dimension"] == rig_agy.host._engine_config.screenshot_max_dimension
        assert kw["jpeg_quality"] == rig_agy.host._engine_config.screenshot_jpeg_quality
        assert kw["keep"] == rig_agy.host._engine_config.screenshots_to_keep
        assert kw["archive_dir"] == rig_agy.host._history_config.archive_dir
        assert kw["stale_after_sec"] == rig_agy.host._history_config.capture_stale_after_sec
    finally:
        rig_agy.close()

    # Test Claude
    calls.clear()
    rig_claude = ToolRig(engine="claude", capture_fn=recording_capture)
    try:
        rig_claude.start()
        rig_claude.finish_turn()
        rig_claude.host.submit("Claude Q")
        rig_claude.service.call(rig_claude.token, "look", {})
        assert len(calls) == 1
        folder, kw = calls[0]
        assert folder == rig_claude.host._engine_config.claude_workspace_dir
    finally:
        rig_claude.close()


@pytest.mark.medium
def test_look_refuses_when_turn_ends_before_capture_returns(tmp_path):
    shot = tmp_path / "in_flight.jpg"
    shot.write_bytes(b"data")
    cap = ScreenCapture(str(shot), 800, 600, 0, 0, 800, 600)

    host_ref = []

    def slow_capture(*args, **kwargs):
        host_ref[0]._running = None
        return cap

    rig = ToolRig(engine="agy", capture_fn=slow_capture)
    try:
        rig.start()
        rig.finish_turn()
        host_ref.append(rig.host)
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "look", {})
        assert res == {"refused": "No question is being answered, so no screenshot was taken."}
        assert rig.listener.of("on_look") == []
        assert not shot.exists()
    finally:
        rig.close()


# ---- #063 MM10 (decisions 6, 7): propose_elevation host handling ------------------------------------


def test_propose_elevation_refused_when_no_turn_is_running(tool_rig):
    rig = tool_rig
    rig.start()
    rig.finish_turn()
    token = rig.token
    res = rig.service.call(token, "propose_elevation", {"goal": "Fix bug"})
    assert res == {"refused": "No question is being answered, so nothing was proposed."}
    assert rig.listener.of("on_elevation") == []


def test_propose_elevation_refused_when_orchestrator_not_available():
    rig = ToolRig(engine="agy", elevation_target=None)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "propose_elevation", {"goal": "Fix bug"})
        assert res == {"refused": "Shadow Cursor's orchestrator isn't available. Tell the user it can't be handed over now."}
        assert rig.listener.of("on_elevation") == []
    finally:
        rig.close()


def test_propose_elevation_refused_on_second_proposal_in_same_turn():
    target = {"repo": "C:/repo", "live_run_id": None}
    rig = ToolRig(engine="agy", elevation_target=lambda: target)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res1 = rig.service.call(rig.token, "propose_elevation", {"goal": "First goal"})
        assert res1 == {
            "proposed": True,
            "note": "The user sees a card and decides. Nothing has started. Say in your answer what you proposed and that it waits for their approval.",
        }
        res2 = rig.service.call(rig.token, "propose_elevation", {"goal": "Second goal"})
        assert res2 == {"refused": "You already proposed one in this answer."}
        assert len(rig.listener.of("on_elevation")) == 1
    finally:
        rig.close()


def test_propose_elevation_refused_when_target_returns_refused():
    rig = ToolRig(engine="agy", elevation_target=lambda: {"refused": "no target repository: not a git repo"})
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "propose_elevation", {"goal": "Fix bug"})
        assert res == {"refused": "no target repository: not a git repo"}
        assert rig.listener.of("on_elevation") == []
    finally:
        rig.close()


def test_propose_elevation_refused_when_target_is_not_a_repository_makes_no_card():
    refusal = "can't hand work to the orchestrator in C:/tools/test: C:/tools/test is on a detached HEAD (or not a repository); check out a branch first."
    rig = ToolRig(engine="agy", elevation_target=lambda: {"refused": refusal})
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "propose_elevation", {"goal": "Fix bug"})
        assert res == {"refused": refusal}
        # no proposal reaches the listener, so no card is made and no folder is staged
        assert rig.listener.of("on_elevation") == []
    finally:
        rig.close()


def test_propose_elevation_succeeds_and_notifies_listener():
    target = {"repo": "C:/repo", "live_run_id": "r-123"}
    rig = ToolRig(engine="claude", elevation_target=lambda: target)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Claude question")
        res = rig.service.call(rig.token, "propose_elevation", {"goal": "Refactor parser", "notes": "Use PEG"})
        assert res == {
            "proposed": True,
            "note": "The user sees a card and decides. Nothing has started. Say in your answer what you proposed and that it waits for their approval.",
        }
        elevations = rig.listener.of("on_elevation")
        assert len(elevations) == 1
        ctx, goal, notes, tgt = elevations[0]
        assert goal == "Refactor parser"
        assert notes == "Use PEG"
        assert tgt == target
        assert ctx.prompt == "Claude question"
    finally:
        rig.close()


# ---- #063 MM11: artifact tools host handling -------------------------------------------


def test_artifacts_refused_when_no_turn_is_running(tool_rig):
    rig = tool_rig
    rig.start()
    rig.finish_turn()
    token = rig.token
    # No turn running:
    res = rig.service.call(token, "create_artifact", {"title": "Doc", "content": "Hello"})
    assert res == {"refused": "No question is being answered, so nothing was written."}
    assert rig.listener.of("on_artifact") == []

    res = rig.service.call(token, "update_artifact", {"artifact_id": "art-1", "content": "Updated"})
    assert res == {"refused": "No question is being answered, so nothing was written."}
    assert rig.listener.of("on_artifact") == []

    res = rig.service.call(token, "create_figure", {"title": "Fig", "spec": {"x": {"min": -1, "max": 1}}})
    assert res == {"refused": "No question is being answered, so nothing was written."}
    assert rig.listener.of("on_artifact") == []

    res = rig.service.call(token, "update_figure", {"artifact_id": "fig-1", "spec": {"x": {"min": -1, "max": 1}}})
    assert res == {"refused": "No question is being answered, so nothing was written."}
    assert rig.listener.of("on_artifact") == []

    res = rig.service.call(token, "list_artifacts", {})
    assert res == {"refused": "No question is being answered, so nothing was written."}

    res = rig.service.call(token, "read_artifact", {"artifact_id": "art-1"})
    assert res == {"refused": "No question is being answered, so nothing was written."}


def test_artifacts_refused_when_store_not_available():
    rig = ToolRig(engine="claude", artifacts=None)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "create_artifact", {"title": "Doc", "content": "Hello"})
        assert res == {"refused": "Artifacts aren't available in this session."}
        assert rig.listener.of("on_artifact") == []
    finally:
        rig.close()


def test_artifacts_store_refusal_returns_refusal_and_tells_listener_nothing():
    from unittest.mock import Mock
    from src.middleman.artifacts import ArtifactRefusal

    mock_store = Mock()
    mock_store.create.side_effect = ArtifactRefusal("Artifact ledger is full (maximum 500 artifacts reached).")

    rig = ToolRig(engine="agy", artifacts=lambda: mock_store)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "create_artifact", {"title": "Doc", "content": "Hello"})
        assert res == {"refused": "Artifact ledger is full (maximum 500 artifacts reached)."}
        assert rig.listener.of("on_artifact") == []
    finally:
        rig.close()


@pytest.mark.parametrize(
    "tool,method,args",
    [
        ("create_artifact", "create", {"title": "Doc", "content": "Hello"}),
        ("update_artifact", "update", {"artifact_id": "art-1", "content": "Updated"}),
        ("create_figure", "create_figure", {"title": "Fig", "spec": {"x": {"min": -1, "max": 1}}}),
        ("update_figure", "update_figure", {"artifact_id": "fig-1", "spec": {"x": {"min": -1, "max": 1}}}),
    ],
)
def test_artifacts_refused_when_turn_ends_during_store_write(tool, method, args):
    from types import SimpleNamespace

    class EndingStore:
        def __init__(self, rig):
            self.rig = rig

        def _end_and_return(self, *a, **kw):
            self.rig.finish_turn()
            return SimpleNamespace(artifact_id="art-1", title="T", version=1)

        def __getattr__(self, name):
            assert name == method
            return self._end_and_return

    rig = ToolRig(engine="claude", artifacts=lambda: store)
    store = EndingStore(rig)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, tool, args)
        assert res == {"refused": "No question is being answered, so nothing was written."}
        assert rig.listener.of("on_artifact") == []
    finally:
        rig.close()


@pytest.mark.medium
def test_artifacts_create_and_update_succeeds_notifies_listener_and_names_no_path(tmp_path):
    from src.middleman.artifacts import ArtifactStore

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rig = ToolRig(engine="agy", artifacts=lambda: store)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Create something")
        res = rig.service.call(rig.token, "create_artifact", {"title": "Plan", "content": "Line 1\nLine 2"})
        assert "artifact_id" in res and res["title"] == "Plan" and res["version"] == 1
        assert "path" not in res and "file_path" not in res
        assert str(tmp_path) not in str(res)

        artifacts_heard = rig.listener.of("on_artifact")
        assert len(artifacts_heard) == 1
        ctx, record = artifacts_heard[0]
        assert ctx.prompt == "Create something"
        assert record.title == "Plan"
        assert record.version == 1

        # update
        res_up = rig.service.call(rig.token, "update_artifact", {
            "artifact_id": res["artifact_id"],
            "content": "Line 1\nLine 2 modified",
        })
        assert res_up["artifact_id"] == res["artifact_id"]
        assert res_up["title"] == "Plan"
        assert res_up["version"] == 2
        assert "path" not in res_up and "file_path" not in res_up
        assert str(tmp_path) not in str(res_up)

        artifacts_heard2 = rig.listener.of("on_artifact")
        assert len(artifacts_heard2) == 2
        ctx2, record2 = artifacts_heard2[1]
        assert record2.version == 2
    finally:
        rig.close()


@pytest.mark.medium
def test_artifacts_list_and_read_tell_listener_nothing(tmp_path):
    from src.middleman.artifacts import ArtifactStore

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rec = store.create("Test Title", "Sample body\nSecond line", exchange_id="ex-1", session_id="s-1")

    rig = ToolRig(engine="claude", artifacts=lambda: store)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Read something")
        # List:
        res_list = rig.service.call(rig.token, "list_artifacts", {})
        assert "artifacts" in res_list and len(res_list["artifacts"]) == 1
        item = res_list["artifacts"][0]
        assert item["artifact_id"] == rec.artifact_id
        assert item["title"] == "Test Title"
        assert item["version"] == 1
        assert item["first_line"] == "Sample body"
        assert "path" not in item and str(tmp_path) not in str(item)
        assert rig.listener.of("on_artifact") == []

        # Read:
        res_read = rig.service.call(rig.token, "read_artifact", {"artifact_id": rec.artifact_id})
        assert res_read["artifact_id"] == rec.artifact_id
        assert res_read["title"] == "Test Title"
        assert res_read["content"] == "Sample body\nSecond line"
        assert "path" not in res_read and str(tmp_path) not in str(res_read)
        assert rig.listener.of("on_artifact") == []

        # Read nonexistent:
        res_missing = rig.service.call(rig.token, "read_artifact", {"artifact_id": "nonexistent"})
        assert "refused" in res_missing
        assert rig.listener.of("on_artifact") == []
    finally:
        rig.close()


@pytest.mark.medium
def test_propose_elevation_with_unknown_artifact_id_refused(tmp_path):
    from src.middleman.artifacts import ArtifactStore

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    target = {"repo": "C:/repo", "live_run_id": None}
    rig = ToolRig(engine="claude", elevation_target=lambda: target, artifacts=lambda: store)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "propose_elevation", {
            "goal": "Fix bug",
            "artifacts": ["unknown-art-id"],
        })
        assert res == {"refused": "Unknown artifact ID: unknown-art-id"}
        assert rig.listener.of("on_elevation") == []
    finally:
        rig.close()


@pytest.mark.medium
def test_propose_elevation_with_valid_artifacts_succeeds(tmp_path):
    from src.middleman.artifacts import ArtifactStore

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rec = store.create("Spec", "Spec content", exchange_id="ex-1", session_id="s-1")
    target = {"repo": "C:/repo", "live_run_id": None}
    rig = ToolRig(engine="agy", elevation_target=lambda: target, artifacts=lambda: store)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        res = rig.service.call(rig.token, "propose_elevation", {
            "goal": "Refactor code",
            "artifacts": [rec.artifact_id],
        })
        assert res["proposed"] is True
        assert len(rig.listener.of("on_elevation")) == 1
    finally:
        rig.close()


@pytest.mark.medium
def test_propose_elevation_with_more_than_5_artifacts_rejected(tmp_path):
    from src.middleman.service import InvalidArguments

    target = {"repo": "C:/repo", "live_run_id": None}
    rig = ToolRig(engine="claude", elevation_target=lambda: target)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Prompt")
        with pytest.raises(InvalidArguments):
            rig.service.call(rig.token, "propose_elevation", {
                "goal": "Too many docs",
                "artifacts": ["1", "2", "3", "4", "5", "6"],
            })
    finally:
        rig.close()


@pytest.mark.medium
def test_figure_create_and_update_succeeds_notifies_listener_and_names_no_path(tmp_path, monkeypatch):
    from src.middleman.artifacts import ArtifactStore

    def fake_draw(spec, png_path, thumb_path):
        with open(png_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake")
        with open(thumb_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nthumb")
        return {"ok": True}

    monkeypatch.setattr("src.middleman.artifacts.draw_figure", fake_draw)

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rig = ToolRig(engine="agy", artifacts=lambda: store)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Plot a graph")
        spec = {"x": {"min": -10, "max": 10}, "functions": [{"expr": "sin(x)"}]}
        res = rig.service.call(rig.token, "create_figure", {"title": "Sine Wave", "spec": spec})
        assert "artifact_id" in res and res["title"] == "Sine Wave" and res["version"] == 1
        assert "path" not in res and "file_path" not in res
        assert str(tmp_path) not in str(res)

        artifacts_heard = rig.listener.of("on_artifact")
        assert len(artifacts_heard) == 1
        ctx, record = artifacts_heard[0]
        assert ctx.prompt == "Plot a graph"
        assert record.title == "Sine Wave"
        assert record.version == 1
        assert record.kind == "figure"

        # update figure
        spec2 = {"x": {"min": -5, "max": 5}, "functions": [{"expr": "cos(x)"}]}
        res_up = rig.service.call(rig.token, "update_figure", {
            "artifact_id": res["artifact_id"],
            "spec": spec2,
        })
        assert res_up["artifact_id"] == res["artifact_id"]
        assert res_up["title"] == "Sine Wave"
        assert res_up["version"] == 2
        assert "path" not in res_up and "file_path" not in res_up

        artifacts_heard2 = rig.listener.of("on_artifact")
        assert len(artifacts_heard2) == 2
        ctx2, record2 = artifacts_heard2[1]
        assert record2.version == 2
        assert record2.kind == "figure"

        # read figure
        res_read = rig.service.call(rig.token, "read_artifact", {"artifact_id": res["artifact_id"]})
        assert res_read["artifact_id"] == res["artifact_id"]
        assert res_read["kind"] == "figure"
        assert res_read["title"] == "Sine Wave"
        assert res_read["version"] == 2
        assert res_read["spec"] == spec2
        assert "path" not in res_read

        # list artifacts
        res_list = rig.service.call(rig.token, "list_artifacts", {})
        assert "artifacts" in res_list and len(res_list["artifacts"]) == 1
        assert res_list["artifacts"][0]["kind"] == "figure"
    finally:
        rig.close()


@pytest.mark.medium
def test_figure_spec_refusal_and_timeout_refusal_handled(tmp_path, monkeypatch):
    from src.middleman.artifacts import ArtifactStore

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rig = ToolRig(engine="claude", artifacts=lambda: store)
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Plot something invalid")
        # Spec refusal
        res = rig.service.call(rig.token, "create_figure", {
            "title": "Bad Spec",
            "spec": {"x": {"min": 5, "max": -5}},
        })
        assert "refused" in res
        assert "x: min must be less than max" in res["refused"]
        assert rig.listener.of("on_artifact") == []

        # Drawing failure / timeout
        def failing_draw(spec, png_path, thumb_path):
            return {"ok": False, "field": "drawing", "reason": "The drawing took too long and was stopped."}

        monkeypatch.setattr("src.middleman.artifacts.draw_figure", failing_draw)
        res_fail = rig.service.call(rig.token, "create_figure", {
            "title": "Slow",
            "spec": {"x": {"min": 0, "max": 1}, "functions": [{"expr": "x"}]},
        })
        assert "refused" in res_fail
        assert "drawing: The drawing took too long and was stopped." in res_fail["refused"]
        assert rig.listener.of("on_artifact") == []
    finally:
        rig.close()


def _fake_draw_png(payload_bytes: bytes = b"\x89PNG\r\n\x1a\nfake-figure"):
    def _draw(spec, png_path, thumb_path):
        with open(png_path, "wb") as f:
            f.write(payload_bytes)
        with open(thumb_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nthumb")
        return {"ok": True}
    return _draw


@pytest.mark.medium
@pytest.mark.parametrize("engine", ["claude", "pi"])
def test_read_artifact_figure_returns_base64_and_spec_for_claude_and_pi(tmp_path, monkeypatch, engine):
    import base64
    from src.config import EngineConfig, MiddlemanConfig
    from src.middleman.artifacts import ArtifactStore

    png_bytes = b"\x89PNG\r\n\x1a\nplot-bytes"
    monkeypatch.setattr("src.middleman.artifacts.draw_figure", _fake_draw_png(png_bytes))
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    ecfg = EngineConfig(workspace_dir=str(tmp_path / "agy_ws"), pi_vision_models=("gemma4:31b",))
    mcfg = MiddlemanConfig(engine=engine, pi_model="gemma4:31b")
    rig = ToolRig(engine=engine, artifacts=lambda: store)
    rig.host._engine_config = ecfg
    rig.host._config = mcfg
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Read my figure")
        spec = {"x": {"min": 0, "max": 10}, "functions": [{"expr": "x"}]}
        created = rig.service.call(rig.token, "create_figure", {"title": "Line", "spec": spec})
        res = rig.service.call(rig.token, "read_artifact", {"artifact_id": created["artifact_id"]})
        assert res["kind"] == "figure"
        assert res["title"] == "Line"
        assert res["version"] == 1
        assert res["spec"] == spec
        assert res["mime_type"] == "image/png"
        assert base64.b64decode(res["image_base64"]) == png_bytes
        assert "image_path" not in res
    finally:
        rig.close()


@pytest.mark.medium
def test_read_artifact_figure_for_agy_copies_once_and_sweep_ignores_it(tmp_path, monkeypatch):
    from pathlib import Path
    from src.config import EngineConfig
    from src.middleman.artifacts import ArtifactStore
    from src.transcript import sweep_captures

    png_v1 = b"\x89PNG\r\n\x1a\nfig-v1"
    png_v2 = b"\x89PNG\r\n\x1a\nfig-v2"
    monkeypatch.setattr("src.middleman.artifacts.draw_figure", _fake_draw_png(png_v1))
    capture_dir = tmp_path / "agy_ws"
    capture_dir.mkdir()
    archive_dir = tmp_path / "archive"
    # Place an older figure copy from a previous session to verify cleanup.
    stale_fig = capture_dir / "figure-old-session.png"
    stale_fig.write_bytes(b"old")

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    ecfg = EngineConfig(workspace_dir=str(capture_dir))
    rig = ToolRig(engine="agy", artifacts=lambda: store)
    rig.host._engine_config = ecfg
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Read figure")
        spec1 = {"x": {"min": 0, "max": 5}, "functions": [{"expr": "x"}]}
        created = rig.service.call(rig.token, "create_figure", {"title": "AGY Fig", "spec": spec1})
        res1 = rig.service.call(rig.token, "read_artifact", {"artifact_id": created["artifact_id"]})
        assert res1["kind"] == "figure"
        assert res1["spec"] == spec1
        assert "image_base64" not in res1
        img_path = Path(res1["image_path"])
        assert img_path.parent == capture_dir
        assert img_path.read_bytes() == png_v1
        assert "view_file" in res1["note"]
        assert str(img_path) in res1["note"]
        assert list(capture_dir.glob("figure-*.png")) == [img_path]
        assert not stale_fig.exists()

        # Second read (new version) replaces the single copy instead of accumulating files.
        monkeypatch.setattr("src.middleman.artifacts.draw_figure", _fake_draw_png(png_v2))
        spec2 = {"x": {"min": 0, "max": 10}, "functions": [{"expr": "2*x"}]}
        rig.service.call(rig.token, "update_figure", {"artifact_id": created["artifact_id"], "spec": spec2})
        res2 = rig.service.call(rig.token, "read_artifact", {"artifact_id": created["artifact_id"]})
        assert res2["image_path"] == res1["image_path"]
        assert img_path.read_bytes() == png_v2
        assert list(capture_dir.glob("figure-*.png")) == [img_path]

        # Screenshot sweep must not archive or touch figure-*.png.
        moved = sweep_captures(str(capture_dir), str(archive_dir), keep=0, stale_after_sec=0.0)
        assert moved == []
        assert img_path.exists()
    finally:
        rig.close()


@pytest.mark.medium
@pytest.mark.parametrize("engine", ["claude", "agy", "pi"])
def test_read_artifact_document_is_unchanged_for_all_engines(tmp_path, engine):
    from src.config import EngineConfig
    from src.middleman.artifacts import ArtifactStore

    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rig = ToolRig(engine=engine, artifacts=lambda: store)
    rig.host._engine_config = EngineConfig(workspace_dir=str(tmp_path / "ws"))
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Write doc")
        created = rig.service.call(rig.token, "create_artifact", {"title": "Notes", "content": "# Hello\nBody"})
        res = rig.service.call(rig.token, "read_artifact", {"artifact_id": created["artifact_id"]})
        assert res == {
            "artifact_id": created["artifact_id"],
            "kind": "document",
            "title": "Notes",
            "version": 1,
            "content": "# Hello\nBody",
        }
    finally:
        rig.close()


@pytest.mark.medium
def test_read_artifact_figure_non_vision_model_gets_spec_and_note(tmp_path, monkeypatch):
    from src.config import EngineConfig, MiddlemanConfig
    from src.middleman.artifacts import ArtifactStore

    monkeypatch.setattr("src.middleman.artifacts.draw_figure", _fake_draw_png())
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rig = ToolRig(engine="pi", artifacts=lambda: store)
    rig.host._engine_config = EngineConfig(workspace_dir=str(tmp_path / "ws"), pi_vision_models=("other-vision",))
    rig.host._config = MiddlemanConfig(engine="pi", pi_model="text-only-model")
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Read fig")
        spec = {"x": {"min": 0, "max": 1}, "functions": [{"expr": "x"}]}
        created = rig.service.call(rig.token, "create_figure", {"title": "NoVision", "spec": spec})
        res = rig.service.call(rig.token, "read_artifact", {"artifact_id": created["artifact_id"]})
        assert res["kind"] == "figure"
        assert res["spec"] == spec
        assert "image_base64" not in res
        assert "image_path" not in res
        assert "can't see images" in res["note"]
    finally:
        rig.close()


@pytest.mark.medium
def test_read_artifact_figure_missing_png_returns_spec_and_note(tmp_path, monkeypatch):
    from pathlib import Path
    from src.config import EngineConfig
    from src.middleman.artifacts import ArtifactStore

    monkeypatch.setattr("src.middleman.artifacts.draw_figure", _fake_draw_png())
    store = ArtifactStore(tmp_path / "artifacts", runs_root=tmp_path)
    rig = ToolRig(engine="claude", artifacts=lambda: store)
    rig.host._engine_config = EngineConfig(workspace_dir=str(tmp_path / "ws"))
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Read fig")
        spec = {"x": {"min": 0, "max": 2}, "functions": [{"expr": "x"}]}
        created = rig.service.call(rig.token, "create_figure", {"title": "Missing", "spec": spec})
        rec = store.get(created["artifact_id"])
        Path(rec.path).unlink()
        res = rig.service.call(rig.token, "read_artifact", {"artifact_id": created["artifact_id"]})
        assert res["kind"] == "figure"
        assert res["spec"] == spec
        assert "image_base64" not in res
        assert "image_path" not in res
        assert "missing" in res["note"].lower()
    finally:
        rig.close()


@pytest.mark.medium
def test_read_artifact_refuses_path_outside_artifacts_folder(tmp_path):
    from types import SimpleNamespace

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_png = outside / "secret.png"
    outside_png.write_bytes(b"\x89PNG\r\n\x1a\nsecret")
    (outside / "secret.json").write_text("{}", encoding="utf-8")

    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir()

    class _FakeStore:
        folder = artifacts_dir

        def get(self, artifact_id, version=None):
            return SimpleNamespace(
                artifact_id=artifact_id,
                kind="figure",
                title="Escape",
                version=1,
                path=str(outside_png),
            )

    rig = ToolRig(engine="claude", artifacts=lambda: _FakeStore())
    try:
        rig.start()
        rig.finish_turn()
        rig.host.submit("Read escape")
        res = rig.service.call(rig.token, "read_artifact", {"artifact_id": "esc-1"})
        assert "refused" in res
        assert "outside artifacts directory" in res["refused"]
        assert "image_base64" not in res
    finally:
        rig.close()

