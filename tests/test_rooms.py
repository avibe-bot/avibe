"""A partner is one Session with many rooms: what is said in a topic takes the main chat's road.

``here`` is the room a page has open. The Delivery, the Turn and the memory are the
partner's (``storage.rooms``). Tests that take ``here`` hold in both.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from storage import message_deliveries as store, messages_service, topic_list_setting, turn_speech
from storage.background_turn_runs import run_update_event_transaction
from tests.test_partner_topic_talk import accept, create, end, local_owner, main_delivery, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from tests.two_rooms import begin, hear, heard_id, said_before_the_one_road, step
from vibe import cli, internal_client

PERSON = 'ses_main'


@pytest.fixture(params=['main', 'topic'])
def here(request, talk):  # noqa: F811
    return PERSON if request.param == 'main' else create(talk[1], 'main')


def page(owner, sid, path='messages'):
    return owner('GET', f'/api/sessions/{sid}/{path}').get_json()


def shown(owner, sid):
    return [(row['type'], row['text']) for row in page(owner, sid)['messages']]


def waiting(owner, sid):
    return [row['id'] for row in page(owner, sid, 'queue')['queued']]


@pytest.mark.asyncio
async def test_a_message_waits_is_heard_and_answered_where_it_was_said(talk, here, management_http, published):  # noqa: F811
    """MESSAGE-DELIVERY-345: one road, whichever room the words were said in."""
    engine, owner, wakes = talk
    other = create(owner, 'main')
    question = send(owner, here, 'Zebrafink question')
    [delivery] = wakes
    assert delivery['session_id'] == PERSON and delivery['priority'] == 'p1'
    # Nothing is shown as said before the partner takes it. Until then it waits, in this room only.
    assert shown(owner, here) == [] and waiting(owner, here) == [question['id']]
    assert all(question['id'] not in waiting(owner, sid) for sid in {PERSON, other} - {here})

    tid = await begin(engine, delivery)
    row, = page(owner, here)['messages']
    assert (row['id'], row['session_id'], row['text']) == (question['id'], here, 'Zebrafink question')
    assert row['number'] and not waiting(owner, here)
    _, word = await step(engine, tid, 'answer', address=here, words='Zebrafink answer', number=row['number'])
    assert word.answers == row['number']
    assert shown(owner, here) == [('user', 'Zebrafink question'), ('result', 'Zebrafink answer')]
    assert end(engine, tid, text='Zebrafink closing remark')
    assert page(owner, here, 'bootstrap')['unread_count'] == 1
    assert page(owner, here, 'messages/find?q=Zebrafink')['total'] == 2
    assert owner('POST', f'/api/sessions/{here}/mark-read', payload={}).status_code == 200
    assert page(owner, here, 'bootstrap')['unread_count'] == 0
    for sid in {PERSON, other} - {here}:
        expected = [('notify', 'Opened a new topic')] if sid == PERSON and here != PERSON else []
        assert shown(owner, sid) == expected
    found = owner('GET', '/api/search/messages?q=Zebrafink').get_json()['sessions']
    assert [(group['session_id'], len(group['matches'])) for group in found] == [(here, 2)]
    if here != PERSON:
        # Who only reads the instance learns nothing of a topic outside a Project. Who manages it finds it.
        assert 'Zebrafink' in management_http('member')('GET', f'/api/sessions/{here}/messages').text
        reader = management_http('viewer')
        for path in ('/messages', '/bootstrap', '/activity', '/messages/find?q=Zebrafink', '/queue'):
            assert 'Zebrafink' not in reader('GET', f'/api/sessions/{PERSON}{path}').text
        assert 'Zebrafink' not in reader('GET', '/api/search/messages?q=Zebrafink').text
        assert reader('GET', f'/api/sessions/{here}/messages').status_code == 404
        assert not [data for _, data in published if data.get('session_id') == PERSON and 'Zebrafink' in str(data)]


@pytest.mark.asyncio
async def test_one_turn_takes_words_from_two_topics(talk, management_http, capsys):  # noqa: F811
    """MESSAGE-DELIVERY-345."""
    from core.session_turns import _collect_delivery_segment

    engine, owner, wakes = talk
    a, b = create(owner, 'main'), create(owner, 'main')
    send(owner, a, 'About A', 'one')
    send(owner, b, 'About B', 'two')
    with engine.connect() as conn:
        payloads = [store.delivery_payload(store.get_delivery(conn, row['id'])) for row in wakes]
    assert _collect_delivery_segment(payloads) == payloads[:1]  # One Message stands in one room.

    tid = await begin(engine, wakes[0])
    assert cli.cmd_session_models(cli.build_parser().parse_args(['session', 'models', '--session-id', b])) == 0
    assert json.loads(capsys.readouterr().out)['current']['turn_running'] is True  # A change of its model reaches this Turn.
    first, _ = await step(engine, tid, 'look')
    await hear(engine, tid, wakes[1])
    second, _ = await step(engine, tid, 'say', address=b, words='For B')
    assert end(engine, tid, text='Closing remark')
    assert shown(owner, a) == [('user', 'About A')]
    assert shown(owner, b) == [('user', 'About B'), ('result', 'For B')]
    # What the partner did stands in its main chat, whoever's words began it, and in no topic.
    group, = page(owner, PERSON, 'activity')['groups']
    assert group['status'] == 'done' and group['started_at'] <= group['ended_at']
    rows = owner('GET', f"/api/sessions/{PERSON}/activity?group_id={group['id']}").get_json()['rows']
    assert [row['id'] for row in rows] == [first, second]
    for sid in (a, b):
        assert page(owner, sid, 'activity')['groups'] == []
    other = management_http('viewer')
    assert page(other, PERSON, 'activity')['groups'] == []
    assert other('GET', f"/api/sessions/{PERSON}/activity?group_id={group['id']}").status_code == 404


@pytest.mark.asyncio
async def test_the_steps_are_for_the_partners_owner_in_its_main_chat(talk, management_http, tmp_path):  # noqa: F811
    """MESSAGE-DELIVERY-345."""
    from storage import projects_service
    from vibe.authorization import AuthorizationContext
    from vibe.ui_server import _workbench_payload_for_delivery

    engine, owner, wakes = talk
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))['id']
    sid = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': pid}).get_json()['id']
    send(owner, sid)
    tid = await begin(engine, wakes[0])
    await step(engine, tid, 'secret-command')
    await step(engine, tid, 'say', address=sid, words='For the Project')
    assert end(engine, tid)
    assert [group['steps'] for group in page(owner, PERSON, 'activity')['groups']] == [2]
    reader = management_http('viewer')
    assert [row['text'] for row in page(reader, sid)['messages']] == ['A question', 'For the Project']
    for who, room in ((reader, sid), (reader, PERSON), (owner, sid)):
        assert page(who, room, 'activity')['groups'] == []

    def told(role, kind):
        row = {'id': 'topic:msg_x', 'session_id': PERSON, 'type': kind, 'text': 'secret-command', 'metadata': {'turn_id': tid}}
        return _workbench_payload_for_delivery(
            AuthorizationContext(instance_role=role), 'message.new', json.dumps({'type': 'message.new', 'data': row}))

    assert told('owner', 'tool_call') and told('viewer', 'tool_call') is None
    assert told('owner', 'user') is None  # What it heard was said in the topic, and stands there.


def test_taking_back_what_still_waits(talk, here, management_http, monkeypatch):  # noqa: F811
    """MESSAGE-DELIVERY-022: withdrawal wins before the partner takes it, from any page of the owner, and only here."""
    engine, owner, wakes = talk
    from vibe.sse_broker import broker

    changed = []
    monkeypatch.setattr(broker, 'publish', lambda event, data: changed.append(data['session_id']) if event == 'queue.updated' else None)
    keep, gone = send(owner, here, 'keep', 'one'), send(owner, here, 'privatewalnut', 'two')
    assert here in changed
    changed.clear()
    route = f"/api/sessions/{here}/queue/{gone['id']}"
    elsewhere = create(owner, 'main')
    assert owner('DELETE', route.replace(here, elsewhere)).get_json() == {'removed': False}
    if here != PERSON:
        assert management_http('viewer')('DELETE', route).status_code in (403, 404)
        assert owner('DELETE', route.replace(here, PERSON)).get_json() == {'removed': False}
    owner = management_http('owner')
    assert owner('DELETE', route).get_json() == {'removed': True}
    assert here in changed and elsewhere not in changed
    assert waiting(owner, here) == [keep['id']]
    assert 'privatewalnut' not in owner('GET', f'/api/sessions/{here}/bootstrap').text
    with pytest.raises(RuntimeError, match='claim lost'):
        start(engine, [wakes[1]])


@pytest.mark.asyncio
async def test_what_waits_in_a_topic_when_it_ends_is_still_heard(talk):  # noqa: F811
    """MESSAGE-DELIVERY-345: He ends the topic. That he asked something there before is no less asked."""
    engine, owner, wakes = talk
    here = create(owner, 'main')
    asked = send(owner, here, 'One thing more', 'one')
    assert owner('DELETE', f'/api/sessions/{here}').status_code == 200
    assert waiting(owner, here) == [asked['id']]
    assert await begin(engine, wakes[0])
    assert shown(owner, here) == [('user', 'One thing more')] and waiting(owner, here) == []


def test_who_writes_in_an_ended_topic_brings_it_back(talk, monkeypatch, tmp_path):  # noqa: F811
    """MESSAGE-DELIVERY-345: Its box is open: his next words need no step before them. An archived Project keeps it shut."""
    from storage import projects_service

    engine, owner, wakes = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path))
    here = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': project['id']}).get_json()['id']
    assert owner('DELETE', f'/api/sessions/{here}').status_code == 200
    owner('PUT', f'/api/sessions/{here}/draft', payload={'text': 'Not sent yet'})
    assert owner('GET', f'/api/sessions/{here}/draft').get_json()['text'] == 'Not sent yet'
    told = []
    monkeypatch.setattr('vibe.sse_broker.broker.publish', lambda kind, data: told.append((kind, data.get('event'))))
    said = send(owner, here, 'One thing more', 'one')
    assert owner('GET', f'/api/sessions/{here}').get_json()['status'] == 'active' and waiting(owner, here) == [said['id']]
    assert ('session.activity', 'restored') in told
    assert owner('DELETE', f'/api/sessions/{here}').status_code == 200
    assert send(owner, here, 'One thing more', 'one')['id'] == said['id']  # The page asks again whether it arrived: no new word.
    assert owner('GET', f'/api/sessions/{here}').get_json()['status'] == 'archived'
    # A word the service had turned away is taken up again under the same id: it was not heard, so it brings the topic back too.
    from vibe import internal_client

    async def turned_away(_payload):
        return {'status_code': 500, 'body': {'error': 'controller rejected'}}
    def again(key):
        return owner('POST', f'/api/sessions/{here}/messages', payload={'text': 'Again', 'metadata': {'client_message_id': key}}).status_code
    for shut in (False, True):
        with monkeypatch.context() as patch:
            patch.setattr(internal_client, 'dispatch_async', turned_away)
            assert again(str(shut)) == 502
        assert owner('DELETE', f'/api/sessions/{here}').status_code == 200
        if not shut:
            assert again(str(shut)) == 202 and owner('GET', f'/api/sessions/{here}').get_json()['status'] == 'active'
            continue
        with engine.begin() as conn:
            projects_service.archive_project(conn, project['id'])
        woken = len(wakes)
        assert again(str(shut)) in (404, 409) and len(wakes) == woken
    assert owner('POST', f'/api/sessions/{here}/messages', payload={'text': 'no'}).status_code in (404, 409)


def test_a_stopped_start_leaves_the_message_to_send_again(talk, here, published):  # noqa: F811
    """MESSAGE-DELIVERY-022: the words, their files and their one identity stay with the owner."""
    from tests.test_partner_topic_media import upload
    from tests.test_session_delivery_fsm import SessionTurnManager, _Controller, _context

    engine, owner, wakes = talk
    url = f'/api/sessions/{here}/messages'
    body = {'text': '> quote\n\ncheck the file', 'content': {'attachments': [upload(owner, here)]},
            'metadata': {'client_message_id': 'original'}}
    original = owner('POST', url, payload=body).get_json()
    start(engine, wakes)
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    manager._active_identity = lambda *_: None
    manager._run = AsyncMock()
    published.clear()
    assert asyncio.run(manager.cancel(PERSON, person_stop=True))['ok']
    assert ('queue.updated', {'session_id': here}) in published
    unsent, = page(owner, here, 'queue')['queued']
    assert unsent['id'] == original['id'] and unsent['unconfirmed'] and unsent['content']['attachments'] == body['content']['attachments']
    assert shown(owner, here) == []
    body['metadata']['client_message_id'] = 'resend:' + original['id']
    one, two = [send_page('POST', url, payload=body).get_json() for send_page in (owner, owner)]
    assert original['id'] != one['id'] == two['id'] and one['session_id'] == here
    assert len(waiting(owner, here)) == 2


@pytest.mark.parametrize('case', ['exhausted', 'model_hub_disabled', 'model_supply_refusal'])
def test_a_topics_message_that_cannot_start_comes_back_and_the_main_chat_says_so(talk, published, monkeypatch, management_http, case):  # noqa: F811
    """The partner has one queue: a message held in one topic would stop its work for every other room."""
    from core import web_push_notifications
    from tests.test_session_delivery_fsm import SessionTurnManager, _Controller, _context

    engine, owner, wakes = talk
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, 'maybe_notify_inbox_message', push)
    sid = create(owner, 'main')
    question = send(owner, sid, 'A private question')
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    behind = main_delivery(engine)
    tid = start(engine, wakes)
    if case == 'exhausted':
        for attempt in range(3):
            manager._settle_durable_prewrite_failure(tid, outcome='no_terminal_result', resume_successors=False)
            if attempt < 2:
                assert not push.called and [row for row in shown(owner, PERSON) if row != ('notify', 'Opened a new topic')] == []
                with engine.connect() as conn:
                    again = store.get_delivery(conn, wakes[0]['id'])
                assert again['state'] == 'queued'
                tid = start(engine, [again], tid=f'retry_{attempt}')
    else:
        manager._settle_durable_prewrite_failure(tid, outcome='no_terminal_result', failure_evidence={
            'requires_explicit_retry': True, 'reason': case, 'terminal_error': 'private detail'})
    item, = page(owner, sid, 'queue')['queued']
    assert item['id'] == question['id'] and item['unsent'] and item['text'] == 'A private question'
    with engine.connect() as conn:
        assert store.ordering_head(conn, PERSON)['id'] == behind['id']  # What waited behind it goes on.
    line, = [
        m for m in management_http('member')('GET', f'/api/sessions/{PERSON}/messages').get_json()['messages']
        if m['metadata'].get('event') != 'topic_opened'
    ]
    assert line['type'] == 'notify' and line['metadata']['event'] == 'backend_failure'
    assert all(secret not in str(line) for secret in (sid, question['id'], 'private'))
    assert line['metadata'].get('failure_next_step') == ('models' if case == 'model_supply_refusal' else None)
    assert line['text'].endswith('A message in a topic was not sent.')
    assert [call.args[0]['id'] for call in push.call_args_list] == [line['id']]
    with engine.connect() as conn:  # To the person who asked, although his words never reached a transcript.
        assert web_push_notifications._web_push_user_keys_for_message(conn, line['id'])


@pytest.mark.asyncio
async def test_words_that_waited_in_a_topic_are_answered_there_with_topics_switched_off(talk):  # noqa: F811
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid, 'Asked before the switch')
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    tid = await begin(engine, wakes[0])
    with engine.connect() as conn:
        assert turn_speech.marked(conn, tid)
    await step(engine, tid, 'answer', address=sid, words='Answered after it')
    assert end(engine, tid)
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
    assert shown(owner, sid) == [('user', 'Asked before the switch'), ('result', 'Answered after it')]
    assert shown(owner, PERSON) == [('notify', 'Opened a new topic')]


def test_words_given_before_topics_took_this_road_are_still_heard_as_said_there(talk):  # noqa: F811
    """They came in a chat app's envelope that named another tool to answer with."""
    from core.session_turns import SessionTurnManager
    from core.workbench_media import resolve_delivery_attachments
    from tests.test_vibey_agent import _context
    from tests.test_partner_topic_media import upload

    engine, owner, _ = talk
    sid = create(owner, 'main')
    card = upload(owner, sid)
    with engine.begin() as conn:
        old = said_before_the_one_road(conn, PERSON, sid, 'See this')
        assert old['id'].startswith('topic:') and not old.get('room_id')
        spec, = resolve_delivery_attachments(conn, old, [card])
        assert spec['token'] == card['token'] and spec['topic_id'] == sid
    start(engine, [old], 'turn_old')
    with engine.connect() as conn:
        row = store.get_delivery(conn, old['id'])
    context = _context('avibe', PERSON, turn_id='turn_old', delivery_id=old['id'])
    SessionTurnManager()._hydrate_delivery_batch_context(context, [row])
    spec = context.platform_specific
    assert spec['speaks_by_send'] and spec['room_input'].address == sid
    assert not spec['bot_im_origins'] and row['dispatch_text'].endswith('See this')
    # What the partner reads names the topic it can answer in, not a chat app's room.
    from core.handlers.message_handler import MessageHandler
    from core.session_turns import SOURCE_SCHEDULED
    with engine.connect() as conn:
        turn = store.get_turn(conn, 'turn_old')
    context = _context('avibe', PERSON, turn_id='turn_old', delivery_id=old['id'])
    source, body = SessionTurnManager()._prepare_turn_dispatch(context, turn, [row])
    facts = asyncio.run(MessageHandler.prepare_input_metadata(SimpleNamespace(_input_user_name=AsyncMock(return_value=None)), context, human=source != SOURCE_SCHEDULED))
    read = facts.render(body, SimpleNamespace(include_time_info=False, include_user_info=False))
    assert source != SOURCE_SCHEDULED and 'Harness' not in read and sid in read and read.endswith('See this')


