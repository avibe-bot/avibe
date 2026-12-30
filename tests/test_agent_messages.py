"""Pin numbered admission before a scheduler can claim or reset a Run."""

import json
from contextlib import closing
import sqlite3

from alembic import command
import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from storage import migrations
from storage.agent_messages import WrongAnswer, enqueue_message_run, reserve_number
from storage.background import SQLiteBackgroundTaskStore
from storage.background_turn_runs import run_update_event_transaction
from storage.db import create_sqlite_engine


@pytest.fixture
def engine(sqlite_schema_db_factory, tmp_path):
    db = create_sqlite_engine(sqlite_schema_db_factory(tmp_path / "messages.sqlite"))
    try:
        yield db
    finally:
        db.dispose()


def _send(db, key, sender="ses_alice", receiver="sesbob", *, kind="agent", run_type="agent_run", **metadata):
    values = SQLiteBackgroundTaskStore._run_values({
        "id": key, "source_kind": kind, "source_actor": sender, "session_id": receiver, "run_type": run_type,
        "prompt": "same prompt", "status": "queued", "agent_backend": "vibey", "metadata": metadata,
        "created_at": "2026-12-24T01:00:00Z",
    })
    with run_update_event_transaction(db) as conn:
        return enqueue_message_run(conn, values)


def test_one_counter_and_record_per_run_not_per_prompt(engine):
    assert _send(engine, "a", delivery_intent="queue", no_reply=True) == 1
    assert _send(engine, "b", "sesbob", "ses_alice", answers=1) == 2
    assert _send(engine, "c", kind="cli", receiver="sesother") == 3
    assert _send(engine, "d") == 4
    with engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT * FROM agent_messages ORDER BY number").mappings().all()
        assert dict(rows[0]) == dict(
            number=1, run_id="a", sender_session_id="ses_alice", receiver_session_id="sesbob",
            wished="next", given=None, held_state=None, settled_at=None, body_until=None,
            reply_wanted=0, answers=None, created_at="2026-12-24T01:00:00Z",
            room_message_id=None, sender_turn_id=None, call_seq=None, operation_key=None, fingerprint=None,
        )
        assert rows[1]["answers"] == 1 and rows[1]["reply_wanted"] == 1 and rows[1]["wished"] == "now"
        assert rows[2]["sender_session_id"] is None
        runs = conn.exec_driver_sql("SELECT id, prompt, metadata_json FROM agent_runs ORDER BY id").all()
        assert [row["run_id"] for row in rows] == [run.id for run in runs]
        assert all(run.prompt == "same prompt" for run in runs)
        assert [json.loads(run.metadata_json)["message_number"] for run in runs] == [1, 2, 3, 4]
        assert json.loads(runs[1].metadata_json)["answers"] == 1


def test_reserved_numbers_share_one_counter_without_creating_messages(engine):
    first = _send(engine, "first")
    with engine.begin() as conn:
        reserved = reserve_number(conn)
        assert conn.exec_driver_sql("SELECT number FROM agent_messages").scalars().all() == [first]
    with pytest.raises(RuntimeError, match="abort letter"):
        with engine.begin() as conn:
            unpublished = reserve_number(conn)
            raise RuntimeError("abort letter")
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name='agent_messages'").scalar_one() == reserved
        second = reserve_number(conn)
    assert unpublished == second
    last = _send(engine, "last")
    assert first < reserved < second < last
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT number FROM agent_messages ORDER BY number").scalars().all() == [first, last]
        assert conn.exec_driver_sql("SELECT id FROM agent_runs ORDER BY id").scalars().all() == ["first", "last"]
        assert not conn.exec_driver_sql("SELECT number FROM agent_message_bodies").all()


def test_only_direct_messages_numbered(engine):
    for kind in ("callback", "harness_failure_report"):
        assert _send(engine, kind, kind=kind) is None
    for trigger in ("watch", "scheduled", "hook_send", "task_escalation"):
        assert _send(engine, trigger, run_type=trigger) is None
    assert _send(engine, "legacy", sender=None) is None
    assert _send(engine, "first") == 1
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM agent_runs").scalar() == 8


def test_only_exact_reverse_endpoints_can_answer(engine):
    _send(engine, "a")
    for sender, receiver, kind, number in [
        ("ses_alice", "sesbob", "agent", 1), ("sesfork", "ses_alice", "agent", 1),
        ("sesbob", "sesother", "agent", 1), ("sesbob", "ses_alice", "cli", 1),
        ("sesbob", "ses_alice", "agent", 45), ("sesbob", "ses_alice", "agent", True),
        ("sesbob", "ses_alice", "agent", "1"), ("sesbob", "ses_alice", "agent", 0),
        ("sesbob", "ses_alice", "agent", -1),
    ]:
        with pytest.raises(WrongAnswer):
            _send(engine, "bad", sender, receiver, kind=kind, answers=number)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id FROM agent_runs").all() == [("a",)]
        assert conn.exec_driver_sql("SELECT run_id FROM agent_messages").all() == [("a",)]
    _send(engine, "ok", "sesbob", "ses_alice", answers=1, no_reply=True)
    cli_number = _send(engine, "from-cli", kind="cli")
    with pytest.raises(WrongAnswer):
        _send(engine, "to-cli", "sesbob", "ses_alice", answers=cli_number)


