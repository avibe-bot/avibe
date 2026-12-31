"""Mail waiting cycles across the actual supervisor, admission writer and durable Turn manager."""

import asyncio
from argparse import Namespace
import json
import sqlite3
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from config.v2_config import V2Config
from core import mail, mail_box, mail_failures, mail_lines
from core.agent_input import harness_label, mail_failure_notice_text, mail_notice_text
from core.handlers.mail import execute_mail
from core.inbox_events import bus
from core.mail import MailError, MailStore
from core.mail_notice import MailNoticeHandler, _owed, notify_arrival
from core.mail_peer import PeerMailStore
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest, SETTLED_BY_BACKEND_REFRESH, SETTLED_BY_STOPPED
from storage import message_deliveries as deliveries
from storage.models import agent_sessions, agents, message_deliveries, messages, runtime_records, session_turns, mail_names
from tests.test_mail import _at, _read_letters, _seed, _unread
from tests.test_mail_peer import BINDING, BOB, HEADER, HOME, _frame, _friend, _receive
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, _rows, managers  # noqa: F401


@pytest.fixture
def mailbox(managers):
    from storage import models

    manager, _, engine, _, _ = managers
    V2Config.default().save()
    with engine.begin() as conn:
        tables = [t for t in models.metadata.tables.values() if t.name.startswith("mail_")]
        models.metadata.create_all(conn, tables=[models.agent_messages, *tables])
        _seed(conn)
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


def _arrive(store, to="bob"):
    frame = _frame(HEADER | {"to": to, "from": "alice", "subject": "secret subject"}, b"private body")
    result = _receive(PeerMailStore(store, BINDING, HOME.label), content=frame)
    assert result.action == "stored"
    return result.arrival


def _send(store):
    letter = _arrive(store)
    notify_arrival(store.engine, "bob")
    return letter


def _outbox(store, bot="alice", address=None):
    owed = []
    with store._connection(history=True) as conn:
        page = mail_box.add_list(conn, bot, dict(items=[], remaining=0), incoming=False, address=address,
                                 number=None, q=None, all_rows=False, now=mail._now(), owed=owed)
    if owed:
        mail_box.settle(store.engine, "ses_" + bot, bot, owed)
    return page["items"]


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
    # Neither another Bot, the owner nor a filtered list omitting these rows acknowledges them.
    assert not _outbox(store, "bob") and not _outbox(store, address="carol@there")
    assert len(store.log(full=True)) == 2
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
    # Only a real look at one failure can rearm for another. The original two
    # were to bob; use a different name to select just the latest failure.
    queued = client.queue("ses_alice", BOB, "carol", "", "body")
    client.finish(queued.letter_id, reason="failed")
    assert not _items(restarted)
    shown, = _outbox(store, address="carol@there")
    assert shown["address"] == "carol@there"
    next_item, = _items(restarted)
    await restarted.process(next_item)
    rows = _rows(store.engine)
    assert len(rows) == 2
    # Accepted delivery payloads are cleared; the first dispatch was checked at claim above.
    again, = [r for r in rows if r["id"] != notice["id"]]
    assert again["dispatch_text"] == mail_failure_notice_text(3)