def test_the_partner_may_answer_words_from_before_topics_took_this_road(talk):  # noqa: F811
    from storage import rooms

    engine, owner, _ = talk
    sid = create(owner, 'main')
    with engine.begin() as conn:
        old = said_before_the_one_road(conn, PERSON, sid, 'See this')
        topic_list_setting.update_settings(conn, {'enabled': False})
    start(engine, [old], 'turn_old')
    with engine.connect() as conn:
        assert rooms.topics_of_turn(conn, 'turn_old') == [sid]


@pytest.mark.parametrize('door', ['send_now', 'recovered'])
def test_a_topics_words_stay_out_of_a_turn_that_ends_in_the_main_chat(talk, door):  # noqa: F811
    from tests.test_session_delivery_fsm import SessionTurnManager, _Controller, _context

    engine, owner, wakes = talk
    sid = create(owner, 'main')
    if door == 'recovered':  # Its wake was lost, topics went off, and it comes back while a Turn runs that began meanwhile.
        send(owner, sid, 'Private words')
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    tid = start(engine, [main_delivery(engine)], 'turn_before')
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, tid)
        topic_list_setting.update_settings(conn, {'enabled': True})
    if door == 'send_now':
        send(owner, sid, 'Private words')
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    manager._active_identity = lambda *_: (tid, 'native')
    manager._steer = AsyncMock(side_effect=AssertionError('steered'))
    manager._remote_delivery_execution_denial = lambda *_, **__: None  # This test has no signed-in browser.
    with run_update_event_transaction(engine) as conn:
        row = store.get_delivery(conn, wakes[-1]['id'])
        if door == 'send_now':
            assert store.cas_delivery(conn, row['id'], expected_version=row['version'], expected_states=('reserved',),
                                      values={'state': 'queued'})
    if door == 'send_now':
        result = asyncio.run(manager.send_now(PERSON, expected_delivery_id=row['id']))
        assert (result['ok'], result['code']) == (False, 'ordering_fence')
    else:
        result = asyncio.run(manager.deliver(manager._request_from_delivery(row), context=_context()))
        assert (result.state, result.turn_id) == ('queued', None)
    assert waiting(owner, sid) == [row['id'].removeprefix('topic:')]
    # They open the next one.
    assert asyncio.run(manager.terminalize_turn(tid))
    with engine.connect() as conn:
        after = store.get_delivery(conn, row['id'])
    assert after['turn_id'] not in (None, tid)


