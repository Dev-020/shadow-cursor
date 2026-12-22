"""
Mailbox, notifications and the mirror (src/orchestration/ledger.py, #038 O1 step 4, plan §4
Component A). Files only, no Qt, no CLI needed.
Run: python -m pytest tests/test_orchestration_mailbox.py
"""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger

pytestmark = pytest.mark.medium


@pytest.fixture
def run(tmp_path):
    return ledger.open_run("relay some mail", runs_root=tmp_path)


def _wid(run_id: str, n: int = 1) -> str:
    """A worker id shaped 'w-<run>-<n>' -- the only worker shape file_mail() accepts (the mail
    recipient-validation nit, #038 O1 F2). Scoped to the test's own run_id so it's always a real,
    well-formed agent id rather than the free-form "worker-N" placeholder these tests used before
    that validation existed."""
    return f"w-{run_id}-{n}"


# ---------------------------------------------------------------------------
# file_mail: basic filing, list_unread, delivered vs read, the read/ move
# ---------------------------------------------------------------------------


def test_file_mail_lands_in_the_recipients_unread_mailbox(run, tmp_path):
    record = ledger.file_mail(
        run.run_id, "orchestrator", _wid(run.run_id), "note", "start with the render module",
        runs_root=tmp_path,
    )

    assert record.id == "MAIL-0001"
    assert record.from_ == "orchestrator"
    assert record.to == _wid(run.run_id)
    assert record.hops == 0
    assert record.delivered_at is None
    assert record.read_at is None

    unread = ledger.list_unread(run.run_id, _wid(run.run_id), runs_root=tmp_path)
    assert [m.id for m in unread] == ["MAIL-0001"]


def test_file_mail_rejects_an_unknown_kind(run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.file_mail(
            run.run_id, "orchestrator", _wid(run.run_id), "not-a-real-kind", "body", runs_root=tmp_path
        )


def test_delivered_at_and_read_at_are_set_independently(run, tmp_path):
    mail = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "hello", runs_root=tmp_path)
    assert mail.delivered_at is None and mail.read_at is None

    delivered = ledger.mark_delivered(run.run_id, _wid(run.run_id), mail.id, runs_root=tmp_path)
    assert delivered.delivered_at is not None
    assert delivered.read_at is None
    # Still unread -- delivery alone doesn't move it to read/.
    assert [m.id for m in ledger.list_unread(run.run_id, _wid(run.run_id), runs_root=tmp_path)] == [mail.id]

    read = ledger.mark_read(run.run_id, _wid(run.run_id), mail.id, runs_root=tmp_path)
    assert read.read_at is not None
    assert read.delivered_at == delivered.delivered_at  # unchanged, not clobbered by mark_read


def test_mark_read_sets_delivered_at_too_when_it_was_never_delivered(run, tmp_path):
    """Reading implies delivery: a mail that skipped mark_delivered (a caller shortcut, or a
    resume that found it already consumed) must not surface with read_at set but
    delivered_at still None."""
    mail = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "hello", runs_root=tmp_path)

    read = ledger.mark_read(run.run_id, _wid(run.run_id), mail.id, runs_root=tmp_path)

    assert read.delivered_at is not None
    assert read.read_at is not None


def test_mark_read_leaves_the_row_in_place_and_never_deletes_it(run, tmp_path):
    """AGENTS.md invariant, unchanged by the storage swap: nothing is ever deleted. mark_read()
    sets `read_at` on the same row rather than moving it anywhere -- the row is still readable by
    id afterwards, just no longer in list_unread()'s results."""
    mail = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "hello", runs_root=tmp_path)
    assert [m.id for m in ledger.list_unread(run.run_id, _wid(run.run_id), runs_root=tmp_path)] == [mail.id]

    read = ledger.mark_read(run.run_id, _wid(run.run_id), mail.id, runs_root=tmp_path)

    assert read.id == mail.id  # the same row, not a new one
    assert ledger.list_unread(run.run_id, _wid(run.run_id), runs_root=tmp_path) == []
    # A second mark_read() on the same (now-read) id is refused, mirroring the old "unknown or
    # already-read" contract -- still detectable as a caller bug.
    with pytest.raises(ledger.LedgerError):
        ledger.mark_read(run.run_id, _wid(run.run_id), mail.id, runs_root=tmp_path)


def test_mark_delivered_is_idempotent_and_never_pushes_delivered_at_later(run, tmp_path):
    mail = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "hello", runs_root=tmp_path)
    first = ledger.mark_delivered(run.run_id, _wid(run.run_id), mail.id, runs_root=tmp_path)
    second = ledger.mark_delivered(run.run_id, _wid(run.run_id), mail.id, runs_root=tmp_path)
    assert first.delivered_at == second.delivered_at


