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
from core.speech_route import ENV, release_shell, send_room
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
                            _ctx=SimpleNamespace(turn_id=tid, cancel=CancelToken()), _speaks_by_send=marked, defer_command_path=False,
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

    async def submit(*value, handle, caller=None):
        request = control('bot.speaking', ['bot', 'speaking', handle, *value],
                          env={'AVIBE_SESSION_ID': caller} if caller else {})
        response = await handle_control_request(controller, request.to_payload())
        capsys.readouterr()
        return _spoken_setting(SimpleNamespace(**request.arguments), response, capsys)

    yield submit
    if hasattr(controller, 'cli_control_stores'):
        controller.cli_control_stores.close()


@pytest.mark.asyncio
async def test_the_internal_switches_are_not_for_a_partner(talk, speaking):
    for handle in ('+slip', '+every'):
        for caller in ('ses_main', 'ses_research'):
            assert (await speaking(handle=handle, caller=caller))['enabled'] is True
            for value in ('on', 'off'):
                assert (await speaking(value, handle=handle, caller=caller))['code'] == 'partner_caller'
        assert await speaking('off', handle=handle, caller='ses1234567890') == dict(ok=True, enabled=False, changed=True)
        assert await speaking('off', handle=handle) == dict(ok=True, enabled=False, changed=False)
        assert await speaking('on', handle=handle) == dict(ok=True, enabled=True, changed=True)


def test_topics_switched_under_a_live_turn_change_the_next_one(talk):
    """A pre-upgrade unmarked Turn keeps its policy; the next Turn is marked and tells the partner once."""
    from storage import turn_speech
    from tests.test_partner_topic_talk import main_delivery

    engine, _, _ = talk
    with engine.begin() as conn:
        messages.append(conn, scope_id=None, session_id='ses_main', platform='avibe', author='agent',
                        message_type='result', text='earlier visible answer')
    live = start(engine, [main_delivery(engine)], 'before')
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE session_turns SET terminal_evidence_json='{}' WHERE id=?", (live,))
        assert accept(conn, live) and not turn_speech.marked(conn, live)
    assert end(engine, live)
    for tid, news in [('one', True), ('two', False)]:
        delivery = main_delivery(engine)
        start(engine, [delivery], tid)
        with engine.begin() as conn:
            assert accept(conn, tid) and turn_speech.marked(conn, tid) is True
            assert turn_speech.first_input(conn, delivery['id']) is news
        assert end(engine, tid)


def test_after_an_answer_to_a_script_only_that_the_next_one_is_shown_to_nobody(talk):
    """Its asker reads nothing but the final message. The earlier ones of the partner were shown to nobody all the same."""
    from core.agent_input import SPEAKING_AGAIN_LINE, SPEAKING_TRANSITION_LINE
    from storage import turn_speech
    from tests.test_partner_topic_talk import main_delivery

    engine, _, _ = talk

    def turn(tid, *, script=False):
        delivery = main_delivery(engine)
        with engine.begin() as conn:
            if script:
                conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, source_kind, created_at, updated_at, metadata_json) "
                                     "VALUES (?, 'agent_run', 'running', 'ses_main', ?, 'cli', 'n', 'n', '{}')", (tid, delivery['id']))
        start(engine, [delivery], tid)
        with engine.begin() as conn:
            assert accept(conn, tid) and turn_speech.marked(conn, tid) is not script
            told = turn_speech.first_input(conn, delivery['id'])
            if script:
                messages.append(conn, scope_id=None, session_id='ses_main', platform='avibe', author='agent',
                                message_type='result', text='An answer for the script')
        assert end(engine, tid)
        return told

    # Before it has ever spoken by send the words are true as they are, whoever asked last.
    assert not turn('s0', script=True) and turn('one') is True and turn('two') is False
    for tid in ('s1', 's2'):
        assert not turn(tid, script=True)
    assert turn('three') == 'again' and turn('four') is False
    for n in range(21):  # However many of them: that is no reason to say more than is known.
        assert not turn(f'r{n}', script=True)
    assert turn('five') == 'again' and turn('six') is False
    assert SPEAKING_TRANSITION_LINE.startswith(SPEAKING_AGAIN_LINE + ' ') and 'earlier' not in SPEAKING_AGAIN_LINE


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
async def test_what_a_script_writes_to_its_own_session_is_a_letter_to_it(talk, monkeypatch):
    """Nobody reads what a Watch or Task is refused. The shell of a Turn that one of them woke has the same source, and a platform."""
    from storage import turn_speech
    from tests.test_vibey_agent import _insert_session

    engine, _, _ = talk
    with engine.begin() as conn:
        _insert_session(conn, 'sesordinary01', None)
        turn_speech.set_every_session(conn, True)
    for sid, name in (('ses_main', 'main'), ('sesordinary01', 'sesordinary01')):
        monkeypatch.setenv('AVIBE_SESSION_ID', sid)
        for source in ('watch', 'scheduled_task'):
            monkeypatch.setenv('AVIBE_CALLER_SOURCE', source)
            assert send_room(None, _request(name)) is None and send_room(None, _request(name + '/7')) is None
            assert send_room(None, _request(name, speech_call='gone', operation_key=uuid4().hex))['code'] == 'room_no_live_turn'
            for sign, value in (('AVIBE_CALLER_BACKEND', 'vibey'), ('AVIBE_CALLER_PLATFORM', 'avibe')):  # Either will do.
                with monkeypatch.context() as turn:
                    turn.setenv(sign, value)
                    assert send_room(None, _request(name))['code'] == 'room_no_live_turn'
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    tid, topic, _, call = await _call(talk)  # Also while its Session is at work; in a topic it stays refused.
    with _running(tid, call):
        assert send_room(None, _request('main')) is None and send_room(None, _request(topic))['code'] == 'room_background'


