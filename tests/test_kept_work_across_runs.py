"""
#038 O7 live check, issue 20: kept work of runs the dashboard no longer shows.

The Swarm tab's "Kept work" section lists `RunHost.kept_work_all` -- every claim in the target
repo whose worker is terminal or whose run has ended, and `claim/*` branches the ledger doesn't
know -- with Open folder and an inline-confirmed Discard that goes to the same
`RunHost.discard_kept_work` the cards use. A claim of the attached run that has a card shows on
the card only. The widget runs offscreen; the dashboard tests use test_dashboard_live_run's fake
host over a temp ledger (no git: RunHost.kept_work_all itself is tested with real git in
tests/test_orchestration_run_controls.py).
"""

import os
import sys
import threading

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.inspector_views import KeptWorkRow, SwarmView, kept_all_line
from test_dashboard_live_run import (FakeHost, add_worker, app, make_canvas, pump_until,  # noqa: F401
                                     repo_run, run_notices)
import pytest


def entry(run_id, n, *, commits=1, known=True, discardable=True, state="stopped", path=None, name=None):
    wid = f"w-{run_id}-{n}"
    return {
        "run_id": run_id, "worker_id": wid, "name": name or f"worker {n}", "state": state,
        "run_status": "cancelled", "branch": f"claim/{run_id}/{wid}", "path": path,
        "path_exists": bool(path), "commits": commits, "known": known, "discardable": discardable,
    }


# ---------------------------------------------------------------------------
# The row text
# ---------------------------------------------------------------------------


def test_the_row_names_the_run_the_worker_the_branch_and_the_commits():
    assert kept_all_line(entry("run-0020", 2)) == (
        "run-0020 · worker 2 · claim/run-0020/w-run-0020-2 · 1 commit not merged")
    assert kept_all_line(entry("run-0020", 2, commits=3)).endswith("3 commits not merged")
    assert kept_all_line(entry("run-0020", 2, commits=None)).endswith("commits not counted")
    assert kept_all_line(entry("run-0020", 2, discardable=False, state="working")).endswith("worker working")


def test_an_unknown_branch_says_so():
    unknown = {"run_id": "run-0099", "worker_id": "w-run-0099-1", "branch": "claim/run-0099/w-run-0099-1",
               "known": False, "discardable": False, "state": "unknown"}
    assert kept_all_line(unknown) == "run-0099 · unknown · claim/run-0099/w-run-0099-1 · not in the ledger"
    hand = {"run_id": None, "worker_id": None, "branch": "claim/hand-made", "known": False, "discardable": False}
    assert kept_all_line(hand) == "unknown · claim/hand-made · not in the ledger"


# ---------------------------------------------------------------------------
# The section in SwarmView (offscreen)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_the_section_is_hidden_while_empty_and_lists_every_claim(app):
    view = SwarmView()
    assert not view.kept_section.isVisibleTo(view)
    view.set_kept_work_all([entry("run-0020", 2), entry("run-0007", 1)])
    assert view.kept_section.isVisibleTo(view)
    assert [row.label.text() for row in view.kept_rows] == [
        kept_all_line(entry("run-0020", 2)), kept_all_line(entry("run-0007", 1))]
    assert view.kept_title.text() == "Kept work (2)"
    view.set_kept_work_all([])
    assert not view.kept_section.isVisibleTo(view) and view.kept_rows == []


@pytest.mark.medium
def test_a_claim_of_the_attached_run_with_a_card_shows_on_the_card_only(app):
    view = SwarmView()
    view.add_worker(worker_id="w-run-0021-1", name="worker 1", icon="*", status="stopped", command="")
    view.set_kept_work_all([entry("run-0021", 1), entry("run-0021", 3), entry("run-0020", 1)],
                           attached_run_id="run-0021")
    listed = [(row.entry["run_id"], row.entry["worker_id"]) for row in view.kept_rows]
    # w-run-0021-1 has a card; w-run-0021-3 has none (listed); run-0020's is another run's (listed)
    assert listed == [("run-0021", "w-run-0021-3"), ("run-0020", "w-run-0020-1")]
    view.on_worker_removed("w-run-0021-1")  # no card any more: the section lists it
    assert ("run-0021", "w-run-0021-1") in [(r.entry["run_id"], r.entry["worker_id"]) for r in view.kept_rows]


def listed(view):
    return [(row.entry["run_id"], row.entry["worker_id"]) for row in view.kept_rows]


