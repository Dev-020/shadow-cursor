"""
#038 O5a step T2: the messaging tools -- `tell`, `mail`, `answer`, `read_mail`, `mark_mail_read`,
the worker's `tell_orchestrator`/`ask_orchestrator`/`mail_orchestrator`, `report_progress`,
`report_done` (brief decisions 8-10), and `Scheduler.orchestrator_queue`.

Fakes only (the scheduler with FakePortFactory/FakeWorktreeOps, FastAPI's TestClient, a fake
orchestrator port); asks run with a small injected timeout.

Run: python -m pytest tests/test_orchestration_tools_mail.py
"""

import dataclasses
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import config as app_config
from src.orchestration import ledger, tool_specs
from src.orchestration.mcp_tools import ToolService
from src.orchestration.models import WorkerState
from scheduler_test_helpers import wait_until
from test_orchestration_tools_transport import _call, _make, _run, _spawn_started

pytestmark = pytest.mark.medium

ASK_SEC = 0.15  # the injected default ask wait


class FakeOrchestrator:
    """The orchestrator's port, as `attach_orchestrator` takes it."""

    def __init__(self, busy=False):
        self.busy = busy
        self.submitted: list[str] = []

    def submit(self, prompt):
        self.submitted.append(prompt)
        return True

    def is_busy(self):
        return self.busy

    def stop(self):
        pass


@pytest.fixture
def env(tmp_path, request):
    # The ask's floor comes from the config (T3: `ask_timeout_min_sec`), lowered here to keep the
    # file's asks short.
    e = _make(tmp_path, ask_timeout_sec=ASK_SEC, ask_timeout_min_sec=0.05)

    def _done():
        e.tools.shutdown()
        e.sched.shutdown()
        e.sched.drain(5)

    request.addfinalizer(_done)
    return e


def _setup(env, *, attach=True, busy=False):
    """A run with its orchestrator token (and, with `attach`, a started fake orchestrator port)
    and one started worker. Returns (run, orchestrator token, orchestrator port, worker id,
    worker port)."""
    run = _run(env)
    orch = env.sched.issue_orchestrator_token(run.run_id)
    port = None
    if attach:
        port = FakeOrchestrator(busy=busy)
        env.events = env.sched.attach_orchestrator(run.run_id, port, started=True)
    wid, wport = _spawn_started(env, run)
    return run, orch, port, wid, wport


def _result(response):
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _box(env, run, recipient, **kwargs):
    return ledger.list_mail(run.run_id, recipient, runs_root=env.root, **kwargs)


def _mail(env, run, mail_id):
    rows = ledger.dump_run(run.run_id, runs_root=env.root)["mail"]
    row = next(r for r in rows if r["id"] == mail_id)
    return row


def _ask(env, token, question="which file?", **args):
    """Starts an ask on the service's executor (as the bridge does); returns its future."""
    future, _ = env.tools.start_call(token, "ask_orchestrator", dict(question=question, **args), None)
    return future


# ---------------------------------------------------------------------------
# Recipients (Q3), tell vs mail, report_done, report_progress
# ---------------------------------------------------------------------------


def test_q3_a_workers_mail_tools_go_to_the_orchestrator_and_take_no_recipient(env):
    run, orch, oport, wid, wport = _setup(env)
    token = wport.spec.agent_token
    for tool in ("tell_orchestrator", "mail_orchestrator"):
        response = _call(env, token, tool, {"text": "hi", "to": "w-run-0001-2"})
        assert response.status_code == 422 and response.json()["field"] == "to"
        result = _result(_call(env, token, tool, {"text": f"via {tool}"}))
        assert result["to"] == "orchestrator"
        mail = _mail(env, run, result["mailed"])
        assert (mail["from_"], mail["to"], mail["kind"]) == (wid, "orchestrator", "note")
    report = _result(_call(env, token, "report_done", {"summary": "done: tests pass"}))
    assert _mail(env, run, report["mailed"])["kind"] == "report"
    assert report["to"] == "orchestrator"


def test_q3_the_orchestrator_writes_only_to_a_live_worker_of_its_own_run(env):
    run, orch, oport, wid, wport = _setup(env)
    other = _run(env)
    other_wid, _ = _spawn_started(env, other, "b")
    for to in ("orchestrator", "user", "system", other_wid, "w-run-0001-99"):
        for tool in ("tell", "mail"):
            result = _result(_call(env, orch, tool, {"to": to, "text": "x"}))
            assert "refused" in result, (tool, to)
    assert _box(env, other, other_wid) == []
    assert _result(_call(env, orch, "mail", {"to": wid, "text": "fine"}))["to"] == wid
    env.sched.stop_worker(run.run_id, wid, reason="done")
    result = _result(_call(env, orch, "tell", {"to": wid, "text": "x"}))
    assert result["refused"] == f"{wid} is stopped; its session has ended"


