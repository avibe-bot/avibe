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
from storage.models import agent_sessions, message_answer_operations, message_deliveries, messages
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
        _ask(conn, 'child', 'old', -1000000, content={'quick_replies': ['Go', 'x' * 100], 'quick_reply_chosen': 'Go'})
        _ask(conn, 'child', 'read', expects='read', content={}, read_at=_at(2))
        _message(conn, 'child', 'typed', 'user', 3)
        for sid, mid, stamp in [('child', 'tap', 2), ('parent', 'wrong', 5), ('child', 'later', 4)]:
            _message(conn, sid, mid, 'user', stamp)
            conn.execute(messages.update().where(messages.c.id == mid).values(metadata_json='{"quick_reply_for":"old"}'))
        event.listen(conn, 'before_cursor_execute', plan)
        result = envelopes.open_rows(conn, OWNER)
        read, old = result['rows']
        assert read['expects'] == 'read' and read['answered_at'] is None and read['revision'] == revision([])
        assert old == dict(message_id='old', session_id='child', session_title='Chat child', bot_handle=None,
                           lane_bot_handle='lane', dispatched_by_session_id='parent', dispatched_by_title='Chat parent',
                           subject='old', expects='reply', when='whenever', created_at=_at(-1000000), answered_at=_at(4),
                           buttons=['Go', 'x' * 80], chosen='Go', revision=revision(['Go', 'x' * 100]))
        assert envelopes.open_rows(conn, OWNER, 1) == {'enabled': True, 'rows': [read], 'truncated': True}
        assert envelopes.open_for_sessions(conn, ['child']) == {'child': [read, old]}
        assert envelopes.lanes_for_sessions(conn, ['ses_lane'], context=OWNER)['ses_lane']['bot_handle'] == 'lane'
        with pytest.raises(PermissionError):
            envelopes.open_rows(conn, VIEWER)
    for index in ('ix_session_envelopes_open (', 'ix_session_envelopes_open_session', 'ix_messages_envelope_tap',
                  'ix_message_answer_operations_winner', 'ix_agent_runs_session_parent_lookup'):
        assert any('SEARCH' in line and index in line for line in plans), plans
    # Shared Bot access checks consult the small Agent catalog, never transcript history.
    assert not [line for line in plans if ('SCAN ' in line and line != 'SCAN agents') or 'TEMP B-TREE' in line]


def test_latest_tap_wins_over_a_seconds_only_delivery_in_the_same_second(isolated_state):
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _chat(conn, 'chat')
        _ask(conn, 'chat', 'q')
        second = '2026-12-20T09:12:00Z'
        later = '2026-12-20T09:12:00.501000Z'
        conn.execute(message_deliveries.insert().values(
            id='d', session_id='chat', priority='p1', state='queued', snapshot_json='{}',
            dispatch_sha256='d', snapshot_sha256='s', submitted_at=second, updated_at=second,
        ))
        conn.execute(message_answer_operations.insert().values(
            session_id='chat', request_id='q', principal='p', operation_id='op',
            fingerprint='f', choice='yes', delivery_id='d',
        ))
        _message(conn, 'chat', 'tap', 'user', delivered_at=later)
        conn.execute(messages.update().where(messages.c.id == 'tap').values(metadata_json='{"quick_reply_for":"q"}'))
        assert envelopes.open_rows(conn, OWNER)['rows'][0]['answered_at'] == later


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


def test_tap_migration_proves_only_guarded_shape_and_preserves_legacy_writes(isolated_state, tmp_path):
    source = (Path(__file__).parents[1] / 'storage/alembic/versions/20261220_0129_envelope_tap.py').read_text()
    assert classify_migration_source(source).permitted == 'additive'
    for token in ('json_valid(metadata_json)', 'coalesce(delivered_at,created_at)', "author='user'"):
        assert classify_migration_source(source.replace(token, '1')).permitted == 'breaking'
    cfg = migrations.alembic_config(tmp_path / 'state' / 'vibe.sqlite')
    engine = get_cached_sqlite_engine()
    command.downgrade(cfg, '20261220_0128')
    with engine.begin() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='ix_messages_envelope_tap'").first()
        _chat(conn, 'chat')
        _message(conn, 'chat', 'legacy', 'user')
        conn.execute(messages.update().where(messages.c.id == 'legacy').values(metadata_json='{'))
    command.upgrade(cfg, 'head')
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='ix_messages_envelope_tap'").first()
        conn.execute(messages.update().where(messages.c.id == 'legacy').values(metadata_json='oops'))
        assert conn.exec_driver_sql("SELECT metadata_json FROM messages WHERE id='legacy'").scalar() == 'oops'
        query = "SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_messages_envelope_tap'"
        migrated = conn.exec_driver_sql(query).scalar_one()
    from sqlalchemy import create_engine

    with create_engine('sqlite://').begin() as fresh:
        messages.metadata.create_all(fresh, tables=[messages])
        assert fresh.exec_driver_sql(query).scalar() == migrated