@pytest.mark.parametrize("fail_at", ["agent_messages", "agent_runs", "commit"])
def test_failure_rolls_back_both_even_after_both_inserts(engine, fail_at):
    if fail_at == "commit":
        @event.listens_for(engine, "commit", once=True)
        def fail(_conn):
            raise RuntimeError("interrupted")
    else:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"CREATE TRIGGER fail BEFORE INSERT ON {fail_at} BEGIN SELECT raise(ABORT,'interrupted'); END")
    with pytest.raises((IntegrityError, RuntimeError), match="interrupted"):
        _send(engine, "broken")
    engine.dispose()
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id FROM agent_runs").all() == []
        assert conn.exec_driver_sql("SELECT run_id FROM agent_messages").all() == []


@pytest.mark.parametrize("state", ["waiting", "withdrawn", "not_delivered", "read"])
def test_only_read_held_parent_can_be_answered(engine, state):
    with engine.begin() as conn:
        number = conn.exec_driver_sql(
            "INSERT INTO agent_messages(sender_session_id,receiver_session_id,wished,reply_wanted,held_state,created_at) "
            "VALUES ('sesbob','ses_alice','later',1,?,'then')", (state,),
        ).lastrowid
    if state == "read":
        assert _send(engine, "answer", answers=number) > number
    else:
        with pytest.raises(WrongAnswer):
            _send(engine, "answer", answers=number)
        with engine.connect() as conn:
            assert not conn.exec_driver_sql("SELECT id FROM agent_runs").all()


def test_message_tables_are_private_even_before_held_writes(engine):
    from pathlib import Path
    from storage.read_only_query import ReadOnlyQueryError, run_read_only_query

    for table in ("agent_messages", "agent_message_bodies", "session_message_when"):
        with engine.connect() as conn:
            conn.exec_driver_sql(f"SELECT * FROM {table} LIMIT 1")
        with pytest.raises(ReadOnlyQueryError):
            run_read_only_query(f"SELECT * FROM {table}", db_path=Path(engine.url.database), page_request=None)


def test_numbering_is_one_extra_statement_with_bounded_seeks_and_an_answer_one_more(engine):
    _send(engine, "original")
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(_conn, _cursor, sql, params, *_):
        if "agent_messages" in sql:
            statements.append((sql, params))

    _send(engine, "answer", "sesbob", "ses_alice", answers=1)
    [(sql, params), words] = statements  # The second reads the first words of the letter it answers.
    with engine.connect() as conn:
        plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + words[0], words[1]))
        assert "SEARCH m USING INTEGER PRIMARY KEY" in plan and "SEARCH agent_runs" in plan and "SCAN a" not in plan, plan
        plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
        assert "SEARCH agent_messages USING INTEGER PRIMARY KEY" in plan and "SEARCH agent_runs" in plan, plan
        assert "SCAN agent_" not in plan and "TEMP B-TREE" not in plan
        lookup = conn.exec_driver_sql("EXPLAIN QUERY PLAN SELECT number FROM agent_messages WHERE run_id='answer'").all()
        assert any("SEARCH agent_messages" in r[3] and "run_id=?" in r[3] for r in lookup)


def test_predecessor_writes_and_high_water_survive_upgrade_and_rollback(tmp_path):
    path = tmp_path / "upgrade.sqlite"
    parent, revision = "20261225_0142", "20261225_0143"
    migrations.run_migrations(path, revision=parent)

    def old_writer(key):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO agent_runs(id, run_type, status, created_at, updated_at, metadata_json) "
                       "VALUES (?, 'agent_run','succeeded','before','before','{}')", (key,))

    old_writer("before")
    migrations.run_migrations(path, revision=revision)
    db = create_sqlite_engine(path)
    try:
        with pytest.raises(ValueError, match="message_run_conflict"):
            _send(db, "before")
        first = _send(db, "first")
        high = _send(db, "maximum")
        with db.begin() as conn:
            conn.exec_driver_sql("DELETE FROM agent_messages WHERE number=?", (high,))
    finally:
        db.dispose()
    # Binary rollback leaves the stamp alone. Even an explicit downgrade must not reset the sequence.
    old_writer("during")
    command.downgrade(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    db = create_sqlite_engine(path)
    try:
        assert _send(db, "after") > high > first
        with db.connect() as conn:
            assert conn.exec_driver_sql("SELECT run_id FROM agent_messages ORDER BY number").all() == [("first",), ("after",)]
            assert conn.exec_driver_sql("SELECT status FROM agent_runs WHERE id='before'").scalar() == "succeeded"
    finally:
        db.dispose()
