"""The board must derive live state, not reuse activity or infer an answer from a tap."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3

from alembic import command
import pytest
from sqlalchemy import event

from core.services.live_board import read_board
from core.services.who import Roster, set_line
from storage import migrations, session_digest
from storage.models import agents, message_deliveries, run_definitions, session_envelopes, session_turns
from tests.test_inbox_questions import MEMBER, OWNER, VIEWER, _run
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe.authorization import AuthorizationContext
from tests.test_who import db, message, run, session  # noqa: F401

# Wall-clock noon and midnight in the instance zone, not in the requester's zone.
MIDNIGHT = datetime(2026, 11, 11).astimezone(timezone.utc)
NOW = MIDNIGHT + timedelta(hours=12)
OLD = MIDNIGHT - timedelta(seconds=1)


def _stamp(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _turn(conn, sid, outcome='completed', *, at=MIDNIGHT, evidence=None, kind=None, settled_by=None):
    tid = sid + _stamp(at)
    conn.execute(session_turns.insert().values(
        id=tid, session_id=sid, initial_delivery_id=tid, state='terminal' if outcome else 'active',
        backend='vibey', start_attempt_id=tid, dispatch_text='go', dispatch_sha256='hash',
        start_receipt_outcome='not_written' if outcome == 'not_written' else 'accepted',
        created_at=_stamp(at), updated_at=_stamp(at), started_at=_stamp(at),
        terminal_at=_stamp(at) if outcome else None, terminal_outcome=outcome,
        terminal_evidence_kind=kind, terminal_evidence_json=json.dumps(evidence or {}), settled_by=settled_by,
    ))


def _digest(conn, sid, when):
    assert session_digest.reserve(conn, sid, when)
    assert session_digest.finish(conn, sid, when, error=None, digest={
        'started_at': when.isoformat(), 'finished_at': when.isoformat(),
        'tags': {'doing': 'Its own account', 'state': 'stuck'},
        'refs': [{'relation': rel, 'ref': 'external', 'text': text} for rel, text in (
            ('holds', 'ignore'), ('blocked-on', 'the runner'), ('waits-on', 'later'))],
    })


def _cards(conn, context=OWNER):
    return {c['session_id']: c for c in read_board(conn, context, 'en', now=NOW)['sessions']}


def test_board_http_switch_and_role_floor(management_http):
    for role in ('owner', 'member'):
        response = management_http(role)('GET', '/api/board')
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert response.get_json() == dict(enabled=False, bots=[], sessions=[], truncated=False, omitted=0,
                                           omitted_by_state=dict(stuck=0, go=0, wait=0, done=0))
    assert management_http('viewer')('GET', '/api/board').status_code == 403


@pytest.mark.parametrize('kind', ['service_shutdown_deferred_successor', 'replacement_run_canceled', None])
def test_an_unstarted_replacement_cannot_hide_the_turn_that_failed_after_midnight(db, kind):
    session_digest.update_settings(db, {'enabled': True})
    session(db, 'night', at=_stamp(OLD))
    _turn(db, 'night', 'failed', at=OLD - timedelta(minutes=2))
    db.exec_driver_sql('UPDATE session_turns SET terminal_at=?', (_stamp(MIDNIGHT),))
    db.execute(session_turns.insert().values(
        id='replacement', session_id='night', initial_delivery_id='replacement', backend='vibey',
        state='terminal' if kind else 'waiting', created_at=_stamp(OLD), updated_at=_stamp(OLD),
        terminal_at=_stamp(OLD) if kind else None, terminal_outcome='not_written' if kind else None,
        terminal_evidence_kind=kind,
    ))
    row = _cards(db)['night']
    assert (row['state'], row['state_at']) == ('stuck', _stamp(MIDNIGHT))


@pytest.mark.parametrize('settled_by,kind', [('stopped', 'runtime_gone'), ('restarted', 'service_shutdown')])
def test_control_interruptions_are_not_session_failures(db, settled_by, kind):
    session_digest.update_settings(db, {'enabled': True})
    session(db, 'interrupted')
    _turn(db, 'interrupted', 'failed', settled_by=settled_by, kind=kind)
    assert _cards(db)['interrupted']['state'] == 'done'


def test_permanent_prewrite_failure_needs_retry_even_though_input_remains_queued(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid, retry in [('permanent', True), ('transient', False)]:
        session(db, sid)
        _turn(db, sid, 'not_written', kind='definitive_prewrite_failure', evidence={'requires_explicit_retry': retry})
        db.execute(message_deliveries.insert().values(
            id=sid, session_id=sid, priority='p1', state='queued', snapshot_json='{}',
            dispatch_sha256='d', snapshot_sha256='s', submitted_at=_stamp(NOW), updated_at=_stamp(NOW),
        ))
    assert {sid: row['state'] for sid, row in _cards(db).items()} == {'permanent': 'stuck', 'transient': 'wait'}


def test_system_failure_requires_a_failed_turn_or_a_permanent_prewrite_error(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid, outcome, kind, retired in (
        ('failure', 'failed', None, False), ('stop', 'canceled', None, False),
        ('resend', 'not_written', 'definitive_prewrite_failure', True),
        ('requeue', 'not_written', 'definitive_prewrite_failure', False),
        ('prewrite-stop', 'not_written', 'user_stop_before_native_write', True),
        ('success', 'completed', None, False),
    ):
        session(db, sid, at=_stamp(OLD))
        _turn(db, sid, outcome, kind=kind, evidence={'retire_input': retired})
    cards = _cards(db)
    assert len(cards) == 6
    for sid, row in cards.items():
        assert row['state'] == ('stuck' if sid in ('failure', 'resend') else 'done')
        assert row['state_at'] == _stamp(MIDNIGHT) and row['state_source'] == 'system'


def test_running_then_day_eligibility_then_failure_then_fresh_digest_then_wait_or_done(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid in ('running', 'old', 'failed', 'fresh', 'stale', 'other'):
        session(db, sid, at=_stamp(OLD))
        _turn(db, sid, 'failed' if sid in ('running', 'failed', 'old') else 'completed',
              at=OLD if sid in ('failed', 'old') else MIDNIGHT)
        _digest(db, sid, OLD if sid == 'stale' else NOW)
    _turn(db, 'running', None, at=NOW)
    db.exec_driver_sql("UPDATE agent_sessions SET agent_backend='codex' WHERE id='other'")
    for sid in ('failed', 'fresh'):
        db.execute(message_deliveries.insert().values(
            id=sid, session_id=sid, priority='p1', state='queued', snapshot_json='{}',
            dispatch_sha256='d', snapshot_sha256='s', submitted_at=_stamp(NOW), updated_at=_stamp(NOW),
        ))
    cards = _cards(db)
    assert {sid: (c['state'], c['state_source']) for sid, c in cards.items()} == {
        'running': ('go', 'system'), 'failed': ('stuck', 'system'), 'fresh': ('stuck', 'digest'),
        'stale': ('done', 'system'), 'other': ('done', 'system'),
    }
    assert cards['running']['state_at'] == _stamp(NOW)
    assert cards['stale']['line'] == 'Its own account' and cards['stale']['waits_on'] == 'the runner'
    assert cards['other']['line'] is cards['other']['waits_on'] is None


def test_only_an_unanswered_blocking_reply_stops_an_idle_session_even_after_failure(db):
    # A tap used to leave a failed Turn stuck behind a yellow mark, and a
    # running Session with the same ask must keep its count but not its mark.
    session_digest.update_settings(db, {'enabled': True})
    for sid, outcome, when in (('running', None, 'blocked'), ('failure', 'failed', 'blocked'),
                               ('waiting', 'completed', 'today'), ('done', 'completed', 'blocked')):
        session(db, sid)
        _turn(db, sid, outcome)
        message(db, sid, sid, 'result', 'Question', _stamp(OLD))
        db.execute(session_envelopes.insert().values(
            message_id=sid, session_id=sid, subject='Ask', subject_key='ask', created_at=_stamp(OLD),
            expects='reply', when_=when,
        ))

    def places():
        return {sid: (c['state'], c['blocked'], c['asks_open']) for sid, c in _cards(db).items()}

    assert places() == {
        'running': ('go', False, 1), 'failure': ('wait', True, 1),
        'waiting': ('wait', False, 1), 'done': ('wait', True, 1),
    }
    db.exec_driver_sql('UPDATE session_envelopes SET answered_at=?', (_stamp(NOW),))
    assert places() == {
        'running': ('go', False, 0), 'failure': ('stuck', False, 0),
        'waiting': ('done', False, 0), 'done': ('done', False, 0),
    }
    assert db.exec_driver_sql('SELECT count(*) FROM session_envelopes WHERE closed_at IS NULL').scalar() == 4


def test_an_old_blocker_survives_the_envelope_display_limit(db):
    session_digest.update_settings(db, {'enabled': True})
    session(db, 'many')
    for i in range(101):
        mid = f'm{i:03}'
        message(db, 'many', mid, 'result', mid, _stamp(OLD))
        db.execute(session_envelopes.insert().values(
            message_id=mid, session_id='many', subject=mid, subject_key=mid, created_at=_stamp(OLD),
            expects='reply', when_='blocked' if i == 0 else 'today',
        ))
    plans = []

    def explain(conn, cursor, sql, params, *args):
        if 'CROSS JOIN messages m' in sql and 'session_envelopes' in sql:
            plans.extend(row[3] for row in cursor.execute('EXPLAIN QUERY PLAN ' + sql, params))

    event.listen(db, 'before_cursor_execute', explain)
    row = _cards(db)['many']
    assert row['asks_open'] == 101 and row['blocked']
    assert any('SEARCH' in p and 'ix_session_envelopes_open_session' in p for p in plans), plans
    assert any('SEARCH m ' in p and '(id=?)' in p for p in plans), plans
    assert not any('TEMP B-TREE FOR ORDER BY' in p for p in plans), plans


def test_busy_session_read_notices_cannot_evict_unanswered_asks(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid in ('older', 'busy'):
        session(db, sid)
        message(db, sid, sid, 'result', 'Question', _stamp(OLD))
        db.execute(session_envelopes.insert().values(
            message_id=sid, session_id=sid, subject=sid, subject_key=sid, created_at=_stamp(OLD),
            expects='reply', when_='blocked',
        ))
    # The physical overflow window used to be filled by newer read notices.
    db.exec_driver_sql('''WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<2048)
        INSERT INTO session_envelopes(message_id,session_id,subject,subject_key,created_at,expects,when_)
        SELECT 'm'||i,'busy','news'||i,'news'||i,?,'read','today' FROM n''', (_stamp(NOW),))
    db.exec_driver_sql('''INSERT INTO messages(id, session_id, platform, author, type, content_json,
                                              metadata_json, created_at, updated_at)
        SELECT message_id,session_id,'avibe','agent','result','{}','{}',created_at,created_at
        FROM session_envelopes WHERE expects='read' ''')
    cards = _cards(db)
    assert set(cards) == {'older', 'busy'}
    assert cards['busy']['asks_open'] == 1 and cards['busy']['blocked']


def test_old_sessions_share_roster_waits_and_only_queued_inputs_or_open_reply_envelopes_add_waits(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid in ('watch', 'owner', 'target', 'sender', 'child', 'accepted', 'queued', 'reply', 'read', 'closed'):
        session(db, sid, at=_stamp(OLD))
    for typ, sid, enabled in [('watch', 'watch', 1), ('scheduled', 'target', 1), ('watch', 'target', 0)]:
        db.execute(run_definitions.insert().values(
            id=typ + sid, definition_type=typ, name=typ, session_id=sid, enabled=enabled,
            metadata_json='{"created_by":{"caller":{"session_id":"owner"}}}',
            created_at=_stamp(OLD), updated_at=_stamp(OLD),
        ))
    run(db, 'r', 'child', 'agent_run', 'running', 'sender')
    db.exec_driver_sql("INSERT INTO session_delegations VALUES('accepted','child','m','r2','open',null,?)", (_stamp(OLD),))
    db.execute(message_deliveries.insert().values(
        id='d', session_id='queued', priority='p1', state='queued', snapshot_json='{}',
        dispatch_sha256='d', snapshot_sha256='s', submitted_at=_stamp(NOW), updated_at=_stamp(NOW),
    ))
    for sid in ('reply', 'read', 'closed'):
        message(db, sid, sid, 'result', 'Question', _stamp(OLD))
        db.execute(session_envelopes.insert().values(
            message_id=sid, session_id=sid, subject='Question', subject_key='question', created_at=_stamp(OLD),
            expects='read' if sid == 'read' else 'reply', when_='blocked', closed_at=_stamp(NOW) if sid == 'closed' else None,
        ))
    roster = Roster(db, None, NOW)
    cards = _cards(db)
    for sid in ('watch', 'owner', 'target', 'sender', 'accepted'):
        assert (sid in cards) == bool(roster.detail(sid)['waits'])
    assert set(cards) == {'watch', 'owner', 'sender', 'accepted', 'queued', 'reply'}
    assert all(row['state'] == 'wait' for row in cards.values())
    assert [sid for sid, row in cards.items() if row['blocked']] == ['reply']
    db.exec_driver_sql("UPDATE message_deliveries SET state='retired' WHERE id='d'")
    assert 'queued' not in _cards(db)


def _bot(db, handle, name):
    sid = 'ses_' + handle
    session(db, sid, at=_stamp(OLD))
    db.execute(agents.insert().values(
        id=handle, name=handle, normalized_name=handle, backend='vibey', enabled=1, source='user',
        metadata_json=json.dumps({'bot': {'display_name': name, 'handle': handle}}),
        created_at=_stamp(OLD), updated_at=_stamp(OLD),
    ))
    db.exec_driver_sql('UPDATE agent_sessions SET agent_id=?,metadata_json=? WHERE id=?', (handle, '{"kind":"bot"}', sid))
    return sid


def test_only_permanent_bot_sessions_take_their_lane_display_name(db):
    # Lane order and sentence checks alone miss a null main title falling back to ses_main.
    session_digest.update_settings(db, {'enabled': True})
    main = _bot(db, 'main', '')
    db.exec_driver_sql('''UPDATE agents SET source='builtin',
        metadata_json=json_set(metadata_json,'$.builtin_bot','main') WHERE id='main' ''')
    db.exec_driver_sql('''UPDATE agent_sessions SET title=NULL, metadata_json='{"kind":"main"}' WHERE id='ses_main' ''')
    team = _bot(db, 'team', 'Team')
    session(db, 'worker')
    _run(db, 'worker', main, 'dispatch')
    for sid in (main, team, 'worker'):
        _turn(db, sid)
    board = read_board(db, MEMBER, 'zh', now=NOW)
    assert [bot['name'] for bot in board['bots']] == ['歪比', 'Team']
    assert {c['session_id']: c['title'] for c in board['sessions']} == {
        main: '歪比', team: 'Team', 'worker': 'Lane worker',
    }


def test_bot_lanes_follow_workbench_recent_use_not_creation_order(db):
    session_digest.update_settings(db, {'enabled': True})
    for handle in ('alpha', 'beta'):
        _bot(db, handle, handle.title())
    message(db, 'ses_beta', 'newest', 'user', 'Hi', _stamp(NOW))
    assert [b['handle'] for b in read_board(db, MEMBER, 'en', now=NOW)['bots']] == ['beta', 'alpha']


def test_bot_sentence_fallback_and_unreadable_ancestor_never_supplies_a_lane_or_title(db):
    session_digest.update_settings(db, {'enabled': True})
    sid = _bot(db, 'team', 'Team')
    for s in ('parent', 'worker'):
        session(db, s, at=_stamp(OLD))
    _run(db, 'parent', sid, 'a')
    _run(db, 'worker', 'parent', 'b', 'a')
    _turn(db, 'worker')
    set_line(db, sid, 'From the roster', OLD)
    result = read_board(db, MEMBER, 'en', now=NOW)
    assert result['bots'] == [{'handle': 'team', 'name': 'Team', 'sentence': 'From the roster'}]
    card, = result['sessions']
    assert card['lane_bot_handle'] == 'team' and card['dispatched_by_title'] == 'Lane parent'
    # A Bot's shared transcript does not make a private queue entry public.
    db.execute(message_deliveries.insert().values(
        id='private', session_id=sid, priority='p1', state='queued', dispatch_sha256='d', snapshot_sha256='s',
        submitted_at=_stamp(NOW), updated_at=_stamp(NOW), snapshot_json=json.dumps({
            'author': 'user', 'source': 'user',
            'metadata_json': {'resource_user_context': {'web_bot_conversation': {'sub': 'alice'}}},
        }),
    ))
    assert _cards(db, AuthorizationContext(instance_role='member', subject='alice'))[sid]['state'] == 'wait'
    assert sid not in _cards(db, AuthorizationContext(instance_role='member', subject='bob'))
    db.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='parent'")
    _turn(db, 'parent')
    _digest(db, sid, NOW)
    result = read_board(db, MEMBER, 'en', now=NOW)
    assert result['bots'][0]['sentence'] == 'Its own account'
    card, = result['sessions']
    assert card['lane_bot_handle'] is card['dispatched_by_title'] is None
    with pytest.raises(PermissionError):
        read_board(db, VIEWER, 'en')


def test_board_cap_keeps_idle_failure_and_blocked_wait_ahead_of_running_turns(db):
    session_digest.update_settings(db, {'enabled': True})
    for i in range(200):
        sid = f'live-{i}'
        session(db, sid)
        _turn(db, sid, None, at=NOW - timedelta(seconds=i))
    full = read_board(db, OWNER, 'en', now=NOW)
    assert len(full['sessions']) == 200 and not full['truncated'] and full['omitted'] == 0
    session(db, 'failed')
    _turn(db, 'failed', 'failed')
    capped = read_board(db, OWNER, 'en', now=NOW)
    assert capped['sessions'][0]['session_id'] == 'failed'
    assert capped['omitted'] == 1 and capped['truncated']
    for sid, when in (('ask', 'blocked'), ('other', 'today')):
        session(db, sid)
        message(db, sid, sid, 'result', 'Question', _stamp(OLD))
        db.execute(session_envelopes.insert().values(
            message_id=sid, session_id=sid, subject=sid, subject_key=sid, created_at=_stamp(OLD),
            expects='reply', when_=when,
        ))
    capped = read_board(db, OWNER, 'en', now=NOW)
    assert [c['session_id'] for c in capped['sessions']] == ['failed', 'ask', *(f'live-{i}' for i in range(198))]
    assert capped['omitted'] == 3 and capped['omitted_by_state'] == dict(stuck=0, go=2, wait=1, done=0)


def test_full_source_window_marks_board_incomplete_even_if_only_one_session_survives(db):
    session_digest.update_settings(db, {'enabled': True})
    session(db, 'busy')
    db.exec_driver_sql('''WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<1000)
        INSERT INTO run_definitions(id,definition_type,name,session_id,enabled,metadata_json,created_at,updated_at)
        SELECT 'w'||i,'watch','Watch','busy',1,'{}',?,? FROM n''', (_stamp(NOW), _stamp(NOW)))
    board = read_board(db, OWNER, 'en', now=NOW)
    assert [c['session_id'] for c in board['sessions']] == ['busy']
    assert board['truncated'] and board['omitted'] == 0


def test_history_reads_are_keyed_and_live_work_survives_full_daily_window(db):
    session_digest.update_settings(db, {'enabled': True})
    session(db, 'overnight', at=_stamp(OLD))
    _turn(db, 'overnight', None, at=OLD)
    for i in range(201):
        session(db, str(i))
        _turn(db, str(i))
    # Answered-but-open replies are candidates, but they cannot take a
    # queued Session's place just because they come first in the seed list.
    for i in range(200):
        sid = str(i)
        message(db, sid, sid, 'result', 'Already answered', _stamp(OLD))
        db.execute(session_envelopes.insert().values(
            message_id=sid, session_id=sid, subject=sid, subject_key=sid, created_at=_stamp(OLD),
            expects='reply', when_='blocked', answered_at=_stamp(NOW),
        ))
    session(db, 'queue', at=_stamp(OLD))
    db.execute(message_deliveries.insert().values(
        id='pending', session_id='queue', priority='p1', state='queued', snapshot_json='{}',
        dispatch_sha256='d', snapshot_sha256='s', submitted_at=_stamp(NOW), updated_at=_stamp(NOW),
    ))
    plans = set()

    def explain(conn, cursor, sql, params, *args):
        if sql.lstrip().startswith('SELECT'):
            plans.update(row[3] for row in cursor.execute('EXPLAIN QUERY PLAN ' + sql, params))

    event.listen(db, 'before_cursor_execute', explain)
    board = read_board(db, OWNER, 'en', now=NOW)
    assert board['omitted'] == 3 and board['omitted_by_state'] == dict(stuck=0, go=0, wait=0, done=3)
    cards = {c['session_id']: c for c in board['sessions']}
    assert len(cards) == 200 and cards['overnight']['state'] == 'go'
    assert cards['queue']['state'] == 'wait'
    for key in ('ix_session_turns_terminal_session', 'uq_session_turns_live_session', 'ix_session_turns_session_created',
                'ix_message_deliveries_recovery_owner', 'ix_session_delegations_pending', 'ix_session_envelopes_open',
                'ix_definitions_armed_kind', 'ix_who_runs_outgoing'):
        assert any('SEARCH' in p and key in p for p in plans), sorted(plans)
    assert any('SEARCH r ' in p and 'status=?' in p for p in plans), sorted(plans)
    assert not any('TEMP B-TREE FOR ORDER BY' in p for p in plans)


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
