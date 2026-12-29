"""An answer that stands only in a final message, over what a Turn can go on from: the words come back where he asked.

Reader of #6881, 2026-12-29: behind a wait for the quota the line named the main chat for a question from a topic, and came
although he had been told.
"""
import json

import pytest

from core import closing_slip
from storage import message_deliveries as store, quota_continuations as quota
from storage.background_turn_runs import run_update_event_transaction
from storage.models import agent_sessions
from tests.test_every_session_speaks import chat  # noqa: F401
from tests.test_partner_topic_talk import _start_topic, create, end, local_owner, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_reactions import _asked, vibe  # noqa: F401
from tests.test_quotes_both_ways import _say
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.two_rooms import begin, hear, step

pytestmark = pytest.mark.asyncio


def _comes_back(engine, turn):
    """The command in the line, or None."""
    with engine.begin() as conn:
        lost = closing_slip.lost(conn, turn, 40)[0]
        back = closing_slip.bring_back(conn, PERSON, turn, 40)
    assert (back is not None) is lost
    return back and back[1].partition('To say this to the user: ')[2].rstrip(']')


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
async def test_of_two_questions_behind_one_wait_the_last_one_counts(talk, ids, told):  # noqa: F811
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


def _harness_input(conn, sid, did, text='exit code 0'):
    return store.insert_delivery(conn, delivery_id=did, session_id=sid, priority='p3', state='queued', dispatch_text=text,
                                 snapshot=store.message_snapshot(scope_id=None, session_id=sid, platform='avibe', author='harness',
                                                                 source='harness', message_type='harness', text=text))


async def _a_watch_wakes_it(engine, sid, made_in, tid='turn_watch'):
    """What a Watch brought that the Session made in that Turn, begun as a Turn of its own."""
    with engine.begin() as conn:
        moment = conn.exec_driver_sql('SELECT created_at FROM session_turns WHERE id=?', (made_in,)).scalar()
        conn.exec_driver_sql("INSERT INTO run_definitions (id, definition_type, session_id, enabled, created_at, updated_at, metadata_json) "
                             "VALUES (?, 'watch', ?, 0, ?, ?, '{}')", (tid, sid, moment, moment))
        row = _harness_input(conn, sid, 'dlv_' + tid)
        conn.exec_driver_sql("INSERT INTO agent_runs (id, definition_id, run_type, status, source_kind, session_id, delivery_id, created_at, updated_at, metadata_json) "
                             "VALUES (?, ?, 'watch', 'running', 'watch', ?, ?, ?, ?, '{}')", (tid, tid, sid, row['id'], moment, moment))
    return await begin(engine, row, tid)


async def _goes_on_later(engine, sid, cut):
    """The quota is used up in that Turn, and the work goes on in another one."""
    with run_update_event_transaction(engine) as conn:
        store.terminalize_turn(conn, cut, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result', evidence={})
    with engine.begin() as conn:
        row = _harness_input(conn, sid, '~quota_2', 'Go on.')
        conn.exec_driver_sql('UPDATE message_deliveries SET delivery_history_json=? WHERE id=?', (json.dumps(
            {**json.loads(row['delivery_history_json']), 'events': [{'kind': quota.KIND, 'cut_turn_id': cut}]}), row['id']))
        row = store.get_delivery(conn, row['id'])
    return await begin(engine, row, 'turn_later')


def _report(engine, sid, turn):
    """Like ``_comes_back``, for last words that are long enough for a report."""
    with engine.begin() as conn:
        back = closing_slip.bring_back(conn, sid, turn, closing_slip.REPORT)
    return back and back[1].partition('To say this to the user: ')[2].rstrip(']')


async def _he_asks(engine, owner, wakes, sid, words='Build it', *, answer='It has begun.'):
    send(owner, sid, words, key=words)
    turn = await begin(engine, wakes[-1], 'turn_' + words.split()[0].lower())
    if answer:
        await step(engine, turn, 'say ' + words, address=sid, words=answer, person=sid)
    assert end(engine, turn, text='')
    number = [row for row in page(owner, sid)['messages'] if row['author'] == 'user'][-1]['number']
    return turn, f'vibe send {sid}/{number}'


async def test_a_report_names_what_he_asked_for_also_behind_a_wait_for_the_quota(chat):  # noqa: F811
    """He was told that it has begun, and a Watch brings the end. That Turn is cut, and goes on later."""
    engine, owner, wakes, sid = chat
    turn, address = await _he_asks(engine, owner, wakes, sid)
    cut = await _a_watch_wakes_it(engine, sid, turn)
    assert _report(engine, sid, cut) == address
    later = await _goes_on_later(engine, sid, cut)
    with engine.connect() as conn:
        assert closing_slip.lost(conn, later, closing_slip.REPORT)[0] and not closing_slip.lost(conn, later, closing_slip.REPORT - 1)[0]
    assert _report(engine, sid, later) == address


async def test_what_was_said_before_the_cut_is_not_asked_for_again(chat):  # noqa: F811
    engine, owner, wakes, sid = chat
    turn, _ = await _he_asks(engine, owner, wakes, sid, answer=None)
    cut = await _a_watch_wakes_it(engine, sid, turn)
    await step(engine, cut, 'say', address=sid, words='It is built.', person=sid)
    assert _report(engine, sid, await _goes_on_later(engine, sid, cut)) is None


async def test_a_watch_belongs_to_the_turn_it_was_made_in_over_as_many_as_there_were(chat):  # noqa: F811
    """The Session made the first one by itself, and he asked something else afterwards. A Watch inside a Watch is his again."""
    engine, owner, wakes, sid = chat
    with engine.begin() as conn:
        row = _harness_input(conn, sid, 'own', 'Look')
    own = await begin(engine, row, 'turn_own')
    assert end(engine, own, text='')
    turn, address = await _he_asks(engine, owner, wakes, sid)
    assert _report(engine, sid, await _a_watch_wakes_it(engine, sid, own, 'turn_of_own')) is None
    assert end(engine, 'turn_of_own', text='')
    for back in ('turn_one', 'turn_two', 'turn_three'):
        turn = await _a_watch_wakes_it(engine, sid, turn, back)
        assert _report(engine, sid, turn) == address
        assert end(engine, turn, text='')