@pytest.mark.medium
def test_a_run_switch_judges_the_cards_against_the_run_attached_not_the_last_fetch(app):
    """Review nit N4: the cards are rebuilt on attach at once, before the next kept_work_all
    returns; the section follows the attached run the dashboard names, so a claim of the new run
    that has a card is never listed twice (card and section)."""
    view = SwarmView()
    view.set_attached_run("run-0001")
    view.add_worker(worker_id="w-run-0001-1", name="w1", icon="*", status="stopped", command="")
    view.set_kept_work_all([entry("run-0001", 1), entry("run-0002", 1)])
    assert listed(view) == [("run-0002", "w-run-0002-1")]
    view.clear()  # the dashboard attaches run-0002 ...
    view.set_attached_run("run-0002")  # ... and names it
    view.add_worker(worker_id="w-run-0002-1", name="w1", icon="*", status="stopped", command="")
    assert listed(view) == [("run-0001", "w-run-0001-1")]
    # between clear() and set_attached_run the cards' own worker ids decide
    view.clear()
    view.add_worker(worker_id="w-run-0001-1", name="w1", icon="*", status="stopped", command="")
    assert listed(view) == [("run-0002", "w-run-0002-1")]


@pytest.mark.medium
def test_a_non_terminal_worker_of_an_ended_run_is_listed_in_the_section(app):
    """Review nit N5: a card shows only what RunHost.kept_work lists -- a terminal worker's
    claim -- so a non-terminal worker's claim in an ended attached run is a row here, with Open
    folder and no Discard, though its worker has a card."""
    view = SwarmView()
    view.set_attached_run("run-0003")
    view.add_worker(worker_id="w-run-0003-1", name="w1", icon="*", status="working", command="")
    working = entry("run-0003", 1, discardable=False, state="working", path=__file__)
    view.set_kept_work_all([working])
    view.set_kept_work([])
    assert view.cards["w-run-0003-1"].kept is None
    [row] = view.kept_rows
    assert row.entry == working
    assert row.discard_btn.isHidden() and row.open_folder_btn.isEnabled()


@pytest.mark.medium
def test_a_claim_the_card_shows_is_hidden_and_an_unknown_one_never_is(app):
    view = SwarmView()
    view.set_attached_run("run-0004")
    view.add_worker(worker_id="w-run-0004-1", name="w1", icon="*", status="stopped", command="")
    unknown = dict(entry("run-0004", 1, known=False, discardable=False, state="unknown"),
                   branch="claim/run-0004/w-run-0004-1")
    crafted = dict(entry("run-0005", 1), worker_id="w-run-0004-1", branch="claim/run-0005/w-run-0004-1")
    view.set_kept_work_all([unknown, crafted])
    assert listed(view) == [("run-0004", "w-run-0004-1"), ("run-0005", "w-run-0004-1")]
    # the card shows the claim (kept_work lists it): hidden from the section
    view.set_kept_work([{"worker_id": "w-run-0004-1", "branch": unknown["branch"], "path": None,
                         "path_exists": False, "commits": 1, "state": "stopped", "name": "w1"}])
    assert listed(view) == [("run-0005", "w-run-0004-1")]


@pytest.mark.medium
def test_cards_stay_above_the_section(app):
    view = SwarmView()
    view.set_kept_work_all([entry("run-0020", 2)])
    card = view.add_worker(worker_id="w-x", name="x", icon="*", status="working", command="")
    layout = view.cards_layout
    assert layout.indexOf(card) < layout.indexOf(view.kept_section)


@pytest.mark.medium
def test_discard_needs_a_second_click_and_emits_the_run_and_worker(app):
    view = SwarmView()
    view.set_kept_work_all([entry("run-0020", 2)])
    got = []
    view.kept_all_discard_requested.connect(lambda run_id, wid: got.append((run_id, wid)))
    [row] = view.kept_rows
    row.discard_btn.click()
    assert got == [] and row.confirming_discard and row.discard_btn.text() == "Discard?"
    row.cancel_discard_confirm()  # 3 s pass
    assert row.discard_btn.text() == "Discard"
    row.discard_btn.click()
    row.discard_btn.click()
    assert got == [("run-0020", "w-run-0020-2")]


@pytest.mark.medium
def test_an_unknown_claim_has_no_discard(app):
    row = KeptWorkRow({"run_id": "run-0099", "worker_id": "w-run-0099-1", "branch": "claim/run-0099/w-run-0099-1",
                       "known": False, "discardable": False, "path": None, "path_exists": False})
    got = []
    row.discard_requested.connect(lambda *a: got.append(a))
    assert row.discard_btn.isHidden()
    row._on_discard()
    row._on_discard()
    assert got == [] and not row.open_folder_btn.isEnabled()


@pytest.mark.medium
def test_open_folder_opens_an_existing_worktree(app, tmp_path, monkeypatch):
    folder = tmp_path / "w"
    folder.mkdir()
    row = KeptWorkRow(entry("run-0020", 2, path=str(folder)))
    opened = []
    monkeypatch.setattr(os, "startfile", opened.append, raising=False)
    assert row.open_folder_btn.isEnabled()
    row.open_folder_btn.click()
    assert opened == [str(folder)]


