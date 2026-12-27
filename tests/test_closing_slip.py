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
from core.agent_core.messages import ToolCallBlock
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import (  # noqa: F401
    _Harness, _turn, continuation_policy, engine, published, session, speech_partner,
)

SID = 'ses_main'
SLIP = '{"doing": "the quote", "did": "read the letter"}'


DOING = {'doing': 'the quote', 'did': 'read the letter'}


@pytest.mark.parametrize('said,facts,prose', [
    ('', {}, ''), ('  \n', {}, ''), ('{}', {}, ''), (SLIP, DOING, ''), (f'```json\n{SLIP}\n```', DOING, ''),
    ('Answered.', {}, 'Answered.'), ('["a", "list"]', {}, '["a", "list"]'), ('See {this} and {"a": 1}.', {}, 'See {this} and {"a": 1}.'),
    (f'It is done.\n\n{SLIP}', DOING, 'It is done.'), (f'{SLIP}\nAnything else?', DOING, 'Anything else?'),
    (f'Done.\n```json\n{SLIP}\n```\nBye.', DOING, 'Done.\nBye.'),
    # Two in one text: the later key counts, of the plans each for itself.
    ('{"doing": "a", "next": {"x": null, "y": {"at": "1"}}}\n{"doing": "b", "next": {"y": {"at": "2"}}}',
     {'doing': 'b', 'next': {'x': None, 'y': {'at': '2'}}}, ''),
    # Cut off: nobody is shown a half, and none is taken.
    ('{"doing": ', {}, ''), ('Sent.\n{"doing": "the quo', {}, 'Sent.'), ('Sent.\n```json\n{"next": {"a": {"at":', {}, 'Sent.'),
    # A broken key takes nothing else with it.
    ('{"doing": 3, "did": "two\\nlines", "next": {"a": {"at": "10:00"}, "b": null, "c": 4, " ": {}}, "mood": "good"}',
     {'did': 'two lines', 'next': {'a': {'at': '10:00'}, 'b': None}}, ''),
    ('{"next": ["a list"]}', {}, ''),
])
def test_a_text_is_parted_into_its_slip_and_its_words(said, facts, prose):
    assert closing_slip.read(said) == closing_slip.Slip(facts, prose)


@pytest.mark.parametrize('final', ['{"a":' * 10_000, '[' * 100_000, '{' * 50_000, '{"doing": "' + 'x' * 1_000_000 + '"}', 'word ' * 200_000])
def test_no_final_message_can_harm_the_end_of_a_turn(final):
    import time

    begun = time.monotonic()
    closing_slip.read(final)
    assert time.monotonic() - begun < 2


@pytest.fixture
def slip(engine, speech_partner, monkeypatch):  # noqa: F811
    from core.services import who

    monkeypatch.setattr(who, 'hidden_bot_session_ids', lambda *_, **__: set())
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


async def test_what_it_has_in_hand_and_what_it_did_are_kept_once(engine, slip, tmp_path):  # noqa: F811
    long = 'x' * 500
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(json.dumps({'doing': f'the\nquote {long}', 'did': 'read it'})))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    [final] = harness.rows('assistant')
    with engine.begin() as conn:
        line = conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar()
        assert line.startswith('the quote xxx') and line.endswith('…') and len(line) == 280
        assert json.loads(final['metadata_json'])[closing_slip.TAKEN] == {'did': 'read it'} and final['content_text'] == ''
        # A Turn that ends a second time after a restart does not take it again.
        from datetime import datetime, timezone
        assert not closing_slip.take(conn, SID, final['id'], {'doing': 'something else'}, datetime.now(timezone.utc))
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == line


def _steps(harness):
    return [row['content_text'] for row in harness.rows('assistant')]


@pytest.mark.parametrize('last', ['', '{"did": "all of it"}'])
async def test_a_slip_beside_a_command_is_no_step_and_is_not_lost(engine, slip, tmp_path, published, last):  # noqa: F811
    """A model often writes it next to its last command, and ends with nothing."""
    harness = _Harness(engine, tmp_path, 'avibe', [
        [Done(assistant('I look first.\n{"doing": "the quote", "next": {"a": {"at": "1"}}}', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)))],
        [Done(assistant('{"doing": "the letter", "next": {"a": {"at": "2"}, "b": null}}', calls=(ToolCallBlock('c2', 'read', {'path': '/nowhere'}),)))],
        [Done(assistant(last))]], session_id=SID)
    request = harness.request('Go on', **FROM_A_TASK)
    await harness.agent.handle_message(request)
    assert _steps(harness) == ['I look first.', '', '']
    assert '"doing"' not in repr(published) and 'the quote' not in repr(published)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == 'the letter'
        facts = closing_slip.of_turn(conn, SID, _turn(request.context))
    assert facts['next'] == {'a': {'at': '2'}, 'b': None} and facts.get('did') == ('all of it' if last else None)


async def test_a_slip_beside_prose_still_counts(engine, slip, tmp_path):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(f'It is 42.\n{SLIP}'))], [Done(assistant('{"did": "told him"}'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == 'the quote'
    assert [json.loads(row['metadata_json']).get(closing_slip.TAKEN) for row in harness.rows('assistant')].count({'did': 'told him'}) == 1


@pytest.mark.parametrize('broken', ['take', 'read', 'reached_nobody'])
async def test_a_fault_of_ours_never_costs_the_turn_its_end(engine, slip, tmp_path, monkeypatch, broken):  # noqa: F811
    def fault(*args, **kwargs):
        raise OSError(28, 'No space left on device')

    monkeypatch.setattr(closing_slip, broken, fault)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(SLIP if broken == 'take' else 'It is 42.'))], [Done(assistant(''))]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'] and not harness.rows('notify') and not harness.rows('error')


async def test_what_was_not_kept_is_told_once(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    from modules.agents.vibey.agent import VibeyAgent

    monkeypatch.setattr(VibeyAgent, '_keep_plans', lambda self, run, plans: ['Your plan "a" was not kept: its time has passed.'])
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('{"next": {"a": {"at": "1", "message": "x"}}}'))], [Done(assistant(''))]], session_id=SID)
    first = harness.request('Go on', **FROM_A_TASK)
    await harness.agent.handle_message(first)
    with engine.connect() as conn:
        assert closing_slip.untold(conn, SID, 'turn_next') == ['Your plan "a" was not kept: its time has passed.']
        assert closing_slip.untold(conn, SID, _turn(first.context)) == []
    await harness.agent.handle_message(harness.request('And now?', **FROM_A_TASK))
    with engine.connect() as conn:
        assert closing_slip.untold(conn, SID, 'turn_after_that') == []


def test_the_internal_door(engine, speech_partner):  # noqa: F811
    from types import SimpleNamespace

    from vibe.cli import _bot_speaking_operation

    def door(value=None, caller=None):
        invocation = SimpleNamespace(caller_env={'AVIBE_SESSION_ID': caller} if caller else {}, stores=SimpleNamespace(session_engine=engine))
        answer = _bot_speaking_operation(SimpleNamespace(handle='+slip', value=value), invocation)
        return answer.get('code') or (answer['enabled'], answer['changed'])

    assert door() == (False, False) and door('on') == (True, True) and door('on') == (True, False) and door() == (True, False)
    assert door('off', caller=SID) == 'partner_caller' and door('off') == (False, True)
