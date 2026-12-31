"""A model that does not learn to speak with ``vibe send``: its words are shown to who waits for them.

Product, 2026-12-30: a person asked, the Session was told once that he sees nothing, and it ends with words again. Without a list of
models. An end without words is silence it chose. The scenes are those of the gate deputy: twice, where, what, whose, in between,
every program.
"""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from core import closing_slip, speech
from core.agent_input import RETRY_HARNESS_SOURCE
from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.messages import ToolCallBlock
from storage import message_deliveries as store, turn_speech
from core.show_session_events import SHOW_TRIGGER_KIND
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_app_rooms import bind
from tests.test_closing_slip import ASKED, FROM_A_TASK, _Held, _in_a_room, _joins, _sent, slip  # noqa: F401
from tests.test_one_slip_for_all import world  # noqa: F401
from tests.test_other_backends_speak import chat  # noqa: F401
from tests.test_partner_topic_talk import create, end, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_rooms import page
from tests.test_vibey_agent import _Harness, _turn, engine, published, session, speech_partner  # noqa: F401
from tests.test_vibey_refusal_notice import _partner_request

pytestmark = pytest.mark.asyncio
SID = 'ses_main'
SLIP = '{"doing": {"quote": "with him"}}'


def _shown(harness):
    return [row['content_text'] for row in harness.rows('result')]


async def _ends(engine, tmp_path, *finals, how=ASKED, before=None, sid=SID):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [final if isinstance(final, (list, _Held)) else [Done(assistant(final))] for final in finals], session_id=sid)
    request = harness.request('What is it?', **how)
    if before:
        before(_turn(request.context))
    await asyncio.wait_for(harness.agent.handle_message(request), 20)
    assert not harness.controller.terminals[-1]['is_error'] and not harness.rows('notify') and not harness.rows('error')
    return harness


@pytest.mark.parametrize('switched_on', [True, False])
@pytest.mark.parametrize('first, again, seen', [
    ('It is 42.', 'It is 42.', 'It is 42.'),
    # What it says to the line is not for him.
    ('It is 42.', 'I have sent it now.', 'It is 42.'),
    ('It is 42.', "vibe send main/3 <<'MSG_END'\nIt is 42.\nMSG_END", 'It is 42.'),
    # Silence that was chosen.
    ('It is 42.', '', None), ('It is 42.', '{}', None), ('It is 42.', '<silent>He knows.</silent>', None),
    # Only the words, wherever the slip stands, whole or cut.
    (f'It is 42.\n{SLIP}', 'I said so.', 'It is 42.'), (f'{SLIP}\nIt is 42.', 'I said so.', 'It is 42.'), (f'It is\n{SLIP}\n42.', 'I said so.', 'It is\n42.'),
    ('It is 42.\n{"doing": {"quote": "wi', 'I said so.', 'It is 42.'), ('It is 42.', f'I said so.\n{SLIP}', 'It is 42.'), ('It is 42.', SLIP, None),
])
async def test_who_asked_is_shown_the_words_that_stand_there_a_second_time(engine, slip, tmp_path, published, first, again, seen, switched_on):  # noqa: F811
    if not switched_on:
        if SLIP[:9] in first + again or '{}' in again:
            pytest.skip('Without the switch nobody writes one.')
        with engine.begin() as conn:
            turn_speech.set_slip(conn, False)
    harness = await _ends(engine, tmp_path, first, again)
    assert _shown(harness) == ([seen] if seen else []) and len(harness.provider.requests) == 2
    new = [row for kind, row in published if kind == 'message.new' and row['type'] == 'result']
    assert [row['text'] for row in new] == ([seen] if seen else [])
    assert 'doing' not in repr(new) and 'nobody reads' not in repr(published)
    if seen:  # As an ordinary word: with its number, its Turn, and the place it goes with (``context_visibility``).
        with engine.connect() as conn:
            [word] = speech.spoken(conn, harness.controller.terminals[-1]['turn'])
            assert word.number == new[0]['number'] and new[0]['author'] == 'agent'
            seq = conn.exec_driver_sql('SELECT call_seq FROM agent_messages WHERE number=?', (word.number,)).scalar()
            assert first in conn.exec_driver_sql('SELECT content_json FROM messages WHERE session_id=? AND context_seq=?', (SID, seq)).scalar().replace('\\n', '\n').replace('\\"', '"')


def _command(words, to='main/3', end='MSG_END'):
    return f"vibe send {to} <<'{end}'\n{words}\n{end}"


GROK = '两卷一共 90 米，一顶要 12 米，能做 7 顶，还剩 6 米。'


