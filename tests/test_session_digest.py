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

from core.agent_core.agent.side_question import Guards, Question, Rejected, ask
from core.agent_core.ai.provider import ModelEndpoint, ModelRequest
from core.agent_core.ai.registry import create_adapter
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import AssistantMessage, Origin, TextBlock, ToolCallBlock, UserMessage
from core.agent_core.tools.base import ToolSpec
from core.handlers.session_digest import Digests, handle
from modules.agents.vibey.side_question import _append
from vibe.authorization import instance_owner_context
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


VALID = '{"doing":"Reading","state":"advancing","attention":"none"}'


# The eight contract examples cover output variations seen on actual providers.
@pytest.mark.parametrize("answer,expected", [
    # J1: mid-PR waiting on CI
    ('{"doing": "Fixing the cooldown check in PR #5821; the fix is pushed and CI is running.",\n'
     ' "state": "healthy-wait", "attention": "none",\n'
     ' "refs": [{"relation": "holds", "ref": "#5821", "text": "PR open at head 3f9c2ab41d"},\n'
     '          {"relation": "waits-on", "ref": "external", "text": "required checks on 3f9c2ab41d"},\n'
     '          {"relation": "waits-on", "ref": "avibe-bot/avibe#5847", "text": "the Codex re-review"}],\n'
     ' "changed": ["Pushed 3f9c2ab41d with the cooldown fix", "Asked for the Codex re-read"],\n'
     ' "notes": "Low risk: the clock stub in the cooldown test may be flaky on CI."}',
     {'state': 'healthy-wait',
      'attention': 'none',
      'doing': 'Fixing the cooldown check in PR #5821; the fix is pushed and CI is running.',
      'refs': [{'relation': 'holds', 'ref': '#5821', 'text': 'PR open at head 3f9c2ab41d'},
               {'relation': 'waits-on', 'ref': 'external', 'text': 'required checks on 3f9c2ab41d'},
               {'relation': 'waits-on', 'ref': 'avibe-bot/avibe#5847', 'text': 'the Codex re-review'}],
      'changed': ['Pushed 3f9c2ab41d with the cooldown fix', 'Asked for the Codex re-read'],
      'notes': 'Low risk: the clock stub in the cooldown test may be flaky on CI.',
      'warnings': []}),
    # J2: blocked on the owner; a copied mention in a ref and in a text; arrow and comparison in text
    ('{"doing": "Publishing the release notes; the signing step needs an approval -> waiting for @<bot:product> '
     'to relay it.",\n'
     ' "state": "needs-owner", "attention": "soon",\n'
     ' "refs": [{"relation": "blocked-on", "ref": "vrq_8f2c1d9a", "text": "signing request pending since '
     '13:10"},\n'
     '          {"relation": "waits-on", "ref": "owner", "text": "approval of vrq_8f2c1d9a"},\n'
     '          {"relation": "asks", "ref": "#<ses4m8k2q9x1a>", "text": "should I ship if n > 1 notes fail?"}],\n'
     ' "changed": [], "notes": "Medium risk if not approved today (guess)."}',
     {'state': 'needs-owner',
      'attention': 'soon',
      'doing': 'Publishing the release notes; the signing step needs an approval -> waiting for bot:product to '
               'relay it.',
      'refs': [{'relation': 'blocked-on', 'ref': 'vrq_8f2c1d9a', 'text': 'signing request pending since 13:10'},
               {'relation': 'waits-on', 'ref': 'owner', 'text': 'approval of vrq_8f2c1d9a'},
               {'relation': 'asks', 'ref': 'ses4m8k2q9x1a', 'text': 'should I ship if n > 1 notes fail?'}],
      'notes': 'Medium risk if not approved today (guess).',
      'warnings': []}),
    # J3: quiet and finished; empty lists; refs a number-like value stays as given
    ('{"doing": "Finished the docs fix and delivered the final report.", "state": "done", "attention": "none",\n'
     ' "refs": [], "changed": [], "notes": ""}',
     {'state': 'done', 'attention': 'none', 'refs': [], 'changed': [], 'notes': '', 'warnings': []}),
    # J4: unknown state and attention values map to unknown / none, raw kept, warnings
    ('{"doing": "Waiting for the build.", "state": "blocked", "attention": "high", "refs": [], "changed": [], '
     '"notes": ""}',
     {'state': 'unknown',
      'attention': 'none',
      'raw': {'state': 'blocked', 'attention': 'high'},
      'warnings': ['bad_state', 'bad_attention']}),
    # J5: prose before and after, a code fence, `needs_owner` spelling, a bare number as ref
    ('Here is my digest:\n'
     '```json\n'
     '{"doing": "Reviewing the migration PR.", "state": "Needs_Owner", "attention": "Soon",\n'
     ' "refs": [{"relation": "asks", "ref": "owner", "text": "which schema version to target"},\n'
     '          {"relation": "holds", "ref": 5822, "text": "open PR"}]}\n'
     '```\n'
     'Let me know if you need more.',
     {'state': 'needs-owner',
      'attention': 'soon',
      'refs': [{'relation': 'asks', 'ref': 'owner', 'text': 'which schema version to target'},
               {'relation': 'holds', 'ref': '5822', 'text': 'open PR'}],
      'warnings': []}),
    # J6: over-long doing, 14 refs, 5 changed items: cut and warn
    ('{"doing": '
     '"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", '
     '"state": "advancing", "attention": "none", "refs": [{"relation": "holds", "ref": "#1", "text": "pr 1"}, '
     '{"relation": "holds", "ref": "#2", "text": "pr 2"}, {"relation": "holds", "ref": "#3", "text": "pr 3"}, '
     '{"relation": "holds", "ref": "#4", "text": "pr 4"}, {"relation": "holds", "ref": "#5", "text": "pr 5"}, '
     '{"relation": "holds", "ref": "#6", "text": "pr 6"}, {"relation": "holds", "ref": "#7", "text": "pr 7"}, '
     '{"relation": "holds", "ref": "#8", "text": "pr 8"}, {"relation": "holds", "ref": "#9", "text": "pr 9"}, '
     '{"relation": "holds", "ref": "#10", "text": "pr 10"}, {"relation": "holds", "ref": "#11", "text": "pr '
     '11"}, {"relation": "holds", "ref": "#12", "text": "pr 12"}, {"relation": "holds", "ref": "#13", "text": '
     '"pr 13"}, {"relation": "holds", "ref": "#14", "text": "pr 14"}], "changed": ["a", "b", "c", "d", "e"], '
     '"notes": ""}',
     {'state': 'advancing', 'warnings': ['too_long:doing', 'too_many:refs', 'too_many:changed']}),
    # J7: repairable: trailing commas and a raw line break inside a string
    ('{"doing": "Rebasing the branch.", "state": "stuck", "attention": "notice",\n'
     ' "refs": [{"relation": "blocked-on", "ref": "external", "text": "the CI queue",},],\n'
     ' "changed": ["rebased",],\n'
     ' "notes": "The queue is long,\n'
     'so this may take an hour.",}',
     {'state': 'stuck',
      'attention': 'notice',
      'refs': [{'relation': 'blocked-on', 'ref': 'external', 'text': 'the CI queue'}],
      'changed': ['rebased'],
      'notes': 'The queue is long,\nso this may take an hour.',
      'warnings': ['repaired']}),
    # J8: plain text with no object (single-quoted pseudo-object): lands as prose in notes
    ("{'doing': 'Waiting for CI.', 'state': 'stuck', 'attention': 'none'}",
     {'doing': '',
      'state': 'unknown',
      'attention': 'none',
      'refs': [],
      'changed': [],
      'notes': "{'doing': 'Waiting for CI.', 'state': 'stuck', 'attention': 'none'}",
      'warnings': ['unparsed']}),
])
def test_json_digest_lands_fields_even_if_the_wire_format_is_broken(answer, expected):
    from core.services.digest_question import _read
    fields = _read(answer)
    assert {key: fields[key] for key in expected} == expected


