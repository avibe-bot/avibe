"""The provider of a model breaks an answer off for safety, from the bytes of Google's answer on.

Whoever sent the work reads a reason and what to do. Work that no person wrote in goes on by itself first, once.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from core import closing_slip
from core.agent_core.ai.google import GoogleAdapter
from core.speaking_texts import BROKEN_OFF_LINE
from storage import message_deliveries, turn_speech
from storage.agent_transcript import last_response
from tests.agent_core.fakes import FakeTool
from tests.test_closing_slip import SID, _in_a_room, _sent
from tests.test_vibey_agent import _Harness, _turn, engine, published, session, speech_partner  # noqa: F401
from vibe.i18n import t as i18n_t

FILTERED = "This request was blocked by Gemini's filters."
IN_THE_CHAT = 'The model stopped this reply for safety reasons.'
FOR_THE_SENDER = 'The model stopped this answer for safety reasons. Send another message to go on, or give it to another model.'


def _from(kind, **spec):
    return dict(author='harness', author_name=kind, metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': kind, **spec}}})


LETTER = _from('agent_run', source_kind='agent', source_actor='sesk8m4q2p7x', task_execution_id='run_1')
HIS = dict(message_kind='original')


def _answer(*parts, finish, message=None):
    candidate = {'content': {'role': 'model', 'parts': list(parts)}, 'finishReason': finish, **({'finishMessage': message} if message else {})}
    return f'data: {json.dumps({"candidates": [candidate]})}\r\n\r\n'


CALL = _answer({'functionCall': {'name': 'echo', 'args': {}}}, finish='STOP')
SAFETY = _answer(finish='SAFETY', message=FILTERED)
DONE = _answer({'text': 'Done.'}, finish='STOP')


class _Google:
    """Google's side of the wire: an answer for each request, and what it was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []
        self.waits, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self, request):
        self.asked.append(json.loads(request.content))
        answer = self.answers.pop(0)
        if answer is None:
            self.waits.set()
            await self.go.wait()
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=answer or DONE)

    def lines(self, number=-1):
        return json.dumps(self.asked[number], ensure_ascii=False).count(BROKEN_OFF_LINE)


@pytest.fixture
def world(engine, speech_partner, tmp_path):  # noqa: F811
    def begin(*answers, language='en'):
        google, tool = _Google(*answers), FakeTool('echo')
        adapter = GoogleAdapter(httpx.AsyncClient(transport=httpx.MockTransport(google)))
        harness = _Harness(engine, tmp_path, 'avibe', [], tools=[tool], session_id=SID, language=language, providers=lambda protocol: adapter)
        harness.controller.hub_protocol = 'google'
        return harness, google, tool

    return begin


def _failed(harness):
    """What the sender reads, None where the work was done. An error without a reason is a fault."""
    [terminal], [reason] = harness.controller.terminals, harness.controller.terminal_errors
    assert bool(reason) is terminal['is_error']
    return reason


@pytest.mark.parametrize('way', ['by_send', 'final'])
@pytest.mark.parametrize('how', [LETTER, _from('scheduled'), _from('watch')], ids=['letter', 'task', 'watch'])
async def test_work_somebody_sent_goes_on_once_by_itself(engine, world, published, caplog, monkeypatch, how, way):  # noqa: F811
    if way == 'final':
        monkeypatch.setattr(turn_speech, 'snapshot', lambda *_, **__: '{}')
    harness, google, tool = world(CALL, SAFETY, DONE)
    await harness.agent.handle_message(harness.request('Test the keys', **how))
    assert _failed(harness) is None and not harness.rows('notify') and not harness.rows('error')
    assert [google.lines(number) for number in range(len(google.asked))] == [0, 0, 1] and len(tool.calls) == 1
    # It is new input behind all that was there, and nothing that was asked is changed.
    before, after = ([{key: value for key, value in part.items() if key != 'thoughtSignature'} for content in google.asked[number]['contents']
                      for part in content['parts']] for number in (1, 2))
    assert after == [*before, {'text': BROKEN_OFF_LINE}]
    # The line stands in no chat, and the log keeps what Google said.
    assert BROKEN_OFF_LINE not in repr(published)
    assert f'Gemini finished with SAFETY: {FILTERED}' in caplog.text


@pytest.mark.parametrize('language', ['en', 'zh'])
async def test_a_second_time_it_stands_and_the_sender_reads_why(world, caplog, language):
    harness, google, tool = world(CALL, SAFETY, _answer(finish='PROHIBITED_CONTENT'), language=language)
    await harness.agent.handle_message(harness.request('Test the keys', **LETTER))
    assert len(google.asked) == 3 and len(tool.calls) == 1
    assert _failed(harness) == i18n_t('vibeyAgent.error.safetyForSender', language)
    if language == 'en':
        assert _failed(harness) == FOR_THE_SENDER
    [failure] = [record.getMessage() for record in caplog.records if 'Vibey run failed' in record.getMessage()]
    assert 'kind=safety' in failure and 'diagnostic=Gemini finished with PROHIBITED_CONTENT' in failure


