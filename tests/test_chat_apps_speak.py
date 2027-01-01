"""A Session of a chat app speaks with ``vibe send`` too: its word is committed first, and then carried there once."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.message_output import terminal_turn_output
from core.speech import spoken
from core.speech_route import TURN
from storage import message_deliveries as store, turn_speech
from storage.settings_service import upsert_scope
from tests.test_other_backends_speak import asks, submit
from tests.test_cli_send import invoke  # noqa: F401
from tests.test_partner_topic_talk import accept, end, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import NOW, _Harness, _context, published  # noqa: F401

SID = 'sesthere'
WORDS = 'Two things.\n\n---\n[Go on] | [Stop]'


@pytest.fixture
def there(talk, tmp_path, monkeypatch):  # noqa: F811
    engine, _, _ = talk
    with engine.begin() as conn:
        scope = upsert_scope(conn, platform='telegram', scope_type='channel', native_id='C1', now=NOW)
        conn.exec_driver_sql(
            "INSERT INTO agent_sessions (id, scope_id, agent_name, agent_backend, agent_variant, session_anchor, workdir, native_session_id, status, "
            "visibility, pinned, agent_status, metadata_json, created_at, updated_at, last_active_at) VALUES (?, ?, 'other', 'codex', 'codex', ?, '/tmp', "
            "'', 'active', 'foreground', 0, 'idle', '{}', ?, ?, ?)", (SID, scope, SID, NOW, NOW, NOW))
        turn_speech.set_every_session(conn, True)
        turn_speech.set_backend(conn, 'codex', True)
        turn_speech.set_chat_apps(conn, True)
    h = _Harness(engine, tmp_path, 'telegram', [], session_id=SID)
    h.controller.session_turns.in_flight = {}
    h.controller.im_client.shows_title = lambda *_, **__: True
    for name, value in (('AVIBE_SESSION_ID', SID), ('AVIBE_CALLER_BACKEND', 'codex'), ('AVIBE_CALLER_PLATFORM', 'telegram')):
        monkeypatch.setenv(name, value)
    return SimpleNamespace(engine=engine, h=h, scope=scope, app=h.controller.im_client)


def begin(there, tid='turn_there', text='What is left?', platform='telegram'):
    """``platform``: where he wrote it, which is where he is answered."""
    with there.engine.begin() as conn:
        row = store.insert_delivery(
            conn, delivery_id='dlv_' + tid, session_id=SID, priority='p3', state='reserved', dispatch_text=text,
            snapshot=store.message_snapshot(scope_id=there.scope, session_id=SID, platform=platform, author='user', source='user',
                                            message_type='user', text=text, author_id='u1', author_name='Alex'))
        store.claim_start_batch(conn, turn_id=tid, session_id=SID, backend='codex', deliveries=[row], dispatch_text=text)
        assert accept(conn, tid)
    context = _context(platform, SID, turn_id=tid, delivery_id='dlv_' + tid)
    context.platform_specific['speaks_by_send'] = True
    there.h.controller.session_turns.in_flight[SID] = SimpleNamespace(logical_turn_id=tid, context=context)
    return tid, row


def kept(there):
    """What stands in the record from the Agent, and whether it is out."""
    with there.engine.connect() as conn:
        return [(row.type, row.content_text, 'kind' in json.loads(row.content_json or '{}')) for row in conn.exec_driver_sql(
            "SELECT type, content_text, content_json FROM messages WHERE session_id=? AND author='agent' ORDER BY created_at, id", (SID,))]


async def ask(there, request):
    from core.handlers.cli_requests import handle_control_request

    return (await handle_control_request(there.h.controller, request.to_payload()))['payload']


@pytest.mark.asyncio
async def test_it_says_its_word_there_once_and_its_final_message_to_nobody(there, published):  # noqa: F811
    tid, _ = begin(there)
    first = asks(SID, message=WORDS)
    word = await ask(there, first)
    assert word == dict(ok=True, kind='room', address=SID, number=word['number']) and word['number'] > 0
    assert there.app.sent == ['Two things.'] and kept(there) == [('result', 'Two things.', True)]
    # It stands in its chat app, so no page is told of a new message, and no bell rings.
    assert not [event for event in published if event[0] in ('session.message', 'message.new', 'session.activity', 'inbox.session.updated')]
    assert await ask(there, first) == word and len(there.app.sent) == 1  # Its receipt was lost: not said again.
    with there.engine.connect() as conn:
        assert [(each.destination, each.number) for each in spoken(conn, tid)] == [(SID, word['number'])]
    context = _context('telegram', SID, turn_id=tid, delivery_id='dlv_' + tid)
    context.platform_specific.update(agent_session_target={'id': SID, 'agent_backend': 'codex'}, speaks_by_send=True)
    await there.h.controller.emit_agent_message(context, 'assistant', 'First I look around.')
    await there.h.controller.emit_agent_message(context, 'result', 'All done.', output=terminal_turn_output())
    assert len(there.app.sent) == 1
    assert [(kind, text) for kind, text, _ in kept(there)][1:] == [('assistant', 'First I look around.'), ('assistant', 'All done.')]
    assert end(there.engine, tid)
    assert (await ask(there, asks(SID)))['code'] == 'room_no_live_turn' and len(there.app.sent) == 1


def answers_with(there, raises=None, returns=None):
    """What the app does with every form of a message: how many it was given, and none is confirmed."""
    given = []

    async def give(context, text=None, *args, **kwargs):
        given.append(text or kwargs.get('file_path'))
        if raises:
            raise raises
        return returns

    for name in ('send_message', 'send_markdown_message', 'send_message_with_buttons', 'upload_file_from_path'):
        setattr(there.app, name, give)
    return given


@pytest.mark.asyncio
async def test_a_mark_of_its_models_own_search_is_not_kept_with_a_word_that_did_not_get_there(there, published):  # noqa: F811
    begin(there)
    given = answers_with(there)
    await ask(there, asks(SID, message='Out now.<grok type="render_inline_citation" citation_id="6" />'))
    assert set(given) == {'Out now.'} and [text for _, text, _ in kept(there)] == ['Out now.']


@pytest.mark.asyncio
@pytest.mark.parametrize('silence', [dict(raises=TimeoutError('no answer')), dict(returns=None), dict(returns='')], ids=['no-answer', 'nothing', 'no-id'])
async def test_silence_ends_it_and_the_word_is_said_to_be_uncertain(there, published, silence):  # noqa: F811
    """It may have arrived. Each further form of it, without buttons or as a file, would be one more copy in the room."""
    begin(there)
    given = answers_with(there, **silence)
    request = asks(SID, message=WORDS)
    unsure = dict(ok=False, code='room_not_confirmed', app='telegram')
    assert await ask(there, request) == unsure
    assert len(given) == 1 and kept(there) == [('assistant', WORDS, False)]
    assert await ask(there, request) == unsure and len(given) == 1


@pytest.mark.asyncio
async def test_a_refusal_goes_on_to_the_next_form_and_is_told_as_one(there, published):  # noqa: F811
    from modules.im.base import SendRejected

    begin(there)
    given = answers_with(there, raises=SendRejected('chat is closed'))
    request, refused = asks(SID, message=WORDS), dict(ok=False, code='room_refused', app='telegram', reason='chat is closed')
    assert await ask(there, request) == refused
    tries = len(given)
    assert tries > 1 and kept(there) == [('assistant', WORDS, False)]
    with there.engine.begin() as conn:  # What the app said stands with the word, wherever its Session is by now.
        conn.exec_driver_sql("UPDATE agent_sessions SET visibility='background' WHERE id=?", (SID,))
    assert await ask(there, request) == refused and len(given) == tries


@pytest.mark.asyncio
async def test_while_a_part_of_it_is_on_its_way_nobody_knows(there, published, tmp_path):  # noqa: F811
    """The words are there, the app still has the file, and the command is given again. Then it refuses the file."""
    from modules.im.base import SendRejected

    note = tmp_path / 'note.txt'
    note.write_text('hello')
    begin(there)
    request, meanwhile = asks(SID, message=f'Here [note.txt](file://{note})'), []

    async def holds(*_, **__):
        meanwhile.append(await ask(there, request))
        raise SendRejected('too big')

    there.app.upload_file_from_path = holds
    said = await ask(there, request)
    assert meanwhile == [dict(ok=False, code='room_not_confirmed', app='telegram')]
    assert said['ok'] and said['lost_files'] == ['note.txt (too big)'] and await ask(there, request) == said and len(meanwhile) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('text_there', [True, False])
async def test_a_long_text_whose_document_got_no_id_is_not_said_to_be_there(there, published, monkeypatch, text_there):  # noqa: F811
    from modules.im.base import SendRejected

    begin(there)
    given = answers_with(there, **(dict(returns='im-1') if text_there else dict(raises=SendRejected('no'))))

    async def nameless(*_, **__):
        given.append('the document')
        return ''

    there.app.upload_markdown = nameless
    dispatcher = there.h.controller.message_dispatcher
    monkeypatch.setattr(dispatcher, '_result_within_limit', lambda *_: False)
    monkeypatch.setattr(dispatcher, '_should_split_long_result', lambda *_: False)
    said = await ask(there, asks(SID))
    assert given.count('the document') == 1 and given[-1] == 'the document'
    assert said['unconfirmed'] == ['result.md with the full text'] if text_there else said['code'] == 'room_not_confirmed'


@pytest.mark.asyncio
async def test_a_word_goes_where_its_turn_came_from_or_nowhere(there, published):  # noqa: F811
    """He writes into this chat on the page: the answer stands on the page, and not before everybody in the room."""
    tid, _ = begin(there, platform='avibe')
    assert (await ask(there, asks(SID)))['ok'] and [channel for channel, _, _ in there.app.routes] == [SID]  # The page, not C1.
    assert kept(there) == [('result', 'Two things', True)]
    with there.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT platform FROM messages WHERE session_id=? AND author='agent'", (SID,)).scalar() == 'avibe'
    for live in (None, SimpleNamespace(logical_turn_id='another', context=_context('telegram', SID, turn_id='another', delivery_id=''))):
        there.h.controller.session_turns.in_flight = {SID: live} if live else {}
        assert (await ask(there, asks(SID)))['code'] == 'room_no_live_turn' and len(there.app.sent) == 1 and len(kept(there)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('taken', [True, False])
async def test_a_file_that_did_not_get_there_is_named(there, published, tmp_path, taken):  # noqa: F811
    note = tmp_path / 'note.txt'
    note.write_text('hello')
    begin(there)
    there.app.fail_uploads = 0 if taken else 5
    request = asks(SID, message=f'Here [note.txt](file://{note})')
    said = await ask(there, request)
    assert said['ok'] and said.get('unconfirmed') == (None if taken else ['note.txt']) and len(there.app.sent) == 1
    assert await ask(there, request) == said and len(there.app.sent) == 1  # Asked again: the same, and nothing is sent.


@pytest.mark.asyncio
@pytest.mark.parametrize('words, said', [
    ('It is Tuesday.\n\n![sun.png]({0})\n\n[note.txt]({0})', 'It is Tuesday.'), ('See [note.txt]({0}).', 'See note.txt.'),
    ('[note.txt]({0})', 'note.txt')])
async def test_a_file_is_not_named_above_itself(there, published, tmp_path, words, said):  # noqa: F811
    """The owner's first try in Slack, 2026-12-29: under the words both names stood once more, and then came the files."""
    note = tmp_path / 'note.txt'
    note.write_text('hello')
    begin(there)
    assert (await ask(there, asks(SID, message=words.format(f'file://{note}'))))['ok']
    assert [text.strip() for text in there.app.sent] == [said]