def test_record_preserves_roster_lines_without_exposing_control_characters_or_active_mentions(engine):
    result = validate('```json\n{"doing":"Reading #<ses123>","state":"stuck","attention":"soon",'
                      '"refs":[{"relation":"asks","ref":"spoken","text":"Which build?"}]}\n```')
    assert result['tags'] == dict(doing='Reading ses123', state='stuck', changed='', notes='')
    result['refs'][0].update(ref='one|two', text='Which | build?')
    with engine.begin() as conn:
        now = datetime.now(timezone.utc)
        store.update_settings(conn, {'enabled': True})
        assert store.reserve(conn, 'parent', now)
        assert store.finish(conn, 'parent', now, digest=result, error=None)
        stored = json.loads(conn.exec_driver_sql('SELECT digest_json FROM session_status').scalar_one())
        assert 'refs' not in stored['tags'] and stored['refs'] == result['refs']
        record = store.read(conn, 'parent')['digest']
        assert record['refs_items'] == stored['refs']
        assert record['tags']['refs'] == 'asks | one two | Which   build?'
    assert result['warnings'] == ['rule:R2'] and not result['ids_verified']
    assert validate('prose\r\nreason\rspoof\x1b')['text'] == 'prose\nreasonspoof'
    assert validate('unstructured text')['tags']['notes'] == 'unstructured text'
    assert validate('{"doing":"\\u001bunsafe"}')['tags']['doing'] == 'unsafe'


