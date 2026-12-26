"""A partner's past is read in one place: what it heard and said, in its main chat and in every topic, each word once.

Owner, 2026-12-26: an Agent must not have to search two places for its memory. After a checkpoint a partner is pointed
to ``transcript`` by its own id, so its promises in a topic have to stand there.
"""
import json
import re
import shlex
from pathlib import Path

import pytest

from storage import topic_list_setting
from storage.pagination import PageRequest
from storage.read_only_query import run_read_only_query
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.two_rooms import begin, hear, step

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
    # Each line carries what its messages show: the number of the address, and for his words the place in its context.
    assert all(row['number'] for row in rows) and [row['context_seq'] is None for row in rows] == [False, False, True, True, True]
    assert {row['turn_id'] for row in rows if row['role'] == 'agent'} == {tid}
    # Without an id, each word once, by whom it was heard and said.
    everywhere = ask('SELECT * ' + by_time.format(''))
    assert said(everywhere) == whole and {row['session_id'] for row in everywhere} == {PERSON}
    # One topic, both sides, by its address or by its id as ``sessions`` lists it.
    topic = [word for word in whole if word[0] == here]
    for one in (f"topic='{here}'", f"session_id='{here}'", f"\"session_id\" IN ('{here}')", f"session_id='{PERSON}' AND topic='{here}'"):
        assert said(ask('SELECT * ' + by_time.format('AND ' + one))) == topic, one
    assert said(ask('SELECT * ' + by_time.format("AND topic='main'"))) == [word for word in whole if word[0] == 'main']
    for number in {row['number'] for row in rows}:
        assert len(ask(f'SELECT text FROM transcript WHERE number={number}')) == 1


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
@pytest.mark.parametrize('kind', ['user', 'annotation', 'harness'])
async def test_after_a_return_a_partner_does_not_recall_what_it_forgot(talk, ask, monkeypatch, kind):  # noqa: F811
    """The topic still shows the words, with a line that says so. By its own id the partner is not given them back."""
    from storage import context_return, message_deliveries, restore_points
    from tests.test_restore_points import _save

    engine, owner, wakes = talk
    monkeypatch.setattr(restore_points, 'RESTORE_POINT_RETURN_ENABLED', True, raising=False)
    here = create(owner, 'main')
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    for n, word in enumerate(('kept', 'forgotten')):
        if kind == 'user':
            send(owner, here, f'Quagga {word} question', key=word)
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
    context_return.switch(engine, PERSON, point, save_present=False)
    words = "SELECT text FROM transcript WHERE text LIKE 'Quagga%' AND {} ORDER BY at"
    kept = [{'text': f'Quagga kept {side}'} for side in ('question', 'promise')]
    for one in (f"session_id='{PERSON}'", f"topic='{here}'", '1'):
        assert ask(words.format(one)) == kept, one
    assert len(ask(words.format(f"session_id='{here}'"))) == 4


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
        "messages keeps what ses_main says in a topic under the topic's id. transcript has all of it under "
        "session_id = 'ses_main', with a topic column.")
    assert "transcript has all of it" in json.loads(said_beside(raw))['note']
    # ``sessions`` and ``digests`` list a topic by its own id, so a join on ``session_id`` finds none of its words.
    joined = 'SELECT t.text FROM {} s JOIN transcript t ON t.{}=s.session_id WHERE s.session_id=(SELECT id FROM agent_sessions WHERE id GLOB \'{}\')'
    for listing in ('sessions', 'digests'):
        assert 'join a topic on transcript.topic' in said_beside(joined.format(listing, 'session_id', here[:12] + '*'))
        answer = json.loads(said_beside(joined.format(listing, 'topic', here[:12] + '*')))
        assert {row['text'] for row in answer['rows']} == {'Quagga question', 'Quagga promise: Friday'} and 'note' not in answer
    # That join with the id written out, and the two ways that name none of ``transcript``'s own columns.
    for once in (f"SELECT t.text FROM transcript t JOIN sessions s ON t.topic=s.session_id WHERE s.session_id='{here}'",
                 f"SELECT text FROM transcript WHERE topic IN (SELECT session_id FROM sessions WHERE session_id='{here}')",
                 f"SELECT t.text, s.title FROM transcript t JOIN sessions s ON s.session_id=t.session_id WHERE t.session_id='{here}'"):
        answer = json.loads(said_beside(once))
        assert len(answer['rows']) == 2 and 'note' not in answer, once
    for none in (f"SELECT text FROM transcript WHERE '{here}'=session_id",
                 f"SELECT text FROM transcript WHERE session_id='{here}' AND turn_id IN (SELECT turn_id FROM turns)"):
        answer = json.loads(said_beside(none))
        assert not answer['rows'] and 'join a topic on transcript.topic' in answer['note'], none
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
        assert sum('ix_messages_session_transcript_id (session_id=?)' in s for s in steps) == 3, steps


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
    assert argv[:4] == ['vibe', 'data', 'query', '--sql'] and argv[5:] == ['--format', 'text']
    assert said(ask(argv[4])) == [(other, 'agent', 'Quagga elsewhere'), ('main', 'agent', 'Quagga aside answered'),
                                  (here, 'agent', 'Quagga promise: Friday'), ('main', 'user', 'Quagga aside'), (here, 'user', 'Quagga question')]
    # What still stands in its context is not looked up again.
    send(owner, here, 'Quagga later', key='later')
    await begin(engine, wakes[2], 'turn_later')
    with engine.connect() as conn:
        heard = conn.exec_driver_sql("SELECT max(context_seq) FROM messages WHERE session_id=? AND content_text='Quagga later'", (PERSON,)).scalar()
    query = shlex.split(host.earlier_record(PERSON, heard - 1).splitlines()[-1])[4]
    assert 'Quagga later' not in str(ask(query)) and len(ask(query)) == 5
    # An ordinary Session is told what it was told before.
    assert "Avibe's messages table, session_id = 'sesk8m4q2p7x'. Tool outputs" in host.earlier_record('sesk8m4q2p7x', 7)
