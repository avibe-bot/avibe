"""Bounded Vibey T3 recovery over the real Message/Delivery boundary.

The regression this owns is the second-head finding in PR #2689: accepted hidden
Vibey retry Deliveries remain null-context forever, so a Python-side filter made
every recovery pass scan retry history and hydrate attachments/Deliveries before
throwing those rows away.  The owning query must exclude the trusted control
shape and use the partial index, while ordinary and forged-marker inputs remain
recoverable.
"""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path
from typing import Any, Callable

import pytest
from tests.migration_helpers import downgrade_legacy_schema
from sqlalchemy import event

from modules.agents.vibey import VibeyAgent
from storage import message_deliveries
from storage.db import create_sqlite_engine
from storage.migrations import alembic_config, run_migrations
from storage.models import agent_sessions
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE

pytestmark = pytest.mark.no_sqlite_template

_NOW = "2026-10-16T00:00:00.000000Z"
_SESSION = "ses_recovery"
_MIGRATION = importlib.import_module(
    "storage.alembic.versions.20261016_0067_vibey_recovery_input_index"
)


def _insert_session(conn, session_id: str) -> None:
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            agent_backend="vibey",
            agent_variant="vibey",
            session_anchor=session_id,
            workdir="/tmp",
            native_session_id=session_id,
            status="active",
            visibility="foreground",
            pinned=0,
            agent_status="idle",
            metadata_json="{}",
            created_at=_NOW,
            updated_at=_NOW,
            last_active_at=_NOW,
        )
    )


def _accepted_input(
    engine,
    session_id: str,
    ordinal: int,
    *,
    author: str,
    source: str,
    message_type: str,
    text: str | None,
    metadata: dict[str, Any] | None = None,
    backend: str = "vibey",
) -> tuple[str, str]:
    delivery_id = f"dlv_recovery_{session_id}_{ordinal}"
    turn_id = f"turn_recovery_{session_id}_{ordinal}"
    dispatch_text = text or ""
    with engine.begin() as conn:
        delivery = message_deliveries.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id=session_id,
            priority="p3",
            state="reserved",
            snapshot=message_deliveries.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author=author,
                source=source,
                message_type=message_type,
                text=text,
                metadata=metadata,
            ),
            dispatch_text=dispatch_text,
            now=_NOW,
        )
        claimed = message_deliveries.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id=session_id,
            backend=backend,
            deliveries=[delivery],
            dispatch_text=dispatch_text,
        )
        started = message_deliveries.bind_native_start(
            conn,
            turn_id=turn_id,
            expected_version=int(claimed["turn"]["version"]),
            runtime_key="test",
            runtime_turn_id=turn_id,
            native_turn_id=f"vibey:test:{turn_id}",
        )
        assert started is not None
        message_deliveries.materialize_start_acceptance(
            conn,
            turn_id=turn_id,
            evidence={"kind": "test"},
        )
        message_deliveries.terminalize_turn(
            conn,
            turn_id,
            outcome="completed",
            settled_by="test",
            evidence_kind="test",
        )
    return delivery_id, turn_id


@pytest.fixture
def recovery_engine(tmp_path: Path):
    db_path = tmp_path / "vibe.sqlite"
    run_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    with engine.begin() as conn:
        _insert_session(conn, _SESSION)
    try:
        yield engine
    finally:
        engine.dispose()


def _agent(engine) -> VibeyAgent:
    agent = object.__new__(VibeyAgent)
    agent._engine = engine
    return agent


def _recovery_query_plan(
    engine,
    operation: Callable[[], Any],
) -> str:
    statements: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if "message_deliveries" in statement.lower() and "context_seq is null" in statement.lower():
            statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        operation()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements, "the recovery operation did not issue its Message query"
    statement, parameters = statements[-1]
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(
            f"EXPLAIN QUERY PLAN {statement}", parameters
        ).all()
    return " ".join(str(row[3]) for row in rows)