@pytest.mark.parametrize('door', ['send_now', 'deliver'])
@pytest.mark.parametrize('first,then', [('owner', 'member'), ('member', 'owner'), ('member', 'member'), ('local', 'owner')])
def test_words_join_a_turn_only_of_the_person_it_runs_for(talk, here, management_http, first, then, door):  # noqa: F811
    """A Turn's commands run with the rights of the person it began for. Another manager's words get a Turn of their own."""
    from tests.test_session_delivery_fsm import SessionTurnManager, _Controller, _context

    engine, owner, wakes = talk
    says = {'owner': owner, 'member': management_http('member'), 'local': local_owner()}
    send(says[first], here, 'First', 'a')
    tid = start(engine, [wakes[-1]], 'turn_first')
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, tid)
    asked = send(says[then], here, 'And this', 'b')
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    manager._active_identity = lambda *_: (tid, 'native')
    manager._steer = AsyncMock(side_effect=AssertionError('steered'))
    manager._remote_delivery_execution_denial = lambda *_, **__: None  # This test has no signed-in browser.
    with run_update_event_transaction(engine) as conn:
        row = store.get_delivery(conn, wakes[-1]['id'])
        if door == 'send_now':
            assert store.cas_delivery(conn, row['id'], expected_version=row['version'], expected_states=('reserved',),
                                      values={'state': 'queued'})
    call = (manager.send_now(PERSON, expected_delivery_id=row['id']) if door == 'send_now'
            else manager.deliver(manager._request_from_delivery(row), context=_context()))
    try:
        asyncio.run(call)
    except AssertionError as steered:
        assert 'steered' in str(steered)
    joined = {first, then} != {'owner', 'member'}
    assert manager._steer.await_count == int(joined)
    if not joined:
        assert waiting(owner, here) == [asked['id']]