@pytest.mark.parametrize('first, again, seen', [
    # Word for word what Grok 4.6 wrote, twice, when it was asked to use no tool (2026-12-30).
    (_command(f'{GROK}\n---\n[再算一遍] | [剩料怎么用] | [换成别的尺寸]'), None, GROK),
    (_command('It is 42.', 'main'), 'I have sent it.', 'It is 42.'), ('{}', _command('It is 42.\n\nSure.', end='EOF'), 'It is 42.\n\nSure.'),
    (_command('It is 42.').replace("'", ''), None, 'It is 42.'), (f'```bash\n{_command("It is 42.")}\n```', None, 'It is 42.'),
    (f'{_command("It is 42.")}\n{SLIP}', None, 'It is 42.'),
    # Not for him, or not surely the whole of it: as it is.
    *((text, None, text) for text in (
        _command('He wants 42.', 'product'), _command('He wants 42.', 'main2/3'), _command('It is 42.', 'topk7m2x9qf4c/3'), _command('It is 42.', 'main/3 --todo x'),
        f'So you write:\n{_command("It is 42.")}', f'{_command("It is 42.")}\nThat is all.', f'{_command("It is 42.")}\n{_command("He wants 42.", "product")}')),
    # The command says nothing: neither does he read a message without a word.
    *((text, None, None) for text in (_command(' '), "vibe send main/3 <<'MSG_END'\nMSG_END", f'```\n{_command("<silent>He knows.</silent>")}\n```')),
    (_command(' '), 'It is 42.', 'It is 42.'), (_command(' '), _command('It is 42.'), 'It is 42.'),
])
async def test_a_command_it_wrote_as_its_text_is_shown_as_what_it_says(engine, slip, tmp_path, first, again, seen):  # noqa: F811
    harness = await _ends(engine, tmp_path, first, first if again is None else again)
    assert _shown(harness) == ([seen] if seen else []) and len(harness.provider.requests) == 2
    buttons = [each for row in harness.rows('result') for each in json.loads(row['content_json']).get('quick_replies') or []]
    assert buttons == (['再算一遍', '剩料怎么用', '换成别的尺寸'] if seen == GROK else [])


#: Word for word what Gemini 4 Neon wrote behind the line, after a goodbye (2026-12-31).
NOTE = 'User prompt represents an isolated farewell, matching the condition to withhold output.\n{}'


@pytest.mark.parametrize('looks_first', [True, False])
@pytest.mark.parametrize('again, seen', [(NOTE, []), (NOTE[:-3], []), ('{}', []), ("vibe send main/3 <<'MSG_END'\nBye!\nMSG_END", ['Bye!'])])
async def test_an_end_without_a_word_is_believed(engine, slip, tmp_path, looks_first, again, seen):  # noqa: F811
    """Silence was its answer, and what it writes behind the line are its reasons; but not words it wanted to send."""
    ends = [[Done(assistant('', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)))]] if looks_first else []
    harness = _Harness(engine, tmp_path, 'avibe', [*ends, *([Done(assistant(each))] for each in ('{}', again))], session_id=SID)
    await asyncio.wait_for(harness.agent.handle_message(harness.request('Say bye to him', **ASKED)), 20)
    assert _shown(harness) == seen and len(harness.provider.requests) == 2 + looks_first


#: Word for word what Opus 5.6 and GPT-6.3 wrote on a Windows where no command starts (2026-12-31).
HELLO = "@'\n你好！我是 Vibey。\n\n---\n[🚀 我有个任务] | [💡 你能做什么？]\n'@ | vibe send main/{n}"
AGAIN = "@'\n你好！刚才我这边的命令一时启动不了，所以回复晚了。\n'@ | vibe send main/{n}"
LOOKS = 'Get-Command vibe -ErrorAction SilentlyContinue'
QUOTED = '"你好呀！`n[随便聊聊]" | vibe send main/{n}'
SHORT = "'《店规》写的是：下午 6 点（18:00）关门，周日休息。' | vibe send main/{n}"
BEHIND = "vibe send main/{n} @'\n店规里写的是 18:00 关门，周日休息。\n'@"
DEPLOYED = "npm run deploy && vibe send main/{n} <<'M'\nDeployed, it is live.\nM"
UNIX = "vibe send --todo 'pick one' main/{n} <<'MSG_END'\nIt is $42.\nMSG_END"


