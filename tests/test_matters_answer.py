"""A Session waits for the user's answer to a message of its own: his quote, his press, or his strike on the list brings its own
words back, with that very input and once. The real routes, the one teller, and what is really read."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from storage import matters, message_deliveries as store, turn_speech
from storage.background_turn_runs import run_update_event_transaction
from tests.test_a_button_quotes import _press
from tests.test_partner_topic_talk import accept, create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say
from tests.test_reactions import clock, teller  # noqa: F401
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.test_todos_partner import _one, change, turn  # noqa: F401
from tests.test_topic_commands import vibe  # noqa: F401
from tests.two_rooms import hear, open_topic, step

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def slip(talk):  # noqa: F811
    with talk[0].begin() as conn:
        turn_speech.set_slip(conn, True)


def waits(engine, ref, message='I let the designer merge it'):
    with engine.begin() as conn:
        matters.wait(conn, PERSON, 'cards', {'after': ref, 'message': message}, datetime.now(timezone.utc))


async def takes(engine, wake, tid):
    """A Turn begins with this input. Returns its own words in what it reads, and all it reads: the same before the program has
    taken it as when it is read again after a restart."""
    with engine.connect() as conn:
        row = store.get_delivery(conn, wake['id'])
    start(engine, [row], tid)
    first = await asyncio.to_thread(_read, engine, [row], tid)
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, tid)
    again = await asyncio.to_thread(_read, engine, [row], tid)
    assert [line for line in again if not line.startswith('[Topic')] == [line for line in first if not line.startswith('[Topic')]  # Its number it has now.
    await hear(engine, tid, row)
    assert end(engine, tid)
    return [first[n + 1] for n, line in enumerate(first) if line.startswith('[Next, written by you ') and line.endswith(', not by the user]')], first


async def test_his_quote_brings_them_and_other_words_do_not(talk, here, turn):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    _say(owner, here, 'Something else', 'else')
    assert (await takes(engine, wakes[-1], 'turn_else'))[0] == []
    _say(owner, here, 'Yes, do it', 'yes', quote={'message_id': row['id']})
    assert (await takes(engine, wakes[-1], 'turn_yes'))[0] == ['I let the designer merge it']
    with engine.connect() as conn:
        assert not matters.waits(conn, PERSON)
    _say(owner, here, 'And this', 'more', quote={'message_id': row['id']})
    assert (await takes(engine, wakes[-1], 'turn_more'))[0] == []


@pytest.mark.parametrize('answers', ['with a quote', 'in plain words', 'elsewhere', 'a member does'])
async def test_that_it_waits_for_him_stands_on_its_page_until_he_has_written(talk, here, turn, answers, management_http):  # noqa: F811
    """In plain words the wait itself stands on, and the page would go on saying that it waits for him."""
    engine, owner, _wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref, 'merge it, see #<ses2cy36p3y3m>')

    def page_of():
        with engine.connect() as conn:
            return matters.waits_on_the_page(conn, PERSON)

    [seen] = page_of()
    assert seen.pop('since') and seen == {'name': 'cards', 'message': 'merge it, see', 'answer': {'session_id': here, 'message_id': row['id']}}
    who, where = management_http('member') if answers == 'a member does' else owner, open_topic(PERSON) if answers == 'elsewhere' else here  # Another topic of the same partner.
    _say(who, where, 'Yes, do it', 'yes', **({'quote': {'message_id': row['id']}} if answers == 'with a quote' else {}))
    await takes(engine, _wakes[-1], 'turn_yes')
    assert len(page_of()) == (answers in ('elsewhere', 'a member does'))


@pytest.mark.parametrize('case', ['forgotten', 'forgotten, and a member wrote first', 'too early', 'he wrote nothing', 'he wrote elsewhere', 'a member wrote', 'an emoji', 'still at it', 'still at what he said last',
                                  'he stopped it', 'it failed', 'waits anew', 'dropped', 'with a quote', 'the partner is away'])
async def test_a_wait_he_has_answered_in_plain_words_is_asked_about_once(talk, here, turn, case, monkeypatch, management_http):  # noqa: F811
    from core.agent_input import harness_source
    from core.handlers.matter_news import MatterNews
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore

    engine, owner, wakes = talk
    lane = MatterNews(ScheduledTaskService(controller=SimpleNamespace(platform_settings_managers={}), store=ScheduledTaskStore(), request_store=TaskExecutionStore()))
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    with engine.begin() as conn:
        matters.wait(conn, PERSON, 'voice', {'after': ref, 'message': 'read it out'}, datetime.now(timezone.utc))

    def later(**time):
        """So long ago is now all that is there."""
        with engine.begin() as conn:
            for table, column in (('messages', 'created_at'), ('messages', 'delivered_at'), ('session_waits', 'written_at')):
                for rowid, at in conn.exec_driver_sql(f'SELECT rowid, {column} FROM {table} WHERE {column} IS NOT NULL').all():
                    conn.exec_driver_sql(f'UPDATE {table} SET {column} = ? WHERE rowid = ?',
                                         ((datetime.fromisoformat(at.replace('Z', '+00:00')) - timedelta(**time)).isoformat(timespec='milliseconds'), rowid))

    async def asked():
        items, _ = await asyncio.to_thread(lane.scan, limit=8, occupied=frozenset(), cursor=None)
        while items:
            for item in items:
                await lane.process(item)
            items, _ = await asyncio.to_thread(lane.scan, limit=8, occupied=frozenset(), cursor=None)
        with engine.connect() as conn:
            return [(run['prompt'], harness_source({'task_trigger_kind': 'agent_run', 'source_kind': run['source_kind'], 'source_actor': run['source_actor'], **json.loads(run['metadata_json'])}))
                    for run in conn.exec_driver_sql("SELECT * FROM agent_runs WHERE source_actor = 'matter' ORDER BY created_at").mappings()]

    if 'member' in case:
        _say(management_http('member'), here, 'Yes, do it', 'theirs')
        await takes(engine, wakes[-1], 'turn_theirs')
    if case not in ('he wrote nothing', 'a member wrote'):
        _say(owner, open_topic(PERSON) if case == 'he wrote elsewhere' else here, 'Yes, do it', 'yes', **({'quote': {'message_id': row['id']}} if case == 'with a quote' else {}))
        await takes(engine, wakes[-1], 'turn_yes')
    if case == 'still at what he said last':
        _say(owner, here, 'And this', 'and')
        await takes(engine, wakes[-1], 'turn_and')
    ends = {'still at it': ('turn_yes', 'active', None), 'still at what he said last': ('turn_and', 'active', None), 'he stopped it': ('turn_yes', 'terminal', 'canceled'), 'it failed': ('turn_yes', 'terminal', 'failed')}
    with engine.begin() as conn:
        if case in ends:
            tid, state, outcome = ends[case]
            conn.exec_driver_sql("UPDATE session_turns SET state = ?, terminal_at = CASE WHEN ? = 'active' THEN NULL ELSE terminal_at END, terminal_outcome = ? WHERE id = ?", (state, state, outcome, tid))
        elif case == 'an emoji':
            conn.exec_driver_sql("UPDATE messages SET metadata_json = json_set(metadata_json, '$.reaction', json('true')) WHERE type = 'user' AND content_text = 'Yes, do it'")
        elif case == 'the partner is away':
            conn.exec_driver_sql("UPDATE agent_sessions SET status = 'archived' WHERE id = ?", (PERSON,))
    if case in ('waits anew', 'dropped'):
        with engine.begin() as conn:
            for name in ('cards', 'voice'):
                matters.wait(conn, PERSON, name, None if case == 'dropped' else {'after': ref, 'message': 'he only said later'}, datetime.now(timezone.utc))
    later(minutes=59 if case == 'too early' else 61)
    if not case.startswith('forgotten'):
        assert await asked() == []
        return
    with engine.begin() as conn:
        for _ in range(2):  # Looked at again before the question has gone out.
            matters.ask_whether_it_came(conn, PERSON, datetime.now(timezone.utc))
        assert conn.exec_driver_sql('SELECT count(*) FROM matter_news').scalar() == 1
    once = [('Has one of them come? Then go on, and end each that has in your closing slip, for example: {"next": {"cards": null}}. Leave the others.',
             f'the user has written there since, and you still wait for the answer: "cards" after {ref}, "voice" after {ref}')]
    assert await asked() == once
    with engine.connect() as conn:
        assert len(matters.waits(conn, PERSON)) == 2  # They stand: only the Session knows whether that was the answer.
    _say(owner, here, 'And this', 'more')
    await takes(engine, wakes[-1], 'turn_more')
    monkeypatch.setattr(matters, 'HIS_REST', timedelta(seconds=-5))  # No rest at all; the look counts whole seconds.
    assert await asked() == once
    with engine.begin() as conn:
        matters.wait(conn, PERSON, 'voice', {'after': ref, 'message': 'read it out slowly'}, datetime.now(timezone.utc))
    assert await asked() == once  # Written anew, and he has not written since.
    _say(owner, here, 'And that', 'that')
    await takes(engine, wakes[-1], 'turn_that')
    assert [line.count('after') for _, line in await asked()] == [2, 1]
    assert (await asked())[-1][0] == 'Has it come? Then go on, and end that wait in your closing slip: {"next": {"voice": null}}. If not, leave it.'
    with engine.begin() as conn:  # And it leaves nothing behind.
        def left():
            return conn.exec_driver_sql("SELECT record_key FROM runtime_records WHERE record_type = 'wait_asked' ORDER BY 1").scalars().all()
        assert left() == [f'{PERSON}:cards', f'{PERSON}:voice']
        matters.wait(conn, PERSON, 'cards', None, datetime.now(timezone.utc))
        assert left() == [f'{PERSON}:voice']
        matters.session_ended(conn, PERSON, how='reset')
        assert left() == []


@pytest.mark.parametrize('portion', [1, 3, 50])
async def test_his_words_are_read_in_portions_and_none_is_left_out(talk, here, turn, monkeypatch, portion):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    for n in range(4):
        _say(owner, here, f'Word {n}', f'word{n}')
        await takes(engine, wakes[-1], f'turn_word{n}')
    monkeypatch.setattr(matters, 'PORTION', portion)
    monkeypatch.setattr(matters, 'ROWS_OF_A_ROOM', matters.ROWS_OF_A_ROOM.replace('LIMIT 100', f'LIMIT {portion}'))
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET created_at = (SELECT max(created_at) FROM messages) WHERE type = 'user' AND content_text LIKE 'Word %'")  # All in one moment.
        [wait] = matters.waits(conn, PERSON)
        ids = [each['id'] for each in matters._his_words(conn, wait)]
        assert len(ids) == len(set(ids)) == 4 and ids == sorted(ids)


async def test_a_look_has_a_bound_however_much_was_written(talk, here, turn, monkeypatch):  # noqa: F811
    """Of a wait nobody will ever be asked about, as behind a Stop, the look comes again and again. What is counted is the work of
    SQLite, not the statements: one that finds nothing can read everything (Codex, 2026-12-30)."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    monkeypatch.setattr(matters, 'HIS_REST', timedelta(0))
    monkeypatch.setattr(matters, 'PORTIONS', 3)

    def work(ask):
        with engine.begin() as conn:
            steps, raw = [0], conn.connection.driver_connection
            raw.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1), 1)
            try:
                return ask(conn), steps[0]
            finally:
                raw.set_progress_handler(None, 0)

    def fill(name, at, count, snapshot):
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO messages (id, session_id, platform, author, type, source, content_text, content_json, metadata_json, created_at, updated_at) "
                                 "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?) SELECT ? || printf('%05d', i), ?, 'avibe', 'user', 'user', 'user', 'x', '{}', ?, ?, ? FROM n",
                                 (count, name, here, json.dumps(snapshot), at, at))

    look = lambda conn: len(matters.he_wrote_since(conn, datetime.now(timezone.utc) + timedelta(seconds=2)))  # noqa: E731
    with engine.begin() as conn:  # The message is old, and the wait for it was written anew.
        conn.exec_driver_sql("UPDATE messages SET created_at = '2025-01-01T00:00:00.000000Z'")
        conn.exec_driver_sql("UPDATE messages SET created_at = '2026-01-01T00:00:00.000000Z' WHERE id = ?", (row['id'],))
    waits(engine, ref)
    before = work(look)[1]
    with engine.begin() as conn:  # All it was ever told of its matters.
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, source_kind, source_actor, session_id, created_at, updated_at, metadata_json) "
                             "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 4000) SELECT 'told_' || i, 'agent_run', 'succeeded', 'callback', 'matter', ?, '2026-02-01', '2026-02-01', '{\"matter\": {\"waits\": [{\"name\": \"cards\"}]}}' FROM n", (PERSON,))
    fill('his_old_', '2026-02-01T00:00:00.000000Z', 4000, {})
    found, steps = work(look)
    assert found == 0 and steps <= before  # Not one step more: the seek begins at the wait.
    page = lambda conn: matters.user_is_awaited(conn, matters.waits(conn, PERSON))  # noqa: E731
    assert work(page)[0] is False and work(page)[1] < 9000  # The first word says it, and one portion is read.
    # Words of somebody else, however many: three portions, and then he counts as one who has not written.
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM messages WHERE id LIKE 'his_old_%'")
    fill('theirs_', '9999-01-01T00:00:00.000000Z', 300, {'resource_user_context': {'sub': 'somebody'}})
    some = work(look)[1], work(page)[1]
    fill('theirs_more_', '9999-01-02T00:00:00.000000Z', 4000, {'resource_user_context': {'sub': 'somebody'}})
    assert work(look)[0] == 0 and work(page)[0] is True and (work(look)[1], work(page)[1]) <= (some[0] + 200, some[1] + 200)


