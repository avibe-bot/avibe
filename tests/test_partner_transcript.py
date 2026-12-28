"""A partner's past is read in one place: what it heard and said, in its main chat and in every topic, each word once.

Owner, 2026-12-26: an Agent must not have to search two places for its memory. After a checkpoint a partner is pointed
to ``transcript`` by its own id, so its promises in a topic have to stand there.
"""
import json
import re
import shlex
import sqlite3
from pathlib import Path

import pytest

from storage import topic_list_setting
from storage.pagination import PageRequest
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.two_rooms import begin, hear, said_before_the_one_road, step

PERSON = 'ses_main'


@pytest.fixture
def ask(talk):  # noqa: F811
    path = Path(talk[0].url.database)
    return lambda sql: run_read_only_query(sql, db_path=path, page_request=PageRequest(page=1, limit=200)).rows


@pytest.fixture
async def spoken(talk):  # noqa: F811
    """One Turn: he asks in a topic, then in the main chat; the partner answers both, then speaks in a second topic."""
    engine, owner, wakes = talk
    here, other = create(owner, 'main'), create(owner, 'main')
    send(owner, here, 'Quagga question')
    tid = await begin(engine, wakes[0])
    send(owner, PERSON, 'Quagga aside', key='two')
    await hear(engine, tid, wakes[1])
    await step(engine, tid, 'a', address=here, words='Quagga promise: Friday')
    await step(engine, tid, 'b', address=PERSON, words='Quagga aside answered')
    await step(engine, tid, 'c', address=other, words='Quagga elsewhere')
    assert end(engine, tid, text='Quagga note to nobody')
    return here, other, tid


def said(rows):
    return [(row['topic'], row['role'], row['text']) for row in rows]


@pytest.mark.asyncio
async def test_a_partner_finds_all_it_heard_and_said_under_its_own_id(talk, ask, spoken):  # noqa: F811
    here, other, tid = spoken
    by_time = "FROM transcript WHERE text LIKE 'Quagga%' {} ORDER BY at"
    whole = [(here, 'user', 'Quagga question'), ('main', 'user', 'Quagga aside'), (here, 'agent', 'Quagga promise: Friday'),
             ('main', 'agent', 'Quagga aside answered'), (other, 'agent', 'Quagga elsewhere')]
    rows = ask('SELECT * ' + by_time.format(f"AND session_id='{PERSON}'"))
    assert said(rows) == whole
    # Each line carries what its messages show: the number of the address, and its place in the partner's context.
    assert all(row['number'] for row in rows)
    places = [row['context_seq'] for row in rows]
    assert None not in places and places == sorted(places)
    assert said(ask(f"SELECT * FROM transcript WHERE session_id='{PERSON}' AND context_seq>={places[2]} AND role='agent' ORDER BY context_seq")) == whole[2:]
    assert {row['turn_id'] for row in rows if row['role'] == 'agent'} == {tid}
    # Without an id, each word once, by whom it was heard and said.
    everywhere = ask('SELECT * ' + by_time.format(''))
    assert said(everywhere) == whole and {row['session_id'] for row in everywhere} == {PERSON}
    # One topic, both sides, by its address or by its id as ``sessions`` lists it.
    topic = [word for word in whole if word[0] == here]
    for one in (f"topic='{here}'", f"session_id='{here}'", f"\"session_id\" IN ('{here}')", f"session_id='{PERSON}' AND topic='{here}'"):
        assert said(ask('SELECT * ' + by_time.format('AND ' + one))) == topic, one
    # Asked for beside its partner, it adds nothing that is not there already.
    assert said(ask('SELECT * ' + by_time.format(f"AND session_id IN ('{PERSON}', '{here}')"))) == whole
    assert said(ask('SELECT * ' + by_time.format("AND topic='main'"))) == [word for word in whole if word[0] == 'main']
    for number in {row['number'] for row in rows}:
        assert len(ask(f'SELECT text FROM transcript WHERE number={number}')) == 1


