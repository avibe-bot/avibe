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


def _turn(conn, sid, outcome='completed', *, at=MIDNIGHT, evidence=None, kind=None):
    tid = sid + _stamp(at)
    conn.execute(session_turns.insert().values(
        id=tid, session_id=sid, initial_delivery_id=tid, state='terminal' if outcome else 'active',
        backend='vibey', start_attempt_id=tid, dispatch_text='go', dispatch_sha256='hash',
        start_receipt_outcome='not_written' if outcome == 'not_written' else 'accepted',
        created_at=_stamp(at), updated_at=_stamp(at), started_at=_stamp(at),
        terminal_at=_stamp(at) if outcome else None, terminal_outcome=outcome,
        terminal_evidence_kind=kind, terminal_evidence_json=json.dumps(evidence or {}),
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
        assert response.get_json() == dict(enabled=False, bots=[], sessions=[])
    assert management_http('viewer')('GET', '/api/board').status_code == 403


def test_only_terminal_failure_or_confirmed_retired_input_counts_as_system_stuck(db):
    session_digest.update_settings(db, {'enabled': True})
    for sid, outcome, kind, retired in (
        ('failure', 'failed', None, False), ('stop', 'canceled', None, False),
        ('resend', 'not_written', 'definitive_prewrite_failure', True),
        ('requeue', 'not_written', 'definitive_prewrite_failure', False),
        ('shutdown', 'not_written', 'service_shutdown_deferred_successor', False),
        ('replacement', 'not_written', 'replacement_run_canceled', False),
        ('prewrite-stop', 'not_written', 'user_stop_before_native_write', True),
        ('success', 'completed', None, False),
    ):
        session(db, sid, at=_stamp(OLD))
        _turn(db, sid, outcome, kind=kind, evidence={'retire_input': retired})
    cards = _cards(db)
    assert len(cards) == 8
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
    row = _cards(db)['many']
    assert row['asks_open'] == 101 and row['blocked']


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


def test_bot_sentence_fallback_and_unreadable_ancestor_never_supplies_a_lane_or_title(db):
    session_digest.update_settings(db, {'enabled': True})
    sid = 'ses_team'
    db.execute(agents.insert().values(
        id='team', name='team', normalized_name='team', backend='vibey', enabled=1, source='user',
        metadata_json='{"bot":{"display_name":"Team","handle":"team"}}', created_at=_stamp(OLD), updated_at=_stamp(OLD),
    ))
    for s in (sid, 'parent', 'worker'):
        session(db, s, at=_stamp(OLD))
    db.exec_driver_sql('UPDATE agent_sessions SET agent_id=?,metadata_json=? WHERE id=?', ('team', '{"kind":"bot"}', sid))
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
    cards = _cards(db)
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