@pytest.mark.parametrize('commands, ran, seen', [
    ([HELLO, LOOKS, None, AGAIN], [], ['你好！刚才我这边的命令一时启动不了，所以回复晚了。']), ([HELLO, None, LOOKS], [], ['你好！我是 Vibey。']),
    # The last one that can be read: in double quotes a shell may put something else in its place.
    ([HELLO, None, QUOTED], [], ['你好！我是 Vibey。']), ([QUOTED, None, QUOTED], [], []), ([UNIX, None], [], ['It is $42.']),
    ([SHORT, None], [], ['《店规》写的是：下午 6 点（18:00）关门，周日休息。']), ([BEHIND, None], [], ['店规里写的是 18:00 关门，周日休息。']),
    # Behind work that never ran the words can be a claim about it. Asked again, it writes them alone.
    ([DEPLOYED, None], [], []), ([DEPLOYED, HELLO, None], [], ['你好！我是 Vibey。']), ([HELLO, None, DEPLOYED], [], ['你好！我是 Vibey。']),
    # Its own name, which stands in every command's environment.
    ([HELLO.replace('main/{n}', 'ses_main'), None], [], ['你好！我是 Vibey。']),
    # For somebody else, or no words at all.
    ([HELLO.replace('main/{n}', 'product'), None], [], []), (['vibe send --react 👍 main/{n}', None], [], []), ([HELLO.replace('vibe send', 'vibe send --edit'), None], [], []),
    # One ran and was refused: Avibe has said why, and the end is what it chose. Whether one that nobody can read did so, neither.
    ([HELLO, None, AGAIN], [2], []), ([HELLO, None, QUOTED], [2], []), ([HELLO, None, LOOKS], [2], ['你好！我是 Vibey。']),
    ([HELLO, None, AGAIN.replace('vibe send', 'vibe  send')], [2], []),
    # The second response gives its call the id of the first one. That one ran.
    ([HELLO, None, AGAIN], [2, 'one id'], []), ([HELLO, None, AGAIN], ['one id'], ['你好！刚才我这边的命令一时启动不了，所以回复晚了。']),
    ([LOOKS, None], [], []),
    # They ran, and Avibe was not there to take them in, as in a restart. Said again, he has it already.
    ([HELLO, None], ['away'], ['你好！我是 Vibey。']), ([HELLO, AGAIN, None, LOOKS], ['away'], ['你好！刚才我这边的命令一时启动不了，所以回复晚了。']), ([HELLO, True], ['away'], []),
    ([HELLO, None, True], ['away'], []), ([HELLO, None, AGAIN], [2, 'away'], []), ([DEPLOYED, None], ['away'], []), ([HELLO.replace('main/{n}', 'product'), None], ['away'], []),
    # Its second try waits first. Where nothing starts, nobody has waited, and the words can be about that.
    ([HELLO, 'sleep 5; ' + AGAIN, None], ['away'], ['你好！刚才我这边的命令一时启动不了，所以回复晚了。']), (['sleep 1 && ' + UNIX, None], ['away'], ['It is $42.']),
    (['sleep 60; ' + UNIX, None], [], []), ([HELLO, None, 'sleep 5; ' + AGAIN], [2], []), (['sleep 5; ' + DEPLOYED, None], ['away'], []),
    # Two in one command: that line can be about the first, and the second was refused.
    ([f'{HELLO}\n{AGAIN}', None], ['away'], []), ([f'{HELLO}\n{AGAIN}', None], [], ['你好！刚才我这边的命令一时启动不了，所以回复晚了。']),
    # One of them did tell him: ``True`` is a word that got there, and a script of its own can say one too.
    ([HELLO, None, './tell.sh'], [], []), ([HELLO, True], [], []), ([HELLO, None, True], [], []), ([True, HELLO], [], []),
])
async def test_where_no_command_starts_he_is_shown_what_the_last_one_was_to_say(engine, slip, tmp_path, commands, ran, seen):  # noqa: F811
    """``None``: it ends on its slip, and the line comes. Behind that it ends so again."""
    from core.agent_core.tools.args import error_result, text_result
    from core.agent_core.tools.bash import NEVER_RAN
    from core.words_of_a_command import NOBODY_THERE

    async def shell(arguments, _ctx):
        at = int(arguments['description'])
        if commands[at] in (True, './tell.sh'):
            _sent(engine, _turn(request.context), room=True)
            return text_result('Sent as main/2.')
        if at in ran:
            return error_result('Not sent: there is no such address.')
        return error_result(f'{NOBODY_THERE}\n\nCommand exited with code 1') if 'away' in ran else error_result('The command did not start.', details=NEVER_RAN)

    harness = _Harness(engine, tmp_path, 'avibe', [], tools=[FakeTool('powershell', execute=shell)], session_id=SID)
    request = harness.request('你好', **ASKED)
    harness.provider.scripts.extend([Done(assistant('{"doing": {"你好": "还没发出去"}}'))] if command is None else [Done(assistant('', calls=(
        ToolCallBlock('c' if 'one id' in ran else f'c{at}', 'powershell', {'command': (HELLO if command is True else command).format(n=1), 'description': str(at)}),)))] for at, command in enumerate([*commands, None]))
    await asyncio.wait_for(harness.agent.handle_message(request), 20)
    assert _shown(harness) == seen and len(harness.provider.requests) == len(commands) + 1
    assert not harness.controller.terminals[-1]['is_error'] and not harness.rows('notify')