@pytest.mark.asyncio
async def test_what_only_the_partner_wrote_or_read_is_part_of_its_past(talk, ask):  # noqa: F811
    """In a Turn that a topic began, its own notes carry the same mark as its copy of the question. They are no copy."""
    from core.agent_core.messages import ToolCallBlock
    from storage import message_deliveries
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.test_tool_activity_projection import _mark
    from tests.two_rooms import assistant

    engine, owner, wakes = talk
    send(owner, create(owner, 'main'), 'Quagga question')
    tid = await begin(engine, wakes[0])
    note = await SQLiteTranscriptStore(engine).append_response(
        PERSON, assistant('Quagga: look first', calls=(ToolCallBlock('a', 'bash', {'command': 'ls'}),)), final=False, turn_id=tid, metadata=_mark())
    assert note.row_id.startswith('topic:')
    # So does a wake of an older version, which only the partner read.
    with engine.begin() as conn:
        wake = message_deliveries.insert_delivery(
            conn, delivery_id='topic:msg_wake', session_id=PERSON, state='queued', priority='p3', dispatch_text='Quagga: wake',
            snapshot=message_deliveries.message_snapshot(scope_id=None, session_id=PERSON, platform='avibe', author='harness',
                                                         source='harness', message_type='harness', text='Quagga: wake'))
    await hear(engine, tid, wake)
    assert said(ask("SELECT * FROM transcript WHERE text LIKE 'Quagga: %' ORDER BY at")) == [
        ('main', 'agent', 'Quagga: look first'), ('main', 'harness', 'Quagga: wake')]


@pytest.mark.asyncio
@pytest.mark.parametrize('then', ['archived', 'topics off', 'removed'])
async def test_a_topic_that_ended_keeps_its_words_in_the_past(talk, partner, ask, then):  # noqa: F811
    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner, bot.handle)
    send(owner, sid, 'Quagga question')
    tid = await begin(engine, wakes[0])
    await step(engine, tid, 'a', address=sid, words='Quagga promise', person=bot.session_id)
    assert end(engine, tid)
    if then == 'archived':
        assert owner('DELETE', f'/api/sessions/{sid}').status_code == 200
    elif then == 'topics off':
        with engine.begin() as conn:
            topic_list_setting.update_settings(conn, {'enabled': False})
    else:
        bots.remove_bot(bot.handle)
    for one in (f"session_id='{bot.session_id}'", f"topic='{sid}'", f"session_id='{sid}'", '1'):
        assert said(ask(f"SELECT * FROM transcript WHERE text LIKE 'Quagga%' AND {one} ORDER BY at")) == [
            (sid, 'user', 'Quagga question'), (sid, 'agent', 'Quagga promise')], one


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['user', 'annotation', 'harness', 'before the one road'])
async def test_after_a_return_a_partner_does_not_recall_what_it_forgot(talk, ask, monkeypatch, kind):  # noqa: F811
    """The topic still shows the words, with a line that says so. By its own id the partner is not given them back."""
    from storage import context_return, message_deliveries, messages_service, restore_points
    from tests.test_restore_points import _save

    engine, owner, wakes = talk
    monkeypatch.setattr(restore_points, 'RESTORE_POINT_RETURN_ENABLED', True, raising=False)
    here = create(owner, 'main')
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    for n, word in enumerate(('kept', 'forgotten')):
        if kind == 'user':
            send(owner, here, f'Quagga {word} question', key=word)
        elif kind == 'before the one road':  # His first topics: the copy came as a chat app's message, with an id of its own.
            with engine.begin() as conn:
                wakes.append(old := said_before_the_one_road(conn, PERSON, here, f'Quagga {word} question'))
                messages_service.append(conn, scope_id=None, session_id=here, platform='avibe', author='user',
                                        text=f'Quagga {word} question', native_message_id=old['dedupe_key'].rpartition(':')[2])
        else:  # A mark on the topic's Show Page, or a Task that speaks there.
            snapshot = message_deliveries.message_snapshot(
                scope_id=None, session_id=PERSON, platform='avibe', author='harness', source='harness', message_type=kind,
                text=f'Quagga {word} question', room_id=here)
            with engine.begin() as conn:
                wakes.append(message_deliveries.insert_delivery(
                    conn, delivery_id=f'topic:msg_{word}', session_id=PERSON, state='queued', priority='p1',
                    snapshot=snapshot, dispatch_text=f'Quagga {word} question'))
        tid = await begin(engine, wakes[n], f'turn_{word}')
        await step(engine, tid, word, address=here, words=f'Quagga {word} promise')
        assert end(engine, tid)
        if not n:
            point = _save(engine, PERSON)
    everything = ask("SELECT session_id, topic, role, text FROM transcript WHERE text LIKE '%Quagga%'")
    assert len(everything) == 4 and {(row['session_id'], row['topic']) for row in everything} == {(PERSON, here)}, everything
    context_return.switch(engine, PERSON, point, save_present=False)
    words = "SELECT text FROM transcript WHERE text LIKE 'Quagga%' AND {} ORDER BY at"
    kept = [{'text': f'Quagga kept {side}'} for side in ('question', 'promise')]
    for one in (f"session_id='{PERSON}'", f"topic='{here}'", '1', "at >= datetime('now', '-1 day')", f"session_id='{here}'",
                f"topic IN (SELECT session_id FROM sessions WHERE session_id='{here}')"):
        assert ask(words.format(one)) == kept, one
    # The step from Session to Session may know their ids. A statement itself may not, whether it asks by time or not.
    for beside in ('', " WHERE EXISTS (SELECT 1 FROM transcript WHERE at >= datetime('now', '-1 day') ORDER BY at)"):
        with pytest.raises(ReadOnlyQueryError, match='prohibited'):
            ask(f'SELECT session_id FROM main.messages{beside}')
    # What the page shows is still there.
    assert len(ask(f"SELECT id FROM messages WHERE session_id='{here}' AND content_text LIKE 'Quagga%'")) == 4


