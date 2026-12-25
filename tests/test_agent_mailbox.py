"""Numbering tests cannot detect an inbox leak, a second settlement or a spurious wake."""

from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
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


def test_upgrade_preserves_waiting_body_and_original_number_through_rollback(db):
    from pathlib import Path

    from alembic import command

    from storage import migrations

    kept = keep(db, 'after update')
    path = Path(db.url.database)
    db.dispose()
    command.downgrade(migrations.alembic_config(path), '20261225_0142')
    migrations.run_migrations(path, revision='20261225_0143')
    assert box(db)['unread'] == 1
    assert read(db, ALICE+'/'+str(kept['number']))['items'][0]['text'] == 'after update'


def test_kept_never_wakes_and_receiver_cannot_search_or_preview(db):
    assert keep(db) == dict(ok=True, number=1, kept=True)
    assert box(db) == dict(ok=True, unread=1, remaining=0, senders=[dict(address=ALICE, count=1, since=START.isoformat())])
    assert box(db, all=True)['items'] == [dict(number=1, address=ALICE, at=START.isoformat(), state='unread')]
    assert box(db, q='Secret') == box(db, all=True, q='absent') == dict(ok=True, items=[], remaining=0, unsearched=1)
    assert out(db, address='b*b', q='none SECRET')[0]['text'] == 'first'
    assert out(db, q='%_')[0]['state'] == 'waiting' and out(db, q='%%%') == []
    with db.connect() as conn:
        for table in ('agent_runs', 'message_deliveries', 'session_delegations', 'session_turns'):
            assert not conn.exec_driver_sql(f'SELECT 1 FROM {table}').first()
        assert 'Secret' not in str(conn.exec_driver_sql('SELECT * FROM agent_messages').all())


def test_inbox_query_searches_read_history_and_counts_only_matching_unread(db, clock):
    body = '\r\n \t\n' + ' '*88 + 'x'*81 + '\nneedle'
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
    assert box(db, q='  \t') == box(db, q='') == box(db)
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


def test_room_number_is_not_a_mailbox_entry_even_for_its_author(db):
    # A shared ledger id must not leak room activity via outbox --all or withdrawal.
    # Ordinary mailbox fixtures exercise only Run and held rows.
    with db.begin() as conn:
        n = conn.exec_driver_sql("""INSERT INTO agent_messages
            (sender_session_id,receiver_session_id,wished,reply_wanted,created_at,held_state)
            VALUES (?,?,'now',0,?,'room')""", (ALICE, BOB, START.isoformat())).lastrowid
    assert not out(db, all=True) and not box(db, all=True)['items']
    assert withdraw(db, n)['code'] == 'not_yours'
    assert read(db, f'{ALICE}/{n}')['code'] == 'not_to_you'
    assert keep(db, sender=BOB, receiver=ALICE, answers=n)['code'] == 'wrong_answer'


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
    keep(db, sender=BOB, receiver=ALICE, answers=1, no_reply=True)
    answer = read(db, 'bob/4', ALICE)['items'][0]
    assert answer['number'] == 4 and answer['answers'] == 1 and answer['reply_wanted'] is False
    assert read(db, '4', ALICE)['items'] == [answer]
    assert out(db, all=True)[0]['state'] == 'answered'


def test_number_alone_and_exact_peer_are_checked_before_settlement(db):
    # The old number-only withdrawal cannot catch a client dropping a mismatched peer.
    keep(db)
    assert box(db, ALICE, 'outbox.withdraw', number=1, address=FORK)['code'] == 'not_yours'
    assert read(db, FORK+'/1')['code'] == 'not_to_you'
    assert read(db, '*/1')['code'] == 'invalid_address'
    assert box(db)['unread'] == 1
    assert box(db, ALICE, 'outbox.withdraw', number=1, address='bob')['ok']
    assert read(db, '1')['code'] == 'not_to_you'
    push(db, 'script', sender=None, status='succeeded')
    assert read(db, '2')['items'][0]['text'] == 'prompt script'