@pytest.mark.asyncio
async def test_unmarked_self_send_keeps_normal_admission_and_no_call_leaks(talk, monkeypatch):
    tid, _, _, call = await _call(talk, marked=False, main=True)
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    # Its other Turns speak with this command, and in this one the final message is read. As a letter the words would come
    # back to itself, and the user would never see them.
    refused = send_room(None, _request('main'))
    assert refused == {'ok': False, 'code': 'room_final_is_read', 'handle': 'main'}
    # What it plainly means as a letter to itself stays one.
    assert send_room(None, _request('main', queue=True)) is send_room(None, _request('main', later=True)) is None
    seen = []

    async def execute(_, ctx):
        seen.append(ctx.env.get(ENV))
        return ToolResult(())

    await _tool(tid, call, execute, marked=False)
    await _tool(tid, call, execute, watch=True)
    await _tool(tid, call, execute, name='read')
    assert seen == [None, '', None]


@pytest.mark.asyncio
async def test_a_partner_that_writes_to_its_own_session_is_told_where_its_user_is(talk, monkeypatch):
    """Its id stands in the environment of every command. Taken for an address the words came back to itself, and nobody heard
    them (a walk on Windows, 2026-12-31)."""
    from vibe.cli_send import refusal_text

    tid, _, _, call = await _call(talk, main=True)
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    seen = []

    async def execute(_, ctx):
        for address, more in (('ses_main', {}), ('ses_main/7', {}), ('ses_main', {'queue': True}), ('ses_main', {'later': True})):
            seen.append(send_room(None, _request(address, speech_call=ctx.env[ENV], operation_key=uuid4().hex, **more)))
        release_shell(ctx.env)  # Gone to the background, it has no user to speak to.
        seen.append(send_room(None, _request('ses_main', speech_call=ctx.env[ENV], operation_key=uuid4().hex)))
        return ToolResult(())

    await _tool(tid, call, execute)
    no = {'ok': False, 'code': 'room_yourself', 'address': 'ses_main', 'handle': 'main'}
    assert seen == [no, no, None, None, None]  # Meant for later, or for its next Turn, it is a letter to itself.
    assert send_room(None, _request('ses_main')) is None  # So it is from a script.
    assert refusal_text('room_yourself', 'ses_main', None, payload=no) == (
        'ses_main is you yourself, the letter would come back. Your chat with the user is main.')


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


def test_partner_keeps_accepted_watch_words_across_handoffs(talk):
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
    assert end(engine, tid, text='')
    with engine.connect() as conn:
        handoff = {'id': 'h1', 'from_backend': 'vibey', 'at': '2026-12-25T10:00:00Z'}
        assert needle in build_backend_handoff(conn, sid, handoff, to_backend='codex')
        assert needle in build_fork_summary_handoff(conn, sid, backend='codex')
        page = messages.list_session_messages(conn, session_id=sid, tail=True)
        assert needle not in json.dumps(page)
    assert needle in recent_session_transcript(sid)


@pytest.mark.parametrize('role,source', [('member', 'email'), ('viewer', 'email'),
                                        ('owner', 'organization_group'), ('owner', 'owner')])
def test_trigger_projection_in_history_events_and_both_searches(talk, role, source):
    engine, _, _ = talk
    sid, needle = 'ses_main', 'sensitive-trigger-words'
    with engine.begin() as conn:
        row = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=sid,
            priority='p3', state='queued', snapshot=store.message_snapshot(scope_id=None, session_id=sid,
            platform='avibe', author='harness', source='harness', message_type='harness', text=needle,
            native_message_id='watch:private-definition:run'), dispatch_text=needle)
    tid = start(engine, [row])
    context = AuthorizationContext(instance_role=role, is_remote=True, subject=role, instance_access_source=source)
    visible = role != 'viewer'
    with engine.begin() as conn:
        accept(conn, tid)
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