@pytest.mark.asyncio
async def test_no_statement_meets_a_word_twice(ask, spoken):
    """A topic's own id is understood where ``transcript`` is asked for it. Its words move there; they are not added, so
    whatever else the statement does, it never counts or shows a word twice."""
    here, *_ = spoken
    whole = [row['message_id'] for row in ask('SELECT message_id FROM transcript')]
    topic = {row['message_id'] for row in ask(f"SELECT message_id FROM transcript WHERE topic='{here}'")}
    main = {row['message_id'] for row in ask("SELECT message_id FROM transcript WHERE topic='main'")}
    assert len(whole) == len(set(whole)) and len(topic) == 2
    get = 'SELECT t.message_id FROM transcript t '
    for statement, found in (
        (get + f"WHERE t.session_id='{here}'", topic),
        (get + f"WHERE '{here}'=t.session_id", topic),
        (get + f"WHERE t.session_id='{here}' AND t.topic='{here}' AND (t.kind='user' OR t.kind='result')", topic),
        (get + f"WHERE t.session_id='{here}' OR t.topic='main'", topic | main),
        (get + f"WHERE t.session_id IN ('{PERSON}', '{here}')", set(whole)),
        (get + f"WHERE t.session_id IN (SELECT session_id FROM transcript WHERE topic='{here}') AND t.topic='main'", main),
        (get + f"WHERE t.at >= (SELECT min(at) FROM transcript WHERE session_id='{here}')", None),
        (get + f"WHERE t.topic='{here}' AND t.message_id IN (SELECT id FROM messages WHERE session_id='{here}')", topic),
        (get + f"WHERE t.topic IN (SELECT session_id FROM sessions WHERE session_id='{here}')", topic),
        (get + f"JOIN sessions s ON t.topic=s.session_id WHERE s.session_id='{here}'", topic),
        (get + f"JOIN sessions s ON t.session_id=s.session_id WHERE t.session_id='{here}'", topic),
        # The id is asked of another table: here nothing moves.
        (get + f"JOIN sessions s ON t.session_id=s.session_id WHERE t.message_id IN (SELECT id FROM messages WHERE session_id='{here}')", topic),
        (get + f"JOIN sessions s ON t.session_id=s.session_id WHERE s.session_id='{here}'", set()),
        (f"SELECT message_id, session_id='{here}' AS there FROM transcript", set(whole)),
    ):
        ids = [row['message_id'] for row in ask(statement)]
        assert len(ids) == len(set(ids)) and (found is None or set(ids) == found), statement
    (row,) = ask(f"SELECT count(*) AS n, sum(session_id='{here}') AS there FROM transcript")
    assert (row['n'], row['there']) == (len(whole), 2)


