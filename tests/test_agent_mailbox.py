"""Numbering tests cannot detect an inbox leak, a second settlement or a spurious wake."""

from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from core.handlers import agent_mailbox as handler
from storage import agent_mailbox as store
from storage.agent_messages import enqueue_message_run
from storage.agent_session_rows import create_agent_session_row
from storage.background import SQLiteBackgroundTaskStore
from storage.db import create_sqlite_engine
from storage.message_deliveries import insert_delivery
from storage.message_when import message_when, set_when
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError, invocation_authority

ALICE, BOB, FORK = 'sesalice', 'ses_bob', 'sesfork'
START = datetime(2026, 12, 24, 1, tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    def move(days=0, seconds=0):
        now = START + timedelta(days=days, seconds=seconds)
        for module in (handler, store):
            monkeypatch.setattr(module, 'utc_now', lambda: now)
        return now
    move()
    return move


@pytest.fixture
def db(sqlite_schema_db_factory, tmp_path, clock):
    engine = create_sqlite_engine(sqlite_schema_db_factory(tmp_path / 'box.sqlite'))
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("""INSERT INTO agents(id,name,normalized_name,backend,enabled,source,metadata_json,created_at,updated_at)
                VALUES ('bot-bob','bob','bob','vibey',1,'user','{"bot":{"handle":"bob"}}','now','now')""")
            for name in (ALICE, BOB, FORK):
                create_agent_session_row(conn, session_id=name, session_anchor=name, scope_id=None,
                                         agent_id='bot-bob' if name == BOB else None,
                                         agent_backend='vibey', workdir=str(tmp_path))
        yield engine
    finally:
        engine.dispose()


def keep(db, body='first\nSecret %_', sender=ALICE, receiver=BOB, **options):
    with db.begin() as conn:
        return store.keep_message(conn, sender, receiver, body, **options)


def box(db, sid=BOB, op='inbox.list', **fields):
    env = {'AVIBE_SESSION_ID': sid} if sid else {}
    invocation = SimpleNamespace(caller_env=env, stores=SimpleNamespace(session_engine=db))
    if op.endswith('.list'):
        fields = dict({'all': False, 'q': None}, **fields)
    if op != 'outbox.withdraw':
        fields.setdefault('address', None)
    return handler.execute_box(op, Namespace(**fields), invocation)


def read(db, address=None, sid=BOB):
    return box(db, sid, 'inbox.read', address=address)


def withdraw(db, number=1, sid=ALICE):
    return box(db, sid, 'outbox.withdraw', number=number)


def out(db, **kwargs):
    return box(db, ALICE, 'outbox.list', **kwargs)['items']


def test_kept_never_wakes_and_receiver_cannot_search_or_preview(db):
    assert keep(db) == dict(ok=True, number=1, kept=True)
    assert box(db) == dict(ok=True, unread=1, senders=[dict(address=ALICE, count=1, since=START.isoformat())])
    assert box(db, all=True)['items'] == [dict(number=1, address=ALICE, at=START.isoformat(), state='unread')]
    assert box(db, q='Secret') == box(db, all=True, q='absent') == dict(ok=True, items=[], remaining=0, unsearched=1)
    assert out(db, address='b*b', q='none SECRET')[0]['text'] == 'first'
    assert out(db, q='%_')[0]['state'] == 'waiting' and out(db, q='%%%') == []
    with db.connect() as conn:
        for table in ('agent_runs', 'message_deliveries', 'session_delegations', 'session_turns'):
            assert not conn.exec_driver_sql(f'SELECT 1 FROM {table}').first()
        assert 'Secret' not in str(conn.exec_driver_sql('SELECT * FROM agent_messages').all())


def test_inbox_query_searches_read_history_and_counts_only_matching_unread(db, clock):
    body = '\r\n \t\n' + 'x'*81 + '\nneedle'
    keep(db, body)
    assert out(db)[0]['text'] == 'x'*80
    assert read(db)['items'][0]['text'] == body
    keep(db, 'needle')
    keep(db, 'hidden')
    keep(db, sender=FORK)
    keep(db, 'withdrawn')
    withdraw(db, 5)
    query = box(db, q='missing NEEDLE', address='sesa*')
    assert query == box(db, all=True, q='needle', address=ALICE)
    assert query['unsearched'] == 2 and query['items'] == [
        dict(number=1, address=ALICE, at=START.isoformat(), state='read', text='x'*80)]
    assert box(db, q='anything')['unsearched'] == 3
    clock(31)
    assert box(db, q='needle') == dict(ok=True, items=[], remaining=0, unsearched=0)


def test_invocation_not_a_flag_controls_ownership_and_authority(db):
    assert box(db, None)['code'] == keep(db, sender=None)['code'] == 'needs_session'
    keep(db)
    assert not box(db, FORK, all=True)['items']
    assert withdraw(db, sid=FORK)['code'] == 'not_yours'
    assert read(db, ALICE+'/1', FORK)['code'] == 'not_to_you'
    with pytest.raises(ValueError, match='invalid_box_arguments'):
        box(db, FORK, session_id=BOB)
    with pytest.raises(ValueError, match='invalid_box_arguments'):
        withdraw(db, True)
    assert read(db, ALICE+'/0')['code'] == 'invalid_address'
    with invocation_authority(AuthorizationContext(instance_role='viewer')), pytest.raises(InstanceAuthorizationError):
        read(db)
    assert box(db)['unread'] == 1
    with db.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (BOB,))
    with pytest.raises(LookupError):
        read(db)
    assert keep(db)['code'] == 'unknown_address'


