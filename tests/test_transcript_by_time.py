"""What was said since a time, in all Sessions: from Session to Session by the index that knows the time in each.

The table of messages has no index that begins with a time, and reading it all for half an hour takes over a minute on a
large database. The guess when to go this way can cost time. It can never cost or add a row.
"""
from datetime import date, timedelta
from pathlib import Path

import pytest

from storage import read_only_query
from storage.pagination import PageRequest
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.two_rooms import begin, step

NOW, EDGE, OLD = ((date.today() - timedelta(days=days)).isoformat() for days in (0, 14, 15))
INSERT = ("INSERT INTO messages (id, session_id, platform, author, type, source, content_text, created_at, updated_at, delivered_at, metadata_json, content_json) "
          "VALUES (?, ?, 'avibe', 'user', 'user', 'user', ?, ?, ?, ?, '{}', '{}')")


@pytest.fixture
async def ask(talk):  # noqa: F811
    """A partner's words in its chat and in a topic, words of other Sessions, of none, and of one that was put away."""
    engine, owner, wakes = talk
    here = create(owner, "main")
    send(owner, here, "In a topic")
    tid = await begin(engine, wakes[0])
    await step(engine, tid, "a", address=here, words="Answered there")
    await step(engine, tid, "b", address="ses_main", words="Said in the main chat")
    assert end(engine, tid, text="A note")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        for n in range(30):
            sid, day = (None, "sesa", "sesb", "zz")[n % 4], f"2026-12-{n % 9 + 10}T0{n % 10}:00:00Z"
            # Some waited before they were delivered: the time that counts is the later one.
            conn.exec_driver_sql(INSERT, (f"m{n:02}", sid, f"word {n}" if n % 5 else "", day, day, "2026-12-20T00:00:00Z" if n % 7 == 0 else None))
        # Said at the very same moment, in one Session and in two; and one whose words were changed later.
        for name, sid in (("same1", "sesa"), ("same2", "sesa"), ("same3", "sesb"), ("changed", "sesb")):
            conn.exec_driver_sql(INSERT, (name, sid, f"at once {name}", "2026-12-14T12:00:00Z", "2026-12-14T12:00:00Z", None))
        conn.exec_driver_sql("UPDATE messages SET content_text='other words', updated_at='2026-12-21T00:00:00Z' WHERE id='changed'")
    path = Path(engine.url.database)
    return lambda sql: read_only_query.run_read_only_query(sql, db_path=path, page_request=PageRequest(page=1, limit=200)).rows


async def test_the_table_itself_gives_the_same_rows_both_ways(ask, monkeypatch):
    """Many ask ``messages`` out of habit."""
    way = read_only_query._messages_by_time
    statements = ["SELECT * FROM messages WHERE created_at>='2026-12-12' ORDER BY created_at, id",
                  "SELECT m.id, substr(m.content_text, 1, 9) AS t FROM messages m WHERE m.created_at BETWEEN '2026-12-12' AND '2026-12-15' ORDER BY m.id DESC LIMIT 7",
                  "SELECT id FROM messages WHERE coalesce(delivered_at, created_at)>'2026-12-19' ORDER BY id",
                  "SELECT type, count(*) AS n FROM messages WHERE '2026-12-11'<=created_at AND content_text LIKE '%word%' GROUP BY type ORDER BY type",
                  "SELECT count(*) AS n FROM messages WHERE created_at>='2026-12-01'"]
    monkeypatch.setattr(read_only_query, "_messages_by_time", lambda _: False)
    before = [ask(statement) for statement in statements]
    chosen = []
    monkeypatch.setattr(read_only_query, "_messages_by_time", lambda statement: chosen.append(way(statement)) or True)
    assert [ask(statement) for statement in statements] == before and all(before)
    assert {row["session_id"] for row in before[0]} >= {None, "sesa", "sesb", "zz", "ses_main"}
    if date(2026, 12, 11) >= date.today() - read_only_query._LONG_AGO:
        assert all(chosen[:4])  # The last one counts, and the index has all it needs.