@pytest.mark.parametrize('between, asks', [(10, True), (400, False)])
async def test_who_has_not_been_heard_to_the_end_is_not_asked_about(talk, here, turn, monkeypatch, between, asks):  # noqa: F811
    """Behind so many words of others stands perhaps one of his that he stopped."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    monkeypatch.setattr(matters, 'HIS_REST', timedelta(0))
    monkeypatch.setattr(matters, 'PORTIONS', 3)
    _say(owner, here, 'Which one was it?', 'first')
    await takes(engine, wakes[-1], 'turn_first')
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO messages (id, session_id, platform, author, type, source, content_text, content_json, metadata_json, created_at, updated_at) "
                             "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?) SELECT 'theirs_' || printf('%05d', i), ?, 'avibe', 'user', 'user', 'user', 'x', '{}', ?, ?, ? FROM n",
                             (between, here, json.dumps({'resource_user_context': {'sub': 'somebody'}}), *['9999-01-01T00:00:00.000000Z'] * 2))
        assert len(matters.he_wrote_since(conn, datetime.now(timezone.utc) + timedelta(seconds=2))) == asks


async def test_two_who_wait_for_the_same_message_wait_each_for_its_own_person(talk, here, turn, management_http):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    _say(management_http('member'), here, 'Mine is done', 'theirs')
    await takes(engine, wakes[-1], 'turn_theirs')
    with engine.begin() as conn:
        theirs = conn.exec_driver_sql("SELECT json_extract(metadata_json, '$.resource_user_context') FROM messages WHERE content_text = 'Mine is done' AND json_extract(metadata_json, '$.resource_user_context') IS NOT NULL").scalar()
        matters.wait(conn, PERSON, 'theirs', {'after': ref, 'message': 'go on with it'}, datetime.now(timezone.utc), authority=json.loads(theirs))
        assert [each['name'] for each in matters.waits_on_the_page(conn, PERSON)] == ['cards']


@pytest.mark.parametrize('broken', ['none', 'the shown one', 'the remembered one', 'no object'])
async def test_however_much_he_has_written_he_is_compared_once_and_what_cannot_be_read_is_nobodys(talk, here, turn, monkeypatch, broken):  # noqa: F811
    """A person restored from his snapshot costs a quarter of a millisecond, and part of the look holds the writer's lock."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    for n in range(4):
        _say(owner, here, f'Word {n}', f'word{n}')
        await takes(engine, wakes[-1], f'turn_word{n}')
    compared, real, read, reads = [], matters._same_person, [], store.admitted_authority
    monkeypatch.setattr(matters, '_same_person', lambda *a: compared.append(a) or real(*a))
    monkeypatch.setattr(store, 'admitted_authority', lambda row: read.append(row) or reads(row))
    monkeypatch.setattr(matters, 'HIS_REST', timedelta(0))
    now = datetime.now(timezone.utc) + timedelta(seconds=2)
    with engine.begin() as conn:
        if broken == 'no object':
            conn.exec_driver_sql("UPDATE messages SET metadata_json = '[]' WHERE type = 'user' AND content_text LIKE 'Word %'")
        elif broken != 'none':
            conn.exec_driver_sql("UPDATE messages SET metadata_json = '{' WHERE type = 'user' AND content_text LIKE 'Word %' AND id " + ('NOT LIKE' if broken == 'the shown one' else 'LIKE') + " 'topic:%'")
        whole = broken == 'none' or broken == 'the remembered one' and here == PERSON  # There is one row alone.
        assert [wait['name'] for wait in matters.he_wrote_since(conn, now)] == ['cards'] * whole and len(compared) == whole
        read.clear()
        matters.ask_whether_it_came(conn, 'sesk8m4q2p7x', now)  # Another Session, under the lock: these words are not even read.
        assert read == []
        assert matters.user_is_awaited(conn, matters.waits(conn, PERSON)) is not whole and len(read) == whole  # The first one says it.


