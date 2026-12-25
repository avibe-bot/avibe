"""Mail waiting cycles across the actual supervisor, admission writer and durable Turn manager."""

import asyncio
from argparse import Namespace
import json
import sqlite3
from threading import Event
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from config.v2_config import V2Config
from core import mail, mail_failures, mail_lines
from core.agent_input import harness_label, mail_failure_notice_text, mail_notice_text
from core.handlers.mail import execute_mail
from core.inbox_events import bus
from core.mail import MailError, MailStore
from core.mail_notice import MailNoticeHandler, _owed, after_read, notify_arrival
from core.mail_peer import PeerMailStore
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest, SETTLED_BY_BACKEND_REFRESH, SETTLED_BY_STOPPED
from storage import message_deliveries as deliveries
from storage.models import agent_sessions, agents, message_deliveries, messages, runtime_records, session_turns, mail_names
from tests.test_mail import _at, _seed
from tests.test_mail_peer import BINDING, BOB, HOME, _friend
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, _rows, managers  # noqa: F401


@pytest.fixture
def mailbox(managers):
    manager, _, engine, _, _ = managers
    with engine.begin() as conn:
        _seed(conn)
        mail_lines.work.create(conn, checkfirst=True)
        _friend(conn, BOB)
    return MailStore(engine, V2Config.default()), MailNoticeHandler(manager)


def _items(handler):
    items, more = handler.scan(limit=4, occupied=frozenset(), cursor=None)
    assert not more
    return [item for item in items if not item.cursor_only]


def _marker_payload(store):
    with store.engine.connect() as conn:
        raw = conn.scalar(select(runtime_records.c.payload_json).where(
            runtime_records.c.id == "mail_notice:bob",
        ))
    return json.loads(raw) if raw is not None else None


def _send(store):
    letter = store.create("ses_alice", "bob", "secret subject", "private body")
    notify_arrival(store.engine, "bob")
    return letter


def _accept(manager, context, turn_id, backend="vibey"):
    context.platform_specific.update(turn_token=turn_id, agent_runtime_turn_token=f"runtime-{turn_id}")
    manager._active_identity = lambda backend, sid, logical: (logical, f"native-{logical}")
    manager.on_native_start(context, backend=backend, runtime_key=f"key-{turn_id}", runtime_turn_id=f"runtime-{turn_id}")


def _failed(client, reason="no_such_bot"):
    queued = client.queue("ses_alice", BOB, "bob", "secret subject", "private body")
    client.finish(queued.letter_id)
    client.finish(queued.letter_id, reason=reason)
    return queued


async def test_failure_notice_is_sender_only_once_until_a_list_shows_a_failure(mailbox, managers):
    store, handler = mailbox
    client = PeerMailStore(store, BINDING, HOME.label)
    first = _failed(client)
    item, = _items(handler)
    _failed(client)
    # Neither another Bot nor the owner nor a caller omitting all rows acknowledges it.
    assert not store.list_for("bob", sent=True, session_id="ses_bob")
    assert not store.list_for("alice", sent=True, session_id="ses_alice", limit=0)
    assert len(store.log(full=True)) == 2
    with pytest.raises(MailError, match="not_a_bot"):
        store.list_for("alice", sent=True, session_id="ses_bob")
    manager = handler.manager
    manager._run = AsyncMock()
    await handler.process(item)
    session, context, text = manager._run.await_args.args[:3]
    assert session == "ses_alice" and text == mail_failure_notice_text(2)
    notice, = _rows(store.engine)
    assert notice["priority"] == "p3" and harness_label(context.platform_specific) == "Mail"
    with store.engine.connect() as conn:
        markers = conn.execute(select(runtime_records)).all()
    captured = str((markers, notice, context.platform_specific))
    assert all(value not in captured for value in ("secret subject", "private body", first.envelope.to_addr,
                                                   first.letter_id, first.envelope.id, "no_such_bot"))
    _accept(manager, context, notice["turn_id"])
    assert await manager.terminalize_turn(notice["turn_id"])
    _failed(client, "expired")
    restarted = MailNoticeHandler(managers[1])
    assert not _items(restarted)
    page = execute_mail(store.engine, "ses_alice", Namespace(mail_command="list", unread=False, sent=True, limit=1))
    assert [row["id"] for row in page["letters"]] == [first.envelope.id]
    assert len(_items(restarted)) == 1  # One more notice for the unseen remainder.
    _failed(client)
    next_item, = _items(restarted)
    await restarted.process(next_item)
    rows = _rows(store.engine)
    assert len(rows) == 2
    # Accepted delivery payloads are cleared; the first dispatch was checked at claim above.
    again, = [r for r in rows if r["id"] != notice["id"]]
    assert again["dispatch_text"] == mail_failure_notice_text(3)


