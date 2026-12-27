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
    h.controller.session_turns._delivery_context = lambda sid: _context('telegram', sid, turn_id='', delivery_id='')
    for name, value in (('AVIBE_SESSION_ID', SID), ('AVIBE_CALLER_BACKEND', 'codex'), ('AVIBE_CALLER_PLATFORM', 'telegram')):
        monkeypatch.setenv(name, value)
    return SimpleNamespace(engine=engine, h=h, scope=scope, app=h.controller.im_client)


def begin(there, tid='turn_there', text='What is left?'):
    with there.engine.begin() as conn:
        row = store.insert_delivery(
            conn, delivery_id='dlv_' + tid, session_id=SID, priority='p3', state='reserved', dispatch_text=text,
            snapshot=store.message_snapshot(scope_id=there.scope, session_id=SID, platform='telegram', author='user', source='user',
                                            message_type='user', text=text, author_id='u1', author_name='Alex'))
        store.claim_start_batch(conn, turn_id=tid, session_id=SID, backend='codex', deliveries=[row], dispatch_text=text)
        assert accept(conn, tid)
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


@pytest.mark.asyncio
@pytest.mark.parametrize('how', ['refused', 'silent'])
async def test_a_word_the_app_has_not_confirmed_is_said_to_be_uncertain_and_never_sent_again(there, published, how):  # noqa: F811
    begin(there)
    if how == 'refused':
        there.app.fail_sends, there.app.fail_uploads = set(range(1, 20)), 20  # Refused text goes out as a file, if it can.
    else:
        there.app.send_results, there.app.upload_results = dict.fromkeys(range(1, 20)), [None] * 20
    request = asks(SID)
    unsure = dict(ok=False, code='room_not_confirmed', app='telegram')
    assert await ask(there, request) == unsure
    tried = there.app.attempts
    assert tried and kept(there) == [('assistant', 'Two things', False)]
    assert await ask(there, request) == unsure and there.app.attempts == tried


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


def test_what_the_command_says_when_the_app_is_silent(invoke, monkeypatch):  # noqa: F811
    from core.control_requests import result

    monkeypatch.setenv('AVIBE_SPEECH_CALL', TURN)
    monkeypatch.setenv('AVIBE_SESSION_ID', SID)
    run, submit = invoke
    submit.return_value = result({'ok': False, 'code': 'room_not_confirmed', 'app': 'slack'})
    assert run(SID) == (1, 'Not certain: Slack did not confirm this message. It may have arrived, so do not send it again.\n')
    assert submit.call_count == 1