@pytest.mark.parametrize('metadata,joins', [({}, True), ({'resource_user_context': 'gone'}, False), ({'resource_user_context': None}, False),
                                            ({'scheduled_provenance': {'platform_specific': {'message_metadata': {'resource_user_context': []}}}}, False)])
def test_who_cannot_be_read_is_nobody_and_joins_no_turn(talk, metadata, joins):  # noqa: F811
    engine, _, wakes = talk
    owner = local_owner()
    send(owner, PERSON, 'First', 'a')
    tid = start(engine, [wakes[-1]], 'turn_first')
    with engine.connect() as conn:
        turn = store.get_turn(conn, tid)
        words = {'id': 'msg_x', 'message_id': None, 'snapshot_json': json.dumps({'metadata_json': json.dumps(metadata)})}
        assert store.for_same_person(conn, words, turn) is joins
        assert not store.for_same_person(conn, {**words, 'snapshot_json': None}, turn)
        assert not store.for_same_person(conn, words, {**turn, 'initial_delivery_id': 'msg_gone'})


def test_a_topics_words_wait_for_the_next_turn_whatever_the_steer_setting_says():
    from core.input_admission import DefaultAdmissionPolicy, InputEnvelope, InputProvenance, InputSender

    def decide(**fields):
        return DefaultAdmissionPolicy().decide(InputEnvelope(
            session_id=PERSON, scope_id=None, sender=InputSender('user', 'local', None), kind='user',
            provenance=InputProvenance('web_composer'), dispatch_text='hi', to_bot=True, steer_user_input=True, **fields))
    assert decide().intent == 'steer' and decide(next_turn=True).intent == 'queue'


def test_the_first_words_name_a_topic_in_every_list(talk, monkeypatch):  # noqa: F811
    from vibe.sse_broker import broker

    _, owner, _ = talk
    sid = create(owner, 'main')
    told = []
    monkeypatch.setattr(broker, 'publish', lambda kind, data: told.append((kind, data)))
    send(owner, sid, 'First words', 'one')
    send(owner, sid, 'Second words', 'two')
    named = [data for kind, data in told if kind == 'session.activity' and data.get('event') == 'updated' and data.get('title')]
    assert [(data['session_id'], data['title'], data['visibility']) for data in named] == [(sid, 'First words', 'topic')]


def test_a_topic_named_by_its_first_words_reads_names_not_marks(talk, tmp_path):  # noqa: F811
    from storage import projects_service, workbench_sessions_service

    engine, owner, _ = talk
    sid = create(owner, 'main')
    send(owner, sid, '@<bot:research> look at this')
    assert owner('GET', f'/api/sessions/{sid}').get_json()['title'] == '@Research look at this'
    # Another chat keeps its title to itself: this name stays, and is read by a whole Project, when that chat is closed to it.
    with engine.begin() as conn:
        scope = projects_service.create_project(conn, str(tmp_path))['scope_id']
        others = [workbench_sessions_service.create_session(conn, scope_id=place, agent_backend='vibey', title='Private matter')['id']
                  for place in (None, scope)]
    for other in others:
        sid = create(owner, 'main')
        send(owner, sid, f'Like #<{other}> there')
        assert owner('GET', f'/api/sessions/{sid}').get_json()['title'].split() == ['Like', 'there']


