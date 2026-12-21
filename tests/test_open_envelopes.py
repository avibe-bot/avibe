"""Durable open rows, not the recent unanswered-button window (MESSAGE-DELIVERY-340)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import event

from storage import context_return, envelopes, migrations, session_digest, session_envelopes
from storage.db import get_cached_sqlite_engine
from storage.migration_policy import classify_migration_source
from storage.models import agent_sessions, session_envelopes as envelope_table
from tests.test_context_return import _save, _turn, engine, session, transcript  # noqa: F401
from tests.test_inbox_questions import MEMBER, NOW, OWNER, VIEWER, _at, _chat, _message, _run
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_message_answers import revision
from tests.test_ui_session_stream import _make_session, isolated_state  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server

ROOT = '/api/inbox/envelopes'


def _ask(conn, sid, mid, t=1, *, subject=None, expects='reply', **kwargs):
    _message(conn, sid, mid, t=t, **kwargs)
    session_envelopes.record(conn, message_id=mid, session_id=sid,
                             envelope={'subject': subject or mid, 'expects': expects}, created_at=_at(t))


def test_open_reads_share_visibility_order_and_tap_evidence_without_history_scans(isolated_state):
    plans = []

    def plan(conn, cursor, sql, params, *rest):
        if sql.lstrip().startswith('SELECT'):
            plans.extend(r[3] for r in cursor.execute('EXPLAIN QUERY PLAN ' + sql, params))

    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _chat(conn, 'child', 'background')
        _chat(conn, 'parent')
        _chat(conn, 'ses_lane')
        _run(conn, 'parent', 'ses_lane', 'r1')
        _run(conn, 'child', 'parent', 'r2', 'r1')
        _chat(conn, 'archived', status='archived')
        _ask(conn, 'archived', 'hidden', 9)
        # Distinct reply values can share their first 80 characters. The wire value is the tap identity.
        labels = ['x' * 80 + suffix for suffix in 'abcdefghi']
        _ask(conn, 'child', 'old', -1000000, content={'quick_replies': labels, 'quick_reply_chosen': labels[1]})
        _ask(conn, 'child', 'read', expects='read', content={}, read_at=_at(2))
        _message(conn, 'child', 'typed', 'user', 3)
        envelopes.record_answer(conn, 'child', 'old')
        stamp = conn.exec_driver_sql("SELECT answered_at FROM session_envelopes WHERE message_id='old'").scalar_one()
        assert stamp
        event.listen(conn, 'before_cursor_execute', plan)
        assert envelopes.answer_target(conn, 'child', 'old') == ('old', True)
        assert any('SEARCH session_envelopes' in line and '(message_id=?)' in line for line in plans), plans
        result = envelopes.open_rows(conn, OWNER)
        read, old = result['rows']
        assert read['expects'] == 'read' and read['answered_at'] is None and read['revision'] == revision([])
        assert old == dict(message_id='old', session_id='child', session_title='Chat child', bot_handle=None,
                           lane_bot_handle='lane', dispatched_by_session_id='parent', dispatched_by_title='Chat parent',
                           subject='old', expects='reply', when='whenever', created_at=_at(-1000000), answered_at=stamp,
                           buttons=labels[:8], chosen=labels[1], revision=revision(labels))
        assert envelopes.open_rows(conn, OWNER, 1) == {'enabled': True, 'rows': [read], 'truncated': True}
        assert envelopes.open_for_sessions(conn, ['child']) == {'child': [read, old]}
        assert envelopes.lanes_for_sessions(conn, ['ses_lane'], context=OWNER)['ses_lane']['bot_handle'] == 'lane'
        with pytest.raises(PermissionError):
            envelopes.open_rows(conn, VIEWER)
    assert not any('message_answer_operations' in line for line in plans)
    for index in ('ix_session_envelopes_unanswered (', 'ix_session_envelopes_open_session', 'ix_agent_runs_session_parent_lookup'):
        assert any('SEARCH' in line and index in line for line in plans), plans
    # Shared Bot access checks consult the small Agent catalog, never transcript history.
    assert not [line for line in plans if ('SCAN ' in line and line != 'SCAN agents') or 'TEMP B-TREE' in line]


def test_newer_answered_rows_cannot_hide_an_old_ask_or_read(isolated_state):
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _chat(conn, 'chat')
        for i in range(101):
            _ask(conn, 'chat', f'answered-{i}', t=i)
        conn.exec_driver_sql('UPDATE session_envelopes SET answered_at=?', (_at(200),))
        _ask(conn, 'chat', 'waiting', t=-3)
        _ask(conn, 'chat', 'older', t=-2, expects='read')
        _ask(conn, 'chat', 'newer', t=-1, expects='read')
        scans = []

        def check_index(conn, cursor, sql, params, *rest):
            if 'FROM session_envelopes' in sql and 'ORDER BY' in sql:
                scans.append([r[3] for r in cursor.execute('EXPLAIN QUERY PLAN ' + sql, params)])

        event.listen(conn, 'before_cursor_execute', check_index)
        result = envelopes.open_rows(conn, OWNER)
        assert len(scans) == 3
        for plan, name in zip(scans, ('unanswered', 'unanswered', 'answered')):
            assert any('SEARCH' in step and f'ix_session_envelopes_{name} (' in step for step in plan), plan
            assert not any('TEMP B-TREE' in step for step in plan), plan
        assert result['truncated'] and len(result['rows']) == 100
        assert {r['message_id'] for r in result['rows']} == {
            'waiting', 'older', 'newer', *(f'answered-{i}' for i in range(4, 101)),
        }
        assert {r['message_id'] for r in envelopes.open_rows(conn, OWNER, 2)['rows']} == {'waiting', 'newer'}


def test_hidden_replies_cannot_crowd_out_a_visible_ask_or_other_classes(isolated_state):
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _chat(conn, 'visible')
        _chat(conn, 'hidden', status='archived')
        _ask(conn, 'visible', 'answered', t=0)
        conn.exec_driver_sql('UPDATE session_envelopes SET answered_at=?', (_at(1),))
        _ask(conn, 'visible', 'ask', t=1)
        _ask(conn, 'visible', 'notice', t=2, expects='read')
        conn.exec_driver_sql('''WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<2049)
            INSERT INTO session_envelopes(message_id,session_id,subject,subject_key,created_at,expects,when_)
            SELECT 'm'||i,'hidden','ask'||i,'ask'||i,?,'reply','today' FROM n''', (_at(3),))
        result = envelopes.open_rows(conn, MEMBER)
        assert [row['message_id'] for row in result['rows']] == ['notice', 'ask', 'answered']
        assert not result['truncated']


def test_unanswered_replies_can_exceed_the_display_limit_until_the_safety_ceiling(isolated_state):
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _chat(conn, 'chat')
        conn.exec_driver_sql('''WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<1000)
            INSERT INTO session_envelopes(message_id,session_id,subject,subject_key,created_at,expects,when_)
            SELECT 'm'||i,'chat','ask'||i,'ask'||i,?,'reply','today' FROM n''', (_at(1),))
        conn.exec_driver_sql('''INSERT INTO messages(id,session_id,platform,author,type,content_json,
                                                     metadata_json,created_at,updated_at)
            SELECT message_id,session_id,'avibe','agent','result','{}','{}',created_at,created_at FROM session_envelopes''')
        full = envelopes.open_rows(conn, OWNER)
        assert len(full['rows']) == 1000 and not full['truncated']
        _ask(conn, 'chat', 'oldest', t=0)
        cut = envelopes.open_rows(conn, OWNER)
        assert cut['rows'] == full['rows'] and cut['truncated']


def test_category_indexes_are_optional_and_round_trip_without_data_change(isolated_state, tmp_path):
    from storage.migration_policy import startup_migration_problem

    source = Path('storage/alembic/versions/20261221_0135_envelope_categories.py').read_text()
    assert startup_migration_problem(source) is None
    assert classify_migration_source(source).permitted == 'additive'
    assert classify_migration_source(source.replace('closed_at IS NULL', 'closed_at IS NOT NULL')).permitted != 'additive'
    engine = get_cached_sqlite_engine()
    cfg = migrations.alembic_config(tmp_path / 'state' / 'vibe.sqlite')
    with engine.begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _chat(conn, 'chat')
        _ask(conn, 'chat', 'ask')
        _ask(conn, 'chat', 'notice', expects='read')
        _ask(conn, 'chat', 'answered')
        envelopes.record_answer(conn, 'chat', 'answered')
        original = envelopes.open_rows(conn, OWNER)
    for indexed in (False, True):
        if indexed:
            command.upgrade(cfg, '20261221_0135')
        else:
            command.downgrade(cfg, '20261221_0134')
        with engine.connect() as conn:
            names = {r[1] for r in conn.exec_driver_sql('PRAGMA index_list(session_envelopes)') if r[4]}
            for suffix in ('unanswered', 'answered', 'asks'):
                assert (f'ix_session_envelopes_{suffix}' in names) is indexed
            assert envelopes.open_rows(conn, OWNER) == original
            assert envelopes.unanswered_sessions(conn, 10) == ['chat']
            totals = {}
            envelopes.open_for_sessions(conn, ['chat'], context=OWNER, limit=1, overflow_totals=totals)
            assert totals == {'chat': (1, False)}


def test_answer_time_advances_only_on_the_matching_open_row(isolated_state):
    with get_cached_sqlite_engine().begin() as conn:
        _chat(conn, 'chat')
        _ask(conn, 'chat', 'q')
        def stamp():
            return conn.exec_driver_sql("SELECT answered_at FROM session_envelopes WHERE message_id='q'").scalar_one()

        envelopes.record_answer(conn, 'chat', 'q')
        session_digest.update_settings(conn, {'enabled': True})
        envelopes.record_answer(conn, 'other', 'q')
        assert stamp() is None
        old = '2020-01-01T00:00:00.000000Z'
        conn.execute(envelope_table.update().values(answered_at=old))
        envelopes.record_answer(conn, 'chat', 'q')
        assert stamp() > old
        session_envelopes.record(conn, message_id=None, session_id='chat', envelope={'closes': 'q'}, created_at=_at(2))
        last = stamp()
        envelopes.record_answer(conn, 'chat', 'q')
        assert stamp() == last


def test_member_cannot_read_or_change_a_private_session_or_see_its_lane(management_http, tmp_path):
    from storage.models import scopes

    scope, sid = _make_session(tmp_path)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(scopes.update().where(scopes.c.id == scope).values(scope_type='private_agent_run'))
        session_digest.update_settings(conn, {'enabled': True})
        _ask(conn, sid, 'private')
        _chat(conn, 'child')
        _ask(conn, 'child', 'shared')
        _run(conn, 'child', sid, 'run')
        assert conn.exec_driver_sql("SELECT 1 FROM messages WHERE id='private'").scalar() == 1
    member = management_http('member')
    row, = member('GET', ROOT).get_json()['rows']
    assert row['subject'] == 'shared'
    assert row['dispatched_by_title'] is row['dispatched_by_session_id'] is row['lane_bot_handle'] is None
    for action in ('dismiss', 'reopen'):
        assert member('POST', f'{ROOT}/private/{action}').status_code == 404
    assert management_http('viewer')('GET', ROOT).status_code == 403


@pytest.mark.parametrize('role,source', [('member', 'public_instance'), ('owner', 'organization_group')])
@pytest.mark.parametrize('action', ['list', 'overflow', 'dismiss', 'reopen', 'answer'])
def test_shared_bot_does_not_share_room_envelopes(isolated_state, role, source, action):
    """Chat access to the Bot grants neither room reads nor authority over guessed receipt IDs."""
    from core import message_answers
    from core.bots import BotService
    from storage.models import messages
    from vibe.authorization import AuthorizationContext

    with BotService() as bots:
        bots.ensure_main_bot()
    sid = 'ses_main'
    reader = AuthorizationContext(instance_role=role, instance_access_source=source, is_remote=True, subject='reader')
    direct = AuthorizationContext(instance_role='owner', instance_access_source='owner', is_remote=True, subject='owner')
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _ask(conn, sid, 'room', content={}, native_message_id='receipt')
        conn.execute(messages.update().where(messages.c.id == 'room').values(
            type='assistant', metadata_json='{"reply_tool_envelope":true}',
        ))
        _ask(conn, sid, 'chat', t=2)
        _ask(conn, sid, 'read', t=3, expects='read')
        if action == 'list':
            assert [r['message_id'] for r in envelopes.open_for_sessions(conn, [sid])[sid]] == ['read', 'chat', 'room']
            assert [r['message_id'] for r in envelopes.open_rows(conn, direct)['rows']] == ['read', 'chat', 'room']
            assert [r['message_id'] for r in envelopes.open_rows(conn, reader)['rows']] == ['read', 'chat']
        elif action == 'overflow':
            totals = {}
            envelopes.open_for_sessions(conn, [sid], context=reader, limit=1, overflow_totals=totals)
            assert totals == {sid: (1, False)}
        elif action == 'answer':
            answer = message_answers.parse(dict(in_reply_to='room', text='Yes', operation_id='guess', revision=revision([])))
            metadata = {}
            result = message_answers.prepare(conn, sid, 'reader', answer, context=reader, metadata=metadata)
            assert result and result['status'] == 404 and result['body']['answer']['outcome'] == 'not_found'
            assert not metadata
        else:
            if action == 'reopen':
                assert envelopes.change(conn, direct, 'room', reopen=False, check_target=lambda *_: None) == ('ok', sid)
            result = envelopes.change(conn, reader, 'room', reopen=action == 'reopen', check_target=lambda *_: None)
            assert result == ('not_found', None)
            assert envelopes.answer_target(conn, sid, 'room') == ('room', action == 'dismiss')


def test_bootstrap_switch_never_advertises_a_forbidden_list(management_http):
    for enabled in (False, True):
        with get_cached_sqlite_engine().begin() as conn:
            session_digest.update_settings(conn, {'enabled': enabled})
        for role in ('owner', 'member', 'viewer'):
            bootstrap = management_http(role)('GET', '/api/session').get_json()
            assert bootstrap['session_whiteboard'] is (enabled and role != 'viewer')


def test_removed_assistant_does_not_strand_dismiss_or_undo(isolated_state, tmp_path):
    _, sid = _make_session(tmp_path)
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(
            agent_id=None, agent_name=None, agent_backend='assistant-1234567890abcdef'))
        _ask(conn, sid, 'ask')
    client = ui_server.app.test_client()
    for action in ('dismiss', 'reopen'):
        assert client.post(f'{ROOT}/ask/{action}', headers=csrf_headers(client)).status_code == 200


@pytest.mark.parametrize('visibility,topic', [('foreground', 'inbox.session.updated'), ('background', 'session.activity')])
def test_envelope_changes_notify_other_readers_only_after_commit(isolated_state, tmp_path, monkeypatch, visibility, topic):
    # MESSAGE-DELIVERY-340: reading back over HTTP misses absent or premature fan-out.
    from vibe.sse_broker import broker

    _, sid = _make_session(tmp_path)
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(visibility=visibility))
        _ask(conn, sid, 'ask')
    observed = []

    def record(event_type, data):
        with engine.connect() as reader:
            _, is_open = envelopes.answer_target(reader, sid, 'ask')
            observed.append((event_type, data['session_id'], is_open))

    monkeypatch.setattr(broker, 'publish', record)
    client = ui_server.app.test_client()
    for action, status in [('dismiss', 200), ('dismiss', 200), ('reopen', 200), ('reopen', 409)]:
        assert client.post(f'{ROOT}/ask/{action}', headers=csrf_headers(client)).status_code == status
    assert observed == [(topic, sid, False), (topic, sid, True)]


def test_explicit_dismiss_is_idempotent_and_undo_cannot_revive_a_replaced_subject(isolated_state, tmp_path):
    _, sid = _make_session(tmp_path)
    client = ui_server.app.test_client()

    def post(mid='r', action='dismiss'):
        return client.post(f'{ROOT}/{mid}/{action}', headers=csrf_headers(client))

    with get_cached_sqlite_engine().begin() as conn:
        _ask(conn, sid, 'r', subject='Read this', expects='read')
        assert envelopes.open_for_sessions(conn, [sid]) == {}
    assert client.get(ROOT).get_json() == {'enabled': False, 'rows': []}
    assert post().status_code == 404
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
    assert post().status_code == post().status_code == 200
    assert client.get(ROOT).get_json()['rows'] == []
    assert post(action='reopen').status_code == 200
    assert client.get(ROOT).get_json()['rows'][0]['subject'] == 'Read this'
    assert post().status_code == 200
    with get_cached_sqlite_engine().begin() as conn:
        _ask(conn, sid, 'a', 2, subject='read THIS')
        _ask(conn, sid, 'b', 3, subject='Read this')
    for mid in ('a', 'r'):
        assert post(mid).status_code == 200
        response = post(mid, 'reopen')
        assert response.status_code == 409 and response.get_json()['error']['code'] == 'author_closed'
    assert [row['message_id'] for row in client.get(ROOT).get_json()['rows']] == ['b']


async def test_abandoned_envelope_not_in_either_read(engine, session, transcript):
    await _turn(engine, transcript, session, 'first')
    with engine.begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _ask(conn, session, 'kept', (datetime.now(timezone.utc) - NOW).total_seconds())
    first = _save(engine, session)
    await _turn(engine, transcript, session, 'abandoned')
    with engine.begin() as conn:
        _ask(conn, session, 'gone', 120)
        assert len(envelopes.open_rows(conn, MEMBER)['rows']) == 2
    context_return.switch(engine, session, first, save_present=True)
    with engine.begin() as conn:
        from core import message_answers
        from storage.agent_session_rows import reserve_write_lock

        reserve_write_lock(conn)
        answer = message_answers.parse(dict(in_reply_to='gone', text='Yes', operation_id='old', revision=revision(['yes', 'no'])))
        refusal = message_answers.prepare(conn, session, 'p', answer, context=OWNER)
        assert refusal['status'] == 404
        assert [r['message_id'] for r in envelopes.open_rows(conn, OWNER)['rows']] == ['kept']
        assert [r['message_id'] for r in envelopes.open_for_sessions(conn, [session])[session]] == ['kept']


def test_answer_time_migration_preserves_old_envelopes_and_adds_no_message_index(isolated_state, tmp_path):
    source = (Path(__file__).parents[1] / 'storage/alembic/versions/20261220_0130_envelope_answer_time.py').read_text()
    assert classify_migration_source(source).permitted == 'additive'
    cfg = migrations.alembic_config(tmp_path / 'state' / 'vibe.sqlite')
    engine = get_cached_sqlite_engine()
    command.downgrade(cfg, '20261220_0129')
    indexes = "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='messages' ORDER BY name"
    with engine.begin() as conn:
        before = conn.exec_driver_sql(indexes).all()
        conn.exec_driver_sql('''INSERT INTO session_envelopes
            (message_id,session_id,subject,subject_key,expects,when_,created_at)
            VALUES ('m','chat','Old','old','reply','whenever','2026-12-20T00:00:00Z')''')
    command.upgrade(cfg, 'head')
    with engine.begin() as conn:
        assert conn.exec_driver_sql(indexes).all() == before
        assert conn.exec_driver_sql("SELECT subject,answered_at FROM session_envelopes WHERE message_id='m'").one() == ('Old', None)
        assert set(conn.exec_driver_sql('SELECT * FROM session_envelopes LIMIT 0').keys()) == set(envelope_table.c.keys())
        conn.execute(envelope_table.update().values(answered_at=_at(1)))
    command.downgrade(cfg, '20261220_0129')
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT * FROM session_envelopes WHERE message_id='m'").mappings().one()
        assert row['subject'] == 'Old' and 'answered_at' not in row
    command.upgrade(cfg, 'head')
