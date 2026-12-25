"""``vibe data query`` in a Turn that runs for somebody else than the Owner: what the page would show him, nothing beside it."""
import json
import sqlite3

import pytest

from storage import message_deliveries as store, messages_service, projects_service, restore_points
from storage import workbench_sessions_service as sessions
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.two_rooms import begin, step
from vibe.authorization import AuthorizationContext, instance_owner_context

PERSON = 'ses_main'
OTHERS = [AuthorizationContext(instance_role=role, subject='other', instance_id='inst', is_remote=True, instance_access_source=source)
          for role, source in (('viewer', 'email'), ('member', 'email'), ('owner', 'organization_group'))]
IDS = ['viewer', 'member', 'administrator']


def ask(sql, context):
    return run_read_only_query(sql, page_request=None, user_context=context).rows


@pytest.fixture
def told(talk, tmp_path):  # noqa: F811
    """The Owner's rooms, each with a word of its own and a draft."""
    engine, owner, wakes = talk
    with engine.begin() as conn:
        scope = projects_service.create_project(conn, str(tmp_path))['scope_id']
        chats = {name: sessions.create_session(conn, scope_id=place, agent_backend='vibey', title=f'Title of {name}')['id']
                 for name, place in (('private', None), ('shared', scope))}
        for name, sid in chats.items():
            messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='user', message_type='user',
                                    text=f'Words of {name}', metadata={'secret_key': 'hidden authority'})
    return engine, owner, wakes, chats


@pytest.mark.asyncio
@pytest.mark.parametrize('who', OTHERS, ids=IDS)
@pytest.mark.parametrize('returned', [False, True])
async def test_a_turn_for_somebody_else_reads_by_sql_what_his_page_shows(told, management_http, who, returned):  # noqa: F811
    from core.handlers import restore_points as handler
    from storage.context_return import switch

    engine, owner, wakes, chats = told
    topic = create(owner, 'main')
    if returned:  # A Session that went back to a restore point puts views of its own over the tables.
        with engine.begin() as conn:
            restore_points.set_enabled(conn, True)
            point = restore_points.save(conn, PERSON, handler.capture(conn, PERSON), kind='manual', label=None)
        switch(engine, PERSON, point, save_present=False)
    send(owner, topic, 'Words of the topic')
    tid = await begin(engine, wakes[0])
    await step(engine, tid, 'Step of the topic')
    await step(engine, tid, 'say', address=topic, words='Answer in the topic')
    assert end(engine, tid)
    with engine.begin() as conn:
        for sid in (*chats.values(), topic, PERSON):
            store.set_draft(conn, sid, 'Unsent draft')
        needed = {row[1]: 1 if 'INT' in row[2].upper() else '' for row in conn.exec_driver_sql('PRAGMA table_info(session_digests)').all()}
        values = {**needed, 'session_id': PERSON, 'mind': 'Memory of every room'}
        conn.exec_driver_sql(f"INSERT INTO session_digests ({','.join(values)}) VALUES ({','.join('?' * len(values))})", tuple(values.values()))

    everything = {name: str(ask(f'SELECT * FROM {name}', who)) for name in (
        'sessions', 'agent_sessions', 'messages', 'transcript', 'turns', 'session_turns', 'digests', 'session_digests')}
    if who.instance_role != 'viewer':  # Who manages the instance has its figures, and the steps of ordinary chats.
        everything.update((name, str(ask(f'SELECT * FROM {name}', who))) for name in (
            'tool_calls', 'cache_requests', 'request_uploads', '_cache_rows', 'skill_events', 'skill_usage_daily', 'skill_catalogs'))
    told_him = ' '.join(everything.values())
    for hidden in ('of the topic', 'in the topic', 'Step of', topic, 'Unsent draft', 'Memory of every room', 'hidden authority'):
        assert hidden not in told_him, hidden

    page = management_http(who.instance_role, access_source=who.instance_access_source)
    for name, sid in chats.items():
        may = page('GET', f'/api/sessions/{sid}/messages').status_code == 200
        assert (f'Words of {name}' in everything['messages'], f'Words of {name}' in everything['transcript']) == (may, may), name
        assert (f'Title of {name}' in everything['sessions'], f'Title of {name}' in everything['agent_sessions']) == (may, may), name
        assert (f'Words of {name}' in everything['digests']) == may

    # The Owner's own Turn sees all of it, as before.
    whole = str([ask(f'SELECT * FROM {name}', instance_owner_context()) for name in (*everything, 'agent_events')])
    assert all(word in whole for word in ('Words of the topic', 'Answer in the topic', 'Unsent draft', 'Memory of every room', 'Step of the topic'))


@pytest.mark.asyncio
async def test_what_woke_a_partner_keeps_its_text_from_others(told):
    engine, _, _, _ = told
    from tests.test_partner_topic_talk import accept, start
    from storage.background_turn_runs import run_update_event_transaction

    with engine.begin() as conn:
        row = store.insert_delivery(
            conn, delivery_id=store.new_delivery_id(), session_id=PERSON, priority='p1', state='queued', dispatch_text='Text of a letter',
            snapshot=store.message_snapshot(scope_id=None, session_id=PERSON, platform='avibe', author='harness', source='harness',
                                            message_type='harness', text='Text of a letter'))
    tid = start(engine, [row], 'turn_letter')
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, tid)
    sql = 'SELECT content_text AS t FROM messages UNION ALL SELECT text FROM transcript UNION ALL SELECT input FROM turns'
    assert 'Text of a letter' in str(ask(sql, instance_owner_context()))
    for who in OTHERS:
        assert 'Text of a letter' not in str(ask(sql, who))


@pytest.mark.parametrize('who', OTHERS, ids=IDS)
def test_every_other_table_is_closed_also_one_that_comes_tomorrow(told, who):
    engine, _, _, _ = told
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE comes_tomorrow (words TEXT)')
        conn.exec_driver_sql("INSERT INTO comes_tomorrow VALUES ('new')")
        tables = conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").scalars().all()
    assert ask('SELECT words FROM comes_tomorrow', instance_owner_context()) == [{'words': 'new'}]
    open_ones = {'messages', 'agent_sessions', 'session_turns', 'session_digests'}
    skills = {'skill_catalogs', 'skill_usage_daily'} if who.instance_role != 'viewer' else set()
    for table in tables:
        for sql in (f'SELECT * FROM "{table}"', f'SELECT * FROM main."{table}"'):
            if table in skills or (table in open_ones and 'main.' not in sql):
                ask(sql, who)
                continue
            with pytest.raises(ReadOnlyQueryError):
                ask(sql, who)


@pytest.mark.parametrize('sql', [
    'WITH messages AS (SELECT * FROM main.messages) SELECT * FROM messages',
    'WITH transcript AS (SELECT * FROM main.agent_messages) SELECT * FROM transcript',
    'WITH sessions AS (SELECT composer_draft_text FROM main.agent_sessions) SELECT * FROM sessions',
    'SELECT (SELECT value_json FROM state_meta LIMIT 1) FROM messages',
    'SELECT * FROM messages WHERE EXISTS (SELECT 1 FROM vault_requests)',
    "SELECT reader_may('ses_main')",
    'SELECT * FROM sqlite_temp_master', 'WITH tool_calls AS (SELECT * FROM main.agent_events) SELECT * FROM tool_calls',
])
def test_no_way_of_writing_it_reaches_past_the_open_ones(told, sql):
    for who in OTHERS:
        with pytest.raises(ReadOnlyQueryError):
            ask(sql, who)
