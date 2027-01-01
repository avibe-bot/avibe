from __future__ import annotations

import asyncio
import json
import random
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, select, update

from core.runtime_recovery import (
    FallbackRequestRecoveryHandler,
    SessionDeliveryRecoveryHandler,
)
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane, RuntimeWorkSupervisor
from core.session_turns import SessionTurnManager
from storage import message_deliveries as delivery_store
from storage.background import SQLiteBackgroundTaskStore
from storage.db import create_sqlite_engine
from storage.models import (
    DELIVERY_SESSION_ORDER_PREDICATE,
    agent_runs,
    agent_sessions,
    metadata,
    session_turns,
)


NOW = "2026-08-03T00:00:00+00:00"


def _engine(tmp_path: Path):
    engine = create_sqlite_engine(tmp_path / "runtime-recovery.sqlite")
    metadata.create_all(engine)
    return engine


def _session(conn, session_id: str, *, backend: str = "codex") -> None:
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=None,
            agent_id=None,
            agent_name=backend,
            agent_backend=backend,
            agent_variant=backend,
            model=None,
            reasoning_effort=None,
            session_anchor=f"base-{session_id}",
            workdir="/work",
            native_session_id="",
            title=None,
            status="active",
            visibility="foreground",
            pinned=0,
            agent_status="idle",
            metadata_json="{}",
            created_at=NOW,
            updated_at=NOW,
            last_active_at=NOW,
        )
    )


def _delivery(
    conn,
    delivery_id: str,
    session_id: str,
    *,
    state: str = "queued",
    now: str | None = None,
) -> None:
    delivery_store.insert_delivery(
        conn,
        now=now,
        delivery_id=delivery_id,
        session_id=session_id,
        priority="p3",
        state=state,
        snapshot=delivery_store.message_snapshot(
            scope_id=None,
            session_id=session_id,
            platform="avibe",
            author="user",
            source="user",
            text=delivery_id,
        ),
        dispatch_text=delivery_id,
        turn_id=None,
    )


def _claimed_turn(conn, session_id: str, turn_id: str, delivery_id: str, state: str = "active") -> None:
    _delivery(conn, delivery_id, session_id)
    delivery_store.insert_turn(
        conn,
        turn_id=turn_id,
        session_id=session_id,
        initial_delivery_id=delivery_id,
        state=state,
        backend="codex",
        dispatch_text="predecessor",
    )
    conn.execute(
        update(delivery_store.message_deliveries)
        .where(delivery_store.message_deliveries.c.id == delivery_id)
        .values(state="claimed", turn_id=turn_id, turn_role="initial", turn_position=0)
    )


def _linked_waiting_successor(conn, session_id: str) -> tuple[str, str, str]:
    predecessor_id = f"turn-predecessor-{session_id}"
    successor_id = f"turn-successor-{session_id}"
    successor_delivery_id = f"delivery-successor-{session_id}"
    _claimed_turn(conn, session_id, predecessor_id, f"delivery-predecessor-{session_id}")
    _delivery(conn, successor_delivery_id, session_id)
    delivery_store.insert_turn(
        conn,
        turn_id=successor_id,
        session_id=session_id,
        initial_delivery_id=successor_delivery_id,
        state="waiting",
        backend="codex",
    )
    conn.execute(
        update(delivery_store.message_deliveries)
        .where(delivery_store.message_deliveries.c.id == successor_delivery_id)
        .values(
            state="interrupt_waiting",
            turn_id=successor_id,
            turn_role="initial",
            turn_position=0,
        )
    )
    predecessor = delivery_store.get_turn(conn, predecessor_id)
    assert predecessor is not None
    assert delivery_store.cas_turn(
        conn,
        predecessor_id,
        expected_version=int(predecessor["version"]),
        expected_states=("active",),
        values={
            "control_state": "pending",
            "control_mode": "replace",
            "control_attempt_id": f"control-{session_id}",
            "control_expected_native_turn_id": None,
            "control_receipt_outcome": None,
            "control_receipt_json": "{}",
            "control_successor_delivery_id": successor_delivery_id,
            "control_successor_turn_id": successor_id,
        },
    )
    return predecessor_id, successor_id, successor_delivery_id


@pytest.mark.anyio
async def test_hfr_149_session_lane_recovers_only_current_exact_observation(
    tmp_path: Path,
) -> None:
    """HFR-149: periodic Session recovery re-enters only an exact observation."""
    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-current")
        _delivery(conn, "delivery-current", "ses-current")
        queued = delivery_store.get_delivery(conn, "delivery-current")
        delivery_store.claim_start_batch(
            conn,
            turn_id="turn-current",
            session_id="ses-current",
            backend="codex",
            deliveries=[queued],
            dispatch_text="delivery-current",
            attempt_id="attempt-current",
        )
        _session(conn, "ses-stale")
        _delivery(conn, "delivery-stale", "ses-stale")

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    manager._start_persisted_turn = AsyncMock(return_value=True)
    handler = SessionDeliveryRecoveryHandler(manager)
    items, _has_more = handler.scan(limit=10, occupied=frozenset())
    by_session = {item.partition_key: item for item in items}
    assert {"ses-current", "ses-stale"}.issubset(by_session)

    with engine.begin() as conn:
        conn.execute(
            update(delivery_store.message_deliveries)
            .where(delivery_store.message_deliveries.c.id == "delivery-stale")
            .values(version=2)
        )
    await handler.process(by_session["ses-stale"])
    manager._start_persisted_turn.assert_not_awaited()
    with engine.connect() as conn:
        assert delivery_store.get_delivery(conn, "delivery-stale")["state"] == "queued"

    await handler.process(by_session["ses-current"])
    manager._start_persisted_turn.assert_awaited_once_with(
        "turn-current",
        expected_start_attempt_id="attempt-current",
        read_owner_off_loop=True,
    )
    engine.dispose()