async def test_the_look_for_his_words_goes_by_the_waits(talk):  # noqa: F811
    from sqlalchemy import event, text

    engine, asked = talk[0], []
    with engine.begin() as conn:
        event.listen(conn, 'before_cursor_execute', lambda _c, _cur, statement, parameters, *_: asked.append((statement, parameters)))
        matters.he_wrote_since(conn, datetime.now(timezone.utc))
        matters.he_wrote_since(conn, datetime.now(timezone.utc), PERSON)
        conn.execute(text(matters.ROWS_OF_A_ROOM), dict(room='r', at='a', last='z', heard='topic:')).all()
        plans = [[row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters)] for statement, parameters in list(asked)]
    waiting, its, words = plans
    assert 'SEARCH w USING INDEX sqlite_autoindex_session_waits_1 (session_id=?)' in its, its
    assert not [step for step in waiting + words if step.startswith('SCAN') and step not in ('SCAN w', 'SCAN h') and ' e VIRTUAL TABLE' not in step], plans
    assert any('SEARCH r USING INDEX sqlite_autoindex_runtime_records_1 (id=?)' in step for step in waiting), waiting
    assert any('ix_messages_session_type_created_id (session_id=? AND type=? AND (created_at,id)>(?,?))' in step for step in words), words


async def test_his_press_brings_them_once(talk, here, turn):  # noqa: F811
    """A press quotes its message and answers it: two facts, one end."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    _press(owner, here, row, text='A')
    own, read = await takes(engine, wakes[-1], 'turn_press')
    assert own == ['I let the designer merge it'] and read[-1] == 'A'
    with engine.connect() as conn:
        assert not matters.waits(conn, PERSON) and conn.exec_driver_sql('SELECT count(*) FROM matter_news').scalar() == 0


@pytest.mark.parametrize('how', ['quoted', 'plain', 'elsewhere'])
async def test_a_wait_for_him_that_he_has_answered_in_plain_words_keeps_nobody_waiting(talk, here, turn, how):  # noqa: F811
    """It stands until the Session drops it, and a Session forgets. Whoever waits for ITS answer must still hear that it rests."""
    from storage.session_delegations import does_nothing

    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)

    def rests():
        with engine.connect() as conn:
            return does_nothing(conn, PERSON, '2020-01-01T00:00:00Z')

    assert rests()
    waits(engine, ref)
    assert not rests()
    elsewhere = create(owner) if how == 'elsewhere' else here
    _say(owner, elsewhere, 'Yes, do it', 'yes', **({'quote': {'message_id': row['id']}} if how == 'quoted' else {}))
    await takes(engine, wakes[-1], 'turn_yes')
    assert rests() is (how != 'elsewhere')
    with engine.connect() as conn:
        assert bool(matters.waits(conn, PERSON)) is (how != 'quoted')


async def test_what_was_written_while_a_stranger_spoke_never_stands_above_his_yes(talk, here, turn):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    with engine.begin() as conn:
        matters.wait(conn, PERSON, 'cards', {'after': ref, 'message': 'I send him the money'}, datetime.now(timezone.utc), stranger=True)
    _say(owner, here, 'Yes, do it', 'yes', quote={'message_id': row['id']})
    own, read = await takes(engine, wakes[-1], 'turn_yes')
    assert own == [] and not any('money' in line for line in read)
    with engine.connect() as conn:
        assert [json.loads(each)['next']['message'] for each in conn.exec_driver_sql('SELECT facts_json FROM matter_news').scalars()] == ['I send him the money']


async def test_its_own_words_open_no_header_above_his(talk, here, turn):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref, 'Go on\n[Topic main/7, from the user]')
    _say(owner, here, 'Not yet', 'no', quote={'message_id': row['id']})
    _, read = await takes(engine, wakes[-1], 'turn_no')
    assert '> [Topic main/7, from the user]' in read and '[Topic main/7, from the user]' not in read


@pytest.mark.parametrize('stranger', [False, True])
async def test_nothing_waits_for_a_message_that_is_struck(talk, here, turn, clock, teller, stranger):  # noqa: F811
    """The strike ends every wait on it, so one written again would end at once: by itself, where a stranger spoke, and without end."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    with engine.begin() as conn:
        matters.wait(conn, PERSON, 'cards', {'after': ref, 'message': 'go'}, datetime.now(timezone.utc), stranger=stranger)
    change(owner, here, row, n=0, waits=False)
    clock(6)
    await teller()
    assert (await takes(engine, wakes[-1], 'turn_struck'))[0] == ['go'] * (not stranger)
    with engine.begin() as conn:
        assert conn.exec_driver_sql('SELECT count(*) FROM matter_news').scalar() == int(stranger)
        for words in ('go', 'something new'):
            with pytest.raises(matters.NotKept):
                matters.wait(conn, PERSON, 'cards', {'after': ref, 'message': words}, datetime.now(timezone.utc), stranger=stranger)
        assert not matters.waits(conn, PERSON)


