"""A Session that is no partner speaks with ``vibe send`` too, in its own chat, by its own id.

Owner, 2026-12-24: every Session has one main topic and one way of speaking. It is the way for everybody
since 3.3.0. An internal key holds these Sessions back for one version more; with it off nothing about them is different.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from storage import message_deliveries as store, projects_service, room_numbers, rooms, topic_list_setting, turn_speech
from tests.test_partner_topic_talk import create, end, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_bot_prompts import _ROSTER, _context
from tests.two_rooms import begin, hear, step


@pytest.fixture
def chat(talk, tmp_project_folder):  # noqa: F811
    """An ordinary Session of a Project, and the switch that lets it speak."""
    engine, owner, wakes = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_project_folder), 'Work')
    made = owner('POST', '/api/sessions', payload={'agent_backend': 'vibey', 'project_id': project['id']})
    assert made.status_code in (200, 201), made.text
    sid = made.get_json()['id']
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, True)
    return engine, owner, wakes, sid


def rows(engine, sid):
    with engine.connect() as conn:
        return [dict(row) for row in conn.exec_driver_sql(
            "SELECT id, author, type, content_text AS text, scope_id FROM messages WHERE session_id=? ORDER BY created_at, id", (sid,)).mappings()]


def _react(engine, sid, ref):
    """``vibe send --react 👍 REF``, as the Session ``sid``."""
    from types import SimpleNamespace

    from core.handlers.room_reactions import room_reaction

    return room_reaction(SimpleNamespace(emoji='👍', ref=ref),
                         SimpleNamespace(caller_env={'AVIBE_SESSION_ID': sid}, stores=SimpleNamespace(session_engine=engine)))


@pytest.mark.asyncio
async def test_it_answers_where_it_was_asked_and_its_final_message_is_shown_to_nobody(chat):
    engine, owner, wakes, sid = chat
    send(owner, sid, 'What is left?')
    tid = await begin(engine, wakes[0])
    with engine.connect() as conn:
        assert turn_speech.marked(conn, tid)
        asked = room_numbers.number_for(conn, sid, rows(engine, sid)[0]['id'])
    assert asked
    _, word = await step(engine, tid, 'a', address=sid, words='Two things.\n\n---\n[Go on] | [Stop]', number=asked, person=sid)
    assert word.ref == f'{sid}/{word.number}' and word.answers == asked
    assert end(engine, tid, text='Answered.')
    said = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    assert [(row['author'], row['text']) for row in said] == [('user', 'What is left?'), ('agent', 'Two things.')]
    assert said[1]['type'] == 'result' and said[1]['number'] == word.number and said[1]['content']['quick_replies'] == ['Go on', 'Stop']
    # It stands in its Project like every message of this chat, and is unread there.
    question, answer = (next(row for row in rows(engine, sid) if row['text'] == text) for text in ('What is left?', 'Two things.'))
    assert answer['scope_id'] == question['scope_id'] and answer['scope_id'].startswith('avibe::project::')
    assert owner('GET', f'/api/sessions/{sid}/bootstrap').get_json()['unread_count'] == 1


@pytest.mark.asyncio
async def test_a_chat_that_is_only_called_like_a_partner_is_held_back(chat):
    """``ses_vibey`` on the owner's Mac is an ordinary chat of the Agent vibey: no partner has that name."""
    from tests.test_room_revisions import _call
    from tests.test_vibey_agent import _insert_session

    engine, owner, wakes, _ = chat
    with engine.begin() as conn:
        _insert_session(conn, 'ses_vibey', None)
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_name='vibey', visibility='foreground' WHERE id='ses_vibey'")
        turn_speech.set_every_session(conn, False)
        assert turn_speech.snapshot(conn, 'ses_vibey', 'vibey') == '{}' != turn_speech.snapshot(conn, 'ses_main', 'vibey')
    for sid, speaks in (('ses_vibey', False), ('ses_main', True)):
        send(owner, sid, 'What is left?')
        tid = await begin(engine, wakes[-1], tid=f"turn_{sid}")
        with engine.connect() as conn:
            assert turn_speech.marked(conn, tid) is speaks
            assert bool(room_numbers.number_for(conn, sid, rows(engine, sid)[0]['id'])) is speaks
        if not speaks:  # Nor can it change a message or put an emoji on one.
            assert _call(engine, 'vibey/1', 'Changed', session=sid)['code'] == 'not_partner' and _react(engine, sid, 'vibey/1')['code'] == 'no_numbers'


@pytest.mark.asyncio
async def test_a_chat_that_is_only_called_like_a_partner_goes_by_its_own_id(chat, monkeypatch):
    """Its prompt says that its Session id is its address. To a partner its full id is a letter to itself, as before."""
    from core.speech_route import send_room
    from tests.test_speech_route import _request
    from tests.test_vibey_agent import _insert_session

    engine, owner, wakes, _ = chat
    with engine.begin() as conn:
        _insert_session(conn, 'ses_vibey', None)
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_name='vibey', visibility='foreground' WHERE id='ses_vibey'")
    send(owner, 'ses_vibey', 'What is left?')
    tid = await begin(engine, wakes[-1])
    asked = f"/{room_numbers.number_for(engine.connect(), 'ses_vibey', rows(engine, 'ses_vibey')[0]['id'])}"
    for sid, own, letter in (('ses_vibey', ('ses_vibey', 'ses_vibey' + asked, 'vibey' + asked), 'main'), ('ses_main', ('main',), 'ses_main')):
        monkeypatch.setenv('AVIBE_SESSION_ID', sid)
        # Outside of a tool call nobody speaks, and that is said; what is no room of its own goes on as a letter.
        assert [send_room(None, _request(address))['code'] for address in own] == [
            'room_background' if sid == 'ses_vibey' else 'room_no_live_turn'] * len(own)
        assert send_room(None, _request(letter)) is None
    _, word = await step(engine, tid, 'a', address='ses_vibey', words='Two things', person='ses_vibey')
    assert word.destination == 'ses_vibey' and rows(engine, 'ses_vibey')[-1]['text'] == 'Two things'


