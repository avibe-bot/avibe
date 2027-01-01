"""A native permission can outlive an activity event or the controller itself.

The question guard handles a different tool. Without these checks a busy native
session keeps the Turn forever, or a shared V1 poll can answer another chat.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.v2_sessions import ActivePollInfo
from modules.agents.opencode import poll_loop
from modules.agents.opencode.client import OpenCodeServerClient
from modules.agents.opencode.v2_client import OpenCodeV2ServerClient
from modules.im import MessageContext
from tests.test_opencode_steer_superseded_reply import _agent, _assistant

SID = 'ses_tea'
WORK = '/fixture/tea'


@pytest.fixture(params=[False, True], ids=['v1', 'v2'])
def chat(request, monkeypatch):
    v2 = request.param
    client = (OpenCodeV2ServerClient if v2 else OpenCodeServerClient)(
        'http://127.0.0.1:1', binary_version='2.6.7' if v2 else '1.19.6',
    )
    client.get_session_status = AsyncMock(return_value={'type': 'busy'})
    client.abort_session = AsyncMock()
    client._request_json = AsyncMock()
    results = []
    agent = _agent(results)
    agent._get_formatter = lambda _: SimpleNamespace(format_toolcall=lambda *a, **kw: 'tool')
    loop = poll_loop.OpenCodePollLoop(agent)
    monkeypatch.setattr(poll_loop, '_POLL_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(poll_loop, 'emit_output', AsyncMock())
    monkeypatch.setattr(poll_loop, 'emit_backend_failure', AsyncMock())
    tool = {'type': 'tool', 'tool': 'shell' if v2 else 'bash', 'callID': 'call_1', 'state': {'status': 'running'}}
    active = _assistant('msg_tool', '', finish='tool-calls')
    active['parts'] = [tool]
    waiting = [active]
    done = [_assistant('msg_answer', 'done')]
    client.list_messages = AsyncMock(side_effect=[waiting, waiting, done])

    async def run(restored=False):
        if restored:
            poll = ActivePollInfo(opencode_session_id=SID, base_session_id='base', channel_id='channel',
                                  thread_id='', settings_key='channel', working_path=WORK, platform='discord',
                                  user_id='user', seen_tool_calls=['call_1'], prompt_started_at=time.time())
            assert await loop.run_restored_poll_loop(poll, client)
            agent._remove_ack_reaction.assert_awaited_once()
            return results
        req = SimpleNamespace(context=MessageContext(user_id='user', channel_id='channel', platform='discord'),
                              working_path=WORK, base_session_id='base')
        text, emit = await loop.run_prompt_poll(req, client, SID, model_dict=None, reasoning_effort=None,
                                                baseline_message_ids=set())
        return [text] if emit else []

    def ask(number, name='external_directory', owner=SID):
        return {'id': f'per_{number}', 'sessionID': owner, 'action' if v2 else 'permission': name,
                'metadata': {'command': 'private-command'}, 'resources' if v2 else 'patterns': ['private-path']}

    def listing(*rows):
        return {'data': list(rows)} if v2 else list(rows)

    return SimpleNamespace(v2=v2, client=client, http=client._request_json, tool=tool, run=run, waiting=waiting, done=done,
                           ask=ask, listing=listing, accepted=(204, {}) if v2 else True)


@pytest.mark.asyncio
@pytest.mark.parametrize('count,restored', [(1, False), (2, False), (1, True)])
async def test_rejects_only_this_sessions_asks_including_already_seen_tool(chat, count, restored):
    other = chat.ask('other', owner='ses_other')
    replies = [chat.listing(other, chat.ask(1)), chat.accepted]
    replies.extend([chat.listing(chat.ask(2, 'edit')), chat.accepted] if count == 2 else [chat.listing(other)])
    chat.http.side_effect = replies
    assert await chat.run(restored) == ['done']
    calls = chat.http.await_args_list
    assert len(calls) == count + 2
    path = '/api/session/ses_tea/permission' if chat.v2 else '/permission'
    assert [c.args for c in calls if c.args[0] == 'GET'] == [('GET', path)] * 2
    posts = [c for c in calls if c.args[0] == 'POST']
    key = 'permissions' if chat.v2 else 'permission'
    for i, post in enumerate(posts, 1):
        name = 'external_directory' if i == 1 else 'edit'
        assert post.args == ('POST', f'{path}/per_{i}/reply')
        assert post.kwargs['json_body'] == {
            'decision' if chat.v2 else 'reply': 'reject',
            'message': f"Refused: the user's OpenCode configuration asks a person before {name}, and nobody can "
                       f'answer here. The user can allow it under "{key}" in that configuration.',
        }
    assert all(c.kwargs['directory'] == WORK and c.kwargs.get('allow_redirects', False) is False for c in calls)
    chat.client.abort_session.assert_not_awaited()
    poll_loop.emit_backend_failure.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unavailable', 'negative', 'still-pending', 'bad-id', 'stop'])
async def test_rejection_is_bounded_and_stop_is_not_failure(chat, case, caplog):
    row = chat.ask('../invalid' if case == 'bad-id' else 1)
    receipt = {'negative': (409, 'private-response') if chat.v2 else False,
               'unavailable': TimeoutError('private-response'), 'stop': asyncio.CancelledError()}.get(case, chat.accepted)
    chat.http.side_effect = [chat.listing(row), receipt, chat.listing(row)]
    if case == 'stop':
        with pytest.raises(asyncio.CancelledError):
            await chat.run()
        poll_loop.emit_backend_failure.assert_not_awaited()
        chat.client.abort_session.assert_not_awaited()
        return
    assert await chat.run(restored=case == 'still-pending') == []
    chat.client.abort_session.assert_awaited_once_with(SID, WORK)
    poll_loop.emit_backend_failure.assert_awaited_once()
    failure = poll_loop.emit_backend_failure.await_args
    assert 'external_directory' in failure.kwargs['display_text']
    assert 'private-' not in str(failure) + caplog.text
    assert sum(c.args[0] == 'POST' for c in chat.http.await_args_list) == int(case != 'bad-id')


@pytest.mark.asyncio
async def test_incomplete_rows_do_not_hide_a_pending_request(chat):
    # A session reference alone is not a request. Keep reading the same list.
    chat.http.side_effect = [chat.listing(None, {}, {'sessionID': SID}, chat.ask(1)), chat.accepted, chat.listing()]
    assert await chat.run() == ['done']
    assert [call.args[0] for call in chat.http.await_args_list] == ['GET', 'POST', 'GET']
    chat.client.abort_session.assert_not_awaited()
    poll_loop.emit_backend_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_pending_requests_in_one_listing(chat):
    chat.http.side_effect = [chat.listing(chat.ask(1), chat.ask(2)), chat.accepted, chat.accepted, chat.listing()]
    assert await chat.run() == ['done']
    assert [call.args[1].split('/')[-2] for call in chat.http.await_args_list if call.args[0] == 'POST'] == ['per_1', 'per_2']


@pytest.mark.asyncio
@pytest.mark.parametrize('version', [None, '', 'unknown', '1.0.200', '1.1.0', '1.1.1-rc.1', '1.1', '1.1.1junk'])
async def test_asks_only_versions_that_support_it(chat, version):
    chat.client.binary_version = version
    chat.client.list_messages.side_effect = [chat.waiting] * 12 + [chat.done]
    chat.http.return_value = chat.listing()
    assert await chat.run() == ['done']
    chat.http.assert_not_awaited()
    chat.client.abort_session.assert_not_awaited()
    poll_loop.emit_backend_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_supported_version_can_answer_after_unavailable_listings(chat):
    chat.client.list_messages.side_effect = [chat.waiting] * 12 + [chat.done]
    chat.http.side_effect = [TimeoutError('private-response')] * 12
    assert await chat.run() == ['done']
    assert chat.http.await_count == 12
    assert all(c.args[0] == 'GET' for c in chat.http.await_args_list)
    chat.client.abort_session.assert_not_awaited()
    poll_loop.emit_backend_failure.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('version', ['1.1.1', 'v1.1.1', '1.10.0', '1.2.0'])
async def test_supported_v1_releases_list_permissions(version):
    client = OpenCodeServerClient('http://127.0.0.1:1', binary_version=version)
    client._request_json = AsyncMock(return_value=[])
    assert await client.refuse_pending_permissions(SID, WORK, set()) is None
    assert client._request_json.await_args.args == ('GET', '/permission')


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['error', 'completed', 'question'])
async def test_no_reply_for_denied_allowed_or_disabled_question(chat, status):
    if status == 'question':
        chat.tool['tool'] = 'question'
        assert await chat.run() == []
        chat.client.abort_session.assert_awaited_once_with(SID, WORK)
        assert 'question' in poll_loop.emit_output.await_args.args[2].text
        chat.http.assert_not_awaited()
    else:
        chat.tool['state']['status'] = status
        chat.http.return_value = chat.listing()
        assert await chat.run() == ['done']
        assert all(call.args[0] == 'GET' for call in chat.http.await_args_list)
        chat.client.abort_session.assert_not_awaited()