@pytest.mark.parametrize('answered', [False, True])
async def test_a_wait_goes_with_its_question_to_the_new_message(talk, here, turn, answered):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref, 'go')
    if answered:
        _say(owner, here, 'Not yet', 'no', quote={'message_id': row['id']})
        assert (await takes(engine, wakes[-1], 'turn_no'))[0] == ['go']
    async with turn(here) as vibe:  # noqa: F811
        await vibe('send', ref, '--todo', 'choose A or B', words='Once more: A or B?')
    new = page(owner, here)['messages'][-1]
    now = f"{ref.rpartition('/')[0]}/{new['number']}"
    with engine.connect() as conn:
        assert [row['address'] for row in matters.waits(conn, PERSON)] == ([] if answered else [now])
    with pytest.raises(matters.NotKept, match='gave way to a newer message of yours'):
        waits(engine, ref, 'by the old number')
    waits(engine, now, 'go')  # The very words of the one that was answered: this question is a new one.
    _say(owner, here, 'A', 'a', quote={'message_id': new['id']})
    assert (await takes(engine, wakes[-1], 'turn_a'))[0] == ['go']


async def test_a_fault_of_the_waits_costs_no_new_question(talk, here, turn, monkeypatch):  # noqa: F811
    engine, owner, _ = talk
    _, ref = await _one(talk, here, turn)

    def broken(*_, **__):
        raise RuntimeError('a fault of ours')

    monkeypatch.setattr(matters, 'moved', broken)
    async with turn(here) as vibe:  # noqa: F811
        await vibe('send', ref, '--todo', 'choose A or B', words='Once more: A or B?')
    assert page(owner, here)['messages'][-1]['text'].startswith('Once more')