@pytest.mark.parametrize('ends', ['server', 'quota_exceeded', 'length', 'a command first'])
async def test_a_step_that_broke_off_has_chosen_nothing(engine, slip, tmp_path, ends):  # noqa: F811
    """No notice comes of it, no Retry and no wait for the quota: the Turn was done. Without his answer he would have nothing at all."""
    broken = [ProviderError('quota_exceeded' if ends == 'quota_exceeded' else 'server', 'refused', False)]
    more = {'length': [[Done(assistant('It', stop_reason='length'))]],
            'a command first': [[Done(assistant('', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)))], broken]}.get(ends, [broken])
    assert _shown(await _ends(engine, tmp_path, 'It is 42.', *more)) == ['It is 42.']


@pytest.mark.parametrize('stops', [True, False])
async def test_he_presses_stop_or_the_service_starts_anew_while_it_is_told(engine, slip, tmp_path, monkeypatch, stops):  # noqa: F811
    """The answer had been there before. It is shown once, and no other sentence with it."""
    hanging = _Held(Done(assistant('')))
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))], hanging], session_id=SID)
    request = harness.request('What is it?', **ASKED)
    tid, running = _turn(request.context), asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(hanging.begun.wait(), 10)
    if stops:
        assert await harness.agent.handle_stop(request)
        await asyncio.wait_for(running, 20)
    else:
        from storage.agent_transcript import last_response

        harness.controller.shutdown_requested = True
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        harness.controller.shutdown_requested = False
        assert _shown(harness) == []
        with engine.begin() as conn:
            turn = store.get_turn(conn, tid)
            assert store.rotate_restart_generation(conn, tid, expected_version=int(turn['version']), streak=1, response_seq=last_response(conn, SID).context_seq)
        harness.new_agent()
        request.context.platform_specific.update({'vibey_resume': True, 'vibey_source_turn_id': tid})
        await asyncio.wait_for(harness.agent.handle_message(request), 20)
    assert _shown(harness) == ['It is 42.'] and not harness.rows('notify') and not harness.rows('error')


@pytest.mark.parametrize('scene', ['told in the first', 'told after the line', 'a task', 'a member in a room'])
async def test_nothing_is_shown_twice_and_nothing_nobody_asked_for(engine, slip, tmp_path, monkeypatch, scene):  # noqa: F811
    how = {'a task': FROM_A_TASK, 'a member in a room': _in_a_room('member')}.get(scene, ASKED)
    tell = (lambda tid: _sent(engine, tid, room=True)) if scene == 'told in the first' else None
    if scene == 'told after the line':
        came = closing_slip.bring_back

        def then(conn, session_id, turn_id, *args, **more):
            line = came(conn, session_id, turn_id, *args, **more)
            conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, sender_turn_id)"
                                 " VALUES ('msg_said', ?, ?, 'room', 'room', 0, '9999-12-27T00:00:00Z', ?)", (SID, SID, turn_id))
            return line

        monkeypatch.setattr(closing_slip, 'bring_back', then)
    harness = await _ends(engine, tmp_path, 'It is 42.', 'It is 42.', how=how, before=tell)
    assert _shown(harness) == [] and len(harness.provider.requests) == (2 if scene == 'told after the line' else 1)


async def test_a_letter_that_joined_his_question_takes_him_nothing(engine, slip, tmp_path):  # noqa: F811
    first = _Held(Done(assistant('', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),))))
    harness = _Harness(engine, tmp_path, 'avibe', [first, [Done(assistant('It is 42.'))], [Done(assistant('Said.'))]], session_id=SID)
    request = harness.request('What is it?', **ASKED)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(first.begun.wait(), 10)
    await _joins(harness, request, 'The build is done.', author='harness')
    first.go.set()
    await asyncio.wait_for(running, 20)
    assert _shown(harness) == ['It is 42.']


@pytest.mark.parametrize('dm, says', [(True, 'It is 42.'), (True, "vibe send telegram::user::7/7 <<'MSG_END'\nIt is 42.\nMSG_END"), (False, 'It is 42.')])
async def test_what_he_asked_in_a_chat_app_goes_to_him_alone(engine, slip, tmp_path, monkeypatch, dm, says):  # noqa: F811
    """To the direct chat in which he asked. In a group others would read what was written for nobody: there it comes to his own chat."""
    carried = AsyncMock(return_value={'ok': True})
    monkeypatch.setattr(speech, 'send_to_room', carried)
    monkeypatch.setattr('core.im_reply.answered', lambda *_: '7')
    monkeypatch.setattr('modules.agents.vibey.agent.has_bound_room', lambda *_: True)
    room = 'telegram::user::7' if dm else 'telegram::channel::-100123'
    harness = await _ends(engine, tmp_path, says, 'Sent.', how=_in_a_room('admin', room))
    assert _shown(harness) == ([] if dm else ['It is 42.'])
    if dm:
        [call] = carried.await_args_list
        assert (call.args[2]['text'], call.args[4].to_key(), call.args[5]) == ('It is 42.', room, '7')
        assert call.kwargs == {'heard': False}  # No command waits to hear what became of a file.
    else:
        assert not carried.await_count