def test_only_retained_reference_items_affect_warnings_and_fields_are_bounded_before_reuse():
    # A count cap alone let a single large id dominate the roster and next request.
    row = dict(relation='holds', ref='artifact', text='testing')
    answer = dict(doing='testing', state='done', attention='none',
                  refs=[row] * 12 + [dict(relation='bad', text='x' * 241), False])
    result = validate(json.dumps(answer))
    assert result['warnings'] == ['too_many:refs'] and result['refs'] == [row] * 12
    result = validate(json.dumps(dict(answer, state='s' * 100, attention='a' * 100,
                                      refs=[dict(row, relation='r' * 100, ref='i' * 300)])))
    assert result['raw'] == {'state': 's' * 64, 'attention': 'a' * 64}
    assert result['refs'][0]['ref'] == 'i' * 120
    assert result['refs'][0]['raw_relation'] == 'r' * 64
    assert 'too_long:refs' in result['warnings']


def test_nested_mentions_are_inert_in_display_text_and_decoded_fields():
    # Normalizing once leaves another active mention, including after JSON unescaping.
    result = validate(r'{"doing":"@<\u0040<bot:main>>","notes":"#<#<#<ses123>>>",'
                      r'"changed":["@<@<bot:main>>"],"refs":[{"relation":"holds","ref":"#<\u0023<ses123>>"}]}')
    assert '@<bot:main>' not in result['text'] and '#<ses123>' not in result['text']
    assert result['tags']['doing'] == result['tags']['changed'] == 'bot:main'
    assert result['tags']['notes'] == result['refs'][0]['ref'] == 'ses123'


def test_chat_codec_cannot_insert_a_second_system_message_in_the_middle_of_history():
    # Chat inserts a system role even when rendering a tail alone. Other adapters don't.
    from core.agent_core.ai.openai_chat import build_chat_payload
    endpoint = ModelEndpoint('openai_chat', 'http://local.invalid', 'm', 'unbound')
    req = ModelRequest(endpoint, '', (UserMessage((TextBlock('Aside?'),)),), (), 100)
    parent = b'{"messages":[{"role":"system","content":"Original"},{"role":"user","content":"Old"}]}'
    payload = _append(parent, json.dumps(build_chat_payload(req, req.messages)).encode(), 'openai_chat', Guards())
    assert [m['role'] for m in payload['messages']] == ['system', 'user', 'user']