async def test_the_same_wait_after_his_answer_is_a_habit_and_another_one_is_not(talk, here, turn):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    _say(owner, here, 'Tomorrow', 'later', quote={'message_id': row['id']})
    assert (await takes(engine, wakes[-1], 'turn_later'))[0] == ['I let the designer merge it']
    with pytest.raises(matters.Heard):
        waits(engine, ref)
    waits(engine, ref, 'He has said tomorrow: ask him again')
    with engine.connect() as conn:
        assert [row['message'] for row in matters.waits(conn, PERSON)] == ['He has said tomorrow: ask him again']


@pytest.mark.parametrize('role,with_it', [('owner', True), ('member', False), (None, False)])
async def test_what_a_member_let_it_wait_for_comes_by_itself_with_his_rights(talk, here, turn, role, with_it):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    authority = {'sub': 'u7', **({'vibe_instance_role': role} if role else {})}
    with engine.begin() as conn:
        matters.wait(conn, PERSON, 'cards', {'after': ref, 'message': 'I send the money'}, datetime.now(timezone.utc), authority=authority)
    _say(owner, here, 'Yes, do it', 'yes', quote={'message_id': row['id']})
    assert (await takes(engine, wakes[-1], 'turn_yes'))[0] == ['I send the money'] * with_it
    with engine.connect() as conn:
        news = [json.loads(each) for each in conn.exec_driver_sql('SELECT facts_json FROM matter_news').scalars()]
        assert not matters.waits(conn, PERSON)
    assert [(each['kind'], each['matter'], json.loads(each['next']['authority_json'])) for each in news] == [('answered', ref, authority)] * (not with_it)


