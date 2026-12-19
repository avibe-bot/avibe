"""A normal fork exercises none of these boundaries: it creates a Session, runs tools and writes history."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

from alembic import command
import httpx
import pytest
from sqlalchemy import create_engine, event

from core.agent_core.agent.side_question import Question, Rejected, ask
from core.agent_core.ai.provider import ModelEndpoint, ModelRequest
from core.agent_core.ai.registry import create_adapter
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import AssistantMessage, Origin, TextBlock, ToolCallBlock, UserMessage
from core.agent_core.tools.base import ToolSpec
from core.handlers.session_digest import Digests
from core.services.digest_question import validate
from storage import migrations, session_digest as store
from storage.models import agent_sessions, metadata


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    engine = create_engine('sqlite:///' + str(tmp_path / 'state.db'))
    metadata.create_all(engine)
    with engine.begin() as conn:
        for sid, backend in [('parent', 'vibey'), ('other', 'codex')]:
            conn.execute(agent_sessions.insert().values(id=sid, session_anchor=sid, native_session_id=sid,
                status='active', agent_backend=backend, agent_variant='default', metadata_json='{}',
                created_at='now', updated_at='now'))
    yield engine
    engine.dispose()


@pytest.mark.asyncio
async def test_general_side_question_without_guards_denies_a_batch_and_never_sends_a_third_request():
    # Unlike a side Turn with a tool-round budget, even a repeated call cannot execute.
    requests = []
    calls = (ToolCallBlock('a', 'bash'), ToolCallBlock('b', 'write'))

    async def send(tail, _):
        requests.append(tail)
        return AssistantMessage(calls, Origin('anthropic', 'anthropic', 'model'), 'tool_use')

    with pytest.raises(Rejected, match='tools'):
        await ask(Question('Aside?', str, 'Denied'), send)
    assert len(requests) == 2
    assert requests[0] == (UserMessage((TextBlock('Aside?'),)),)
    assert [(x.tool_call_id, x.tool_name, x.is_error) for x in requests[1][2:]] == [('a', 'bash', True), ('b', 'write', True)]


VALID = '<digest><doing>Reading</doing><state>advancing | none</state></digest>'


@pytest.mark.parametrize('bad', ['extra' + VALID, VALID * 2, '<digest><doing>X</doing></digest>',
    VALID.replace('advancing', 'bad'), VALID.replace('</digest>', '<alien>x</alien></digest>'),
    VALID.replace('Reading', 'X' * 241), VALID.replace('</digest>', '<refs>asks | bad id | Why?</refs></digest>')])
def test_invalid_report_never_becomes_a_partial_status(bad):
    with pytest.raises(Rejected, match='invalid'):
        validate(bad)


def test_order_fences_and_cross_tag_warnings_do_not_waste_a_valid_answer():
    result = validate('```xml\n<digest><STATE>stuck | soon</STATE><doing>Waiting</doing>\n'
                      '<refs>asks | spoken | Which build?</refs></digest>\n```')
    assert result['tags'] == dict(doing='Waiting', state='stuck', refs='asks | spoken | Which build?',
                                  changed='', notes='')
    assert result['warnings'] == ['rule:R2'] and not result['ids_verified']
    empty = VALID.replace('</digest>', '<refs>none | none | none</refs></digest>')
    assert validate(empty)['tags']['refs'] == ''


def test_older_settings_writer_preserves_future_sections_and_enforces_integer_period(engine):
    # Keeping the digest knob in a separate write would erase future feature sections on rollback.
    with engine.begin() as conn:
        assert store.settings(conn) == {'enabled': False, 'digest': {'digest_cooldown_minutes': 10}}
        future = {'enabled': True, 'digest': {'threshold': 42}, 'wake': {'enabled': False}}
        conn.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                             ('experimental.session-whiteboard', json.dumps(future), 'now'))
        for invalid in (0, -2, 241, False, '10', 1.1):
            with pytest.raises(ValueError):
                store.update_settings(conn, {'digest': {'digest_cooldown_minutes': invalid}})
        store.update_settings(conn, {'digest': {'digest_cooldown_minutes': 1}})
        assert store.settings(conn) == {**future, 'digest': {'threshold': 42, 'digest_cooldown_minutes': 1}}
        now = datetime.now(timezone.utc)
        assert store.reserve(conn, 'parent', now)
        assert store.reserve(conn, 'parent', now + timedelta(minutes=1))


def test_indexed_reservation_survives_restart_and_only_the_latest_attempt_can_finish(engine):
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
        assert store.reserve(conn, 'parent', now)
    engine.dispose()
    later = now + timedelta(minutes=10)
    statements = []
    with engine.begin() as conn:
        event.listen(conn, 'before_cursor_execute', lambda c, cur, sql, params, *_: statements.append((sql, params)))
        assert not store.reserve(conn, 'parent', later - timedelta(microseconds=1))
        assert store.reserve(conn, 'parent', later)
        assert not store.finish(conn, 'parent', now, digest={'text': 'old'}, error=None)
        assert store.finish(conn, 'parent', later, digest={'text': 'new'}, error=None)
        assert not store.finish(conn, 'parent', later, digest=None, error='late')
        assert store.read_many(conn, ['parent', 'other'])['parent']['digest']['text'] == 'new'
        for sql, params in statements.copy():
            plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params)]
            assert not any('SCAN ' in step or 'TEMP B-TREE' in step for step in plan), plan
            assert any('SEARCH ' in step and 'INDEX' in step for step in plan), plan


def test_additive_upgrade_replay_downgrade_and_cascade_leave_the_parent_intact(tmp_path):
    path = tmp_path / 'test.sqlite'
    old, new = '20261219_0124', '20261219_0125'
    migrations.run_migrations(path, revision=old)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,"
                   "status,metadata_json,created_at,updated_at) VALUES ('old','vibey','default','a','n','active','{}','a','a')")
    migrations.run_migrations(path, revision=new)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO session_status VALUES('old','now','ready',NULL,'{}')")
    command.stamp(migrations.alembic_config(path), old)
    migrations.run_migrations(path, revision=new)
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA foreign_keys=ON')
        assert db.execute('SELECT session_id FROM session_status').fetchone() == ('old',)
        db.execute("DELETE FROM agent_sessions WHERE id='old'")
        assert not db.execute('SELECT * FROM session_status').fetchall()
        db.rollback()
    command.downgrade(migrations.alembic_config(path), old)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT id FROM agent_sessions').fetchone() == ('old',)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='session_status'").fetchone()


@pytest.mark.asyncio
async def test_no_upload_or_no_permission_never_opens_a_window(engine):
    service = Digests(engine, None)
    await service.initialize()
    assert service.sent is None
    assert (await service.refresh('parent', None, True))['code'] == 'switch_off'
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
    for sid, code in [('parent', 'no_request'), ('other', 'not_vibey'), ('invisible', 'not_visible')]:
        assert (await service.refresh(sid, None, True))['code'] == code
    with engine.connect() as conn:
        assert not store.read_many(conn, ['parent', 'other', 'invisible'])


def _events(hosted=False):
    frames = [dict(type='message_start', message=dict(type='message', role='assistant', model='m', id='1',
        content=[], usage=dict(input_tokens=123, output_tokens=1)))]
    if hosted:
        frames.append(dict(type='content_block_start', index=0,
                           content_block=dict(type='server_tool_use', name='web_search', id='srvtoolu_1', input={})))
    else:
        frames.extend([dict(type='content_block_start', index=0, content_block=dict(type='text', text='')),
            dict(type='content_block_delta', index=0, delta=dict(type='text_delta', text=VALID)),
            dict(type='content_block_stop', index=0),
            dict(type='message_delta', delta=dict(stop_reason='end_turn'), usage=dict(output_tokens=7)),
            dict(type='message_stop')])
    for frame in frames:
        yield f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n".encode()


@pytest.mark.asyncio
@pytest.mark.parametrize('hosted', [False, True])
async def test_only_confirmed_parent_wire_used_and_only_status_written_even_on_hosted_cut(engine, hosted):
    # A regenerated request would adopt pending bytes. A live Agent would append transcript/audit rows.
    parent, side, reads = [], [], []
    endpoint = ModelEndpoint('anthropic', 'http://local.invalid', 'm', 'unbound', provider='anthropic',
                             source_id='src_abcdefgh', source_identity='identity', via_hub=True)
    origin = dict(provider='anthropic', api='anthropic', model='m', source='src_abcdefgh')
    headers = {'x-avibe-served-hop': json.dumps(origin), 'content-type': 'text/event-stream'}

    async def upload(request):
        parent.append(json.loads(request.content))
        return httpx.Response(200, headers=headers, content=b''.join(_events()))

    class Hub:
        async def resolve(self, **kwargs):
            kwargs['attempt_observer']()
            side.append(kwargs['request'])
            return SimpleNamespace(handle=SimpleNamespace(stream=self.stream(), close_stream=self.close,
                                    outcome_available=False, observed=None), source_id='src_abcdefgh', model_id='m', outcome=None)

        async def stream(self):
            for frame in _events(hosted):
                yield frame
            reads.append('exhausted')

        async def close(self):
            reads.append('closed')

        async def _meter_call(self, **kwargs):
            pass

        async def settle_handle_outcome(self, *args, **kwargs):
            pass

    controller = SimpleNamespace(model_hub_runtime=SimpleNamespace(service=Hub()), config=SimpleNamespace(language='en'))
    service = Digests(engine, controller)
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
    await service.initialize()
    pending = {'type': 'object', 'properties': {}}
    request = ModelRequest(endpoint, 'actually sent', (UserMessage((TextBlock('Parent input'),)),),
                           (ToolSpec('bash', 'description', pending),), 8192)
    from dataclasses import replace
    request = replace(request, on_upload=service.sent.capture('parent', 'm', request, 7, ''))
    async with httpx.AsyncClient(transport=httpx.MockTransport(upload)) as client:
        adapter = create_adapter('anthropic', client=client, gateway=True)
        async for _ in adapter.stream(request, CancelToken()):
            pass
    pending['properties']['not_sent'] = {'type': 'boolean'}
    writes = []
    event.listen(engine, 'before_cursor_execute', lambda c, cur, sql, *_: writes.append(sql) if sql.upper().startswith(('INSERT', 'UPDATE', 'DELETE')) else None)
    result = await service.refresh('parent', None, True)
    assert result['code'] == ('vendor_cut' if hosted else 'done'), (result, reads, len(side))
    assert len(side) == 1
    assert side[0]['tools'] == parent[0]['tools'] and side[0]['system'] == parent[0]['system']
    assert side[0]['messages'][:-1] == parent[0]['messages']
    assert side[0]['messages'][-1]['role'] == 'user'
    assert all('session_status' in sql for sql in writes)
    assert 'closed' in reads
    if hosted:
        assert 'exhausted' not in reads
    else:
        assert result['digest']['usage']['output_tokens'] == 7
    await asyncio.sleep(0)
    assert (await service.refresh('parent', None, True))['code'] == ('cooling_none' if hosted else 'cooling')