async def test_day_fourteen_failure_precedes_two_hundred_newer_letters_and_rearms(mailbox, monkeypatch):
    store, handler = mailbox
    client = PeerMailStore(store, BINDING, HOME.label)
    _at(monkeypatch)
    old = client.queue("ses_alice", BOB, "bob", "old", "body")
    client.finish(old.letter_id)
    for i in range(200):
        _at(monkeypatch, minutes=30 * (i + 1))
        if i % 2:
            newest = store.create("ses_alice", "carol", "local", "body")
        else:
            client.finish(client.queue("ses_alice", BOB, "bob", "new", "body").letter_id)
    _at(monkeypatch, days=14)
    client.finish(old.letter_id, reason="expired")
    manager = handler.manager
    manager._run = AsyncMock()
    for expected in (old, None):
        if expected is None:
            expected = _failed(client)
        item, = [i for i in _items(handler) if i.observation == "alice"]
        await handler.process(item)
        session, context, text = manager._run.await_args.args[:3]
        assert session == "ses_alice" and text == mail_failure_notice_text(1)
        notice, = [r for r in _rows(store.engine) if r["state"] == "claimed"]
        _accept(manager, context, notice["turn_id"])
        assert await manager.terminalize_turn(notice["turn_id"])
        rows = store.list_for("alice", sent=True, session_id="ses_alice")
        assert len({row.id for row in rows}) == len(rows) == 50
        assert rows[0].id == expected.envelope.id and rows[1].id == newest.id
        assert not [i for i in _items(handler) if i.observation == "alice"]
    assert manager._run.await_count == 2