def test_mark_read_on_an_unknown_mail_id_raises(run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.mark_read(run.run_id, _wid(run.run_id), "MAIL-9999", runs_root=tmp_path)


# ---------------------------------------------------------------------------
# Hops: computed from the caller-supplied trigger, never in_reply_to; tell and mail count alike
# ---------------------------------------------------------------------------


def test_a_fresh_message_with_no_trigger_is_hop_zero(run, tmp_path):
    mail = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "hi", runs_root=tmp_path)
    assert mail.hops == 0


def test_hops_come_from_the_trigger_delivery_not_from_in_reply_to(run, tmp_path):
    """The plan is explicit that hops must be computed from the caller-supplied
    trigger_delivery_id, never from the agent-suppliable in_reply_to -- set in_reply_to to a
    high-hop-looking id that isn't even a real mail, and prove it's ignored."""
    root = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "start", runs_root=tmp_path)

    reply = ledger.file_mail(
        run.run_id, _wid(run.run_id), "orchestrator", "reply", "on it",
        trigger_delivery_id=root.id, in_reply_to="MAIL-9999",  # bogus, must be ignored for hops
        runs_root=tmp_path,
    )

    assert reply.hops == root.hops + 1 == 1
    assert reply.in_reply_to == "MAIL-9999"  # kept as free-form bookkeeping, just not used for hops


def test_hops_accumulate_across_a_relay_chain(run, tmp_path):
    m0 = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "go", runs_root=tmp_path)
    m1 = ledger.file_mail(
        run.run_id, _wid(run.run_id), "orchestrator", "report", "done step 1",
        trigger_delivery_id=m0.id, runs_root=tmp_path,
    )
    m2 = ledger.file_mail(
        run.run_id, "orchestrator", _wid(run.run_id, 2), "note", "relayed",
        trigger_delivery_id=m1.id, runs_root=tmp_path,
    )
    assert (m0.hops, m1.hops, m2.hops) == (0, 1, 2)


def test_an_unknown_trigger_delivery_id_raises_not_a_silent_hop_zero(run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.file_mail(
            run.run_id, _wid(run.run_id), "orchestrator", "reply", "on it",
            trigger_delivery_id="MAIL-9999", runs_root=tmp_path,
        )


# ---------------------------------------------------------------------------
# Caps: hop, unread, rate -- every one refuses (returns a MailRefusal, logs an event, never raises)
# ---------------------------------------------------------------------------


def _chain_to_hops(run_id, tmp_path, n):
    """Files a relay chain from orchestrator -> worker-1 -> orchestrator -> ... n hops deep and
    returns the last delivery (whose .hops == n)."""
    current = ledger.file_mail(run_id, "orchestrator", _wid(run_id), "note", "hop 0", runs_root=tmp_path)
    sender, recipient = _wid(run_id), "orchestrator"
    for i in range(1, n + 1):
        current = ledger.file_mail(
            run_id, sender, recipient, "note", f"hop {i}",
            trigger_delivery_id=current.id, runs_root=tmp_path,
        )
        sender, recipient = recipient, sender
    return current


def test_hop_cap_refuses_without_raising_and_logs_an_event(run, tmp_path):
    at_cap = _chain_to_hops(run.run_id, tmp_path, ORCHESTRATION_CONFIG.mail_hop_cap)
    assert at_cap.hops == ORCHESTRATION_CONFIG.mail_hop_cap  # the cap itself is still legal

    events_before = len(ledger.list_events(run.run_id, runs_root=tmp_path))
    result = ledger.file_mail(
        run.run_id, at_cap.to, at_cap.from_,
        "note", "one too many", trigger_delivery_id=at_cap.id, runs_root=tmp_path,
    )

    assert isinstance(result, ledger.MailRefusal)
    assert "hop cap" in result.reason
    events_after = ledger.list_events(run.run_id, runs_root=tmp_path)
    assert len(events_after) == events_before + 1
    assert "hop cap" in events_after[-1].text


def test_unread_cap_refuses_a_recipient_past_the_configured_limit(run, tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", 2)

    ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "one", runs_root=tmp_path)
    ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "two", runs_root=tmp_path)
    result = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "three", runs_root=tmp_path)

    assert isinstance(result, ledger.MailRefusal)
    assert "unread cap" in result.reason
    assert len(ledger.list_unread(run.run_id, _wid(run.run_id), runs_root=tmp_path)) == 2