def test_hfr_149_periodic_session_scan_finds_every_unresolved_owner(
    tmp_path: Path,
) -> None:
    """HFR-149: bounded scans find fences plus starting and waiting Turns."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-fence")
        _delivery(conn, "delivery-fence", "ses-fence", state="reserved")

        _session(conn, "ses-starting")
        _delivery(conn, "delivery-starting", "ses-starting")
        starting = delivery_store.get_delivery(conn, "delivery-starting")
        delivery_store.claim_start_batch(
            conn,
            turn_id="turn-starting",
            session_id="ses-starting",
            backend="codex",
            deliveries=[starting],
            dispatch_text="delivery-starting",
            attempt_id="attempt-starting",
        )

        _session(conn, "ses-waiting")
        _delivery(conn, "delivery-waiting", "ses-waiting")
        waiting_delivery = delivery_store.get_delivery(conn, "delivery-waiting")
        delivery_store.insert_turn(
            conn,
            turn_id="turn-waiting",
            session_id="ses-waiting",
            initial_delivery_id="delivery-waiting",
            state="waiting",
            backend="codex",
        )
        assert delivery_store.cas_delivery(
            conn,
            "delivery-waiting",
            expected_version=int(waiting_delivery["version"]),
            expected_states=("queued",),
            values={
                "state": "interrupt_waiting",
                "turn_id": "turn-waiting",
                "turn_role": "initial",
                "turn_position": 0,
            },
        )

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    observations, has_more = manager.scan_runtime_delivery_recovery(
        limit=10,
        occupied=frozenset(),
    )
    by_session = {observation.session_id: observation for observation in observations}

    assert not has_more
    assert by_session["ses-fence"].kind == "delivery_fence"
    assert by_session["ses-starting"].turn_state == "starting"
    assert by_session["ses-waiting"].turn_state == "waiting"
    engine.dispose()


def _recovery_statements(engine, **page):
    """Capture SQL and bindings before the three candidate lists get merged by session."""
    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    statements = {}

    def capture(_conn, _cursor, sql, params, *_):
        if params and params[0] in ("open_head", "turn_owner", "delivery_fence"):
            statements[params[0]] = (sql, params)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        manager.scan_runtime_delivery_recovery(**page)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return statements


def _seed_recovery_page(conn):
    _session(conn, "linked")
    _linked_waiting_successor(conn, "linked")
    _session(conn, "queued")
    _delivery(conn, "head", "queued")


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize("cursor,occupied", [(None, frozenset()), ("a", frozenset({"b", "c"}))])
def test_hfr_149_recovery_seeks_only_queued_and_open_owners(tmp_path, populated, cursor, occupied):
    """Explain the actual bound statements: literalizing them in the test hides index misses."""
    engine = _engine(tmp_path)
    if populated:
        with engine.begin() as conn:
            _seed_recovery_page(conn)
            for i in range(24):
                _session(conn, f"idle-{i}")
                tid = f"past-{i}"
                _claimed_turn(conn, "queued", tid, f"initial-{tid}")
                delivery_store.terminalize_turn(conn, tid, outcome="completed", settled_by="test", evidence_kind="test")
            conn.exec_driver_sql("ANALYZE")
    statements = _recovery_statements(engine, limit=5, occupied=occupied, cursor=cursor)
    with engine.connect() as conn:
        plans = {
            kind: "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
            for kind, (sql, params) in statements.items()
        }
    engine.dispose()

    assert delivery_store.TURN_OWNER_STATES == ("starting", "active")
    heads, turns = plans["open_head"], plans["turn_owner"]
    queued_keys = "state=? AND session_id>?" if cursor else "state=?"
    assert f"ix_message_deliveries_recovery_owner ({queued_keys})" in heads, heads
    assert "sqlite_autoindex_agent_sessions_1 (id=?)" in heads, heads
    assert "ix_message_deliveries_session_state (session_id=? AND state=?)" in heads, heads
    assert "uq_session_turns_live_session (session_id=?)" in heads, heads
    assert "uq_session_turns_live_session (session_id>?)" in turns, turns
    assert "uq_session_turns_waiting_successor (session_id>?)" in turns, turns
    assert "sqlite_autoindex_session_turns_1 (id=?)" in turns, turns
    assert "ix_session_turns_control_successor" in turns, turns
    fences = plans["delivery_fence"]
    assert "ix_message_deliveries_session_order (session_id>?)" in fences, fences
    assert "TEMP B-TREE" not in fences, fences
    for plan in plans.values():
        for forbidden in (
            "SCAN session_turns",
            "ix_turns_session_started",
            "ix_session_turns_session_created",
            "ix_session_turns_recovery_owner",
        ):
            assert forbidden not in plan, plan


def test_hfr_149_fence_states_satisfy_session_order_predicate() -> None:
    """Every FENCE_STATES entry must satisfy DELIVERY_SESSION_ORDER_PREDICATE.

    fence_candidates intersects DELIVERY_SESSION_ORDER_PREDICATE (to seek the
    partial index) with FENCE_STATES; a new fence state omitted from the
    predicate would be silently dropped.
    """
    fence_states = delivery_store.FENCE_STATES
    assert fence_states
    placeholders = ", ".join("(?)" for _ in fence_states)
    with closing(sqlite3.connect(":memory:")) as conn:
        matched = {
            row[0]
            for row in conn.execute(
                f"WITH message_deliveries(state) AS (VALUES {placeholders}) "
                f"SELECT state FROM message_deliveries "
                f"WHERE message_deliveries.{DELIVERY_SESSION_ORDER_PREDICATE}",
                fence_states,
            )
        }
    assert matched == set(fence_states), (
        "Every state in FENCE_STATES must satisfy DELIVERY_SESSION_ORDER_PREDICATE; "
        f"missing: {sorted(set(fence_states) - matched)}"
    )


def test_hfr_151_recovery_pages_filter_heads_and_turn_owners(tmp_path):
    engine = _engine(tmp_path)
    with engine.begin() as conn:
        for session in ("archived", "busy", "controlled", "head", "occupied", "waiting"):
            _session(conn, session)
            _delivery(conn, f"queued-{session}", session, now=NOW)
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == "archived").values(status="archived"))
        for session in ("busy", "controlled", "head"):
            _claimed_turn(conn, session, f"turn-{session}", f"initial-{session}")
        conn.execute(update(session_turns).where(session_turns.c.id == "turn-controlled").values(control_state="pending"))
        delivery_store.terminalize_turn(conn, "turn-head", outcome="completed", settled_by="test", evidence_kind="test")
        # Earlier than queued-head, tied on timestamp and inserted out of id order.
        for key in ("z2", "z1"):
            _delivery(conn, key, "head", now="2026-08-02T00:00:00+00:00")
        predecessor, successor, _ = _linked_waiting_successor(conn, "waiting")

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    first, more = manager.scan_runtime_delivery_recovery(limit=1, occupied=frozenset())
    assert more
    assert [(o.session_id, o.kind) for o in first] == [("controlled", "turn_owner")]
    rest, more = manager.scan_runtime_delivery_recovery(limit=5, cursor="controlled", occupied=frozenset({"occupied"}))
    assert not more
    assert [(o.kind, o.delivery_id) for o in rest] == [
        ("open_head", "z1"),
        ("turn_owner", "delivery-successor-waiting"),
    ]
    assert (rest[1].turn_id, rest[1].predecessor_turn_id) == (successor, predecessor)
    last, more = manager.scan_runtime_delivery_recovery(limit=5, cursor="head", occupied=frozenset({"waiting"}))
    assert not more
    assert [o.session_id for o in last] == ["occupied"]
    engine.dispose()


def _legacy_candidates(kind, *, limit, occupied, cursor):
    """Pre-optimization SQL, independent of the production projections and predicates."""
    delivery = """d.id AS delivery_id, d.state AS delivery_state, d.version AS delivery_version,
        d.current_attempt_id AS delivery_attempt_id, d.current_target_turn_id AS delivery_target_turn_id,
        d.current_expected_native_turn_id AS delivery_expected_native_turn_id"""
    if kind == "open_head":
        sid, order = "s.id", "d.submitted_at, d.id"
        sql = f"""SELECT s.id AS session_id, 'open_head' AS kind, {delivery}, d.delivery_history_json,
            NULL AS turn_id, NULL AS turn_state, NULL AS turn_version, NULL AS start_attempt_id, NULL AS native_turn_id
            FROM agent_sessions s JOIN message_deliveries d ON d.id = (
                SELECT id FROM message_deliveries WHERE session_id = s.id AND state = 'queued'
                ORDER BY submitted_at, id LIMIT 1)
            WHERE s.status = 'active' AND NOT EXISTS (
                SELECT id FROM session_turns WHERE session_id = s.id AND state IN (?, ?))"""
        params = ["starting", "active"]
    elif kind == "delivery_fence":
        sid, order = "d.session_id", "d.submitted_at, d.id"
        sql = f"""SELECT d.session_id, 'delivery_fence' AS kind, {delivery}, t.id AS turn_id, t.state AS turn_state,
            t.version AS turn_version, t.start_attempt_id, t.native_turn_id, d.submitted_at AS sort_at, 1 AS sort_kind
            FROM message_deliveries d LEFT JOIN session_turns t ON t.id = d.current_target_turn_id
            WHERE d.state IN (?, ?, ?, ?)"""
        params = ["reserved", "pending_steer", "steering", "reconciling_steer"]
    else:
        sid, order = "t.session_id", "t.created_at, t.id"
        sql = f"""SELECT t.session_id, 'turn_owner' AS kind, {delivery}, t.id AS turn_id, t.state AS turn_state,
            t.version AS turn_version, t.start_attempt_id, t.native_turn_id, p.id AS predecessor_turn_id,
            p.state AS predecessor_state, p.version AS predecessor_version, p.control_state AS predecessor_control_state,
            p.control_mode AS predecessor_control_mode, p.control_attempt_id AS predecessor_control_attempt_id,
            p.control_expected_native_turn_id AS predecessor_control_expected_native_turn_id,
            p.control_receipt_outcome AS predecessor_control_receipt_outcome,
            p.control_successor_delivery_id AS predecessor_successor_delivery_id,
            p.control_successor_turn_id AS predecessor_successor_turn_id,
            p.terminal_outcome AS predecessor_terminal_outcome, p.settled_by AS predecessor_settled_by,
            p.terminal_evidence_kind AS predecessor_terminal_evidence_kind,
            p.terminal_evidence_json AS predecessor_terminal_evidence_json, p.terminal_at AS predecessor_terminal_at,
            t.created_at AS sort_at, 0 AS sort_kind
            FROM session_turns t JOIN message_deliveries d ON d.id = t.initial_delivery_id
            LEFT JOIN session_turns p ON p.session_id = t.session_id AND p.control_successor_turn_id = t.id
                AND p.control_successor_delivery_id = d.id
            WHERE (t.state IN (?, ?) OR (t.state = ? AND t.control_state IN (?, ?, ?, ?)))"""
        params = ["waiting", "starting", "active", "pending", "interrupting", "waiting_terminal", "reconciling"]
    if cursor:
        sql += f" AND {sid} > ?"
        params.append(cursor)
    if occupied:
        sql += f" AND {sid} NOT IN ({','.join('?' for _ in occupied)})"
        params.extend(occupied)
    return f"{sql} ORDER BY {sid}, {order} LIMIT ?", (*params, max(1, limit) + 1)


def test_hfr_149_151_recovery_matches_legacy_candidate_rows(tmp_path):
    """Compare raw pages, including duplicates and the lookahead row hidden by the final merge."""
    rng = random.Random(149151)
    engine = _engine(tmp_path)
    sessions = [""] + [f"ses-{i:02}" for i in range(35)]
    controls = [None, "pending", "interrupting", "waiting_terminal", "reconciling", "refused", "settled"]
    with engine.begin() as conn:
        for i, sid in enumerate(sessions):
            _session(conn, sid)
            status = rng.choice(["active", "active", "archived", "stopped"])
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == sid).values(status=status))
            for j in range(rng.randint(2, 4)):
                tid = f"past-{sid}-{j}"
                _claimed_turn(conn, sid, tid, f"initial-{tid}")
                delivery_store.materialize_start_acceptance(conn, turn_id=tid, evidence={})
                delivery_store.terminalize_turn(conn, tid, outcome="completed", settled_by="test", evidence_kind="test")
                _delivery(conn, f"retired-{tid}", sid, state="retired")
            for j in range(rng.randrange(5)):
                _delivery(conn, f"queued-{sid}-{j}", sid, now=rng.choice([NOW, "2026-08-02T00:00:00+00:00"]))
            if i % 4 == 1:
                _linked_waiting_successor(conn, sid)
            elif i % 4 == 3:
                _delivery(conn, f"reserved-{sid}", sid, state="reserved")
            else:
                state = "starting" if i % 4 == 0 else "active"
                tid = f"live-{sid}"
                _claimed_turn(conn, sid, tid, f"initial-{tid}", state)
                conn.execute(
                    update(session_turns).where(session_turns.c.id == tid).values(control_state=controls[i % len(controls)])
                )
                if state == "active":
                    fence = ("pending_steer", "steering", "reconciling_steer")[i % 3]
                    _delivery(conn, f"fence-{sid}", sid)
                    deliveries = delivery_store.message_deliveries
                    conn.execute(update(deliveries).where(deliveries.c.id == f"fence-{sid}").values(
                        state=fence, current_target_turn_id=tid, current_attempt_id=f"attempt-{sid}",
                        current_attempt_kind="steer",
                        current_expected_native_turn_id=None if fence == "pending_steer" else f"native-{sid}",
                        current_receipt_outcome="unknown" if fence == "reconciling_steer" else None,
                    ))

    def compare(limit, cursor=None, occupied=frozenset()):
        page = dict(limit=limit, cursor=cursor, occupied=occupied)
        statements = _recovery_statements(engine, **page)
        with engine.connect() as conn:
            for kind in ("open_head", "turn_owner", "delivery_fence"):
                old = conn.exec_driver_sql(*_legacy_candidates(kind, **page))
                new = conn.exec_driver_sql(*statements[kind])
                assert list(new.keys()) == list(old.keys()), (kind, page)
                assert new.all() == old.all(), (kind, page)

    compare(100)
    for _ in range(32):
        compare(
            rng.choice([0, 1, 2, 5, 10]),
            rng.choice([None, *sessions]),
            frozenset(rng.sample(sessions, rng.randrange(9))),
        )
    # The current schema requires initial_delivery_id. Simulate a legacy NULL
    # in a connection-local copy: its live turn still blocks a queued head.
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TEMP TABLE session_turns AS SELECT * FROM main.session_turns")
        conn.exec_driver_sql("UPDATE temp.session_turns SET initial_delivery_id = NULL WHERE state = 'starting'")
    compare(100)
    engine.dispose()


def test_hfr_149_recovery_without_optional_indexes(tmp_path):
    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _seed_recovery_page(conn)
        _session(conn, "fenced")
        _delivery(conn, "reserved", "fenced", state="reserved")
    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    expected = manager.scan_runtime_delivery_recovery(limit=5, occupied=frozenset())
    assert [row.kind for row in expected[0]] == ["delivery_fence", "turn_owner", "open_head"]
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX uq_session_turns_live_session")
        conn.exec_driver_sql("DROP INDEX uq_session_turns_waiting_successor")
        conn.exec_driver_sql("DROP INDEX ix_message_deliveries_recovery_owner")
        conn.exec_driver_sql("DROP INDEX ix_message_deliveries_session_order")
    assert manager.scan_runtime_delivery_recovery(limit=5, occupied=frozenset()) == expected
    engine.dispose()


def test_hfr_151_session_scan_advances_with_a_bounded_keyset_cursor(
    tmp_path: Path,
) -> None:
    """HFR-151: Session recovery pages by its stable partition key."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        for index in range(1, 7):
            session_id = f"ses-{index}"
            _session(conn, session_id)
            _delivery(conn, f"delivery-{index}", session_id, state="reserved")

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    first, first_has_more = manager.scan_runtime_delivery_recovery(
        limit=4,
        occupied=frozenset(),
        cursor=None,
    )
    second, second_has_more = manager.scan_runtime_delivery_recovery(
        limit=4,
        occupied=frozenset(),
        cursor=first[-1].session_id,
    )

    assert [item.session_id for item in first] == [
        "ses-1",
        "ses-2",
        "ses-3",
        "ses-4",
    ]
    assert first_has_more
    assert [item.session_id for item in second] == ["ses-5", "ses-6"]
    assert not second_has_more
    engine.dispose()