@pytest.mark.asyncio
async def test_the_list_says_the_names_in_the_last_sentence_as_each_reader_may_know_them(talk, management_http, tmp_path):  # noqa: F811
    from storage import projects_service, topic_list
    from vibe.authorization import AuthorizationContext, instance_owner_context

    engine, owner, wakes = talk
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))['id']
    shared = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': pid}).get_json()['id']
    opened = create(owner, 'main')
    assert owner('PATCH', f'/api/sessions/{opened}', payload={'title': 'Money matters'}).status_code == 200
    send(owner, shared)
    tid = await begin(engine, wakes[0])
    await step(engine, tid, 'say', address=shared, words=f'New topic: #<{opened}> with @<bot:research>, open it.')
    assert end(engine, tid)

    def sentence(context):
        with engine.connect() as conn:
            row = topic_list.read_row(conn, context, shared)['row']['sentence']
            assert topic_list.activity_fields(conn, context, shared, answer=True)['sentence'] == row  # Live as read.
        return row['text']

    viewer = AuthorizationContext(instance_role='viewer', is_remote=True, subject='v')
    assert sentence(instance_owner_context()) == 'New topic: Money matters…'
    assert sentence(viewer) == 'New topic:  with @Research…'


def test_a_name_given_meanwhile_is_not_overwritten_by_the_first_words(talk, monkeypatch):  # noqa: F811
    from vibe import ui_server

    engine, owner, _ = talk
    sid = create(owner, 'main')
    load = ui_server._load_workbench_send_target

    def renamed_after_the_read(*args, **kwargs):
        found = load(*args, **kwargs)
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE agent_sessions SET title='Mine' WHERE id=?", (sid,))
        return found

    monkeypatch.setattr(ui_server, '_load_workbench_send_target', renamed_after_the_read)
    send(owner, sid, 'First words')
    assert owner('GET', f'/api/sessions/{sid}').get_json()['title'] == 'Mine'


@pytest.mark.parametrize('fault', ['decode', 'unavailable', 'timeout', 'status'])
def test_committed_send_survives_a_wake_failure(talk, here, monkeypatch, fault):  # noqa: F811
    """The normal wake fixture always succeeds. Failure after commit must not invite a second send."""
    engine, owner, wakes = talk
    wake = internal_client.dispatch_async

    async def dispatch(payload):
        result = await wake(payload)
        if fault == 'decode':
            raise json.JSONDecodeError('not JSON', 'Internal Server Error', 0)
        if fault == 'unavailable':
            raise internal_client.InternalServerUnavailable('offline')
        if fault == 'timeout':
            raise internal_client.InternalServerTimeout('timeout')
        return {'status_code': 500, 'body': {}}

    monkeypatch.setattr(internal_client, 'dispatch_async', dispatch)
    response = owner('POST', f'/api/sessions/{here}/messages', payload={
        'text': 'A question', 'metadata': {'client_message_id': 'one'}})
    row = response.get_json()
    assert response.status_code == 200 and row['dispatch_pending'] and row['draft_advanced'] and not row['draft']['text']
    assert heard_id(here, row['delivery_id'] if 'delivery_id' in row else row['id']) == wakes[0]['id']
    assert send(owner, here)['id'] == row['id'] and waiting(owner, here) == [row['id']]
    assert len({w['id'] for w in wakes}) == 1


@pytest.mark.asyncio
async def test_quotes_references_and_buttons_go_through(talk, here):  # noqa: F811
    from core.message_answers import revision

    engine, owner, wakes = talk
    url = f'/api/sessions/{here}/messages'
    question = owner('POST', url, payload={
        'text': 'Ask @<bot:research>', 'content': {'text': 'Ask @<bot:research>',
                                                 'references': [{'kind': 'bot', 'id': 'research', 'name': 'research'}]},
        'metadata': {'client_message_id': 'one'}})
    assert question.status_code in (200, 202), question.text
    tid = await begin(engine, wakes[0])
    assert page(owner, here)['messages'][0]['content']['references']
    _, word = await step(engine, tid, 'ask', address=here, words='Pick one\n\n---\n[yes] | [no]')
    assert end(engine, tid)
    press = {'text': 'yes', 'metadata': {'quick_reply_for': word.message_id}, 'revision': revision(['yes', 'no']), 'operation_id': 'press'}
    first = owner('POST', url, payload=press)
    assert first.status_code in (200, 202), first.text
    [_, answer] = wakes
    assert owner('POST', url, payload=press).get_json()['answer']['outcome'] == 'duplicate'
    assert owner('POST', url, payload={**press, 'text': 'no', 'operation_id': 'late'}).status_code == 409
    await begin(engine, answer, 'turn_answer')
    assert shown(owner, here)[-1] == ('user', 'yes')
    # A question in one room does not grow old because he goes on in another.
    tid = 'turn_answer'
    _, word = await step(engine, tid, 'again', address=here, words='And now?\n\n---\n[on] | [off]')
    assert end(engine, tid)
    send(owner, create(owner, 'main') if here == PERSON else PERSON, 'Something else', 'else')
    free = owner('POST', url, payload={'text': 'on', 'in_reply_to': word.message_id, 'revision': revision(['on', 'off']),
                                       'operation_id': 'free'})
    assert free.status_code in (200, 202), free.text