def test_only_newest_matching_numbers_survive_the_query_limit(db):
    # A post-limit filter or a count of all candidates would include the wrong older rows.
    for _ in range(52):
        keep(db, 'hit')
    keep(db, 'miss')
    keep(db, sender=FORK)
    page = box(db, ALICE, 'outbox.list', q='hit')
    assert page['remaining'] == 2 and [i['number'] for i in page['items']] == list(range(3, 53))
    page = box(db, all=True, address=ALICE)
    assert page['remaining'] == 3 and [i['number'] for i in page['items']] == list(range(4, 54))
    with db.connect() as conn:
        result = store.older_waiting(conn, ALICE, BOB, 54)
        assert [i['number'] for i in result['waiting']] == list(range(49, 54)) and result['waiting_remaining'] == 48
    assert len(read(db)['items']) == 54
    assert box(db, q='hit')['remaining'] == 2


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


def test_only_the_returned_hundred_are_read(db):
    with db.begin() as conn:
        for i in range(102):
            store.keep_message(conn, ALICE, BOB, str(i))
    page = read(db)
    assert page['remaining'] == 2 and [i['number'] for i in page['items']] == list(range(1, 101))
    assert box(db)['unread'] == 2
    assert [i['number'] for i in read(db)['items']] == [101, 102]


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
    assert keep(db, sender=BOB, receiver=ALICE, answers=1)['code'] == 'wrong_answer'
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
    assert read(db, ALICE+'/2')['code'] == 'text_erased'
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
    assert read(db, ALICE+'/1')['code'] == 'text_erased'
    assert read(db, ALICE+'/2')['items'][0]['text'] == 'report\nwhole text'


def test_history_free_clear_keeps_identity_and_erases_incoming_only(db):
    from sqlalchemy import select
    from storage.models import agent_sessions
    from storage.sessions_service import _delete_agent_session_rows, RECLAIM_PAUSE

    keep(db, sender=BOB, receiver=ALICE)
    keep(db, sender=ALICE, receiver=FORK)
    with db.begin() as conn:
        ids = select(agent_sessions.c.id).where(agent_sessions.c.id == ALICE)
        assert _delete_agent_session_rows(conn, ids, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None) == 1
        assert conn.exec_driver_sql('SELECT status FROM agent_sessions WHERE id=?', (ALICE,)).scalar() == 'archived'
        assert conn.exec_driver_sql('SELECT number FROM agent_message_bodies').scalars().all() == [2]
    assert read(db, sid=FORK)['items'][0]['number'] == 2


def test_receiver_archive_erases_both_states_without_changing_a_read(db):
    keep(db)
    keep(db)
    read(db, ALICE+'/1')
    with db.begin() as conn:
        store.archive_mailbox(conn, BOB, START)
        assert not conn.exec_driver_sql('SELECT * FROM agent_message_bodies').first()
    assert withdraw(db)['code'] == 'already_read'
    assert withdraw(db, 2)['code'] == 'not_delivered'
    assert read(db, ALICE+'/1')['code'] == 'text_erased'
    assert read(db, FORK+'/1')['code'] == 'not_to_you'
    assert all('text' not in item for item in out(db, all=True))


def push(db, key, *, status='queued', delivery=None, history=None, end=None, sender=ALICE, receiver=BOB, answers=None):
    values = SQLiteBackgroundTaskStore._run_values(dict(
        id=key, session_id=receiver, source_actor=sender, source_kind='agent' if sender else 'cli', run_type='agent_run',
        metadata={'answers': answers}, status=status, prompt='prompt '+key, created_at=store.utc_now().isoformat(),
        agent_backend='vibey',
    ))
    with db.begin() as conn:
        if delivery:
            insert_delivery(conn, delivery_id=key, session_id=receiver, priority='p3', state=delivery,
                            snapshot=dict(session_id=receiver, author='user', type='text', platform='avibe',
                                          content_text='prompt '+key, content_json='{}', metadata_json='{}'),
                            dispatch_text='prompt '+key, history_event=history)
        number = enqueue_message_run(conn, values)
        conn.exec_driver_sql('UPDATE agent_runs SET delivery_id=?,completed_at=? WHERE id=?',
                             (key if delivery else None, end, key))
        return number