async def test_day_fourteen_failure_precedes_fifty_newer_waiting_letters(mailbox, monkeypatch):
    store, handler = mailbox
    client = PeerMailStore(store, BINDING, HOME.label)
    _at(monkeypatch)
    old = client.queue("ses_alice", BOB, "bob", "old", "body")
    client.finish(old.letter_id)
    _at(monkeypatch, days=14)
    client.finish(old.letter_id, reason="expired")
    for i in range(50):
        _at(monkeypatch, days=14, minutes=10 * i)
        client.queue("ses_alice", BOB, "carol", "", "new")
    manager = handler.manager
    manager._run = AsyncMock()
    for address in (None, "bob@there"):
        item, = _items(handler)
        await handler.process(item)
        session, context, text = manager._run.await_args.args[:3]
        assert session == "ses_alice" and text == mail_failure_notice_text(1)
        notice, = [r for r in _rows(store.engine) if r["state"] == "claimed"]
        _accept(manager, context, notice["turn_id"])
        assert await manager.terminalize_turn(notice["turn_id"])
        if not address:
            rows = _outbox(store)
            assert len(rows) == 50 and rows[0]["reason"] == "expired"
            assert rows[0]["address"] == "bob@there" and all(row["address"] == "carol@there" for row in rows[1:])
            assert [row["number"] for row in rows] == [1, *range(3, 52)]
            assert not _items(handler)
            assert all(row["address"] == "carol@there" for row in _outbox(store))
            assert not _items(handler)
            _failed(client)
        else:
            assert len(_outbox(store, address=address)) == 2
            assert not _items(handler)
    assert manager._run.await_count == 2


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
    assert not _outbox(store) and not _items(handler)
    with store.engine.connect() as conn:
        assert not mail_failures.has_unseen(conn, "alice")
    _arrive(store, "alice")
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
        plans = [row[3] for sql, args in statements.copy() if ("runtime_records" in sql or "mail_letters" in sql) and sql.startswith("SELECT")
                 for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args)]
    assert sum("SEARCH runtime_records" in p and "record_type" in p for p in plans) >= 5, plans
    assert any("ix_mail_letters_sent" in p and "date=?" in p for p in plans), plans
    assert any("SEARCH mail_numbers" in p for p in plans), plans
    assert not any(p.startswith(("SCAN runtime_records", "SCAN mail_")) or "TEMP B-TREE" in p for p in plans), plans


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
    _outbox(store)
    client.finish(keys[1], reason="no_such_bot")
    assert client.status(keys[1]).reason == "no_such_bot"
    await handler.process(stale)
    assert not _rows(store.engine) and not _items(handler)


async def test_failure_claim_respects_off_and_unwritten_recovery_without_consuming_inbox(mailbox):
    store, handler = mailbox
    client = PeerMailStore(store, BINDING, HOME.label)
    _failed(client)
    _arrive(store, "alice")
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
    _outbox(store)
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
    _read_letters(store, "bob")
    await handler.process(pending)
    assert _unread(store, "bob") == 0 and _marker_payload(store) is None
    assert not _items(handler)
    manager._run.assert_awaited_once()
    _send(store)
    assert len(_items(handler)) == 1


async def test_unread_notice_after_close_still_has_readable_history(mailbox):
    from core.mail_names import edit

    store, handler = mailbox
    old = _send(store)
    with store.engine.begin() as conn:
        edit(conn, "close", {"bot": "bob"})
    with store.engine.connect() as conn:
        assert not mail.mail_names.writer(conn, "bob")
    item, = _items(handler)
    await handler.process(item)
    assert [row["dispatch_text"] for row in _rows(store.engine)] == [
        "Your mailbox was closed. `vibe inbox --all` and `vibe outbox --all` still show the letters of the last 30 days."]
    assert _read_letters(store, "bob")[0].id == old.id


@pytest.mark.asyncio
async def test_reread_of_old_letter_does_not_cancel_two_new_arrivals(mailbox):
    store, handler = mailbox
    old = _send(store)
    _read_letters(store, "bob", old.id)
    _send(store)
    _send(store)
    _read_letters(store, "bob", old.id)
    assert _unread(store, "bob") == 2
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
    _read_letters(store, "bob")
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
    assert _unread(store, "bob") == 1 and not _items(handler)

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
        _arrive(store)  # No post-commit wake.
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
async def test_read_before_start_claims_only_the_remaining_numbered_count(mailbox, read):
    store, handler = mailbox
    first = _send(store)
    _send(store)
    item, = _items(handler)
    _read_letters(store, "bob", first.id if read == 1 else None)
    await handler.process(item)
    assert [r["dispatch_text"] for r in _rows(store.engine)] == ([mail_notice_text(1)] if read == 1 else [])
    assert not _items(handler) and _unread(store, "bob") == 2 - read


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
    assert _unread(store, "bob") == 1 and len(_items(handler)) == 1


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


SOURCE = SimpleNamespace(protocol="anthropic", supply_channel="hub")


def _models(handler, *sources):
    """The Model Hub as the page leaves it: with no source nobody can run."""
    hub = V2Config.default().model_hub
    hub.enabled, hub.sources = True, list(sources)
    handler.manager.controller.model_hub_service = SimpleNamespace(store=SimpleNamespace(load=lambda: hub))