def test_a_quote_reaches_only_words_said_in_this_room(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    sid = here
    original = send(owner, sid, 'First line\nThen some   words')
    url = f'/api/sessions/{sid}/messages'
    body = {'text': 'Question', 'metadata': {'input': 'voice', 'client_message_id': 'two'}}

    def ask(mid, selection):
        response = owner('POST', url, payload={**body, 'quote': {'message_id': mid, 'text': selection}})
        assert response.status_code in (200, 202), response.text
        return response.get_json()

    assert ask(original['id'], 'pending')['quote_dropped']
    start(engine, [wakes[0]])
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, 'turn_topic')
    assert end(engine, 'turn_topic')
    original, = page(owner, sid)['messages']
    other = send(owner, create(owner, 'main'), 'Other conversation')
    row = ask(original['id'], 'some words')
    assert row['quote']['text'] == 'some words'
    assert row['quote']['author'] == 'user' and row['quote']['number'] == original['number']
    assert ask(original['id'], 'some words')['id'] == row['id']
    assert ask(original['id'], 'not present')['quote']['text'] == 'First line'
    dropped = ask(other['id'], None)
    assert dropped['quote_dropped'] and 'quote' not in dropped and dropped['text'] == 'Question'
    assert len({wake['id'] for wake in wakes}) == 6
    assert [item['quote']['text'] for item in page(owner, sid, 'queue')['queued'] if 'quote' in item] == ['some words', 'First line']


def test_topics_make_every_partner_speak_by_send_and_say_so_once(talk):  # noqa: F811
    engine, owner, wakes = talk

    def begun(did='letter', tid='turn'):
        with run_update_event_transaction(engine) as conn:
            row = store.insert_delivery(conn, delivery_id=did, session_id=PERSON, priority='p1', state='queued', dispatch_text='hello',
                snapshot=store.message_snapshot(scope_id=None, session_id=PERSON, platform='avibe', author='user', source='user', text='hello'))
        start(engine, [row], tid)
        with run_update_event_transaction(engine) as conn:
            assert accept(conn, tid)
            said = turn_speech.marked(conn, tid), turn_speech.first_input(conn, did)
        assert end(engine, tid)
        return said

    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
        assert not turn_speech.speaks(conn, PERSON)
    assert begun('a', 'ta') == (False, False)
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=PERSON, platform='avibe', author='agent', source='agent',
                                message_type='result', text='An answer shown as the final message')
        topic_list_setting.update_settings(conn, {'enabled': True})
    assert begun('b', 'tb') == (True, True)
    assert begun('c', 'tc') == (True, False)
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    assert begun('d', 'td') == (False, False)
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
    assert begun('e', 'te') == (True, True)


def test_a_turn_from_before_topics_came_on_does_not_take_a_topics_words(talk):  # noqa: F811
    """It ends with a message in the main chat, which is not where he asked."""
    engine, owner, wakes = talk
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    tid = start(engine, [main_delivery(engine)])
    with engine.begin() as conn:
        assert accept(conn, tid) and not turn_speech.marked(conn, tid)
        topic_list_setting.update_settings(conn, {'enabled': True})
    send(owner, create(owner, 'main'))
    assert wakes[-1]['priority'] == 'p3'
    send(owner, PERSON, 'In the main chat', 'two')
    assert wakes[-1]['priority'] == 'p1'
    assert end(engine, tid)
    send(owner, create(owner, 'main'), 'Later', 'three')
    assert wakes[-1]['priority'] == 'p1'


@pytest.mark.asyncio
async def test_steps_that_topics_began_follow_the_last_words_of_the_main_chat(talk, monkeypatch):  # noqa: F811
    """However many they are: they can fill the window the page is given, without one word that was said there."""
    from storage import agent_activity_service

    engine, owner, wakes = talk
    said = send(owner, PERSON, 'Said here', 'one')
    tid = await begin(engine, wakes[0], 'turn_main')
    assert end(engine, tid)
    for n in range(2):
        send(owner, create(owner, 'main'), 'Said there', f'topic {n}')
        tid = await begin(engine, wakes[-1], f'turn_{n}')
        for _ in range(3):
            await step(engine, tid, 'look')
        assert end(engine, tid)

    def places():
        return [(group['anchor_message_id'], group['anchor_position'], group['steps']) for group in page(owner, PERSON, 'activity')['groups']]

    assert places() == [(said['id'], 'after', 3)] * 2
    monkeypatch.setattr(agent_activity_service, 'MESSAGE_SCAN_LIMIT', 5)
    assert places() == [(said['id'], 'after', 1), (said['id'], 'after', 3)]
    # Of a Turn cut by the window, what was said next is what is known.
    later = send(owner, PERSON, 'Said later', 'two')
    await begin(engine, wakes[-1], 'turn_later')
    assert places() == [(later['id'], 'before', 3)]


def test_model_and_state_are_the_partners_in_every_room(talk, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    changed = owner('PATCH', f'/api/sessions/{sid}', payload={'reasoning_effort': 'high'})
    assert changed.status_code == 200, changed.text
    assert changed.get_json()['id'] == sid and changed.get_json()['reasoning_effort'] == 'high'
    assert owner('GET', f'/api/sessions/{PERSON}').get_json()['reasoning_effort'] == 'high'
    assert owner('PATCH', f'/api/sessions/{sid}', payload={'title': 'Mine'}).get_json()['title'] == 'Mine'
    assert owner('GET', f'/api/sessions/{PERSON}').get_json()['title'] != 'Mine'
    asked = []

    async def state(session_id):
        asked.append(session_id)
        return {'body': {'foreground': 'running', 'in_flight': True, 'background_activities': [{'id': 'job'}]}}

    async def cancel(session_id, **_):
        asked.append(session_id)
        return {'status_code': 200, 'body': {'ok': True}}

    monkeypatch.setattr(internal_client, 'turn_state', state)
    monkeypatch.setattr(internal_client, 'cancel_dispatch', cancel)
    states = [page(owner, room, 'turn-state') for room in (PERSON, sid)]
    assert states[0] == states[1] and states[0]['foreground'] == 'running'
    assert owner('POST', f'/api/sessions/{sid}/cancel').status_code == 200
    assert asked == [PERSON] * 3


def test_the_partner_is_asked_for_a_title_until_somebody_gave_one(talk):  # noqa: F811
    from core.agent_input import AgentInputMetadata, resolve_room_input

    engine, owner, wakes = talk

    def header(sid, row):
        with engine.connect() as conn:
            entry = resolve_room_input(conn, PERSON, row, store.delivery_payload(row))
        class Config:
            include_time_info = include_user_info = False
        return AgentInputMetadata(room=entry).render('words', Config()).splitlines()

    sid = create(owner, 'main')
    send(owner, sid, 'How does it work?\nMore', 'one')
    send(owner, sid, 'Second', 'two')
    # The list shows its first words meanwhile. They are not offered as a title.
    assert owner('GET', f'/api/sessions/{sid}').get_json()['title'] == 'How does it work?'
    hint = f"[No title yet. Once the subject is clear: vibe topic title {sid} 'short title' --if-untitled]"
    for wake in wakes[:2]:
        assert header(sid, wake) == [f'[Topic {sid}]', hint, 'words']
    chosen = create(owner, 'main')
    assert owner('PATCH', f'/api/sessions/{chosen}', payload={'title': 'Mine'}).status_code == 200
    send(owner, chosen)
    assert header(chosen, wakes[-1]) == [f'[Topic {chosen} "Mine"]', 'words']


def test_a_removed_partner_leaves_the_topic_to_read(talk, partner):  # noqa: F811
    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner)
    send(owner, sid)
    tid = start(engine, wakes)
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, tid)
    assert end(engine, tid)
    unheard = send(owner, sid, 'Not heard', 'waiting')
    bots.remove_bot(bot.handle)
    assert shown(owner, sid) == [('user', 'A question')] and waiting(owner, sid) == [unheard['id']]
    for method, path in (('POST', 'messages'), ('POST', 'cancel'), ('POST', 'reset')):
        refused = owner(method, f'/api/sessions/{sid}/{path}', payload={'text': 'no'} if path == 'messages' else {})
        assert (refused.status_code, refused.get_json()['code']) == (409, 'bot_unavailable')
    for handle, code in ((bot.handle, 'bot_unavailable'), ('nobody', 'unknown_bot'), (None, 'unknown_bot')):
        refused = owner('POST', '/api/sessions', payload={'partner': handle})
        assert (refused.status_code, refused.get_json()) == (409, {'code': code})
    assert page(owner, sid, 'turn-state')['foreground'] == 'idle'
    assert len(wakes) == 2
    bots.set_bot(bot.agent.name, display_name='Again')
    send(owner, sid, 'back', 'two')
    assert wakes[-1]['session_id'] == bot.session_id