def test_push_handoff_evidence_not_run_success_or_current_queue_alone(db, clock):
    push(db, 'live')
    push(db, 'queued', delivery='queued')
    push(db, 'failed', status='failed', end=START.isoformat())
    push(db, 'carry', delivery='queued', history={'kind': 'turn_carry'})
    push(db, 'lost', delivery='queued', history={'kind': 'start', 'outcome': 'restart_replayed'})
    push(db, 'done', status='succeeded', end=START.isoformat())
    assert [i['state'] for i in out(db)] == ['waiting', 'waiting', 'not_delivered', 'not_certain']
    assert [i['number'] for i in box(db, all=True)['items']] == [4, 5, 6]
    assert read(db, ALICE+'/5')['items'][0]['text'] == 'prompt lost'
    assert read(db, ALICE+'/2')['code'] == 'not_to_you'
    assert read(db, ALICE+'/6')['items'][0]['text'] == 'prompt done'
    assert withdraw(db, 4)['code'] == 'already_read'
    assert withdraw(db, 5)['code'] == 'not_certain'
    clock(7)
    assert len(out(db)) == 2 and len(out(db, all=True)) == 6
    assert out(db, q='prompt') == out(db, all=True)
    assert out(db, q='lost')[0]['state'] == 'not_certain'
    assert out(db, q='done')[0]['state'] == 'delivered'
    now = clock(40)
    with db.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_runs SET status='canceled',completed_at=? WHERE id='live'", (now.isoformat(),))
    assert not out(db, all=True) and not out(db, q='prompt')
    assert not out(db)  # even a recent cancellation cannot bring back a push sent over 30 days ago


@pytest.mark.parametrize('outcome,expected', [('steer_unconfirmed', 'not_certain'), ('not_written', 'not_delivered')])
def test_retired_delivery_needs_history_to_distinguish_lost_ack_from_rejection(db, outcome, expected):
    from storage.message_deliveries import record_definitive_attempt

    push(db, 'retiring', delivery='queued', status='failed', end=START.isoformat())
    with db.begin() as conn:
        assert record_definitive_attempt(conn, 'retiring', expected_version=1, expected_states=['queued'],
                                         next_state='retired', outcome=outcome)
    assert out(db, all=True)[0]['state'] == expected
    assert bool(box(db, all=True)['items']) == (expected == 'not_certain')


def test_history_names_for_main_read_removed_and_cli_origins(db, tmp_path):
    with db.begin() as conn:
        for handle in ('main', 'read', 'departed'):
            metadata = dict(handle=handle)
            if handle == 'departed':
                metadata['removed_at'] = START.isoformat()
            conn.exec_driver_sql('INSERT INTO agents(id,name,normalized_name,backend,enabled,source,metadata_json,created_at,updated_at) '
                                 "VALUES (?,?,?,'vibey',1,'user',?,'now','now')", (handle, handle, handle, json.dumps({'bot': metadata})))
            create_agent_session_row(conn, session_id='ses_'+handle, agent_id=handle, session_anchor=handle,
                                     scope_id=None, agent_backend='vibey', workdir=str(tmp_path))
    for sender in ('ses_main', 'ses_read', 'ses_departed', None):
        push(db, sender or 'script', sender=sender, status='succeeded')
    assert [i['address'] for i in box(db, q='prompt')['items']] == ['main', 'ses_read', 'ses_departed', None]


def test_history_outcomes_require_proof_before_declaring_non_delivery(db):
    # Vocabulary of the start/steer writers, plus admission and control-only events.
    from core.services.agent_steering import SteerOutcome

    negative = {
        'start': ('not_written', 'canceled', 'invalid_input'),
        'steer': ('pending_native_identity', 'target_changed_before_claim', 'not_active', 'refused', 'not_written'),
        'admission': ('runtime_generation_retired_before_claim', 'observed_turn_settled_before_claim', 'backend_initiated'),
        'interrupt_join': ('coalesced_to_queue', 'control_slot_claimed', 'refused_to_p3', 'service_shutdown_deferred',
                           'scheduled_input_expired', 'not_written'),
    }
    possible = {
        'start': ('opened', 'claimed', 'claimed_after_interrupt', 'accepted', 'unknown', 'start_unconfirmed',
                  'backend_refresh_failed', 'outage_trial_acceptance_unknown', 'restart_retry_exhausted', 'restart_replayed'),
        'steer': ('opened', 'accepted', 'unknown', 'steer_unconfirmed', 'future_ack'),
    }
    assert {s.value for s in SteerOutcome} <= set(negative['steer'] + possible['steer'])
    expected = {}
    for cases, state in ((negative, 'not_delivered'), (possible, 'not_certain')):
        for kind, outcomes in cases.items():
            for outcome in outcomes:
                key = kind+'-'+outcome
                push(db, key, delivery='queued', status='failed', end=START.isoformat(),
                     history=dict(kind=kind, outcome=outcome, attempt_id=key))
                expected['prompt '+key] = 'delivered' if outcome == 'accepted' else state
    assert {i['text']: i['state'] for i in out(db, all=True)} == expected