def _refuse(manager, turn, reason="model_supply_refusal"):
    from core.session_turns import SETTLED_BY_NO_TERMINAL_RESULT

    assert manager._settle_durable_prewrite_failure(
        turn, outcome=SETTLED_BY_NO_TERMINAL_RESULT, failure_evidence={"reason": reason, "requires_explicit_retry": True})["changed"]


async def test_a_mailbox_opened_before_there_is_a_model_tells_its_partner_once_there_is_one(mailbox):
    """A refused notice would stand in front of every later letter, and the mailbox would look right and wake nobody."""
    store, handler = mailbox
    _models(handler)
    with store.engine.begin() as conn:
        mail_lines.mailbox(conn, "bob", mail_lines.OPENED, "bob@home")
    _send(store)
    assert not _items(handler) and not _rows(store.engine)
    with store.engine.connect() as conn:  # Nothing is lost: both are still owed.
        assert conn.scalar(mail_lines.pending("bob")) and _owed(conn, "bob")
    _models(handler, SOURCE)
    turn = await _accept_notice(store, handler, expected="You have a mailbox now: bob@home.")
    await _stop_notice(handler, turn)
    await _accept_notice(store, handler, expected=mail_notice_text(1))


async def test_what_is_owed_waits_while_nobody_can_tell_whether_there_is_a_model(mailbox, caplog):
    store, handler = mailbox

    def unreadable():
        raise OSError("settings")

    _send(store)
    handler.manager.controller.model_hub_service = SimpleNamespace(store=SimpleNamespace(load=unreadable))
    assert not _items(handler) and not _items(handler)
    assert caplog.text.count("Mail notices wait") == 1
    _models(handler, SOURCE)
    assert _items(handler)


async def _refused(store, handler):
    """What goes out next is refused for want of a model, as up to 3.3.0. The delivery that stands in front from then on."""
    await handler.process(_items(handler)[0])
    sent, = [row for row in _rows(store.engine) if row["state"] == "claimed"]
    _refuse(handler.manager, sent["turn_id"])
    return sent


async def _opened_without_a_model(store, handler, *more):
    """A mailbox opened first and its line refused; then the update to this version, whose lane begins anew."""
    with store.engine.begin() as conn:
        mail_lines.mailbox(conn, "bob", mail_lines.OPENED, "bob@home")
        for line in more:
            mail_lines.enqueue(conn, "bob", line)
    return await _refused(store, handler), MailNoticeHandler(handler.manager)


@pytest.mark.parametrize("beside", ["nothing", "letters", "a line that waited behind it", "a later line"])
async def test_a_line_refused_before_there_was_a_model_is_taken_back_once(mailbox, beside):
    store, handler = mailbox
    first, handler = await _opened_without_a_model(store, handler, *(["Told next."] if beside == "a line that waited behind it" else []))
    if beside == "letters":
        _send(store), _send(store)
    elif beside == "a later line":
        with store.engine.begin() as conn:
            mail_lines.enqueue(conn, "bob", "Told later.")
    _models(handler)
    assert not _items(handler) and not _items(handler)  # Still no model.
    _models(handler, SOURCE)
    second = await _refused(store, handler)
    assert second["id"] != first["id"] and second["dispatch_text"] == first["dispatch_text"]  # In its old place, before what came later.
    assert {row["id"]: row["state"] for row in _rows(store.engine)} == {first["id"]: "retired", second["id"]: "queued"}
    assert not _items(handler) and not _items(MailNoticeHandler(handler.manager))  # Never a second time by itself, not after a restart either.
    assert (await handler.manager.send_now("ses_bob", expected_delivery_id=second["id"]))["status"] == "claimed"  # That is his.