@pytest.mark.asyncio
async def test_an_answer_to_its_full_id_whose_receipt_is_lost_is_sent_once(chat, monkeypatch, capsys):
    """The command asks again under the same key, and the chat has the words once. A partner's letter to itself is not repeated."""
    import asyncio
    import io
    import sys
    from types import SimpleNamespace

    from core.agent_core.messages import ToolCallBlock
    from core.agent_core.tools.base import CallInstance, ToolResult
    from core.handlers.cli_requests import handle_control_request
    from core.speech_route import ENV
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.agent_core.fakes import assistant
    from tests.test_partner_speech import _running
    from tests.test_speech_route import _tool
    from tests.test_vibey_agent import _insert_session
    from vibe import cli, internal_client
    from vibe.cli_send import cmd_send

    engine, owner, wakes, _ = chat
    sid, asked = 'ses_vibey', []
    with engine.begin() as conn:
        _insert_session(conn, sid, None)
    send(owner, sid, 'What is left?')
    tid = await begin(engine, wakes[-1])
    with engine.connect() as conn:
        ref = f"{sid}/{room_numbers.number_for(conn, sid, rows(engine, sid)[0]['id'])}"
    entry = await SQLiteTranscriptStore(engine).append_response(
        sid, assistant('', calls=(ToolCallBlock('call', 'bash', {'command': 'true'}),)), final=False, turn_id=tid)
    call, loop = CallInstance(sid, entry.row_id, entry.context_seq, 'call'), asyncio.get_running_loop()

    def service(payload, *, timeout, lost=1):
        asked.append(payload['arguments'])
        if payload['arguments']['address'] == 'ses_main':
            raise internal_client.InternalServerTimeout
        response = asyncio.run_coroutine_threadsafe(handle_control_request(SimpleNamespace(config=None), payload), loop).result(30)
        if len(asked) <= lost:
            raise internal_client.InternalServerTimeout
        return response

    monkeypatch.setattr(internal_client, 'control_request_sync', service)

    async def say(address):
        monkeypatch.setattr(sys, 'stdin', io.StringIO('Two things'))
        return await asyncio.to_thread(cmd_send, cli.build_parser().parse_args(['send', address]))

    async def execute(_, ctx):
        monkeypatch.setenv(ENV, ctx.env[ENV])
        monkeypatch.setenv('AVIBE_SESSION_ID', sid)
        assert await say(ref) == 0
        return ToolResult(())

    with _running(tid, call):
        await _tool(tid, call, execute)
    assert len(asked) == 2 and asked[0] == asked[1] and capsys.readouterr().out.startswith('Sent as vibey/')
    assert [row['text'] for row in rows(engine, sid)].count('Two things') == 1
    asked.clear()
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    assert await say('ses_main') == 1 and len(asked) == 1


@pytest.mark.asyncio
async def test_a_comment_on_its_show_page_is_answered_on_the_page_and_in_its_chat(chat, monkeypatch):
    """The comment names no address, only the command that answers it in place. What the Session says besides goes to its chat."""
    import asyncio

    from core.show_session_events import ShowSessionEventStore
    from tests.test_quotes_both_ways import _read
    from vibe import cli, ui_server

    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    engine, owner, wakes, sid = chat
    assert owner('POST', f'/api/show-pages/{sid}/ensure', payload={}).status_code == 200
    pages = ShowSessionEventStore()
    try:
        await ui_server._run_show_event_dispatch(pages.append(sid, {'type': 'human.annotation.created', 'annotation': {
            'intent': 'question', 'comment': 'Why this part?', 'dispatch': True,
            'anchor': {'kind': 'text-range', 'selector': '#part', 'textQuote': 'part'}}}, reserve_dispatch=True))
        wake = wakes.pop()
        tid = await begin(engine, wake)
        with engine.connect() as conn:
            assert wake['session_id'] == sid and turn_speech.marked(conn, tid)
        header = (await asyncio.to_thread(_read, engine, [wake], tid))[0]
        with monkeypatch.context() as patched:  # Where people are named, its line says that it is a comment and no word typed in the chat.
            patched.setattr('tests.test_quotes_both_ways.QUIET', SimpleNamespace(include_time_info=False, include_user_info=True))
            assert ', from <show_evt_' in (await asyncio.to_thread(_read, engine, [wake], tid))[0]
        assert header.startswith('[Input: in Project "Work" (') and sid not in header, header
        [command] = [line.split(' --message-file')[0].split()[1:] for line in wake['dispatch_text'].splitlines() if ' show reply ' in line]
        monkeypatch.setenv('AVIBE_SESSION_ID', sid)
        monkeypatch.setattr(cli, '_prewarm_show_page_session_best_effort', lambda *a, **k: None)
        assert cli.cmd_show_reply(cli.build_parser().parse_args([*command, '--message', 'Because'])) == 0
        await step(engine, tid, 'a', address=sid, words='I changed two parts.', person=sid)
        assert [mark['body'] for mark in pages.active_marks(sid)] == ['Because'] and end(engine, tid, text='Answered.')
    finally:
        pages.close()
    said = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    assert [(row['type'], row['text']) for row in said] == [
        ('annotation', 'Why this part?'), ('annotation', 'Because'), ('result', 'I changed two parts.')]


@pytest.mark.asyncio
@pytest.mark.parametrize('where', ['its chat', 'a partner'])
async def test_who_may_read_an_ordinary_chat_reads_what_began_its_turns(chat, where):
    """What a partner was woken with is between it and who manages it. A chat that is shared shows a Viewer all of it, as it did while
    its answers were final messages: a comment on its page, and what a Task or another Session sent."""
    from storage import messages_service
    from vibe.authorization import AuthorizationContext, instance_owner_context
    from vibe.ui_server import _workbench_payload_for_delivery

    engine, owner, wakes, sid = chat
    sid = sid if where == 'its chat' else 'ses_main'
    for kind in ('annotation', 'harness'):
        with engine.begin() as conn:
            wake = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=sid, state='queued', priority='p1', dispatch_text='Quagga', snapshot=store.message_snapshot(
                scope_id=None, session_id=sid, platform='avibe', author='harness', source='harness', message_type=kind, text=f'Quagga {kind}'))
        tid = await begin(engine, wake, f'turn_{kind}')
        with engine.connect() as conn:
            assert turn_speech.marked(conn, tid)
        assert end(engine, tid, text='')
    whole = ['Quagga annotation', 'Quagga harness']
    for role in ('owner', 'member', 'viewer'):
        reader = instance_owner_context() if role == 'owner' else AuthorizationContext(instance_role=role, is_remote=True, subject='v1')
        sees = whole if role != 'viewer' or where == 'its chat' else ['', '']
        with engine.connect() as conn:
            page = messages_service.list_session_messages(conn, session_id=sid, authorization_context=reader)['messages']
            found = messages_service.find_in_session(conn, session_id=sid, query='Quagga', authorization_context=reader)['total']
        assert ([row['text'] for row in page], found) == (sees, len([each for each in sees if each])), role
        for text, row in zip(whole, page, strict=True):
            frame = json.dumps({'type': 'message.new', 'data': {**row, 'text': text}})
            seen = _workbench_payload_for_delivery(reader, 'message.new', frame)
            assert json.loads(seen)['data']['text'] == (text if sees == whole else ''), role


@pytest.mark.parametrize('sid, sees', [('ses1234567890', True), ('ses_main', False), (None, False)])
def test_who_may_read_an_ordinary_chat_sees_the_commands_it_left_running(sid, sees):
    """The words of a partner can be for another room. What an ordinary Session runs and says stands in its own chat."""
    from storage.job_watch_privacy import project
    from vibe.authorization import AuthorizationContext, instance_owner_context

    row = {'session_id': sid, 'shell_command': 'npm test', 'metadata': {'watch_target': {'kind': 'job', 'job_id': 'job_1', 'speaks_by_send': True}}}
    assert project(row, instance_owner_context()) is row
    seen = project(row, AuthorizationContext(instance_role='viewer', is_remote=True, subject='v1'))
    assert (seen['shell_command'] == 'npm test') is sees