@pytest.mark.parametrize('ended', [False, True])
@pytest.mark.parametrize('where', ['main', 'topic'])
@pytest.mark.parametrize('asks', ['owner', 'member'])
async def test_it_stands_in_the_room_where_he_asked(talk, partner, management_http, tmp_path, published, where, asks, ended):  # noqa: F811
    if ended and where == 'main':
        pytest.skip('A main chat does not end.')
    engine, owner, wakes = talk  # noqa: F811
    bot, bots = partner
    topic = create(owner)
    here, other = (bot.session_id, topic) if where == 'main' else (topic, bot.session_id)
    who = owner if asks == 'owner' else management_http('member')
    send(who, here, 'What is it?', key='q')
    delivery = wakes.pop()
    tid = start(engine, [delivery], tid='turn_q')
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))], [Done(assistant('I told you.'))]], session_id=bot.session_id)
    harness.controller.vibe_agent_store = bots.store
    request = _partner_request(bot, delivery, tid)
    with engine.connect() as conn:
        request.context.platform_specific.update({key: True for key in ('speaks_by_send',) if turn_speech.facts(conn, tid).get(key)})
    if ended:
        real = closing_slip.bring_back

        def then(*args, **more):
            args[0].exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (topic,))
            return real(*args, **more)

        closing_slip.bring_back = then
    try:
        await asyncio.wait_for(harness.agent.handle_message(request), 20)
    finally:
        if ended:
            closing_slip.bring_back = real
    assert end(engine, tid, 'completed', '')

    def words(reader, room):
        return [row['text'] for row in page(reader, room)['messages'] if row['author'] == 'agent' and row['type'] == 'result']

    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT session_id, content_text FROM messages WHERE author='agent' AND type='result'").all() == ([] if ended else [(here, 'It is 42.')])
    if ended:  # He has closed it, and nobody opens it again.
        return
    assert words(owner, other) == [] and words(owner, here) == words(who, here) == ['It is 42.']
    # What the Session says later in the same words is a word of its own: he may have asked something else meanwhile.
    from tests.two_rooms import begin, step

    with engine.begin() as conn:
        wake = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=bot.session_id, state='queued', priority='p1', dispatch_text='It ran.', snapshot=store.message_snapshot(
            scope_id=None, session_id=bot.session_id, platform='avibe', author='harness', source='harness', message_type='harness', text='It ran.'))
    later = await begin(engine, wake, 'turn_later')
    await step(engine, later, 'say', address=bot.handle if where == 'main' else topic, words='It is 42.', person=bot.session_id)
    assert words(owner, here) == ['It is 42.'] * 2


async def test_a_text_that_can_answer_two_rooms_stands_where_fewer_read(talk, partner, management_http, tmp_path):  # noqa: F811
    """He asks in a topic, and beside it in the main chat, which a Viewer reads too."""
    from tests.test_partner_topic_talk import history, steer_main_into_topic

    engine, owner, wakes = talk  # noqa: F811
    bot, _ = partner
    topic = create(owner)
    send(owner, topic, 'What do we pay Zebrafink?')
    both = 'Zebrafink gets 9,000 a month. And it is noon.'
    await steer_main_into_topic(engine, partner, tmp_path, wakes, assistant('', calls=(ToolCallBlock('c1', 'echo', {'text': 'x'}),)), both)
    for reader in (owner, management_http('member'), management_http('viewer')):
        assert '9,000' not in reader('GET', f'/api/sessions/{bot.session_id}/messages').text
    assert history(engine, topic) == [('user', 'What do we pay Zebrafink?'), ('result', both)]


@pytest.mark.parametrize('to', ['this topic', 'the main chat'])
async def test_a_command_for_another_room_of_the_same_partner_stays_whole(talk, partner, tmp_path, to):  # noqa: F811
    """It chose the main chat for it, and he asked here: he sees where it wanted to say it."""
    from tests.test_partner_topic_talk import history, steer_main_into_topic

    engine, owner, wakes = talk  # noqa: F811
    topic = create(owner)
    send(owner, topic, 'What is it?')
    says = _command('It is 42.', topic if to == 'this topic' else partner[0].handle)
    await steer_main_into_topic(engine, partner, tmp_path, wakes, assistant('', calls=(ToolCallBlock('c1', 'echo', {'text': 'x'}),)), says)
    assert history(engine, topic) == [('user', 'What is it?'), ('result', 'It is 42.' if to == 'this topic' else says)]