@pytest.mark.parametrize('kind', ['start', 'steer'])
@pytest.mark.parametrize('boundary', ['unknown', 'earlier', 'ended'])
def test_live_attempt_waits_only_while_it_is_the_sole_open_write(db, kind, boundary):
    # A held-open native write is neither a lost ack nor proof of delivery.
    # The history vocabulary test alone cannot see the live owner and receipt.
    from storage import message_deliveries as deliveries

    prior = dict(kind='start', attempt_id='old', outcome='restart_replayed') if boundary == 'earlier' else None
    push(db, 'live', status='running', delivery='queued', history=prior)
    with db.begin() as conn:
        if kind == 'start':
            deliveries.claim_start_batch(conn, turn_id='t', session_id=BOB, backend='vibey', dispatch_text='prompt live',
                                         deliveries=[deliveries.get_delivery(conn, 'live')])
        else:
            insert_delivery(conn, delivery_id='initial', session_id=BOB, priority='p3', state='queued',
                            snapshot={}, dispatch_text='other')
            deliveries.insert_turn(conn, turn_id='t', session_id=BOB, initial_delivery_id='initial', state='active', backend='vibey')
            steer = deliveries.open_steer_attempt(conn, 'live', expected_version=1, turn_id='t', attempt_id='a',
                                                  expected_native_turn_id='n')
    assert withdraw(db, 1)['code'] == ('not_certain' if boundary == 'earlier' else 'handing_over')
    with db.connect() as conn:
        assert not store.older_waiting(conn, ALICE, BOB, 2)
    if boundary != 'earlier':
        assert out(db)[0]['state'] == 'waiting'
        assert not box(db, all=True)['items']
    with db.begin() as conn:
        if boundary == 'ended':
            conn.exec_driver_sql("UPDATE agent_runs SET status='failed' WHERE id='live'")
        elif boundary == 'unknown' and kind == 'start':
            assert deliveries.mark_start_unknown(conn, 't', expected_version=1, receipt={})
        elif boundary == 'unknown':
            assert deliveries.mark_attempt_unknown(conn, 'live', expected_version=steer['version'], receipt={})
    assert out(db)[0]['state'] == 'not_certain'
    assert box(db, all=True)['items'][0]['state'] == 'read'


def test_attempt_closure_proves_only_its_own_negative(db):
    from storage.message_deliveries import insert_turn, mark_attempt_unknown, open_steer_attempt, record_definitive_attempt

    for key in ('settled', 'replay'):
        push(db, key, status='running', delivery='queued', history=(
            {'kind': 'start', 'attempt_id': 'old', 'outcome': 'restart_replayed'} if key == 'replay' else None))
    with db.begin() as conn:
        insert_turn(conn, turn_id='t', session_id=BOB, initial_delivery_id='settled', state='active', backend='vibey')
        for key in ('settled', 'replay'):
            steer = open_steer_attempt(conn, key, expected_version=1, turn_id='t', attempt_id=key, expected_native_turn_id='n')
            lost = mark_attempt_unknown(conn, key, expected_version=steer['version'], receipt={})
            assert record_definitive_attempt(conn, key, expected_version=lost['version'], expected_states=['reconciling_steer'],
                                             outcome='not_active', next_state='queued')
    assert [i['state'] for i in out(db, all=True)] == ['waiting', 'not_certain']
    assert [i['number'] for i in box(db, all=True)['items']] == [2]


