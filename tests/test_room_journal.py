"""The room journal is transactional, seekable and disposable; the history is not."""
from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
import pytest
from sqlalchemy import create_engine

from storage import backups, message_reactions, messages_service, migrations, models, sync_schema
from storage import room_journal as journal
from storage.migration_policy import classify_migration_source
from storage.workbench_sessions_service import _row_to_payload


@pytest.fixture
def engine():
    db = create_engine("sqlite://")
    models.metadata.create_all(db)
    try:
        yield db
    finally:
        db.dispose()


_SESSION = """INSERT INTO agent_sessions
    (id, agent_backend, agent_variant, session_anchor, native_session_id, status, visibility, metadata_json, created_at, updated_at)
    VALUES (?1,'vibey','vibey',?1,?1,'active',?2,'{}','today','today')"""


@pytest.mark.parametrize("sid, visibility", [("ses_main", "foreground"), ("top0123456789", "topic"), ("sesregular", "foreground")])
def test_LSYNC_011_writers_and_moves_in_each_room(engine, sid, visibility):
    """LSYNC-011: each room keeps both sides of a move."""
    with engine.begin() as conn:
        sql = conn.exec_driver_sql
        sql(_SESSION, (sid, visibility))
        sql(_SESSION, ("other", "foreground"))
        start = journal.position(conn).head
        mid = messages_service.append(
            conn, session_id=sid, scope_id=None, platform="avibe", author="agent", message_type="result",
            text="question", content={"quick_replies": ["yes"]}, native_message_id="source",
            metadata={"delivery_suppressed": True},
        )["id"]

        def changes(after):
            return sql("SELECT session_id, message_type FROM sync_changes WHERE entity_id=? AND seq>? ORDER BY seq",
                       (mid, after)).all()

        assert changes(start) == [(sid, "result")]
        for write in (
            lambda: messages_service.set_quick_reply_chosen(conn, sid, mid, "yes"),
            lambda: message_reactions.write(conn, sid, mid, "local", {"emoji": "!"}, "now"),
            lambda: sql("UPDATE messages SET metadata_json=metadata_json WHERE id=?", (mid,)),
            lambda: journal.touch_message(conn, mid),
        ):
            head = journal.position(conn).head
            write()
            assert changes(head) == changes(start) == [(sid, "result")]
        head = journal.position(conn).head
        sql("UPDATE messages SET read_at='now', context_seq=1 WHERE id=?", (mid,))
        assert changes(head) == []
        assert messages_service.promote_suppressed_native_message(
            conn, platform="avibe", scope_id=None, session_id="other", native_message_id="source",
            message_type="output", text="delivered",
        )["id"] == mid
        assert sorted(changes(head)) == sorted([(sid, "result"), ("other", "output")])
        head = journal.position(conn).head
        sql("UPDATE messages SET type='assistant' WHERE id=?", (mid,))
        sql("UPDATE messages SET content_text='hidden' WHERE id=?", (mid,))
        assert sorted(changes(head)) == [("other", "assistant"), ("other", "output")]
        head = journal.position(conn).head
        sql("DELETE FROM messages WHERE id=?", (mid,))
        assert changes(head) == [("other", "assistant")]
        journal.invalidate_history(conn, sid)
        assert sql("SELECT session_id FROM sync_changes WHERE kind='reset'").all() == [(sid,)]
        conn.rollback()
    with engine.connect() as conn:
        assert journal.position(conn).head == 0


def test_session_trigger_covers_the_projection_and_ignores_draft_text(engine):
    read = set()

    class Row(dict):
        def __getitem__(self, key):
            read.add(key)
            return super().__getitem__(key)

        def get(self, key, default=None):
            read.add(key)
            return super().get(key, default)

    with engine.begin() as conn:
        sql = conn.exec_driver_sql
        sql(_SESSION, ("room", "foreground"))
        row = Row(sql("SELECT * FROM agent_sessions").mappings().one())
        for visibility in ("foreground", "topic"):
            row["visibility"] = visibility
            _row_to_payload(row, names={})
        for column in sorted(read & set(row)):
            head = journal.position(conn).head
            sql(f"UPDATE agent_sessions SET {column}={column}")
            assert journal.position(conn).head > head, column
        head = journal.position(conn).head
        from storage.message_deliveries import set_draft
        assert set_draft(conn, "room", "private")
        assert journal.position(conn).head == head
        sql("DELETE FROM agent_sessions")
        assert sql("SELECT session_id FROM sync_changes WHERE seq>?", (head,)).all() == [("room",)]
        assert sql("SELECT count(*) FROM sync_changes").scalar_one() == 1