DIRECT, GROUP = 'telegram::user::7', 'telegram::channel::-100123'


@pytest.mark.parametrize('asked, place', [
    (['main'], 'main'), (['topic'], 'topic'), (['in a Project'], 'in a Project'), ([DIRECT], DIRECT),
    # The narrowest place that asked, wherever he wrote last.
    ([DIRECT, 'main'], DIRECT), (['main', DIRECT], DIRECT), ([DIRECT, 'topic'], DIRECT), ([DIRECT, GROUP], DIRECT),
    (['topic', 'main'], 'topic'), (['in a Project', 'main'], 'in a Project'), (['topic', GROUP], 'topic'),
    (['topic', 'in a Project'], 'topic'), (['in a Project', 'topic'], 'topic'), (['main', 'in a Project', 'topic', 'main'], 'topic'),
    # Of two alike the one he wrote in last.
    (['telegram::user::8', DIRECT], DIRECT), (['in a Project', 'in another'], 'in another'), (['topic', 'in a Project', 'another topic'], 'another topic'),
    # In a group strangers read what cannot be taken back.
    ([GROUP], 'main'), ([GROUP, 'main'], 'main'),
    # An emoji asks nothing.
    (['topic', 'an emoji in another topic'], 'topic'), (['main', 'an emoji in the direct chat'], 'main'),
    # Whoever is no administrator any more reads the answer to his own question and to no other.
    (['telegram::user::9'], 'telegram::user::9'), (['telegram::user::9', 'topic'], 'topic'), (['main', 'telegram::user::9'], 'main'), (['telegram::user::9', DIRECT], DIRECT),
    # What the system wrote itself is no other place: a wait for the quota, a failure or a Retry it goes on from, the line. A comment is one.
    *((['telegram::user::9', f'by {name}'], 'telegram::user::9') for name in ('quota_continuation', 'failure_continuation', RETRY_HARNESS_SOURCE, closing_slip.NET)),
    (['telegram::user::9', f'by {next(iter(SHOW_TRIGGER_KIND.values()))}'], 'main'), (['telegram::user::9', 'by scheduled'], 'main'),
])
async def test_they_stand_in_the_narrowest_place_that_asked(talk, partner, management_http, tmp_path, asked, place):  # noqa: F811
    from storage import projects_service
    from tests.two_rooms import begin, hear

    engine, owner, wakes = talk  # noqa: F811
    bot, _ = partner
    rooms = {'main': bot.session_id}
    for user in '789':
        bind(engine, f'telegram::user::{user}', handle=bot.handle)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE scope_settings SET role=CASE scope_id WHEN 'telegram::user::9' THEN 'member' ELSE 'admin' END WHERE scope_id LIKE 'telegram::user::%'")

    def room(name):
        if name not in rooms:
            (folder := tmp_path / name.replace(' ', '_')).mkdir()
            with engine.begin() as conn:
                project = projects_service.create_project(conn, str(folder), name)['id'] if name.startswith('in ') else None
            rooms[name] = owner('POST', '/api/sessions', payload={'partner': bot.handle, 'project_id': project}).get_json()['id']
        return rooms[name]

    tid = None
    for n, where in enumerate(asked):
        emoji, where = where.startswith('an emoji'), where.removeprefix('an emoji in ').replace('the direct chat', DIRECT)
        if '::' in where or where.startswith('by '):
            how = _in_a_room('admin', where) if '::' in where else dict(author_name=where[3:], metadata={})
            with engine.begin() as conn:
                wake = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=bot.session_id, state='queued', priority='p1', dispatch_text='And?', snapshot=store.message_snapshot(
                    scope_id=None, session_id=bot.session_id, platform='avibe', author='harness', source='harness', message_type='harness', text='And?',
                    author_name=how['author_name'], metadata={**how['metadata'], **({'reaction': True} if emoji else {})}))
        else:
            send(owner, room(where), f'What is it, {n}?', key=f'q{n}')
            wake = wakes[-1]
        if tid:
            await hear(engine, tid, wake)
        else:
            tid = await begin(engine, wake, 'turn_all')
        if emoji:
            with engine.begin() as conn:
                conn.exec_driver_sql("UPDATE messages SET metadata_json=json_set(metadata_json,'$.reaction',json('true')) WHERE id=(SELECT message_id FROM message_deliveries WHERE id=?)", (wake['id'],))
    with engine.connect() as conn:
        address, _number, app = closing_slip._among_fewest(conn, bot.session_id, [tid], closing_slip._heard_last(conn, tid))
    assert (address, app) == ((place, True) if '::' in place else (bot.handle if place == 'main' else rooms[place], False))