@pytest.mark.asyncio
@pytest.mark.parametrize('order, said', [
    ('W F C', 'Which one?'), ('W C F', None), ('F W C', 'Which one?'), ('F C', 'note.txt'), ('W C', 'Which one?'), ('W F', 'Which one?')])
async def test_the_choices_are_there_wherever_the_file_stands(there, published, tmp_path, order, said):  # noqa: F811
    """As buttons at the end; with something below them they stay a line of the text, as always."""
    note, given = tmp_path / 'note.txt', []
    note.write_text('hello')
    begin(there)

    async def give(context, text, keyboard=None, **_):
        given.append((text.strip(), [button.text for row in keyboard.buttons for button in row] if keyboard else []))
        return 'm1'

    there.app.send_markdown_message = give
    part = {'W': 'Which one?', 'F': f'[note.txt](file://{note})', 'C': '---\n[Yes] | [No]'}
    assert (await ask(there, asks(SID, message='\n\n'.join(part[each] for each in order.split()))))['ok']
    assert given == ([(said, ['Yes', 'No'] if 'C' in order else [])] if said else [('Which one?\n\n---\n[Yes] | [No]', [])])


@pytest.mark.asyncio
async def test_a_part_of_it_that_is_there_is_no_refusal(there, published, monkeypatch):  # noqa: F811
    """Two parts, and the app refuses the second one. The whole of it as a file would say the first part twice."""
    from core.message_dispatcher import _ResultSplit
    from modules.im.base import SendRejected

    begin(there)
    given = []

    async def give(context, text=None, *args, **kwargs):
        given.append(text)
        if len(given) == 2:
            raise SendRejected('too much')
        return 'im-1'

    for name in ('send_message', 'send_markdown_message', 'send_message_with_buttons', 'upload_file_from_path', 'upload_markdown'):
        setattr(there.app, name, give)
    dispatcher = there.h.controller.message_dispatcher
    monkeypatch.setattr(dispatcher, '_result_within_limit', lambda *_: False)
    monkeypatch.setattr(dispatcher, '_should_split_long_result', lambda *_: True)
    monkeypatch.setattr(dispatcher, '_plan_result_split_for_context', lambda *_: _ResultSplit(chunks=['One.', 'Two.'], links_whole=True))
    assert (await ask(there, asks(SID)))['code'] == 'room_not_confirmed' and given == ['One.', 'Two.']


