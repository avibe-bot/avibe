"""The last text of a Turn is a slip for the system. Prose in it that reached nobody comes back once, and never costs
the Turn anything: its work was done.

Owner's yes 2026-12-27 10:16; the checks are the gate deputy's (letter 9866).
"""
from __future__ import annotations

import json

import pytest

from core import closing_slip, speaking_texts
from core.agent_core.ai.provider import Done, ProviderError
from core.speaking_texts import unheard_line
from storage import message_deliveries, turn_speech
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import (  # noqa: F401
    _Harness, _turn, continuation_policy, engine, published, session, speech_partner,
)

SID = 'ses_main'
SLIP = '{"doing": "the quote", "did": "read the letter"}'


@pytest.mark.parametrize('final,facts,prose', [
    ('', {}, False), ('  \n', {}, False), ('{}', {}, False),
    (SLIP, {'doing': 'the quote', 'did': 'read the letter'}, False),
    (f'```json\n{SLIP}\n```', {'doing': 'the quote', 'did': 'read the letter'}, False),
    ('Answered.', {}, True), ('["a", "list"]', {}, True), ('"words"', {}, True), ('{"doing": ', {}, True),
    (f'It is done.\n\n{SLIP}', {'doing': 'the quote', 'did': 'read the letter'}, True),
    (f'{SLIP}\nAnything else?', {'doing': 'the quote', 'did': 'read the letter'}, True),
    ('See {this} and {"a": 1}.', {}, True),
    # A broken key takes nothing else with it.
    ('{"doing": 3, "did": "two\\nlines", "next": {"a": {"at": "10:00"}, "b": null, "c": 4, " ": {}}, "mood": "good"}',
     {'did': 'two lines', 'next': {'a': {'at': '10:00'}, 'b': None}}, False),
    ('{"next": ["a list"]}', {}, False),
])
def test_a_slip_is_read_with_good_will(final, facts, prose):
    assert closing_slip.read(final) == closing_slip.Slip(facts, prose)


@pytest.mark.parametrize('final', ['{"a":' * 10_000, '[' * 100_000, '{' * 50_000, '{"doing": "' + 'x' * 1_000_000 + '"}', 'word ' * 200_000])
def test_no_final_message_can_harm_the_end_of_a_turn(final):
    import time

    begun = time.monotonic()
    closing_slip.read(final)
    assert time.monotonic() - begun < 2


@pytest.fixture
def slip(engine, speech_partner, monkeypatch):  # noqa: F811
    """On, for a partner that reads the words. These Sessions have no Bot, so what their prompt says is told here."""
    monkeypatch.setattr(speaking_texts, 'asks_for_a_slip', lambda system: True)
    with engine.begin() as conn:
        turn_speech.set_slip(conn, True)


def _sent(engine, turn_id, *, room):  # noqa: F811
    """What the Turn has said: a word in the chat, or a letter to another Session."""
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, sender_turn_id)"
            " VALUES (?, ?, ?, 'room', 'room', 0, '2026-12-27T00:00:00Z', ?)", ('msg_said' if room else None, SID, SID if room else 'sesk8m4q2p7x', turn_id))


def _inputs(harness):
    return [''.join(getattr(block, 'text', '') for block in message.content) for message in harness.provider.requests[-1].messages
            if type(message).__name__ == 'UserMessage']


ASKED = dict(message_kind='original')
FROM_A_TASK = dict(author='harness', author_name='scheduled', metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'scheduled'}}})


@pytest.mark.parametrize('how,said,final,comes_back', [
    (ASKED, None, 'It is 42.', True),
    (ASKED, None, f'It is 42.\n{SLIP}', True),
    (ASKED, None, SLIP, False),
    (ASKED, None, '', False),
    (ASKED, 'room', 'Answered.', False),
    # Product, 10:18: he asked, the work went to a Session, and he hears nothing of it.
    (ASKED, 'letter', 'I have asked X, back in an hour.', True),
    (FROM_A_TASK, 'letter', 'Handed on.', False),
    (FROM_A_TASK, None, 'Nothing new.', True),
])
async def test_words_that_reached_nobody_come_back_once(engine, slip, tmp_path, published, how, said, final, comes_back):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(final))], [Done(assistant('I said it is 42.'))]], session_id=SID)
    request = harness.request('What is it?', **how)
    tid = _turn(request.context)
    if said:
        _sent(engine, tid, room=said == 'room')
    await harness.agent.handle_message(request)
    assert len(harness.provider.requests) == (2 if comes_back else 1)
    if comes_back:
        assert _inputs(harness)[-1] == unheard_line('main')
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'] and not harness.rows('result') and not harness.rows('notify') and not harness.rows('error')
    # Neither the words nor the line stand in the chat, on the page or in any event.
    assert final not in repr(published) or not final
    assert 'Nobody reads' not in repr(published)


async def test_who_has_not_read_the_words_yet_is_left_alone(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    """A prompt still cached from before asks for no slip, and every silent Turn would end in prose."""
    monkeypatch.undo()
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('Nothing new, so I told nobody.'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Look', **FROM_A_TASK))
    assert len(harness.provider.requests) == 1


@pytest.mark.parametrize('topics', [False, True])
def test_the_words_take_the_place_of_two_sentences_and_change_nothing_else(topics):
    from core.system_prompt_injection import BotPromptInfo, build_system_prompt_blocks

    def blocks(**facts):
        bot = BotPromptInfo(handle='product', display_name='P', session_id='ses_product', **{
            name: '' for name in BotPromptInfo.__dataclass_fields__ if name not in ('handle', 'display_name', 'session_id')})
        return {block.module_id: block.text for block in build_system_prompt_blocks(
            backend='vibey', folder_blocks=[], bot=bot, speaks_by_send=True, topics=topics, **facts)}

    before, after = blocks(), blocks(slip=True)
    assert before.keys() == after.keys()
    changed = {name for name in before if before[name] != after[name]}
    assert changed <= {'base-capabilities-body', 'harness-agents-prompt'} and 'base-capabilities-body' in changed
    body = after['base-capabilities-body']
    assert speaking_texts.asks_for_a_slip(body) and not speaking_texts.asks_for_a_slip(before['base-capabilities-body'])
    assert 'is lost' not in body and '"after": "product/50434"' in body and '{{' not in body
    example = body[body.index('{"doing"'):body.index('\nnext holds')]
    assert set(json.loads(example)) == set(closing_slip.KEYS)


async def test_off_is_nothing(engine, speech_partner, tmp_path):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    assert len(harness.provider.requests) == 1


@pytest.mark.parametrize('continuable', [False, True])
@pytest.mark.parametrize('kind', ['server', 'rate_limit', 'overloaded', 'network', 'overflow', 'authentication', 'quota_exceeded', 'invalid_request'])
async def test_what_becomes_of_that_one_request_is_no_failure(engine, slip, tmp_path, published, continuation_policy, kind, continuable):  # noqa: F811
    """The work was done. No notice, no Retry, no wait for the quota, and never the work a second time."""
    continuation_policy(initial_delay_s=0)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))]] + [
        [ProviderError(kind, 'refused', kind in {'rate_limit', 'overloaded', 'network'}, continuable=continuable)] for _ in range(6)], session_id=SID)
    request = harness.request('What is it?', **ASKED)
    await harness.agent.handle_message(request)
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'], terminal
    assert not harness.rows('notify') and not harness.rows('error') and not harness.rows('result')
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM messages WHERE author_name=?", (closing_slip.NET,)).scalar() == 1
        assert json.loads(message_deliveries.get_turn(conn, _turn(request.context))['terminal_evidence_json'] or '{}').get('speaks_by_send') is True