def test_older_settings_writer_preserves_future_sections_and_enforces_integer_period(engine):
    # Keeping the digest knob in a separate write would erase future feature sections on rollback.
    with engine.begin() as conn:
        assert store.settings(conn) == {'enabled': False, 'digest': {'digest_cooldown_minutes': 10},
                                        'rooms': {'enabled': False}}
        future = {'enabled': True, 'digest': {'threshold': 42}, 'wake': {'enabled': False}}
        conn.exec_driver_sql('INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                             ('experimental.session-whiteboard', json.dumps(future), 'now'))
        for invalid in (0, -2, 241, False, '10', 1.1):
            with pytest.raises(ValueError):
                store.update_settings(conn, {'digest': {'digest_cooldown_minutes': invalid}})
        assert store.settings(conn)['rooms'] == {'enabled': False}
        store.update_settings(conn, {'rooms': {'enabled': True}})
        store.update_settings(conn, {'digest': {'digest_cooldown_minutes': 1}})
        assert store.settings(conn) == {**future, 'digest': {'threshold': 42, 'digest_cooldown_minutes': 1},
                                        'rooms': {'enabled': True}}
        now = datetime.now(timezone.utc)
        assert store.reserve(conn, 'parent', now)
        assert store.reserve(conn, 'parent', now + timedelta(minutes=1))


@pytest.mark.parametrize('role', ['owner', 'member'])
def test_whiteboard_api_only_owner_can_patch_rooms_without_changing_other_sections(engine, tmp_path, monkeypatch, role):
    # The storage tests cannot catch a settings route filtering out new sections, or
    # accidentally letting a Member cross the Owner-only read or write boundary.
    from tests.test_source_filter_log import _client
    from vibe import internal_client, ui_server

    controller = SimpleNamespace(agent_service=SimpleNamespace(agents={'vibey': SimpleNamespace(digests=Digests(engine, None))}))
    client, options = _client(tmp_path, role)
    monkeypatch.setattr(ui_server, '_projects_engine', lambda: engine)
    monkeypatch.setattr(internal_client, 'session_digest', lambda data: handle(controller, data))
    path = '/api/settings/experimental/session-whiteboard'
    if role != 'owner':
        assert client.get(path, **options).status_code == 403
        assert client.put(path, json={'rooms': {'enabled': True}}, **options).status_code == 403
        return
    before = client.get(path, **options).get_json()
    assert before == {'enabled': False, 'digest': {'digest_cooldown_minutes': 10}, 'rooms': {'enabled': False}}
    for invalid in (None, [], {'enabled': 1}, {'enabled': 'true'}, {'enabled': None}, {'other': False}):
        assert client.put(path, json={'enabled': True, 'rooms': invalid}, **options).status_code == 400
    assert client.get(path, **options).get_json() == before
    patch = {'rooms': {'enabled': True}}
    assert client.put(path, json=patch, **options).get_json() == {**before, **patch}
    assert client.get(path, **options).get_json() == {**before, **patch}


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


def test_additive_upgrade_replay_and_downgrade_leave_the_parent_intact(tmp_path):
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
        assert db.execute('SELECT session_id FROM session_status').fetchone() == ('old',)
    command.downgrade(migrations.alembic_config(path), old)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT id FROM agent_sessions').fetchone() == ('old',)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='session_status'").fetchone()


def test_digest_run_upgrade_retention_and_downgrade(tmp_path):
    """Old measurements expire via a day index; a boundary-day run and its Session survive."""
    path = tmp_path / 'runs.sqlite'
    parent, head = '20261221_0133', '20261221_0134'
    migrations.run_migrations(path, revision=parent)
    migrations.run_migrations(path, revision=head)
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    database = create_engine('sqlite:///' + str(path))
    with database.begin() as conn:
        conn.execute(agent_sessions.insert().values(id='p', session_anchor='p', native_session_id='p',
            status='active', agent_backend='vibey', agent_variant='default', metadata_json='{}',
            created_at='now', updated_at='now'))
        for age in (91, 90):
            at = now - timedelta(days=age)
            store.record_run(conn, session_id='p', started_at=at, finished_at=at, outcome='ready', model='m')
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + store._PRUNE_RUNS, (now.isoformat(),))]
        assert any('ix_session_digest_runs_day_session (started_at<?)' in line for line in plan), plan
        assert not any('SCAN session_digest_runs' in line or 'TEMP B-TREE' in line for line in plan), plan
    assert store.maintain_runs(database, now=now) == 1
    with database.connect() as conn:
        assert conn.exec_driver_sql('SELECT started_at FROM session_digest_runs').scalar_one() == (now - timedelta(days=90)).isoformat()
    database.dispose()
    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT id FROM agent_sessions').fetchone() == ('p',)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='session_digest_runs'").fetchone()