@pytest.mark.asyncio
async def test_a_query_that_can_find_only_a_part_says_so(talk, spoken, monkeypatch, capsys):  # noqa: F811
    """An answer without them must not look like "nothing was said" (Product, 2026-12-26)."""
    import sys

    from vibe import cli

    here, *_ = spoken

    def said_beside(sql, *options):
        monkeypatch.setattr(sys, 'argv', ['vibe', 'data', 'query', '--sql', sql, *options])
        with pytest.raises(SystemExit) as done:
            cli.main()
        assert not done.value.code
        return capsys.readouterr().out

    raw = f"SELECT content_text FROM messages WHERE session_id='{PERSON}'"
    assert said_beside(raw, '--format', 'text').splitlines()[-1] == (
        "messages keeps what ses_main says in a topic under the topic's id. transcript(at, topic, role, text) has all of it "
        "under session_id = 'ses_main'.")
    assert "has all of it under session_id = 'ses_main'" in json.loads(said_beside(raw))['note']
    # ``sessions`` and ``digests`` list a topic by its own id, so a join on ``session_id`` finds none of its words.
    joined = 'SELECT t.text FROM {} s JOIN transcript t ON t.{}=s.session_id WHERE s.session_id=(SELECT id FROM agent_sessions WHERE id GLOB \'{}\')'
    for listing in ('sessions', 'digests'):
        assert 'join a topic on transcript.topic' in said_beside(joined.format(listing, 'session_id', here[:12] + '*'))
        answer = json.loads(said_beside(joined.format(listing, 'topic', here[:12] + '*')))
        assert {row['text'] for row in answer['rows']} == {'Quagga question', 'Quagga promise: Friday'} and 'note' not in answer
    # Its id among ``turns``, which are its partner's, finds no Turn.
    assert "Turns are the partner's too" in said_beside(f"SELECT text FROM transcript WHERE session_id='{here}' AND turn_id IN (SELECT turn_id FROM turns)")
    # Without rows it comes even where the statement compares ``topic``; with rows, or where nothing was asked that way, not.
    asked = f"SELECT text FROM transcript WHERE session_id='{here}' AND topic='{here}' AND turn_id IN (SELECT turn_id FROM turns)"
    assert 'join a topic on transcript.topic' in json.loads(said_beside(asked))['note']
    for silent in (f"SELECT text FROM transcript WHERE topic='{here}' AND text LIKE '%never said%'",
                   f"SELECT text FROM transcript WHERE session_id='{here}' AND text LIKE '%never said%'"):
        assert not json.loads(said_beside(silent)).get('note'), silent
    # The word ``topic`` read, not compared, does not keep the line back.
    assert 'join a topic on transcript.topic' in said_beside("SELECT t.topic, t.text FROM transcript t JOIN sessions s ON s.session_id=t.session_id WHERE s.title='x'")
    # A title for each word, the usual join, keeps every word once.
    titled = "SELECT t.message_id, s.title FROM transcript t JOIN sessions s ON s.session_id=t.session_id WHERE t.text LIKE 'Quagga%'"
    ids = [row['message_id'] for row in json.loads(said_beside(titled))['rows']]
    assert len(ids) == len(set(ids)) == 5
    assert "Turns are the partner's too" in said_beside(f"SELECT reply FROM turns WHERE session_id='{here}'")
    for plain in ("SELECT text FROM transcript WHERE session_id='ses_main'", "SELECT content_text FROM messages WHERE session_id='sesk8m4q2p7x'"):
        assert 'note' not in json.loads(said_beside(plain))