def test_failure_listing_never_needs_a_writer_to_show_the_results(mailbox, monkeypatch):
    store, _ = mailbox
    local = store.create("ses_alice", "bob", "local", "body")
    client = PeerMailStore(store, BINDING, HOME.label)
    attempts = []

    def busy(conn):
        attempts.append(1)
        raise OperationalError("", (), sqlite3.OperationalError("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(mail, "reserve_write_lock", busy)
        assert store.list_for("alice", sent=True, session_id="ses_alice") == [local]
        assert not attempts
    failed = _failed(client)
    with monkeypatch.context() as patch:
        patch.setattr(mail, "reserve_write_lock", busy)
        assert not store.list_for("alice", sent=True, session_id="ses_alice", limit=0)
        assert not attempts
        assert store.list_for("alice", sent=True, session_id="ses_alice")[0].id == failed.envelope.id
        assert attempts == [1]
    with store.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1


def test_failure_hint_observes_commit_and_legacy_purge_cannot_mask_unread(mailbox, monkeypatch):
    from storage.models import mail_letters, mail_outbox

    store, handler = mailbox
    observed = []

    def observe(topic, payload):
        with store.engine.connect() as conn:
            observed.append((topic, payload, mail_failures.count(conn, "alice")))
        raise RuntimeError("lost hint")

    monkeypatch.setattr(bus, "publish", observe)
    failed = _failed(PeerMailStore(store, BINDING, HOME.label))
    assert observed == [("mail.updated", {}, 1)] and _items(handler)
    with store.engine.begin() as conn:
        conn.execute(mail_outbox.delete().filter_by(row_id=failed.envelope.id))
        conn.execute(mail_letters.delete().filter_by(id=failed.envelope.id))
    assert not store.list_for("alice", sent=True, session_id="ses_alice")
    with store.engine.begin() as conn:
        assert not mail_failures.has_unseen(conn, "alice") and not _owed(conn, "alice", failed=True)
        conn.execute(runtime_records.insert().values(id=mail_failures.marker_id("alice"), record_type=mail_failures.WAITING,
                     record_key="alice", payload_json="{}", created_at="t", updated_at="t"))
    store.create("ses_bob", "alice", "new", "body")
    with store.engine.connect() as conn:
        from core.mail_notice import _next_notice
        assert _next_notice(conn, "alice") == mail._notice_id("alice")


def test_failure_scan_and_unseen_count_use_marker_indexes(mailbox):
    store, handler = mailbox
    _failed(PeerMailStore(store, BINDING, HOME.label))
    statements = []
    event.listen(store.engine, "before_cursor_execute", lambda c, cur, sql, args, *a: statements.append((sql, args)))
    assert _items(handler)
    with store.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
        plans = [row[3] for sql, args in statements.copy() if "runtime_records" in sql and sql.startswith("SELECT")
                 for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args)]
    assert sum("SEARCH runtime_records" in p and "record_type" in p for p in plans) >= 5, plans
    assert not any("SCAN runtime_records" in p or "TEMP B-TREE" in p for p in plans), plans


async def test_overturned_and_refined_failures_do_not_reappear(mailbox):
    store, handler = mailbox
    client = PeerMailStore(store, BINDING, HOME.label)
    keys = [client.queue("ses_alice", BOB, "bob", "", "letter").letter_id for _ in range(2)]
    for key in keys:
        assert client.prepare(key, BOB)
        assert client.save_seal(key, BOB, b"sealed")
        assert client.attempting(key, b"sealed")
        client.finish(key, reason="given_up")
        assert client.status(key).reason == "not_confirmed"
    stale, = _items(handler)
    client.finish(keys[0])
    with store.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
    store.list_for("alice", sent=True, session_id="ses_alice")
    client.finish(keys[1], reason="no_such_bot")
    assert client.status(keys[1]).reason == "no_such_bot"
    await handler.process(stale)
    assert not _rows(store.engine) and not _items(handler)


async def test_failure_claim_respects_off_and_unwritten_recovery_without_consuming_inbox(mailbox):
    store, handler = mailbox
    client = PeerMailStore(store, BINDING, HOME.label)
    _failed(client)
    store.create("ses_bob", "alice", "subject", "body")
    item, = _items(handler)  # One idle slot for both markers.
    switch = mail_names.update()
    with store.engine.begin() as conn:
        conn.execute(switch.values(closed_at="now"))
    await handler.process(item)
    assert not _items(handler) and not _rows(store.engine)
    with store.engine.begin() as conn:
        conn.execute(switch.values(closed_at=None))
    await handler.process(item)
    notice, = _rows(store.engine)
    assert notice["dispatch_text"] == mail_failure_notice_text(1)
    result = handler.manager._settle_durable_prewrite_failure(
        notice["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True})
    assert result["changed"]
    with store.engine.connect() as conn:
        assert _owed(conn, "alice", failed=True) and _owed(conn, "alice")
    store.list_for("alice", sent=True, session_id="ses_alice")
    inbox, = _items(handler)
    await handler.process(inbox)
    assert _rows(store.engine)[-1]["dispatch_text"] == mail_notice_text(1)


async def test_busy_bot_never_steered_and_only_current_count_reaches_dispatch_and_message(mailbox):
    store, handler = mailbox
    manager = handler.manager
    active = await manager.deliver(DeliveryRequest("ses_bob", "p3", content="current"))
    _accept(manager, _context("ses_bob"), active.turn_id)
    for _ in range(5):
        _send(store)
    assert not _items(handler)
    assert len(_rows(store.engine)) == 1
    assert await manager.terminalize_turn(active.turn_id)
    item, = _items(handler)
    _send(store)  # Even the scan is too early to freeze the count.
    manager._run = AsyncMock()
    await handler.process(item)
    await handler.process(item)  # stale worker
    manager._run.assert_awaited_once()
    session, context, text = manager._run.await_args.args[:3]
    assert session == "ses_bob" and text == mail_notice_text(6)
    assert harness_label(context.platform_specific) == "Mail"
    notice, = [row for row in _rows(store.engine) if row["dispatch_text"] == text]
    assert notice["priority"] == "p3" and notice["turn_role"] == "initial"
    history = json.loads(notice["delivery_history_json"])["events"]
    assert history[0]["policy"] == {"id": "default", "reason": "trigger:mail"}
    _accept(manager, context, notice["turn_id"])
    with store.engine.connect() as conn:
        row = conn.execute(select(messages).where(messages.c.id == notice["id"])).mappings().one()
        assert row["content_text"] == text and row["source"] == "harness"
        captured = json.dumps([dict(row), notice, text, context.platform_specific], default=str)
        assert all(value not in captured for value in ("alice", "secret subject", "private body"))
    assert await manager.terminalize_turn(notice["turn_id"])
    assert not _items(handler)  # Completion alone is not a new arrival.
    _send(store)
    pending, = _items(handler)
    store.read_unread("bob", 1, "ses_bob")
    await handler.process(pending)
    assert store.unread_count("bob") == 6 and _marker_payload(store) is None
    assert not _items(handler)
    manager._run.assert_awaited_once()
    _send(store)
    after_read(store.engine, "bob")  # A delayed post-commit hook cannot cancel a later arrival.
    assert len(_items(handler)) == 1


async def test_unread_notice_after_close_still_has_readable_history(mailbox):
    from core.mail_names import edit

    store, handler = mailbox
    old = _send(store)
    with store.engine.begin() as conn:
        edit(conn, "close", {"bot": "bob"})
    assert not store.addresses("ses_bob")
    item, = _items(handler)
    await handler.process(item)
    assert [row["dispatch_text"] for row in _rows(store.engine)] == [
        "Your mailbox was closed. `vibe inbox --all` and `vibe outbox --all` still show the letters of the last 30 days."]
    assert store.read_batch("bob", 1, "ses_bob")[0][0].id == old.id


@pytest.mark.asyncio
async def test_reread_of_old_letter_does_not_cancel_two_new_arrivals(mailbox):
    store, handler = mailbox
    old = _send(store)
    store.read("bob", [old.id], "ses_bob")
    _send(store)
    _send(store)
    store.read("bob", [old.id], "ses_bob")
    after_read(store.engine, "bob")
    assert store.unread_count("bob") == 2
    item, = _items(handler)
    await handler.process(item)
    assert [r["dispatch_text"] for r in _rows(store.engine)] == [mail_notice_text(2)]


@pytest.mark.parametrize("settled_by", [SETTLED_BY_STOPPED, SETTLED_BY_BACKEND_REFRESH])
async def test_abandoned_unaccepted_claim_with_not_written_receipt_reowes_marker(mailbox, settled_by):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = _rows(store.engine)
    result = handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=settled_by, failure_evidence={"retire_input": True},
    )
    assert result["changed"]
    retired = _rows(store.engine)[0]
    with store.engine.connect() as conn:
        turn = deliveries.get_turn(conn, delivery["turn_id"])
    assert retired["state"] == "retired" and retired["message_id"] is None
    assert turn["state"] == "terminal" and turn["start_receipt_outcome"] == "not_written"
    assert len(_items(handler)) == 1


@pytest.mark.parametrize("mutation", ["receipt", "turn", "delivery", "message"])
async def test_owed_requires_all_definitive_unwritten_retirement_facts(mailbox, mutation):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = _rows(store.engine)
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    with store.engine.begin() as conn:
        # Deliberately corrupt one durable fact to prove each predicate is required;
        # SQLite checks are bypassed only inside this mutation test.
        conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        if mutation == "receipt":
            conn.execute(session_turns.update().where(session_turns.c.id == delivery["turn_id"]).values(
                start_receipt_outcome="unknown",
            ))
        elif mutation == "turn":
            conn.execute(session_turns.update().where(session_turns.c.id == delivery["turn_id"]).values(
                state="active",
            ))
        elif mutation == "delivery":
            conn.execute(message_deliveries.update().where(message_deliveries.c.id == delivery["id"]).values(
                state="queued",
            ))
        else:
            conn.execute(messages.insert().values(
                id="materialized-message", session_id="ses_bob", platform="harness", author="harness",
                type="user", source="harness", content_text="", content_json="{}", metadata_json="{}",
                created_at="2026-12-21T00:00:00Z", updated_at="2026-12-21T00:00:00Z",
            ))
            conn.execute(message_deliveries.update().where(message_deliveries.c.id == delivery["id"]).values(
                message_id="materialized-message",
            ))
        assert not _owed(conn, "bob")


async def test_abandoned_claim_with_no_receipt_reowes_marker(mailbox):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = _rows(store.engine)
    result = await handler.manager._terminalize_durable_turn_async(
        delivery["turn_id"], "failed", settled_by=SETTLED_BY_BACKEND_REFRESH,
        evidence_kind="backend_refresh_start_failed", evidence={"backend": "vibey"},
        abandon_unaccepted_start=True,
    )
    assert result["changed"]
    with store.engine.connect() as conn:
        turn = deliveries.get_turn(conn, delivery["turn_id"])
    retired = _rows(store.engine)[0]
    assert retired["state"] == "retired" and retired["message_id"] is None
    assert turn["state"] == "terminal" and turn["start_receipt_outcome"] is None
    retry, = _items(handler)
    await handler.process(retry)
    assert _marker_payload(store)["renotice_count"] == 1


async def test_three_re_notices_then_next_arrival_starts_a_fresh_cycle(mailbox):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    assert _marker_payload(store)["renotice_count"] == 0

    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    for attempt in range(1, 4):
        retry, = _items(handler)
        await handler.process(retry)
        assert _marker_payload(store)["renotice_count"] == attempt
        delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
        handler.manager._settle_durable_prewrite_failure(
            delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
        )
    assert not _items(handler)
    assert _marker_payload(store)["renotice_count"] == 3

    _send(store)
    retry, = _items(handler)
    await handler.process(retry)
    assert _marker_payload(store)["renotice_count"] == 0


async def test_arrival_before_last_claim_does_not_reopen_an_exhausted_cycle(mailbox):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    new_letter = _send(store)  # This arrival belongs to the next claim's count, not a new cycle.

    for attempt in range(1, 4):
        retry, = _items(handler)
        await handler.process(retry)
        payload = _marker_payload(store)
        assert payload["renotice_count"] == attempt
        assert payload["cycle_last_letter"]["id"] == new_letter.id
        delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
        handler.manager._settle_durable_prewrite_failure(
            delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
        )
    assert not _items(handler)


async def test_partial_purge_does_not_hide_arrival_after_exhaustion(mailbox, monkeypatch):
    from datetime import datetime, timedelta, timezone

    store, handler = mailbox
    with monkeypatch.context() as clock:
        clock.setattr("core.mail._now", lambda: datetime.now(timezone.utc) - timedelta(days=2))
        _send(store)
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    for _ in range(3):
        item, = _items(handler)
        await handler.process(item)
        delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
        handler.manager._settle_durable_prewrite_failure(
            delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
        )
    assert not _items(handler)
    assert store.purge(1) == 1
    _send(store)
    assert len(_items(handler)) == 1


async def test_claim_refreshes_boundary_after_scan_before_last_renotice(mailbox):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    for _ in range(2):
        retry, = _items(handler)
        await handler.process(retry)
        delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
        handler.manager._settle_durable_prewrite_failure(
            delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
        )

    item, = _items(handler)  # Scan the final re-notice before its writer claim.
    between = _send(store)
    await handler.process(item)
    payload = _marker_payload(store)
    assert payload["renotice_count"] == 3
    assert payload["cycle_last_letter"]["id"] == between.id
    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    assert not _items(handler)  # The between-scan arrival was included in the claim.
    _send(store)  # Only an arrival after that claim re-arms the exhausted cycle.
    assert len(_items(handler)) == 1


async def test_read_clears_an_exhausted_retry_cycle(mailbox):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    for _ in range(3):
        item, = _items(handler)
        await handler.process(item)
        delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
        handler.manager._settle_durable_prewrite_failure(
            delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
        )
    assert not _items(handler)
    store.read_unread("bob", 1, "ses_bob")
    after_read(store.engine, "bob")
    assert _marker_payload(store) is None and not _items(handler)


async def test_retry_counter_survives_restart(mailbox, managers):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )
    retry, = _items(handler)
    await handler.process(retry)
    assert _marker_payload(store)["renotice_count"] == 1
    delivery, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    handler.manager._settle_durable_prewrite_failure(
        delivery["turn_id"], outcome=SETTLED_BY_STOPPED, failure_evidence={"retire_input": True},
    )

    restarted = MailNoticeHandler(managers[1])
    retry, = _items(restarted)
    await restarted.process(retry)
    assert _marker_payload(store)["renotice_count"] == 2


async def _accept_notice(store, handler, *, expected=None):
    item, = _items(handler)
    await handler.process(item)
    claimed, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    if expected is not None:
        assert claimed["dispatch_text"] == expected
    _accept(handler.manager, _context("ses_bob"), claimed["turn_id"])
    return claimed["turn_id"]


async def _stop_notice(handler, turn_id):
    manager = handler.manager
    assert (await manager.cancel("ses_bob"))["status"] == "cancel_requested"
    # The capture-only runner has no native terminal callback.
    result = await manager._terminalize_durable_turn_async(
        turn_id, "canceled", settled_by=SETTLED_BY_STOPPED, evidence_kind="native_terminal",
    )
    assert result["changed"]


async def test_private_lines_survive_restart_and_last_close_but_never_revive_unread_notices(mailbox, managers):
    store, handler = mailbox
    _send(store)
    with store.engine.begin() as conn:
        conn.execute(mail_names.update().values(closed_at="now"))
        mail_lines.enqueue(conn, "bob", mail_lines.REMOVED.format(address="desk@home"))
        mail_lines.enqueue(conn, "bob", mail_lines.CLOSED)
    item, = _items(handler)
    from storage.models import state_meta
    with store.engine.begin() as conn:
        conn.execute(state_meta.update().filter_by(key="letters.preview").values(value_json="false"))
    await handler.process(item)
    assert not _items(handler) and not _rows(store.engine)
    lines = ["Your address desk@home was removed.",
             "Your mailbox was closed. `vibe inbox --all` and `vibe outbox --all` still show the letters of the last 30 days."]
    with store.engine.begin() as conn:
        queued = select(mail_lines.work.c.payload_json).filter_by(
            backend_origin="", local_instance_id="bob", kind="notice").order_by(mail_lines.work.c.due_at)
        assert [json.loads(raw) for raw in conn.scalars(queued)] == lines
        conn.execute(state_meta.update().filter_by(key="letters.preview").values(value_json="true"))
    for index, expected in enumerate(lines):
        handler = MailNoticeHandler(managers[1 - index])
        turn = await _accept_notice(store, handler, expected=expected)
        # Acceptance materializes the message and clears the dispatch snapshot.
        accepted, = [row for row in _rows(store.engine) if row["turn_id"] == turn]
        assert accepted["state"] == "accepted" and accepted["dispatch_text"] is None
        assert not _items(handler)
        await _stop_notice(handler, turn)
    assert not _items(handler)
    with store.engine.connect() as conn:
        assert not conn.scalar(mail_lines.pending("bob"))
        assert conn.scalar(select(runtime_records.c.id).where(runtime_records.c.id == "mail_notice:bob"))


def test_line_dequeue_and_p3_admission_share_the_rollback(mailbox, monkeypatch):
    from core import mail_notice

    store, handler = mailbox
    with store.engine.begin() as conn:
        mail_lines.enqueue(conn, "bob", mail_lines.CLOSED)
    original = mail_notice.admit_input

    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(mail_notice, "admit_input", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"), store.engine.begin() as conn:
        mail_notice._reserve(conn, "bob")
    assert not _rows(store.engine) and len(_items(handler)) == 1


async def test_stop_after_acceptance_then_arrival_during_owner_turn_notifies_once_when_idle(mailbox):
    # S5b -> S3: Stop after native acceptance, before the Bot reads the letter.
    store, handler = mailbox
    _send(store)
    notice = await _accept_notice(store, handler)
    await _stop_notice(handler, notice)
    first, = _rows(store.engine)
    assert first["state"] == "accepted" and first["turn_id"] == notice
    assert store.unread_count("bob") == 1 and not _items(handler)

    manager = handler.manager
    owner = await manager.deliver(DeliveryRequest("ses_bob", "p3", content="owner"))
    _accept(manager, _context("ses_bob"), owner.turn_id)
    _send(store)
    assert not _items(handler)
    assert await manager.terminalize_turn(owner.turn_id)
    item, = _items(handler)
    await handler.process(item)
    await handler.process(item)
    assert [r["dispatch_text"] for r in _rows(store.engine) if r["state"] == "claimed"] == [mail_notice_text(2)]
    assert _marker_payload(store)["renotice_count"] == 1


async def test_stop_arrivals_share_cap_across_restart_and_coalesce_at_claim(mailbox, managers):
    store, handler = mailbox
    _send(store)
    for attempt in range(4):
        turn_id = await _accept_notice(store, handler)
        assert _marker_payload(store)["renotice_count"] == attempt
        if attempt in (0, 3):
            _send(store)
            with store.engine.connect() as conn:
                assert not _owed(conn, "bob")  # Even without the idle guard.
        await _stop_notice(handler, turn_id)
        assert not _items(handler)  # An in-Turn arrival cannot wake it later either.
        store.create("ses_alice", "bob", "", "")  # No post-commit wake.
        if attempt == 1:
            handler = MailNoticeHandler(managers[1])
        if attempt == 2:
            _send(store)  # A burst still spends just one slot.

    assert len(_rows(store.engine)) == 4
    await _accept_notice(store, handler)
    assert _marker_payload(store)["renotice_count"] == 0
    assert len(_rows(store.engine)) == 5


async def test_accepted_legacy_marker_seeks_delivery_turn_and_latest_unread(mailbox):
    store, handler = mailbox
    _send(store)
    turn_id = await _accept_notice(store, handler)
    delivery, = _rows(store.engine)
    with store.engine.begin() as conn:
        conn.execute(runtime_records.update().where(runtime_records.c.id == "mail_notice:bob").values(
            payload_json=json.dumps({"delivery_id": delivery["id"]}),
        ))
    await _stop_notice(handler, turn_id)
    assert not _items(handler)
    _send(store)
    statements = []
    with store.engine.connect() as conn:
        event.listen(conn, "before_cursor_execute", lambda c, cur, sql, args, *rest: statements.append((sql, args)))
        assert _owed(conn, "bob")
        plans = [row[3] for sql, args in statements.copy()
                 for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args)]
    for table in ("message_deliveries", "session_turns", "mail_letters"):
        assert any(f"SEARCH {table} " in step for step in plans), plans
    assert not any("SCAN " in step or "TEMP B-TREE" in step for step in plans), plans


async def test_retired_before_native_start_rearms_but_accepted_requires_later_arrival(mailbox):
    store, handler = mailbox
    _send(store)
    first, = _items(handler)
    await handler.process(first)
    row, = _rows(store.engine)
    with store.engine.connect() as conn:
        turn = deliveries.get_turn(conn, row["turn_id"])
    assert await handler.manager.reconcile_start_attempt_not_written(
        row["turn_id"], turn["start_attempt_id"], backend="vibey", invalid_input=True,
    )
    assert _rows(store.engine)[0]["state"] == "retired"
    retry, = _items(handler)  # No new arrival is needed for recovery.
    _send(store)
    await handler.process(retry)
    claimed, = [r for r in _rows(store.engine) if r["state"] == "claimed"]
    assert claimed["dispatch_text"] == mail_notice_text(2)
    _accept(handler.manager, _context("ses_bob"), claimed["turn_id"])
    assert await handler.manager.terminalize_turn(claimed["turn_id"], outcome="failed")
    await handler.process(retry)
    assert not _items(handler) and len(_rows(store.engine)) == 2
    _send(store)
    item, = _items(handler)
    await handler.process(item)
    assert _marker_payload(store)["renotice_count"] == 2


@pytest.mark.parametrize("change", ["off", "archive_bot"])
async def test_eligibility_changes_after_preflight_before_writer_claim(mailbox, change, monkeypatch):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    deliver = handler.manager.deliver

    async def change_before_claim(request):
        assert request.reserve_when_idle is not None
        with store.engine.begin() as conn:
            if change == "off":
                conn.execute(mail_names.update().values(closed_at="now"))
            else:
                # Keep the Session active: the writer must check the Bot itself.
                conn.execute(agents.update().where(agents.c.id == "bob").values(archived_at="t"))
        return await deliver(request)

    monkeypatch.setattr(handler.manager, "deliver", change_before_claim)
    await handler.process(item)
    assert not _rows(store.engine)
    assert not _items(handler)


@pytest.mark.parametrize("read", [1, 2])
async def test_read_before_start_cancels_even_a_scanned_notice(mailbox, read):
    store, handler = mailbox
    _send(store)
    _send(store)
    item, = _items(handler)
    store.read_unread("bob", read, "ses_bob")
    after_read(store.engine, "bob")
    await handler.process(item)
    assert not _rows(store.engine) and not _items(handler)
    assert store.unread_count("bob") == 2 - read


@pytest.mark.parametrize("reason", ["off", "disabled", "archived", "removed"])
async def test_stale_scan_cannot_install_callback_while_ineligible(mailbox, reason, monkeypatch):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    with store.engine.begin() as conn:
        if reason == "off":
            conn.execute(mail_names.update().values(closed_at="now"))
        elif reason == "disabled":
            conn.execute(agents.update().where(agents.c.id == "bob").values(enabled=0))
        elif reason == "archived":
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses_bob").values(status="archived"))
        else:
            conn.execute(agents.update().where(agents.c.id == "bob").values(archived_at="t"))
    handler.manager.deliver = AsyncMock()
    await handler.process(item)
    assert not _items(handler)
    handler.manager.deliver.assert_not_called()
    if reason == "off":
        monkeypatch.setattr(bus, "publish", lambda *args: pytest.fail("switch off published a hint"))
        notify_arrival(store.engine, "bob")
        after_read(store.engine, "bob")
    assert not _rows(store.engine)


async def test_purge_and_failed_wake_do_not_leak_or_lose_mail(mailbox, monkeypatch):
    from datetime import datetime, timedelta, timezone

    store, handler = mailbox
    monkeypatch.setattr(bus, "publish", lambda *args: (_ for _ in ()).throw(RuntimeError("offline")))
    with monkeypatch.context() as clock:
        clock.setattr("core.mail._now", lambda: datetime.now(timezone.utc) - timedelta(days=2))
        _send(store)
    item, = _items(handler)
    assert store.purge(1) == 1
    await handler.process(item)
    assert not _rows(store.engine)
    _send(store)
    assert store.unread_count("bob") == 1 and len(_items(handler)) == 1


async def test_failed_start_rolls_back_and_older_fifo_fence_is_not_bypassed(mailbox, monkeypatch):
    store, handler = mailbox
    _send(store)
    item, = _items(handler)
    with monkeypatch.context() as patch:
        patch.setattr(handler.manager, "_claim_start_batch", lambda *args, **kwargs: None)
        await handler.process(item)
    assert not _rows(store.engine) and _items(handler)
    await handler.manager.deliver(DeliveryRequest("ses_bob", "p3", content="older", admission_only=True))
    await handler.process(item)
    assert [r["dispatch_text"] for r in _rows(store.engine)] == ["older"]
    assert not _items(handler)


@pytest.mark.parametrize("mode", ["arrival", "restart", "busy"])
async def test_supervisor_wakes_idle_bot_from_arrival_or_after_restart(mailbox, managers, mode):
    store, handler = mailbox
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600)
    started = asyncio.Event()
    scanned = Event()
    original_scan = handler.scan
    if mode == "busy":
        active = await handler.manager.deliver(DeliveryRequest("ses_bob", "p3", content="current"))
        _accept(handler.manager, _context("ses_bob"), active.turn_id)
        # The fixture's capture-only runner does not project the live status.
        with store.engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses_bob").values(agent_status="running"))
        _send(store)
    if mode == "restart":
        store.create("ses_alice", "bob", "", "")  # crash before notifying
        handler = MailNoticeHandler(managers[1])  # separate engine on the same DB
    else:
        def observing_scan(**kwargs):
            page = original_scan(**kwargs)
            scanned.set()
            return page
        handler.scan = observing_scan

    async def run(sid, context, text, **kwargs):
        assert sid == "ses_bob" and text == mail_notice_text(1)
        started.set()

    handler.manager._run = run
    supervisor.register(RuntimeWorkLane.MAIL_NOTICES, handler)
    try:
        await supervisor.activate()
        if mode != "restart":
            assert await asyncio.to_thread(scanned.wait, 5)
            assert not started.is_set()
        if mode == "arrival":
            await asyncio.to_thread(_send, store)
        elif mode == "busy":
            assert await handler.manager.terminalize_turn(active.turn_id)
        await asyncio.wait_for(started.wait(), timeout=5)
    finally:
        await supervisor.stop()
    rows = _rows(store.engine)
    assert len(rows) == (2 if mode == "busy" else 1)
    assert [r["dispatch_text"] for r in rows if r["state"] == "claimed"] == [mail_notice_text(1)]