@pytest.mark.parametrize('how,joins', [(HIS, None), (_in_a_room('member'), None), (_in_a_room('admin'), None), (LETTER, HIS)],
                         ids=['his', 'a member of a room', 'an administrator there', 'he joined the work'])
async def test_a_person_sees_the_line_and_decides(world, how, joins):
    from tests.test_closing_slip import _joins

    harness, google, _ = world(None if joins else SAFETY, *([SAFETY] if joins else []))
    request = harness.request('Test the keys', **how)
    running = asyncio.create_task(harness.agent.handle_message(request))
    if joins:
        await asyncio.wait_for(google.waits.wait(), 10)
        await _joins(harness, request, 'And the doors', **joins)
        google.go.set()
    await asyncio.wait_for(running, 20)
    assert not google.answers and not any(google.lines(number) for number in range(len(google.asked)))
    assert _failed(harness) == FOR_THE_SENDER
    if how is HIS:
        [notice] = harness.rows('notify')
        assert notice['content_text'] == f'❌ {IN_THE_CHAT}'


def _merged():
    """A batch that a letter leads: who else is in it stands only among its sources."""
    how = _from('agent_run', source_kind='agent', source_actor='sesk8m4q2p7x')
    how['metadata']['merged_harness_sources'] = [{'task_trigger_kind': 'agent_run'}, _in_a_room('member')['metadata']['scheduled_provenance']['platform_specific']]
    return how


@pytest.mark.parametrize('behind', ['merged', 'the Turn before'])
async def test_a_person_counts_wherever_he_wrote_in_this_work(world, behind):
    harness, google, _ = world(*([DONE] if behind != 'merged' else []), SAFETY)
    how = _merged()
    if behind != 'merged':
        first = harness.request('Test the keys', **_in_a_room('member'))
        await harness.agent.handle_message(first)
        harness.controller.terminals.clear(), harness.controller.terminal_errors.clear()
        how = dict(author='harness', author_name='failure_continuation', metadata={
            message_deliveries.VIBEY_RESUME_METADATA_KEY: True, message_deliveries.VIBEY_SOURCE_TURN_METADATA_KEY: _turn(first.context)})
    await harness.agent.handle_message(harness.request('Test the keys', **how))
    assert not google.answers and google.lines() == 0 and _failed(harness) == FOR_THE_SENDER


@pytest.mark.parametrize('seen', ['a word', 'a letter', 'half a text', 'a text before'])
async def test_where_something_was_seen_the_line_would_not_be_true(engine, world, monkeypatch, seen):  # noqa: F811
    answers = {'half a text': [_answer({'text': 'The keys are'}, finish='SAFETY')],
               'a text before': [_answer({'text': 'I look.'}, {'functionCall': {'name': 'echo', 'args': {}}}, finish='STOP'), SAFETY]}.get(seen, [SAFETY])
    if len(answers) > 1 or 'half' in seen:
        monkeypatch.setattr(turn_speech, 'snapshot', lambda *_, **__: '{}')
    harness, google, _ = world(*answers)
    request = harness.request('Test the keys', **LETTER)
    if seen in ('a word', 'a letter'):
        _sent(engine, _turn(request.context), room=seen == 'a word')
    await harness.agent.handle_message(request)
    assert len(google.asked) == len(answers)
    if seen == 'half a text':  # Where the final message is read, half a one is the answer, as before.
        assert _failed(harness) is None and [row['content_text'] for row in harness.rows('result')] == ['The keys are']
    else:
        assert _failed(harness) == FOR_THE_SENDER


async def test_half_a_text_that_nobody_reads_was_not_seen(world):
    """A Session that speaks by command shows no final message, so no half of one either."""
    harness, google, _ = world(_answer({'text': 'The keys are'}, finish='SAFETY'), DONE)
    await harness.agent.handle_message(harness.request('Test the keys', **LETTER))
    assert google.lines() == 1 and _failed(harness) is None


@pytest.mark.parametrize('when', ['while the line is written', 'while it is asked'])
async def test_a_stop_wins(world, monkeypatch, when):
    harness, google, _ = world(SAFETY, None)
    request = harness.request('Test the keys', **LETTER)
    real = closing_slip.broken_off
    loop = asyncio.get_running_loop()

    def stopped_meanwhile(*args, **how):
        asyncio.run_coroutine_threadsafe(harness.agent.handle_stop(request), loop).result(5)
        return real(*args, **how)

    if when == 'while the line is written':
        monkeypatch.setattr(closing_slip, 'broken_off', stopped_meanwhile)
    running = asyncio.create_task(harness.agent.handle_message(request))
    if when == 'while it is asked':
        await asyncio.wait_for(google.waits.wait(), 10)
        assert await harness.agent.handle_stop(request)
    await asyncio.wait_for(running, 20)
    assert len(google.asked) == (1 if when == 'while the line is written' else 2)
    [terminal] = harness.controller.terminals
    assert (terminal['settled_by'], _failed(harness)) == ('stopped', None)