def test_migration_round_trip_owns_the_recovery_index(tmp_path: Path, historical_parent_graph) -> None:
    db_path = tmp_path / "vibe.sqlite"
    run_migrations(db_path, revision=_MIGRATION.down_revision)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "select name from sqlite_master where type = 'index' and name = ?",
            (_MIGRATION._INDEX,),
        ).fetchone() is None
        assert conn.execute(
            "select name from sqlite_master where type = 'index' and name = ?", (_MIGRATION._DELIVERY_INDEX,)
        ).fetchone() is None

    run_migrations(db_path)
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "select sql from sqlite_master where type = 'index' and name = ?",
            (_MIGRATION._INDEX,),
        ).fetchone()
        assert row is not None
        assert row[0].lower() == _MIGRATION.CREATE_INDEX_SQL.lower()
        assert [item[2] for item in conn.execute(f"pragma index_info({_MIGRATION._INDEX})")] == [
            "context_seq",
            "session_id",
            "id",
        ]
        assert [item[2] for item in conn.execute(f"pragma index_info({_MIGRATION._DELIVERY_INDEX})")] == ["message_id"]

    downgrade_legacy_schema(alembic_config(db_path), _MIGRATION.down_revision)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "select name from sqlite_master where type = 'index' and name = ?",
            (_MIGRATION._INDEX,),
        ).fetchone() is None
        assert conn.execute(
            "select name from sqlite_master where type = 'index' and name = ?", (_MIGRATION._DELIVERY_INDEX,)
        ).fetchone() is None


def test_recovery_excludes_hidden_history_before_delivery_and_attachment_hydration(
    recovery_engine, monkeypatch
) -> None:
    hidden_ids = {
        _accepted_input(
            recovery_engine,
            _SESSION,
            ordinal,
            author="harness",
            source="harness",
            message_type="agent_initiated",
            text=None,
            metadata={"vibey_resume": True, "retry_notice_id": f"notice-{ordinal}"},
        )[0]
        for ordinal in range(300)
    }
    real_id, _ = _accepted_input(
        recovery_engine,
        _SESSION,
        1000,
        author="harness",
        source="harness",
        message_type="agent_initiated",
        text="continue the real agent-initiated input",
        metadata={"origin": "watch"},
    )
    forged_id, _ = _accepted_input(
        recovery_engine,
        _SESSION,
        1001,
        author="user",
        source="user",
        message_type="user",
        text="a user message carrying a forged marker",
        metadata={"vibey_resume": True},
    )
    missing = object()
    negative_ids = []
    for ordinal, marker in enumerate((1, 1.0, "true", None, False, missing), start=1100):
        metadata = {} if marker is missing else {"vibey_resume": marker}
        negative_ids.append(
            _accepted_input(
                recovery_engine,
                _SESSION,
                ordinal,
                author="harness",
                source="harness",
                message_type="agent_initiated",
                text=f"marker negative {ordinal}",
                metadata=metadata,
            )[0]
        )
    null_source_id, _ = _accepted_input(
        recovery_engine,
        _SESSION,
        1200,
        author="harness",
        source=None,
        message_type="agent_initiated",
        text="null source is an ordinary input",
        metadata={"vibey_resume": True},
    )

    delivery_lookups: list[str] = []
    attachment_lookups: list[str] = []
    original_get_delivery = message_deliveries.get_delivery
    monkeypatch.setattr(
        message_deliveries,
        "get_delivery",
        lambda conn, delivery_id: (
            delivery_lookups.append(str(delivery_id))
            or original_get_delivery(conn, delivery_id)
        ),
    )
    import core.workbench_media as workbench_media

    original_resolve = workbench_media.resolve_delivery_attachments
    monkeypatch.setattr(
        workbench_media,
        "resolve_delivery_attachments",
        lambda conn, delivery, attachments: (
            attachment_lookups.append(delivery["id"])
            or original_resolve(conn, delivery, attachments)
        ),
    )

    agent = _agent(recovery_engine)
    inputs = agent._unconsumed_inputs(_SESSION)

    visible_ids = {real_id, forged_id, *negative_ids, null_source_id}
    assert {row[0] for row in inputs} == visible_ids
    for lookups in (delivery_lookups, attachment_lookups):
        assert hidden_ids.isdisjoint(lookups)
        assert set(lookups) == visible_ids
        assert len(lookups) == 9
    delivery_lookups.clear()
    attachment_lookups.clear()
    assert agent._sessions_with_unconsumed_inputs() == [_SESSION]
    assert delivery_lookups == []
    assert attachment_lookups == []