def test_tell_delivers_a_turn_and_mail_does_not(env):
    run, orch, oport, wid, wport = _setup(env)
    told = _result(_call(env, orch, "tell", {"to": wid, "text": "short line"}))
    assert _mail(env, run, told["mailed"])["delivered_at"] is not None
    assert len(wport.submitted) == 2 and told["mailed"] in wport.submitted[-1]  # the brief, then the tell

    long = _result(_call(env, orch, "mail", {"to": wid, "text": "x" * 8000}))
    assert _mail(env, run, long["mailed"])["delivered_at"] is None
    assert len(wport.submitted) == 2
    assert _call(env, orch, "mail", {"to": wid, "text": "x" * 8001}).status_code == 422
    assert _call(env, orch, "tell", {"to": wid, "text": "x" * 1001}).status_code == 422

    # The worker's side: tell_orchestrator and report_done deliver, mail_orchestrator doesn't.
    token = wport.spec.agent_token
    before = len(oport.submitted)
    mailed = _result(_call(env, token, "mail_orchestrator", {"text": "later"}))
    assert _mail(env, run, mailed["mailed"])["delivered_at"] is None and len(oport.submitted) == before
    told = _result(_call(env, token, "tell_orchestrator", {"text": "now"}))
    assert _mail(env, run, told["mailed"])["delivered_at"] is not None
    assert len(oport.submitted) == before + 1 and told["mailed"] in oport.submitted[-1]
    report = _result(_call(env, token, "report_done", {"summary": "done"}))
    assert _mail(env, run, report["mailed"])["delivered_at"] is not None
    assert len(oport.submitted) == before + 2


def test_a_busy_recipients_tell_waits_for_its_turn_to_end(env):
    run, orch, oport, wid, wport = _setup(env)
    wport.busy = True
    told = _result(_call(env, orch, "tell", {"to": wid, "text": "when you can"}))
    assert _mail(env, run, told["mailed"])["delivered_at"] is None
    wport.busy = False
    wport.turn_ended()
    assert _mail(env, run, told["mailed"])["delivered_at"] is not None


def test_report_progress_posts_to_the_workers_channel_with_an_event_and_no_mail(env):
    run, orch, oport, wid, wport = _setup(env)
    before = len(oport.submitted)
    result = _result(_call(env, wport.spec.agent_token, "report_progress", {"text": "halfway"}))
    messages = ledger.list_messages(run.run_id, runs_root=env.root)
    posted = next(m for m in messages if m.message_id == result["posted"])
    assert (posted.sender, posted.text, posted.channel) == (wid, "halfway", f"worker:{wid}")
    events = ledger.list_events(run.run_id, runs_root=env.root)
    assert any(e.worker_id == wid and "halfway" in e.text for e in events)
    assert _box(env, run, "orchestrator") == [] and len(oport.submitted) == before
    assert _call(env, wport.spec.agent_token, "report_progress", {"text": "x" * 501}).status_code == 422


# ---------------------------------------------------------------------------
# Hops (decision 9)
# ---------------------------------------------------------------------------


def test_hops_come_from_the_callers_current_trigger_and_the_cap_refuses(env, monkeypatch):
    monkeypatch.setattr(app_config, "ORCHESTRATION_CONFIG", dataclasses.replace(app_config.ORCHESTRATION_CONFIG, mail_hop_cap=1))
    run, orch, oport, wid, wport = _setup(env)
    first = _result(_call(env, orch, "tell", {"to": wid, "text": "start"}))
    assert _mail(env, run, first["mailed"])["hops"] == 0  # the orchestrator's turn had no trigger
    assert env.sched.current_trigger(run.run_id, wid) == first["mailed"]

    back = _result(_call(env, wport.spec.agent_token, "tell_orchestrator", {"text": "ack"}))
    assert _mail(env, run, back["mailed"])["hops"] == 1
    assert env.sched.current_trigger(run.run_id, "orchestrator") == back["mailed"]

    refused = _result(_call(env, orch, "tell", {"to": wid, "text": "and again"}))
    assert "hop cap (1) exceeded" in refused["refused"]
    assert len(_box(env, run, wid)) == 1