# ---------------------------------------------------------------------------
# The dashboard: fetched off the Qt thread; Discard through discard_kept_work
# ---------------------------------------------------------------------------


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_opening_the_dashboard_fetches_kept_work_of_every_run_off_the_qt_thread(app, make_canvas, tmp_path):
    old = entry("run-0007", 1)
    host = FakeHost(tmp_path, kept_all=[old])
    canvas = make_canvas(host=host)
    canvas.show_dashboard()  # no live run: the Idle launcher, and still the kept work
    view = canvas.inspector_widget.swarm_view
    assert pump_until(app, lambda: view.kept_section.isVisibleTo(view))
    assert [row.entry for row in view.kept_rows] == [old]
    _name, _args, thread = host.call("kept_work_all")
    assert thread is not threading.main_thread()


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_attaching_to_a_run_fetches_it_again(app, make_canvas, tmp_path):
    host = FakeHost(tmp_path)
    canvas = make_canvas(host=host)
    run = repo_run(tmp_path)
    canvas.show_dashboard()  # attaches the live run
    assert pump_until(app, lambda: host.names().count("kept_work_all") >= 2)  # the open, and the attach
    assert canvas.orchestration_state.run_id == run.run_id


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_the_dashboard_names_the_attached_run_on_attach_not_from_the_fetch(app, make_canvas, tmp_path):
    """Review nit N4: the swarm view's attached run is set when the dashboard attaches, and a
    kept_work_all result never changes it."""
    host = FakeHost(tmp_path, kept_all=[entry("run-0007", 1)])
    canvas = make_canvas(host=host)
    run = repo_run(tmp_path)
    canvas.show_dashboard()  # attaches the live run
    view = canvas.inspector_widget.swarm_view
    assert canvas.orchestration_state.run_id == run.run_id
    assert view._attached_run_id == run.run_id
    assert pump_until(app, lambda: len(view.kept_rows) == 1)
    assert pump_until(app, lambda: not canvas._kept_all_fetch_in_flight)
    view.set_attached_run("run-0042")  # as if another attach happened before the fetch returned
    fetches = host.names().count("kept_work_all")
    canvas._fetch_kept_work_all()
    assert pump_until(app, lambda: host.names().count("kept_work_all") > fetches
                      and not canvas._kept_all_fetch_in_flight)
    assert [row.entry for row in view.kept_rows] == [entry("run-0007", 1)]
    assert view._attached_run_id == "run-0042"


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_discard_in_the_section_calls_discard_kept_work_for_that_run_and_refreshes(app, make_canvas, tmp_path):
    live = repo_run(tmp_path)  # the attached run is another one
    old = entry("run-0007", 1)
    host = FakeHost(tmp_path, kept_all=[old],
                    discard_kept_work={"discarded": old["worker_id"], "branch": old["branch"]})
    canvas = make_canvas(host=host)
    canvas.show_dashboard()
    view = canvas.inspector_widget.swarm_view
    assert pump_until(app, lambda: len(view.kept_rows) == 1)
    assert canvas.orchestration_state.run_id == live.run_id

    [row] = view.kept_rows
    row.discard_btn.click()
    assert "discard_kept_work" not in host.names()
    host.kept_all = []  # what git says once it is discarded
    fetches = host.names().count("kept_work_all")
    row.discard_btn.click()
    assert pump_until(app, lambda: "discard_kept_work" in host.names())
    _name, args, thread = host.call("discard_kept_work")
    assert args == ("run-0007", old["worker_id"]) and thread is not threading.main_thread()
    assert pump_until(app, lambda: not view.kept_section.isVisibleTo(view))
    assert host.names().count("kept_work_all") > fetches
    assert pump_until(app, lambda: any("was discarded" in text for text in run_notices(canvas)))


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_a_refused_discard_says_why(app, make_canvas, tmp_path):
    old = entry("run-0007", 1)
    host = FakeHost(tmp_path, kept_all=[old], discard_kept_work={"refused": "its close is still running"})
    canvas = make_canvas(host=host)
    canvas.show_dashboard()
    view = canvas.inspector_widget.swarm_view
    assert pump_until(app, lambda: len(view.kept_rows) == 1)
    canvas._discard_kept_work_any("run-0007", old["worker_id"])
    assert pump_until(app, lambda: any("wasn't discarded: its close is still running" in text
                                       for text in run_notices(canvas)))


@pytest.mark.medium
@pytest.mark.usefixtures("orchestrator_on")
def test_a_stop_refreshes_the_kept_work_of_every_run(app, make_canvas, tmp_path):
    run = repo_run(tmp_path)
    wid = add_worker(tmp_path, run.run_id)
    host = FakeHost(tmp_path, stop_worker={"stopped": wid, "cancelled": []})
    canvas = make_canvas(host=host)
    canvas.show_dashboard()
    assert pump_until(app, lambda: host.names().count("kept_work_all") >= 2)
    before = host.names().count("kept_work_all")
    canvas._stop_worker(wid)
    assert pump_until(app, lambda: host.names().count("kept_work_all") > before)


@pytest.mark.medium
def test_demo_fetches_nothing(app, make_canvas, tmp_path):
    canvas = make_canvas(host=None, watcher=False, demo=True)
    canvas.show_dashboard()
    canvas._fetch_kept_work_all()
    canvas._discard_kept_work_any("run-0007", "w-run-0007-1")
    assert not canvas.inspector_widget.swarm_view.kept_rows