@pytest.mark.anyio
async def test_hfr_134_hfr_149_waiting_recovery_freezes_terminal_winner(
    tmp_path: Path,
) -> None:
    """HFR-134/HFR-149: only a current terminal winner starts its exact successor."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-linked")
        predecessor_id, successor_id, successor_delivery_id = (
            _linked_waiting_successor(conn, "ses-linked")
        )
        _delivery(conn, "delivery-follower", "ses-linked")

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    manager._start_persisted_turn = AsyncMock(return_value=True)
    manager._run_pending_interrupt = AsyncMock(return_value=True)

    before_terminal, _ = manager.scan_runtime_delivery_recovery(
        limit=10,
        occupied=frozenset(),
    )
    observed_before_terminal = next(
        item for item in before_terminal if item.session_id == "ses-linked"
    )
    assert observed_before_terminal.turn_id == successor_id
    assert observed_before_terminal.predecessor_turn_id == predecessor_id
    assert observed_before_terminal.predecessor_state == "active"
    assert await manager.recover_runtime_delivery_observation(
        observed_before_terminal
    )
    manager._run_pending_interrupt.assert_awaited_once_with(
        "ses-linked",
        predecessor_id,
        expected_state="active",
        expected_version=observed_before_terminal.predecessor_version,
        expected_control_state="pending",
        expected_control_attempt_id="control-ses-linked",
        expected_native_turn_id=None,
        expected_successor_delivery_id=successor_delivery_id,
        expected_successor_turn_id=successor_id,
    )
    manager._start_persisted_turn.assert_not_awaited()
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, successor_id)["state"] == "waiting"

    with engine.begin() as conn:
        terminal = delivery_store.terminalize_turn(
            conn,
            predecessor_id,
            outcome="canceled",
            settled_by="test_terminal_winner",
            evidence_kind="test_terminal_winner",
            evidence={"winner": True},
        )
        assert terminal["changed"]
    after_terminal, _ = manager.scan_runtime_delivery_recovery(
        limit=10,
        occupied=frozenset(),
    )
    stale_terminal = next(
        item for item in after_terminal if item.session_id == "ses-linked"
    )
    assert stale_terminal.predecessor_state == "terminal"
    assert stale_terminal.predecessor_terminal_outcome == "canceled"
    with engine.begin() as conn:
        predecessor = delivery_store.get_turn(conn, predecessor_id)
        conn.execute(
            update(delivery_store.session_turns)
            .where(delivery_store.session_turns.c.id == predecessor_id)
            .values(version=int(predecessor["version"]) + 1)
        )
    assert not await manager.recover_runtime_delivery_observation(stale_terminal)
    manager._start_persisted_turn.assert_not_awaited()

    current_rows, _ = manager.scan_runtime_delivery_recovery(
        limit=10,
        occupied=frozenset(),
    )
    current = next(item for item in current_rows if item.session_id == "ses-linked")
    assert await manager.recover_runtime_delivery_observation(current)
    with engine.connect() as conn:
        successor = delivery_store.get_turn(conn, successor_id)
        successor_delivery = delivery_store.get_delivery(conn, successor_delivery_id)
        follower = delivery_store.get_delivery(conn, "delivery-follower")
    assert successor["state"] == "starting"
    assert successor_delivery["state"] == "claimed"
    assert follower["state"] == "queued"
    manager._start_persisted_turn.assert_awaited_once_with(
        successor_id,
        expected_start_attempt_id=successor["start_attempt_id"],
    )
    assert not await manager.recover_runtime_delivery_observation(current)
    assert manager._start_persisted_turn.await_count == 1
    engine.dispose()


@pytest.mark.anyio
async def test_hfr_149_periodic_requests_lane_requeues_only_pre_execution_claim(
    tmp_path: Path,
) -> None:
    """HFR-149: PR3 periodically recovers only fallback claims before PID start."""
    db_path = tmp_path / "fallback.sqlite"
    store = SQLiteBackgroundTaskStore(db_path)
    try:
        store.enqueue_run(
            {
                "id": "run-pre-execution",
                "run_type": "scheduled",
                "status": "processing",
                "agent_name": "codex",
                "agent_backend": "codex",
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
        store.enqueue_run(
            {
                "id": "run-started",
                "run_type": "scheduled",
                "status": "running",
                "agent_name": "codex",
                "agent_backend": "codex",
                "pid": 321,
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
        store.enqueue_run(
            {
                "id": "run-unknown-type",
                "run_type": "unknown_execution",
                "status": "running",
                "agent_name": "codex",
                "agent_backend": "codex",
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
        supervisor = RuntimeWorkSupervisor(
            reconcile_interval=0.01,
            lane_capacity=1,
        )
        processed = asyncio.Event()

        class _ObservedFallbackRequestRecoveryHandler(
            FallbackRequestRecoveryHandler
        ):
            async def process(self, item):
                result = await super().process(item)
                processed.set()
                return result

        supervisor.register(
            RuntimeWorkLane.REQUESTS,
            _ObservedFallbackRequestRecoveryHandler(store),
        )
        await supervisor.activate()
        await asyncio.wait_for(processed.wait(), timeout=1)
        await supervisor.stop()

        with store.engine.connect() as conn:
            rows = {
                row["id"]: dict(row)
                for row in conn.execute(
                    select(agent_runs).where(
                        agent_runs.c.id.in_(
                            (
                                "run-pre-execution",
                                "run-started",
                                "run-unknown-type",
                            )
                        )
                    )
                ).mappings()
            }
        assert rows["run-pre-execution"]["status"] == "queued"
        assert rows["run-pre-execution"]["pid"] is None
        assert rows["run-started"]["status"] == "running"
        assert rows["run-started"]["pid"] == 321
        assert rows["run-unknown-type"]["status"] == "running"
        assert rows["run-unknown-type"]["pid"] is None
    finally:
        store.close()


@pytest.mark.anyio
async def test_hfr_149_fallback_recovery_preserves_the_live_service_claim(
    tmp_path: Path,
) -> None:
    """HFR-149: rolling refresh cannot requeue the loop-owned active claim."""

    store = SQLiteBackgroundTaskStore(tmp_path / "live-claim.sqlite")
    live_claims = frozenset({"run-live"})
    try:
        store.enqueue_run(
            {
                "id": "run-live",
                "run_type": "scheduled",
                "status": "running",
                "agent_name": "codex",
                "agent_backend": "codex",
                "pid": None,
                "created_at": NOW,
                "updated_at": NOW,
            }
        )
        handler = FallbackRequestRecoveryHandler(
            store,
            live_claims=lambda: live_claims,
        )

        hidden, has_more = handler.scan(
            limit=10,
            occupied=frozenset(),
        )
        assert hidden == []
        assert has_more is False
        assert store.get_run("run-live")["status"] == "running"

        live_claims = frozenset()
        visible, has_more = handler.scan(
            limit=10,
            occupied=frozenset(),
        )
        assert [item.partition_key for item in visible] == ["run-live"]
        assert has_more is False
        assert await handler.process(visible[0])
        assert store.get_run("run-live")["status"] == "queued"
    finally:
        store.close()


@pytest.mark.anyio
async def test_fallback_recovery_write_runs_off_the_controller_loop() -> None:
    loop_thread = threading.get_ident()
    worker_threads: list[int] = []

    class _Store:
        @staticmethod
        def recover_claimed_pre_execution_run(**_kwargs) -> bool:
            worker_threads.append(threading.get_ident())
            return True

    handler = FallbackRequestRecoveryHandler(_Store())
    item = RuntimeWorkItem(
        "run-1",
        {
            "id": "run-1",
            "status": "running",
            "updated_at": NOW,
        },
    )

    assert await handler.process(item)
    assert worker_threads and worker_threads[0] != loop_thread


def test_hfr_151_fallback_scan_advances_with_a_bounded_keyset_cursor(
    tmp_path: Path,
) -> None:
    """HFR-151: fallback recovery pages by its stable partition key."""

    store = SQLiteBackgroundTaskStore(tmp_path / "fallback-cursor.sqlite")
    try:
        for index in range(1, 7):
            store.enqueue_run(
                {
                    "id": f"run-{index}",
                    "run_type": "scheduled",
                    "status": "processing",
                    "agent_name": "codex",
                    "agent_backend": "codex",
                    "created_at": NOW,
                    "updated_at": NOW,
                }
            )

        first, first_has_more = store.scan_claimed_pre_execution_runs(
            limit=4,
            occupied=frozenset(),
            cursor=None,
        )
        second, second_has_more = store.scan_claimed_pre_execution_runs(
            limit=4,
            occupied=frozenset(),
            cursor=str(first[-1]["id"]),
        )

        assert [row["id"] for row in first] == [
            "run-1",
            "run-2",
            "run-3",
            "run-4",
        ]
        assert first_has_more
        assert [row["id"] for row in second] == ["run-5", "run-6"]
        assert not second_has_more
    finally:
        store.close()


@pytest.mark.anyio
async def test_cancel_settles_durable_owner_when_runtime_is_gone(tmp_path: Path) -> None:
    """Stop must terminalize a durable owner after the in-memory poll is gone."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-zombie", backend="opencode")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses-zombie")
            .values(agent_status="running")
        )
        _delivery(conn, "delivery-zombie", "ses-zombie")
        delivery_store.insert_turn(
            conn,
            turn_id="trn-zombie",
            session_id="ses-zombie",
            initial_delivery_id="delivery-zombie",
            state="active",
            backend="opencode",
            dispatch_text="stuck",
        )
        conn.execute(
            update(delivery_store.message_deliveries)
            .where(delivery_store.message_deliveries.c.id == "delivery-zombie")
            .values(
                state="claimed",
                turn_id="trn-zombie",
                turn_role="initial",
                turn_position=0,
            )
        )

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    with patch("core.inbox_events.bus.publish") as publish:
        result = await manager.cancel("ses-zombie")

    assert result["ok"] is True
    assert result["status"] == "stale_released"
    assert result["reason"] == "runtime_gone"
    assert ("turn.end", {"session_id": "ses-zombie", "turn_id": "trn-zombie"}) in [
        call.args for call in publish.call_args_list
    ]
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, "trn-zombie")
        session = conn.execute(
            select(agent_sessions).where(agent_sessions.c.id == "ses-zombie")
        ).mappings().one()
    assert turn is not None
    assert turn["state"] == "terminal"
    assert turn["terminal_outcome"] == "canceled"
    assert turn["settled_by"] == "stopped"
    assert turn["terminal_evidence_kind"] == "runtime_gone"
    assert session["agent_status"] != "running"