# ---------------------------------------------------------------------------
# read_mail and mark_mail_read (decision 9)
# ---------------------------------------------------------------------------


def _system_mail(env, run, to, body, count=1):
    return [ledger.file_mail(run.run_id, "system", to, "notice", body, runs_root=env.root) for _ in range(count)]


def test_read_mail_returns_unread_oldest_first_capped_by_items_and_marks_nothing(env):
    run, orch, oport, wid, wport = _setup(env)
    filed = _system_mail(env, run, wid, "n", count=25)
    result = _result(_call(env, wport.spec.agent_token, "read_mail"))
    assert [m["id"] for m in result["mail"]] == [m.id for m in filed[:20]]
    assert result["more"] == 5
    assert result["mail"][0] == {
        "id": filed[0].id, "from": "system", "kind": "notice", "filed_at": filed[0].filed_at,
        "in_reply_to": None, "body": "n",
    }
    assert result["unread"] == 25 and "previews" in result  # its own keys don't collide
    assert len(ledger.list_unread(run.run_id, wid, runs_root=env.root)) == 25
    assert _call(env, wport.spec.agent_token, "read_mail", {"request_id": "x"}).status_code == 422


def test_read_mail_caps_at_30000_characters_with_whole_bodies(env):
    run, orch, oport, wid, wport = _setup(env)
    _system_mail(env, run, wid, "y" * 8000, count=5)
    result = _result(_call(env, wport.spec.agent_token, "read_mail"))
    assert len(result["mail"]) == 3 and result["more"] == 2
    assert all(len(m["body"]) == 8000 for m in result["mail"])
    # One body over the cap is still returned whole.
    lone = _run(env)
    lone_wid, lone_port = _spawn_started(env, lone, "c")
    _system_mail(env, lone, lone_wid, "z" * 31000)
    result = _result(_call(env, lone_port.spec.agent_token, "read_mail"))
    assert len(result["mail"]) == 1 and len(result["mail"][0]["body"]) == 31000 and result["more"] == 0


def test_mark_mail_read_marks_the_callers_own_and_refuses_others_by_name(env):
    run, orch, oport, wid, wport = _setup(env)
    mine = _system_mail(env, run, wid, "for the worker", count=2)
    theirs = _system_mail(env, run, "orchestrator", "for the orchestrator")[0]
    token = wport.spec.agent_token
    result = _result(_call(env, token, "mark_mail_read", {"ids": [mine[0].id, theirs.id, "MAIL-9999"]}))
    assert result["marked"] == [mine[0].id] and result["already_read"] == []
    assert result["not_marked"] == {
        theirs.id: f"{theirs.id} isn't in your mailbox", "MAIL-9999": "MAIL-9999 isn't in your mailbox",
    }
    assert _mail(env, run, theirs.id)["read_at"] is None
    assert result["unread"] == 1

    again = _result(_call(env, token, "mark_mail_read", {"ids": [mine[0].id, mine[1].id]}))
    assert again["marked"] == [mine[1].id] and again["already_read"] == [mine[0].id]
    refused = _result(_call(env, token, "mark_mail_read", {"ids": [theirs.id]}))
    assert refused["refused"] == f"{theirs.id} isn't in your mailbox"
    # The orchestrator marks its own.
    assert _result(_call(env, orch, "mark_mail_read", {"ids": [theirs.id]}))["marked"] == [theirs.id]


# ---------------------------------------------------------------------------
# orchestrator_queue and ask_orchestrator (decision 10)
# ---------------------------------------------------------------------------


def test_orchestrator_queue_reports_attached_busy_and_waiting(env):
    run = _run(env)
    assert env.sched.orchestrator_queue(run.run_id) == {"attached": False, "ready": False, "busy": False, "waiting": 0}
    port = FakeOrchestrator(busy=True)
    env.sched.attach_orchestrator(run.run_id, port)
    assert env.sched.orchestrator_queue(run.run_id) == {"attached": True, "ready": False, "busy": True, "waiting": 0}
    _system_mail(env, run, "orchestrator", "queued")
    port.busy = False
    events = env.sched.attach_orchestrator(run.run_id, port, started=True)  # delivers it
    assert env.sched.orchestrator_queue(run.run_id) == {"attached": True, "ready": True, "busy": False, "waiting": 0}
    port.busy = True
    _system_mail(env, run, "orchestrator", "another")
    assert env.sched.orchestrator_queue(run.run_id)["waiting"] == 1
    events.on_process_exit("exit")
    assert env.sched.orchestrator_queue(run.run_id)["attached"] is False