async def test_a_chat_app_that_does_not_answer_holds_no_turn_up(engine, slip, tmp_path, monkeypatch, caplog):  # noqa: F811
    async def never(*_args):
        await asyncio.Event().wait()

    monkeypatch.setattr(closing_slip, 'CARRY_SECONDS', 0.1)
    monkeypatch.setattr(speech, 'send_to_room', never)
    monkeypatch.setattr('core.im_reply.answered', lambda *_: '7')
    monkeypatch.setattr('modules.agents.vibey.agent.has_bound_room', lambda *_: True)
    await _ends(engine, tmp_path, 'It is 42.', 'Sent.', how=_in_a_room('admin', 'telegram::user::7'))
    monkeypatch.setattr(speech, 'send_to_room', AsyncMock(return_value={'ok': False, 'code': 'room_unready'}))
    await _ends(engine, tmp_path, 'It is 42.', 'Sent.', how=_in_a_room('admin', 'telegram::user::7'))
    assert 'could not be shown' in caplog.text and 'room_unready' in caplog.text


def _next_turn(world, final, *, tid='turn_two', **more):  # noqa: F811
    with world.chat.engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT * FROM message_deliveries WHERE session_id=? AND state='queued' AND dedupe_key LIKE 'closing_net:%'", (world.chat.sid,)).mappings().one()
    return world.ending(world.turn(tid, delivery=dict(row), told=False), final, **more)


def _on_the_page(world):  # noqa: F811
    return [row['content_text'] for row in world.h.rows('result')]


@pytest.mark.parametrize('first, again, seen', [
    ('It is 42.', 'I have sent it.', ['It is 42.']), (f'It is 42.\n{SLIP}', f'Yes.\n{SLIP}', ['It is 42.']), (SLIP, 'It is 42.', ['It is 42.']),
    ('It is 42.', '{}', []), ('It is 42.', '', []), ('It is 42.', '<silent>x</silent>', []),
    ("vibe send OWN/1 <<'MSG_END'\nIt is 42.\nMSG_END", 'I have sent it.', ['It is 42.']),
])
async def test_the_other_programs_too(world, first, again, seen):  # noqa: F811
    """Claude Code, Codex, OpenCode and Antigravity: the line begins a Turn of its own, and that Turn knows of which it speaks."""
    await world.ending(world.turn(told=False), first.replace('OWN', world.chat.sid))
    assert _on_the_page(world) == [] and len(world.lines()) == 1
    await _next_turn(world, again)
    assert _on_the_page(world) == seen and world.lines() == []
    if seen:
        his = next(row for row in world.chat.owner('GET', f'/api/sessions/{world.chat.sid}/messages').get_json()['messages'] if row['text'] == 'What is left?')
        with world.chat.engine.connect() as conn:
            [word] = speech.spoken(conn, 'turn_two')
        assert word.answers == his['number']


async def test_there_the_line_comes_without_the_news_of_the_slip(world):  # noqa: F811
    """An old chat of Claude Code answered as ever, and read in one input that its last message is a slip and that he saw nothing:
    it wrote its answer into the slip (test machine, 2026-12-31). The news waits for the input behind the line."""
    def news():
        with world.chat.engine.connect() as conn:
            return [json.loads(told or '[]') for told, in conn.exec_driver_sql(
                "SELECT json_extract(terminal_evidence_json,'$.closing.told') FROM session_turns WHERE session_id=? ORDER BY created_at, id", (world.chat.sid,))]

    await world.ending(world.turn(told=False), 'It is 42.')
    assert len(world.lines()) == 1 and news() == [[]]
    await _next_turn(world, 'It is 42.')
    assert _on_the_page(world) == ['It is 42.'] and news() == [[], [closing_slip.NEWS]]


@pytest.mark.parametrize('scene', ['told in the second', 'he spoke in the second', 'a task'])
async def test_there_too_nothing_twice_and_nothing_nobody_asked_for(world, scene):  # noqa: F811
    context = world.turn(told=False)
    if scene == 'a task':
        with world.chat.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE messages SET author='harness' WHERE session_id=?", (world.chat.sid,))
            assert closing_slip.unsaid(conn, world.chat.sid, context.platform_specific['turn_token'], 'It is 42.') is None
        await world.ending(context, 'It is 42.')
        assert world.lines() == [] and _on_the_page(world) == []
        return
    await world.ending(context, 'It is 42.')
    with world.chat.engine.connect() as conn:
        row = dict(conn.exec_driver_sql("SELECT * FROM message_deliveries WHERE session_id=? AND state='queued'", (world.chat.sid,)).mappings().one())
    second = world.turn('turn_two', delivery=row, told=scene == 'told in the second')
    if scene == 'he spoke in the second':
        from tests.test_other_backends_speak import joins

        joins(world.chat, 'turn_two', 'And where?')
    await world.ending(second, 'It is 42.')
    assert _on_the_page(world) == []
    assert len(world.lines()) == (scene == 'he spoke in the second')  # What he has said since is asked about like anything he says.