@pytest.mark.anyio
async def test_cancel_keeps_live_memory_task_on_interrupt_path(tmp_path: Path) -> None:
    """A still-running in-memory task must not skip to runtime-gone settlement."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-live", backend="opencode")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses-live")
            .values(agent_status="running")
        )
        _delivery(conn, "delivery-live", "ses-live")
        delivery_store.insert_turn(
            conn,
            turn_id="trn-live",
            session_id="ses-live",
            initial_delivery_id="delivery-live",
            state="active",
            backend="opencode",
            dispatch_text="live",
        )

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    seen = {}

    async def _deliver(request, *, context=None):
        seen["priority"] = request.priority
        seen["turn_id"] = request.expected_turn_id
        return SimpleNamespace(state="waiting_terminal", reason=None)

    manager.deliver = _deliver
    manager.in_flight["ses-live"] = SimpleNamespace(
        task=SimpleNamespace(done=lambda: False),
        context=SimpleNamespace(),
    )
    result = await manager.cancel("ses-live")

    assert result == {
        "ok": True,
        "session_id": "ses-live",
        "status": "cancel_requested",
    }
    assert seen == {"priority": "p0", "turn_id": "trn-live"}
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, "trn-live")
        session = conn.execute(
            select(agent_sessions).where(agent_sessions.c.id == "ses-live")
        ).mappings().one()
    assert turn["state"] == "active"
    assert session["agent_status"] == "running"


@pytest.mark.anyio
async def test_cancel_keeps_restored_native_runtime_on_interrupt_path(
    tmp_path: Path,
) -> None:
    """A restored native poll is live even when in_flight is empty."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-restored", backend="opencode")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses-restored")
            .values(agent_status="running")
        )
        _delivery(conn, "delivery-restored", "ses-restored")
        delivery_store.insert_turn(
            conn,
            turn_id="trn-restored",
            session_id="ses-restored",
            initial_delivery_id="delivery-restored",
            state="active",
            backend="opencode",
            dispatch_text="restored",
        )

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    manager._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        "opencode:native-restored:1",
    )
    seen = {}

    async def _deliver(request, *, context=None):
        seen["priority"] = request.priority
        seen["turn_id"] = request.expected_turn_id
        return SimpleNamespace(state="waiting_terminal", reason=None)

    manager.deliver = _deliver
    result = await manager.cancel("ses-restored")

    assert result == {
        "ok": True,
        "session_id": "ses-restored",
        "status": "cancel_requested",
    }
    assert seen == {"priority": "p0", "turn_id": "trn-restored"}
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, "trn-restored")
        session = conn.execute(
            select(agent_sessions).where(agent_sessions.c.id == "ses-restored")
        ).mappings().one()
    assert turn["state"] == "active"
    assert session["agent_status"] == "running"