@pytest.mark.asyncio
async def test_there_it_changes_a_message_and_puts_an_emoji_by_its_own_id_too(chat, monkeypatch):
    """The command line and the service take both of its names. A partner's full id stays a letter to itself."""
    from tests.test_room_revisions import _call
    from tests.test_vibey_agent import _insert_session
    from vibe.cli_send import _is_own_room

    engine, owner, wakes, _ = chat
    with engine.begin() as conn:
        _insert_session(conn, 'ses_vibey', None)
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_name='vibey', visibility='foreground' WHERE id='ses_vibey'")
    for sid, name, own in (('ses_vibey', 'vibey', True), ('ses_main', 'main', False)):
        send(owner, sid, 'What is left?')
        tid = await begin(engine, wakes[-1], tid=f'turn_{sid}')
        with engine.connect() as conn:
            asked = room_numbers.number_for(conn, sid, rows(engine, sid)[0]['id'])
        _, word = await step(engine, tid, 'a', address=sid if own else name, words='Two things', person=sid)
        said = word.ref.partition('/')[2]
        monkeypatch.setenv('AVIBE_SESSION_ID', sid)
        assert _is_own_room(name) and _is_own_room(sid) is own
        assert _react(engine, sid, f'{sid}/{asked}')['changed'] is own
        assert _call(engine, f'{sid}/{said}', 'Three things', session=sid)['changed'] is own
        assert _call(engine, f'{name}/{said}', 'Four things', session=sid)['changed']


@pytest.mark.asyncio
async def test_a_session_speaks_to_a_person_only_in_its_own_chat(chat):
    from core.speech import RoomRefused

    engine, owner, wakes, sid = chat
    topic = create(owner, 'main')
    assert rooms.spoken_in(sid, sid) == sid and rooms.spoken_in('ses_main', 'main') == 'ses_main'
    assert rooms.spoken_in('ses_main', topic) == topic
    for other in ('main', topic, 'sesk8m4q2p7x', 'ses_main'):
        assert rooms.spoken_in(sid, other) is None
    assert rooms.spoken_in('ses_main', sid) is None and rooms.spoken_in(None, sid) is None
    send(owner, sid, 'Say it elsewhere')
    tid = await begin(engine, wakes[0])
    for n, other in enumerate(('main', topic)):
        with pytest.raises(RoomRefused, match='room_not_found'):
            await step(engine, tid, f'x{n}', address=other, words='Not mine to say', person=sid)
    assert 'Not mine to say' not in str(rows(engine, 'ses_main') + rows(engine, topic))


@pytest.mark.asyncio
async def test_an_old_chat_is_told_once_that_the_way_has_changed(chat):
    engine, owner, wakes, sid = chat

    async def turn(name):
        send(owner, sid, name, key=name)
        delivery = wakes[-1]
        tid = await begin(engine, delivery, f'turn_{name}')
        with engine.connect() as conn:
            message_id = store.get_delivery(conn, delivery['id'])['message_id']
            return tid, message_id, turn_speech.first_input(conn, message_id)

    def switch(on):
        with engine.begin() as conn:
            turn_speech.set_every_session(conn, on)

    switch(False)
    tid, _, told = await turn('before')
    with engine.begin() as conn:
        assert not told and not turn_speech.marked(conn, tid)
        from storage import messages_service
        messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent', message_type='result', text='The old way', source='agent')
    assert end(engine, tid)
    switch(True)
    tid, _, told = await turn('first')
    assert told
    # Who joins the same Turn does not hear it again.
    send(owner, sid, 'joins', key='joins')
    await hear(engine, tid, wakes[-1])
    with engine.connect() as conn:
        assert not turn_speech.first_input(conn, store.get_delivery(conn, wakes[-1]['id'])['message_id'])
    assert end(engine, tid)
    tid, _, told = await turn('second')
    assert not told and end(engine, tid)
    # Where the final message was shown again for a while, it is news again.
    switch(False)
    tid, _, told = await turn('off')
    assert not told and end(engine, tid)
    switch(True)
    tid, _, told = await turn('on')
    assert told and end(engine, tid)


async def answer_a_script(engine, owner, wakes, sid):
    """Its asker reads nothing but the final message. Returns which news the next Turn is told with."""
    import json

    from storage import messages_service

    send(owner, sid, 'From a script', key=f'script_{sid}')
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, source_kind, created_at, updated_at, metadata_json) "
                             "VALUES (?, 'agent_run', 'running', ?, ?, 'cli', 'n', 'n', '{}')", (f'run_{sid}', sid, wakes[-1]['id']))
    tid = await begin(engine, wakes[-1], f'script_{sid}')
    with engine.begin() as conn:
        assert not turn_speech.marked(conn, tid)
        messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent', message_type='result', text='For the script', source='agent')
    assert end(engine, tid)
    with engine.connect() as conn:
        return json.loads(turn_speech.snapshot(conn, sid, 'vibey')).get('pending')


@pytest.mark.asyncio
async def test_who_has_only_ever_sent_has_shown_no_final_message(chat):
    engine, owner, wakes, sid = chat
    send(owner, sid, 'One', key='one')
    tid = await begin(engine, wakes[-1], 'turn_one')
    await step(engine, tid, 'a', address=sid, words='Yes', person=sid)
    assert end(engine, tid)
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, False)
    send(owner, sid, 'Two', key='two')
    assert end(engine, await begin(engine, wakes[-1], 'turn_two'))
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, True)
        assert 'pending' not in turn_speech.snapshot(conn, sid, 'vibey')
    # Nor to anybody but the script, whose answer is no reason to say so of the ones before it.
    assert await answer_a_script(engine, owner, wakes, sid) == 'asker'


@pytest.mark.parametrize('how', ['refused', 'stopped'])
@pytest.mark.asyncio
async def test_a_turn_that_never_began_does_not_take_the_news_along(chat, how):
    from storage import messages_service

    engine, owner, wakes, sid = chat
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent', message_type='result', text='The old way', source='agent')
    send(owner, sid, 'One', key='one')
    lost = start(engine, [wakes[-1]], 'turn_lost')
    with engine.begin() as conn:
        assert turn_speech.marked(conn, lost)
        store.terminalize_turn(conn, lost, outcome='not_written' if how == 'refused' else 'canceled', settled_by='test', evidence_kind='test', evidence={})
    for key, told in (('two', True), ('three', False)):
        send(owner, sid, key, key=key)
        tid = await begin(engine, wakes[-1], f'turn_{key}')
        with engine.connect() as conn:
            assert turn_speech.first_input(conn, store.get_delivery(conn, wakes[-1]['id'])['message_id']) is told
        assert end(engine, tid)