async def _another_process(engine, harness, request, running):  # noqa: F811
    from core.restart_resume import restart_resume_plan

    tid = _turn(request.context)
    harness.controller.shutdown_requested = True
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    harness.controller.shutdown_requested = False
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, tid)
        assert restart_resume_plan(conn, turn) == 'rerun'
        assert message_deliveries.rotate_restart_generation(
            conn, tid, expected_version=int(turn['version']), streak=1, response_seq=last_response(conn, SID).context_seq)
    harness.new_agent()
    request.context.platform_specific.update({'vibey_resume': True, 'vibey_source_turn_id': tid})
    await asyncio.wait_for(harness.agent.handle_message(request), 20)


@pytest.mark.parametrize('then', [DONE, SAFETY], ids=['an answer', 'safety again'])
async def test_a_restart_does_not_ask_a_second_time(engine, world, then):  # noqa: F811
    """The process dies while the line is asked: the Turn goes on from its record, and the line is in it."""
    harness, google, tool = world(CALL, SAFETY, None, then)
    request = harness.request('Test the keys', **LETTER)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(google.waits.wait(), 10)
    await _another_process(engine, harness, request, running)
    assert len(google.asked) == 4 and google.lines() == 1 and len(tool.calls) == 1
    assert _failed(harness) == (None if then is DONE else FOR_THE_SENDER)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT count(*) FROM messages WHERE author_name = ?', (closing_slip.BROKEN_OFF,)).scalar() == 1


@pytest.mark.parametrize('way', ['by_send', 'final'])
async def test_a_restart_between_the_answer_and_the_line_is_no_silence(engine, world, monkeypatch, way):  # noqa: F811
    """The answer is in the record and the line behind it is not: the work was not done, and the sender reads so."""
    if way == 'final':
        monkeypatch.setattr(turn_speech, 'snapshot', lambda *_, **__: '{}')
    harness, google, _ = world(CALL, SAFETY)
    request = harness.request('Test the keys', **LETTER)
    consume, died = harness.agent.store.consume_input, asyncio.Event()

    async def dies(session_id, message_id, message):
        if BROKEN_OFF_LINE not in repr(message):
            return await consume(session_id, message_id, message)
        harness.controller.shutdown_requested = True
        died.set()
        raise OSError('the process is gone')

    monkeypatch.setattr(harness.agent.store, 'consume_input', dies)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(died.wait(), 10)
    await asyncio.sleep(0.1)
    await _another_process(engine, harness, request, running)
    assert len(google.asked) == 2 and _failed(harness) == FOR_THE_SENDER
    if way == 'final':
        assert [row['content_text'] for row in harness.rows('error')] == [IN_THE_CHAT]


async def test_a_text_from_before_a_restart_was_seen_too(engine, world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(turn_speech, 'snapshot', lambda *_, **__: '{}')
    harness, google, _ = world(_answer({'text': 'I look.'}, {'functionCall': {'name': 'echo', 'args': {}}}, finish='STOP'), None, SAFETY)
    request = harness.request('Test the keys', **LETTER)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(google.waits.wait(), 10)
    await _another_process(engine, harness, request, running)
    assert len(google.asked) == 3 and google.lines() == 0 and _failed(harness) == FOR_THE_SENDER


@pytest.mark.parametrize('finish,kind', [('SAFETY', 'safetyForSender'), ('MAX_TOKENS', 'outputLimit')])
async def test_a_restart_behind_the_final_keeps_the_reason(engine, world, finish, kind):  # noqa: F811
    """The answer is in the record, and the error of the run that wrote it is not: the sender read "completed"."""
    harness, google, _ = world(_answer({'text': 'The keys'}, finish=finish))
    request = harness.request('Test the keys', **LETTER)
    _sent(engine, _turn(request.context), room=False)
    stands = asyncio.Event()

    async def dies(run):
        stands.set()
        await asyncio.Event().wait()

    harness.agent._settle = dies
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(stands.wait(), 10)
    await _another_process(engine, harness, request, running)
    assert len(google.asked) == 1 and _failed(harness) == i18n_t(f'vibeyAgent.error.{kind}', 'en')


async def test_the_output_limit_is_not_asked_again(world):
    harness, google, _ = world(_answer({'text': 'The keys'}, finish='MAX_TOKENS'))
    await harness.agent.handle_message(harness.request('Test the keys', **LETTER))
    assert len(google.asked) == 1 and _failed(harness) == i18n_t('vibeyAgent.error.outputLimit', 'en')