@pytest.mark.anyio
async def test_cancel_resumes_queued_successor_after_runtime_gone(
    tmp_path: Path,
) -> None:
    """Settling a leftover owner must start the next claimed successor."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-queue", backend="opencode")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses-queue")
            .values(agent_status="running")
        )
        _delivery(conn, "delivery-owner", "ses-queue")
        delivery_store.insert_turn(
            conn,
            turn_id="trn-owner",
            session_id="ses-queue",
            initial_delivery_id="delivery-owner",
            state="active",
            backend="opencode",
            dispatch_text="owner",
        )

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    started: list[str] = []
    resumed: list[str] = []

    async def _terminalize(turn_id: str, *_args, **_kwargs):
        assert turn_id == "trn-owner"
        return {"changed": True, "successor_turn_id": "trn-successor"}

    async def _start(turn_id: str, **_kwargs) -> bool:
        started.append(turn_id)
        return True

    async def _resume(session_id: str) -> None:
        resumed.append(session_id)

    manager._terminalize_durable_turn_async = _terminalize
    manager._start_persisted_turn = _start
    manager._resume_post_terminal = _resume
    result = await manager.cancel("ses-queue")

    assert result["ok"] is True
    assert result["status"] == "stale_released"
    assert result["reason"] == "runtime_gone"
    assert started == ["trn-successor"]
    assert resumed == []


@pytest.mark.anyio
async def test_cancel_settles_unaccepted_starting_owner_when_runtime_is_gone(
    tmp_path: Path,
) -> None:
    """A leftover starting owner must settle as not_written, not hang in P0."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-starting", backend="opencode")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses-starting")
            .values(agent_status="running")
        )
        _delivery(conn, "delivery-starting", "ses-starting")
        queued = delivery_store.get_delivery(conn, "delivery-starting")
        delivery_store.claim_start_batch(
            conn,
            turn_id="trn-starting",
            session_id="ses-starting",
            backend="opencode",
            deliveries=[queued],
            dispatch_text="starting",
            attempt_id="attempt-starting",
        )

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    with patch("core.inbox_events.bus.publish"):
        result = await manager.cancel("ses-starting")

    assert result["ok"] is True
    assert result["status"] == "stale_released"
    assert result["reason"] == "runtime_gone"
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, "trn-starting")
        delivery = delivery_store.get_delivery(conn, "delivery-starting")
        session = conn.execute(
            select(agent_sessions).where(agent_sessions.c.id == "ses-starting")
        ).mappings().one()
    assert turn["state"] == "terminal"
    assert turn["terminal_outcome"] == "not_written"
    assert turn["settled_by"] == "stopped"
    assert turn["terminal_evidence_kind"] == "runtime_gone"
    # A controller without a runtime cannot hydrate the successor. The
    # person's original input must still be visible after that failed start.
    assert delivery["state"] == "queued"
    assert session["agent_status"] != "running"