@pytest.mark.parametrize("statement,chosen", [
    ("SELECT id FROM messages WHERE created_at >= '{0}' ORDER BY created_at", True), ("SELECT session_id, count(*) FROM messages WHERE created_at > datetime('now', '-1 hour') GROUP BY session_id", True),
    ("SELECT * FROM messages WHERE created_at >= '{0}' ORDER BY created_at", True), ("SELECT m.* FROM messages m WHERE m.created_at >= '{0}' ORDER BY m.created_at", True),
    # One index has all that these need, and is read faster than one Session after the other.
    ("SELECT type, count(*) AS n FROM messages WHERE created_at >= '{0}' GROUP BY type", False), ("SELECT count( * ) FROM messages WHERE created_at >= '{0}'", False),
    # By an index of its own, with another table, by what only a table has, without an order.
    ("SELECT id FROM messages WHERE session_id='x' AND created_at >= '{0}' ORDER BY created_at", False), ("SELECT id FROM messages WHERE author='user' AND created_at >= '{0}' ORDER BY id", False),
    ("SELECT m.id FROM messages m JOIN agent_sessions s ON s.id=m.session_id WHERE m.created_at >= '{0}' ORDER BY m.id", False),
    ("SELECT rowid FROM messages WHERE created_at >= '{0}' ORDER BY rowid", False), ("SELECT id FROM main.messages WHERE created_at >= '{0}' ORDER BY id", False),
    ("SELECT id FROM messages INDEXED BY ix_messages_created WHERE created_at >= '{0}' ORDER BY id", False), ("SELECT id FROM messages WHERE created_at >= '{0}' LIMIT 5", False),
    # A second source, however it is joined, may ask what only a table can say, or read this one by its name itself.
    ("SELECT messages.id FROM messages JOIN pragma_table_info('messages') p ON p.name='id' WHERE messages.created_at >= '{0}' ORDER BY messages.id", False),
    ("SELECT m.id FROM messages JOIN transcript t USING (session_id) WHERE created_at >= '{0}' ORDER BY 1", False), ("SELECT m.id FROM messages m, agent_sessions s WHERE m.created_at >= '{0}' ORDER BY m.id", False),
    ("SELECT id FROM messages WHERE created_at >= '{0}' AND turn IN (SELECT id FROM session_turns) ORDER BY id", False), ("WITH x AS (SELECT id FROM messages WHERE created_at >= '{0}') SELECT * FROM x ORDER BY id", False),
    ("SELECT m.'rowid', m.id FROM messages m WHERE created_at >= '{0}' ORDER BY id", False), ('SELECT m."_rowid_", m.id FROM messages AS m WHERE created_at >= \'{0}\' ORDER BY id', False),
    ('SELECT "id" FROM "messages" AS "m" WHERE "created_at" >= \'{0}\' ORDER BY "id"', True),
    # A function around it leaves no index to seek in.
    ("SELECT id FROM messages WHERE datetime(created_at) >= '{0}' ORDER BY id", False), ("SELECT id FROM messages WHERE created_at < '{0}' ORDER BY id", False),
])
def test_when_the_table_goes_this_way(statement, chosen):
    assert read_only_query._messages_by_time(statement.format(NOW)) is chosen


async def test_both_ways_give_the_same_rows(ask, monkeypatch):
    statements = [f"SELECT * FROM transcript{where} ORDER BY at, message_id" for where in (
        "", " WHERE at>='2026-12-12'", " WHERE at>='2026-12-12T03:00:00Z' AND at<'2026-12-15'", " WHERE at BETWEEN '2026-12-19' AND '2026-12-21'",
        " WHERE at>='2026-12-14T12:00:00Z' AND at<='2026-12-14T12:00:00Z'", " WHERE at>'2026-12-14T12:00:00Z'", " WHERE at>'2026-12-10' AND role='agent'", " WHERE session_id IS NULL AND at>='2026-12-01'", " WHERE at>='2027-06-01'", " WHERE session_id='sesa'")]
    statements += ["SELECT session_id, topic, count(*) AS n FROM transcript WHERE at>='2026-12-01' GROUP BY 1, 2 ORDER BY 1, 2",
                   "SELECT t.message_id, s.title FROM transcript t LEFT JOIN sessions s ON s.session_id=t.session_id WHERE t.at>='2026-12-01' ORDER BY t.message_id"]
    rows = {}
    for way in (False, True):
        monkeypatch.setattr(read_only_query, "_looks_for_a_time", lambda statement, way=way: way)
        rows[way] = [ask(statement) for statement in statements]
    assert rows[True] == rows[False]
    assert len(rows[True][0]) > 24 and any(row["session_id"] is None for row in rows[True][1]) and any(row["topic"] for row in rows[True][0])
    assert rows[True][3] and rows[True][8] == []
    assert [(row["message_id"], row["text"]) for row in rows[True][4]] == [
        ("changed", "other words"), ("same1", "at once same1"), ("same2", "at once same2"), ("same3", "at once same3")]