def test_session_reclamation_deletes_the_ledger_and_late_completion_cannot_recreate_it(engine):
    from sqlalchemy import select
    from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows

    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
        assert store.reserve(conn, 'parent', now)
        store.record_run(conn, session_id='parent', started_at=now, finished_at=now, outcome='ready', model='m')
        target = select(agent_sessions.c.id).where(agent_sessions.c.id == 'parent')
        assert _delete_agent_session_rows(conn, target, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None) == 1
        assert not conn.exec_driver_sql('SELECT 1 FROM session_digest_runs').first()
        assert not store.finish(conn, 'parent', now, digest={'text': 'late'}, error=None)
        assert store.read(conn, 'parent') is None


@pytest.mark.asyncio
async def test_no_upload_or_no_permission_never_opens_a_window(engine):
    service = Digests(engine, None)
    await service.initialize()
    assert service.sent is None
    assert (await service.refresh('parent', None, True, authority=instance_owner_context()))['code'] == 'switch_off'
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
    for sid, code in [('parent', 'no_request'), ('other', 'not_vibey'), ('invisible', 'not_visible')]:
        assert (await service.refresh(sid, None, True, authority=instance_owner_context()))['code'] == code
    with engine.connect() as conn:
        assert not store.read_many(conn, ['parent', 'other', 'invisible'])


def _capture(service, sid='parent', identity='identity'):
    ep = ModelEndpoint('anthropic', 'http://local.invalid', 'm', 'unbound', provider='anthropic',
                       source_id='src_abcdefgh', source_identity=identity, via_hub=True)
    return service.sent.capture(sid, 'm', ModelRequest(ep, '', (), (), 100), 7, '')


@pytest.mark.asyncio
@pytest.mark.parametrize('code,source,identity,detail', [
    ('too_large', 'src_abcdefgh', 'identity', '33 MB, over the 32 MB'),
    ('source_changed', None, 'identity', 'model connection'),
    ('source_changed', 'src_ijklmnop', 'identity', 'model connection'),
    ('source_changed', 'src_abcdefgh', None, 'model connection'),
    ('evicted', 'src_abcdefgh', 'identity', 'memory bound'),
])
async def test_refresh_explains_discarded_upload_instead_of_reusing_old_input_or_claiming_none_sent(
    engine, code, source, identity, detail,
):
    service = Digests(engine, None)
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
    await service.initialize()
    uploaded, measured = _capture(service)
    await uploaded(b'old', 'src_abcdefgh')
    if code == 'evicted':
        for i in range(256):
            upload, _ = _capture(service, str(i))
            await upload(b'new', source)
        assert len(service.sent.latest) == 256 and '0' in service.sent.latest
    else:
        upload, _ = _capture(service, identity=identity)
        # An unverified source takes precedence even when the body is also too large.
        oversized = code == 'too_large' or source is None
        await upload(b'x' * (32 * 1024**2 + 1) if oversized else b'new', source)
    measured(42)  # Late usage cannot reinstate a discarded prefix.
    assert 'parent' not in service.sent.latest
    reply = await service.refresh('parent', None, False, authority=instance_owner_context())
    assert reply['code'] == code
    assert reply['ok'] is False and reply['session_id'] == 'parent'
    assert detail in reply['message'] and reply['message'].splitlines() == [reply['message']]
    if code == 'too_large':
        assert (reply['size_bytes'], reply['cap_bytes']) == (33_554_433, 33_554_432)
    else:
        assert 'size_bytes' not in reply and 'cap_bytes' not in reply
    with engine.connect() as conn:
        assert store.read(conn, 'parent') is None


@pytest.mark.asyncio
async def test_idle_wire_expires_on_read_capture_and_sweep_without_late_usage_reviving_it(engine, monkeypatch):
    import weakref
    from modules.agents.vibey import side_question

    now = 0.0
    monkeypatch.setattr(side_question, 'monotonic', lambda: now)
    service = Digests(engine, None)
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
    await service.initialize()
    upload, measured = _capture(service)
    await upload(b'x' * 1024**2, 'src_abcdefgh')
    prefix = weakref.ref(service.sent.latest['parent'])
    assert service.sent.size == 1024**2
    now = 900.0
    reply = await service.refresh('parent', None, False, authority=instance_owner_context())
    assert reply['code'] == 'evicted'
    measured(42)
    assert prefix() is None and service.sent.size == 0

    await upload(b'old', 'src_abcdefgh')
    now += 899.0
    measured(7)
    assert service.sent.latest['parent'].input_tokens == 7
    now += 1.0
    fresh, _ = _capture(service, 'fresh')
    assert service.sent.size == 0
    await fresh(b'new', 'src_abcdefgh')
    assert service.sent.prune_expired(now + 899) == 0
    assert service.sent.prune_expired(now + 900) == 1
    assert service.sent.size == 0 and not service.sent.latest


