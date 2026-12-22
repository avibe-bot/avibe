"""Durable open rows, not the recent unanswered-button window (MESSAGE-DELIVERY-340)."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import event

from storage import context_return, envelopes, migrations, session_digest, session_envelopes
from storage.db import get_cached_sqlite_engine
from storage.migration_policy import classify_migration_source
from storage.models import session_envelopes as envelope_table
from tests.test_context_return import _save, _turn, engine, session, transcript  # noqa: F401
from tests.test_inbox_questions import MEMBER, NOW, OWNER, VIEWER, _at, _chat, _message, _run
from tests.test_message_answers import revision
from tests.test_ui_session_stream import isolated_state  # noqa: F401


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
        read, old = envelopes.open_for_sessions(conn, ['child'], context=OWNER)['child']
        assert read['expects'] == 'read' and read['answered_at'] is None and read['revision'] == revision([])
        assert old == dict(message_id='old', session_id='child', session_title='Chat child', bot_handle=None,
                           lane_bot_handle='lane', dispatched_by_session_id='parent', dispatched_by_title='Chat parent',
                           subject='old', expects='reply', when='whenever', created_at=_at(-1000000), answered_at=stamp,
                           buttons=labels[:8], chosen=labels[1], revision=revision(labels))
        assert envelopes.lanes_for_sessions(conn, ['ses_lane'], context=OWNER)['ses_lane']['bot_handle'] == 'lane'
        with pytest.raises(PermissionError):
            envelopes.open_for_sessions(conn, ['child'], context=VIEWER)
    assert not any('message_answer_operations' in line for line in plans)
    for index in ('ix_session_envelopes_open_session', 'ix_agent_runs_session_parent_lookup'):
        assert any('SEARCH' in line and index in line for line in plans), plans
    # Shared Bot access checks consult the small Agent catalog, never transcript history.
    assert not [line for line in plans if ('SCAN ' in line and line != 'SCAN agents') or 'TEMP B-TREE' in line]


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
        original = envelopes.open_for_sessions(conn, ['chat'], context=OWNER)
    for indexed in (False, True):
        if indexed:
            command.upgrade(cfg, '20261221_0135')
        else:
            command.downgrade(cfg, '20261221_0134')
        with engine.connect() as conn:
            names = {r[1] for r in conn.exec_driver_sql('PRAGMA index_list(session_envelopes)') if r[4]}
            for suffix in ('unanswered', 'answered', 'asks'):
                assert (f'ix_session_envelopes_{suffix}' in names) is indexed
            assert envelopes.open_for_sessions(conn, ['chat'], context=OWNER) == original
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


@pytest.mark.parametrize('role,source', [('member', 'public_instance'), ('owner', 'organization_group')])
@pytest.mark.parametrize('action', ['list', 'overflow', 'answer'])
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
            assert [r['message_id'] for r in envelopes.open_for_sessions(conn, [sid], context=direct)[sid]] == ['read', 'chat', 'room']
            assert [r['message_id'] for r in envelopes.open_for_sessions(conn, [sid], context=reader)[sid]] == ['read', 'chat']
        elif action == 'overflow':
            totals = {}
            envelopes.open_for_sessions(conn, [sid], context=reader, limit=1, overflow_totals=totals)
            assert totals == {sid: (1, False)}
        elif action == 'answer':
            answer = message_answers.parse(dict(in_reply_to='room', text='Yes', operation_id='guess', revision=revision([])))
            result = message_answers.prepare(conn, sid, 'reader', answer, context=reader)
            assert result and result['status'] == 404 and result['body']['answer']['outcome'] == 'not_found'


async def test_abandoned_envelope_not_in_read(engine, session, transcript):
    await _turn(engine, transcript, session, 'first')
    with engine.begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _ask(conn, session, 'kept', (datetime.now(timezone.utc) - NOW).total_seconds())
    first = _save(engine, session)
    await _turn(engine, transcript, session, 'abandoned')
    with engine.begin() as conn:
        _ask(conn, session, 'gone', 120)
        assert len(envelopes.open_for_sessions(conn, [session], context=MEMBER)[session]) == 2
    context_return.switch(engine, session, first, save_present=True)
    with engine.begin() as conn:
        from core import message_answers
        from storage.agent_session_rows import reserve_write_lock

        reserve_write_lock(conn)
        answer = message_answers.parse(dict(in_reply_to='gone', text='Yes', operation_id='old', revision=revision(['yes', 'no'])))
        refusal = message_answers.prepare(conn, session, 'p', answer, context=OWNER)
        assert refusal['status'] == 404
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


@pytest.mark.no_sqlite_template
def test_turn_end_index_round_trip_preserves_old_turns(tmp_path):
    path = tmp_path / 'turns.sqlite'
    parent, revision = '20261220_0130', '20261221_0131'
    migrations.run_migrations(path, revision=parent)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,created_at,updated_at,"
                     "terminal_at,terminal_outcome) VALUES('t','s','d','terminal','vibey','a','b','b','not_written')")
    migrations.run_migrations(path, revision=revision)
    with closing(sqlite3.connect(path)) as conn:
        assert [row[2] for row in conn.execute('PRAGMA index_info(ix_session_turns_terminal_session)')] == [
            'terminal_at', 'session_id']
    command.downgrade(migrations.alembic_config(path), parent)
    with closing(sqlite3.connect(path)) as conn:
        assert not conn.execute('PRAGMA index_info(ix_session_turns_terminal_session)').fetchall()
        assert conn.execute('SELECT id,terminal_at FROM session_turns').fetchall() == [('t', 'b')]
