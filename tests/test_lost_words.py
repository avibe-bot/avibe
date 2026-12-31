"""An answer that stands only in a final message, over what a Turn can go on from: the words come back where he asked.

Reader of #6881, 2026-12-29: behind a wait for the quota the line named the main chat for a question from a topic, and came
although he had been told.
"""
import json

import pytest

from core import closing_slip
from core.speaking_texts import unheard_line
from core.speech import APP_ROOM
from storage import matters, message_deliveries as store, message_reactions, quota_continuations as quota
from storage.background_turn_runs import run_update_event_transaction
from storage.models import agent_sessions
from tests.test_partner_topic_talk import _start_topic, create, local_owner, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_reactions import _asked, vibe  # noqa: F401
from tests.test_quotes_both_ways import _say
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.two_rooms import begin, hear, step

pytestmark = pytest.mark.asyncio


def _comes_back(engine, turn, length=40):
    """The command in the line, or None."""
    with engine.begin() as conn:
        lost = closing_slip.to_be_asked(conn, turn, length)[0]
        back = closing_slip.bring_back(conn, PERSON, turn, length)
    assert (back is not None) is lost
    before, after = unheard_line('HERE').split('vibe send HERE')
    return back and back[1].removeprefix(before).removesuffix(after)


def _his_address(owner, room):
    his = [row for row in page(owner, room)['messages'] if row['author'] == 'user'][-1]
    return f"vibe send {'main' if room == PERSON else room}/{his['number']}"


@pytest.mark.parametrize('told', [False, True])
async def test_after_a_wait_for_the_quota(talk, here, told):  # noqa: F811
    from tests.test_quota_episode import _accept, _fail, _manager

    engine, owner, wakes = talk
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == PERSON).values(agent_backend='vibey', model='fixture-model'))
    owner = local_owner()
    gate = _manager(engine)
    send(owner, here, 'How much is it?')
    context, turn = await _start_topic(gate, engine, PERSON, wakes[0])
    context.platform_specific['speaks_by_send'] = True
    if told:
        await step(engine, turn, 'say', address=here, words='It is 42.')
    await _fail(gate, context, 0)
    with engine.connect() as conn:
        assert quota.pending(conn, PERSON)
    _, later = await _accept(gate, PERSON)
    assert later != turn and _comes_back(engine, later) == (None if told else _his_address(owner, here))
    with engine.connect() as conn:  # What stands there of the failure is no answer.
        assert closing_slip.lost(conn, later, 0)[0] is not told
    # And whoever else spoke in the first one is still behind what the later one writes down for itself (``storage.matters``).
    said = {'platform_specific': {'im_origin': {'role': 'member'}}}
    with engine.begin() as conn:
        assert not matters.by_a_stranger(conn, later)
        for path, facts in (('scheduled_provenance', said), ('merged_harness_sources', [said['platform_specific']])):
            conn.exec_driver_sql(f"UPDATE messages SET metadata_json = json_set(json_remove(metadata_json, '$.scheduled_provenance'), '$.{path}', json(?)) "
                                 "WHERE id = (SELECT message_id FROM message_deliveries WHERE turn_id = ? AND message_id IS NOT NULL)", (json.dumps(facts), turn))
            assert matters.by_a_stranger(conn, later)