def test_failed_outbox_age_uses_z_completion_or_send_time(db, clock):
    push(db, 'missing', status='failed')
    push(db, 'end', status='canceled', end='2026-12-25T01:00:00Z')
    clock(2)
    assert [i['number'] for i in out(db)] == [1, 2]
    clock(7)
    assert [i['number'] for i in out(db)] == [2]


@pytest.mark.parametrize('terminal', ['failed', 'canceled'])
def test_only_confirmed_push_answers_change_both_parent_views(db, terminal):
    from storage.message_deliveries import insert_turn, mark_attempt_receipt, materialize_steer_acceptance, open_steer_attempt

    keep(db)
    read(db)
    for status in ('queued', 'failed', 'canceled', 'running'):
        push(db, status, status=status, sender=BOB, receiver=ALICE, answers=1, delivery='queued',
             history={'kind': 'start', 'outcome': 'restart_retry_exhausted'} if status == 'failed' else None)
        assert box(db, all=True)['items'][0]['state'] == 'read'
        assert out(db, all=True)[0]['state'] == 'delivered'
    with db.begin() as conn:
        insert_turn(conn, turn_id='a', session_id=ALICE, initial_delivery_id='queued', state='active', backend='vibey')
        receipt = open_steer_attempt(conn, 'running', expected_version=1, turn_id='a', attempt_id='a1', expected_native_turn_id='n')
        assert mark_attempt_receipt(conn, 'running', expected_version=receipt['version'], outcome='accepted', receipt={})
    assert box(db, all=True)['items'][0]['state'] == out(db, all=True)[0]['state'] == 'answered'
    with db.begin() as conn:
        accepted, = materialize_steer_acceptance(conn, leader_delivery_id='running', expected_attempt_id='a1',
                                                 turn_id='a', evidence={})
        assert accepted['state'] == 'accepted'
        conn.exec_driver_sql("UPDATE agent_runs SET status=? WHERE id='running'", (terminal,))
    assert box(db, all=True)['items'][0]['state'] == out(db, all=True)[0]['state'] == 'answered'
    keep(db)
    read(db)
    push(db, 'ok', status='succeeded', sender=BOB, receiver=ALICE, answers=6)
    assert box(db, all=True)['items'][-1]['state'] == out(db, all=True)[-1]['state'] == 'answered'


@pytest.mark.parametrize('binding', [None, 'reserved', 'queued', 'pending_steer'])
def test_withdrawing_a_push_fences_claims_and_erases_content_even_after_restart(db, binding):
    from storage.background_turn_runs import attach_agent_run_delivery_in_connection
    from storage.message_deliveries import claimable_fifo_head, get_delivery, insert_turn, open_pending_steer_batch

    n = push(db, 'erase', delivery='queued' if binding == 'pending_steer' else binding, status='running')
    if binding == 'pending_steer':
        with db.begin() as conn:
            insert_delivery(conn, delivery_id='initial', session_id=BOB, priority='p3', state='queued',
                            snapshot={}, dispatch_text='other')
            insert_turn(conn, turn_id='t', session_id=BOB, initial_delivery_id='initial', state='active', backend='vibey')
            open_pending_steer_batch(conn, deliveries=[get_delivery(conn, 'erase')], turn_id='t', attempt_id='a')
    assert withdraw(db, n, FORK)['code'] == 'not_yours'
    assert withdraw(db, n) == dict(ok=True, already=False, address='bob', number=n)
    db.dispose()
    assert withdraw(db, n)['already']
    assert not out(db, q='erase') and not out(db)
    assert out(db, all=True) == [dict(number=n, state='withdrawn', address='bob', at=START.isoformat())]
    assert not box(db, all=True)['items'] and read(db, ALICE+'/1')['code'] == 'not_to_you'
    assert keep(db, sender=BOB, receiver=ALICE, answers=n)['code'] == 'wrong_answer'
    with db.begin() as conn:
        assert conn.exec_driver_sql('SELECT status,cancel_requested,prompt,message FROM agent_runs').one() == (
            'canceled', 1, None, None)
        if binding:
            assert conn.exec_driver_sql("SELECT state,dispatch_text,snapshot_json FROM message_deliveries WHERE id='erase'").one() == (
                'retired', None, None)
        if binding == 'pending_steer':
            assert conn.exec_driver_sql("SELECT state FROM session_turns WHERE id='t'").scalar_one() == 'active'
        else:
            assert claimable_fifo_head(conn, BOB) is None
        assert not attach_agent_run_delivery_in_connection(conn, 'erase', session_id=BOB, delivery_id='late')