def test_ask_answered_in_time(env):
    run, orch, oport, wid, wport = _setup(env)
    wport.busy = True  # the worker is mid-turn, inside its ask
    future = _ask(env, wport.spec.agent_token, timeout_sec=10)
    question = wait_until(lambda: [m for m in _box(env, run, "orchestrator") if m.kind == "question"])[0]
    assert question.body == "which file?" and question.from_ == wid
    # The question was delivered: a turn for it (the ask files, registers, checks, then delivers).
    assert wait_until(lambda: oport.submitted) and question.id in oport.submitted[-1]
    assert not future.done()

    answered = _result(_call(env, orch, "answer", {"question_id": question.id, "text": "src/app.py"}))
    assert answered["answered"] == question.id and answered["to"] == wid
    result = future.result(5)
    assert result["status"] == "answered" and result["answer"] == "src/app.py"
    assert result["question_id"] == question.id and result["reply_id"] == answered["reply_id"]
    assert "unread" in result and "previews" in result
    reply = _mail(env, run, answered["reply_id"])
    assert reply["in_reply_to"] == question.id and reply["kind"] == "reply"
    assert reply["read_at"] is not None  # the worker saw it in the result
    assert _mail(env, run, question.id)["read_at"] is not None
    # Handed to the waiter, not delivered as a turn.
    wport.busy = False
    wport.turn_ended()
    assert not any(answered["reply_id"] in p for p in wport.submitted)


def test_ask_times_out_and_the_answer_arrives_later_as_delivered_mail(env):
    run, orch, oport, wid, wport = _setup(env)
    result = _result(_call(env, wport.spec.agent_token, "ask_orchestrator", {"question": "ok?"}))
    assert result["status"] == "timeout" and "arrive as mail" in result["note"]
    question_id = result["question_id"]
    assert _mail(env, run, question_id)["read_at"] is None

    submitted = len(wport.submitted)
    answered = _result(_call(env, orch, "answer", {"question_id": question_id, "text": "yes"}))
    reply = _mail(env, run, answered["reply_id"])
    assert reply["delivered_at"] is not None and reply["read_at"] is None
    assert len(wport.submitted) == submitted + 1 and answered["reply_id"] in wport.submitted[-1]


def test_ask_is_unavailable_without_an_orchestrator_and_busy_with_turns_queued(env):
    run, orch, oport, wid, wport = _setup(env, attach=False)
    token = wport.spec.agent_token
    result = _result(_call(env, token, "ask_orchestrator", {"question": "q"}, request_id="a1"))
    assert result["status"] == "unavailable"
    assert _box(env, run, "orchestrator") == []
    assert ledger.lookup_request(run.run_id, f"{wid}:a1", runs_root=env.root) is None  # not recorded

    port = FakeOrchestrator(busy=True)
    env.sched.attach_orchestrator(run.run_id, port, started=True)
    _system_mail(env, run, "orchestrator", "a notice waiting for its next turn")
    result = _result(_call(env, token, "ask_orchestrator", {"question": "q"}, request_id="a1"))
    assert result["status"] == "busy" and result["waiting"] == 1 and "mail_orchestrator" in result["note"]
    assert [m.kind for m in _box(env, run, "orchestrator")] == ["notice"]
    assert ledger.lookup_request(run.run_id, f"{wid}:a1", runs_root=env.root) is None

    # Busy with nothing queued: the question is filed and waits for the turn to end.
    env.sched.deliver(run.run_id, "orchestrator")
    ledger.mark_read(run.run_id, "orchestrator", _box(env, run, "orchestrator")[0].id, runs_root=env.root)
    result = _result(_call(env, token, "ask_orchestrator", {"question": "q"}, request_id="a1"))
    assert result["status"] == "timeout"
    assert ledger.lookup_request(run.run_id, f"{wid}:a1", runs_root=env.root)["result"] == {
        "status": "asked", "question_id": result["question_id"],
    }


