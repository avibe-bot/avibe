"""What a partner says at the end of a Turn, after it has already sent a first word into the only topic of that Turn."""
import pytest

from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.ai import hosted
from core.agent_core.messages import AssistantMessage, HostedSummary, TextBlock, ToolCallBlock
from modules.agents.base import AgentRequest
from storage import message_deliveries as store
from tests.agent_core.fakes import assistant
from tests.test_partner_topic_talk import (  # noqa: F401
    _Harness, _as_agent, _context, accept, consume_topic, create, end, history, main_delivery, management_http, partner,
    published, reply, send, start, status, talk,
)

ROOM = 'avibe::channel::'
RESULT = 'The build failed on Windows: the icon is missing.'


def say(sid, words, cid='r'):
    return ToolCallBlock(cid, 'reply', {'room': ROOM + sid, 'text': words})


def tool(cid='t'):
    return ToolCallBlock(cid, 'echo', {'text': 'x'})


def search(provider, *, before=None, after=None):
    """A native search is stored in the response itself, not as a local tool call."""
    source = 'src_testsrc1'
    if provider == 'anthropic':
        block = hosted.anthropic_hosted_block(
            {'type': 'server_tool_use', 'name': 'web_search', 'id': 's', 'input': {'query': 'icons'}},
            {'type': 'web_search_tool_result', 'tool_use_id': 's', 'content': []}, source_id=source)
    elif provider == 'google':
        block = hosted.google_hosted_block({'toolCall': {'args': {'queries': ['icons']}}}, {'toolResponse': {}},
                                           source_id=source, call_id='s')
    else:
        item = ({'type': 'custom_tool_call', 'name': 'x_user_search', 'arguments': '{"query":"icons"}'}
                if provider == 'xai' else {'type': 'web_search_call', 'status': 'completed'})
        block = hosted.responses_hosted_block(item, source_id=source, call_id='s')
    calls = tuple(step for step in (before, block, after) if step)
    content = calls if before or after else (*calls, TextBlock(text=RESULT))
    return Done(AssistantMessage(content, assistant().origin, 'tool_use' if before or after else 'stop',
                                 hosted_summary=HostedSummary()))


async def run(talk, partner, tmp_path, scripts, *, outcome='completed'):
    """The real loop, from his message in one topic to the settled Turn. Scripts are lists of calls, a final text or an error."""
    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner)
    send(owner, sid)
    delivery, = wakes
    tid = start(engine, wakes)
    made = []
    for step in scripts(sid):
        made.append([step if isinstance(step, (Done, ProviderError)) else Done(
            assistant(step) if isinstance(step, str) else assistant('narration', calls=tuple(step)))])
    h = _Harness(engine, tmp_path, 'avibe', made, session_id=bot.session_id)
    h.controller.vibe_agent_store = bots.store
    context = _context('avibe', bot.session_id, turn_id=tid, delivery_id=delivery['id'])
    context.platform_specific.update(store.scheduled_delivery_provenance(store.delivery_payload(delivery))['platform_specific'])
    body = delivery['dispatch_text']
    await h.agent.handle_message(_as_agent(AgentRequest(
        context=context, message=body, user_message=body, working_path=str(bot.directory), base_session_id=bot.session_id,
        composite_session_id=bot.session_id, session_key='avibe::' + bot.session_id, vibe_agent_model='test-model'), bot.agent))
    from storage.background import run_update_event_transaction

    evidence = h.controller.terminal_evidence[-1] if h.controller.terminal_evidence else {}
    with run_update_event_transaction(engine) as conn:
        assert store.terminalize_turn(conn, tid, outcome=outcome, settled_by='done', evidence_kind='result', evidence=evidence)['changed']
    assert not end(engine, tid)
    assert status(owner, sid) == 'idle'
    return sid, tid, history(engine, sid)[1:]


