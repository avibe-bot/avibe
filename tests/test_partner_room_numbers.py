"""A room reference belongs to the displayed Message, not to each delivery copy."""
from contextlib import closing
import sqlite3

from alembic import command
import pytest
from sqlalchemy import event

from storage import messages_service as messages, migrations, room_numbers
from storage.db import create_sqlite_engine
from tests.test_agent_messages import _send
from tests.test_partner_topic_talk import accept, create, end, main_delivery, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401


def test_room_inputs_and_results_share_one_counter_without_numbering_the_mirror(talk):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    question = send(owner, sid, 'numbered question')
    assert send(owner, sid, 'numbered question')['number'] == question['number']
    letter = _send(engine, 'letter')
    tid = start(engine, wakes[:1])
    with engine.begin() as conn:
        accept(conn, tid)
    assert end(engine, tid, text='numbered answer')
    direct = main_delivery(engine)
    tid = start(engine, [direct], tid='direct')
    with engine.begin() as conn:
        accept(conn, tid)
        main = messages.get_message(conn, direct['id'])
        first, answer = messages.list_session_messages(conn, session_id=sid, tail=True)['messages']
        assert first['number'] == question['number'] < letter < answer['number'] < main['number']
        assert room_numbers.number_for(conn, sid, first['id']) == first['number']
        assert room_numbers.number_for(conn, 'ses_main', first['id']) is None
        assert room_numbers.number_for(conn, 'ses_main', wakes[0]['id']) is None
        assert [row['number'] for row in messages.find_in_session(conn, session_id=sid,
                query='numbered')['matches']] == [first['number'], answer['number']]
        assert conn.exec_driver_sql('''SELECT room_message_id FROM agent_messages
            WHERE receiver_session_id=? AND run_id IS NULL AND held_state='room'
            AND reply_wanted=0 AND body_until IS NULL ORDER BY number''', (sid,)).scalars().all() == [first['id'], answer['id']]


def test_one_insert_per_visible_row_and_one_indexed_batch_for_the_page(talk):
    engine, owner, _ = talk
    sid = create(owner)
    statements = []

    def capture(conn, cursor, sql, params, *args):
        if 'agent_messages' in sql:
            statements.append((sql, params))

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        with engine.begin() as conn:
            for kind in ('assistant', 'result', 'result'):
                messages.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
                                text='same body', message_type=kind)
            page = messages.list_session_messages(conn, session_id=sid, types=['result'])
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    assert len({row['number'] for row in page['messages']}) == 2
    first, second, batch = statements
    assert first[0].startswith('INSERT') and second[0] == first[0] and batch[0].startswith('SELECT')
    with engine.connect() as conn:
        for sql, params in (first, batch):
            plan = conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params).all()
            assert any('ix_agent_messages_room' in row[-1] and 'room_message_id=?' in row[-1] for row in plan), plan


@pytest.mark.parametrize('failure', ['ABORT', 'ROLLBACK'])
def test_number_failure_keeps_the_message_unless_sqlite_aborted_the_writer(talk, failure):
    from sqlalchemy.exc import IntegrityError

    engine, owner, _ = talk
    sid = create(owner)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"""CREATE TRIGGER refuse_room BEFORE INSERT ON agent_messages
            WHEN NEW.room_message_id IS NOT NULL BEGIN SELECT RAISE({failure}, 'room refused'); END""")
    if failure == 'ABORT':
        with engine.begin() as conn:
            row = messages.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
                                  text='still delivered', message_type='result')
            assert 'number' not in row
        with engine.connect() as conn:
            saved = messages.get_message(conn, row['id'])
            assert saved['text'] == 'still delivered' and 'number' not in saved
        return
    with pytest.raises(IntegrityError, match='room refused'), engine.begin() as conn:
        messages.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
                        text='uncommitted', message_type='result')
    with engine.connect() as conn:
        assert not messages.list_session_messages(conn, session_id=sid)['messages']