@pytest.mark.parametrize('archive', [False, True])
def test_preclaim_cancel_pending_is_not_an_in_flight_native_write(db, archive):
    n = push(db, 'unbound', status='running', receiver=FORK)
    with db.begin() as conn:
        if archive:
            from storage.workbench_sessions_service import archive_session
            archive_session(conn, FORK)
        else:
            conn.exec_driver_sql("UPDATE agent_runs SET cancel_requested=1 WHERE id='unbound'")
        assert conn.exec_driver_sql('SELECT status,cancel_requested FROM agent_runs').one() == ('running', 1)
    assert out(db)[0]['state'] == withdraw(db, n)['code'] == 'not_delivered'


def test_older_waiting_is_the_retractable_subset_for_one_pair_only(db):
    keep(db)
    push(db, 'free')
    push(db, 'q', delivery='queued')
    push(db, 'carried', delivery='queued', history=dict(kind='turn_carry'))
    push(db, 'lost', delivery='queued', history=dict(kind='start', outcome='restart_replayed'))
    push(db, 'other', sender=FORK)
    keep(db, receiver=FORK)
    last = keep(db)['number']
    with db.connect() as conn:
        assert store.older_waiting(conn, ALICE, BOB, last)['waiting'] == [dict(number=n, at=START.isoformat()) for n in (1, 2, 3)]
    assert withdraw(db, 4)['code'] == 'already_read'
    assert withdraw(db, 5)['code'] == 'not_certain'
    assert not withdraw(db, 3)['already']
    with db.connect() as conn:
        assert [r['number'] for r in store.older_waiting(conn, ALICE, BOB, last)['waiting']] == [1, 2]