def test_unread_cap_is_per_recipient_not_shared_across_the_run(run, tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", 1)
    ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "one", runs_root=tmp_path)

    result = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id, 2), "note", "one", runs_root=tmp_path)

    assert not isinstance(result, ledger.MailRefusal)


def test_rate_cap_refuses_past_the_configured_messages_per_window(run, tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_cap", 2)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_window_sec", 3600.0)

    ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "one", runs_root=tmp_path)
    ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "two", runs_root=tmp_path)
    result = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "three", runs_root=tmp_path)

    assert isinstance(result, ledger.MailRefusal)
    assert "rate cap" in result.reason


def test_rate_cap_is_per_sender_recipient_pair(run, tmp_path, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_cap", 1)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_window_sec", 3600.0)
    ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id), "note", "one", runs_root=tmp_path)

    # A different sender to the same recipient is a different pair -- not capped by the first.
    result = ledger.file_mail(run.run_id, _wid(run.run_id, 2), _wid(run.run_id), "note", "one", runs_root=tmp_path)

    assert not isinstance(result, ledger.MailRefusal)


# ---------------------------------------------------------------------------
# The mirror: mail, notifications and transitions all reach the events/messages tables carrying
# their channel
# ---------------------------------------------------------------------------


def test_file_mail_mirrors_to_events_and_transcript_with_its_channel(run, tmp_path):
    mail = ledger.file_mail(
        run.run_id, "orchestrator", _wid(run.run_id), "note", "start with the render module",
        runs_root=tmp_path,
    )

    events = ledger.list_events(run.run_id, runs_root=tmp_path)
    assert any(f"mail orchestrator -> {_wid(run.run_id)}" in e.text for e in events)

    messages = ledger.list_messages(run.run_id, runs_root=tmp_path)
    mirrored = [m for m in messages if m.text == "start with the render module"]
    assert len(mirrored) == 1
    assert mirrored[0].sender == "orchestrator"
    assert mirrored[0].channel == mail.channel == "mail"


def test_notify_mirrors_to_events_and_transcript_on_the_run_channel(run, tmp_path):
    notification = ledger.notify(run.run_id, "run finished", urgency="attention", runs_root=tmp_path)

    assert notification.channel == "run"  # Q6: notifications go to the Chat panel by default
    events = ledger.list_events(run.run_id, runs_root=tmp_path)
    assert any("notify (attention): run finished" in e.text for e in events)
    messages = ledger.list_messages(run.run_id, runs_root=tmp_path)
    mirrored = [m for m in messages if m.text == "run finished"]
    assert len(mirrored) == 1
    assert mirrored[0].channel == "run"


def test_list_notifications_returns_every_filed_notification_never_deleted(run, tmp_path):
    ledger.notify(run.run_id, "first", runs_root=tmp_path)
    ledger.notify(run.run_id, "second", urgency="urgent", runs_root=tmp_path)

    notifications = ledger.list_notifications(run.run_id, runs_root=tmp_path)

    assert [n.text for n in notifications] == ["first", "second"]
    assert notifications[1].urgency == "urgent"


def test_a_transition_mirrors_to_the_transcript_on_the_status_channel(run, tmp_path):
    task = ledger.open_task(run.run_id, "step one", runs_root=tmp_path)

    ledger.claim_task(run.run_id, task.id, _wid(run.run_id), runs_root=tmp_path)

    messages = ledger.list_messages(run.run_id, runs_root=tmp_path)
    mirrored = [m for m in messages if m.channel == "status"]
    assert len(mirrored) == 1
    assert "pending -> in_progress" in mirrored[0].text
    assert task.id in mirrored[0].text


def test_append_message_still_defaults_to_the_run_channel(run, tmp_path):
    """#052 item 2: ChatMessageRecord.channel is set on every write, default "run" -- an ordinary
    chat message (no explicit channel=) must keep landing on the main channel."""
    message = ledger.append_message(run.run_id, "operator", "go ahead", role="user", runs_root=tmp_path)
    assert message.channel == "run"


# ---------------------------------------------------------------------------
# Concurrency: several file_mail calls under a thread pool neither lose nor duplicate mail
# ---------------------------------------------------------------------------