@pytest.mark.anyio
async def test_cancel_abandons_unknown_start_without_replaying(
    tmp_path: Path,
) -> None:
    """An unknown start may already have written; Stop must not replay it."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-unknown", backend="opencode")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses-unknown")
            .values(agent_status="running")
        )
        _delivery(conn, "delivery-unknown", "ses-unknown")
        queued = delivery_store.get_delivery(conn, "delivery-unknown")
        delivery_store.claim_start_batch(
            conn,
            turn_id="trn-unknown",
            session_id="ses-unknown",
            backend="opencode",
            deliveries=[queued],
            dispatch_text="unknown",
            attempt_id="attempt-unknown",
        )
        turn = delivery_store.get_turn(conn, "trn-unknown")
        assert turn is not None
        assert delivery_store.mark_start_unknown(
            conn,
            "trn-unknown",
            expected_version=int(turn["version"]),
            receipt={"reason": "native_start_acceptance_unproven"},
        )

    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    started: list[str] = []

    async def _start(turn_id: str, **_kwargs) -> bool:
        started.append(turn_id)
        return True

    manager._start_persisted_turn = _start
    with patch("core.inbox_events.bus.publish") as publish:
        result = await manager.cancel("ses-unknown")
    publish.assert_any_call("queue.updated", {"session_id": "ses-unknown"})

    assert result["ok"] is True
    assert result["status"] == "stale_released"
    assert result["reason"] == "runtime_gone"
    assert started == []
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, "trn-unknown")
        delivery = delivery_store.get_delivery(conn, "delivery-unknown")
        successors = list(
            conn.execute(
                select(session_turns.c.id).where(
                    session_turns.c.session_id == "ses-unknown",
                    session_turns.c.id != "trn-unknown",
                )
            ).scalars()
        )
    assert turn["state"] == "terminal"
    assert turn["terminal_outcome"] == "failed"
    assert turn["settled_by"] == "stopped"
    assert turn["terminal_evidence_kind"] == "runtime_gone"
    assert delivery["state"] == "retired"
    assert successors == []
    with engine.begin() as conn:
        [notice] = delivery_store.list_queued(conn, "ses-unknown", include_steering=True)
        assert notice["id"] == "delivery-unknown" and notice["unconfirmed"]
        assert delivery_store.dismiss_unconfirmed_steer(conn, delivery)
        assert not delivery_store.list_queued(conn, "ses-unknown", include_steering=True)


def _held_for_explicit_retry(conn, delivery_id: str) -> None:
    """The durable hold a third pre-write start failure leaves: queued until its owner retries it."""

    history = {
        "events": [
            {"kind": "start", "outcome": "claimed", "attempt_id": "atm-held", "position": 0, "turn_id": "turn-held"},
            {
                "kind": "start",
                "outcome": "not_written",
                "attempt_id": None,
                "turn_id": None,
                "receipt": {
                    "kind": "definitive_prewrite_failure",
                    "reason": "no_terminal_result",
                    "requires_explicit_retry": True,
                },
            },
        ]
    }
    conn.execute(
        update(delivery_store.message_deliveries)
        .where(delivery_store.message_deliveries.c.id == delivery_id)
        .values(delivery_history_json=json.dumps(history))
    )


@pytest.mark.anyio
async def test_exhausted_delivery_page_sleeps_but_retains_a_wake_at_capacity(tmp_path):
    """Completion alone isn't new work; a queue hint during admission is."""
    engine = _engine(tmp_path)
    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    entered, release = asyncio.Event(), asyncio.Event()
    scans, started = [], []

    class Handler(SessionDeliveryRecoveryHandler):
        def scan(self, **kw):
            scans.append(kw["cursor"])
            return super().scan(**kw)

        async def process(self, item):
            started.append(item.partition_key)
            entered.set()
            await release.wait()
            with engine.begin() as conn:
                conn.exec_driver_sql("UPDATE message_deliveries SET state='retired' WHERE session_id=?", (item.partition_key,))
            return True

    with engine.begin() as conn:
        _session(conn, "b")
        _delivery(conn, "b1", "b")
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600, lane_capacity=1)
    lane = RuntimeWorkLane.SESSION_DELIVERIES
    supervisor.register(lane, Handler(manager))
    try:
        await supervisor.activate()
        await asyncio.wait_for(entered.wait(), 2)
        with engine.begin() as conn:
            _session(conn, "a")
            _delivery(conn, "a1", "a")
        supervisor.notify(lane)
        await asyncio.sleep(0)
        release.set()
        reg = supervisor._registrations[lane]
        async def idle():
            while reg.workers or reg.scan_started_at is not None or reg.event.is_set():
                await asyncio.sleep(0.001)

        await asyncio.wait_for(idle(), 2)
        assert started == ["b", "a"]
        assert scans == [None, None]
    finally:
        release.set()
        await supervisor.stop()
        engine.dispose()