@pytest.mark.asyncio
async def test_archiving_session_forgets_its_wire_immediately(engine, monkeypatch):
    from contextlib import nullcontext
    from core.controller import Controller

    controller = object.__new__(Controller)
    service = Digests(engine, controller)
    service.configure(True)
    controller.agent_service = SimpleNamespace(agents={'vibey': SimpleNamespace(digests=service)})
    monkeypatch.setattr('core.controller._sqlite_engine_scope', lambda: nullcontext(engine))
    upload, _ = _capture(service)
    await upload(b'parent', 'src_abcdefgh')
    assert (await controller.archive_session('parent'))['status'] == 'archived'
    assert not service.sent.latest and not service.sent.misses and service.sent.size == 0


@pytest.mark.asyncio
async def test_four_32_mib_uploads_fit_and_one_more_byte_evicts_only_the_oldest(engine):
    service = Digests(engine, None)
    service.configure(True)
    body = b'x' * (32 * 1024**2)  # Share one buffer; capacity counts each Session's wire.
    for sid in ('parent', 'b', 'c', 'd'):
        upload, _ = _capture(service, sid)
        await upload(body, 'src_abcdefgh')
    assert service.sent.size == 128 * 1024**2
    assert list(service.sent.latest) == ['parent', 'b', 'c', 'd']
    upload, _ = _capture(service, 'e')
    await upload(b'x', 'src_abcdefgh')
    assert list(service.sent.latest) == ['b', 'c', 'd', 'e']
    assert service.sent.size == 96 * 1024**2 + 1
    assert service.sent.misses == {'parent': 'evicted'}


@pytest.mark.asyncio
async def test_capture_reasons_are_bounded_and_cannot_survive_replacement_reset_restore_or_switch_off(engine):
    service = Digests(engine, None)
    service.configure(True)
    upload, _ = _capture(service)
    await upload(b'bad', None)
    await upload(b'good', 'src_abcdefgh')
    assert not service.sent.misses and service.sent.latest['parent'].wire == b'good'
    for i in range(257):
        reject, _ = _capture(service, str(i))
        await reject(b'bad', None)
    assert len(service.sent.misses) == 256 and '0' not in service.sent.misses
    assert service.sent.size == 4 and 'parent' in service.sent.latest
    service.forget('256')  # Both reset and restore use this boundary.
    assert '256' not in service.sent.misses and '255' in service.sent.misses
    service.configure(False)
    service.configure(True)
    await upload(b'late', None)
    assert not service.sent.misses and not service.sent.latest


@pytest.mark.asyncio
async def test_controller_rechecks_ipc_role_and_hides_inaccessible_targets_before_backend_or_window(engine):
    # Roster visibility alone never looked at Project or Owner-only Bot access. Neither a
    # supplied caller Session id nor this controller's ambient Owner may confer authority.
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
    _pair_instance()
    service = Digests(engine, None)
    controller = SimpleNamespace(agent_service=SimpleNamespace(agents={'vibey': SimpleNamespace(digests=service)}))
    local = {'kind': 'local'}
    member = {'kind': 'remote', 'resource_user_context': _snapshot('member')}
    viewer = {'kind': 'remote', 'resource_user_context': _snapshot('viewer')}
    for authority in [None, {}, viewer, member]:
        assert (await handle(controller, {'authority': authority, 'settings': {'enabled': True}}))['code'] == 'not_owner'
    assert (await handle(controller, {'authority': local, 'settings': {'enabled': True}}))['enabled']
    assert (await handle(controller, dict(authority=member, session_id='parent')))['code'] == 'no_request'
    assert (await handle(controller, dict(authority=viewer, session_id='parent')))['code'] == 'not_visible'
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='other'")
        conn.exec_driver_sql("UPDATE agent_sessions SET id='ses_main' WHERE id='parent'")
    for authority, sid in [(None, 'ses_main'), ({}, 'ses_main'), (viewer, 'ses_main'), (member, 'ses_main'),
                           (local, 'other'), (local, 'missing'), (local, ''), (local, 'bad\rid')]:
        reply = await handle(controller, dict(authority=authority, caller='ses_main', session_id=sid))
        assert reply['code'] == 'not_visible' and '  ' not in reply['message']
    assert (await handle(None, dict(authority=local, session_id='x')))['code'] == 'unavailable'
    assert (await handle(None, dict(authority=local, settings={})))['code'] == 'unavailable'


