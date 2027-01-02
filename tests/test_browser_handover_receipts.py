"""Parked account-browser waits use SQLite's ordered delivery index."""

from contextlib import closing

import pytest
from sqlalchemy import create_engine, event

from storage import browser_handover_receipts as receipts
from storage.models import message_deliveries


_SECOND = "2026-12-24T01:00:00"
_GRANT = {"wait_started_at": _SECOND + "Z", "session_id": "parked", "account_id": "owner", "instance_id": "instance"}


@pytest.fixture
def delivery_db():
    # Use the real table and index definitions; the test supplies synthetic
    # Message and Turn lookup results rather than creating a runtime.
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as db:
            message_deliveries.create(db)
            yield db
    finally:
        engine.dispose()


def test_grant_storage_probe_stops_after_one_column_in_the_current_transaction(delivery_db, monkeypatch):
    """Reconciliation tests see the same answer if reflection fetches every
    column, but that makes a Watch writer re-enter Python for each one.
    """
    from storage.models import browser_handover_grants

    db = delivery_db
    monkeypatch.setattr(receipts.device_channel_release, "SHIPS_V1", True)
    db.exec_driver_sql("BEGIN IMMEDIATE")
    db.exec_driver_sql("ATTACH ':memory:' AS other")
    db.exec_driver_sql("CREATE TABLE other.browser_handover_grants (id)")
    assert not receipts.has_grant_storage(db)
    browser_handover_grants.create(db)
    raw = db.connection.driver_connection
    rows = []
    previous = raw.row_factory
    raw.row_factory = lambda cursor, row: rows.append(row) or row
    try:
        assert receipts.has_grant_storage(db)
    finally:
        raw.row_factory = previous
    assert len(rows) <= 1
    browser_handover_grants.drop(db)
    assert not receipts.has_grant_storage(db)
    db.exec_driver_sql("CREATE TEMP TABLE browser_handover_grants (id)")
    assert receipts.has_grant_storage(db)
    monkeypatch.setattr(receipts.device_channel_release, "SHIPS_V1", False)
    assert not receipts.has_grant_storage(db)


def _row(receipt_id, stamp):
    return {
        "id": receipt_id, "session_id": "parked", "state": "accepted", "priority": "p1",
        "snapshot_sha256": "unused", "dispatch_sha256": "unused",
        "message_id": f"message-{receipt_id}", "turn_id": f"turn-{receipt_id}",
        "turn_role": "initial", "turn_position": 0, "submitted_at": stamp, "updated_at": stamp, "materialized_at": stamp,
    }


def _accepted_messages(monkeypatch, *, from_owner):
    looked_up = []

    def payload(db, receipt):
        receipt_id = receipt["id"]
        looked_up.append(receipt_id)
        subject = "owner" if receipt_id in from_owner else "other"
        return {
            "platform": "avibe", "source": "user", "author": "user", "author_id": f"remote:{subject}",
            "text": "Please continue", "content": {},
            "metadata": {"resource_user_context": {"sub": subject, "vibe_instance_id": "instance"}},
        }

    monkeypatch.setattr(receipts.deliveries, "execution_delivery_payload", payload)
    monkeypatch.setattr(receipts.deliveries, "get_turn", lambda db, turn: {"id": turn, "session_id": "parked"})
    return looked_up


@pytest.mark.parametrize(("match", "zero_fraction"), [("z-old", ".001234Z"), ("a-fraction", ".000000Z")])
def test_parked_wait_mixed_timestamp_order_uses_indexes(delivery_db, monkeypatch, match, zero_fraction):
    db = delivery_db
    db.execute(message_deliveries.insert(), [
        _row("z-old", _SECOND + "Z"),
        _row("a-fraction", _SECOND + zero_fraction),
        _row("b-later", _SECOND + ".128000Z"),
    ])
    _accepted_messages(monkeypatch, from_owner={"z-old", "a-fraction", "b-later"})
    plans = []

    def explain(conn, cursor, statement, parameters, context, executemany):
        if "FROM message_deliveries" in statement:
            with closing(cursor.connection.cursor()) as probe:
                plans.append([row[3] for row in probe.execute("EXPLAIN QUERY PLAN " + statement, parameters)])

    event.listen(db, "before_cursor_execute", explain)
    assert receipts._first_wait_receipt(db, _GRANT, "owner")["id"] == f"turn-{match}"
    assert len(plans) == 2  # The main forward scan and the exact old-timestamp seek.
    for plan in plans:
        assert any("SEARCH" in step and "ix_message_deliveries_session_state" in step for step in plan), plan
        assert not any("USE TEMP B-TREE" in step for step in plan), plan


def test_first_eligible_receipt_stops_before_a_large_same_second_backlog(delivery_db, monkeypatch):
    db = delivery_db
    db.execute(message_deliveries.insert(), [
        _row("unrelated", _SECOND + "Z"), _row("owner-first", _SECOND + ".000001Z"),
        *(_row(f"other-{n}", _SECOND + f".{n + 2:06}Z") for n in range(8000)),
    ])
    looked_up = _accepted_messages(monkeypatch, from_owner={"owner-first"})
    sqlite = db.connection.driver_connection
    ticks = []
    sqlite.set_progress_handler(lambda: ticks.append(1) or 0, 100)
    try:
        assert receipts._first_wait_receipt(db, _GRANT, "owner")["id"] == "turn-owner-first"
    finally:
        sqlite.set_progress_handler(None, 0)
    assert looked_up == ["unrelated", "owner-first"]
    # Count VM steps, not time or only Python callbacks: a SQL ORDER BY
    # materializing thousands of rows would already exceed this budget.
    assert len(ticks) < 20, len(ticks)