def test_parked_input_alone_does_not_start_a_retry_timer(tmp_path):
    """A parked carry isn't a failed claim. Fresh input must still pass it immediately."""
    engine = _engine(tmp_path)
    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    lane = SessionDeliveryRecoveryHandler(manager)
    try:
        with engine.begin() as conn:
            _session(conn, "parked")
            _delivery(conn, "carry", "parked", now=NOW)
            event = {"kind": delivery_store.TURN_CARRY_HISTORY_KIND, "wait_for_input": True}
            conn.exec_driver_sql("UPDATE message_deliveries SET delivery_history_json=? WHERE id='carry'",
                                 (json.dumps({"events": [event]}),))
        assert lane.scan(limit=1, occupied=frozenset()) == ([], False)
        with engine.begin() as conn:
            _delivery(conn, "fresh", "parked", now="2026-08-04")
        [item], more = lane.scan(limit=1, occupied=frozenset())
        assert not more and not item.cursor_only and item.observation.delivery_id == "fresh"
    finally:
        engine.dispose()


def test_held_person_does_not_pin_an_unobservable_older_outage_head(tmp_path):
    """A route must not wait on work hidden by the Session's P1 retry hold."""
    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses_main")
        _delivery(conn, "a-older", "ses_main", now="2026-01-01T00:00:00Z")
        _delivery(conn, "b-person", "ses_main", now="2026-01-01T00:00:01Z")
        table = delivery_store.message_deliveries
        conn.execute(update(table).where(table.c.id == "b-person").values(priority="p1"))
        _held_for_explicit_retry(conn, "b-person")
        older = delivery_store.get_delivery(conn, "a-older")
        assert not delivery_store.is_session_outage_head(conn, older)
        assert delivery_store.outage_hold_needs_external_input(conn, older)
    engine.dispose()