def test_a_second_ask_is_refused_while_one_is_in_flight(env):
    run, orch, oport, wid, wport = _setup(env)
    token = wport.spec.agent_token
    first = _result(_call(env, token, "ask_orchestrator", {"question": "one"}))
    assert first["status"] == "timeout"
    second = _result(_call(env, token, "ask_orchestrator", {"question": "two"}))
    assert second["refused"] == (
        f"your question {first['question_id']} is still waiting for an answer; the answer will arrive as mail"
    )
    assert len([m for m in _box(env, run, "orchestrator") if m.kind == "question"]) == 1
    _call(env, orch, "answer", {"question_id": first["question_id"], "text": "a"})
    assert _result(_call(env, token, "ask_orchestrator", {"question": "two"}))["status"] == "timeout"


def test_an_answer_landing_between_filing_and_waiting_is_not_lost(env):
    run, orch, oport, wid, wport = _setup(env)
    wport.busy = True
    register = env.tools.register_ask
    landed = {}

    def answer_first(run_id, question_id, *rest):
        # The orchestrator answers before the ask registers its waiter: no waiter, so it delivers.
        landed.update(_result(_call(env, orch, "answer", {"question_id": question_id, "text": "early"})))
        return register(run_id, question_id, *rest)

    env.tools.register_ask = answer_first
    result = _result(_call(env, wport.spec.agent_token, "ask_orchestrator", {"question": "q", "timeout_sec": 10}))
    assert result["status"] == "answered" and result["answer"] == "early"
    assert result["reply_id"] == landed["reply_id"]
    assert _mail(env, run, landed["reply_id"])["read_at"] is not None
    # The delivery the answer asked for finds nothing left once the worker's turn ends.
    wport.busy = False
    wport.turn_ended()
    assert not any(landed["reply_id"] in p for p in wport.submitted)
    assert env.tools._asks == {}


def test_shutdown_releases_a_waiting_ask_as_timeout(env):
    run, orch, oport, wid, wport = _setup(env)
    future = _ask(env, wport.spec.agent_token, timeout_sec=60)
    wait_until(lambda: env.tools._asks)
    env.tools.shutdown()
    result = future.result(5)
    assert result["status"] == "timeout"
    assert env.tools._asks == {}
    # The question stays unread: an answer later delivers it as a turn.
    assert _mail(env, run, result["question_id"])["read_at"] is None


def test_a_timed_out_waiter_unregisters_so_a_later_answer_delivers(env):
    run, orch, oport, wid, wport = _setup(env)
    token = wport.spec.agent_token
    result = _result(_call(env, token, "ask_orchestrator", {"question": "q"}))
    assert result["status"] == "timeout" and env.tools._asks == {}
    assert env.tools.hand_answer(run.run_id, result["question_id"], object()) is False


def test_the_ask_timeout_is_clamped_and_defaults_from_config(env):
    tools = env.tools
    assert tools.ask_timeout() == ASK_SEC
    assert tools.ask_timeout(1000) == env.sched.config.ask_timeout_max_sec
    # The default floor, 5 s, read from the service's config.
    assert app_config.ORCHESTRATION_CONFIG.ask_timeout_min_sec == 5.0
    tools = ToolService(env.sched, config=dataclasses.replace(env.sched.config, ask_timeout_min_sec=5.0))
    assert tools.ask_timeout() == 5.0
    assert tools.ask_timeout(7) == 7.0
    tools.shutdown()
    spec = tool_specs.get_spec("ask_orchestrator")
    assert env.sched.config.ask_timeout_max_sec + 5 <= spec.timeout_sec


# ---------------------------------------------------------------------------
# answer's validation (decision 10)
# ---------------------------------------------------------------------------


def test_answer_validates_the_question(env):
    run, orch, oport, wid, wport = _setup(env)
    note = _result(_call(env, wport.spec.agent_token, "mail_orchestrator", {"text": "fyi"}))["mailed"]
    to_worker = _result(_call(env, orch, "mail", {"to": wid, "text": "hello"}))["mailed"]
    from_system = ledger.file_mail(run.run_id, "system", "orchestrator", "question", "?", runs_root=env.root).id

    def answer(qid):
        return _result(_call(env, orch, "answer", {"question_id": qid, "text": "a"}))

    assert answer("MAIL-9999")["refused"] == "MAIL-9999 isn't in your mailbox"
    assert answer(to_worker)["refused"] == f"{to_worker} isn't in your mailbox"
    assert answer(note)["refused"] == f"{note} is a note, not a question"
    assert answer(from_system)["refused"] == f"{from_system} isn't from a worker of this run"

    asked = _result(_call(env, wport.spec.agent_token, "ask_orchestrator", {"question": "q"}))
    assert "answered" in answer(asked["question_id"])
    assert answer(asked["question_id"])["refused"] == f"{asked['question_id']} was already answered or marked read"

    again = _result(_call(env, wport.spec.agent_token, "ask_orchestrator", {"question": "q2"}))
    env.sched.stop_worker(run.run_id, wid, reason="done")
    assert "stopped" in answer(again["question_id"])["refused"]
    replies = [m for m in _box(env, run, wid) if m.kind == "reply"]
    assert len(replies) == 1
    # Worker tokens can't answer.
    other_wid, other_port = _spawn_started(env, run, "b")
    assert _call(env, other_port.spec.agent_token, "answer", {"question_id": "MAIL-0001", "text": "a"}).status_code == 403