@pytest.mark.parametrize('meanwhile, comes', [
    ('he wrote and was answered', False),
    ('he wrote elsewhere and was answered here', False),
    ('he wrote', True),  # And was told nothing.
    ('he wrote and it failed behind the answer', True),
    ('he wrote elsewhere and was answered there', True),
    ('he wrote and was answered elsewhere', True),
    ('something else spoke', True),  # A Watch, which had not to do with what he asked.
    ('something else spoke, and then he wrote', True),
    ('he wrote and was answered, and now a command never ran', True),
    ('he wrote and was answered in his chat app', False),
    ('he wrote and was answered in another chat app', True),
])
async def test_behind_a_wait_for_the_quota_that_found_nothing_left_to_say(talk, here, meanwhile, comes):  # noqa: F811
    """The wait told it to send nothing where the work is done. He had written meanwhile, and that Turn had answered him: the line
    that he was told nothing was not true, and a model without a memory answered everything twice (a real service, 2026-12-31)."""
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
    from core.agent_core.tools.bash import NEVER_RAN
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.agent_core.fakes import assistant
    from tests.test_partner_topic_talk import end
    from tests.test_quota_episode import _accept, _fail, _manager

    engine, owner, wakes = talk
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == PERSON).values(agent_backend='vibey', model='fixture-model'))
    owner = local_owner()
    elsewhere = create(owner, 'main') if here == PERSON else PERSON
    gate = _manager(engine)
    send(owner, here, 'How much is it?')
    context, turn = await _start_topic(gate, engine, PERSON, wakes[0])
    context.platform_specific['speaks_by_send'] = True
    await _fail(gate, context, 0)
    if meanwhile.startswith('he wrote'):
        room = elsewhere if 'wrote elsewhere' in meanwhile else here
        there = elsewhere if 'answered there' in meanwhile or 'answered elsewhere' in meanwhile else here
        send(owner, room, 'And how late is it?', key='more')
        between = await begin(engine, wakes[-1], 'turn_between')
        if meanwhile != 'he wrote':
            await step(engine, between, 'say', address=there, words='It is 42, and noon.')
        assert end(engine, between, 'failed' if 'failed' in meanwhile else 'completed', '{}')
    else:
        with engine.begin() as conn:
            watch = store.insert_delivery(conn, delivery_id='watch', session_id=PERSON, priority='p3', state='queued', dispatch_text='Green.', snapshot=store.message_snapshot(
                scope_id=None, session_id=PERSON, platform='avibe', author='harness', source='harness', message_type='harness', text='Green.'))
        await step(engine, await begin(engine, watch, 'turn_between'), 'say', address=here, words='The build is green.')
        if 'then he wrote' in meanwhile:
            send(owner, here, 'And how late is it?', key='more')
            await hear(engine, 'turn_between', wakes[-1])
        assert end(engine, 'turn_between', text='{}')
    _, later = await _accept(gate, PERSON)
    if 'never ran' in meanwhile:
        transcript, call = SQLiteTranscriptStore(engine), ToolCallBlock('c1', 'bash', {'command': f"vibe send main <<'M'\nIt is 42.\nM"})
        await transcript.append_response(PERSON, assistant('', calls=(call,)), final=False, turn_id=later)
        await transcript.append_tool_result(PERSON, ToolResultMessage('c1', 'bash', (text('The command did not start.'),), is_error=True), details=NEVER_RAN, turn_id=later)
    his = [row for row in page(owner, here)['messages'] if row['text'] == 'How much is it?'][-1]
    line = f"vibe send {'main' if here == PERSON else here}/{his['number']}"
    if 'chat app' in meanwhile:
        line = 'vibe send telegram::user::9/7'
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE messages SET metadata_json = json_set(metadata_json, '$.scheduled_provenance', json(?)) WHERE author = 'user'", (json.dumps(
                {'platform_specific': {'im_origin': {'room': 'telegram::user::9', 'number': 7, 'role': 'admin'}}}),))
            conn.exec_driver_sql(f"UPDATE messages SET metadata_json = json_set(metadata_json, '$.{APP_ROOM}', ?) WHERE id IN (SELECT room_message_id FROM agent_messages)",
                                 ('slack::user::9' if 'another' in meanwhile else 'telegram::user::9',))
    # Both roads: one more step of the same Turn, and a Turn of its own in the other programs.
    with engine.begin() as conn:
        closing_slip.ask_again(conn, store.get_turn(conn, later), 0)
        asked = conn.exec_driver_sql('SELECT dispatch_text FROM message_deliveries WHERE dedupe_key = ?', (f'{closing_slip.NET}:{later}',)).scalars().all()
    assert [line in each for each in asked] == ([True] if comes else [])
    back = _comes_back(engine, later, 0)
    assert back.endswith(line) if comes else back is None
    # Words that nobody would read are lost all the same, and so are those of a command that never ran.
    assert _comes_back(engine, later).endswith(line)
    with engine.connect() as conn:
        assert closing_slip.lost(conn, later, 0)[0]