@pytest.mark.asyncio
async def test_a_fork_is_told_what_its_source_was_not(chat):
    import json

    from storage import messages_service

    engine, owner, wakes, sid = chat

    def fork(name, source, upto):
        """``upto``: the last place in the memory of its source that it took along."""
        with engine.begin() as conn:
            row = dict(conn.exec_driver_sql('SELECT * FROM agent_sessions WHERE id=?', (sid,)).mappings().one())
            row.update(id=name, session_anchor=name, native_session_id=name,
                       metadata_json=json.dumps({'fork_source_session_id': source, 'fork_source_context_seq': upto}))
            conn.exec_driver_sql(f"INSERT INTO agent_sessions ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        return name

    def pending(session):
        with engine.connect() as conn:
            return json.loads(turn_speech.snapshot(conn, session, 'vibey')).get('pending')

    assert pending(sid) is None  # A new chat has nothing to unlearn, nor has its fork.
    new = fork('sesfork0', sid, 0)
    assert pending(new) is None
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent', message_type='result', text='The old way', source='agent', context_seq=1)
    assert pending(new) is None  # It left before that.
    early = fork('sesfork1', sid, 1)
    assert pending(early) and pending(fork('sesfork2', early, 1))
    send(owner, sid, 'Now by send')
    tid = await begin(engine, wakes[-1])
    with engine.connect() as conn:
        heard = conn.exec_driver_sql("SELECT context_seq FROM messages WHERE session_id=? AND content_text='Now by send'", (sid,)).scalar()
    # What the source heard counts for a fork only where the fork took it along: one that left while that Turn still ran
    # did not, whenever it was made.
    assert pending(early) and pending(fork('sesfork3', sid, heard - 1))
    late = fork('sesfork4', sid, heard)
    assert pending(late) is None and pending(fork('sesfork5', late, heard)) is None
    assert pending(fork('sesfork6', late, heard - 1))  # Of all it could have taken along this one left earlier.
    # One that did nothing itself but answer a script goes by what it took along, and by its own answer where that is nothing.
    for source, upto, way in ((sid, heard, 'asker'), (early, 1, 'final'), (new, 0, 'final')):
        assert await answer_a_script(engine, owner, wakes, fork(f'sesscript{upto}', source, upto)) == way

    # A silent Turn of its own, in which a final message would have been shown, does not hide what it took along.
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, False)
    quiet = fork('sesquiet', sid, heard)
    for session in (early, new, quiet):
        send(owner, session, 'Note this, no answer needed')
        silent = await begin(engine, wakes[-1], f'turn_{session}')
        assert end(engine, silent)
        with engine.connect() as conn:
            assert not turn_speech.marked(conn, silent)
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, True)
    assert pending(early) and pending(new) is None and pending(quiet) is None
    with engine.connect() as conn:
        noted = conn.exec_driver_sql("SELECT context_seq FROM messages WHERE session_id=? AND content_text LIKE 'Note this%'", (quiet,)).scalar()
    # Nor does it where a script came after it, in the same chat or in a fork of it.
    for name in (fork('sesafter', quiet, noted), quiet):
        assert await answer_a_script(engine, owner, wakes, name) == 'asker'
    # A word that was sent is no final message that was shown.
    await step(engine, tid, 'a', address=sid, words='Yes', person=sid)
    assert pending(new) is None


@pytest.mark.asyncio
async def test_a_word_stands_under_the_agent_that_said_it(chat, monkeypatch):
    """The Agent of a chat can be changed while a Turn runs: what that Turn still says is not the new one's."""
    from functools import partialmethod

    from tests import two_rooms

    # The loop writes under the Agent it was asked with.
    monkeypatch.setattr(two_rooms.SQLiteTranscriptStore, 'append_response', partialmethod(two_rooms.SQLiteTranscriptStore.append_response, agent_name='first'))
    engine, owner, wakes, sid = chat
    agents = [{'id': f'agt_{name}', 'name': name, 'normalized_name': name, 'backend': 'vibey', 'enabled': 1, 'source': 'test', 'metadata_json': '{}',
               'created_at': 'n', 'updated_at': 'n'} for name in ('first', 'second')]
    with engine.begin() as conn:
        for agent in agents:
            conn.exec_driver_sql(f"INSERT INTO agents ({','.join(agent)}) VALUES ({','.join('?' * len(agent))})", tuple(agent.values()))
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_id='agt_first', agent_name='first' WHERE id=?", (sid,))
    send(owner, sid, 'Who are you?')
    tid = await begin(engine, wakes[-1])

    async def says(name, words):
        await step(engine, tid, name, address=sid, words=words, person=sid)
        with engine.connect() as conn:
            return conn.exec_driver_sql("SELECT json_extract(metadata_json,'$.author_agent_id') FROM messages WHERE session_id=? AND content_text=?", (sid, words)).scalar()

    assert await says('a', 'One') == 'agt_first'
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_id='agt_second', agent_name='second' WHERE id=?", (sid,))
    assert await says('b', 'Two') == 'agt_first'


@pytest.mark.parametrize('held', ['key', 'chat app', 'backend'])
def test_what_holds_it_back_leaves_everything_as_it_was(chat, held):
    engine, owner, wakes, sid = chat
    with engine.begin() as conn:
        if held == 'key':
            turn_speech.set_every_session(conn, False)
        elif held == 'backend':
            turn_speech.set_backend(conn, 'codex', False)
        elif held == 'chat app':
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.exec_driver_sql("UPDATE agent_sessions SET scope_id='slack::channel::C1' WHERE id=?", (sid,))
            turn_speech.set_chat_apps(conn, False)
        assert turn_speech.snapshot(conn, sid, 'codex' if held == 'backend' else 'vibey') == '{}'
    if held == 'key':
        send(owner, sid, 'As before')
        tid = start(engine, wakes)
        with engine.connect() as conn:
            assert not turn_speech.marked(conn, tid)
            assert conn.exec_driver_sql("SELECT count(*) FROM agent_messages WHERE receiver_session_id=?", (sid,)).scalar() == 0


@pytest.mark.asyncio
async def test_a_turn_that_has_begun_is_answered_whatever_the_switch_says_by_now(chat):
    """Its final message is shown to nobody any more, so what it sends must not be refused."""
    engine, owner, wakes, sid = chat
    send(owner, sid, 'What is left?', key='one')
    tid = await begin(engine, wakes[-1])
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, False)
        assert not turn_speech.every_session(conn) and turn_speech.marked(conn, tid)
    _, word = await step(engine, tid, 'a', address=sid, words='Two things.', person=sid)
    assert word.number and word.ref == f'{sid}/{word.number}'
    assert end(engine, tid, text='Answered.')
    send(owner, sid, 'And now?', key='two')
    after = await begin(engine, wakes[-1], 'turn_after')
    assert [(row['author'], row['text']) for row in owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']] == [
        ('user', 'What is left?'), ('agent', 'Two things.'), ('user', 'And now?')]
    with engine.connect() as conn:  # The next one is a Turn as before, and without the key what is said there loses its number.
        assert not turn_speech.marked(conn, after)
        assert room_numbers.number_for(conn, sid, next(row['id'] for row in rows(engine, sid) if row['text'] == 'And now?')) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('before', ['spoke', 'its source spoke', 'its source did not', 'wrote a letter', 'answered a script', 'nothing'])