def test_session_id_shadows_handle_even_on_numbered_reread(db, tmp_path):
    keep(db, sender=BOB, receiver=ALICE)
    with db.begin() as conn:
        create_agent_session_row(conn, session_id='bob', session_anchor='bob', scope_id=None,
                                 agent_backend='vibey', workdir=str(tmp_path))
    assert read(db, 'bob/1', ALICE)['code'] == 'not_to_you'
    assert box(db, ALICE)['senders'][0]['address'] == BOB
    assert read(db, BOB+'/1', ALICE)['items'][0]['number'] == 1


def test_open_reverse_wait_only_blocks_kept_and_does_not_change(db):
    with db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO session_delegations VALUES (?,?,'m','r','open',NULL,'now')", (BOB, ALICE))
    assert keep(db, no_reply=True)['code'] == 'waiting_for_answer'
    assert keep(db, sender=BOB, receiver=ALICE)['number'] == 1
    with db.begin() as conn:
        assert conn.exec_driver_sql('SELECT state FROM session_delegations').scalar() == 'open'
        conn.exec_driver_sql("UPDATE session_delegations SET state='answered'")
    assert keep(db)['number'] == 2


def test_withdrawn_equals_missing_including_guessed_answers(db):
    keep(db)
    assert keep(db, sender=BOB, receiver=ALICE, answers=1)['code'] == 'unread_answer'
    assert keep(db, sender=FORK, receiver=ALICE, answers=1)['code'] == 'wrong_answer'
    assert withdraw(db) == dict(ok=True, number=1, address='bob', already=False)
    assert withdraw(db)['already']
    assert keep(db, sender=BOB, receiver=ALICE, answers=1)['code'] == 'wrong_answer'
    assert read(db, ALICE+'/1') == dict(ok=False, code='not_to_you', number=1)
    assert not box(db, all=True)['items'] and not box(db)['unread']
    assert not out(db) and not out(db, all=True, q='first')
    assert out(db, all=True) == [dict(number=1, at=START.isoformat(), address='bob', state='withdrawn')]
    with db.connect() as conn:
        assert not conn.exec_driver_sql('SELECT * FROM agent_message_bodies').first()


def test_only_numbered_answer_counts_and_a_withdrawn_answer_disappears(db):
    keep(db)
    read(db)
    assert keep(db, sender=BOB, receiver=ALICE)['ok']
    assert box(db, all=True)['items'][0]['state'] == 'read'
    assert keep(db, sender=BOB, receiver=ALICE, answers=1)['number'] == 3
    assert box(db, all=True)['items'][0]['state'] == 'answered'
    assert out(db, all=True)[0]['state'] == 'delivered'
    assert withdraw(db, 3, BOB)['ok']
    assert box(db, all=True)['items'][0]['state'] == 'read'
    keep(db, sender=BOB, receiver=ALICE, answers=1)
    assert read(db, 'bob/4', ALICE)['items'][0]['number'] == 4
    assert out(db, all=True)[0]['state'] == 'answered'


def test_exact_bytes_whole_messages_remaining_and_lost_result(db):
    for body in ('猫' * 5461, 'a', 'é' * 8193, 'last'):
        keep(db, body)
    keep(db, 'unrelated', sender=FORK)
    first = read(db, ALICE)
    assert [i['number'] for i in first['items']] == [1, 2] and first['remaining'] == 2
    db.dispose()
    assert read(db, FORK+'/1')['code'] == 'not_to_you'
    assert read(db, ALICE+'/1')['items'][0]['text'] == '猫' * 5461
    assert withdraw(db)['code'] == 'already_read'
    assert box(db)['unread'] == 3
    oversized = read(db, ALICE)
    assert [i['text'] for i in oversized['items']] == ['é' * 8193] and oversized['remaining'] == 1
    assert box(db, address='sesa*')['unread'] == 1
    assert box(db, all=True, q='猫')['items'][0]['state'] == 'read'