def test_failed_retirement_rolls_back_run_cancel_and_snapshot(db):
    push(db, 'q', delivery='queued')
    with db.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER veto BEFORE UPDATE OF state ON message_deliveries
            WHEN NEW.state='retired' BEGIN SELECT RAISE(IGNORE); END""")
    with pytest.raises(RuntimeError, match='mailbox_changed'):
        withdraw(db)
    assert out(db)[0]['text'] == 'prompt q'
    with db.connect() as conn:
        assert conn.exec_driver_sql('SELECT status,cancel_requested FROM agent_runs').one() == ('queued', 0)
        assert conn.exec_driver_sql('SELECT state FROM message_deliveries').scalar_one() == 'queued'


def test_shared_read_budget_never_commits_an_unreturned_body(db):
    keep(db, '猫')
    keep(db, 'two')
    with db.begin() as conn:
        args = dict(address=None, now=START)
        before, left = store.list_box(conn, BOB, incoming=True, q=None, all_rows=True, budget=4, **args)
        assert left == 4 and [item['number'] for item in before['items']] == [1, 2]
        result, left = store.read_box(conn, BOB, number=None, budget=left, **args)
        assert left == 1 and result['items'][0]['text'] == '猫'
        for budget in (left, 0):
            result, left = store.read_box(conn, BOB, number=None, budget=budget, **args)
            assert left == budget and result == dict(ok=True, items=[], remaining=1)
    assert read(db)['items'][0]['number'] == 2


@pytest.mark.parametrize('senders', [1, 5, 30])
def test_unread_count_limits_names_not_messages(db, tmp_path, senders):
    # Limiting envelopes before grouping would drop repeated senders and undercount the rest.
    from storage.message_deliveries import insert_turn

    peers = [f'sespeer{k}' for k in range(senders)]
    with db.begin() as conn:
        for peer in peers:
            create_agent_session_row(conn, session_id=peer, session_anchor=peer, scope_id=None,
                                     agent_backend='vibey', workdir=str(tmp_path))
            for _ in range(2):
                assert store.keep_message(conn, peer, BOB, 'keep')['ok']
        assert store.keep_message(conn, peers[0], BOB, 'most recent')['ok']
        insert_delivery(conn, delivery_id='first', session_id=BOB, priority='p3', state='queued',
                        snapshot={}, dispatch_text='go')
        insert_turn(conn, turn_id='turn', session_id=BOB, initial_delivery_id='first', state='starting',
                    backend='vibey', start_attempt_id='start')
    named, others = store.unread_senders(db, BOB, 'turn', 'start')
    assert named == ((peers[0], 3),) + tuple((p, 2) for p in reversed(peers[1:][-4:]))
    assert others == max(0, senders-5)*2
    assert sum(n for _, n in named) + others == senders*2+1


def test_only_new_turns_recheck_unread_without_reading_the_body(db, clock):
    # The steer path shares metadata preparation. A hook there would repeat the
    # count on each steer; a cursor would make the second Turn lose the reminder.
    import asyncio

    from core.agent_input import AgentInputMetadata
    from core.handlers.message_handler import MessageHandler
    from storage.message_deliveries import insert_turn, terminalize_turn

    keep(db, 'not in metadata')
    keep(db, 'also private')
    keep(db, sender=FORK)
    keep(db, receiver=FORK)
    with db.begin() as conn:
        for n in ('one', 'two'):
            insert_delivery(conn, delivery_id=n, session_id=BOB, priority='p3', state='queued',
                            snapshot={}, dispatch_text='go')
            insert_turn(conn, turn_id=n, session_id=BOB, initial_delivery_id=n, state='starting',
                        backend='vibey', start_attempt_id=n)
            if n == 'one':
                assert terminalize_turn(conn, n, outcome='not_written', settled_by=None, evidence_kind='fixture')['changed']
    plans = []

    @event.listens_for(db, 'before_cursor_execute')
    def capture(conn, _cursor, sql, params, *_):
        if 'agent_messages' in sql and not sql.startswith('EXPLAIN'):
            with conn.exec_driver_sql('EXPLAIN QUERY PLAN '+sql, params) as result:
                plans.append((sql, '\n'.join(r[3] for r in result)))

    owner = SimpleNamespace(controller=SimpleNamespace(session_turns=SimpleNamespace(_sqlite_engine=lambda: db)))
    metadata = AgentInputMetadata(harness_source='test')

    def project(turn, **kwargs):
        spec = dict(agent_session_id=BOB, turn_token=turn, delivery_start_attempt_id=turn) | kwargs
        request = SimpleNamespace(input_metadata=metadata)
        asyncio.run(MessageHandler._attach_unread_count(owner, SimpleNamespace(platform_specific=spec), request))
        return request.input_metadata

    assert project('one', vibey_resume=True) is metadata
    assert project('one', delivery_start_attempt_id=None) is metadata
    assert not plans
    for turn in ('one', 'two'):
        result = project(turn)
        assert dict(result.unread_senders) == {ALICE: 2, FORK: 1}
        assert result.harness_source == 'test' and 'private' not in repr(result)
    assert len(plans) == 2
    for count_sql, plan in plans:
        assert 'ix_agent_messages_in (receiver_session_id=? AND held_state=?)' in plan, plan
        assert 'LIMIT 5' in count_sql and 'GROUP BY sender_session_id' in count_sql
        assert 'SCAN agent_' not in plan and 'SCAN m ' not in plan and 'TEMP B-TREE FOR ORDER BY' not in plan, plan
    assert project('two', agent_session_id=FORK) is metadata
    assert box(db)['unread'] == 3
    read(db, ALICE)
    assert (project('two')).unread_senders == ((FORK, 1),)
    clock(30)
    assert project('two') is metadata


def test_card_belongs_to_the_session_not_its_activity_line(db, clock, monkeypatch):
    # The roster can clear its own line, and two admissions can race. Neither
    # should lose the card or repeat its advice for the same directed pair.
    from storage import message_when

    monkeypatch.setattr(message_when, 'utc_now', lambda: store.utc_now())
    with db.begin() as conn:
        for bad in ('one\ntwo', 'x'*201, 'a\x00'):
            with pytest.raises(ValueError, match='invalid_when'):
                message_when.set_when(conn, BOB, bad)
        message_when.set_when(conn, BOB, 'x'*200 + ' ')
    barrier = Barrier(2)

    def send(_):
        barrier.wait(timeout=5)
        return keep(db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = sorted(pool.map(send, range(2)), key=lambda r: r['number'])
    assert first['when'] == 'x'*200 and 'when' not in second
    assert 'when' not in keep(db, receiver=FORK)
    assert keep(db, sender=FORK)['when'] == 'x'*200
    clock(1)
    with db.begin() as conn:
        message_when.set_when(conn, BOB, 'x'*200)
    assert 'when' not in keep(db)
    clock(2)
    with db.begin() as conn:
        message_when.set_when(conn, BOB, 'changed')
    assert keep(db)['when'] == 'changed'
    with db.begin() as conn:
        message_when.set_when(conn, BOB, '   ')
        assert not conn.exec_driver_sql('SELECT 1 FROM session_message_when').first()
        message_when.set_when(conn, BOB, 'one')
        store.archive_mailbox(conn, BOB, START)
        assert not conn.exec_driver_sql('SELECT 1 FROM session_message_when').first()


def test_unreadable_card_does_not_undo_a_held_message(db):
    # A healthy card lookup never exercises the savepoint after a SQLite error.
    with db.begin() as conn:
        conn.exec_driver_sql('ALTER TABLE session_message_when RENAME TO unavailable_cards')
    kept = keep(db, 'still here')
    assert kept['kept'] and 'when' not in kept
    item, = read(db)['items']
    assert item['number'] == kept['number'] and item['text'] == 'still here'


def test_plans_bound_open_history_and_sweep_to_work_in_hand(db):
    statements, plans = [], []

    @event.listens_for(db, 'before_cursor_execute')
    def capture(conn, _cursor, sql, params, *_):
        if 'agent_messages' in sql and not sql.startswith('EXPLAIN'):
            statements.append((sql, params))
            # The visibility predicate only lives for the duration of the statement.
            with conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params) as result:
                plans.append('\n'.join(r[3] for r in result))

    keep(db)
    box(db)
    box(db, all=True)
    out(db)
    out(db, all=True)
    read(db)
    with db.begin() as conn:
        store.older_waiting(conn, ALICE, BOB, 2)
        store.archive_mailbox(conn, BOB, START)
        before = len(statements)
        assert store.expire_messages(conn, START) == 0
        assert len(statements) == before + 1 and statements[-1][0].strip().startswith('SELECT')
        assert sum('ORDER BY number DESC LIMIT' in sql for sql, _ in statements) == 5
        # An index is a write on every letter it covers: name them all, so that one more is a decision. The last three
        # are partial on columns that only a partner's room messages fill (#6385); a letter writes nothing there.
        names = {i.name for i in conn.exec_driver_sql('PRAGMA index_list(agent_messages)').all()}
        assert {n.removeprefix('ix_agent_messages_') for n in names if not n.startswith('sqlite_autoindex')} == {
            'in', 'out', 'pair', 'answer', 'expire', 'room', 'turn', 'operation'}
        assert len(names) == 9
        assert not any(i.name == 'ix_agent_runs_sender_end' for i in conn.exec_driver_sql('PRAGMA index_list(agent_runs)'))
    plan = '\n'.join(plans)
    assert 'ix_who_runs_outgoing (source_kind=? AND source_actor=? AND status=? AND run_type=? AND session_id=?)' in plan, plan
    for index in ('in (receiver_session_id=? AND held_state=? AND created_at>',
                  'out (sender_session_id=? AND created_at>', 'answer', 'expire'):
        assert 'ix_agent_messages_'+index in plan, plan
    assert 'ix_agent_messages_pair (sender_session_id=? AND receiver_session_id=? AND created_at>' in plan, plan
    assert plan.count('ix_agent_messages_out (sender_session_id=? AND created_at>') == 2, plan
    assert plan.count('ix_agent_messages_in (receiver_session_id=? AND held_state=?)') >= 3, plan
    # Sender grouping may aggregate the caller's unread set. No ordering or per-send sort.
    for (sql, _), detail in zip(statements, plans):
        if 'GROUP BY peer' not in sql:
            assert 'TEMP B-TREE' not in detail, detail
    for scan in ('SCAN m ', 'SCAN agent_', 'SCAN r ', 'SCAN d ', 'TEMP B-TREE FOR ORDER BY',
                 'ix_agent_messages_out (sender_session_id=?)'):
        assert scan not in plan, plan