# ---------------------------------------------------------------------------
# Request ids (decision 7) and unread (decision 8)
# ---------------------------------------------------------------------------


def test_a_mail_tool_replayed_by_request_id_files_once(env):
    run, orch, oport, wid, wport = _setup(env)
    first = _result(_call(env, orch, "tell", {"to": wid, "text": "once"}, request_id="t1"))
    again = _result(_call(env, orch, "tell", {"to": wid, "text": "once"}, request_id="t1"))
    assert again["replayed"] is True
    assert {k: again[k] for k in ("mailed", "to")} == {k: first[k] for k in ("mailed", "to")}
    assert set(first) - {"unread", "previews"} == set(again) - {"unread", "previews", "replayed"}
    assert len(_box(env, run, wid)) == 1

    token = wport.spec.agent_token
    for tool, args in (("mail_orchestrator", {"text": "m"}), ("report_done", {"summary": "s"})):
        one = _result(_call(env, token, tool, args, request_id=f"{tool}-1"))
        two = _result(_call(env, token, tool, args, request_id=f"{tool}-1"))
        assert two["mailed"] == one["mailed"] and two["replayed"] is True
    assert len(_box(env, run, "orchestrator")) == 2


def test_answer_replayed_files_one_reply_and_finishes_idempotently(env):
    run, orch, oport, wid, wport = _setup(env)
    asked = _result(_call(env, wport.spec.agent_token, "ask_orchestrator", {"question": "q"}))
    qid = asked["question_id"]
    first = _result(_call(env, orch, "answer", {"question_id": qid, "text": "a"}, request_id="ans"))
    # A crash between filing the reply and marking the question read, simulated by un-reading it:
    with ledger._write_txn(env.root) as conn:  # noqa: SLF001 -- test-only
        conn.execute("UPDATE mail SET read_at = NULL WHERE run_id = ? AND id = ?", (run.run_id, qid))
    again = _result(_call(env, orch, "answer", {"question_id": qid, "text": "a"}, request_id="ans"))
    assert again["replayed"] is True and again["reply_id"] == first["reply_id"]
    assert _mail(env, run, qid)["read_at"] is not None  # finished by the replay
    third = _result(_call(env, orch, "answer", {"question_id": qid, "text": "a"}, request_id="ans"))
    assert third["replayed"] is True
    assert len([m for m in _box(env, run, wid) if m.kind == "reply"]) == 1


def test_an_ask_replayed_reports_the_answer_without_asking_again(env):
    run, orch, oport, wid, wport = _setup(env)
    token = wport.spec.agent_token
    first = _result(_call(env, token, "ask_orchestrator", {"question": "q"}, request_id="ask-1"))
    assert first["status"] == "timeout"
    replay = _result(_call(env, token, "ask_orchestrator", {"question": "q"}, request_id="ask-1"))
    assert replay["status"] == "timeout" and replay["replayed"] is True
    assert replay["question_id"] == first["question_id"]
    answered = _result(_call(env, orch, "answer", {"question_id": first["question_id"], "text": "late"}))
    replay = _result(_call(env, token, "ask_orchestrator", {"question": "q"}, request_id="ask-1"))
    assert replay["status"] == "answered" and replay["answer"] == "late" and replay["replayed"] is True
    assert _mail(env, run, answered["reply_id"])["read_at"] is not None
    assert len([m for m in _box(env, run, "orchestrator") if m.kind == "question"]) == 1