@pytest.mark.asyncio
@pytest.mark.parametrize('admitted', [False, True])
async def test_local_refusal_withdraws_but_cancellation_after_admission_leaves_a_failed_window(engine, admitted):
    # A pre-admission Hub error used to turn into 'stale'; a cancelled provider call wrote
    # ready with no report. Exercise settlement across both sides of the admission signal.
    async def resolve(**kwargs):
        if admitted:
            kwargs['attempt_observer']()
            raise asyncio.CancelledError
        return SimpleNamespace(outcome='refused')

    controller = SimpleNamespace(model_hub_runtime=SimpleNamespace(service=SimpleNamespace(resolve=resolve)),
                                 config=SimpleNamespace(language='en'))
    service = Digests(engine, controller)
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
    await service.initialize()
    ep = ModelEndpoint('anthropic', 'http://local.invalid', 'm', 'unbound', provider='anthropic',
                       source_id='src_abcdefgh', source_identity='identity', via_hub=True)
    request = ModelRequest(ep, '', (), (), 100)
    uploaded, _ = service.sent.capture('parent', 'm', request, 7, '')
    await uploaded(b'{"messages":[{"role":"user","content":"Old"}]}', ep.source_id)
    refresh = service.refresh('parent', None, True, authority=instance_owner_context())
    if admitted:
        with pytest.raises(asyncio.CancelledError):
            await refresh
    else:
        result = await refresh
        assert 'provider returned an error' in result['message']
    with engine.connect() as conn:
        row = store.read(conn, 'parent')
        if admitted:
            assert row['status'] == 'failed' and row['error'] == 'interrupted' and not row['digest']
        else:
            assert row is None


@pytest.mark.asyncio
@pytest.mark.parametrize('stop, count, fence', [
    ('length', 1, None), ('tool_use', 2, None), ('stop', 1, 'invalidate'), ('stop', 1, 'delete'),
])
async def test_failed_digest_run_keeps_all_reported_usage(engine, monkeypatch, stop, count, fence):
    """Rejection and reset fence the result, not paid usage. Reclamation must still remove both."""
    from core.agent_core.messages import Usage
    from modules.agents.vibey.side_question import SideTransport

    async def send(self, tail, guards):
        self.admitted = True
        if fence:
            from sqlalchemy import select
            from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows

            with engine.begin() as conn:
                if fence == 'invalidate':
                    store.invalidate(conn, 'parent')
                else:
                    target = select(agent_sessions.c.id).where(agent_sessions.c.id == 'parent')
                    assert _delete_agent_session_rows(conn, target, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None) == 1
        blocks = (ToolCallBlock('t', 'bash'),) if stop == 'tool_use' else (TextBlock(VALID),)
        return AssistantMessage(blocks, Origin('anthropic', 'anthropic', 'm'), stop,
                                usage=Usage(input_tokens=3, cache_read_tokens=5, cache_write_tokens=7, output_tokens=11))

    monkeypatch.setattr(SideTransport, 'send', send)
    controller = SimpleNamespace(model_hub_runtime=SimpleNamespace(service=None), config=SimpleNamespace(language='en'))
    service = Digests(engine, controller)
    with engine.begin() as conn:
        store.update_settings(conn, {'enabled': True})
    await service.initialize()
    ep = ModelEndpoint('anthropic', 'http://local.invalid', 'm', 'unbound', provider='anthropic',
                       source_id='src_abcdefgh', source_identity='identity', via_hub=True)
    uploaded, _ = service.sent.capture('parent', 'm', ModelRequest(ep, '', (), (), 100), 7, '')
    await uploaded(b'{"messages":[{"role":"user","content":"Old"}]}', ep.source_id)
    result = await service.refresh('parent', None, True, authority=instance_owner_context())
    assert result['code'] == 'failed'
    with engine.connect() as conn:
        if fence == 'delete':
            assert store.read(conn, 'parent') is None
            assert not conn.exec_driver_sql('SELECT 1 FROM session_digest_runs').first()
            return
        run = conn.exec_driver_sql('SELECT * FROM session_digest_runs').mappings().one()
        if fence:
            assert store.read(conn, 'parent')['digest'] is None
            assert run['outcome'] == 'stale_request'
        else:
            assert run['outcome'] == ('tools' if count == 2 else 'model')
        assert (run['fresh_tokens'], run['cache_read_tokens'], run['cache_write_tokens'], run['output_tokens']) == (
            3 * count, 5 * count, 7 * count, 11 * count,
        )


