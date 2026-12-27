"""Claude Code, Codex, OpenCode and Antigravity on the road of Vibey: who speaks is decided by facts, and where a program
has no step of ours, a word belongs to the Turn its Session has running."""
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.control_requests import new_request
from core.handlers.cli_requests import handle_control_request
from core.speech import spoken
from core.speech_route import TURN, send_room
from storage import message_deliveries as store, projects_service, turn_speech
from tests.test_partner_topic_talk import accept, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401


@pytest.fixture(params=turn_speech.OTHER_BACKENDS)
def chat(request, talk, tmp_path, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path), 'Work')
        turn_speech.set_every_session(conn, True)
        turn_speech.set_backend(conn, request.param, True)
    made = owner('POST', '/api/sessions', payload={'agent_backend': request.param, 'project_id': project['id']})
    assert made.status_code in (200, 201), made.text
    sid = made.get_json()['id']
    monkeypatch.setenv('AVIBE_SESSION_ID', sid)
    monkeypatch.setenv('AVIBE_CALLER_BACKEND', request.param)
    monkeypatch.setenv('AVIBE_CALLER_PLATFORM', 'avibe')
    return SimpleNamespace(engine=engine, owner=owner, wakes=wakes, sid=sid, backend=request.param)


def begin(chat, text='What is left?', tid='turn_other', taken=True):
    send(chat.owner, chat.sid, text, key=tid)
    with chat.engine.begin() as conn:
        row = store.get_delivery(conn, chat.wakes[-1]['id'])
        store.claim_start_batch(conn, turn_id=tid, session_id=chat.sid, backend=chat.backend, deliveries=[row], dispatch_text=row['dispatch_text'])
        if taken:
            assert accept(conn, tid)
    return tid


def asks(address, key=None, **more):
    return new_request('message.send', {**dict(message='Two things', address=address, queue=False, no_reply=False, speech_call=TURN,
                                               operation_key=key or uuid4().hex), **more})


async def submit(request):
    return (await handle_control_request(SimpleNamespace(config=None), request.to_payload()))['payload']


def said(chat):
    return [(row['author'], row['text']) for row in chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages']]


@pytest.mark.asyncio
async def test_a_command_speaks_in_the_turn_its_session_has_running(chat, published):  # noqa: F811
    refused = dict(ok=False, code='room_no_live_turn', handle=chat.sid)
    assert await submit(asks(chat.sid)) == refused  # Nothing runs, and the next Turn will speak.
    tid = begin(chat)
    first = asks(chat.sid)
    word = await submit(first)
    assert word == dict(ok=True, kind='room', address=chat.sid, number=word['number'])
    assert await submit(first) == word  # Its receipt was lost: the same word, not a second one.
    assert send_room(None, asks('ses_main')) is None  # To somebody else it is a letter.
    assert (await submit(asks(chat.sid, queue=True)))['code'] == 'room_when'
    with chat.engine.connect() as conn:
        assert [each.destination for each in spoken(conn, tid)] == [chat.sid]
    assert end(chat.engine, tid)
    assert said(chat) == [('user', 'What is left?'), ('agent', 'Two things')]
    assert await submit(first) == word and await submit(asks(chat.sid)) == refused


def test_only_with_its_own_key(chat):
    with chat.engine.begin() as conn:
        assert turn_speech.speaks(conn, chat.sid)
        turn_speech.set_backend(conn, chat.backend, False)
        assert not turn_speech.speaks(conn, chat.sid) and turn_speech.snapshot(conn, chat.sid, 'an-acp-agent') == '{}'
    tid = begin(chat)
    with chat.engine.connect() as conn:
        assert not turn_speech.marked(conn, tid)
    assert send_room(None, asks(chat.sid)) is None  # As before: a letter to itself.


def test_its_shell_and_its_prompt_say_so_only_in_such_a_turn(chat):
    from core.caller_context import AVIBE_SPEECH_CALL_ENV, caller_env_for_platform_payload
    from core.system_prompt_injection import build_system_prompt_injection

    for speaks in (True, False):
        spec = {'agent_session_id': chat.sid, 'vibe_agent_backend': chat.backend, **({'speaks_by_send': True} if speaks else {})}
        assert caller_env_for_platform_payload(spec).get(AVIBE_SPEECH_CALL_ENV) == (TURN if speaks else None)
        prompt = build_system_prompt_injection(backend=chat.backend, context=SimpleNamespace(platform='avibe', platform_specific=spec), names_topics=True)
        assert ('You speak only with `vibe send`' in prompt) is speaks and ('## Silent replies' in prompt) is not speaks
        assert prompt.count(chat.sid) == build_system_prompt_injection(
            backend=chat.backend, context=SimpleNamespace(platform='avibe', platform_specific={**spec, 'speaks_by_send': False})).count(chat.sid)
    assert AVIBE_SPEECH_CALL_ENV not in caller_env_for_platform_payload(
        {'agent_session_id': chat.sid, 'vibe_agent_backend': 'vibey', 'speaks_by_send': True})


def test_that_the_way_has_changed_stands_above_the_first_input(chat):
    from core.agent_input import SPEAKING_TRANSITION_LINE
    from storage import messages_service
    from tests.test_quotes_both_ways import _read

    with chat.engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=chat.sid, platform='avibe', author='agent', message_type='result', text='The old way', source='agent')
    for tid, told in (('turn_one', True), ('turn_two', False)):
        begin(chat, tid, tid, taken=False)
        lines = _read(chat.engine, chat.wakes[-1:], tid)
        assert (lines[0] == SPEAKING_TRANSITION_LINE) is told
        # It reads the words just once, so their number stands above them although nobody has shown them yet.
        number = int(re.match(rf'\[Topic {chat.sid}/(\d+)\b', lines[int(told)])[1])
        with chat.engine.begin() as conn:
            assert accept(conn, tid)
        assert [row['number'] for row in chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages'] if row['text'] == tid] == [number]
        assert end(chat.engine, tid)