def test_unread_is_on_every_messaging_result(env):
    run, orch, oport, wid, wport = _setup(env)
    token = wport.spec.agent_token
    _system_mail(env, run, wid, "for the worker")
    _system_mail(env, run, "orchestrator", "for the orchestrator")
    calls = [
        (orch, "tell", {"to": wid, "text": "t"}),
        (orch, "mail", {"to": wid, "text": "m"}),
        (orch, "tell", {"to": "nobody", "text": "t"}),  # a refusal carries it too
        (orch, "read_mail", {}),
        (orch, "mark_mail_read", {"ids": ["MAIL-9999"]}),
        (token, "tell_orchestrator", {"text": "t"}),
        (token, "mail_orchestrator", {"text": "m"}),
        (token, "read_mail", {}),
        (token, "report_progress", {"text": "p"}),
        (token, "report_done", {"summary": "s"}),
        (token, "ask_orchestrator", {"question": "q"}),
        (token, "mark_mail_read", {"ids": ["MAIL-0001"]}),
    ]
    for who, tool, args in calls:
        result = _result(_call(env, who, tool, args))
        assert isinstance(result["unread"], int) and isinstance(result["previews"], list), tool
    question = next(m for m in _box(env, run, "orchestrator") if m.kind == "question")
    result = _result(_call(env, orch, "answer", {"question_id": question.id, "text": "a"}))
    assert isinstance(result["unread"], int)
    worker_view = _result(_call(env, token, "read_mail"))
    assert worker_view["unread"] == len(ledger.list_unread(run.run_id, wid, runs_root=env.root))
    assert worker_view["previews"][0]["id"] == env.sched.unread_summary(run.run_id, wid)["previews"][0]["id"]


def test_no_messaging_tool_is_left_as_a_placeholder(env):
    run, orch, oport, wid, wport = _setup(env)
    for name in ("tell", "mail", "answer", "read_mail", "mark_mail_read", "tell_orchestrator",
                 "ask_orchestrator", "mail_orchestrator", "report_progress", "report_done"):
        assert env.tools._handlers[name].__name__ != "_not_implemented", name


# ---------------------------------------------------------------------------
# Fix step F (the O5a review): an ask whose session ended (B2), answer in one transaction (S4),
# a dismissed question (N1)
# ---------------------------------------------------------------------------


def _question(env, run):
    return wait_until(lambda: next((m for m in _box(env, run, "orchestrator") if m.kind == "question"), None))


def test_an_ask_whose_session_is_relaunched_ends_at_once_and_the_answer_goes_to_the_live_session(env):
    run, orch, oport, wid, wport = _setup(env)
    future = _ask(env, wport.spec.agent_token, timeout_sec=60)
    question = _question(env, run)
    assert wait_until(lambda: (run.run_id, question.id) in env.tools._asks)

    redirected = _result(_call(env, orch, "redirect", {"worker_id": wid, "text": "do Y instead", "urgent": True}))
    assert redirected["redirected"] == "restarted"
    result = future.result(5)  # released by the revoke, not by its 60 s timeout
    assert result["status"] == "session_ended" and result["question_id"] == question.id
    assert "current session" in result["note"]
    assert env.tools._asks == {}

    assert env.sched.drain(5)
    new_port = env.ports.ports_for(wid)[-1]
    assert new_port is not wport
    new_port.started()
    answered = _result(_call(env, orch, "answer", {"question_id": question.id, "text": "use b.py"}))
    reply = _mail(env, run, answered["reply_id"])
    assert reply["read_at"] is None and reply["delivered_at"] is not None  # the dead ask marked nothing
    assert any(answered["reply_id"] in p for p in new_port.submitted)
    assert not any(answered["reply_id"] in p for p in wport.submitted)


def test_hand_answer_skips_a_waiter_whose_token_no_longer_resolves(env):
    run, orch, oport, wid, wport = _setup(env)
    token = wport.spec.agent_token
    waiter = env.tools.register_ask(run.run_id, "MAIL-0042", token)
    try:
        env.sched.tokens.revoke(run.run_id, wid)
        assert env.tools.hand_answer(run.run_id, "MAIL-0042", object()) is False
        assert waiter["reply"] is None
        assert env.tools.await_answer(run.run_id, "MAIL-0042", waiter, 30) is None
        assert waiter["ended"] is True  # at once, not after 30 s
    finally:
        env.tools.unregister_ask(run.run_id, "MAIL-0042", waiter)