@pytest.mark.asyncio
async def test_a_reset_draws_one_line_in_every_room(talk, here, monkeypatch):  # noqa: F811
    """MESSAGE-DELIVERY-345: The partner forgets what was said in all of them, wherever the reset was asked for."""
    from storage.agent_transcript import SQLiteTranscriptStore

    engine, owner, wakes = talk
    other = create(owner, 'main')
    rooms = {PERSON, here, other}
    send(owner, here, 'Before')
    tid = await begin(engine, wakes[0])
    await step(engine, tid, 'answer', address=here, words='Answer')
    assert end(engine, tid, text='Done')
    transcript = SQLiteTranscriptStore(engine)

    def reset():
        return transcript.reset_conversation(PERSON, notice='Conversation reset')

    def lines(sid):
        return [row for row in page(owner, sid)['messages'] if row['metadata'].get('event') == 'conversation_reset']

    def heads():
        with engine.connect() as conn:
            return set(conn.exec_driver_sql('SELECT session_id FROM message_revision_heads').scalars())

    assert here in heads()
    first = await reset()
    assert not heads()  # What it forgot, it cannot rewrite.
    assert first['changed'] and {line['session_id'] for line, new in first['topics'] if new} == rooms - {PERSON}
    assert all(len(lines(sid)) == 1 for sid in rooms)
    assert shown(owner, here)[0] == ('user', 'Before')  # The words stay to read.
    again = await reset()
    assert not again['changed'] and not any(new for _, new in again['topics'])

    # Something is heard in one room, sent before the reset. The next line is drawn there, and not where nothing was.
    wakes.clear()
    send(owner, here, 'After', key='second')
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at='2026-01-01T00:00:00Z' WHERE id=?", (wakes[0]['id'],))
    tid = await begin(engine, wakes[0], 'turn_after')
    assert end(engine, tid, text='Done again')
    assert (await reset())['changed']
    assert len(lines(here)) == 2 and len(lines(other)) == 1
    body = {'ok': True, 'session_id': PERSON, 'message_id': lines(PERSON)[-1]['id'], 'reset_at': 'now',
            'topics': {sid: {'session_id': sid, 'message_id': lines(sid)[-1]['id'], 'reset_at': 'now'} for sid in rooms - {PERSON}}}
    monkeypatch.setattr(internal_client, 'reset_bot_conversation', AsyncMock(return_value={'status_code': 200, 'body': body}))
    answer = owner('POST', f'/api/sessions/{here}/reset', payload={}).get_json()
    assert answer == {'ok': True, 'session_id': here, 'message_id': lines(here)[-1]['id'], 'reset_at': 'now'}
    if here != PERSON:  # An ended topic offers it too: what is forgotten is the partner's.
        wakes.clear()
        send(owner, here, 'Last', key='third')
        assert end(engine, await begin(engine, wakes[0], 'turn_last'), text='ok')
        assert owner('DELETE', f'/api/sessions/{here}').status_code == 200
        assert owner('POST', f'/api/sessions/{here}/reset', payload={}).status_code == 200
        assert (await reset())['changed'] and len(lines(here)) == 3


