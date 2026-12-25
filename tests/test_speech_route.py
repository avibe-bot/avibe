"""Exercise the controller boundary; never run a shell or touch a service."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from core.agent_core.agent.loop import Agent
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import ToolCallBlock
from core.agent_core.tools.base import ToolResult
from core.control_requests import new_request
from core.handlers.cli_requests import handle_control_request
from core.speech import spoken
from core.speech_route import ENV, send_room
from storage import message_deliveries as store, messages_service as messages
from tests.test_agent_messages import _send
from tests.test_partner_speech import _call, _running
from tests.test_partner_topic_talk import accept, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from vibe import ui_server
from vibe.authorization import AuthorizationContext


async def _tool(tid, call, execute, *, marked=True, watch=False, name='bash'):
    async def invoke(fn):
        return await fn()

    agent = SimpleNamespace(session_id=call.session_id, cwd='.', env={ENV: 'inherited'},
                            _ctx=SimpleNamespace(turn_id=tid, cancel=CancelToken()), _speaks_by_send=marked,
                            _scope=SimpleNamespace(call=invoke), _cleanup=AsyncMock())
    block = ToolCallBlock(call.tool_call_id, name, {'command': 'true', 'watch': watch})
    outcome = await Agent._execute(agent, SimpleNamespace(execute=execute), block, call, AsyncMock())
    assert not outcome.is_error


def _request(address, **kwargs):
    args = dict(message='never echoed', address=address, queue=False, no_reply=False)
    return new_request('message.send', {**args, **kwargs})


@pytest.fixture
def speaking(talk, capsys):
    from tests.test_cli_mutation_control_requests import _request as control, _spoken_setting

    controller = SimpleNamespace()

    async def submit(*value, handle='main', caller=None):
        request = control('bot.speaking', ['bot', 'speaking', handle, *value],
                          env={'AVIBE_SESSION_ID': caller} if caller else {})
        response = await handle_control_request(controller, request.to_payload())
        capsys.readouterr()
        return _spoken_setting(SimpleNamespace(**request.arguments), response, capsys)

    yield submit
    if hasattr(controller, 'cli_control_stores'):
        controller.cli_control_stores.close()


@pytest.mark.asyncio
async def test_speaking_refusals_precede_any_change(talk, speaking, monkeypatch):
    from storage import rooms_setting, turn_speech
    from storage.models import agent_sessions

    engine, _, _ = talk
    for caller in ('ses_main', 'ses_research'):
        assert (await speaking(caller=caller))['enabled'] is False
        for value in ('on', 'off'):
            assert (await speaking(value, caller=caller))['code'] == 'partner_caller'
    assert (await speaking('on', handle='missing'))['code'] == 'not_found'
    with engine.begin() as conn:
        rooms_setting.set_topics_enabled(conn, True)
    assert (await speaking('on'))['code'] == 'legacy_topics_enabled'
    with engine.begin() as conn:
        rooms_setting.set_topics_enabled(conn, False)
    assert (await speaking('on'))['changed']
    with monkeypatch.context() as patch:
        patch.setattr(turn_speech, '_ready', lambda: False)
        assert (await speaking())['code'] == 'not_ready'
        assert (await speaking('off'))['changed']
        assert (await speaking('on'))['code'] == 'not_ready'
    assert not (await speaking())['enabled']
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_main').values(agent_backend='codex'))
    assert await speaking('on') == dict(ok=False, code='wrong_backend', backend='codex')


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['disabled', 'removed', 'backend'])
async def test_speaking_can_always_clear_a_retained_mark(talk, partner, speaking, change):
    from storage import turn_speech
    from storage.models import agents

    engine, _, _ = talk
    bot, bots = partner
    assert (await speaking('on', handle=bot.handle))['changed']
    if change == 'removed':
        bots.remove_bot(bot.handle)
    else:
        values = dict(enabled=False) if change == 'disabled' else dict(backend='codex')
        with engine.begin() as conn:
            conn.execute(agents.update().where(agents.c.id == bot.agent.id).values(**values))
    refusal = 'wrong_backend' if change == 'backend' else 'not_found'
    assert (await speaking('on', handle=bot.handle))['code'] == refusal
    assert (await speaking(handle=bot.handle, caller='ses_main'))['enabled']
    assert (await speaking('off', handle=bot.handle))['changed']
    assert not (await speaking(handle=bot.handle))['enabled']
    with engine.connect() as conn:
        assert not turn_speech.in_use(conn)


@pytest.mark.asyncio
async def test_speaking_command_freezes_live_turn_and_rearms_only_after_off(talk, speaking, caplog, published):
    from storage import turn_speech
    from tests.test_partner_topic_talk import main_delivery

    engine, _, _ = talk
    with engine.begin() as conn:
        messages.append(conn, scope_id=None, session_id='ses_main', platform='avibe', author='agent',
                        message_type='result', text='earlier visible answer')
    live = start(engine, [main_delivery(engine)], 'before')
    published.clear()
    with caplog.at_level('INFO', logger='vibe.cli'):
        assert await speaking('on', caller='ses1234567890') == dict(ok=True, enabled=True, changed=True, running=True)
    assert not published
    assert [m for m in caplog.messages if 'bot.speaking partner=' in m] == [
        "bot.speaking partner=main value=on who='ses1234567890'"]
    assert await speaking('on') == dict(ok=True, enabled=True, changed=False, running=True)
    assert await speaking(caller='ses_main') == dict(ok=True, enabled=True, changed=False, running=True)
    with engine.begin() as conn:
        assert accept(conn, live) and not turn_speech.marked(conn, live)
    assert end(engine, live)
    for tid, first in [('one', True), ('two', False), ('three', True)]:
        delivery = main_delivery(engine)
        start(engine, [delivery], tid)
        with engine.begin() as conn:
            assert accept(conn, tid) and turn_speech.marked(conn, tid)
            assert turn_speech.first_input(conn, delivery['id']) is first
        if tid == 'one':
            assert await speaking('on') == dict(ok=True, enabled=True, changed=False, running=False)
        if tid == 'two':
            assert await speaking('off') == dict(ok=True, enabled=False, changed=True, running=True)
            assert await speaking('off') == dict(ok=True, enabled=False, changed=False, running=True)
            assert await speaking() == dict(ok=True, enabled=False, changed=False, running=True)
            with engine.connect() as conn:
                assert turn_speech.marked(conn, tid)
        assert end(engine, tid)
        if tid == 'two':
            assert await speaking('on') == dict(ok=True, enabled=True, changed=True, running=False)
    assert (await speaking())['enabled'] and not (await speaking(handle='research'))['enabled']


@pytest.mark.asyncio
async def test_foreground_shell_only_and_replay_after_expiry(talk, monkeypatch, published):
    engine, _, _ = talk
    tid, topic, question, call = await _call(talk)
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    requests = []

    async def submit(request):
        response = await handle_control_request(SimpleNamespace(config=None), request.to_payload())
        assert 'never echoed' not in json.dumps(response)
        return response['payload']

    async def execute(_, ctx):
        token = ctx.env[ENV]
        params = dict(speech_call=token, operation_key=uuid4().hex)
        req = _request(f"{topic}/{question['number']}", **params)
        assert ENV not in req.caller_env
        first = await submit(req)
        requests.append((req, first, token))
        assert first == dict(ok=True, kind='room', address=topic, number=first['number'])
        assert (await submit(_request('main', **params)))['code'] == 'room_unavailable'
        assert (await submit(_request('main', speech_call=token, operation_key=uuid4().hex)))['ok']
        for address, queue, code in [('main', True, 'room_when'), ('main/0', False, 'room_wrong_answer'),
                                     ('main', False, 'room_background')]:
            changed = token + ' ' if code == 'room_background' else token
            refusal = await submit(_request(address, queue=queue, speech_call=changed, operation_key=uuid4().hex))
            assert refusal['code'] == code
        return ToolResult(())

    denied = dict(ok=False, code='room_background', handle='main')
    assert await submit(_request('main')) == denied
    with _running(tid, call):
        await _tool(tid, call, execute)
        req, first, token = requests[0]
        assert await submit(req) == first
        assert await submit(_request('main', speech_call=token, operation_key=uuid4().hex)) == denied
    with engine.connect() as conn:
        assert [s.destination for s in spoken(conn, tid)] == [topic, 'ses_main']
    assert end(engine, tid)
    assert await submit(req) == first
    assert await submit(_request('main', speech_call=token, operation_key=uuid4().hex)) == dict(
        ok=False, code='room_no_live_turn', handle='main')


@pytest.mark.asyncio
async def test_lost_topic_binding_is_a_definitive_refusal(talk, monkeypatch):
    from core import speech
    from core.im_reply import Refused

    tid, topic, _, call = await _call(talk)
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')

    def unbound(*args, **kwargs):
        raise Refused('not_bound')

    monkeypatch.setattr(speech, '_topic', unbound)

    async def execute(_, ctx):
        request = _request(topic, speech_call=ctx.env[ENV], operation_key=uuid4().hex)
        result = await handle_control_request(SimpleNamespace(), request.to_payload())
        assert result['execution'] == 'completed'
        assert result['payload'] == dict(ok=False, code='room_not_found', address=topic)
        return ToolResult(())

    with _running(tid, call):
        await _tool(tid, call, execute)


@pytest.mark.asyncio
async def test_unmarked_self_send_keeps_normal_admission_and_no_call_leaks(talk, monkeypatch):
    tid, _, _, call = await _call(talk, marked=False)
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    assert send_room(None, _request('main')) is None
    seen = []

    async def execute(_, ctx):
        seen.append(ctx.env.get(ENV))
        return ToolResult(())

    await _tool(tid, call, execute, marked=False)
    await _tool(tid, call, execute, watch=True)
    await _tool(tid, call, execute, name='read')
    assert seen == [None, '', None]


@pytest.mark.asyncio
async def test_letter_stamp_is_atomic_and_does_not_follow_the_next_invocation(talk):
    from storage.agent_messages import speech_call

    engine, _, _ = talk
    tid, _, _, call = await _call(talk)
    parent = _send(engine, 'in', sender='sesbob', receiver='ses_main')

    async def execute(_, ctx):
        token = speech_call.set(ctx.env[ENV])
        try:
            _send(engine, 'out', sender='ses_main', answers=parent)
        finally:
            speech_call.reset(token)
        return ToolResult(())

    with _running(tid, call):
        await _tool(tid, call, execute)
    _send(engine, 'other', sender='ses_main')
    with engine.connect() as conn:
        word, = spoken(conn, tid)
        assert (word.destination, word.answers) == ('sesbob', parent)


@pytest.mark.asyncio
async def test_later_is_for_letters_only_and_shares_the_same_stamp(talk, monkeypatch):
    from storage.agent_mailbox import keep_message
    from storage.agent_messages import speech_call

    engine, _, _ = talk
    tid, _, _, call = await _call(talk)
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')

    async def execute(_, ctx):
        request = new_request('message.send', dict(address='main', message='x', later=True, no_reply=True,
                                                    speech_call=ctx.env[ENV], operation_key=uuid4().hex))
        result = await handle_control_request(SimpleNamespace(), request.to_payload())
        assert result['payload']['code'] == 'room_when'
        token = speech_call.set(ctx.env[ENV])
        try:
            with engine.begin() as conn:
                kept = keep_message(conn, 'ses_main', 'ses_research', 'for later')
                word, = spoken(conn, tid)
                assert word.destination == 'ses_research' and word.number == kept['number']
        finally:
            speech_call.reset(token)
        return ToolResult(())

    with _running(tid, call):
        await _tool(tid, call, execute)


@pytest.mark.parametrize('marked', [True, False])
def test_partner_keeps_accepted_watch_words_across_handoffs(talk, marked):
    from core.session_handoff import build_backend_handoff, build_fork_summary_handoff, recent_session_transcript

    engine, _, _ = talk
    sid, needle = 'ses_main', 'LETTER_WORDS please check the release'
    with engine.begin() as conn:
        row = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=sid, priority='p3',
            state='queued', snapshot=store.message_snapshot(scope_id=None, session_id=sid, platform='avibe',
                author='harness', source='harness', message_type='harness', text=needle,
                native_message_id='watch:def1:run1'), dispatch_text=needle)
    tid = start(engine, [row])
    with engine.begin() as conn:
        assert accept(conn, tid)
        if marked:
            conn.exec_driver_sql('UPDATE session_turns SET terminal_evidence_json=? WHERE id=?',
                                 ('{"speaks_by_send":true}', tid))
    assert end(engine, tid, text='')
    with engine.connect() as conn:
        handoff = {'id': 'h1', 'from_backend': 'vibey', 'at': '2026-12-25T10:00:00Z'}
        assert needle in build_backend_handoff(conn, sid, handoff, to_backend='codex')
        assert needle in build_fork_summary_handoff(conn, sid, backend='codex')
        page = messages.list_session_messages(conn, session_id=sid, tail=True)
        assert (needle in json.dumps(page)) is not marked
    assert needle in recent_session_transcript(sid)


@pytest.mark.parametrize('role,source', [('member', 'email'), ('viewer', 'email'),
                                        ('owner', 'organization_group'), ('owner', 'owner')])
@pytest.mark.parametrize('marked', [True, False])
def test_trigger_projection_in_history_events_and_both_searches(talk, role, source, marked):
    engine, _, _ = talk
    sid, needle = 'ses_main', 'sensitive-trigger-words'
    with engine.begin() as conn:
        row = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=sid,
            priority='p3', state='queued', snapshot=store.message_snapshot(scope_id=None, session_id=sid,
            platform='avibe', author='harness', source='harness', message_type='harness', text=needle,
            native_message_id='watch:private-definition:run'), dispatch_text=needle)
    tid = start(engine, [row])
    context = AuthorizationContext(instance_role=role, is_remote=True, subject=role, instance_access_source=source)
    visible = not marked or source == 'owner'
    with engine.begin() as conn:
        accept(conn, tid)
        if marked:
            conn.exec_driver_sql('UPDATE session_turns SET terminal_evidence_json=? WHERE id=?',
                                 ('{"speaks_by_send":true}', tid))
        raw = messages.get_message(conn, row['id'])
        assert raw['text'] == needle
        page = messages.list_session_messages(conn, session_id=sid, tail=True, authorization_context=context)
        assert (needle in json.dumps(page)) is visible
        assert page['messages'][-1]['author_name'] == 'watch'
        assert messages.find_in_session(conn, session_id=sid, query=needle, authorization_context=context)['total'] == int(visible)
        assert messages.search_messages(conn, query=needle, authorization_context=context,
                                        include_visible_bots=True)['total'] == int(visible)
    for event in ('message.new', 'message.updated'):
        payload = json.dumps({'type': event, 'data': raw})
        result = ui_server._workbench_event_payload_for_context(context, event, payload)
        assert (needle in result) is visible
        assert ('private-definition' in result) is visible