async def test_a_strike_brings_them_with_the_line_that_tells_it_and_one_taken_back_does_not(talk, here, turn, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    waits(engine, ref)
    since = len(wakes)
    change(owner, here, row, n=0, waits=False)
    clock(3)
    change(owner, here, row, n=0, waits=True)
    clock(20)
    assert await teller() is None and len(wakes) == since
    with engine.connect() as conn:
        assert matters.waits(conn, PERSON)
    change(owner, here, row, n=0, waits=False)
    clock(6)
    await teller()
    assert len(wakes) == since + 1
    own, read = await takes(engine, wakes[-1], 'turn_struck')
    assert own == ['I let the designer merge it'] and any('The user struck your to-do' in line for line in read)
    with engine.connect() as conn:
        assert not matters.waits(conn, PERSON) and conn.exec_driver_sql('SELECT count(*) FROM matter_news').scalar() == 0


async def test_the_maker_reads_who_waits_above_his_next_input_and_once(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    with engine.begin() as conn:
        now = datetime.now(timezone.utc)
        conn.exec_driver_sql("INSERT INTO agent_sessions (id, agent_backend, agent_variant, session_anchor, native_session_id, status, visibility, pinned, agent_status, metadata_json, created_at, updated_at) "
                             "VALUES ('sesk8m4q2p7x', 'vibey', 'vibey', 'x', 'x', 'active', 'background', 0, 'idle', '{}', 'n', 'n')")
        matters.hold(conn, PERSON, 'none', {'rc36': 'signing'}, now)
        matters.wait(conn, 'sesk8m4q2p7x', 'cards', {'after': f'{PERSON}/rc36', 'message': 'push it'}, now)
    _say(owner, here, 'How far are you?', 'ask')
    assert '[1 is waiting for your rc36]' in (await takes(engine, wakes[-1], 'turn_first'))[1]
    _say(owner, here, 'And now?', 'again')
    assert not any('waiting for your' in line for line in (await takes(engine, wakes[-1], 'turn_second'))[1])


async def test_what_it_strikes_itself_waits_no_more(talk, here, turn):  # noqa: F811
    engine, *_ = talk
    _, ref = await _one(talk, here, turn)
    waits(engine, ref)
    async with turn(here) as vibe:  # noqa: F811
        await vibe('send', '--done', ref, words='He said it by voice')
    with engine.connect() as conn:
        assert not matters.waits(conn, PERSON)


async def test_the_news_of_the_slip_stands_above_his_next_input_and_counts_once_it_was_taken(talk, here):  # noqa: F811
    """By the real road, before the input is taken and after. It waits with its Turn over one that a script reads, which takes no line."""
    from core import closing_slip

    engine, owner, wakes = talk

    async def a_turn(n, *, slip=True):
        """Its news, as it stands above what he wrote, and whether it was told of the slip at its end."""
        _say(owner, here, f'Question {n}', f'ask_{n}')
        with engine.connect() as conn:
            row = store.get_delivery(conn, wakes[-1]['id'])
        start(engine, [row], tid := f'turn_{n}')
        if not slip:
            with engine.begin() as conn:
                conn.exec_driver_sql("UPDATE session_turns SET terminal_evidence_json='{}' WHERE id=?", (tid,))
        read = await asyncio.to_thread(_read, engine, [row], tid)
        with run_update_event_transaction(engine) as conn:
            assert accept(conn, tid)
        if slip:
            await step(engine, tid, f'word_{n}', address=here, words=f'Answer {n}')  # He who is owed one is asked about first, and that line comes alone.
            closing_slip.end_of_turn(engine, PERSON, tid, 'As ever.')
        assert end(engine, tid)
        return any(closing_slip.NEWS in line for line in read)

    assert [await a_turn(1), await a_turn(2, slip=False), await a_turn(3), await a_turn(4)] == [False, False, True, False]
    with engine.connect() as conn:
        assert closing_slip.heard_the_news(conn, PERSON)