@pytest.mark.parametrize('size', [1, 2])
def test_agent_letters_use_only_their_send_numbers(talk, size):
    from storage import message_deliveries as store

    engine, _, _ = talk
    numbers = [_send(engine, f'letter{i}', 'ses_alice', 'ses_main') for i in range(size)]
    with engine.begin() as conn:
        rows = [store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id='ses_main',
                    priority='p1', state='queued', snapshot=store.message_snapshot(
                        scope_id=None, session_id='ses_main', platform='avibe', author='system', source='harness',
                        message_type='harness', text=f'letter{i}'), dispatch_text=f'letter{i}') for i in range(size)]
    tid = start(engine, rows)
    with engine.begin() as conn:
        accept(conn, tid)
        assert conn.exec_driver_sql('SELECT number FROM agent_messages ORDER BY number').scalars().all() == numbers
        shown = messages.list_session_messages(conn, session_id='ses_main')['messages']
        assert shown and all(r['type'] == 'harness' and 'number' not in r for r in shown)
    for number in numbers:
        assert _send(engine, f'answer{number}', 'ses_main', 'ses_alice', answers=number) > numbers[-1]


def test_failed_number_read_never_costs_a_committed_answer_or_its_page(talk):
    engine, owner, _ = talk
    sid = create(owner, 'main')
    reads = []

    def refuse(conn, cursor, sql, params, *args):
        if 'JOIN agent_messages n' in sql:
            reads.append(conn.connection.driver_connection.in_transaction)
            raise RuntimeError('number read unavailable')

    with engine.begin() as conn:
        event.listen(conn, 'before_cursor_execute', refuse)
        answer = messages.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
                                 text='answer', message_type='result')
        assert 'number' not in messages.get_message(conn, answer['id'])
    with engine.connect() as conn:
        event.listen(conn, 'before_cursor_execute', refuse)
        row, = messages.list_session_messages(conn, session_id=sid)['messages']
        assert row['text'] == 'answer' and 'number' not in row
        assert not conn.connection.driver_connection.in_transaction
    assert reads[0] and len(reads) >= 2
    with engine.connect() as conn:
        row, = messages.list_session_messages(conn, session_id=sid)['messages']
        assert row['number'] == answer['number']


def test_preexisting_nonstandard_duplicate_room_rows_fail_without_rewriting(tmp_path):
    from sqlalchemy.exc import IntegrityError

    path = tmp_path / 'collision.sqlite'
    migrations.run_migrations(path, revision='20261225_0144')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('ALTER TABLE agent_messages ADD COLUMN room_message_id VARCHAR')
        db.executemany('INSERT INTO agent_messages(receiver_session_id,wished,reply_wanted,created_at,room_message_id) '
                       "VALUES('ses_main','room',0,'now',?)", [('msg_a',), ('msg_a',)])
    with pytest.raises(IntegrityError, match='UNIQUE'):
        command.upgrade(migrations.alembic_config(path), '20261225_0145')
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT number,room_message_id FROM agent_messages ORDER BY number').fetchall() == [
            (1, 'msg_a'), (2, 'msg_a')]
        assert db.execute('SELECT version_num FROM alembic_version').fetchone() == ('20261225_0144',)


def test_previous_writer_omits_room_columns_and_keeps_high_water(tmp_path):
    path = tmp_path / 'compat.sqlite'
    previous, current = '20261225_0144', '20261225_0145'
    migrations.run_migrations(path, revision=previous)

    def old_writer():
        with closing(sqlite3.connect(path)) as db, db:
            return db.execute("INSERT INTO agent_messages(receiver_session_id,wished,reply_wanted,created_at) "
                              "VALUES('sesabc','now',1,'before')").lastrowid

    first = old_writer()
    assert old_writer() > first
    migrations.run_migrations(path, revision=current)
    with closing(sqlite3.connect(path)) as db, db:
        number = db.execute("INSERT INTO agent_messages(receiver_session_id,wished,reply_wanted,created_at,room_message_id) "
                            "VALUES('ses_main','room',0,'now','msg_a')").lastrowid
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            db.execute("INSERT INTO agent_messages(receiver_session_id,wished,reply_wanted,created_at,room_message_id) "
                       "VALUES('ses_main','room',0,'now','msg_a')")
    command.downgrade(migrations.alembic_config(path), previous)
    assert old_writer() > number > first
    migrations.run_migrations(path, revision=current)
    db = create_sqlite_engine(path)
    try:
        with db.connect() as conn:
            assert room_numbers.number_for(conn, 'ses_main', 'msg_a') == number
            assert room_numbers.number_for(conn, 'ses_main', 'msg_old') is None
    finally:
        db.dispose()
