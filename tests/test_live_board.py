"""The board must derive live state, not reuse activity or infer an answer from a tap."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3

from alembic import command
import pytest
from sqlalchemy import event

from core.services.live_board import dispatches, read_board, read_snapshot
from core.services.who import Roster, set_line
from storage import migrations, session_digest
from storage.db import get_cached_sqlite_engine
from storage.models import agents, message_deliveries, run_definitions, scopes, session_envelopes, session_turns
from tests.test_inbox_questions import MEMBER, OWNER, VIEWER, _run
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_open_envelopes import _ask
from tests.test_ui_session_stream import _make_session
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
                                           omitted_by_state=dict(stuck=0, go=0, b=0, wait=0, done=0))
    panel = '/api/board/sessions/absent/dispatches'
    for role in ('owner', 'member'):
        response = management_http(role)('GET', panel)
        assert response.status_code == 200 and response.get_json() == {'enabled': False}
        assert response.headers['Cache-Control'] == 'private, no-store'
    assert management_http('viewer')('GET', panel).status_code == 403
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
    assert (cards['fresh']['line'], cards['fresh']['line_at']) == ('Its own account', NOW.isoformat())
    assert cards['stale']['line'] is cards['stale']['line_at'] is None and cards['stale']['waits_on'] == 'the runner'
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
    assert any('SEARCH' in p and 'ix_session_envelopes_asks' in p for p in plans), plans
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
        _turn(db, sid, None if sid in (main, team) else 'completed')
    snapshot = read_snapshot(db, MEMBER, 'zh', now=NOW)
    board = snapshot.feed
    head = dispatches(db, MEMBER, snapshot, 'worker')['self']
    assert (head['dispatched_by_session_id'], head['dispatched_by_title']) == (main, '歪比')
    assert [bot['name'] for bot in board['bots']] == ['歪比', 'Team']
    assert {c['session_id']: c['title'] for c in board['sessions']} == {
        main: '歪比', team: 'Team', 'worker': None,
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
    message(db, 'parent', 'parent-goal', 'user', 'Plan release', _stamp(OLD))
    _run(db, 'parent', sid, 'a')
    _run(db, 'worker', 'parent', 'b', 'a')
    _turn(db, 'worker')
    set_line(db, sid, 'From the roster', OLD)
    result = read_board(db, MEMBER, 'en', now=NOW)
    assert result['bots'] == [{'handle': 'team', 'name': 'Team', 'sentence': 'From the roster'}]
    card, = [c for c in result['sessions'] if not c['synthesized']]
    assert card['lane_bot_handle'] == 'team' and card['dispatched_by_title'] == 'Plan release'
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


def test_board_and_panel_prefer_deliberate_titles_then_who_goals_never_auto_titles(db):
    session_digest.update_settings(db, {'enabled': True})
    session(db, 'lead')
    message(db, 'lead', 'plan', 'user', 'Review changes', _stamp(OLD))
    for sid, source in [('human', 'user'), ('named', 'agent'), ('auto', 'backend'),
                        ('derived', 'derived_first_prompt'), ('cleared', 'user'), ('empty', None)]:
        session(db, sid)
        _run(db, sid, 'lead', sid)
        _turn(db, sid)
        db.exec_driver_sql('UPDATE agent_sessions SET metadata_json=?, title=? WHERE id=?',
                           (json.dumps({'title_source': source}), ' ' if sid == 'cleared' else f'Lane {sid}', sid))
        if sid != 'empty':
            message(db, sid, sid + '-first', 'harness', 'Original goal', _stamp(OLD))
            message(db, sid, sid + '-next', 'user', 'Check [tests](file:///a)\nMore details', _stamp(NOW))
    set_line(db, 'auto', 'Not the goal', NOW)
    snapshot = read_snapshot(db, MEMBER, 'en', now=NOW)
    expected = {'human': ('Lane human', 'deliberate'), 'named': ('Lane named', 'deliberate'),
                'auto': ('Check tests', 'goal'), 'derived': ('Check tests', 'goal'),
                'cleared': ('Check tests', 'goal'), 'empty': (None, None)}
    for rows in (snapshot.feed['sessions'], dispatches(db, MEMBER, snapshot, 'lead')['rows']):
        assert {c['session_id']: (c['title'], c['title_source']) for c in rows if c['session_id'] != 'lead'} == expected
    auto = next(c for c in dispatches(db, MEMBER, snapshot, 'lead')['rows'] if c['session_id'] == 'auto')
    head = dispatches(db, MEMBER, snapshot, 'auto')['self']
    assert auto['line_at'] == head['line_at'] == _stamp(NOW)
    assert (head['title'], head['title_source']) == expected['auto']
    assert head['line'] == 'Not the goal' and head['dispatched_by_title'] == 'Review changes'


def _busy_day(db):
    session_digest.update_settings(db, {'enabled': True})
    team = _bot(db, 'team', 'Team')
    _turn(db, team, None)
    _turn(db, _bot(db, 'quiet', 'Quiet'))

    def child(sid, parent, outcome='completed', offset=0):
        session(db, sid)
        db.exec_driver_sql("UPDATE agent_sessions SET visibility='background' WHERE id=?", (sid,))
        _run(db, sid, parent, sid)
        _turn(db, sid, outcome, at=MIDNIGHT + timedelta(seconds=offset))

    for i in range(10):
        child(f'lead{i}', team)
        child(f'mid{i}', f'lead{i // 2}')
    for i in range(260):
        child(f'leaf{i}', f'mid{i % 2}', {0: 'failed', 1: None}.get(i, 'completed'), i)
    for i in range(16):
        session(db, f'top{i}')
        _turn(db, f'top{i}')
    session(db, 'yesterday')
    _turn(db, 'yesterday', at=OLD)
    for i in range(31):
        child(f'other{i}', 'top0' if i else 'yesterday', 'completed' if i else None)
    session(db, 'gone')
    db.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='gone'")
    child('orphan', 'gone', 'failed')
    db.exec_driver_sql("UPDATE agent_sessions SET visibility='foreground' WHERE id='leaf2'")
    db.exec_driver_sql("UPDATE agent_sessions SET pinned=1 WHERE id='leaf3'")
    message(db, 'leaf4', 'person', 'user', 'Hello', _stamp(NOW))
    message(db, 'leaf5', 'ask', 'result', 'Question', _stamp(NOW))
    db.execute(session_envelopes.insert().values(message_id='ask', session_id='leaf5', subject='Ask',
               subject_key='ask', created_at=_stamp(NOW), expects='reply', when_='blocked'))
    message(db, 'leaf6', 'automatic', 'user', 'Not a person', _stamp(NOW))
    db.exec_driver_sql("UPDATE messages SET source='harness' WHERE id='automatic'")
    _turn(db, 'leaf6', at=NOW)
    set_line(db, 'lead0', 'Review the work', NOW)


def test_busy_day_folds_before_cutting_and_counts_each_descendants_own_state(db):
    _busy_day(db)
    board = read_board(db, MEMBER, 'en', now=NOW)
    cards = {c['session_id']: c for c in board['sessions']}
    assert board['total'] == 330 and len(cards) == 33 and not board['truncated'] and not board['omitted']
    assert {sid for sid, c in cards.items() if c['risen']} == {'orphan', 'leaf2', 'leaf3', 'leaf4', 'leaf5'}
    assert cards['orphan']['state'] == 'stuck' and cards['orphan']['dispatched_by_title'] is None
    assert cards['leaf4']['dispatched_by_session_id'] == 'mid0'
    assert cards['leaf4']['lane_bot_handle'] == 'team'
    assert cards['leaf5']['state'] == 'wait' and cards['leaf5']['blocked'] and cards['leaf5']['asks_open'] == 1
    lead = cards['lead0']
    assert lead['state'] == 'go' and lead['line'] == 'Review the work' and lead['dispatched_by_title'] is None
    assert lead['line_at'] == _stamp(NOW)
    assert lead['under'] == ['s', 'g', 'b'] + ['d'] * 57
    assert lead['under_total'] == 262 and lead['under_counts'] == dict(s=1, g=1, b=1, w=0, d=259)
    assert cards['leaf4']['dispatched_by_title'] is None
    assert cards['ses_team']['under'] == [] and 'ses_quiet' not in cards and len(board['bots']) == 2
    assert cards['top0']['under_total'] == 30 and cards['top0']['lane_bot_handle'] is None
    assert cards['yesterday']['synthesized'] and cards['yesterday']['state'] == 'go'
    assert cards['yesterday']['state_at'] == _stamp(MIDNIGHT)
    assert lead['state_at'] == _stamp(MIDNIGHT + timedelta(seconds=1))
    assert not cards['top0']['synthesized']


def test_dispatches_never_connect_through_a_private_chat(management_http, tmp_path):
    scope, private = _make_session(tmp_path)
    with get_cached_sqlite_engine().begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        conn.execute(scopes.update().where(scopes.c.id == scope).values(scope_type='private_agent_run'))
        for sid in ('lead', 'worker'):
            session(conn, sid)
            _ask(conn, sid, sid)
        _run(conn, private, 'lead', 'hidden')
        _run(conn, 'worker', private, 'public')
        _ask(conn, private, 'private-ask')
    member = management_http('member')
    assert member('GET', f'/api/board/sessions/{private}/dispatches').status_code == 404
    panel = member('GET', '/api/board/sessions/lead/dispatches')
    assert panel.status_code == 200 and panel.get_json()['rows'] == []
    board = member('GET', '/api/board').get_json()
    assert board['total'] == 2
    assert {c['session_id']: c['under'] for c in board['sessions']} == {'lead': [], 'worker': []}
    assert all(c['dispatched_by_title'] is c['dispatched_by_session_id'] is None for c in board['sessions'])
    head = member('GET', '/api/board/sessions/worker/dispatches').get_json()['self']
    assert head['dispatched_by_session_id'] is head['dispatched_by_title'] is head['state_at'] is None
    assert head['state'] == 'wait'


def test_panel_returns_thirty_latest_of_forty_finishes_and_counts_the_rest(db):
    session_digest.update_settings(db, {'enabled': True})
    session(db, 'lead')
    for i in range(40):
        sid = f'child{i}'
        session(db, sid)
        _run(db, sid, 'lead', sid)
        _turn(db, sid, at=MIDNIGHT + timedelta(seconds=i))
    panel = dispatches(db, OWNER, read_snapshot(db, OWNER, 'en', now=NOW), 'lead')
    assert (len(panel['rows']), panel['finished_more']) == (30, 10)
    assert [c['session_id'] for c in panel['rows']] == [f'child{i}' for i in range(39, 9, -1)]


def test_panel_lists_only_direct_dispatches_with_tree_states_then_latest_finishes(db):
    _busy_day(db)
    _ask(db, 'leaf7', 'not-blocking')
    snapshot = read_snapshot(db, OWNER, 'en', now=NOW)
    lead = dispatches(db, OWNER, snapshot, 'lead0')
    assert lead['line'] == 'Review the work'
    assert [(c['session_id'], c['state']) for c in lead['rows']] == [('mid1', 'go'), ('mid0', 'done')]
    assert lead['rows'][0]['under'] == ['g', 'b', 'w'] + ['d'] * 57
    assert lead['rows'][0]['under_counts'] == dict(s=0, g=1, b=1, w=1, d=127)
    assert lead['rows'][1]['under_counts'] == dict(s=1, g=0, b=0, w=0, d=129)
    assert lead['rows'][1]['under_total'] == 130 and lead['rows'][1]['under'][0] == 's'
    leaves = dispatches(db, OWNER, snapshot, 'mid1')
    assert leaves['self'] == dict(session_id='mid1', title=None, title_source=None, state='go', blocked=False, line=None,
                                  line_at=None, state_at=_stamp(MIDNIGHT + timedelta(seconds=1)),
                                  dispatched_by_session_id='lead0', dispatched_by_title=None)
    assert [c['session_id'] for c in leaves['rows']] == [f'leaf{i}' for i in (1, 7, 5, *range(259, 199, -2))]
    assert leaves['finished_more'] == 97 and not leaves['truncated']
    assert leaves['rows'][2]['asks_open'] == 1 and leaves['rows'][2]['blocked']
    assert dispatches(db, OWNER, snapshot, 'gone') is None
    assert dispatches(db, OWNER, snapshot, 'ses_team')['rows'][0]['session_id'] == 'lead0'


def test_stuck_child_does_not_reveal_whether_a_private_dispatcher_is_active(db):
    session_digest.update_settings(db, {'enabled': True})
    db.execute(scopes.insert().values(id='private', platform='avibe', scope_type='private_agent_run',
               native_id='private', is_private=1, supports_threads=0, metadata_json='{}',
               first_seen_at=_stamp(OLD), last_seen_at=_stamp(OLD), updated_at=_stamp(OLD)))
    session(db, 'secret', scope='private')
    session(db, 'worker')
    _run(db, 'worker', 'secret', 'dispatch')
    _turn(db, 'worker', 'failed')
    before = _cards(db, MEMBER)['worker']
    db.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id='secret'")
    assert before == _cards(db, MEMBER)['worker']
    assert before['risen'] and before['dispatched_by_session_id'] is before['dispatched_by_title'] is None


def test_deep_path_at_the_depth_limit_cannot_erase_a_known_bot_lane(db):
    session_digest.update_settings(db, {'enabled': True})
    bot = _bot(db, 'team', 'Team')
    for i in range(1, 10):
        session(db, str(i))
        _run(db, str(i), str(i - 1) if i > 1 else bot, f'run{i}')
    # The nearer, live child is classified first. The last path ends at 1.
    _turn(db, '2', None)
    _turn(db, '9')
    snapshot = read_snapshot(db, MEMBER, 'en', now=NOW)
    top = next(c for c in snapshot.feed['sessions'] if c['session_id'] == '1')
    assert top['synthesized'] and top['lane_bot_handle'] == 'team'
    assert top['under'] == ['g', 'd']
    assert [r['session_id'] for r in dispatches(db, MEMBER, snapshot, bot)['rows']] == ['1']


def test_dispatch_panel_knows_a_quiet_intermediate_parent_with_no_turn(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid in ('top', 'quiet', 'leaf'):
        session(db, sid)
    _run(db, 'quiet', 'top', 'dispatch')
    _run(db, 'leaf', 'quiet', 'nested')
    _turn(db, 'leaf', None)
    snapshot = read_snapshot(db, MEMBER, 'en', now=NOW)
    assert 'quiet' not in {c['session_id'] for c in snapshot.feed['sessions']}
    top = next(c for c in snapshot.feed['sessions'] if c['session_id'] == 'top')
    assert top['synthesized'] and top['under_total'] == 1 and snapshot.feed['total'] == 1
    root = dispatches(db, MEMBER, snapshot, 'top')
    assert root['self']['state_at'] == top['state_at'] == _stamp(MIDNIGHT)
    middle, = root['rows']
    assert middle['session_id'] == 'quiet' and middle['state'] == 'go' and middle['under'] == ['g']
    panel = dispatches(db, MEMBER, snapshot, 'quiet')
    assert panel['self']['state'] == 'go' and panel['self']['state_at'] == _stamp(MIDNIGHT)
    assert panel['self']['dispatched_by_session_id'] == 'top'
    assert [r['session_id'] for r in panel['rows']] == ['leaf']


@pytest.mark.parametrize('start', [OLD, NOW])
def test_working_since_includes_both_lead_and_descendant_turns(db, start):
    session_digest.update_settings(db, {'enabled': True})
    for sid, at in [('lead', start), ('child', MIDNIGHT)]:
        session(db, sid)
        _turn(db, sid, None, at=at)
    _run(db, 'child', 'lead', 'dispatch')
    assert _cards(db)['lead']['state_at'] == _stamp(min(start, MIDNIGHT))


def test_tree_go_outranks_blocked_wait_but_never_lights_up_a_finished_bot(db):
    session_digest.update_settings(db, {'enabled': True})
    bot = _bot(db, 'team', 'Team')
    _turn(db, bot)
    for sid, parent in [('lead', bot), ('child', 'lead')]:
        session(db, sid)
        _run(db, sid, parent, sid)
    db.exec_driver_sql("UPDATE agent_sessions SET visibility='background' WHERE id='child'")
    _turn(db, 'child', None)
    _ask(db, 'lead', 'q')
    db.exec_driver_sql("UPDATE session_envelopes SET when_='blocked'")
    cards = _cards(db)
    assert set(cards) == {'lead'}
    assert cards['lead']['state'] == 'go' and not cards['lead']['blocked'] and cards['lead']['asks_open'] == 1
    db.exec_driver_sql("UPDATE session_turns SET state='terminal',terminal_at=?,terminal_outcome='completed' "
                       "WHERE session_id='child'", (_stamp(NOW),))
    assert _cards(db)['lead']['blocked']
    db.exec_driver_sql('UPDATE session_envelopes SET answered_at=?', (_stamp(NOW),))
    card, = _cards(db).values()
    assert card['synthesized'] and card['state'] == 'done' and card['under'] == ['d']


def test_creation_cycles_stop_before_counting_self_and_missing_dispatcher_rises(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid, parent in [('a', 'b'), ('b', 'a'), ('failed', 'absent')]:
        session(db, sid)
        _run(db, sid, parent, sid)
        _turn(db, sid, 'failed' if sid == 'failed' else 'completed')
    db.exec_driver_sql("UPDATE agent_sessions SET visibility='background'")
    cards = _cards(db)
    assert cards['failed']['risen'] and cards['failed']['dispatched_by_title'] is None
    assert cards['a']['under'] == cards['b']['under'] == ['d']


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
    assert capped['total'] == 203
    assert capped['omitted'] == 3 and capped['omitted_by_state'] == dict(stuck=0, go=2, b=0, wait=1, done=0)
    # Enough failures to push both waits off the board; count the blocker only once.
    db.exec_driver_sql("UPDATE session_turns SET state='terminal', terminal_outcome='failed', terminal_at=? "
                       "WHERE state='active'", (_stamp(NOW),))
    capped = read_board(db, OWNER, 'en', now=NOW)
    assert capped['omitted'] == 3 and capped['omitted_by_state'] == dict(stuck=1, go=0, b=1, wait=1, done=0)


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
    # A background child exercises the indexed human and parent probes, not
    # just the first-level reads. Keep the same number of cards as before.
    session(db, 'background')
    db.exec_driver_sql("UPDATE agent_sessions SET visibility='background' WHERE id='background'")
    _run(db, 'background', 'overnight', 'child')
    _turn(db, 'background')
    plans = set()

    def explain(conn, cursor, sql, params, *args):
        if sql.lstrip().startswith('SELECT'):
            plans.update(row[3] for row in cursor.execute('EXPLAIN QUERY PLAN ' + sql, params))

    event.listen(db, 'before_cursor_execute', explain)
    snapshot = read_snapshot(db, OWNER, 'en', now=NOW)
    board = snapshot.feed
    assert dispatches(db, OWNER, snapshot, '0')['self']['state'] == 'done'
    assert any('SEARCH session_turns ' in p and 'session_id=?' in p and 'COVERING' in p for p in plans), plans
    assert board['omitted'] == 3 and board['omitted_by_state'] == dict(stuck=0, go=0, b=0, wait=0, done=3)
    cards = {c['session_id']: c for c in board['sessions']}
    assert len(cards) == 200 and cards['overnight']['state'] == 'go'
    assert cards['queue']['state'] == 'wait'
    for key in ('ix_session_turns_terminal_session', 'uq_session_turns_live_session', 'ix_session_turns_session_created',
                'ix_message_deliveries_recovery_owner', 'ix_session_delegations_pending', 'ix_session_envelopes_unanswered',
                'ix_definitions_armed_kind', 'ix_who_runs_outgoing', 'ix_delegations_recipient_message'):
        assert any('SEARCH' in p and key in p for p in plans), sorted(plans)
    for key in ('ix_agent_runs_session_parent_lookup', 'ix_who_messages_legacy', 'ix_who_runs_incoming'):
        assert any('SEARCH' in p and key in p and 'session_id=?' in p for p in plans), sorted(plans)
    assert any('SEARCH w ' in p and 'session_id=?' in p for p in plans), sorted(plans)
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