async def _second(world, final, tid='turn_two'):  # noqa: F811
    assert len(world.lines()) == 1, world.lines()
    await _next_turn(world, final, tid=tid)


async def test_there_what_the_line_was_not_about_is_not_shown(world):  # noqa: F811
    """An administrator wrote in a group, where nobody is owed a word, and the Turn ended on a wait for a wrong name."""
    context = world.turn(told=False)
    with world.chat.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET author='harness', metadata_json=? WHERE session_id=?", (json.dumps(_in_a_room('admin')['metadata']), world.chat.sid))
    await world.ending(context, '{"next": {"a": {"after": "nobody/x", "message": "x"}}}')
    await _second(world, 'I have corrected the wait.')
    assert _on_the_page(world) == []


@pytest.mark.parametrize('first, again', [('{}', 'In the hall.'), ('In the hall.', 'I said so.')])
async def test_there_a_second_question_in_the_same_turn_is_a_question(world, first, again):  # noqa: F811
    """What it had said before he asked it does not answer it, whether the end has words or not."""
    from tests.test_other_backends_speak import joins

    context = world.turn(told=False)
    with world.chat.engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, sender_turn_id)"
                             " VALUES ('msg_first', ?, ?, 'room', 'room', 0, '2026-01-01T00:00:00Z', 'turn_one')", (world.chat.sid, world.chat.sid))
    joins(world.chat, 'turn_one', 'And where is it?')
    await world.ending(context, first)
    await _second(world, again)
    assert _on_the_page(world) == ['In the hall.']


async def test_told_while_it_waits_for_the_lock(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    """A command can be a moment slower than the end of its Turn."""
    from core import workbench_media

    def meanwhile(text, *_args, **_more):
        with engine.connect() as conn:
            tid = conn.exec_driver_sql("SELECT id FROM session_turns WHERE session_id=? AND state!='terminal'", (SID,)).scalar()
        _sent(engine, tid, room=True)
        return {}

    monkeypatch.setattr(workbench_media, 'prepare_reply_media', meanwhile)
    assert _shown(await _ends(engine, tmp_path, 'It is 42.', 'Said.')) == []


async def test_another_program_that_fails_there_says_so_and_no_more(world):  # noqa: F811
    """He sees that it failed, and Retry, as with every Turn: one sentence for one end."""
    from core.backend_failure import emit_backend_failure

    await world.ending(world.turn(told=False), 'It is 42.')
    with world.chat.engine.connect() as conn:
        row = dict(conn.exec_driver_sql("SELECT * FROM message_deliveries WHERE session_id=? AND state='queued'", (world.chat.sid,)).mappings().one())
    await emit_backend_failure(world.h.controller, world.turn('turn_two', delivery=row, told=False), world.chat.backend, 'overloaded')
    [notice] = world.h.rows('notify')
    assert 'overloaded' in notice['content_text'] or json.loads(notice['metadata_json'])['event'] == 'backend_failure'
    assert _on_the_page(world) == []


async def test_a_fault_of_ours_costs_the_turn_nothing_but_the_words(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(speech, 'bring_out', lambda *_, **__: (_ for _ in ()).throw(OSError(28, 'No space left on device')))
    assert _shown(await _ends(engine, tmp_path, 'It is 42.', 'Said.')) == []


async def test_most_turns_pay_one_look_for_it_and_no_writers_lock(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    looked = []
    monkeypatch.setattr(closing_slip, 'bring_out', lambda *_: looked.append(1))
    harness = await _ends(engine, tmp_path, 'Answered.', before=lambda tid: _sent(engine, tid, room=True))
    assert not looked and len(harness.provider.requests) == 1


async def test_the_last_words_are_looked_for_by_index(engine, slip, tmp_path):  # noqa: F811
    """On the longest chat too: every step of the way goes by the Turn or by the place."""
    from sqlalchemy import event

    harness = await _ends(engine, tmp_path, 'It is 42.', 'Said.')
    asked = []

    def note(conn, cursor, statement, parameters, *_):
        asked.append((statement, parameters))

    with engine.connect() as conn:
        event.listen(conn, 'before_cursor_execute', note)
        closing_slip.unsaid(conn, SID, harness.controller.terminals[-1]['turn'], 'Said.')
        event.remove(conn, 'before_cursor_execute', note)
        for statement, parameters in asked:
            if statement.lstrip().upper().startswith(('SELECT', 'WITH')):
                plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters)]
                assert not any(step.startswith('SCAN') and 'json_each' not in step and 'CONSTANT' not in step and 'VIRTUAL' not in step for step in plan), (statement, plan)