def test_global_recovery_seeks_only_vibey_sessions(recovery_engine):
    agent = _agent(recovery_engine)
    ordinary = dict(author="user", source="user", message_type="user", text="pending")
    with recovery_engine.begin() as conn:
        for i in range(80):
            _insert_session(conn, f"other-{i}")
    for i in range(80):
        _accepted_input(recovery_engine, f"other-{i}", i, backend="claude", **ordinary)
    _accepted_input(recovery_engine, _SESSION, 100, **ordinary)
    _accepted_input(recovery_engine, "other-1", 101, **ordinary)
    # Two adjacent matches followed by a gap of other backends. A strict
    # owner seek would skip the second match at the input's exact key.
    _accepted_input(recovery_engine, "other-10", 102, **ordinary)
    # A mixed Session is not a match on its own. Its many pending inputs
    # belong to a different backend, and its only Vibey input was consumed.
    from storage.models import messages

    consumed, _ = _accepted_input(recovery_engine, "other-2", 103, **ordinary)
    with recovery_engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == consumed).values(context_seq=1))
    for i in range(104, 124):
        _accepted_input(recovery_engine, "other-2", i, backend="claude", **ordinary)
    for i in range(124, 128):
        _accepted_input(recovery_engine, "other-1", i, backend="claude", **ordinary)
    for analyzed in (False, True):
        if analyzed:
            with recovery_engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE")
        assert agent._sessions_with_unconsumed_inputs() == sorted([_SESSION, "other-1", "other-10"])
        plan = _recovery_query_plan(recovery_engine, agent._sessions_with_unconsumed_inputs)
        assert "SEARCH session_turns USING COVERING INDEX ix_session_turns_recovery_owner (backend=?)" in plan, plan
        assert "ix_messages_vibey_recovery_input (context_seq=? AND session_id>?)" in plan, plan
        assert "ix_messages_vibey_recovery_input (context_seq=? AND session_id=?)" in plan, plan
        # Match the two sets of Delivery identities without fetching wide
        # Delivery or Turn table rows for every other-backend input.
        assert "COVERING INDEX ix_message_deliveries_message (message_id=?)" in plan, plan
        assert "COVERING INDEX ix_message_deliveries_recovery_owner (state=? AND session_id=? AND turn_id=?)" in plan, plan
        # Even the sparse fallback must not hydrate a whole historical Turn per
        # other-backend input. Seek its exact key on the covering owner index.
        assert "ix_session_turns_recovery_owner (backend=? AND state=? AND session_id=? AND id=?)" in plan, plan
        assert "sqlite_autoindex_session_turns_" not in plan, plan
        assert "SCAN messages" not in plan and "SCAN message_deliveries" not in plan, plan