@pytest.mark.asyncio
async def test_what_never_left_is_not_out_and_stands_where_it_would_have_gone(there, published, monkeypatch):  # noqa: F811
    tid, _ = begin(there)
    there.h.controller.session_turns.in_flight[SID].context.platform_specific['suppress_delivery'] = True
    request = asks(SID)
    for _ in range(2):  # Kept here alone: it has its display, and nobody there has read it.
        assert (await ask(there, request))['code'] == 'room_not_confirmed' and there.app.sent == []
    context = there.h.controller.session_turns.in_flight[SID].context
    context.platform = 'avibe'

    async def dies(*_, **__):
        raise RuntimeError('the service dies here')

    monkeypatch.setattr(there.h.controller, 'emit_agent_message', dies)
    assert await ask(there, asks(SID, message='On the page')) == dict(ok=False, code='room_not_confirmed', app='avibe')
    with there.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT platform FROM messages WHERE content_text='On the page'").scalar() == 'avibe'


def test_one_in_the_background_has_nobody_there(there):
    with there.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET visibility='background' WHERE id=?", (SID,))
        assert turn_speech.chat_app(conn, SID) is None and not turn_speech.speaks(conn, SID)


@pytest.mark.asyncio
@pytest.mark.parametrize('text, shown', [('bash {"command": "vibe send sesthere"}', False), ('bash {"command": "ls"}', True)])
async def test_the_line_of_the_command_does_not_say_it_twice(there, published, text, shown):  # noqa: F811
    begin(there)
    context = there.h.controller.session_turns.in_flight[SID].context
    await there.h.controller.emit_agent_message(context, 'toolcall', text)
    assert bool(there.app.sent) is shown