@pytest.mark.parametrize('told', [False, True])
async def test_after_he_pressed_retry(talk, here, told):  # noqa: F811
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, here)
    if told:
        await step(engine, turn, 'say', address=here, words='Yes.')
    from storage import messages_service

    with run_update_event_transaction(engine) as conn:
        store.terminalize_turn(conn, turn, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result', evidence={})
        notice = messages_service.append(
            conn, session_id=PERSON, scope_id=None, platform='avibe', author='agent', source='agent', message_type='notify', text='Failed',
            metadata={'backend': 'vibey', 'event': 'backend_failure', 'turn_id': turn, 'failure_id': 'turn:' + turn})
    pressed = owner('POST', f'/api/sessions/{PERSON}/messages', payload={'retry_for': notice['id']})
    assert pressed.status_code in (200, 202), pressed.get_json()
    again = await begin(engine, wakes[-1], 'turn_again')
    assert _comes_back(engine, again) == (None if told else _his_address(owner, here))
    with engine.connect() as conn:  # The notice that it failed is no answer.
        assert closing_slip.lost(conn, again, 0)[0] is not told


async def test_what_was_said_before_his_last_words_does_not_answer_them(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, here)
    await step(engine, turn, 'say', address=here, words='Yes.')
    assert _comes_back(engine, turn) is None
    _say(owner, here, 'And what did it cost?', 'more')
    await hear(engine, turn, wakes[-1])
    with engine.connect() as conn:
        assert closing_slip.lost(conn, turn, 40)[0]
    await step(engine, turn, 'say more', address=here, words='42.')
    assert _comes_back(engine, turn) is None


async def test_it_names_the_message_he_wrote_last(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, here)
    _say(owner, here, 'And what did it cost?', 'more')
    await hear(engine, turn, wakes[-1])
    assert _comes_back(engine, turn) == _his_address(owner, here)


def _letter_joins(engine, turn):
    """A letter of another Session comes into the running Turn and is not read before it ends."""
    with run_update_event_transaction(engine) as conn:
        letter = store.insert_delivery(
            conn, delivery_id='letter', session_id=PERSON, priority='p3', state='queued', dispatch_text='The build is done.',
            snapshot=store.message_snapshot(scope_id=None, session_id=PERSON, platform='avibe', author='harness', source='harness',
                                            message_type='harness', text='The build is done.'))
        assert store.open_steer_attempt(conn, letter['id'], expected_version=letter['version'], turn_id=turn, attempt_id='att_letter',
                                        expected_native_turn_id='native')
        assert store.materialize_steer_acceptance(conn, leader_delivery_id=letter['id'], expected_attempt_id='att_letter', turn_id=turn,
                                                  evidence={'kind': 'accepted'})


@pytest.mark.parametrize('ended', [
    dict(outcome='canceled', settled_by='stopped', evidence_kind='runtime_gone', evidence={'origin': 'person_stop'}),
    dict(outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result', evidence={})])
async def test_a_letter_that_was_left_unread_does_not_ask_his_question_again(talk, here, ended):  # noqa: F811
    """Reader, 2026-12-29: he had pressed Stop, and "Noted." about the letter was called for as his answer."""
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, here)
    _letter_joins(engine, turn)
    with run_update_event_transaction(engine) as conn:
        assert store.terminalize_turn(conn, turn, **ended)['changed']
    with engine.connect() as conn:
        letter = store.get_delivery(conn, 'letter~carry')
        assert turn in letter['delivery_history_json']
    assert _comes_back(engine, await begin(engine, letter, 'turn_letter')) is None


@pytest.mark.parametrize('told', [False, True])
@pytest.mark.parametrize('ids', [('turn_a', 'turn_b'), ('turn_b', 'turn_a')])
async def test_of_two_questions_behind_one_wait_the_last_one_counts(talk, monkeypatch, ids, told):  # noqa: F811
    engine, owner, wakes = talk
    owner = local_owner()
    topic = create(owner, 'main')
    for turn, room in zip(ids, (topic, PERSON)):
        send(owner, room, 'How much is it?', key=turn)
        await begin(engine, wakes[-1], turn)
        if told and room == PERSON:
            await step(engine, turn, 'say', address=PERSON, words='Both are done.')
        with run_update_event_transaction(engine) as conn:
            store.terminalize_turn(conn, turn, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result', evidence={})
    with engine.begin() as conn:
        one = store.insert_delivery(conn, delivery_id='~quota_1', session_id=PERSON, priority='p3', state='queued', dispatch_text='Go on.',
                                    snapshot=store.message_snapshot(scope_id=None, session_id=PERSON, platform='avibe', author='harness',
                                                                    source='harness', message_type='harness', text='Go on.'))
        conn.exec_driver_sql('UPDATE message_deliveries SET delivery_history_json=? WHERE id=?', (json.dumps(
            {**json.loads(one['delivery_history_json']), 'events': [{'kind': quota.KIND, 'cut_turn_id': turn} for turn in ids]}), one['id']))
        one = store.get_delivery(conn, one['id'])
    assert _comes_back(engine, await begin(engine, one, 'turn_later')) == (None if told else _his_address(owner, PERSON))
    # He is asked about the last one. Words that nobody was to read can answer both, and stand where the fewest read.
    monkeypatch.setattr(closing_slip, '_before_and_after_the_line', lambda _conn, _sid, turn, said, **_: (said, '42, and 43.', None, turn))
    with engine.connect() as conn:
        shown = closing_slip.unsaid(conn, PERSON, 'turn_later', 'I said so.')
    assert (shown and (shown.words, shown.address, shown.app)) == (None if told else ('42, and 43.', topic, False))


@pytest.mark.parametrize('asked, mail, length, comes', [
    ('Write to Li, please.', dict(), 60, False),
    ('Write to Li, please.', dict(approved=True), 60, False),  # He has pressed [send] already.
    ('Write to Li, please.', dict(asks=None), 60, True),  # To somebody he has let it write to: gone at once, and no card.
    ('Write to Li, please.', dict(ago=1), 60, True),  # The card of an earlier question.
    ('Write to Li, please.', dict(bot='research'), 60, True),
    ('Write to Li, please.', dict(elsewhere=True), 60, True),  # He asked in one room, and the card stands in another.
    ('Write to Li, please.', dict(taken_back=True), 60, True),  # Before the card came, or it says so now: not what he had asked for.
    ('Write to Li, please.', dict(approved=True, taken_back=True), 60, True),
    ('Write to Li, please.', dict(to_avibe=True), 60, False),  # To an Avibe that is no friend: the same card.
    ('Write to Li, please.', dict(to_avibe=True, elsewhere=True), 60, True),
    ('Write to Li, please.', dict(to_avibe=True, ago=1), 60, True),
    ('Write to Li, please.', dict(to_avibe=True, taken_back=True), 60, True),
    ('Write to Li, please.', dict(to_avibe=True, approved=True), 60, True),  # Nothing says any more that it had one: once too often.
    ('Write to Li, please.', dict(), 201, True),  # More than such a card needs.
    ('Write to Li, please. How is the weather?', dict(), 60, True)])
async def test_a_mail_on_its_card_is_told(talk, here, asked, mail, length, comes):  # noqa: F811
    """Owner's walk, 2026-12-29: receiver and whole text stand on the card. The partner has nothing to add, and says so to nobody."""
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, here, asked)
    _writes_a_mail(engine, here, **mail)
    with engine.connect() as conn:
        assert closing_slip.lost(conn, turn, length)[0] is comes


@pytest.mark.parametrize('sees, comes', [
    ('nothing', True), ('an emoji', False), ('a mail', False), ('a card of the Vault', False), ('a card of before', True), ('a card of somebody else', True),
    ('a card he has decided', True), ('that it failed', True), ('his to-do struck with a word', False), ('one he struck himself', True), ('one struck of another Session', True)])
async def test_an_end_without_words_is_asked_about_where_he_sees_nothing(talk, here, sees, comes):  # noqa: F811
    """Product, 2026-12-30: told means anything he can see. He may have asked a question: there are no words that could say more."""
    from storage import message_todos, messages_service

    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here, 'May I?')
    with run_update_event_transaction(engine) as conn:
        if sees == 'an emoji':
            message_reactions.write(conn, here, his['id'], message_reactions.AGENT, {'emoji': '👍', 'at': '2026-12-30T00:00:00Z'}, '2026-12-30T00:00:00Z')
        elif 'card' in sees:
            conn.exec_driver_sql("INSERT INTO vault_requests (id, request_type, requester, status, created_at) VALUES ('vrq', 'access', ?, ?, ?)", (
                json.dumps({'session_id': 'sesk8m4q2p7x' if 'somebody' in sees else PERSON}), 'denied' if 'decided' in sees else 'pending',
                '2020-01-01T00:00:00Z' if 'before' in sees else '9999-12-27T00:00:00Z'))
        elif sees == 'that it failed':
            row = messages_service.append(conn, scope_id=None, session_id=here, platform='avibe', author='agent', message_type='notify', text='Failed', metadata={'event': 'backend_failure'})
            conn.exec_driver_sql("UPDATE messages SET created_at = '9999-12-27T00:00:00Z' WHERE id = ?", (row['id'],))
        elif 'struck' in sees:
            message_todos.put(conn, 'sesk8m4q2p7x' if 'another' in sees else here, 'msg_todo', 0, by=message_reactions.AGENT, line='choose')
            who = 'owner' if 'himself' in sees else message_reactions.AGENT
            assert message_todos.strike(conn, 'msg_todo', 0, by=who, why=None if who == 'owner' else 'Done, all nine.')
    if sees == 'a mail':
        _writes_a_mail(engine, here)
    assert _comes_back(engine, turn, 0) == (_his_address(owner, here) if comes else None)


@pytest.mark.parametrize('put, comes', [('2020-01-01T00:00:00Z', True), ('9999-12-27T00:00:00Z', False)], ids=['before his second one', 'since'])
async def test_an_emoji_on_another_message_of_the_turn_counts_since_his_last_words(talk, here, put, comes):  # noqa: F811
    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here, 'Thanks')
    _say(owner, here, 'And how is Pip?', 'second')
    await hear(engine, turn, wakes[-1])
    with run_update_event_transaction(engine) as conn:
        message_reactions.write(conn, here, his['id'], message_reactions.AGENT, {'emoji': '👍', 'at': put}, put)
    assert (_comes_back(engine, turn, 0) is not None) is comes


@pytest.mark.parametrize('room, comes', [('telegram::channel::-100123', False), ('telegram::channel::-100123::thread::4', False), ('telegram::user::7', True)])
async def test_what_he_does_not_have_to_be_told_in_a_group(talk, monkeypatch, room, comes):  # noqa: F811
    """"Max, shall we have lunch?" is heard there too. In his own chat with the Agent he waits as on the page. Words that are lost come back as ever."""
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, PERSON, 'Max, shall we have lunch?')
    heard = closing_slip._heard_last
    monkeypatch.setattr(closing_slip, '_heard_last', lambda *a: {**heard(*a), 'im_room': room, 'im_number': 5})
    with engine.connect() as conn:
        assert closing_slip.lost(conn, turn, 0)[0] is comes and closing_slip.lost(conn, turn, 40)[0]