@pytest.mark.asyncio
@pytest.mark.parametrize('case,scripts,shown', [
    ('first word, work, result', lambda s: [[say(s, 'I am looking')], [tool()], RESULT], [('result', 'I am looking'), ('result', RESULT)]),
    ('first word beside the work', lambda s: [[say(s, 'I am looking'), tool()], RESULT], [('result', 'I am looking'), ('result', RESULT)]),
    ('answer, then a closing remark', lambda s: [[tool()], [say(s, RESULT)], 'Answered in the topic.'], [('result', RESULT)]),
    ('answer, then the same again', lambda s: [[tool()], [say(s, RESULT)], RESULT], [('result', RESULT)]),
    ('first word, work, silent', lambda s: [[say(s, 'I am looking')], [tool()], '<silent>done</silent>'], [('result', 'I am looking')]),
    *[(f'first word, {provider} search with result', lambda s, p=provider: [[say(s, 'I am looking')], search(p)],
       [('result', 'I am looking'), ('result', RESULT)]) for provider in ('anthropic', 'openai', 'google', 'xai')],
    ('first word before search', lambda s: [search('anthropic', before=say(s, 'I am looking')), RESULT],
     [('result', 'I am looking'), ('result', RESULT)]),
    ('search then answer', lambda s: [search('anthropic', after=say(s, RESULT)), 'Answered in the topic.'], [('result', RESULT)]),
    ('no first word', lambda s: [[tool()], RESULT], [('result', RESULT)]),
])
async def test_last_words(talk, partner, management_http, tmp_path, published, case, scripts, shown):
    sid, _, seen = await run(talk, partner, tmp_path, scripts)
    assert seen == shown
    main = management_http('member')('GET', f'/api/sessions/{partner[0].session_id}/messages')
    assert main.status_code == 200 and main.get_json()['messages'] == []
    if case.startswith('first word') and len(shown) == 2:
        assert [r['text'] for e, r in published if e == 'message.new' and r.get('session_id') == sid and r['author'] == 'agent'] == [
            text for _, text in shown]


@pytest.mark.asyncio
@pytest.mark.parametrize('worked', [True, False])
async def test_a_failure_after_the_first_word_is_told(talk, partner, tmp_path, published, worked, monkeypatch):
    # His own language, although the question that carried it has been struck off by the first word.
    from core import partner_topics
    real = partner_topics.send
    monkeypatch.setattr(partner_topics, 'send', lambda *a: real(*a[:-1], 'zh'))
    failure = ProviderError('invalid_request', 'private provider failure', False)
    _, _, seen = await run(talk, partner, tmp_path, lambda s: [[say(s, 'I am looking')], *([[tool()]] if worked else []), failure],
                           outcome='failed')
    assert seen[0] == ('result', 'I am looking') and [kind for kind, _ in seen[1:]] == (['error'] if worked else [])
    assert 'private provider failure' not in str(seen)
    if worked:
        assert any('\u4e00' <= ch <= '\u9fff' for ch in seen[1][1]), seen


@pytest.mark.asyncio
async def test_two_rooms_keep_todays_rule(talk):
    engine, owner, wakes = talk
    one, two = create(owner, 'main'), create(owner, 'main')
    for sid in (one, two):
        send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    assert (await reply(engine, ROOM + one, 'I am looking', turn=tid))['ok']
    assert end(engine, tid, text=RESULT)
    assert history(engine, one)[1:] == [('result', 'I am looking')] and history(engine, two)[1:] == [('result', RESULT)]


@pytest.mark.asyncio
async def test_the_main_chat_in_the_same_turn_keeps_the_last_word(talk):
    from storage.background import run_update_event_transaction

    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    assert (await reply(engine, ROOM + sid, 'I am looking', turn=tid, blob=True))['ok']
    direct = main_delivery(engine)
    with run_update_event_transaction(engine) as conn:
        assert store.open_steer_attempt(conn, direct['id'], expected_version=direct['version'], turn_id=tid,
                                        attempt_id='steer', expected_native_turn_id='native')
        assert store.materialize_acceptance(conn, delivery_id=direct['id'], expected_attempt_id='steer', turn_id=tid,
                                            evidence={'kind': 'accepted'})
    assert end(engine, tid, text=RESULT)
    assert history(engine, sid)[1:] == [('result', 'I am looking')]


@pytest.mark.asyncio
async def test_the_question_whether_it_worked_on_reads_the_turn_not_the_history(talk, partner, tmp_path, published):
    from sqlalchemy import event

    from core import partner_topics

    seen = []
    engine = talk[0]
    _, tid, _ = await run(talk, partner, tmp_path, lambda s: [[say(s, 'I am looking')], [tool()], RESULT])

    def capture(_conn, _cursor, sql, params, _context, _many):
        seen.append((sql, params))

    with engine.connect() as conn:
        turn = store.get_turn(conn, tid)
        event.listen(engine, 'before_cursor_execute', capture)
        try:
            assert partner_topics._worked_on(conn, turn)
        finally:
            event.remove(engine, 'before_cursor_execute', capture)
        sql, params = next(x for x in seen if 'context_seq DESC' in x[0])
        plan = str(conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params).all())
    assert 'ix_messages_turn_id' in plan and len(seen) <= 4, (plan, len(seen))