@pytest.mark.asyncio
async def test_a_return_tells_the_topics_that_have_words_after_the_point(talk, monkeypatch, published):  # noqa: F811
    from core.handlers import restore_points as handler
    from storage import restore_points

    engine, owner, wakes = talk
    spoken, quiet = create(owner, 'main'), create(owner, 'main')
    send(owner, quiet, 'Before the point')
    assert end(engine, await begin(engine, wakes.pop(), 'turn_before'), text='ok')
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
        point = restore_points.save(conn, PERSON, handler.capture(conn, PERSON), kind='manual', label=None)
        at = conn.exec_driver_sql('SELECT created_at FROM restore_points WHERE id=?', (point,)).scalar()
    send(owner, spoken, 'After the point')
    assert end(engine, await begin(engine, wakes.pop(), 'turn_after'), text='ok')

    async def fenced(manager, adapter, sid, operation, **_):
        return operation()

    monkeypatch.setattr(handler, '_fenced', fenced)
    manager = SimpleNamespace(_sqlite_engine=lambda: engine, controller=None)

    def lines(sid):
        return [row for row in page(owner, sid)['messages'] if row['metadata'].get('event') == 'context_returned']

    def asked(pid):
        with engine.connect() as conn:
            read = handler._read(conn, PERSON, pid, None)
        return read['messages_removed'], read['topics_forgotten']

    async def back_to(pid, **settings):
        return await handler._return_to_point(manager, PERSON, pid, **settings)

    def save():
        with engine.begin() as conn:
            return restore_points.save(conn, PERSON, handler.capture(conn, PERSON), kind='manual', label=None)

    # Nothing leaves the main chat, where nothing was said. One topic has words after the point.
    assert asked(point) == (0, 1)
    with engine.connect() as conn:
        inbox = messages_service.list_inbox_sessions(conn, topics=True)['sessions']
    published.clear()
    result = await back_to(point, save_present=True, language='zh')
    assert 'topic_events' not in result
    line, = lines(spoken)
    assert line['metadata']['point_at'] == at and '的存档点，这之后在这里聊的，它不记得了。' in line['text']
    assert [row['id'] for kind, row in published if kind == 'message.new' and row['type'] == 'notify'] == [line['id']]
    assert not lines(quiet) and not lines(PERSON)
    assert shown(owner, spoken)[0] == ('user', 'After the point')
    with engine.connect() as conn:  # The line is no word of the partner: the Inbox stays as it was.
        assert messages_service.list_inbox_sessions(conn, topics=True)['sessions'] == inbox
    await back_to(point, save_present=False)
    assert len(lines(spoken)) == 1  # Said once, however often he goes back.

    # A line goes when the partner remembers again, and comes back with a memory that lacks the words.
    send(owner, spoken, 'After the return')
    assert end(engine, await begin(engine, wakes.pop(), 'turn_then'), text='ok')
    [forgot] = lines(spoken)
    with engine.begin() as conn:  # A line from before it had an id of its own kind is found as well.
        conn.exec_driver_sql("UPDATE messages SET id=? WHERE id=?", ('msg_older_line', forgot['id']))
    forgot['id'] = 'msg_older_line'
    later = save()
    published.clear()
    await back_to(result['saved_point_id'], save_present=False)
    [now] = lines(spoken)
    assert now['id'] != forgot['id'] and now['metadata']['point_at'] > at
    assert [(kind, row['id'], row.get('removed')) for kind, row in published if row.get('type') == 'notify'] == [
        ('message.updated', forgot['id'], True), ('message.new', now['id'], None)]
    await back_to(later, save_present=False)
    assert [row['id'] for row in lines(spoken)] == [forgot['id']]
    assert not lines(quiet) and not lines(PERSON)


@pytest.mark.asyncio
async def test_a_return_bears_a_message_taken_back_in_an_earlier_version(talk):  # noqa: F811
    from core.handlers import restore_points as handler
    from storage import context_return, restore_points

    engine, owner, wakes = talk
    sid = create(owner, 'main')
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
        point = restore_points.save(conn, PERSON, handler.capture(conn, PERSON), kind='manual', label=None)
    send(owner, sid, 'After the point')
    assert end(engine, await begin(engine, wakes.pop(), 'turn_after'), text='ok')
    with engine.begin() as conn:
        gone = messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='user', message_type='user', text='Gone')
        conn.exec_driver_sql("UPDATE messages SET type='topic_removed' WHERE id=?", (gone['id'],))
    context_return.switch(engine, PERSON, point, save_present=False)
    assert [row['metadata'].get('event') for row in page(owner, sid)['messages']] == [None, 'context_returned']


@pytest.mark.asyncio
async def test_a_stop_puts_back_unread_words_in_their_room(talk, here):  # noqa: F811
    """MESSAGE-DELIVERY-346: He stopped the partner before it read his last message. It reads it next, as said here."""
    from core.agent_input import resolve_room_input

    engine, owner, wakes = talk
    send(owner, here, 'First')
    tid = await begin(engine, wakes[0])
    late = send(owner, here, 'Late words', key='late')
    await hear(engine, tid, wakes[1])
    assert end(engine, tid, 'canceled', settled_by='stopped')
    said = shown(owner, here)
    with engine.begin() as conn:
        again = store.get_delivery(conn, heard_id(here, late['id']) + '~carry')
        assert again['session_id'] == PERSON and again['room_id'] == (None if here == PERSON else here)
        entry = resolve_room_input(conn, PERSON, again, {'source': 'user', 'platform': 'avibe'})
        assert entry.address == ('main' if here == PERSON else here)
    start(engine, [again], 'turn_again')
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, 'turn_again')
        assert conn.exec_driver_sql('SELECT type FROM messages WHERE id=?', (again['id'],)).scalar() == 'agent_initiated'
    assert shown(owner, here) == said
    # Now they are the work itself. A second Stop ends them for good.
    assert end(engine, 'turn_again', 'canceled', settled_by='stopped')
    with engine.connect() as conn:
        assert store.list_queued(conn, PERSON) == []


@pytest.mark.asyncio
async def test_words_in_a_topic_are_not_words_in_the_main_chat(talk):  # noqa: F811
    """MESSAGE-DELIVERY-345: The partner remembers both as said to it. Who reads by Session must not take one for the other."""
    from datetime import datetime, timezone

    from core.services.who import Roster
    from core.web_push_notifications import WEB_PUSH_USER_KEYS_METADATA, _web_push_user_keys_for_message
    from storage.inbox_questions import _humans

    engine, owner, wakes = talk
    topic = create(owner, 'main')
    send(owner, topic, 'Topic words')
    tid = await begin(engine, wakes[0])
    with engine.begin() as conn:
        assert messages_service.first_user_text(conn, PERSON) == ''
        assert messages_service.first_user_text(conn, topic) == 'Topic words'
        assert list(_humans(conn, None, PERSON)) == [] and len(list(_humans(conn, None, topic))) == 1
        word = messages_service.append(conn, scope_id=None, session_id=PERSON, platform='avibe', author='agent',
                                       text='To the main chat', message_type='result')
        conn.exec_driver_sql("UPDATE messages SET metadata_json=json_object(?, json_array('me')) WHERE author='user'",
                             (WEB_PUSH_USER_KEYS_METADATA,))
        assert _web_push_user_keys_for_message(conn, word['id']) == []
        word = messages_service.append(conn, scope_id=None, session_id=topic, platform='avibe', author='agent',
                                       text='To the topic', message_type='result')
        assert _web_push_user_keys_for_message(conn, word['id']) == ['me']
        roster = Roster(conn, None, now=datetime.now(timezone.utc))
        assert roster.message(PERSON, 'user', author='user') is None
    assert end(engine, tid)