def _events(hosted=False, cache_read=0):
    frames = [dict(type='message_start', message=dict(type='message', role='assistant', model='m', id='1',
        content=[], usage=dict(input_tokens=123, cache_read_input_tokens=cache_read, output_tokens=1)))]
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
@pytest.mark.parametrize('hosted,cache_read', [(True, 0), (False, 49), (False, 50)])
async def test_only_confirmed_parent_wire_used_and_only_status_written_even_on_hosted_cut(engine, hosted, cache_read, monkeypatch):
    # A regenerated request would adopt pending bytes. A live Agent would append transcript/audit rows.
    from modules.agents.vibey import side_question
    monkeypatch.setattr(side_question, '_no_tool_misses', set())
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
            for frame in _events(hosted, cache_read):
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
    uploaded, measured = service.sent.capture('parent', 'm', request, 7, '')
    request = replace(request, on_upload=uploaded)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upload)) as client:
        adapter = create_adapter('anthropic', client=client, gateway=True)
        async for _ in adapter.stream(request, CancelToken()):
            pass
    measured(100)
    pending['properties']['not_sent'] = {'type': 'boolean'}
    writes = []
    event.listen(engine, 'before_cursor_execute', lambda c, cur, sql, *_: writes.append(sql) if sql.upper().startswith(('INSERT', 'UPDATE', 'DELETE')) else None)
    result = await service.refresh('parent', None, True, authority=instance_owner_context())
    assert result['code'] == ('vendor_cut' if hosted else 'done'), (result, reads, len(side))
    assert len(side) == 1
    assert side[0]['tool_choice'] == {'type': 'none'}  # Unknown model id 'm', not an allowlist.
    assert side[0]['tools'] == parent[0]['tools'] and side[0]['system'] == parent[0]['system']
    assert side[0]['messages'][:-1] == parent[0]['messages']
    assert side[0]['messages'][-1]['role'] == 'user'
    assert all(('session_status' in sql or 'session_digest_runs' in sql) for sql in writes)
    with engine.connect() as conn:
        run = conn.exec_driver_sql('SELECT * FROM session_digest_runs').mappings().one()
        assert run['outcome'] == ('vendor_cut' if hosted else 'ready')
        assert run['session_id'] == 'parent' and run['open_rows_handed_in'] == 0
        if not hosted:
            assert run['output_tokens'] == 7 and run['cache_read_tokens'] == cache_read
    assert 'closed' in reads
    if hosted:
        assert 'exhausted' not in reads
    else:
        assert result['digest']['usage']['output_tokens'] == 7
    await asyncio.sleep(0)
    assert (await service.refresh('parent', None, True, authority=instance_owner_context()))['code'] == ('cooling_none' if hosted else 'cooling')
    if not hosted:
        # A fresh transport for the same route learns from the first send only. The
        # half-prefix boundary is inclusive, and a different Source is unaffected.
        prefix = service.sent.latest['parent']
        guards = Guards(lock_prefix=True, disable_tools=True)
        tail = (UserMessage((TextBlock('Aside?'),)),)
        await side_question.SideTransport(Hub(), prefix).send(tail, guards)
        assert (side[-1].get('tool_choice') == {'type': 'none'}) is (cache_read >= 50)
        for other in (replace(endpoint, source_id='src_ijklmnop'), replace(endpoint, model_id='future-generation')):
            new_prefix = replace(prefix, request=replace(prefix.request, endpoint=other))
            await side_question.SideTransport(Hub(), new_prefix).send(tail, guards)
            assert side[-1]['tool_choice'] == {'type': 'none'}