def test_read_races_withdraw_exactly_one_wins(db):
    keep(db)
    barrier = Barrier(2)

    def race(fn):
        barrier.wait(timeout=5)
        return fn(db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        got, took = pool.map(race, [read, withdraw])
    assert bool(got['items']) != took['ok']
    assert not box(db)['unread']
    if took['ok']:
        assert read(db, ALICE+'/1')['code'] == 'not_to_you'
    else:
        assert took['code'] == 'already_read' and got['items'][0]['text'].endswith('Secret %_')


def test_body_failure_is_atomic_and_exception_omits_text(db):
    with db.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail BEFORE INSERT ON agent_message_bodies BEGIN SELECT raise(ABORT,'x'); END")
    with pytest.raises(RuntimeError, match='message_body_write_failed') as exc:
        keep(db)
    assert 'Secret' not in str(exc.value)
    assert not out(db, all=True)


def test_expiry_runs_on_distinct_clocks_even_if_sweep_is_late(db, clock):
    keep(db)
    keep(db)
    clock(29)
    read(db, ALICE+'/2')
    clock(30)
    assert not box(db)['unread'] and not read(db)['items']
    assert withdraw(db)['code'] == 'not_delivered'
    assert out(db) == [dict(number=1, address='bob', at=START.isoformat(), state='not_delivered')]
    now = clock(36)
    assert not out(db, all=True)
    with db.begin() as conn:
        assert store.expire_messages(conn, now) == 1
        assert conn.exec_driver_sql('SELECT number FROM agent_message_bodies').all() == [(2,)]
    assert out(db)[0]['state'] == 'not_delivered'
    clock(37)
    assert not out(db)
    assert read(db, ALICE+'/2')['items'][0]['number'] == 2
    now = clock(59)
    assert read(db, ALICE+'/2')['code'] == 'not_to_you'
    with db.begin() as conn:
        assert store.expire_messages(conn, now) == 1 and not store.expire_messages(conn, now)
        assert conn.exec_driver_sql('SELECT held_state FROM agent_messages ORDER BY number').all() == [('not_delivered',), ('read',)]


@pytest.mark.parametrize('delete', [False, True])
def test_sender_teardown_preserves_unread_and_reread_until_their_deadlines(db, clock, delete):
    keep(db, 'read earlier')
    read(db)
    keep(db, 'report\nwhole text')
    with db.begin() as conn:
        store.archive_mailbox(conn, ALICE, START)
        sql = 'DELETE FROM agent_sessions' if delete else "UPDATE agent_sessions SET status='archived'"
        conn.exec_driver_sql(sql+' WHERE id=?', (ALICE,))
    clock(29)
    assert box(db)['unread'] == 1
    assert box(db, q='earlier')['items'][0]['text'] == 'read earlier'
    assert read(db, ALICE+'/1')['items'][0]['text'] == 'read earlier'
    assert read(db, ALICE)['items'][0]['text'] == 'report\nwhole text'
    clock(31)
    assert read(db, ALICE+'/1')['code'] == 'not_to_you'
    assert read(db, ALICE+'/2')['items'][0]['text'] == 'report\nwhole text'


def test_receiver_archive_erases_both_states_without_changing_a_read(db):
    keep(db)
    keep(db)
    read(db, ALICE+'/1')
    with db.begin() as conn:
        store.archive_mailbox(conn, BOB, START)
        assert not conn.exec_driver_sql('SELECT * FROM agent_message_bodies').first()
    assert withdraw(db)['code'] == 'already_read'
    assert withdraw(db, 2)['code'] == 'not_delivered'
    assert read(db, ALICE+'/1')['code'] == 'not_to_you'
    assert all('text' not in item for item in out(db, all=True))


def push(db, key, *, status='queued', delivery=None, history=None, end=None):
    values = SQLiteBackgroundTaskStore._run_values(dict(
        id=key, session_id=BOB, source_actor=ALICE, source_kind='agent', run_type='agent_run',
        status=status, prompt='prompt '+key, created_at=store.utc_now().isoformat(), agent_backend='vibey',
    ))
    with db.begin() as conn:
        if delivery:
            insert_delivery(conn, delivery_id=key, session_id=BOB, priority='p3', state=delivery,
                            snapshot={}, dispatch_text='prompt '+key, history_event=history)
        number = enqueue_message_run(conn, values)
        conn.exec_driver_sql('UPDATE agent_runs SET delivery_id=?,completed_at=? WHERE id=?',
                             (key if delivery else None, end, key))
        return message_when(conn, number)


def test_push_handoff_evidence_not_run_success_or_current_queue_alone(db, clock):
    push(db, 'live')
    push(db, 'queued', delivery='queued')
    push(db, 'failed', status='failed', end=START.isoformat())
    push(db, 'carry', delivery='queued', history={'kind': 'turn_carry'})
    push(db, 'lost', delivery='queued', history={'kind': 'start', 'outcome': 'restart_replayed'})
    push(db, 'done', status='succeeded', end=START.isoformat())
    assert [i['state'] for i in out(db)] == ['waiting', 'waiting', 'not_delivered']
    assert [i['number'] for i in box(db, all=True)['items']] == [4, 5, 6]
    assert read(db, ALICE+'/2')['code'] == 'not_to_you'
    assert read(db, ALICE+'/6')['items'][0]['text'] == 'prompt done'
    assert withdraw(db)['code'] == 'not_later'
    clock(8)
    assert len(out(db)) == 2 and len(out(db, all=True)) == 6
    now = clock(40)
    with db.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_runs SET status='canceled',completed_at=? WHERE id='live'", (now.isoformat(),))
    assert not out(db, all=True)
    assert not out(db)  # even a recent cancellation cannot bring back a push sent over 30 days ago


@pytest.mark.parametrize('outcome,expected', [('steer_unconfirmed', 'delivered'), ('not_written', 'not_delivered')])
def test_retired_delivery_needs_history_to_distinguish_lost_ack_from_rejection(db, outcome, expected):
    from storage.message_deliveries import record_definitive_attempt

    push(db, 'retiring', delivery='queued', status='failed', end=START.isoformat())
    with db.begin() as conn:
        assert record_definitive_attempt(conn, 'retiring', expected_version=1, expected_states=['queued'],
                                         next_state='retired', outcome=outcome)
    assert out(db, all=True)[0]['state'] == expected
    assert bool(box(db, all=True)['items']) == (expected == 'delivered')


def test_card_tracks_actual_pair_not_status_or_spelling(db, clock):
    with db.begin() as conn:
        set_when(conn, BOB, 'x'*200, START)
        for invalid in ('one\ntwo', 'x'*201, 'a\x00'):
            with pytest.raises(ValueError, match='invalid_when'):
                set_when(conn, BOB, invalid, START)
    assert keep(db)['when'] == 'x'*200
    assert 'when' not in keep(db)
    assert 'when' not in keep(db, receiver=FORK)
    assert keep(db, sender=FORK)['when'] == 'x'*200
    with db.begin() as conn:
        set_when(conn, BOB, 'x'*200, clock(1))
    assert push(db, 'previous') is None
    with db.begin() as conn:
        set_when(conn, BOB, 'changed', clock(2))
    assert push(db, 'next') == 'changed'
    assert 'when' not in keep(db)
    with db.begin() as conn:
        set_when(conn, BOB, '   ', clock(3))
        assert not conn.exec_driver_sql('SELECT * FROM session_message_when').first()


def test_plans_bound_open_history_and_sweep_to_work_in_hand(db):
    statements = []

    @event.listens_for(db, 'before_cursor_execute')
    def capture(_conn, _cursor, sql, params, *_):
        if 'agent_messages' in sql and not sql.startswith('EXPLAIN'):
            statements.append((sql, params))

    keep(db)
    box(db)
    box(db, all=True)
    out(db)
    out(db, all=True)
    read(db)
    with db.begin() as conn:
        store.archive_mailbox(conn, BOB, START)
        store.expire_messages(conn, START)
        plans = ['\n'.join(r[3] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params))
                 for sql, params in statements]
        assert len(conn.exec_driver_sql('PRAGMA index_list(agent_messages)').all()) <= 6
        assert not any(i.name == 'ix_agent_runs_sender_end' for i in conn.exec_driver_sql('PRAGMA index_list(agent_runs)'))
    plan = '\n'.join(plans)
    for index in ('in (receiver_session_id=? AND held_state=? AND created_at>',
                  'out (sender_session_id=? AND created_at>', 'pair', 'answer', 'expire'):
        assert 'ix_agent_messages_'+index in plan, plan
    assert plan.count('ix_agent_messages_out (sender_session_id=? AND created_at>') == 2, plan
    assert plan.count('ix_agent_messages_in (receiver_session_id=? AND held_state=?)') >= 3, plan
    for scan in ('SCAN m ', 'SCAN agent_', 'SCAN r ', 'TEMP B-TREE', 'ix_agent_messages_out (sender_session_id=?)'):
        assert scan not in plan, plan
