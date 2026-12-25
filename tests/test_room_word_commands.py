"""Round trip the printed word through the real CLI and controller, replacing only the socket.

An id-based command test cannot exercise number routing, the active Turn's
speaking mode, or a read of the current display racing another writer.
"""
import asyncio
import io
import json
import re
import sys
from types import SimpleNamespace

import pytest

from core.caller_context import CallerContext
from core.handlers.cli_requests import handle_control_request
from core.im_reply import room_message_id
from core.message_mirror import persist_agent_message_async
from core.speech_route import ENV, shell_call
from modules.im.base import MessageContext
from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
from tests.test_avibe_rooms import reply
from tests.test_partner_speech import _call
from tests.test_partner_topic_revisions import _answers, _messages
from tests.test_partner_topic_talk import consume_topic, create, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_revision_owner import _post, queue  # noqa: F401
from tests.test_room_cli import _run_cli
from tests.test_room_revisions import _reserve_show, _row, _start
from tests.test_vibey_agent import published  # noqa: F401
from vibe import internal_client


@pytest.fixture
def command(monkeypatch, capsys):
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    controller = SimpleNamespace(config=SimpleNamespace(reply_enhancements=True))

    async def run(ref, text=None, *, sending=False, race=None):
        async def dispatch(payload):
            first = handle_control_request(controller, payload)
            if race is None:
                return await first
            if race == 'duplicate':
                other = handle_control_request(controller, payload)
            else:
                other = asyncio.to_thread(race)
            result, second = await asyncio.gather(first, other)
            if race == 'duplicate':
                assert sorted([result['payload']['changed'], second['payload']['changed']]) == [False, True]
                return result if result['payload']['changed'] else second
            return result

        def transport(payload, **kwargs):
            return asyncio.run(dispatch(payload))

        monkeypatch.setattr(internal_client, 'control_request_sync', transport)
        monkeypatch.setattr(sys, 'stdin', io.StringIO(text + '\n' if text is not None else ''))
        argv = ['send', ref] if sending else ['room', 'withdraw' if text is None else 'rewrite', ref]
        code, out, err = await asyncio.to_thread(_run_cli, monkeypatch, capsys, argv)
        if sending:
            assert code == 0, err
            return re.fullmatch(r'Sent as (\S+/[0-9]+)\.', out.strip())[1]
        result = json.loads(err if code else out)
        assert result['ok'] == (code == 0), result
        return result

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['reply', 'send-topic', 'send-main', 'final', 'topic-to-main'])
async def test_change_own_word_from_birth_until_next_person(talk, command, monkeypatch, published, request, mode):
    engine, owner, _ = talk
    marked = mode not in ('reply', 'final')
    main = mode in ('send-main', 'final', 'topic-to-main')
    tid, topic, _, call = await _call(talk, marked=marked, main=main and mode != 'topic-to-main')
    sid, address = ('ses_main', 'main') if main else (topic, topic)

    async def say(text):
        if marked:
            with shell_call({}, tid, call) as env:
                monkeypatch.setenv(ENV, env[ENV])
                return await command(address, text, sending=True)
        if not main:
            receipt = await reply(engine, 'avibe::channel::' + sid, text, turn=tid)
            return receipt['message_id']  # The tool helper also repeats the call and compares its receipt.
        context = MessageContext(user_id='owner', channel_id=sid, platform='avibe',
                                 platform_specific={'agent_session_id': sid, 'turn_token': tid})
        await persist_agent_message_async(context, 'result', text, final_reply=True,
                                          metadata={'turn_id': tid}, native_message_id=room_message_id())
        return f"main/{_messages(owner, sid)[-1]['number']}"

    ref = await say('one')
    original = _messages(owner, sid)[-1]
    assert ref == f"{address}/{original['number']}"
    for n, text in enumerate(('two', 'three', 'two', 'two\n\n---\n[yes]'), 2):
        result = await command(ref, text)
        assert result['changed'] and result['ref'] == ref, result
        assert ('<silent>' in result['message']) is not marked
        again = await command(ref, text)
        assert not again['changed'] and again['replayed']
        current = _messages(owner, sid)[-1]
        assert (current['id'], current['revision'], current['text']) == (original['id'], n, text.splitlines()[0])
    assert current['content']['quick_replies'] == ['yes']
    if main:
        request.getfixturevalue('queue')
        assert (await asyncio.to_thread(_post, original['id'], held=None)).status_code == 202
    else:
        send(owner, sid, 'wait', key='second')
    assert (await command(ref, 'two\n\n---\n[yes]'))['replayed']
    for text in ('late', None):
        assert (await command(ref, text))['code'] == 'frozen'
    new = await say('new answer')
    assert new != ref and (await command(new, 'corrected'))['changed']
    assert (await command(new))['withdrawn']
    assert (await command(new))['replayed']
    assert (await command(new, 'reopen'))['code'] == 'superseded'