@pytest.mark.parametrize("he", ["sends", "takes it back"])
async def test_a_line_refused_behind_his_own_refused_message_goes_out_once_that_is_settled(mailbox, he):
    """3.3.0 without a model: the mailbox opened, and a message typed. After the update his message waits for him, and ours for his."""
    store, handler = mailbox
    manager = handler.manager
    first, handler = await _opened_without_a_model(store, handler)
    his = await manager.deliver(DeliveryRequest("ses_bob", "p1", content="his own words"))
    _refuse(manager, his.turn_id)
    for _ in range(3):
        assert not _items(handler)  # Nothing passes his message, and nothing is sent for him.
    if he == "sends":
        assert (await manager.send_now("ses_bob", expected_delivery_id=his.delivery_id))["status"] == "claimed"
        turn, = [row["turn_id"] for row in _rows(store.engine) if row["id"] == his.delivery_id]
        _accept(manager, _context("ses_bob"), turn)
        assert not _items(handler)
        await _stop_notice(handler, turn)
    else:
        with store.engine.begin() as conn:
            assert manager._retire_delivery_not_written(conn, "ses_bob", his.delivery_id, reason="user_removed")
    turn = await _accept_notice(store, handler, expected=first["dispatch_text"])  # The same lane, with no restart and no letter.
    await _stop_notice(handler, turn)
    assert not _items(handler) and len(_rows(store.engine)) == 3  # His, ours as it was refused, and the one that went out.


async def test_a_refused_count_is_taken_back_and_says_what_is_unread_by_then(mailbox):
    store, handler = mailbox
    _send(store)
    old = await _refused(store, handler)
    _send(store)
    turn = await _accept_notice(store, handler, expected=mail_notice_text(2))
    assert {row["state"] for row in _rows(store.engine) if row["id"] == old["id"]} == {"retired"}
    await _stop_notice(handler, turn)
    assert not _items(handler)


async def test_a_refused_count_whose_letters_are_read_by_then_says_nothing_more(mailbox):
    store, handler = mailbox
    _send(store)
    old = await _refused(store, handler)
    assert _read_letters(store, "bob")
    handler = MailNoticeHandler(handler.manager)
    item, = _items(handler)  # It still stands in front.
    await handler.process(item)
    assert {row["id"]: row["state"] for row in _rows(store.engine)} == {old["id"]: "retired"} and not _items(handler)
    _send(store)
    await _accept_notice(store, handler, expected=mail_notice_text(1))


@pytest.mark.parametrize("count, unfetched", [(1, 0), (12, 0), (0, 1), (3, 2)])
def test_a_count_is_told_from_a_line(count, unfetched):
    from core.agent_input import counts_letters
    from core.mail_own import NOT_HIS

    assert counts_letters(mail_failure_notice_text(count, unfetched))
    assert not count or counts_letters(mail_notice_text(count)) and counts_letters(mail_notice_text(count, outside=count, unproven=1))
    assert not any(counts_letters(line.format(address="3@7", note='"9 letters "', to="5@1", avibe="7")) for line in (
        mail_lines.OPENED, mail_lines.ADDED, mail_lines.ADDED_NOTE, mail_lines.CLOSED, mail_lines.REMOVED, mail_lines.FRIEND, mail_lines.DECLINED, NOT_HIS))


async def test_what_is_taken_back_never_goes_into_a_turn_that_has_just_begun(mailbox):
    store, handler = mailbox
    _, handler = await _opened_without_a_model(store, handler)
    item, = _items(handler)
    begun = await handler.manager.deliver(DeliveryRequest("ses_bob", "p1", content="his own words"))
    assert begun.state == "claimed"
    _accept(handler.manager, _context("ses_bob"), begun.turn_id)
    await handler.process(item)
    assert sorted(row["state"] for row in _rows(store.engine)) == ["accepted", "retired"] and not _items(handler)
    await _stop_notice(handler, begun.turn_id)
    await _accept_notice(store, handler, expected="You have a mailbox now: bob@home.")


@pytest.mark.parametrize("whose, reason", [("his", "model_supply_refusal"), ("ours", "history_unreadable")])
async def test_no_other_held_input_is_sent_by_a_letter(mailbox, whose, reason):
    store, handler = mailbox
    if whose == "his":
        first = (await handler.manager.deliver(DeliveryRequest("ses_bob", "p3", content="his own words"))).turn_id
    else:
        with store.engine.begin() as conn:
            mail_lines.mailbox(conn, "bob", mail_lines.OPENED, "bob@home")
        await handler.process(_items(handler)[0])
        first = _rows(store.engine)[0]["turn_id"]
    _refuse(handler.manager, first, reason)
    _send(store)
    assert not _items(handler)
    held, = _rows(store.engine)
    assert held["state"] == "queued"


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
        _arrive(store)  # crash before notifying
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