def test_concurrent_file_mail_calls_neither_lose_nor_duplicate_mail(run, tmp_path):
    n = 20
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda i: ledger.file_mail(
                    run.run_id, "orchestrator", _wid(run.run_id), "note", f"message {i}", runs_root=tmp_path
                ),
                range(n),
            )
        )

    assert all(not isinstance(r, ledger.MailRefusal) for r in results)
    ids = [r.id for r in results]
    assert len(ids) == len(set(ids)), "every concurrent file_mail() call must get a distinct id"

    unread = ledger.list_unread(run.run_id, _wid(run.run_id), runs_root=tmp_path)
    assert len(unread) == n, "no mail lost or duplicated on disk"
    assert {m.id for m in unread} == set(ids)
    bodies = {m.body for m in unread}
    assert bodies == {f"message {i}" for i in range(n)}


# ---------------------------------------------------------------------------
# EVENT_CATEGORIES: #052 item 3
# ---------------------------------------------------------------------------


def test_thinking_is_a_valid_event_category(run, tmp_path):
    event = ledger.append_event(run.run_id, "thinking", "considering two approaches", runs_root=tmp_path)
    assert event.category == "thinking"


# ---------------------------------------------------------------------------
# Nit: mail sender/recipient ids must match the agent-id format (#038 O1 F2) -- 'orchestrator',
# 'user', or 'w-<run>-<n>' -- so a mailbox path built from caller-supplied text can never contain
# a path separator.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("valid_id", ["orchestrator", "user"])
def test_file_mail_accepts_the_named_agent_ids(run, tmp_path, valid_id):
    other = "user" if valid_id == "orchestrator" else "orchestrator"
    result = ledger.file_mail(run.run_id, valid_id, other, "note", "hi", runs_root=tmp_path)
    assert not isinstance(result, ledger.MailRefusal)


def test_file_mail_accepts_a_well_formed_worker_id(run, tmp_path):
    result = ledger.file_mail(run.run_id, "orchestrator", _wid(run.run_id, 7), "note", "hi", runs_root=tmp_path)
    assert not isinstance(result, ledger.MailRefusal)


@pytest.mark.parametrize(
    "bad_id",
    [
        "worker-1",  # not the w-<run>-<n> shape (no run segment)
        "w-onlyaname",  # no trailing -<n> at all
        "../../etc/passwd",  # path traversal
        "w-run-0001/../etc-1",  # embedded forward slash, otherwise w-<run>-<n>-shaped
        "w-run-0001\\x-1",  # embedded backslash
        "",  # empty
        "orchestrator ",  # trailing whitespace -- not an exact match
    ],
)
def test_file_mail_refuses_a_malformed_recipient_id(run, tmp_path, bad_id):
    with pytest.raises(ledger.LedgerError):
        ledger.file_mail(run.run_id, "orchestrator", bad_id, "note", "hi", runs_root=tmp_path)


def test_file_mail_refuses_a_malformed_sender_id(run, tmp_path):
    with pytest.raises(ledger.LedgerError):
        ledger.file_mail(run.run_id, "../escape", _wid(run.run_id), "note", "hi", runs_root=tmp_path)


# ---------------------------------------------------------------------------
# #038 O1 S1 (the SQLite storage swap): file_mail()'s hot-path checks (the unread cap, the rate
# cap, the next mail id) are now indexed SQL queries (`idx_mail_unread`, `idx_mail_rate`) against
# the `mail` table, not an in-memory cache seeded from a directory scan (the JSON version's
# `_MAIL_ID_CACHE`/`_MAIL_RATE_CACHE`, SF5's fix for the JSON layer's own O(mailbox size) cost).
# There is no cache to warm or invalidate any more -- every call pays the same, small, indexed
# cost. These tests seed rows straight into the `mail` table (bypassing file_mail(), the same
# reason the old version bypassed the filesystem write) and assert that cost stays flat.
# ---------------------------------------------------------------------------