def test_only_with_the_key_of_the_chat_apps(there):
    with there.engine.begin() as conn:
        assert turn_speech.speaks(conn, SID)
        turn_speech.set_chat_apps(conn, False)
        assert not turn_speech.speaks(conn, SID)
    tid, _ = begin(there)
    with there.engine.connect() as conn:
        assert not turn_speech.marked(conn, tid)


def test_the_line_above_his_words_names_where_to_answer(there):
    from tests.test_quotes_both_ways import _read

    tid, row = begin(there)
    first = _read(there.engine, [row], tid)[0]
    assert first.startswith(f'[Topic {SID}') and f'{SID}/' not in first


def test_the_line_says_who_wrote_and_where_and_how_to_answer():
    from core.agent_input import AgentInputMetadata, RoomInputEntry

    origin = {'platform': 'slack', 'room': 'slack::channel::C1', 'channel_name': 'tea', 'message_id': '17.2', 'sender_name': 'Alex', 'sender_id': 'U7', 'role': 'member'}
    config = SimpleNamespace(include_time_info=False, include_user_info=True)
    line = AgentInputMetadata(room=RoomInputEntry(SID), im_origin=origin, user_id='U7', user_name='Alex', speaks_by_send=True).render('Hello', config)
    assert line == f'[Topic {SID}, IM slack room=slack::channel::C1 channel="tea" message=17.2 sender="Alex"<U7> role=member]\nHello'


@pytest.mark.asyncio
async def test_what_stands_there_is_not_changed_and_the_reason_is_true(there, published, invoke, monkeypatch):  # noqa: F811
    from core.control_requests import result
    from tests.test_room_revisions import _call

    monkeypatch.setenv('AVIBE_SESSION_ID', SID)  # ``invoke`` is somebody else's shell.
    begin(there)
    word = await ask(there, asks(SID))
    refused = _call(there.engine, f"{SID}/{word['number']}", 'Three things', session=SID)
    assert (refused['ok'], refused['code']) == (False, 'in_chat_app') and there.app.sent == ['Two things']
    run, submit = invoke
    submit.return_value = result(refused)
    code, said = run('--edit', f"{SID}/{word['number']}", stdin='Three things')
    assert code == 1 and said.startswith('Not changed: what stands in a chat app cannot be changed from here.') and 'new message' in said