def test_two_concurrent_answers_file_exactly_one_reply(env, monkeypatch):
    run, orch, oport, wid, wport = _setup(env)
    question = ledger.file_mail(run.run_id, wid, "orchestrator", "question", "a or b?", runs_root=env.root)
    barrier = threading.Barrier(2, timeout=5)
    real = ledger.file_answer

    def together(*args, **kwargs):
        barrier.wait()  # both answers are past every check outside the ledger
        return real(*args, **kwargs)

    monkeypatch.setattr(ledger, "file_answer", together)
    futures = [
        env.tools.start_call(orch, "answer", {"question_id": question.id, "text": f"answer {i}"}, f"ans-{i}")[0]
        for i in range(2)
    ]
    results = [f.result(10) for f in futures]
    answered = [r for r in results if "answered" in r]
    refused = [r for r in results if "refused" in r]
    assert len(answered) == 1 and len(refused) == 1
    assert refused[0]["refused"] == f"{question.id} was already answered or marked read"
    replies = [m for m in _box(env, run, wid) if m.kind == "reply"]
    assert [m.id for m in replies] == [answered[0]["reply_id"]]
    # Only the winner's request id is recorded; the loser's retry is decided again (refused).
    loser = f"ans-{results.index(refused[0])}"
    assert ledger.lookup_request(run.run_id, f"orchestrator:{loser}", runs_root=env.root) is None


def test_file_answer_writes_the_reply_the_read_mark_and_the_request_row_together(env, monkeypatch):
    run, orch, oport, wid, wport = _setup(env)
    root = env.root
    question = ledger.file_mail(run.run_id, wid, "orchestrator", "question", "?", runs_root=root)
    reply = ledger.file_answer(run.run_id, question.id, "yes", request_id="orchestrator:x", runs_root=root)
    assert reply.to == wid and reply.in_reply_to == question.id and reply.kind == "reply"
    assert _mail(env, run, question.id)["read_at"] is not None
    assert ledger.lookup_request(run.run_id, "orchestrator:x", runs_root=root)["result"] == {"mail_id": reply.id}
    with pytest.raises(ledger.RequestSeen):
        ledger.file_answer(run.run_id, question.id, "yes", request_id="orchestrator:x", runs_root=root)
    with pytest.raises(ledger.Refused, match="already answered"):
        ledger.file_answer(run.run_id, question.id, "again", runs_root=root)
    # A cap refusing the reply writes nothing: the question stays unread, no request row.
    second = ledger.file_mail(run.run_id, wid, "orchestrator", "question", "??", runs_root=root)
    monkeypatch.setattr(
        app_config.ORCHESTRATION_CONFIG, "mail_unread_cap", len(ledger.list_unread(run.run_id, wid, runs_root=root)),
    )
    refused = ledger.file_answer(run.run_id, second.id, "no", request_id="orchestrator:y", runs_root=root)
    assert isinstance(refused, ledger.MailRefusal)
    assert _mail(env, run, second.id)["read_at"] is None
    assert ledger.lookup_request(run.run_id, "orchestrator:y", runs_root=root) is None
    assert len([m for m in _box(env, run, wid) if m.kind == "reply"]) == 1


def test_a_dismissed_question_releases_the_ask_at_once_without_promising_mail(env):
    run, orch, oport, wid, wport = _setup(env)
    future = _ask(env, wport.spec.agent_token, timeout_sec=60)
    question = _question(env, run)
    assert wait_until(lambda: (run.run_id, question.id) in env.tools._asks)
    marked = _result(_call(env, orch, "mark_mail_read", {"ids": [question.id]}))
    assert marked["marked"] == [question.id]
    result = future.result(5)
    assert result["status"] == "dismissed" and result["question_id"] == question.id
    assert "without an answer" in result["note"] and "will arrive" not in result["note"]
    assert env.tools._asks == {}
    # The question is settled: a new ask is allowed, and `answer` refuses the dismissed one.
    assert "refused" in _result(_call(env, orch, "answer", {"question_id": question.id, "text": "late"}))


def test_a_dismissal_between_filing_and_waiting_and_a_replayed_dismissed_ask(env):
    run, orch, oport, wid, wport = _setup(env)
    token = wport.spec.agent_token
    register = env.tools.register_ask

    def dismiss_first(run_id, question_id, *rest):
        _result(_call(env, orch, "mark_mail_read", {"ids": [question_id]}))  # no waiter yet
        return register(run_id, question_id, *rest)

    env.tools.register_ask = dismiss_first
    result = _result(_call(env, token, "ask_orchestrator", {"question": "q", "timeout_sec": 60}, request_id="d1"))
    env.tools.register_ask = register
    assert result["status"] == "dismissed"
    replay = _result(_call(env, token, "ask_orchestrator", {"question": "q"}, request_id="d1"))
    assert replay["status"] == "dismissed" and replay["replayed"] is True