@pytest.mark.parametrize("spread", [False, True], ids=["one-owner", "many-owners"])
def test_consumed_vibey_history_does_not_drive_input_recovery(recovery_engine, spread):
    from storage.models import message_deliveries as deliveries, messages, session_turns

    ordinary = dict(author="user", source="user", message_type="user", text="pending")
    _accepted_input(recovery_engine, _SESSION, 0, **ordinary)
    with recovery_engine.begin() as conn:
        # Clone one real, completed acceptance; only the non-Vibey inputs remain unconsumed.
        conn.execute(messages.update().values(context_seq=1))
        turn, delivery, message = [dict(conn.execute(table.select()).mappings().one())
                                   for table in (session_turns, deliveries, messages)]
        _insert_session(conn, "claude")
        # A single owner's long history and a long gap between owners with
        # inputs must both be cheap. The latter defeats per-Session probing.
        owners = [f"past-{i}" for i in range(80)] if spread else [_SESSION]
        if spread:
            for sid in owners:
                _insert_session(conn, sid)
        history = [(i, owners[i % len(owners)]) for i in range(1, 2000)]
        conn.execute(session_turns.insert(), [
            dict(turn, id=f"t{i}", session_id=sid, initial_delivery_id=f"d{i}", start_attempt_id=f"a{i}")
            for i, sid in history
        ])
        conn.execute(messages.insert(), [
            dict(message, id=f"d{i}", session_id=sid, context_seq=i + 1) for i, sid in history
        ])
        conn.execute(deliveries.insert(), [
            dict(delivery, id=f"d{i}", session_id=sid, message_id=f"d{i}", turn_id=f"t{i}") for i, sid in history
        ])
    for i in range(100):
        _accepted_input(recovery_engine, "claude", i, backend="claude", **ordinary)
    with recovery_engine.begin() as conn:
        conn.exec_driver_sql("ANALYZE")

    steps = 0

    def count():
        nonlocal steps
        steps += 1
        return 0

    def measure(db, *_):
        db.set_progress_handler(count, 1)

    def stop(db, *_):
        db.set_progress_handler(None, 0)

    event.listen(recovery_engine, "checkout", measure)
    event.listen(recovery_engine, "checkin", stop)
    try:
        assert _agent(recovery_engine)._sessions_with_unconsumed_inputs() == []
        current = steps
        steps = 0
        with recovery_engine.connect() as conn:
            assert not conn.exec_driver_sql(
                "select messages.session_id from messages "
                "cross join message_deliveries on message_deliveries.message_id = messages.id "
                "cross join session_turns on session_turns.id = message_deliveries.turn_id "
                f"where {VIBEY_RECOVERY_INPUT_PREDICATE} and messages.session_id is not null "
                "and message_deliveries.state = 'accepted' and session_turns.backend = 'vibey'"
            ).all()
        assert 0 < current < steps, (current, steps)
    finally:
        event.remove(recovery_engine, "checkout", measure)
        event.remove(recovery_engine, "checkin", stop)

    # A late pending input in a long Session must survive the index walk's
    # bound; it is not enough to check only the first page of owners.
    if not spread:
        with recovery_engine.begin() as conn:
            late = ["d996", "d997", "d998", "d999"]
            conn.execute(messages.update().where(messages.c.id.in_(late)).values(context_seq=None))
        assert _agent(recovery_engine)._sessions_with_unconsumed_inputs() == [_SESSION]
        # The same Session can instead have a long unconsumed history, all
        # from a different backend. Cross the old 128-owner cliff in both
        # directions without changing the Message or Delivery keys.
        with recovery_engine.begin() as conn:
            conn.execute(session_turns.update().where(
                session_turns.c.id.in_([f"t{i}" for i in range(900, 1500)])
            ).values(backend="claude"))
            conn.execute(messages.update().where(
                messages.c.id.in_([f"d{i}" for i in range(900, 1500)])
            ).values(context_seq=None))
        assert _agent(recovery_engine)._sessions_with_unconsumed_inputs() == []
        with recovery_engine.begin() as conn:
            conn.execute(messages.update().where(messages.c.id == "d1999").values(context_seq=None))
        assert _agent(recovery_engine)._sessions_with_unconsumed_inputs() == [_SESSION]


def test_recovery_queries_seek_the_partial_index(recovery_engine) -> None:
    _accepted_input(
        recovery_engine,
        _SESSION,
        1,
        author="harness",
        source="harness",
        message_type="agent_initiated",
        text=None,
        metadata={"vibey_resume": True},
    )
    _accepted_input(
        recovery_engine,
        _SESSION,
        2,
        author="user",
        source="user",
        message_type="user",
        text="real input",
    )
    agent = _agent(recovery_engine)

    session_plan = _recovery_query_plan(
        recovery_engine,
        lambda: agent._unconsumed_inputs(_SESSION),
    )
    global_plan = _recovery_query_plan(
        recovery_engine,
        agent._sessions_with_unconsumed_inputs,
    )

    for plan in (session_plan, global_plan):
        assert "USING INDEX ix_messages_vibey_recovery_input" in plan, (
            f"session_plan={session_plan}; global_plan={global_plan}"
        )
        assert "USING INDEX ix_message_deliveries_message (message_id=?)" in plan, plan
        for table in ("messages", "message_deliveries", "session_turns"):
            assert f"SCAN {table}" not in plan, plan
            assert f"SEARCH {table}" in plan, plan
    assert "context_seq=? AND session_id=?" in session_plan
    assert "context_seq=?" in global_plan
    assert VIBEY_RECOVERY_INPUT_PREDICATE in _MIGRATION.CREATE_INDEX_SQL