@pytest.mark.anyio
async def test_a_head_held_for_explicit_retry_is_left_to_its_owner(tmp_path: Path, monkeypatch) -> None:
    """A queued head that only its owner's explicit retry can start is not recovery work.

    On a real host one such head was re-entered about once a second for hours:
    each scan reported it as an open head, the drain took SQLite's writer on the
    controller loop, the claim refused it, and the lane backed off one second
    and scanned it again -- 9967 writes in 3h10m.
    """

    import core.session_turns as session_turns_module

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-held")
        _delivery(conn, "delivery-held", "ses-held")
        _held_for_explicit_retry(conn, "delivery-held")
    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    writer_reservations: list[str] = []
    real_reserve = session_turns_module.reserve_write_lock
    monkeypatch.setattr(
        session_turns_module,
        "reserve_write_lock",
        lambda conn: writer_reservations.append("drain") or real_reserve(conn),
    )
    processed: list[str] = []

    class _ObservedHandler(SessionDeliveryRecoveryHandler):
        async def process(self, item):
            processed.append(item.partition_key)
            return await super().process(item)

    supervisor = RuntimeWorkSupervisor(reconcile_interval=0.01, lane_capacity=1, retry_backoff=0.01)
    supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, _ObservedHandler(manager))
    await supervisor.activate()
    await asyncio.sleep(0.5)
    await supervisor.stop()

    assert processed == []
    assert writer_reservations == []
    # A drain asked directly, as at a Turn end, answers from a read too.
    assert await manager.drain_delivery_queue("ses-held") is False
    assert writer_reservations == []
    with engine.connect() as conn:
        assert delivery_store.get_delivery(conn, "delivery-held")["state"] == "queued"
    engine.dispose()


@pytest.mark.anyio
async def test_a_held_head_on_the_last_page_leaves_the_next_wake_a_full_scan(tmp_path: Path) -> None:
    """A wake for a Session that sorts before a held head still finds its recovery work."""

    engine = _engine(tmp_path)
    with engine.begin() as conn:
        _session(conn, "ses-z-held")
        _delivery(conn, "delivery-held", "ses-z-held")
        _held_for_explicit_retry(conn, "delivery-held")
    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine
    scanned = asyncio.Event()
    processed: list[str] = []
    recovered = asyncio.Event()

    class _ObservedHandler(SessionDeliveryRecoveryHandler):
        def scan(self, **kwargs):
            result = super().scan(**kwargs)
            scanned.set()
            return result

        async def process(self, item):
            processed.append(item.partition_key)
            recovered.set()
            return True

    # Only a wake can scan: reconciliation is too far away to help.
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600, lane_capacity=1)
    supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, _ObservedHandler(manager))
    await supervisor.activate()
    await asyncio.wait_for(scanned.wait(), timeout=1)
    await asyncio.sleep(0.05)
    with engine.begin() as conn:
        _session(conn, "ses-a")
        _delivery(conn, "delivery-a", "ses-a")
    supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES)
    try:
        await asyncio.wait_for(recovered.wait(), timeout=1)
    finally:
        await supervisor.stop()
        engine.dispose()

    assert processed == ["ses-a"]


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_for", ["a model", "a provider"])
@pytest.mark.parametrize("beside", ["nothing", "the clock", "hints"])
async def test_many_waiting_chats_all_go_wherever_the_first_of_them_stands(monkeypatch, waits_for, beside):
    """HFR-518: seen with 150 chats: each look at one that could not go yet sent the lane back to its beginning, and so did
    the next deadline. Past about seventy it never reached the chat whose turn it was, and everybody stood still for good."""
    import asyncio
    from types import SimpleNamespace

    from core import runtime_recovery
    from core.runtime_recovery import SessionDeliveryRecoveryHandler
    from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor

    monkeypatch.setattr(runtime_recovery, "OUTAGE_RECHECK_SECONDS", 0.05)  # Shorter than one pass over all of them.
    chats = [f"chat-{n:03d}" for n in range(150)]
    waiting, went, everybody = set(chats), [], asyncio.Event()

    class Manager:
        controller, behind_in_turn = SimpleNamespace(), set()

        def scan_runtime_delivery_recovery(self, *, limit, occupied, cursor=None, deferred_outage_ids=frozenset()):
            rows = [
                SimpleNamespace(
                    session_id=chat, delivery_id=f"msg-{chat}", awaits_input=False, awaits_explicit_retry=waits_for == "a model",
                    waits_for_a_model=waits_for == "a model", outage_route=None if waits_for == "a model" else ("vibey", "m"),
                )
                for chat in chats if chat in waiting and chat not in occupied and (cursor is None or chat > cursor)
            ]
            return rows[:limit], len(rows) > limit

        async def _look(self, observation):
            await asyncio.sleep(0.001)
            if not went and observation.session_id != chats[-1]:  # Its success lets the others go, and it stands last.
                return False
            waiting.remove(observation.session_id)
            went.append(observation.session_id)
            if not waiting:
                everybody.set()
            return True

        release_to_its_model = recover_outage_head = _look

    manager = Manager()
    supervisor = manager.controller.runtime_work_supervisor = RuntimeWorkSupervisor(
        **({"reconcile_interval": 0.02} if beside == "the clock" else {}))  # More often than one pass over all of them takes.
    supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, SessionDeliveryRecoveryHandler(manager))

    async def somebody_goes_on_writing():
        while True:
            supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
            await asyncio.sleep(0.02)

    await supervisor.activate()
    hints = asyncio.create_task(somebody_goes_on_writing()) if beside == "hints" else None
    try:
        await asyncio.wait_for(everybody.wait(), 20)
    finally:
        if hints is not None:
            hints.cancel()
        await supervisor.stop()
    assert went[0] == chats[-1] and sorted(went) == chats
