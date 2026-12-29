"""An answer that stands only in a final message, over what a Turn can go on from: the words come back where he asked.

Reader of #6881, 2026-12-29: behind a wait for the quota the line named the main chat for a question from a topic, and came
although he had been told.
"""
import pytest
from sqlalchemy import select  # noqa: F401

from core import closing_slip
from storage import message_deliveries as store, quota_continuations as quota
from storage.background_turn_runs import run_update_event_transaction
from storage.models import agent_sessions
from tests.test_partner_topic_talk import _start_topic, create, local_owner, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_reactions import _asked, vibe  # noqa: F401
from tests.test_quotes_both_ways import _say
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.two_rooms import hear, step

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
    from tests.two_rooms import begin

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
