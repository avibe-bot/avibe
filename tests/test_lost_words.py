"""An answer that stands only in a final message, over what a Turn can go on from: the words come back where he asked.

Reader of #6881, 2026-12-29: behind a wait for the quota the line named the main chat for a question from a topic, and came
although he had been told.
"""
import json

import pytest

from core import closing_slip
from storage import matters, message_deliveries as store, quota_continuations as quota
from storage.background_turn_runs import run_update_event_transaction
from storage.models import agent_sessions
from tests.test_partner_topic_talk import _start_topic, create, local_owner, send, talk  # noqa: F401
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
    # And whoever else spoke in the first one is still behind what the later one writes down for itself (``storage.matters``).
    said = {'platform_specific': {'im_origin': {'role': 'member'}}}
    with engine.begin() as conn:
        assert not matters.by_a_stranger(conn, later)
        for path, facts in (('scheduled_provenance', said), ('merged_harness_sources', [said['platform_specific']])):
            conn.exec_driver_sql(f"UPDATE messages SET metadata_json = json_set(json_remove(metadata_json, '$.scheduled_provenance'), '$.{path}', json(?)) "
                                 "WHERE id = (SELECT message_id FROM message_deliveries WHERE turn_id = ? AND message_id IS NOT NULL)", (json.dumps(facts), turn))
            assert matters.by_a_stranger(conn, later)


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