def test_LSYNC_010_expired_prefix_preserves_the_floor_and_never_reuses_a_cursor(engine):
    """LSYNC-010: pruning advances the floor without reusing a cursor."""
    with engine.begin() as conn:
        before = journal.position(conn)
        sql = conn.exec_driver_sql
        sql(_SESSION, ("a", "foreground"))
        sql("UPDATE sync_changes SET changed_at=?", (int(journal.time.time()) - 11 * 86400,))
        first = journal.position(conn)
        sql(_SESSION, ("b", "topic"))
    assert journal.prune(engine) == 1
    with engine.begin() as conn:
        current = journal.position(conn)
        assert current.resume(before.cursor(0)) is None
        assert current.resume(first.cursor(first.head)) == current.floor == first.head
        assert current.resume(current.cursor(current.head + 1)) is None
        assert current.resume(str(current.head)) is None
        conn.exec_driver_sql("UPDATE sync_changes SET changed_at=1")
    assert journal.prune(engine) == 1
    with engine.begin() as conn:
        assert journal.position(conn).head == journal.position(conn).floor == current.head
        conn.exec_driver_sql(_SESSION, ("c", "topic"))
        assert journal.position(conn).head > current.head
        for query, keys, expected in (
            (journal._PREFIX, (500,), "INTEGER PRIMARY KEY"),
            ("DELETE FROM sync_changes WHERE session_id IS ? AND entity_id IS ? AND kind=? AND message_type IS ? AND seq<?",
             ("c", "message", "message", "user", 2), "ix_sync_latest"),
        ):
            plan = " ".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + query, keys))
            assert "SEARCH sync_changes" in plan and expected in plan and "TEMP B-TREE" not in plan


@pytest.mark.no_sqlite_template
def test_LSYNC_015_upgrade_old_writer_downgrade_and_recreate(tmp_path):
    """LSYNC-015: a recreated journal does not resume its predecessor."""
    path = tmp_path / "old.sqlite"
    migrations.run_migrations(path, revision="20261230_0162")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(_SESSION, ("old", "foreground"))
    migrations.run_migrations(path, revision="20261231_0163")
    with closing(sqlite3.connect(path)) as db, db:
        generation, = db.execute("SELECT incarnation FROM sync_state").fetchone()
        assert not db.execute("SELECT seq FROM sync_changes").fetchall()
        db.execute("""INSERT INTO messages(id, session_id, platform, author, type, content_json, metadata_json, created_at, updated_at)
            VALUES ('msg', 'old', 'avibe', 'agent', 'result', '{}', '{}', 'then', 'then')""")
        db.execute("UPDATE messages SET content_text='sent'")
        assert db.execute("SELECT seq, entity_id FROM sync_changes").fetchall() == [(2, "msg")]
    command.downgrade(migrations.alembic_config(path), "20261230_0162")
    with closing(sqlite3.connect(path)) as db, db:
        assert not db.execute("SELECT name FROM sqlite_schema WHERE name GLOB 'sync_*'").fetchall()
        db.execute("UPDATE messages SET content_text='again'")
    migrations.run_migrations(path, revision="20261231_0163")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT incarnation FROM sync_state").fetchone() != (generation,)
        assert db.execute("SELECT content_text FROM messages").fetchone() == ("again",)


def test_only_the_frozen_journal_proves_additive():
    source = (Path(migrations.__file__).parent / "alembic/versions/20261231_0163_room_sync.py").read_text()
    assert classify_migration_source(source).permitted == "additive"
    for old, new in (("AFTER INSERT ON messages", "BEFORE INSERT ON messages"),
                     ('sa.Column("session_id", sa.Text())', 'sa.Column("session_id", sa.Text(), nullable=False)'),
                     ("sqlite_autoincrement=True,", ""), (sync_schema.SEED, "DELETE FROM messages")):
        assert old in source and classify_migration_source(source.replace(old, new)).permitted == "breaking"


def test_LSYNC_015_staged_restore_invalidates_even_a_cursor_below_the_new_head(restore_state_dir):
    """LSYNC-015: a restored home cannot continue the abandoned timeline."""
    # An admissible pre-device rollback point with an additive journal. A
    # post-device backup must still be refused, not made restorable for sync.
    path = restore_state_dir / "vibe.sqlite"
    migrations.run_migrations(path, revision="20260806_0047")
    db = create_engine(f"sqlite:///{path}")
    models.sync_state.create(db)
    models.sync_changes.create(db)
    with db.begin() as conn:
        journal.invalidate_history(conn, "room")
    db.dispose()
    point = backups.create_sqlite_migration_backup(path, backups_dir=restore_state_dir / "backups")
    with db.begin() as conn:
        journal.invalidate_history(conn, "abandoned")
        abandoned = journal.position(conn)
    db.dispose()
    displaced = backups.restore_sqlite_backup(point, path)
    with db.begin() as conn:
        for _ in range(3):
            journal.invalidate_history(conn, "room")
        restored = journal.position(conn)
        assert restored.head > abandoned.head
        assert restored.resume(abandoned.cursor(abandoned.head)) is None
    db.dispose()
    for kept in (displaced, point / "vibe.sqlite"):
        with closing(sqlite3.connect(kept)) as copy:
            assert copy.execute("SELECT incarnation FROM sync_state").fetchone() == (abandoned.incarnation,)