async def test_who_has_learnt_to_speak_is_told_when_its_final_message_is_shown_again(chat, monkeypatch, before):
    """The switch is turned back, and the chat goes on as it remembers. As a letter its words would come back to itself, and
    he would never see them. Who never spoke that way writes itself a letter, as ever."""
    from core.speech_route import send_room
    from tests.test_agent_messages import _send
    from tests.test_speech_route import _request

    engine, owner, wakes, sid = chat
    if before.startswith('its source'):  # What one it was forked from has done stands in its memory as its own.
        with engine.begin() as conn:
            if before == 'its source spoke':
                conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, sender_turn_id) "
                                     "VALUES ('msg_there', 'sesk8m4q2p7x', 'sesk8m4q2p7x', 'room', 'room', 0, 'n', 'turn_there')")
            conn.exec_driver_sql("""UPDATE agent_sessions SET metadata_json = json_set(metadata_json, '$.fork_source_session_id', 'sesk8m4q2p7x', '$.fork_source_context_seq', 1) WHERE id = ?""", (sid,))
    if before == 'answered a script':  # Its final message was shown while the switch was on, and has a number.
        await answer_a_script(engine, owner, wakes, sid)
        with engine.connect() as conn:
            assert room_numbers.number_for(conn, sid, rows(engine, sid)[-1]['id'])
    send(owner, sid, 'What is left?', key='one')
    tid = await begin(engine, wakes[-1])
    if before == 'spoke':
        await step(engine, tid, 'a', address=sid, words='Two things.', person=sid)
    elif before == 'wrote a letter':
        for receiver in ('ses_main', sid):
            _send(engine, f'out {receiver}', sender=sid, receiver=receiver)
        with engine.begin() as conn:
            assert conn.exec_driver_sql('UPDATE agent_messages SET sender_turn_id=? WHERE sender_session_id=?', (tid, sid)).rowcount == 2
    assert end(engine, tid, text='Answered.')
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, False)
    monkeypatch.setenv('AVIBE_SESSION_ID', sid)
    assert send_room(None, _request(sid)) is None  # Nothing runs: a script of its own wakes it.
    send(owner, sid, 'And now?', key='two')
    await begin(engine, wakes[-1], 'turn_after')
    refused = dict(ok=False, code='room_final_is_read', handle=sid)
    assert send_room(None, _request(sid)) == send_room(None, _request(f'{sid}/1')) == (refused if before in ('spoke', 'its source spoke') else None)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET visibility='background' WHERE id=?", (sid,))
    assert send_room(None, _request(sid)) == ({**refused, 'background': True} if before in ('spoke', 'its source spoke') else None)
    # What it plainly means for itself stays a letter, and so does the word of its Watch.
    assert send_room(None, _request(sid, queue=True)) is send_room(None, _request(sid, later=True)) is None
    monkeypatch.setenv('AVIBE_CALLER_SOURCE', 'watch')
    assert send_room(None, _request(sid)) is None


def test_whether_it_has_spoken_is_looked_up_by_the_pair(chat):
    """In every letter a Session writes to itself while the switch is off, and some have written thousands to others."""
    engine, _, _, sid = chat
    seen = []
    with engine.connect() as conn:
        event.listen(conn, 'before_cursor_execute', lambda _c, _cur, statement, values, *_: seen.append((statement, values)))
        assert turn_speech._has_spoken(conn, sid) is False
        plans = [[row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, values)] for statement, values in list(seen)]
    assert plans == [['SEARCH agent_sessions USING INDEX sqlite_autoindex_agent_sessions_1 (id=?)'],  # Whom it was forked from.
                     ['SEARCH agent_messages USING INDEX ix_agent_messages_pair (sender_session_id=? AND receiver_session_id=?)']]


@pytest.mark.asyncio
async def test_it_can_put_an_emoji_on_his_message(chat):
    engine, owner, wakes, sid = chat
    send(owner, sid, 'Good work')
    tid = await begin(engine, wakes[-1])
    his = rows(engine, sid)[0]['id']
    with engine.connect() as conn:
        number = room_numbers.number_for(conn, sid, his)

    await step(engine, tid, 'a', person=sid)
    assert _react(engine, sid, f'{sid}/{number}')['changed'] and _react(engine, sid, f'sesk8m4q2p7x/{number}')['code'] == 'not_his'
    [message] = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    assert [each['emoji'] for each in message['reactions']] == ['👍']
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, False)
    assert _react(engine, sid, f'{sid}/{number}')['code'] == 'no_numbers'