def test_the_time_is_sought_in_each_session(ask, talk):  # noqa: F811
    engine, *_ = talk

    def steps(by_time):
        with engine.connect() as conn:
            view = read_only_query.transcript_view(by_time=by_time)
            return [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN SELECT at, text FROM ({view}) WHERE at>='2026-12-20' AND at<'2026-12-21' ORDER BY at")]

    assert any(step.startswith("SCAN m") for step in steps(None))
    found = steps("ids")
    assert not any(step.startswith("SCAN m") for step in found), found
    assert "SEARCH m USING INDEX ix_messages_session_transcript_id (session_id=? AND <expr>>? AND <expr><?)" in found




@pytest.mark.parametrize("where,chosen", [
    (f"at >= '{NOW}T02:37'", True), (f"at>'{NOW}'", True), (f"t.at BETWEEN '{NOW}' AND '2099'", True), (f"'{NOW}' <= t.at", True), (f'"at" >= \'{NOW}\'', True),
    (f"at >= '{EDGE}'", True), ("at >= datetime('now', '-1 hour')", True), ("at > strftime('%Y-%m-%d', 'now')", True),
    (f"at >= '{OLD}'", False), (f"at < '{NOW}'", False), (f"at <= '{NOW}'", False), ("role='user'", False), ("text LIKE '%look at > this%'", False),
    (f"session_id='sesa' AND at >= '{NOW}'", False), (f"topic='top1234567890' AND at >= '{NOW}'", False),
])
def test_when_it_goes_this_way(where, chosen):
    assert read_only_query._looks_for_a_time(f"SELECT * FROM transcript t WHERE {where} ORDER BY at DESC LIMIT 20") is chosen
    assert read_only_query._looks_for_a_time(f"SELECT role, count(*) FROM transcript t WHERE {where}") is chosen


@pytest.mark.parametrize("statement,chosen", [
    # Without an order the rows came as they were written. They still do.
    ("SELECT * FROM transcript WHERE {} LIMIT 20", False), ("SELECT message_id, count(*) OVER () AS n FROM transcript WHERE {} LIMIT 1", False),
    ("SELECT *, row_number() OVER (ORDER BY at) AS n FROM transcript WHERE {}", False), ("SELECT * FROM (SELECT * FROM transcript WHERE {} ORDER BY at) LIMIT 5", False),
    ("WITH x AS (SELECT * FROM transcript WHERE {} LIMIT 20) SELECT * FROM x ORDER BY at", False), ("SELECT (SELECT text FROM transcript WHERE {} LIMIT 1) AS t, count(*) FROM sessions", False),
    ("WITH x AS (SELECT * FROM transcript WHERE {}) SELECT * FROM x ORDER BY at LIMIT 20", True), ("SELECT count(*) FROM (SELECT DISTINCT session_id FROM transcript WHERE {})", True),
    ("SELECT role, count(*) FROM transcript WHERE {} GROUP BY role", True), ("SELECT * FROM transcript WHERE {} ORDER BY at, message_id LIMIT 20", True),
])
def test_only_where_the_order_of_reading_cannot_show(statement, chosen):
    assert read_only_query._looks_for_a_time(statement.format(f"at >= '{NOW}'")) is chosen