@pytest.mark.parametrize('card', [False, True])
async def test_a_comment_on_a_page_without_words_of_his(talk, monkeypatch, card):  # noqa: F811
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, PERSON, 'This line is wrong')
    monkeypatch.setattr(closing_slip, '_heard_last', lambda *a: None)
    with run_update_event_transaction(engine) as conn:
        if card:
            conn.exec_driver_sql("INSERT INTO vault_requests (id, request_type, requester, status, created_at) VALUES ('vrq', 'access', ?, 'pending', '9999-12-27T00:00:00Z')", (json.dumps({'session_id': PERSON}),))
        assert closing_slip.lost(conn, turn, 0)[0] is not card


async def test_the_look_for_what_he_sees_goes_by_the_index(talk):  # noqa: F811
    with talk[0].connect() as conn:
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + closing_slip.WAITS_OR_STRUCK, dict(since='2026', sid='s', rooms='[]'))]
    assert any('ix_vault_requests_status_created (status=? AND created_at>?)' in step for step in plan) and any('ix_todos_struck (struck_at>?)' in step for step in plan), plan


async def test_the_look_for_the_card_goes_by_the_partners_mails_since_then(talk):  # noqa: F811
    """At the end of a Turn, so its cost may not grow with all the mail there ever was."""
    with talk[0].connect() as conn:
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + closing_slip.MAIL_ON_A_CARD, dict(bot='main', since='2026', room=None))]
    assert any('SEARCH l USING' in step and 'ix_mail_letters_sent (from_bot=? AND date>?)' in step for step in plan), plan
    assert all('SEARCH' in step and '(row_id=?)' in step for step in plan if ' s ' in step or ' o ' in step)
    assert any('SEARCH w' in step and '(backend_origin=? AND local_instance_id=? AND kind=? AND slot=?)' in step for step in plan) and not any('SCAN' in step for step in plan), plan


