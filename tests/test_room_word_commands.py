"""Round trip the printed word through the real CLI and controller, replacing only the socket.

An id-based command test cannot exercise number routing, the active Turn's
speaking mode, or a read of the current display racing another writer.
"""
import asyncio
import io
import re
import sys
from types import SimpleNamespace

import pytest

from core.caller_context import CallerContext
from core.handlers.cli_requests import handle_control_request
from core.speech_route import ENV, shell_call
from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
from tests.test_partner_speech import _call
from tests.test_partner_topic_revisions import _answers, _messages
from tests.test_partner_topic_talk import consume_topic, create, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_revision_owner import _post, queue  # noqa: F401
from tests.test_room_revisions import _reserve_show, _row
from tests.test_vibey_agent import published  # noqa: F401
from tests.test_todos_partner import turn  # noqa: F401
from tests.test_topic_commands import vibe  # noqa: F401
from tests.two_rooms import begin, step
from vibe import cli, internal_client


@pytest.fixture
def command(monkeypatch, capsys):
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    controller = SimpleNamespace(config=SimpleNamespace(reply_enhancements=True))

    answers = []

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
            answers.append(asyncio.run(dispatch(payload)))
            return answers[-1]

        monkeypatch.setattr(internal_client, 'control_request_sync', transport)
        monkeypatch.setattr(sys, 'stdin', io.StringIO(text + '\n' if text is not None else ''))
        argv = ['send', *([] if sending else ['--withdraw'] if text is None else ['--edit']), ref]
        monkeypatch.setattr(sys, 'argv', ['vibe', *argv])
        with pytest.raises(SystemExit) as done:
            await asyncio.to_thread(cli.main)
        out, err = capsys.readouterr()
        if sending:
            assert done.value.code == 0, err
            return re.fullmatch(r'Sent as (\S+/[0-9]+)\.', out.strip())[1]
        result = answers.pop()['payload'] if answers else {'ok': False}  # Refused before anybody was asked.
        assert result['ok'] == (done.value.code == 0) == bool(out), (result, out, err)
        return {**result, 'line': (out or err).strip()}

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['send-topic', 'send-main', 'topic-to-main'])
async def test_change_own_word_from_birth_until_next_person(talk, command, monkeypatch, published, request, mode):
    engine, owner, _ = talk
    main = mode in ('send-main', 'topic-to-main')
    tid, topic, _, call = await _call(talk, main=mode == 'send-main')
    sid, address = ('ses_main', 'main') if main else (topic, topic)

    async def say(text):
        with shell_call({}, tid, call) as env:
            monkeypatch.setenv(ENV, env[ENV])
            return await command(address, text, sending=True)

    ref = await say('one')
    original = _messages(owner, sid)[-1]
    assert ref == f"{address}/{original['number']}"
    for n, text in enumerate(('two', 'three', 'two', 'two\n\n---\n[yes]'), 2):
        result = await command(ref, text)
        assert result['changed'] and result['ref'] == ref, result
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
    _, word = _messages(owner, sid)
    waiting, = owner('GET', f'/api/sessions/{sid}/queue').get_json()['queued']
    assert waiting['text'] == 'stop'
    if result['changed']:
        assert (word['revision'], word['text']) == (3, 'three')
    else:
        assert (result['code'], word['revision'], word['text']) == ('frozen', 2, 'two')
    assert (await command(ref, 'late'))['code'] == 'frozen'


@pytest.mark.asyncio
async def test_number_is_neither_authority_nor_a_foreign_row_oracle(talk, command, monkeypatch):
    engine, owner, _ = talk
    (other, _), = await _answers(talk, 'research')
    wakes = talk[2]
    sid = create(owner, 'main')
    send(owner, sid)
    turn = await begin(engine, wakes[0], 'turn_main')
    await step(engine, turn, 'answer', address=sid, words='original')
    question, word = _messages(owner, sid)
    foreign = _messages(owner, other)[-1]
    ref = f"{sid}/{word['number']}"
    for target in (f"{other}/{foreign['number']}", f"{sid}/{question['number']}", f"main/{word['number']}",
                   f"{other}/{word['number']}", f"{sid}/999999999"):
        denied = await command(target, 'private')
        assert denied['code'] == 'not_yours' and 'current_ref' not in denied
    refused = await command(f"research/{foreign['number']}", 'private')
    assert refused['line'].startswith('Not changed: a message to a Bot or a Session cannot be changed.')
    assert (await command(ref + '@1', 'bad'))['code'] == 'invalid_request'
    _pair_instance()
    for role in ('viewer', 'member', 'owner'):
        snapshot = _snapshot(role)
        if role == 'owner':
            snapshot['vibe_instance_access_source'] = 'owner'
        caller = CallerContext(session_id='ses_main', is_remote=True, resource_user_context=snapshot)
        for key, value in caller.to_env().items():
            monkeypatch.setenv(key, value)
        result = await command(ref, f'by the {role}')
        if role == 'viewer':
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


@pytest.mark.parametrize('role', ['member', 'viewer'])
async def test_a_turn_of_a_member_changes_what_it_said_as_it_says_it(talk, vibe, turn, monkeypatch, role):  # noqa: F811
    """Whoever's Turn may say a word may put an emoji on theirs, change its own and take it back."""
    from tests.test_todos_partner import said

    engine, owner, _ = talk
    async with turn('ses_main') as vibe:  # noqa: F811
        for words in ('One', 'Two'):
            await vibe('send', 'main', words=words)
        one, two = said(owner, 'ses_main')[-2:]
        his = [row for row in owner('GET', '/api/sessions/ses_main/messages').get_json()['messages'] if row['author'] == 'user'][-1]
        _pair_instance()
        for key, value in CallerContext(session_id='ses_main', is_remote=True, resource_user_context={
                **_snapshot(role), 'vibe_instance_access_source': 'email'}).to_env().items():
            monkeypatch.setenv(key, value)
        answers = [await vibe('send', '--react', '👍', f"main/{his['number']}"), await vibe('send', '--edit', f"main/{one['number']}", words='One, corrected'),
                   await vibe('send', '--withdraw', f"main/{two['number']}")]
    after = [_row(engine, row['id']) for row in (one, two)]
    if role == 'member':
        assert [answer.split()[0] for answer in answers] == ['👍', 'Changed', 'Withdrawn:'], answers
        assert after[0]['content_text'] == 'One, corrected' and after[1]['content']['withdrawn']
    else:
        assert all(answer.endswith('this Turn runs for somebody who is neither the owner nor a Member of this Avibe.') for answer in answers), answers
        assert [row['content_text'] for row in after] == ['One', 'Two']
