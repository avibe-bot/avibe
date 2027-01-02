"""The compact copy of the words: always what ``messages`` says, in the same transaction, and never a different answer.

Product, 2026-12-26: one owner. A word that is withdrawn, rewritten, deleted or cleaned away is gone from the copy at the
same moment, held by the database itself, so that no writer can forget it.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import re
import sqlite3
from threading import Event
from types import SimpleNamespace

from alembic import command
import pytest

from storage import message_search_words, messages_service, migrations, read_only_query
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.migration_policy import classify_migration, classify_migration_source
from storage.pagination import PageRequest
from tests.test_message_search import _insert_msg, _seed_scope, _seed_session
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topic_revisions import _answers
from tests.test_room_revisions import _call, _start
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.two_rooms import begin, step

MIGRATION = next((migrations.alembic_dir() / "versions").glob("*_message_search_words.py"))
INSERT = ("INSERT INTO messages (id,platform,author,type,content_text,content_json,metadata_json,created_at,updated_at) "
          "VALUES (?,'avibe','user','user',?,'{}','{}','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')")


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    result = create_sqlite_engine()
    yield result
    result.dispose()


@pytest.fixture(autouse=True)
def room(monkeypatch):
    """As much of the disk as a test says, whatever the machine has."""
    free = SimpleNamespace(free=message_search_words.ROOM_BYTES)
    monkeypatch.setattr(message_search_words, "disk_usage", lambda _: free)
    return free


def fill(engine):
    for _ in range(1000):
        if (status := message_search_words.run_batch(engine)) != "pending":
            return status
    pytest.fail("a small database was not filled")


def in_step(engine):
    """The copy and what ``messages`` says, word for word."""
    with engine.connect() as conn:
        copied = conn.exec_driver_sql("SELECT message_id, text FROM message_search_words ORDER BY 1").all()
        said = conn.exec_driver_sql("SELECT id, content_text FROM messages WHERE content_text != '' ORDER BY 1").all()
    assert copied == said
    return dict(copied)


def test_whatever_happens_to_a_message_happens_to_its_words(engine):
    def do(statement, *values):
        with engine.begin() as conn:
            conn.exec_driver_sql(statement, values)
        return in_step(engine)

    assert do(INSERT, "a", "first") == {"a": "first"}
    assert do(INSERT, "silent", None) == do(INSERT, "empty", "") == {"a": "first"}
    assert do("UPDATE messages SET content_text='rewritten' WHERE id='a'") == {"a": "rewritten"}
    assert do("UPDATE messages SET content_text='now it speaks' WHERE id='silent'")["silent"] == "now it speaks"
    assert do("UPDATE messages SET id='b' WHERE id='a'")["b"] == "rewritten"
    assert "b" not in do("UPDATE messages SET content_text=NULL WHERE id='b'")
    assert "silent" not in do("UPDATE messages SET content_text='' WHERE id='silent'")
    assert do(INSERT + " ON CONFLICT(id) DO UPDATE SET content_text=excluded.content_text", "b", "upsert")["b"] == "upsert"
    assert do(INSERT.replace("INSERT INTO", "INSERT OR REPLACE INTO"), "b", "replaced")["b"] == "replaced"
    for silent in (None, ""):  # SQLite runs no delete trigger for a replaced row.
        assert "b" not in do(INSERT.replace("INSERT INTO", "INSERT OR REPLACE INTO"), "b", silent)
        do(INSERT.replace("INSERT INTO", "INSERT OR REPLACE INTO"), "b", "back")
    assert do("DELETE FROM messages") == {}
    # With its Session or its chat, a message goes by the foreign key.
    for parent in ("agent_sessions", "scopes"):
        with engine.begin() as conn:
            scope = _seed_scope(conn)
            _seed_session(conn, scope, "gone")
            _insert_msg(conn, scope, "gone", "user", "goes with it", "2026-11-01T00:00:00Z", msg_id="child")
        assert in_step(engine) == {"child": "goes with it"}
        with engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM agent_sessions WHERE id='gone'")
            conn.exec_driver_sql("DELETE FROM messages") if parent == "agent_sessions" else conn.exec_driver_sql("DELETE FROM scopes")
        assert in_step(engine) == {}
    # A writer that gives up leaves both as they were.
    with engine.connect() as conn:
        conn.exec_driver_sql(INSERT, ("never", "said"))
        conn.rollback()
    assert in_step(engine) == {}


@pytest.mark.asyncio
async def test_words_a_partner_takes_back_or_changes_are_gone_from_the_copy(talk):  # noqa: F811
    """The same through the product's own commands, in a topic, where the user's words stand twice."""
    engine, *_ = talk
    (_, changed), (_, taken) = await _answers(talk, "main", "main")
    assert "original" in in_step(engine)[changed]
    _start(engine)
    assert _call(engine, f"{changed}@1", "fresh")["changed"] and _call(engine, f"{taken}@1")["withdrawn"]
    words = in_step(engine)
    assert words[changed] == "fresh" and taken not in words
    assert not [text for text in words.values() if "original" in text]


def test_what_does_not_change_the_words_does_not_touch_the_copy(engine):
    """The slimming of old rows rewrites their raw content by the hundred thousand."""
    with engine.begin() as conn:
        conn.exec_driver_sql(INSERT, ("a", "words"))
        before = conn.exec_driver_sql("SELECT id FROM message_search_words").scalar()
        conn.exec_driver_sql("UPDATE messages SET content_json='{\"slim\":1}', metadata_json='{\"x\":1}', content_text=content_text")
        conn.exec_driver_sql(INSERT, ("b", "later"))
        ids = dict(conn.exec_driver_sql("SELECT message_id, id FROM message_search_words").all())
    assert ids["a"] == before and ids["b"] == before + 1


def test_older_messages_are_filled_in_small_steps_beside_writers(engine):
    count = message_search_words.BATCH_SIZE * 2 + 5
    with engine.begin() as conn:
        for n in range(count):
            conn.exec_driver_sql(INSERT, (f"m{n:04d}", f"word {n}" if n % 3 else None))
        conn.exec_driver_sql(INSERT, ("", "the smallest id there can be"))
        conn.exec_driver_sql("DELETE FROM message_search_words")  # As after the update to this version.
    ready = lambda: engine.connect().exec_driver_sql(message_search_words.READY_SQL).first() is not None  # noqa: E731
    assert message_search_words.run_batch(engine) == "pending" and not ready()
    # What is written, rewritten and deleted meanwhile, on both sides of the step.
    with engine.begin() as conn:
        for statement in ("UPDATE messages SET content_text='early, rewritten' WHERE id='m0001'", "DELETE FROM messages WHERE id='m0002'",
                          f"UPDATE messages SET content_text='late, rewritten' WHERE id='m{count - 1:04d}'", "DELETE FROM messages WHERE id='m0100'"):
            conn.exec_driver_sql(statement)
        conn.exec_driver_sql(INSERT, ("a-before-the-step", "new"))
        conn.exec_driver_sql(INSERT, ("z-behind-it", "new"))
    assert fill(engine) == "idle" and ready()
    assert in_step(engine)["m0001"] == "early, rewritten"
    assert message_search_words.run_batch(engine) == "idle"


def test_the_filling_gives_way_and_stops(engine, monkeypatch):
    with engine.begin() as conn:
        for n in range(200):
            conn.exec_driver_sql(INSERT, (f"m{n:04d}", "word"))
    with closing(sqlite3.connect(engine.url.database)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert message_search_words.run_batch(engine) == "busy"
        monkeypatch.setattr(message_search_words, "PASS_SECONDS", 0.1)
        assert message_search_words.run_pass(engine) == "pending"
        writer.rollback()
    stop = Event()
    stop.set()
    assert message_search_words.run_pass(engine, cancel_event=stop) == "cancelled"
    monkeypatch.setattr(message_search_words, "PASS_SECONDS", 5.0)
    assert message_search_words.run_pass(engine) == "idle"


def test_a_short_disk_is_left_alone(engine, room):
    """The rehearsal with an older version, on a volume with 272 MB left, was filled up by the copy."""
    with engine.begin() as conn:
        for n in range(message_search_words.BATCH_SIZE * 2):
            conn.exec_driver_sql(INSERT, (f"m{n:04d}", "word"))
        conn.exec_driver_sql("DELETE FROM message_search_words")
    assert message_search_words.run_batch(engine) == "pending"
    room.free -= 1
    assert message_search_words.run_pass(engine) == "no_room"
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_words").scalar() == message_search_words.BATCH_SIZE
        assert conn.exec_driver_sql(message_search_words.READY_SQL).first() is None
    room.free += 1
    assert message_search_words.run_pass(engine) == "idle"
    in_step(engine)


def test_without_its_triggers_the_copy_is_not_used(engine):
    assert fill(engine) == "idle"
    with engine.begin() as conn:
        assert conn.exec_driver_sql(message_search_words.READY_SQL).first()
        conn.exec_driver_sql("DROP TRIGGER message_search_words_update")
        assert conn.exec_driver_sql(message_search_words.READY_SQL).first() is None
    assert message_search_words.run_batch(engine) == "unsupported"


@pytest.mark.asyncio
async def test_a_search_gives_the_same_rows_from_both(talk, monkeypatch):  # noqa: F811
    """The guess which source is faster can cost time. It can never cost or add a row."""
    engine, owner, wakes = talk
    here = create(owner, "main")
    send(owner, here, "额度 question")
    tid = await begin(engine, wakes[0])
    await step(engine, tid, "a", address=here, words="额度 promise")
    await step(engine, tid, "b", address="ses_main", words="额度 in the main topic")
    assert end(engine, tid, text="额度 note")
    with engine.begin() as conn:
        conn.exec_driver_sql(INSERT, ("elsewhere", "额度 of nobody"))
    path = Path(engine.url.database)
    chosen = []
    view = read_only_query.transcript_view
    monkeypatch.setattr(read_only_query, "transcript_view", lambda **facts: chosen.append(facts["by_words"]) or view(**facts))

    def ask(sql):
        return read_only_query.run_read_only_query(sql, db_path=path, page_request=PageRequest(page=1, limit=100)).rows

    searches = {
        "SELECT * FROM transcript WHERE text LIKE '%额度%' ORDER BY at, message_id": True,
        "SELECT session_id, excerpt(text, '额度') AS x FROM transcript WHERE text REGEXP '额.' AND role='agent' ORDER BY at, message_id": True,
        "SELECT t.message_id, s.title FROM transcript t JOIN sessions s ON s.session_id=t.session_id WHERE t.text LIKE '%额度%' ORDER BY t.message_id": True,
        "SELECT kind, count(*) AS n FROM transcript WHERE instr(text, '额度') GROUP BY kind ORDER BY kind": True,
        "SELECT * FROM transcript WHERE session_id='ses_main' AND text LIKE '%额度%' ORDER BY at, message_id": False,
        f"SELECT * FROM transcript WHERE topic='{here}' AND text LIKE '%额度%' ORDER BY at, message_id": False,
        "SELECT * FROM transcript ORDER BY at, message_id": False,
    }
    before = {sql: ask(sql) for sql in searches}
    assert not any(chosen) and len(before[next(iter(searches))]) >= 4
    assert fill(engine) == "idle"
    chosen.clear()
    assert {sql: ask(sql) for sql in searches} == before
    assert chosen == list(searches.values())
    in_step(engine)

    # With both paths available, a recent search must still return each room's words exactly once.
    recent = [f"SELECT * FROM transcript WHERE at >= datetime('now', '-6 hours') AND {term} ORDER BY at, message_id"
              for term in ("text LIKE '%额度%'", "instr(text, '额度')", "text REGEXP '额.'")]
    chosen.clear()
    by_time = [ask(sql) for sql in recent]
    assert not any(chosen)
    assert {(r["topic"], r["role"]) for r in by_time[0]} >= {(here, "user"), (here, "agent"), ("main", "agent")}
    chosen.clear()
    monkeypatch.setattr(read_only_query, "_looks_for_a_time", lambda _: False)
    assert [ask(sql) for sql in recent] == by_time
    assert all(chosen)


def test_word_search_seeks_only_a_short_time_window(engine):
    path = Path(engine.url.database)

    def plan(where, order="ORDER BY at DESC LIMIT 20"):
        sql = f"EXPLAIN QUERY PLAN SELECT at, text FROM transcript WHERE {where} {order}"
        return [r["detail"] for r in read_only_query.run_read_only_query(sql, db_path=path, page_request=None).rows]

    def days(n):
        return f"'{date.today() - timedelta(days=n)}'"

    word = "text LIKE '%keyword%'"
    hour = "strftime('%Y-%m-%dT%H:%M:%S', 'now', '-1 hour')"
    seek = "SEARCH m USING INDEX ix_messages_session_transcript_id (session_id=? AND <expr>>?)"
    assert seek in plan(f"at >= {days(7)} AND {word}")  # No compact copy yet.
    assert fill(engine) == "idle"
    for lower in (hour, "datetime('now', '-6 hours')", "datetime('now','-1 day')", "datetime('now','-2 days')",
                  "datetime('now','-180 minutes')", "datetime('now','-30 seconds')", days(1), days(2)):
        steps = plan(f"at >= {lower} AND {word}")
        assert seek in steps, (lower, steps)
        assert not any("SCAN w" in s or "message_search_words" in s for s in steps)

    for lower in (days(3), days(7), days(14), "datetime('now','-49 hours')", "datetime('now','-7 days')",
                  "datetime('now','-14 days')", "datetime('now','-30 days')", "datetime('now','-1 month')",
                  "datetime('now','-1 year')", "datetime('now','-1 hour','-1 month')"):
        assert "SCAN w" in plan(f"at >= {lower} AND {word}"), lower
    assert "SCAN w" in plan(f"at >= {hour} OR {word}")
    assert "SCAN w" in plan(f"at >= {hour} - 1 AND {word}")
    assert "SCAN w" in plan(f"at >= {days(7)} AND {word} /* at >= {hour} */")
    assert "SCAN w" in plan(word)
    assert "SCAN w" in plan(f"at >= {hour} AND {word}", "LIMIT 20")
    assert seek in plan(f"at >= {days(14)}")


def test_his_own_search_finds_a_rare_short_word_through_the_copy(engine, monkeypatch):
    """The same hits as from the messages themselves: only chats he sees, only what a chat shows, letters as typed."""
    monkeypatch.setattr(messages_service, "_SEARCH_KWAY_MAX_SCAN_ROWS", 0)  # As on a database where the newest rows have none.
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        for sid in ("open", "archived"):
            _seed_session(conn, scope, sid)
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='archived'")
        for n, (sid, kind, words) in enumerate((("open", "user", "蘑菇 today"), ("open", "result", "no such word"), ("open", "assistant", "蘑菇 note"),
                                                ("archived", "user", "蘑菇 put away"), ("open", "user", "Ab% c"), ("open", "user", "aB_ c"), ("open", "user", ""))):
            _insert_msg(conn, scope, sid, "agent" if kind != "user" else "user", words, f"2026-11-01T00:00:0{n}Z", msg_id=f"m{n}", msg_type=kind)

    def found(query, **options):
        with engine.connect() as conn:
            result = messages_service.search_messages(conn, query=query, **options)
        return [match["id"] for session in result["sessions"] for match in session["matches"]]

    asked = [("蘑菇", {}), ("蘑菇", {"include_archived": True}), ("aB", {}), ("b%", {}), ("b_", {}), ("鸡", {})]
    before = [found(query, **options) for query, options in asked]
    assert before[0] == ["m0"] and before[2] == ["m5", "m4"] and before[3:] == [["m4"], ["m5"], []]
    assert fill(engine) == "idle"
    through, plain = [], message_search_words.messages_with
    monkeypatch.setattr(message_search_words, "messages_with", lambda *a: through.append(1) or plain(*a))
    assert [found(query, **options) for query, options in asked] == before and len(through) == len(asked)
    assert "m6" in found("\x00") and len(through) == len(asked)


@pytest.mark.parametrize("table", ["message_search_words", "main.message_search_words", "message_search_words_state"])
def test_nobody_reads_the_copy_itself(engine, table):
    with engine.begin() as conn:
        conn.exec_driver_sql(INSERT, ("a", "words"))
    fill(engine)
    for sql in (f"SELECT * FROM {table}", f"SELECT count(*) FROM {table}",
                f"SELECT text FROM transcript WHERE text LIKE '%w%' AND EXISTS (SELECT 1 FROM {table})"):
        with pytest.raises(read_only_query.ReadOnlyQueryError, match="prohibited|not readable|not authorized"):
            read_only_query.run_read_only_query(sql, db_path=Path(engine.url.database), page_request=PageRequest(page=1, limit=10))


def test_what_a_message_says_decides_not_the_copy(engine):
    """A row that replaced another id leaves words behind in the copy. No one is shown them, and no writer does that."""
    with engine.begin() as conn:
        conn.exec_driver_sql(INSERT, ("a", "words now"))
        conn.exec_driver_sql("UPDATE message_search_words SET text='words before' WHERE message_id='a'")
        conn.exec_driver_sql("INSERT INTO message_search_words (message_id, text) VALUES ('gone', 'words of nobody')")
    fill(engine)
    assert read_only_query.run_read_only_query(
        "SELECT text FROM transcript WHERE text LIKE '%words%'", db_path=Path(engine.url.database), page_request=PageRequest(page=1, limit=10)).rows == []
    root = Path(read_only_query.__file__).parents[1]
    for folder in ("core", "storage", "modules", "vibe"):
        for path in (root / folder).rglob("*.py"):
            assert not re.search(r"replace\s+into\s+(?:main\.)?messages\b", path.read_text(encoding="utf-8"), re.IGNORECASE), path


@pytest.mark.no_sqlite_template
def test_the_update_brings_empty_tables_and_the_way_back_throws_them_away(tmp_path):
    path = tmp_path / "fixture.sqlite"
    source = MIGRATION.read_text()
    revision, before = (source.split(f'\n{name} = "')[1].split('"')[0] for name in ("revision", "down_revision"))
    migrations.run_migrations(path, revision=before)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(INSERT, ("old", "from before"))
    migrations.run_migrations(path, revision=revision)
    assert classify_migration(MIGRATION).permitted == "additive"
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT * FROM message_search_words").fetchall() == conn.execute("SELECT * FROM message_search_words_state").fetchall() == []
    command.downgrade(migrations.alembic_config(path), before)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'message_search_words%'").fetchall() == []
        conn.execute("UPDATE messages SET content_text='an older version writes'")
    migrations.run_migrations(path, revision=revision)


@pytest.mark.parametrize("old,new", [
    ("AFTER INSERT ON messages", "BEFORE INSERT ON messages"),
    ("AFTER UPDATE OF id, content_text ON messages", "AFTER UPDATE ON messages"),
    ("DELETE FROM message_search_words WHERE message_id = new.id;", ""),
    ("SELECT new.id, new.content_text WHERE", "SELECT new.id, new.content_json WHERE"),
    ('sa.Column("message_id", sa.Text(), nullable=False, unique=True)', 'sa.Column("message_id", sa.Integer(), nullable=False, unique=True)'),
    ('sa.Column("text", sa.Text(), nullable=False)', 'sa.Column("text", sa.Text(), nullable=False, unique=True)'),
    ('sa.Column("message_id", sa.Text(), nullable=False, unique=True)', 'sa.Column("message_id", sa.Text(), nullable=False, unique=True, primary_key=True)'),
    ('"message_search_words_state",', '"another_table",'),
    ('END""")\n\n\ndef downgrade', 'DELETE FROM messages; END""")\n\n\ndef downgrade'),
])
def test_only_these_triggers_are_proven_harmless(old, new):
    source = MIGRATION.read_text()
    assert old in source
    assert classify_migration_source(source.replace(old, new)).permitted == "breaking"