@pytest.mark.parametrize('where', [{'im_room': 'slack::channel::C'}, {'heard_on': 'telegram'}])
async def test_who_asked_in_a_chat_app_does_not_see_the_card(talk, monkeypatch, where):  # noqa: F811
    engine, owner, wakes = talk
    turn, _ = await _asked(engine, owner, wakes, PERSON, 'Write to Li, please.')
    _writes_a_mail(engine, PERSON)
    heard = closing_slip._heard_last
    monkeypatch.setattr(closing_slip, '_heard_last', lambda *a: {**heard(*a), **where})
    with engine.connect() as conn:
        assert closing_slip.lost(conn, turn, 60)[0]


def _writes_a_mail(engine, room, *, bot='main', asks='stranger', ago=0, approved=False, taken_back=False, elsewhere=False, to_avibe=False):
    from datetime import datetime, timedelta, timezone

    from core import mail_asks, mail_box, mail_sending
    from core.mail_pins import Binding

    now = datetime.now(timezone.utc) - timedelta(hours=ago)
    topic = None if room == PERSON else room
    if elsewhere:
        topic = None if topic else 'top7k2m9x4qa'
    one = mail_sending.Draft(bot, 'pip', 'here', 'Pip', 'li@example.com', 'Thursday', 'At three on Thursday?', None, (), asks)
    with run_update_event_transaction(engine) as conn:
        mail_sending._keep(conn, Binding('https://avibe.test', 'here'), 'epoch', 'mail_1', 'letter_1', one, [], 'digest', now, topic, '<p>At three on Thursday?</p>')
        if to_avibe:  # Its question stands elsewhere: a letter between Avibes is no ordinary mail.
            pairing = dict(backend_origin='https://avibe.test', local_instance_id='here')
            conn.exec_driver_sql('DELETE FROM mail_sending')
            conn.exec_driver_sql('UPDATE mail_outbox SET backend_origin=?, local_instance_id=?', tuple(pairing.values()))
            mail_asks.hold(conn, pairing, 'mail_1', epoch='epoch', topic=topic, now=now)
            if approved:
                conn.exec_driver_sql("UPDATE mail_outbox SET state='waiting', reason=NULL")
                conn.exec_driver_sql('DELETE FROM mail_friend_work')
        elif approved:
            conn.exec_driver_sql("UPDATE mail_sending SET state='ready', approved_at=?", (now.isoformat(),))
        if taken_back:
            [number] = conn.exec_driver_sql("SELECT number FROM mail_numbers WHERE row_id='mail_1'").scalars()
            assert mail_box.withdraw(conn, bot, number)['ok']