async def test_concurrent_arrival_owns_writer_before_count_at_turn_start(mailbox, managers):
    store, handler = mailbox
    other = MailStore(managers[3], store.config)
    _send(store)
    item, = _items(handler)
    inserting, claiming = Event(), Event()

    @event.listens_for(other.engine, "before_cursor_execute")
    def hold_writer(conn, cursor, sql, *args):
        if sql.startswith("INSERT INTO mail_letters"):
            inserting.set()
            assert claiming.wait(5)

    @event.listens_for(store.engine, "before_cursor_execute")
    def competing_claim(conn, cursor, sql, *args):
        if sql == "BEGIN IMMEDIATE":
            claiming.set()

    arrival = asyncio.create_task(asyncio.to_thread(_send, other))
    try:
        assert await asyncio.to_thread(inserting.wait, 5)
        await handler.process(item)
    finally:
        claiming.set()
        await arrival
    assert [r["dispatch_text"] for r in _rows(store.engine)] == [mail_notice_text(2)]


@pytest.mark.parametrize("priority", ["p0", "p1", "p3"])
async def test_ordinary_inputs_have_no_late_callback_or_mail_io_with_switch_off(mailbox, priority):
    store, handler = mailbox
    manager = handler.manager
    with store.engine.begin() as conn:
        conn.execute(mail_names.update().values(closed_at="now"))
    with pytest.raises(MailError, match="no_own_mailbox"):
        _send(store)
    assert not _items(handler)
    with store.engine.connect() as conn:
        assert not conn.scalar(select(runtime_records.c.id).where(runtime_records.c.record_key == "bob"))
    text = "unchanged\nuser input  \u2603"
    request = DeliveryRequest("ses_fsm", priority, content=text)
    assert request.reserve_when_idle is None
    sql = []
    event.listen(store.engine, "before_cursor_execute", lambda conn, cur, stmt, *args: sql.append(stmt))
    result = await manager.deliver(request)
    assert result.turn_id
    with store.engine.connect() as conn:
        turn = deliveries.get_turn(conn, result.turn_id)
        rows = deliveries.initial_deliveries_for_turn(conn, result.turn_id)
        assert manager._prepare_turn_dispatch(_context(), turn, rows)[1] == text
    _accept(manager, _context(), result.turn_id, "codex")
    if priority == "p1":
        manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
        steered = await manager.deliver(DeliveryRequest("ses_fsm", "p1", content="steer " + text))
        assert steered.state == "accepted"
        assert manager._steer.await_args.args[1].text == "steer " + text
    assert await manager.terminalize_turn(result.turn_id)
    with store.engine.connect() as conn:
        stored = conn.scalar(select(messages.c.content_text).where(messages.c.id == result.delivery_id))
        assert stored == text
    assert all("mail_letters" not in stmt and "mail_notice" not in stmt for stmt in sql)