@pytest.mark.parametrize('agent', [None, 'agt_first'])
@pytest.mark.asyncio
async def test_what_it_said_is_its_own_to_change_whatever_agent_it_has(chat, agent):
    """Product, 2026-12-27: a message belongs to the Session that sent it. A partner's words go the same road."""
    from tests.test_room_revisions import _call

    engine, owner, wakes, sid = chat

    def shown():
        return [(row['text'], row.get('withdrawn')) for row in owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages'] if row['author'] == 'agent']

    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agent_sessions SET agent_id=?, agent_name=NULL WHERE id=?', (agent, sid))
    send(owner, sid, 'What is left?')
    tid = await begin(engine, wakes[-1])
    _, one = await step(engine, tid, 'a', address=sid, words='Two things', person=sid)
    _, two = await step(engine, tid, 'b', address=sid, words='And a third', person=sid)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_id='agt_second' WHERE id=?", (sid,))
    # Both words since his last one, by their numbers. The chat keeps both of what each said.
    assert _call(engine, one.ref, 'Three things', session=sid)['changed'] and _call(engine, two.ref, session=sid)['withdrawn']
    assert shown() == [('Three things', False), ('', True)]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM message_revisions WHERE author_session_id=?", (sid,)).scalar() == 4
    # Not another Session's, and not any more once he has written below it.
    assert _call(engine, one.ref, 'Mine', session='sesk8m4q2p7x')['code'] == 'not_partner'
    send(owner, sid, 'Three?', key='two')
    await hear(engine, tid, wakes[-1])
    assert _call(engine, one.ref, 'Four things', session=sid)['code'] in ('frozen', 'superseded')
    assert shown()[0] == ('Three things', False)


@pytest.mark.asyncio
async def test_what_is_only_shown_as_code_does_not_hold_a_message_and_a_real_picture_does(chat, tmp_project_folder):
    from tests.test_room_revisions import _call

    engine, owner, wakes, sid = chat
    path = tmp_project_folder / 'a.txt'
    path.write_text('a')
    link = f'[a]({path.as_uri()})'
    send(owner, sid, 'How do you send a file?')
    tid = await begin(engine, wakes[-1])
    _, example = await step(engine, tid, 'a', address=sid, words=f'Write `{link}` and it is there', person=sid)
    _, file = await step(engine, tid, 'b', address=sid, words=f'As here: {link}', person=sid)
    # The latest message of the chat, and then one with another below it.
    assert _call(engine, file.ref, 'No file', session=sid)['code'] == 'unsupported_content'
    await step(engine, tid, 'c', address=sid, words='That is all', person=sid)
    assert _call(engine, file.ref, 'No file', session=sid)['code'] == 'unsupported_content'
    assert _call(engine, example.ref, f'Write `!{link}` for a picture', session=sid)['changed'] and _call(engine, example.ref, session=sid)['withdrawn']


@pytest.mark.asyncio
async def test_a_word_he_had_read_rings_again_there_and_he_hears_that_it_is_newer(chat, monkeypatch):
    """As at a partner: read and changed is unread again, at the end, with a ring; unread and changed stays where it is."""
    import asyncio

    from core import revision_events, web_push_notifications as push
    from tests.test_quotes_both_ways import _read
    from tests.test_room_revisions import _call

    engine, owner, wakes, sid = chat
    waits, rang, told = [], [], []
    monkeypatch.setattr(push, 'WEB_PUSH_NOTIFICATION_DELAY_SECONDS', 0)
    monkeypatch.setattr(push, 'ring_again', lambda *what: waits.append(what))
    monkeypatch.setattr(push, 'new_words', lambda *what: None)
    monkeypatch.setattr(push, '_send_to_enabled_subscriptions', lambda payload, **_: rang.append((payload['message_id'], payload['body'])))
    monkeypatch.setattr(revision_events, '_emit', lambda *what: told.append(what))

    def shown():
        return [row['text'] for row in owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages'] if row['author'] == 'agent']

    send(owner, sid, 'What is left?')
    tid = await begin(engine, wakes[-1])
    _, one = await step(engine, tid, 'a', address=sid, words='One', person=sid)
    assert owner('POST', f'/api/sessions/{sid}/mark-read', payload={}).status_code == 200
    _, two = await step(engine, tid, 'b', address=sid, words='Two', person=sid)
    assert _call(engine, one.ref, 'One, corrected', session=sid)['unread'] and 'unread' not in _call(engine, two.ref, 'Two, corrected', session=sid)
    assert shown() == ['One, corrected', 'Two, corrected'] and [what[1:] for what in waits] == [(sid, one.message_id)]
    # Its Project counts one unread more.
    scope = rows(engine, sid)[0]['scope_id']
    assert scope and [data for name, data in told if name == 'inbox.unread.changed'] == [{'session_id': sid, 'scope_id': scope, 'delta': 1}]
    push._ring_again(*waits[0], lambda: True)
    assert [each for each in rang if 'corrected' in each[1]] == [(one.message_id, 'One, corrected')] and shown() == ['Two, corrected', 'One, corrected']
    # His page showed the first one as it was before.
    answer = owner('POST', f'/api/sessions/{sid}/messages', payload={'text': 'All right', 'metadata': {
        'client_message_id': 'all', 'held_revisions': [{'message_id': one.message_id, 'revision': 1}]}})
    assert answer.status_code in (200, 202)
    lines = [line for line in await asyncio.to_thread(_read, engine, wakes[-1:]) if 'revision' in line]
    assert len(lines) == 1 and f'revision 1 of your message {one.number} ("One"). Revision 2 is newer.' in lines[0]


@pytest.mark.asyncio
async def test_only_what_it_sent_is_its_own_to_change_and_nothing_once_the_chat_is_archived(chat):
    """A final message is shown where somebody waits for it on the command line, or by another backend: that has been read."""
    from storage import message_revisions, messages_service

    engine, owner, wakes, sid = chat

    def heads():
        with engine.connect() as conn:
            return conn.exec_driver_sql('SELECT message_id, state FROM message_revision_heads WHERE session_id=?', (sid,)).all()

    with engine.begin() as conn:
        turn_speech.set_every_session(conn, False)
    send(owner, sid, 'What is left?')
    shows_its_final = await begin(engine, wakes[-1])
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, True)
        assert not turn_speech.marked(conn, shows_its_final)
        for turn in ({'turn_id': shows_its_final}, {}):
            row = messages_service.append(conn, session_id=sid, scope_id=rows(engine, sid)[0]['scope_id'], platform='avibe', author='agent',
                                          source='agent', message_type='result', text='Two things', metadata=turn, content={})
            message_revisions.pending(conn, row)
            assert message_revisions.receipt(conn, row, final=True, committed=False, files=False, secrets=False) is None
    assert heads() == [] and end(engine, shows_its_final)
    send(owner, sid, 'And now?', key='two')
    _, word = await step(engine, await begin(engine, wakes[-1], tid='turn_sends'), 'a', address=sid, words='One thing', person=sid)
    assert heads() == [(word.message_id, 'live')]
    with engine.begin() as conn:
        assert message_revisions.author_session(conn, sid) == sid
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (sid,))
        assert message_revisions.author_session(conn, sid) is None


def test_the_internal_door(chat):
    from types import SimpleNamespace

    from vibe import cli

    engine = chat[0]

    def door(*words):
        args = cli.build_parser().parse_args(['bot', 'speaking', '+every', *words])
        answer = cli._bot_speaking_operation(args, SimpleNamespace(caller_env={}, stores=SimpleNamespace(session_engine=engine)))
        return answer['enabled'], answer['changed']

    assert door() == (True, False) and door('off') == (False, True) and door('off') == (False, False) and door('on') == (True, True)
    with engine.connect() as conn:
        assert turn_speech.every_session(conn) and turn_speech.slip_enabled(conn)


def test_its_prompt_says_how_to_speak_and_names_no_session():
    """Thousands of Sessions share this prompt and its cache; one id in it would part them."""
    from core.speaking_texts import speaking_section
    from core.system_prompt_injection import BotPromptInfo
    from core.system_prompt_injection import build_system_prompt_blocks

    def text(**facts):
        return '\n\n'.join(block.text for block in build_system_prompt_blocks(backend='vibey', folder_blocks=[], **facts))

    spoken, before, own_words = text(speaks_by_send=True), text(), speaking_section(None)
    assert own_words in spoken and '<silent>' not in spoken and '<silent>' in before
    assert spoken.partition(own_words)[0] == before.partition('## Silent replies')[0]
    # Changing a message hangs on the switch of topics, so nobody reads of it where the command would refuse.
    changing = ' `vibe send --edit sesabc1234567/50434` changes any of yours since the user last wrote; one they have read notifies again.\n`vibe send --react 👍 sesabc1234567/50433` puts'
    assert changing in text(speaks_by_send=True, topics=True) and '--edit' not in spoken and '--react' not in spoken
    assert text(topics=True) == before
    # A fork of a partner is that partner in every other section, and speaks in its own chat.
    partner = BotPromptInfo(**{**dict.fromkeys(BotPromptInfo.__dataclass_fields__, ''), 'handle': 'product', 'session_id': 'ses_product'})
    for where, own in (('ses_product', True), ('sesfork000001', False)):
        said = text(speaks_by_send=True, topics=True, bot=partner, context=_context(where))
        assert ('vibe send product/' in said) is own and (own_words in said) is not own and ('vibe topic' in said) is own
        assert (changing in said) is not own
    # Its status line comes from its slip: nothing asks for one by command.
    agents = dict(enabled_agents=_ROSTER, context=_context(), speaks_by_send=True)
    assert 'vibe who --all' in text(**agents) and 'vibe who set' not in text(**agents)
    assert '"after": "sesk8m4q2p7x/rc36"' in text(**agents, slip=True) and '{' + 'handle' not in text(**agents, slip=True)