def test_a_partners_past_is_read_through_indexes(talk, ask):  # noqa: F811
    """Its latest words come in the order of the index, beside its topics; another Session costs what it cost."""
    def plan(sql):
        return [row['detail'] for row in ask('EXPLAIN QUERY PLAN ' + sql)]

    for one in (f"session_id='{PERSON}'", "session_id='ses01J8XK5M8T'", "session_id='topaaaaaaaaaa'"):
        steps = plan(f'SELECT at, topic, text FROM transcript WHERE {one} ORDER BY at DESC')
        assert steps[0] == 'MERGE (UNION ALL)' and not [s for s in steps if re.match(r'SCAN (?!a\b|r\b|CONSTANT)', s)], steps
        words = [s for s in steps if s.startswith('SEARCH m ')]
        assert len(words) >= 3 and all(re.search(r'INDEX ix_messages_session_\w+ \(session_id=\?', s) for s in words), steps


def test_who_has_no_topics_does_not_pay_for_those_there_are(talk):  # noqa: F811
    from storage import read_only_query

    engine, owner, _ = talk

    def work():
        statement, count = "SELECT text FROM transcript WHERE session_id='ses01J8XK5M8T' ORDER BY at DESC LIMIT 50", [0]
        with sqlite3.connect(engine.url.database) as conn:
            conn.execute(f'CREATE TEMP VIEW transcript AS {read_only_query.transcript_view()}')
            conn.set_progress_handler(lambda: count.__setitem__(0, count[0] + 1), 1)
            conn.execute(statement).fetchall()
        return count[0]

    create(owner, 'main')
    few = work()
    for _ in range(20):
        create(owner, 'main')
    assert work() == few


@pytest.mark.asyncio
async def test_after_a_checkpoint_the_hint_leads_to_its_own_words(talk, ask, spoken):  # noqa: F811
    from modules.agents.vibey.context import VibeyContextHost

    engine, owner, wakes = talk
    here, other, _ = spoken
    host = VibeyContextHost(engine, environment=lambda _: {})
    hint = host.earlier_record(PERSON, 99)
    assert "Avibe's transcript view, session_id = 'ses_main'; `topic` says where." in hint and 'messages table' not in hint
    (line,) = [line for line in hint.splitlines() if line.startswith('vibe data query ')]
    argv = shlex.split(line)
    assert argv[:4] == ['vibe', 'data', 'query', '--sql'] and argv[5:] == ['--limit', '50', '--format', 'text']
    assert said(ask(argv[4])) == [(other, 'agent', 'Quagga elsewhere'), ('main', 'agent', 'Quagga aside answered'),
                                  (here, 'agent', 'Quagga promise: Friday'), ('main', 'user', 'Quagga aside'), (here, 'user', 'Quagga question')]
    # What was said after the first message it still has is not looked up again.
    send(owner, here, 'Quagga later', key='later')
    await begin(engine, wakes[2], 'turn_later')
    with engine.connect() as conn:
        heard = conn.exec_driver_sql("SELECT max(context_seq) FROM messages WHERE session_id=? AND content_text='Quagga later'", (PERSON,)).scalar()
    query = shlex.split(host.earlier_record(PERSON, heard - 1).splitlines()[-1])[4]
    assert said(ask(query))[:2] == [(here, 'user', 'Quagga later'), (other, 'agent', 'Quagga elsewhere')]
    await step(engine, 'turn_later', 'd', address=here, words='Quagga in its context')
    assert 'Quagga in its context' not in str(ask(query)) and len(ask(query)) == 6
    # The last input that went out of it may have come in the same instant as the first that stayed.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET delivered_at='2026-12-26T08:00:00Z' WHERE content_text IN ('Quagga aside', 'Quagga later')")
    query = shlex.split(host.earlier_record(PERSON, heard - 1).splitlines()[-1])[4]
    assert "at <= '2026-12-26T08:00:00Z'" in query and ('main', 'user', 'Quagga aside') in said(ask(query))
    # An ordinary Session is told what it was told before.
    assert "Avibe's messages table, session_id = 'sesk8m4q2p7x'. Tool outputs" in host.earlier_record('sesk8m4q2p7x', 7)