@pytest.mark.asyncio
async def test_number_and_person_serialize_with_replacement(talk, command, published, monkeypatch):
    engine, owner, _ = talk
    tid, sid, _, call = await _call(talk)
    with shell_call({}, tid, call) as env:
        monkeypatch.setenv(ENV, env[ENV])
        ref = await command(sid, 'one', sending=True)
    assert (await command(ref, 'two', race='duplicate'))['changed']
    assert _messages(owner, sid)[-1]['revision'] == 2
    result = await command(ref, 'three', race=lambda: send(owner, sid, 'stop', key='stop'))
    _, word, person = _messages(owner, sid)
    assert person['text'] == 'stop'
    if result['changed']:
        assert (word['revision'], word['text']) == (3, 'three')
    else:
        assert (result['code'], word['revision'], word['text']) == ('frozen', 2, 'two')
    assert (await command(ref, 'late'))['code'] == 'frozen'


@pytest.mark.asyncio
async def test_number_is_neither_authority_nor_a_foreign_row_oracle(talk, command, monkeypatch):
    engine, owner, _ = talk
    (other, _), = _answers(talk, 'research')
    turn = _start(engine)
    await consume_topic(engine, 'wake')
    sid = create(owner, 'main')
    send(owner, sid)
    assert (await reply(engine, 'avibe::channel::' + sid, 'original', turn=turn))['ok']
    question, word = _messages(owner, sid)
    foreign = _messages(owner, other)[-1]
    ref = f"{sid}/{word['number']}"
    for target in (f"{other}/{foreign['number']}", f"{sid}/{question['number']}", f"main/{word['number']}",
                   f"{other}/{word['number']}", f"{sid}/999999999", f"research/{foreign['number']}"):
        denied = await command(target, 'private')
        assert denied['code'] == 'not_yours' and 'current_ref' not in denied
    assert (await command(ref + '@1', 'bad'))['code'] == 'invalid_request'
    _pair_instance()
    for role in ('member', 'owner'):
        snapshot = _snapshot(role)
        if role == 'owner':
            snapshot['vibe_instance_access_source'] = 'owner'
        caller = CallerContext(session_id='ses_main', is_remote=True, resource_user_context=snapshot)
        for key, value in caller.to_env().items():
            monkeypatch.setenv(key, value)
        result = await command(ref, 'updated')
        if role == 'member':
            assert result['code'] == 'not_owner'
            assert _row(engine, word['id'])['content_text'] == 'original'
        else:
            assert result['changed'], result


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['member', 'comment', 'stopped', 'reconciling', 'harness'])
async def test_pending_person_or_stop_closes_main_word_before_acceptance(talk, command, monkeypatch, published, kind):
    from storage import message_deliveries as deliveries

    engine, _, _ = talk
    tid, _, _, call = await _call(talk, main=True)
    with shell_call({}, tid, call) as env:
        monkeypatch.setenv(ENV, env[ENV])
        ref = await command('main', 'answer', sending=True)
    if kind == 'comment':
        _reserve_show(kind)
    elif kind in ('stopped', 'reconciling'):
        with engine.begin() as conn:
            conn.exec_driver_sql('UPDATE session_turns SET control_mode=?,control_state=? WHERE id=?',
                ('stop_only', 'waiting_terminal', tid) if kind == 'stopped' else (None, 'reconciling', tid))
    else:
        author = 'user' if kind == 'member' else 'harness'
        with engine.begin() as conn:
            snapshot = deliveries.message_snapshot(scope_id=None, session_id='ses_main', platform='avibe',
                author=author, source=author, author_id='another', message_type=author, text='later')
            deliveries.insert_delivery(conn, delivery_id='waiting', session_id='ses_main', state='queued',
                                       priority='p1', snapshot=snapshot, dispatch_text='later')
    result = await command(ref, 'correction')
    if kind in ('harness', 'reconciling'):
        assert result['changed']
    else:
        assert result['code'] == ('stopped' if kind == 'stopped' else 'frozen')