@pytest.mark.parametrize('asked,reached', [
    (dict(source_kind='agent', source_actor='sesk8m4q2p7x'), True), (dict(source_kind='scheduler'), True), (dict(source_kind='watch'), True), (dict(source_kind='callback', source_actor='sesk8m4q2p7x'), True),
    (dict(source_kind='cli'), False), (dict(source_kind='agent'), False), (dict(source_kind='hook'), False), (dict(source_kind=None), False),
    (dict(source_kind='scheduler', post_to='channel'), False), (dict(source_kind='watch', deliver_key='slack::channel::C1'), False),
])
@pytest.mark.asyncio
async def test_only_where_everybody_who_waits_can_be_reached(chat, asked, reached):
    """A script on the command line reads the final message and has no address. Its Turn answers as today, and it joins none that shows none."""
    engine, owner, wakes, sid = chat

    def run(delivery):
        row = dict(id=f'run_{delivery}', run_type='agent_run', status='queued', session_id=sid, delivery_id=delivery, created_at='n', updated_at='n', metadata_json='{}', **asked)
        with engine.begin() as conn:
            conn.exec_driver_sql(f"INSERT INTO agent_runs ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))

    send(owner, sid, 'His word', key='his')
    tid = await begin(engine, wakes[-1])
    send(owner, sid, 'Beside it', key='beside')
    run(wakes[-1]['id'])
    with engine.connect() as conn:
        assert turn_speech.marked(conn, tid) and turn_speech.may_join(conn, tid, [wakes[-1]['id']]) is reached
        assert turn_speech.may_join(conn, 'no such turn', [wakes[-1]['id']])
    assert end(engine, tid)
    # Together with a word of his the Turn is the script's too.
    send(owner, sid, 'And one more', key='more')
    second = start(engine, wakes[-2:], 'turn_second')
    with engine.connect() as conn:
        assert turn_speech.marked(conn, second) is reached


@pytest.mark.asyncio
@pytest.mark.parametrize('metadata,posted,visible', [
    ('{"no_reply":true}', '', False), ('{"no_reply":false}', '', True), ('{}', '', True),
    ('{"no_reply":true}', 'channel', True), ('{"no_reply":"true"}', '', True),
])
async def test_an_empty_cli_final_is_only_a_slip_when_no_answer_is_wanted(chat, tmp_path, metadata, posted, visible):
    # Feed the dispatcher the facts actually claimed for this delivery, not the policy of the previous Turn.
    from core.message_output import terminal_turn_output
    from tests.test_vibey_agent import _context as turn_context, _Harness

    engine, owner, wakes, sid = chat
    send(owner, sid, 'From the command line', key='script')
    delivery = wakes[-1]['id']
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, source_kind, created_at, updated_at, metadata_json, post_to) "
                             "VALUES ('run_cli', 'agent_run', 'running', ?, ?, 'cli', 'n', 'n', ?, ?)", (sid, delivery, metadata, posted))
    tid = await begin(engine, wakes[-1])
    context = turn_context('avibe', sid, turn_id=tid, delivery_id=delivery)
    with engine.connect() as conn:
        facts = turn_speech.facts(conn, tid)
    context.platform_specific.update(facts)
    harness = _Harness(engine, tmp_path, 'avibe', [], session_id=sid)
    await harness.controller.emit_agent_message(context, 'result', '{}', output=terminal_turn_output())
    assert [row['text'] for row in rows(engine, sid) if row['type'] == 'result'] == ['{}'] * visible
    assert bool(facts.get('slip')) is not visible
    if visible:
        assert harness.controller.terminal_texts == ['{}']


@pytest.mark.parametrize('asked,told', [
    (dict(source_kind='cli'), 'in this Turn the user sees your final message, and it is also the answer to this'),
    (dict(source_kind='cli', no_reply=True), None),
    (dict(source_kind='cli', post_to='channel'), None), (dict(source_kind='cli', deliver_key='slack::channel::C1'), None),  # Read somewhere else.
    (dict(source_kind=None), 'in this Turn the user sees your final message'), (dict(source_kind=None, post_to='channel'), None),  # Nobody knows who asked.
    (dict(source_kind='agent', source_actor='sesk8m4q2p7x'), None), (dict(source_kind='scheduler'), None),
])
@pytest.mark.parametrize('every', [True, False])
def test_an_input_without_an_address_says_who_reads_the_final_message(chat, asked, told, every):
    engine, _, _, sid = chat
    asked = dict(asked)
    spec = dict(task_execution_id='run_1', source_kind=asked['source_kind'], no_reply=asked.pop('no_reply', False))
    row = dict(id='run_1', run_type='agent_run', status='queued', session_id=sid, created_at='n', updated_at='n',
               metadata_json=json.dumps({'no_reply': spec['no_reply']}), **asked)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"INSERT INTO agent_runs ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        turn_speech.set_every_session(conn, every)  # Who never speaks with the command reads what it always has.
    with engine.connect() as conn:
        assert turn_speech.final_is_read(conn, sid, [spec]) == ({'run_1': told} if told and every else {})
    with engine.begin() as conn:  # In the background the user has it not before his eyes: only who asked reads it.
        conn.exec_driver_sql("UPDATE agent_sessions SET visibility='background' WHERE id=?", (sid,))
        waits = told and 'the answer' in told
        assert turn_speech.final_is_read(conn, sid, [spec]) == ({'run_1': 'in this Turn your final message is the answer to this'} if waits and every else {})


@pytest.mark.asyncio
async def test_who_is_near_does_not_speak_in_its_chat(chat, tmp_path):
    """A Session of another Project, a fork of this one, and a command it left behind when its Turn had ended."""
    from core.speech import RoomRefused

    engine, owner, wakes, sid = chat
    (tmp_path / 'other').mkdir()
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path / 'other'), 'Other')
    neighbour = owner('POST', '/api/sessions', payload={'agent_backend': 'vibey', 'project_id': project['id']}).get_json()['id']
    for other in (neighbour, 'sesafork0001'):
        assert rooms.spoken_in(other, sid) is None and rooms.spoken_in(sid, other) is None and rooms.spoken_in(other, other) == other
    send(owner, neighbour, 'Tell the other one', key='near')
    turn = await begin(engine, wakes[-1], 'turn_near')
    with pytest.raises(RoomRefused, match='room_not_found'):
        await step(engine, turn, 'x', address=sid, words='From next door', person=neighbour)
    send(owner, sid, 'Start it and tell me', key='own')
    turn = await begin(engine, wakes[-1], 'turn_own')
    await step(engine, turn, 'a', address=sid, words='Started', person=sid)
    assert end(engine, turn)
    with pytest.raises(RoomRefused, match='room_no_live_turn'):
        await step(engine, turn, 'late', address=sid, words='It is done', person=sid)
    assert [row['text'] for row in rows(engine, sid) if row['author'] == 'agent' and row['text']] == ['Started']