def _seed_mail_rows(conn, run_id, recipient, n, *, read=False, filed_long_ago=True):
    """Inserts n mail rows straight into the database, bypassing file_mail(), so the mailbox can
    be pre-populated before timing a single call. `filed_long_ago` (default) backdates every
    seeded message well outside any realistic rate window (2 hours+), so seeding a large mailbox
    for the unread-cap test doesn't also trip the *rate* cap -- pass False for a test that
    specifically wants the seeded mail to count as recent."""
    now = datetime.now(timezone.utc)
    base_offset = timedelta(hours=2) if filed_long_ago else timedelta(0)
    rows = []
    for i in range(1, n + 1):
        filed_at = (now - base_offset - timedelta(seconds=i)).isoformat()
        rows.append((
            run_id, f"MAIL-{i:04d}", "orchestrator", recipient, "note", filed_at, f"seed {i}",
            None, 0, now.isoformat() if read else None, now.isoformat() if read else None, "run",
        ))
    conn.executemany(
        "INSERT INTO mail (run_id, id, from_, to_, kind, filed_at, body, in_reply_to, hops, "
        "delivered_at, read_at, channel) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )


def test_file_mail_stays_fast_with_a_large_mailbox_already_on_disk(run, tmp_path, monkeypatch):
    """The JSON version's SF5 fix (review of a881e91..c6b48d2): `_next_mail_id()`/
    `_recent_mail_count()` used to rescan the whole mailbox on every `file_mail()` call, growing
    with mailbox size. With the mail table's indexes, every call is O(index lookup) regardless of
    history, so a call against a 300+-message mailbox (seeded straight into the table, in the read
    state, so the unread cap -- 50 by default, raised here so it can't dominate the timing either)
    stays well under a generous ceiling.

    #038 O1 S2 nit: 300ms was loose enough to hide a real regression back toward O(mailbox size).
    #038 O1 S3 nit: a single warm call is one sample, not a measurement -- one slow tick from the
    OS scheduler could flake it either way. Takes the median of N calls instead (the same shape as
    the S1 hot-path test next to this one), each against a slightly larger table than the last, so
    a real O(mailbox size) regression still shows up as a rising trend, not just a single number.
    Measured on this machine: median ~0.17ms, max ~0.21ms over 10 such calls (see
    HANDOFF_038_O1_sqlite.md's S2 report). 50ms is ~240x that measured max -- generous enough not
    to flake under full-suite load or a slow disk, while still catching a real regression long
    before it reaches "low single-digit milliseconds", let alone 300ms."""
    import statistics

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_unread_cap", 100_000)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_cap", 100_000)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_window_sec", 3600.0)

    recipient = _wid(run.run_id)
    conn = ledger._conn(tmp_path)
    _seed_mail_rows(conn, run.run_id, recipient, 300, read=True)

    # One cold call to warm up the connection/page cache, matching the JSON-era test this replaces
    # -- excluded from the measured samples below.
    cold = ledger.file_mail(run.run_id, "orchestrator", recipient, "note", "cold", runs_root=tmp_path)
    assert not isinstance(cold, ledger.MailRefusal)

    samples = []
    for i in range(15):
        start = time.perf_counter()
        result = ledger.file_mail(run.run_id, "orchestrator", recipient, "note", f"warm {i}", runs_root=tmp_path)
        samples.append(time.perf_counter() - start)
        assert not isinstance(result, ledger.MailRefusal)

    median = statistics.median(samples)
    print(f"\nfile_mail against a 300+-message mailbox (warm, median of {len(samples)}): {median * 1000:.3f}ms")

    assert median < 0.05, f"file_mail against a 300+-message mailbox had a median of {median * 1000:.1f}ms"


def test_file_mail_id_continues_from_seeded_rows(run, tmp_path):
    """Correctness companion to the timing test: the next mail id (COUNT(*)+1 against the mail
    table) must account for rows already present, then keep handing out distinct, strictly
    increasing ids."""
    recipient = _wid(run.run_id)
    conn = ledger._conn(tmp_path)
    _seed_mail_rows(conn, run.run_id, recipient, 5, read=True)

    first = ledger.file_mail(run.run_id, "orchestrator", recipient, "note", "one", runs_root=tmp_path)
    second = ledger.file_mail(run.run_id, "orchestrator", recipient, "note", "two", runs_root=tmp_path)

    assert first.id == "MAIL-0006"  # continues after the 5 seeded ids, not restarting at 1
    assert second.id == "MAIL-0007"


def test_rate_cap_counts_seeded_rows_plus_mail_filed_through_this_process(run, tmp_path, monkeypatch):
    """Correctness companion to the timing test: the rate cap's `COUNT(*)` query must count rows
    already in the table plus mail filed afterwards through file_mail() itself -- proving it is a
    live query, not a snapshot taken once."""
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_cap", 3)
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "mail_rate_window_sec", 3600.0)
    recipient = _wid(run.run_id)
    conn = ledger._conn(tmp_path)
    _seed_mail_rows(conn, run.run_id, recipient, 2, read=True, filed_long_ago=False)

    at_cap = ledger.file_mail(run.run_id, "orchestrator", recipient, "note", "three", runs_root=tmp_path)
    assert not isinstance(at_cap, ledger.MailRefusal)  # 2 seeded + this one == the cap, still legal

    over_cap = ledger.file_mail(run.run_id, "orchestrator", recipient, "note", "four", runs_root=tmp_path)
    assert isinstance(over_cap, ledger.MailRefusal)
    assert "rate cap" in over_cap.reason