def test_what_the_command_says_of_what_the_app_did(invoke, monkeypatch):  # noqa: F811
    from core.control_requests import result

    monkeypatch.setenv('AVIBE_SPEECH_CALL', TURN)
    monkeypatch.setenv('AVIBE_SESSION_ID', SID)
    run, submit = invoke
    for answer, code, line in (
        ({'ok': False, 'code': 'room_not_confirmed', 'app': 'slack'}, 1, 'Not certain: Slack did not confirm this message. It may have arrived, so do not send it again.'),
        ({'ok': False, 'code': 'room_refused', 'app': 'wechat', 'reason': 'chat is closed.'}, 1, 'Not sent: WeChat refused this message (chat is closed).'),
        ({'ok': True, 'kind': 'room', 'address': SID, 'number': 7, 'app': 'lark', 'lost_files': ['note.txt (too big)', 'b.png (HTTP 413)']}, 0, f'Sent as {SID}/7.\nBut Lark did not take note.txt (too big), b.png (HTTP 413).'),
        ({'ok': True, 'kind': 'room', 'address': SID, 'number': 7, 'app': 'slack', 'unconfirmed': ['note.txt'], 'unsent': ['b.png']}, 0,
         f'Sent as {SID}/7.\nBut Slack did not confirm note.txt: it may be there, so do not send it again.\nNot sent after that: b.png.'),
    ):
        submit.reset_mock()
        submit.return_value = result(answer)
        assert run(SID) == (code, line + '\n') and submit.call_count == 1


def test_a_script_that_reads_the_json_line_is_told_of_a_missing_file_beside_it(invoke, monkeypatch, capsys):  # noqa: F811
    import io
    import sys

    from core.control_requests import result
    from vibe.cli import build_parser
    from vibe.cli_send import cmd_send

    monkeypatch.setenv('AVIBE_SPEECH_CALL', TURN)
    monkeypatch.setenv('AVIBE_SESSION_ID', SID)
    monkeypatch.setattr(sys, 'stdin', io.StringIO('With a file'))
    invoke[1].return_value = result({'ok': True, 'kind': 'room', 'address': SID, 'number': 7, 'app': 'lark', 'lost_files': ['note.txt (too big)']})
    assert cmd_send(build_parser().parse_args(['send', SID, '--json'])) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {'address': SID, 'number': 7, 'run_id': None} and out.count('\n') == 1
    assert err == 'But Lark did not take note.txt (too big).\n'


@pytest.mark.asyncio
async def test_a_card_that_lark_refuses_is_a_refusal():
    """Every word with buttons is one there: without this it had no second form, and "may have arrived"."""
    from modules.im.feishu import FeishuBot
    from modules.im.one_try import refusal

    async def reply_message(*_, **__):
        return SimpleNamespace(success=lambda: False, msg='too many tables', code=1)

    with pytest.raises(RuntimeError) as refused:
        await FeishuBot._reply_message_with_card(SimpleNamespace(_api=SimpleNamespace(reply_message=reply_message)), 'om_1', '{}')
    assert refusal(refused.value) == 'Feishu reply card failed: too many tables'


def _second_turn(there, tid='turn_again'):
    """The line that he sees nothing begins a Turn of its own there, in the place where he asked."""
    with there.engine.begin() as conn:
        row = dict(conn.exec_driver_sql("SELECT * FROM message_deliveries WHERE session_id=? AND state='queued' AND dedupe_key LIKE 'closing_net:%'", (SID,)).mappings().one())
        store.claim_start_batch(conn, turn_id=tid, session_id=SID, backend='codex', deliveries=[row], dispatch_text=row['dispatch_text'])
        assert accept(conn, tid)
    return _spoken_to(there, tid, row['id'])


def _spoken_to(there, tid, delivery):
    context = _context('telegram', SID, turn_id=tid, delivery_id=delivery)
    with there.engine.connect() as conn:
        facts = turn_speech.facts(conn, tid)
    context.platform_specific.update(agent_session_target={'id': SID, 'agent_backend': 'codex'}, vibe_agent_backend='codex',
                                     **{key: True for key in ('speaks_by_send', 'slip') if facts.get(key)})
    there.h.controller.session_turns.in_flight[SID] = SimpleNamespace(logical_turn_id=tid, context=context)
    return context