@pytest.mark.asyncio
async def test_what_he_hears_of_one_answer(chat):
    """One unread for one answer, whatever the final message says."""
    from storage import messages_service

    engine, owner, wakes, sid = chat
    send(owner, sid, 'What is left?')
    turn = await begin(engine, wakes[-1])
    await step(engine, turn, 'a', address=sid, words='Two things.', person=sid)
    assert end(engine, turn, text='Two things are left, as I said.')
    with engine.connect() as conn:
        shown = [row for row in rows(engine, sid) if row['author'] == 'agent' and row['type'] in messages_service.TRANSCRIPT_TYPES]
        assert [row['text'] for row in shown] == ['Two things.'] and messages_service.unread_counts_by_session(conn)[sid] == 1


def test_a_run_from_no_session_is_one_whose_asker_has_no_address(tmp_path):
    """So terminal_bench reads its final text as before: it takes the Session out of the environment, and ``cli`` is not reached."""
    from scripts.terminal_bench import runner
    from vibe.cli_agent import _agent_run_source_from_caller

    assert _agent_run_source_from_caller(None)[:2] == ('cli', None)
    assert 'result_text' in Path(runner.__file__).read_text(encoding='utf-8')  # What it reads; once it does not, this can go.


@pytest.mark.asyncio
async def test_a_run_says_that_its_answer_is_a_letter(chat, tmp_path):
    """An empty result must not look as if nothing had been answered. Who asked has the letter; the Run names it."""
    from storage.background import SQLiteBackgroundTaskStore
    from vibe import cli

    engine, owner, wakes, sid = chat
    send(owner, sid, 'Do it', key='one')
    tid = await begin(engine, wakes[-1])
    with engine.begin() as conn:
        for number, (receiver, turn) in enumerate((('sesk8m4q2p7x', tid), ('sesother12345', tid), ('sesk8m4q2p7x', 'another')), 501):
            conn.exec_driver_sql("INSERT INTO agent_messages (number, sender_session_id, receiver_session_id, wished, reply_wanted, created_at, sender_turn_id) "
                                 "VALUES (?, ?, ?, 'now', 0, 'n', ?)", (number, sid, receiver, turn))
    run = dict(id='run_1', run_type='agent_run', status='succeeded', session_id=sid, source_kind='agent', source_actor='sesk8m4q2p7x',
               delivery_id=wakes[-1]['id'], metadata={'turn_id': tid}, result_text='')
    assert end(engine, tid)
    store_ = SQLiteBackgroundTaskStore(Path(engine.url.database))
    try:
        shown = cli._cli_run_result_payload(store_, run, include_withheld_reason=True)
        assert shown['answered_with'] == [f'{sid}/501'] and 'vibe send' in shown['note'] and 'result_text' not in shown
        assert shown['result_withheld_reason'] is None
        assert 'note' not in cli._cli_run_result_payload(store_, {**run, 'status': 'failed', 'error': 'x'})
        assert 'answered_with' not in cli._cli_run_result_payload(store_, {**run, 'source_kind': 'watch'})
    finally:
        store_.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('said', ['a word', 'a letter', 'nothing', 'as before'])
async def test_the_page_of_runs_says_where_its_words_stand(chat, said):
    engine, owner, wakes, sid = chat
    if said == 'as before':
        with engine.begin() as conn:
            turn_speech.set_every_session(conn, False)
    send(owner, sid, 'Do it', key='one')
    tid = await begin(engine, wakes[-1])
    if said == 'a word':
        await step(engine, tid, 'say', address=sid, words='It is done', person=sid)
        await step(engine, tid, 'more', address=sid, words='And this', person=sid)
    if said == 'a letter':
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO agent_messages (number, sender_session_id, receiver_session_id, wished, reply_wanted, created_at, sender_turn_id) "
                                 "VALUES (501, ?, 'sesk8m4q2p7x', 'now', 0, 'n', ?)", (sid, tid))
    assert end(engine, tid)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, source_kind, created_at, updated_at, metadata_json) "
                             "VALUES ('run_1', 'agent_run', 'succeeded', ?, 'agent', 'n', 'n', ?)", (sid, json.dumps({'turn_id': tid})))
    run = owner('GET', '/api/harness/runs/run_1').get_json()['run']
    page = {row['text']: row['id'] for row in owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']}
    assert run.get('said', 'no such fact') == {
        'a word': {'session_id': sid, 'message_id': page.get('It is done')}, 'a letter': {'session_id': sid, 'message_id': None},
        'nothing': None, 'as before': 'no such fact'}[said]


@pytest.mark.parametrize('every', [False, True])
@pytest.mark.asyncio
async def test_who_asked_is_told_and_who_may_read_reads(chat, management_http, every):  # noqa: F811
    """A Member asks in a chat of a Project, a viewer watches: both roads of the answer reach the same people."""
    from core.message_mirror import persist_agent_message
    from core.web_push_notifications import _metadata_user_keys, _web_push_owner_metadata_for_message

    engine, owner, wakes, sid = chat
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, every)
    send(owner, sid, 'The owner asks first', key='first')
    first = await begin(engine, wakes[-1], 'turn_first')
    end(engine, first)
    member, viewer = management_http('member'), management_http('viewer')
    send(member, sid, 'What is left?', key='member')
    turn = await begin(engine, wakes[-1])
    if every:
        await step(engine, turn, 'a', address=sid, words='Two things.', person=sid)
    else:
        persist_agent_message(_context_of(engine, sid, turn), 'result', 'Two things.', native_message_id=turn)
    end(engine, turn, text='Two things.')
    answer, = [row for row in rows(engine, sid) if row['author'] == 'agent' and row['text']]
    with engine.connect() as conn:
        room, told = _web_push_owner_metadata_for_message(conn, answer['id'])
    assert room == sid and _metadata_user_keys(told) == _metadata_user_keys(_metadata(engine, wakes[-1]['id'])) != []
    for reader in (owner, member, viewer):
        said = reader('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
        assert [row['text'] for row in said] == ['The owner asks first', 'What is left?', 'Two things.']
        assert [row['text'] for row in said if row['type'] == 'result'] == ['Two things.']
    # Watching is no asking: what a viewer says is refused as before, on either road.
    assert viewer('POST', f'/api/sessions/{sid}/messages', payload={'text': 'Me too'}).status_code == 403


def _metadata(engine, message_id):
    import json

    with engine.connect() as conn:
        return json.loads(conn.exec_driver_sql('SELECT metadata_json FROM messages WHERE id=?', (message_id,)).scalar())


def _context_of(engine, sid, turn):
    from modules.im import MessageContext

    with engine.connect() as conn:
        scope = conn.exec_driver_sql('SELECT scope_id FROM agent_sessions WHERE id=?', (sid,)).scalar()
    project = scope.rpartition('::')[2]
    return MessageContext(user_id='local', channel_id=project, platform='avibe', platform_specific={
        'agent_session_id': sid, 'workbench_session_id': sid, 'turn_token': turn})