async def _ending(there, context, final):
    """Its last message, by the real dispatcher, and the end of the Turn, by the real writer."""
    from storage.background_turn_runs import run_update_event_transaction

    ends, tid = [], context.platform_specific['turn_token']
    there.h.controller.session_turns.on_terminal_result = lambda _, *, terminal_evidence, is_error, settled_by, **__: ends.append(terminal_evidence)
    await there.h.controller.emit_agent_message(context, 'result', final, output=terminal_turn_output())
    with run_update_event_transaction(there.engine) as conn:
        store.terminalize_turn(conn, tid, outcome='completed', settled_by='terminal_result', evidence_kind='terminal_result', evidence=ends.pop())


@pytest.mark.asyncio
@pytest.mark.parametrize('first, again, heard', [
    ('It is 42.', 'I have sent it.', ['It is 42.']), ('It is 42.', 'It is 42.', ['It is 42.']), ('It is 42.', '{}', []), ('{}', 'It is 42.', ['It is 42.'])])
async def test_an_answer_its_program_only_writes_gets_there_once(there, published, first, again, heard):  # noqa: F811
    """In the old way he read it there. A model that never sends must not leave him with nothing (the gate deputy, 2026-12-31)."""
    tid, row = begin(there)
    await _ending(there, _spoken_to(there, tid, row['id']), first)
    assert there.app.sent == []
    await _ending(there, _second_turn(there), again)
    assert there.app.sent == heard
    # It stands in its chat app, so no page is told of a new message; and its command, if it comes yet, finds him answered.
    assert not [event for event in published if event[0] in ('message.new', 'inbox.session.updated')]
    if heard:
        with there.engine.connect() as conn:
            [word] = spoken(conn, 'turn_again')
        assert word.destination == SID
    with there.engine.connect() as conn:
        assert not conn.exec_driver_sql("SELECT count(*) FROM message_deliveries WHERE session_id=? AND state='queued'", (SID,)).scalar()


@pytest.mark.asyncio
@pytest.mark.parametrize('word, final, heard, pictures', [
    ('Here it is.', '{}', ['Here it is.'], 1), (None, 'Here it is.', ['Here it is.'], 1), (None, '{}', [], 1)])
async def test_what_its_program_has_drawn_gets_there(there, published, tmp_path, word, final, heard, pictures):  # noqa: F811
    from dataclasses import replace

    from core import closing_slip

    (tmp_path / 'cat.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'0' * 32)
    link = f'![generated image](file://{tmp_path}/cat.png)'
    drawn, uploads = closing_slip.Drawn(final if final != '{}' else '', link, f'Generated image:\n\n{link}'), []

    async def upload(context, file_path, title=None, **_):
        uploads.append(file_path)
        return 'f1'

    there.app.upload_image_from_path = there.app.upload_file_from_path = upload
    tid, row = begin(there)
    context = _spoken_to(there, tid, row['id'])
    if word:
        assert (await ask(there, asks(SID, message=word)))['ok']
    await there.h.controller.emit_agent_message(context, 'result', drawn.below(drawn.said), output=replace(
        terminal_turn_output(), metadata={closing_slip.DRAWN: drawn}))
    assert len(uploads) == pictures and uploads[0].endswith('cat.png')
    # Nobody would hear of a picture that is lost, so its name stays where the system says it.
    assert [text.replace('generated image', '').strip() for text in there.app.sent if not text.startswith('Generated image')] == heard


@pytest.mark.asyncio
@pytest.mark.parametrize('first, again, heard', [('It is 42.', 'I have sent it.', ['It is 42.']), ('It is 42.', '{}', []), ('{}', 'I said nothing.', [])])
async def test_vibey_there_too(there, published, tmp_path, monkeypatch, first, again, heard):  # noqa: F811
    """Its line is one more step of the same Turn."""
    from core.agent_core.ai.provider import Done
    from tests import test_vibey_agent
    from tests.agent_core.fakes import assistant

    monkeypatch.setitem(test_vibey_agent._SCOPES, 'telegram', there.scope)
    with there.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_backend='vibey', agent_variant='vibey', agent_name='vibey' WHERE id=?", (SID,))
        turn_speech.set_slip(conn, True)
    h = _Harness(there.engine, tmp_path, 'telegram', [[Done(assistant(first))], [Done(assistant(again))]], session_id=SID)
    await h.agent.handle_message(h.request('What is left?'))
    assert h.controller.im_client.sent == heard and len(h.provider.requests) == 2
