"""A topic is a private transcript; its Bot's one Session owns every Turn."""
import asyncio
import gc
import json
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine, select, text

from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.messages import ToolCallBlock
from core.agent_input import harness_source
from core.im_reply import has_bound_room
from core import web_push_notifications
from modules.agents.base import AgentRequest
from storage import message_deliveries as store, topic_list_setting
from storage.background import run_update_event_transaction
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, messages, message_deliveries
from tests.agent_core.fakes import assistant, user
from tests.test_avibe_rooms import reply
from tests.test_partner_topics import partner, management_http, _assert_inert  # noqa: F401
from tests.test_vibey_agent import _Harness, _as_agent, _context, published  # noqa: F401
from vibe import internal_client


@pytest.fixture
def talk(partner, management_http, monkeypatch):
    engine = get_cached_sqlite_engine()
    owner = management_http('owner')
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
    wakes = []

    async def wake(payload, **kwargs):
        with engine.connect() as conn:
            row = store.get_delivery(conn, payload['user_message_id'])
            assert row['session_id'] == payload['session_id']
            wakes.append(row)
        return {'status_code': 202, 'body': {'ok': True}}

    monkeypatch.setattr(internal_client, 'dispatch_async', wake)
    return engine, owner, wakes


def create(owner, handle='research'):
    result = owner('POST', '/api/sessions', payload={'partner': handle, 'project_id': None})
    assert result.status_code in (200, 201), result.text
    topic = result.get_json()
    assert topic['partner'] == handle and topic['id'].startswith('top')
    return topic['id']


def send(owner, sid, text='A question', key='one'):
    response = owner('POST', f'/api/sessions/{sid}/messages', payload={
        'text': text, 'metadata': {'client_message_id': key}})
    assert response.status_code in (200, 202), response.text
    row = response.get_json()
    assert row['session_id'] == sid and row['text'] == text and row['type'] == 'user'
    return row


@pytest.mark.parametrize('fault', ['publish', 'decode', 'unavailable', 'timeout', 'status'])
def test_committed_send_survives_publication_or_wake_failure(talk, monkeypatch, fault):
    """The normal wake fixture always succeeds. Failure after commit must not invite a second send."""
    from vibe.sse_broker import broker

    engine, owner, wakes = talk
    sid = create(owner)
    wake = internal_client.dispatch_async

    async def dispatch(payload):
        result = await wake(payload)
        if fault == 'decode':
            raise json.JSONDecodeError('not JSON', 'Internal Server Error', 0)
        if fault == 'unavailable':
            raise internal_client.InternalServerUnavailable('offline')
        if fault == 'timeout':
            raise internal_client.InternalServerTimeout('timeout')
        if fault == 'status':
            return {'status_code': 500, 'body': {}}
        return result

    monkeypatch.setattr(internal_client, 'dispatch_async', dispatch)
    if fault == 'publish':
        monkeypatch.setattr(broker, 'publish', Mock(side_effect=RuntimeError('offline')))
    response = owner('POST', f'/api/sessions/{sid}/messages', payload={
        'text': 'A question', 'metadata': {'client_message_id': 'one'}})
    assert response.status_code == 200, response.text
    row = response.get_json()
    assert row['delivery_pending'] and row['dispatch_pending'] and row['draft_advanced'] and not row['draft']['text']
    assert row['metadata']['client_message_id'] == 'one' and row['delivery_id'] == wakes[0]['id']
    assert send(owner, sid)['id'] == row['id']
    assert history(engine, sid) == [('user', 'A question')]
    assert len({w['id'] for w in wakes}) == 1


def test_removed_partner_keeps_topic_history_and_restores_only_its_wakes(talk, partner, management_http):
    from storage.models import run_definitions as d

    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner)
    first = send(owner, sid)
    url = f'/api/sessions/{sid}/messages'
    metadata = {'created_by': {'caller': {'session_id': bot.session_id}}, 'wake_topic_id': sid}
    with engine.begin() as conn:
        for kind in ('scheduled', 'watch'):
            conn.execute(d.insert().values(id=kind, definition_type=kind, session_policy='create_per_run',
                                           enabled=1, created_at='2025-01-01', updated_at='2025-01-01',
                                           metadata_json=json.dumps(metadata)))
    preview = '/api/bots/research/remove-preview'
    assert management_http('member')('GET', preview).status_code == 403
    counts = owner('GET', preview).get_json()['counts']
    assert counts['tasks'] == counts['watches'] == 1
    assert bots.remove_bot(bot.handle).removal_counts == counts
    with engine.connect() as conn:
        assert conn.scalars(select(d.c.enabled)).all() == [0, 0]
    assert owner('GET', url).get_json()['messages'][0]['id'] == first['id']
    refused = owner('POST', url, payload={'text': 'not sent'})
    assert refused.get_json()['code'] == 'bot_unavailable'
    assert len(wakes) == 1
    bots.set_bot(bot.agent.name, display_name='Again')
    with engine.connect() as conn:
        assert [(row.enabled, json.loads(row.metadata_json)['wake_topic_id']) for row in conn.execute(select(d))] == [
            (1, sid), (1, sid)]
    send(owner, sid, text='back', key='two')
    assert [row['session_id'] for row in wakes] == [bot.session_id, bot.session_id]


def status(owner, sid):
    return owner('GET', f'/api/sessions/{sid}').get_json()['agent_status']


def history(engine, sid):
    with engine.connect() as conn:
        _assert_inert(conn, sid)
        return [tuple(r) for r in conn.execute(select(messages.c.type, messages.c.content_text).where(
            messages.c.session_id == sid).order_by(messages.c.created_at, messages.c.id))]


def test_topic_voice_quoting_uses_only_the_visible_topic_and_separates_duplicate_keys(talk, partner):
    engine, owner, wakes = talk
    sid = create(owner)
    original = send(owner, sid, text='First line\nThen some   words')
    url = f'/api/sessions/{sid}/messages'
    body = {'text': 'Question', 'metadata': {'input': 'voice', 'client_message_id': 'two'}}

    def ask(mid, selection):
        response = owner('POST', url, payload={**body, 'quote': {'message_id': mid, 'text': selection}})
        assert response.status_code == 200, response.text
        return response.get_json()

    assert ask(original['id'], 'pending')['quote_dropped']
    tid = start(engine, [wakes[0]])
    with engine.begin() as conn:
        accept(conn, tid)
    assert end(engine, tid)
    other = send(owner, create(owner), text='Other conversation')
    row = ask(original['id'], 'some words')
    assert row['quote']['text'] == 'some words'
    assert row['quote']['author'] == 'user' and row['quote']['number'] == original['number'] != row['number']
    assert ask(original['id'], 'some words')['id'] == row['id']
    assert ask(original['id'], 'not present')['quote']['text'] == 'First line'
    dropped = ask(other['id'], None)
    assert dropped['quote_dropped'] and 'quote' not in dropped and dropped['text'] == 'Question'
    assert len({wake['id'] for wake in wakes}) == 6
    history = owner('GET', url).get_json()['messages']
    assert [item['quote']['text'] for item in history if 'quote' in item] == ['some words', 'First line']


def start(engine, rows, tid='turn_topic'):
    with engine.begin() as conn:
        store.claim_start_batch(conn, turn_id=tid, session_id=rows[0]['session_id'], backend='vibey',
                                deliveries=rows, dispatch_text=rows[0]['dispatch_text'])
    return tid


def accept(conn, tid):
    assert store.bind_native_start(conn, tid, expected_version=store.get_turn(conn, tid)['version'],
                                   runtime_key='runtime', runtime_turn_id=tid, native_turn_id='native')
    return store.materialize_start_acceptance(conn, turn_id=tid, evidence={'kind': 'accepted'})


def end(engine, tid, outcome='completed', text='final'):
    with run_update_event_transaction(engine) as conn:
        return store.terminalize_turn(conn, tid, outcome=outcome, settled_by='done', evidence_kind='result',
                                      evidence={'result_text': text})['changed']


def definition_facts():
    from core.caller_context import CallerContext
    from vibe.cli import _definition_metadata_with_scope

    return _definition_metadata_with_scope(CallerContext(session_id='ses_main'), scope_id=None)


def test_task_and_watch_creation_do_not_infer_a_topic(talk):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    assert 'wake_topic_id' not in definition_facts()


async def submit_wake(engine, trigger, sid, *, admitted=False):
    from unittest.mock import MagicMock
    from core import internal_server
    from core.scheduled_tasks import ScheduledTaskStore, TaskExecutionStore
    from core.session_turns import capture_scheduled_provenance
    from modules.im import MessageContext
    from storage.background import attach_agent_run_delivery_in_connection

    target = 'ses_main'
    metadata = {'wake_topic_id': sid}
    tasks = ScheduledTaskStore()
    requests = TaskExecutionStore()
    if trigger == 'scheduled':
        task = tasks.add_task(session_key='', prompt='wake', schedule_type='cron', cron='* * * * *',
                              timezone_name='UTC', session_id=target, session_policy='existing', metadata=metadata)
        tasks.load()
        task = tasks.get_task(task.id)
        assert task.metadata['wake_topic_id'] == sid
        run = requests.enqueue_task_run(task.id, task=task)
    elif trigger == 'agent_run':
        run = requests.enqueue_agent_run(session_id=target, session_policy='existing', message='wake',
            source_kind='harness_failure_report', source_actor='delivery_action', metadata=metadata)
    else:
        run = requests.enqueue_hook_send(session_key='', session_id=target, post_to=None, deliver_key=None,
            prompt='wake', agent_name=None, session_policy='existing', run_type='watch' if trigger == 'watch' else 'task_escalation',
            definition_id='watch', source_kind='watch', metadata=metadata)
    assert requests.claim(run.id)
    assert requests.get_run(run.id)['metadata']['wake_topic_id'] == sid
    controller = MagicMock(computer_script_sessions=None, computer_script_interactions=None)
    internal_server.create_app(controller)
    context = MessageContext(user_id='workbench', channel_id=target, platform='avibe',
        message_id=f'{trigger}:wake:{run.id}', platform_specific={'agent_session_id': target,
            'task_trigger_kind': trigger, 'task_execution_id': run.id, 'task_definition_id': run.task_id,
            'source_kind': run.source_kind, 'agent_session_target': {'agent_backend': 'vibey'}})
    if admitted:
        # Frozen rc20 shape. Only a Delivery has these three facts; a stored
        # Run by itself must pass through today's actual admission instead.
        did = 'topic:' + store.new_delivery_id()
        provenance = capture_scheduled_provenance(context)
        provenance['platform_specific']['wake_topic_id'] = sid
        with run_update_event_transaction(engine) as conn:
            store.insert_delivery(conn, delivery_id=did, session_id=target, priority='p3', state='queued',
                snapshot=store.message_snapshot(scope_id=None, session_id=target, platform='avibe', author='harness',
                    source='harness', message_type='harness', text='wake', native_message_id=context.message_id,
                    metadata={'scheduled_provenance': provenance}), dispatch_text='wake',
                history_event={'kind': 'admission', 'priority': 'p3', 'state': 'reserved',
                               'context': {'wake_topic_id': sid, 'wake_topic_title': 'A question'}})
            assert attach_agent_run_delivery_in_connection(conn, run.id, session_id=target, delivery_id=did)
    else:
        await controller.session_turn_gate.submit_scheduled(target, context, 'wake')
        did = context.platform_specific['delivery_id']
    with engine.connect() as conn:
        row = store.get_delivery(conn, did)
    # The partner is idle, so an ordinary wake is already being started; a private one from rc20 only waits.
    assert row['state'] == 'queued' or (row['state'] == 'claimed' and not admitted)
    return row, controller.session_turns, context


@pytest.mark.asyncio
@pytest.mark.parametrize('trigger', ['scheduled', 'watch', 'hook', 'agent_run'])
async def test_rc20_mark_does_not_route_a_new_delivery(talk, trigger):
    engine, owner, _ = talk
    sid = create(owner, 'main')
    send(owner, sid)
    row, manager, context = await submit_wake(engine, trigger, sid)
    manager._hydrate_delivery_batch_context(context, [row])
    header, = context.platform_specific['harness_sources']
    assert not row['id'].startswith('topic:') and 'room=' not in header
    assert 'wake_topic_id' not in store.delivery_admission_context(row)
    assert store.initial_delivery_event(row)['priority'] == ('p3' if trigger == 'scheduled' else 'p1')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['startup', 'sweep', 'failed'])
async def test_private_delivery_queued_at_upgrade_never_publishes(talk, management_http, case):
    from types import SimpleNamespace
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
    from core.session_turns import _collect_delivery_segment
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.models import agent_runs

    engine, owner, _ = talk
    sid = create(owner, 'main')
    row, gate, context = await submit_wake(engine, 'scheduled', sid, admitted=True)
    rid = context.platform_specific['task_execution_id']
    with engine.connect() as conn:
        queued, = store.claimable_fifo_prefix(conn, 'ses_main')
    # An ordinary neighbour from the same Task cannot take the private input
    # into a shared Turn, in either FIFO order.
    public = dict(queued, id='msg_public', delivery_id='msg_public')
    assert _collect_delivery_segment([public, queued]) == [public]
    assert _collect_delivery_segment([queued, public]) == [queued]
    gate._hydrate_delivery_batch_context(context, [row])
    header, = context.platform_specific['harness_sources']
    assert 'room=' not in header
    tid = start(engine, [row], 'wake')
    with engine.begin() as conn:
        assert accept(conn, tid) and store.topic_only(conn, tid)
    await consume_topic(engine, row['id'])
    answer = 'Zebrafink private answer'
    await SQLiteTranscriptStore(engine).append_response('ses_main', assistant(answer), final=True, turn_id=tid)
    evidence = {'result_text': answer, 'settles_run': True}
    if case == 'failed':
        evidence['terminal_error'] = 'Zebrafink private diagnostic'
    with run_update_event_transaction(engine) as conn:
        assert store.terminalize_turn(conn, tid, outcome='failed' if case == 'failed' else 'completed',
            settled_by='terminal_result', evidence_kind='terminal_result', evidence=evidence)['changed']
    # The Turn is terminal but its Run has not settled at the restart.
    requests = TaskExecutionStore()
    service = ScheduledTaskService(controller=SimpleNamespace(platform_settings_managers={}, agent_service=None),
                                   store=ScheduledTaskStore(), request_store=requests)
    gate.controller.scheduled_task_service = service
    if case == 'sweep':
        gate._reconcile_terminal_agent_runs()
    else:
        await gate.recover_durable_delivery_state(service_restart=True)
    if case == 'failed':
        await service._drain_failure_notices()
        notice = requests.sqlite_backend.owed_failure_notice(rid)
        assert notice['state'] == 'skipped' and notice['skip_reason'] == 'private_delivery'
    with engine.connect() as conn:
        run, = conn.execute(select(agent_runs)).mappings().all()
    assert run['status'] == ('failed' if case == 'failed' else 'succeeded')
    assert not run['result_text'] and 'Zebrafink' not in str(dict(run))
    response = management_http('member')('GET', f'/api/harness/runs/{rid}')
    assert response.status_code == 200 and 'Zebrafink' not in response.text
    assert owner('GET', '/api/sessions/ses_main/messages').get_json()['messages'] == []
    assert not history(engine, sid)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_scripted_reply_lands_only_once_and_only_in_owner_inbox(talk, partner, management_http, tmp_path, failure,
                                                                    published, monkeypatch):
    engine, owner, wakes = talk
    bot, bots = partner
    push = Mock()
    monkeypatch.setattr(web_push_notifications, 'maybe_notify_inbox_message', push)
    sid = create(owner)
    question = send(owner, sid)
    assert send(owner, sid)['id'] == question['id']
    assert status(owner, sid) == 'running'
    assert "pending_inputs" not in owner("GET", f"/api/sessions/{sid}").text
    delivery, duplicate = wakes
    assert duplicate == delivery
    wakes.pop()
    assert delivery['session_id'] == bot.session_id and delivery['priority'] == 'p1'
    spec = store.scheduled_delivery_provenance(store.delivery_payload(delivery))['platform_specific']
    room = 'avibe::channel::' + sid
    assert f'IM avibe room={room} topic="A question" audience=owner-only' in harness_source(spec)
    tid = start(engine, wakes)
    call = ToolCallBlock('post', 'reply', {'room': room, 'text': 'Here it is.'})
    finish = ProviderError('invalid_request', 'private provider failure', False) if failure else Done(assistant('<silent>sent</silent>'))
    scripts = [[Done(assistant('Private narration before looking at the question. ' * 10, calls=(call,)))], [finish]]
    h = _Harness(engine, tmp_path, 'avibe', scripts, session_id=bot.session_id)
    h.controller.vibe_agent_store = bots.store
    context = _context('avibe', bot.session_id, turn_id=tid, delivery_id=delivery['id'])
    context.platform_specific.update(spec)
    body = delivery['dispatch_text']
    request = AgentRequest(context=context, message=body, user_message=body, working_path=str(bot.directory),
                           base_session_id=bot.session_id, composite_session_id=bot.session_id,
                           session_key='avibe::' + bot.session_id, vibe_agent_model='test-model')
    await h.agent.handle_message(_as_agent(request, bot.agent))
    assert status(owner, sid) == 'idle'
    assert end(engine, tid, 'failed' if failure else 'completed') and not end(engine, tid)
    assert not [e for e, row in published if row.get('session_id') == bot.session_id
                and e not in {'turn.start', 'turn.end', 'session.status'}]
    for read in (owner, management_http('member')):
        transcript = read('GET', f'/api/sessions/{bot.session_id}/messages').get_json()
        assert transcript['messages'] == []
        activity = read('GET', f'/api/sessions/{bot.session_id}/activity')
        assert 'Here it is.' not in activity.text and 'Private narration' not in activity.text
    assert history(engine, sid) == [('user', 'A question'), ('result', 'Here it is.')]
    assert any(e == 'message.new' and row.get('session_id') == sid for e, row in published)
    assert any(e == 'inbox.session.updated' and row.get('session_id') == sid for e, row in published)
    assert [c.args[0]['text'] for c in push.call_args_list if c.args[0]['session_id'] == sid] == ['Here it is.']
    inbox = owner('GET', '/api/inbox?category=bot').get_json()
    assert inbox['unread_by_session'][sid] == 1 and inbox['unread_by_category']['bot'] >= 1
    assert owner('GET', f'/api/sessions/{sid}/bootstrap').get_json()['unread_count'] == 1
    assert owner('POST', f'/api/sessions/{bot.session_id}/mark-read', payload={}).get_json()['unread_by_session'][sid] == 1
    assert sid not in owner('POST', f'/api/sessions/{sid}/mark-read', payload={}).get_json()['unread_by_session']
    assert sid not in management_http('member')('GET', '/api/inbox').text


@pytest.mark.asyncio
async def test_marked_private_failure_and_retry_belong_to_owner_in_main(talk, partner, management_http, tmp_path, published):
    from core.backend_failure_retry import admission_denial
    from storage import turn_speech

    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner)
    other = create(owner)
    with engine.begin() as conn:
        turn_speech.set_enabled(conn, bot.session_id, True)
    send(owner, sid, 'PrivateQuestion')
    [delivery] = wakes
    assert status(owner, sid) == 'idle'
    tid = start(engine, wakes)
    assert status(owner, other) == 'running'
    h = _Harness(engine, tmp_path, 'avibe', [[ProviderError('invalid_request', 'private diagnostic', False)]],
                 session_id=bot.session_id)
    h.controller.vibe_agent_store = bots.store
    context = _context('avibe', bot.session_id, turn_id=tid, delivery_id=delivery['id'])
    context.platform_specific.update(store.scheduled_delivery_provenance(store.delivery_payload(delivery))['platform_specific'])
    from core.backend_failure import backend_failure_notification_output

    context.platform_specific['speaks_by_send'] = True
    await h.controller.emit_agent_message(context, 'notify', 'unaccepted start diagnostic',
        output=backend_failure_notification_output(context, 'vibey', failure_id='preaccept'))
    assert not h.rows('notify')
    context.platform_specific.pop('speaks_by_send')
    body = delivery['dispatch_text']
    request = AgentRequest(context=context, message=body, user_message=body, working_path=str(bot.directory),
                           base_session_id=bot.session_id, composite_session_id=bot.session_id,
                           session_key='avibe::' + bot.session_id, vibe_agent_model='test-model')
    await h.agent.handle_message(_as_agent(request, bot.agent))
    assert end(engine, tid, 'failed', 'private diagnostic')
    assert history(engine, sid) == [('user', 'PrivateQuestion')]
    assert status(owner, sid) == status(owner, other) == 'idle'
    url = f'/api/sessions/{bot.session_id}/messages'
    member = management_http('member')
    rows = member('GET', url).get_json()['messages']
    [notice] = [row for row in rows if row['type'] == 'notify']
    assert notice['metadata']['retry_owner_only'] is True
    assert 'PrivateQuestion' not in repr(rows) and 'private diagnostic' not in repr(rows)
    press = {'retry_for': notice['id']}
    assert member('POST', url, payload=press).status_code == 409
    assert len(wakes) == 1
    with engine.begin() as conn:
        turn_speech.set_enabled(conn, bot.session_id, False)
    assert owner('POST', url, payload=press).status_code == 409
    with engine.begin() as conn:
        turn_speech.set_enabled(conn, bot.session_id, True)
    assert owner('POST', url, payload=press).status_code in (200, 202)
    assert member('POST', url, payload=press).status_code == 409
    retry = wakes[-1]
    with engine.begin() as conn:
        assert store.failure_retry_binding(retry)['retry_owner_only'] is True
        assert admission_denial(conn, retry) is None
        turn_speech.set_enabled(conn, bot.session_id, False)
        assert admission_denial(conn, retry) == 'retry_not_available'
        turn_speech.set_enabled(conn, bot.session_id, True)
    again = start(engine, [retry], tid='private_retry')
    with engine.begin() as conn:
        claimed = store.get_delivery(conn, retry['id'])
        assert not store.failure_retry_binding(claimed, unclaimed_only=True)
        turn_speech.set_enabled(conn, bot.session_id, False)
        assert admission_denial(conn, claimed) == 'retry_not_available'
        assert accept(conn, again)
        assert turn_speech.private_retry(conn, again)


def accept_with_topic_steer(engine, starter, topic):
    # Different Message identities cannot share a batch; the second input steers the active Turn.
    tid = start(engine, [starter])
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, tid)
        assert store.open_steer_attempt(conn, topic['id'], expected_version=topic['version'], turn_id=tid,
                                        attempt_id='topic_steer', expected_native_turn_id='native')
        assert store.materialize_steer_acceptance(conn, leader_delivery_id=topic['id'],
            expected_attempt_id='topic_steer', turn_id=tid, evidence={'kind': 'accepted'})
        assert len([row for row in store.deliveries_for_turn(conn, tid) if row['state'] == 'accepted']) == 2
    return tid


def test_private_retry_wakes_but_never_retires_a_carried_letter(talk):
    from core.backend_failure_retry import admission_denial
    from storage import messages_service, turn_speech

    engine, owner, wakes = talk
    main = 'ses_main'
    with engine.begin() as conn:
        turn_speech.set_enabled(conn, main, True)
        letter = store.insert_delivery(conn, delivery_id='letter', session_id=main, priority='p3', state='queued',
            dispatch_text='letter', snapshot=store.message_snapshot(scope_id=None, session_id=main, platform='avibe',
                author='harness', source='harness', message_type='harness', text='letter'))
    send(owner, create(owner, 'main'))
    tid = accept_with_topic_steer(engine, letter, wakes[0])
    with run_update_event_transaction(engine) as conn:
        store.terminalize_turn(conn, tid, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result',
            evidence={'output_provenance': {'unprocessed_model_route_failure': True, 'outage_route': ['vibey', 'old']}})
        notice = messages_service.append(conn, session_id=main, scope_id=None, platform='avibe', author='agent',
            source='agent', message_type='notify', text='Failed',
            metadata={'backend': 'vibey', 'event': 'backend_failure', 'turn_id': tid, 'failure_id': 'turn:' + tid})
    assert owner('POST', f'/api/sessions/{main}/messages', payload={'retry_for': notice['id']}).status_code in (200, 202)
    with engine.begin() as conn:
        turn_speech.set_enabled(conn, main, False)
        carried = store.get_delivery(conn, 'letter~carry')
        binding = store.failure_retry_binding(carried)
        assert binding['carry_wake'] and binding['retry_owner_only']
        assert admission_denial(conn, carried) is None
    again = start(engine, [carried], tid='letter_after_switch')
    with engine.begin() as conn:
        assert accept(conn, again)


@pytest.mark.parametrize('outcome,text,kind', [('completed', 'visible', 'result'), ('completed', '', 'error'),
                                               ('failed', 'private failure', 'error')])
def test_restart_terminal_covers_each_unanswered_room_once(talk, outcome, text, kind):
    engine, owner, wakes = talk
    rooms = [create(owner), create(owner)]
    for sid in rooms:
        send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert len(accept(conn, tid)) == 2
    engine.dispose()  # nothing in a live tool or adapter can supply the destination
    assert end(engine, tid, outcome, text) and not end(engine, tid, outcome, text)
    for sid in rooms:
        question, answer = history(engine, sid)
        assert answer[0] == kind and answer[1] and 'private failure' not in answer[1]
        if kind == 'result':
            assert answer[1] == text
        assert status(owner, sid) == 'idle'


@pytest.mark.asyncio
async def test_duplicate_tool_after_archive_and_disable_and_owner_only(talk, management_http):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    url = f'/api/sessions/{sid}'
    member = management_http('member')
    assert member('POST', '/api/sessions', payload={'partner': 'main'}).status_code == 403
    assert member('POST', url + '/messages', payload={'text': 'no'}).status_code == 404
    assert owner('POST', url + '/messages', payload={'text': 'no', 'content': {'attachments': [{}]}}).status_code == 400
    assert not wakes and has_bound_room(engine, 'ses_main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    assert owner('DELETE', url).status_code == 200
    assert owner('POST', url + '/messages', payload={'text': 'no'}).status_code == 409
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    assert not has_bound_room(engine, 'ses_main')
    assert owner('POST', url + '/messages', payload={'text': 'no'}).status_code >= 400
    assert (await reply(engine, 'avibe::channel::' + sid, turn=tid))['ok']
    end(engine, tid)
    assert history(engine, sid) == [('user', 'A question'), ('result', 'yes')]
    assert sid not in owner('GET', '/api/inbox').text


def test_admission_failure_rolls_back_title_and_input(talk, monkeypatch):
    engine, owner, wakes = talk
    sid = create(owner)
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError

    def reject(conn, cursor, statement, params, context, many):
        if statement.startswith('INSERT INTO message_deliveries'):
            raise IntegrityError(statement, (), RuntimeError('fixture'))

    event.listen(engine, 'before_cursor_execute', reject)
    try:
        try:
            assert owner('POST', f'/api/sessions/{sid}/messages', payload={'text': 'lost'}).status_code >= 400
        except IntegrityError:
            pass
    finally:
        event.remove(engine, 'before_cursor_execute', reject)
    assert not wakes and not history(engine, sid)
    with engine.connect() as conn:
        assert not conn.scalar(select(agent_sessions.c.title).where(agent_sessions.c.id == sid))
        assert not conn.scalar(select(message_deliveries.c.id))


@pytest.mark.asyncio
async def test_only_bound_agent_can_post_twice_or_from_later_work(talk):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    room = 'avibe::channel::' + sid
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    for body in ('checking', 'ready'):
        assert (await reply(engine, room, body, turn=tid))['ok']
    assert end(engine, tid)
    later = start(engine, [main_delivery(engine)], 'turn_later')
    with engine.begin() as conn:
        accept(conn, later)
    assert (await reply(engine, room, 'later', turn=later))['ok']
    assert (await reply(engine, 'avibe::channel::' + create(owner), turn=later))['code'] == 'not_bound'
    assert [x[1] for x in history(engine, sid)] == ['A question', 'checking', 'ready', 'later']


@pytest.mark.parametrize('stopped', [True, False])
def test_person_input_never_replayed_after_stop_or_provider_failure(talk, stopped):
    engine, owner, wakes = talk
    sid = create(owner)
    send(owner, sid)
    tid = start(engine, wakes)
    with run_update_event_transaction(engine) as conn:
        accept(conn, tid)
        store.terminalize_turn(conn, tid, outcome='canceled' if stopped else 'failed',
                               settled_by='stopped' if stopped else 'terminal_result', evidence_kind='terminal_result',
                               evidence={'output_provenance': {'error_kind': 'network', 'turn_id': tid}})
        assert not store.list_queued(conn, wakes[0]['session_id'])
    assert history(engine, sid)[1][0] == 'error' and status(owner, sid) == 'idle'


def test_person_stop_retires_unwritten_topic_privately(talk, management_http, published):
    """MESSAGE-DELIVERY-022: only the originating topic message carries the unsent fact."""
    from tests.test_session_delivery_fsm import SessionTurnManager, _Controller, _context
    from tests.test_partner_topic_media import upload

    engine, owner, wakes = talk
    sid, other = create(owner), create(owner)
    url = f'/api/sessions/{sid}'
    card = upload(owner, sid)
    quote = '> private quote\n\ncheck the file'
    body = {'text': quote, 'content': {'attachments': [card]}, 'metadata': {'client_message_id': 'original'}}
    original = owner('POST', url + '/messages', payload=body).get_json()
    start(engine, wakes)
    partner_id = wakes[0]['session_id']
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    manager._active_identity = lambda *_: None
    manager._run = AsyncMock()
    assert asyncio.run(manager.cancel(partner_id, person_stop=True))['ok']
    manager._run.assert_not_awaited()
    with engine.connect() as conn:
        assert store.get_delivery(conn, wakes[0]['id'])['state'] == 'retired'
        assert not store.list_queued(conn, partner_id, include_steering=True)
    assert status(owner, sid) == 'idle'
    assert history(engine, sid) == [('user', quote)]  # also readable on downgrade
    assert not owner('GET', f'/api/sessions/{partner_id}/messages').get_json()['messages']
    assert original['delivery_pending'] and 'unsent' not in original
    assert ('queue.updated', {'session_id': sid}) not in published
    item, = [data for event, data in published if event == 'message.updated' and data['id'] == original['id']]
    duplicate = owner('POST', url + '/messages', payload=body).get_json()
    for msg in (item, duplicate, *(owner('GET', url + suffix).get_json()['messages'][0]
                                   for suffix in ('/messages', '/bootstrap'))):
        assert msg['id'] == original['id'] and msg['unsent'] is True and not msg.get('delivery_pending')
        assert msg['text'] == quote and msg['content']['attachments'] == [card]
    for foreign in (partner_id, other, sid):
        base = f'/api/sessions/{foreign}'
        assert not owner('GET', base + '/queue').get_json()['queued']
        if foreign != sid:
            assert original['id'] not in owner('GET', base + '/messages').text
    for denied in (management_http('member'), management_http('owner', access_source='organization_group')):
        for suffix in ('/messages', '/bootstrap', '/messages/find?q=private'):
            assert denied('GET', url + suffix).status_code == 404
    body['metadata']['client_message_id'] = 'resend:' + item['id']
    one, two = [page('POST', url + '/messages', payload=body).get_json() for page in (owner, management_http('owner'))]
    assert original['id'] != one['id'] == two['id']
    assert original['delivery_id'] != one['delivery_id'] == two['delivery_id']
    assert one['session_id'] == sid and one['text'] == quote and one['content']['attachments'] == [card]
    assert wakes[-1]['session_id'] == partner_id and len(history(engine, sid)) == 2
    assert 'unsent' not in one and one['delivery_pending']
    assert status(owner, sid) == 'running'
    # Settling removes the pending flag, not the proof that these words never went out.
    follow = owner('POST', url + '/messages', payload={
        'text': 'next', 'quote': {'message_id': original['id'], 'text': None}}).get_json()
    assert follow['text'] == 'next' and follow['quote_dropped'] and 'quote' not in follow


@pytest.mark.parametrize('case', ['refused', 'forced', 'exhausted', 'unknown', 'mixed', 'disabled',
                                  'model_supply_refusal', 'model_hub_route_unconfigured', 'model_hub_model_unlisted'])
def test_topic_only_final_proven_no_write_is_unsent(talk, published, case, monkeypatch, management_http):
    from tests.test_session_delivery_fsm import SessionTurnManager, _Controller, _context
    from tests.test_partner_topic_media import path_of, post, upload
    from storage import messages_service

    engine, owner, wakes = talk
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, 'maybe_notify_inbox_message', push)
    sid = create(owner, 'main')
    if case == 'refused':
        card = upload(owner, sid)
        question = post(owner, sid, [card]).get_json()
        path_of(engine, card['token']).unlink()
    else:
        question = send(owner, sid)
    delivery, = wakes
    did = delivery['id']
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    if case == 'refused':
        with run_update_event_transaction(engine) as conn:
            assert not path_of(engine, card['token']).exists()
            assert store.retire_not_written(conn, delivery['session_id'], did, reason='invalid_input_before_fifo_claim')
    else:
        if case == 'mixed':
            wakes.append(main_delivery(engine))
        tid = start(engine, wakes)
        if case == 'unknown':
            with engine.begin() as conn:
                assert store.mark_start_unknown(conn, tid, expected_version=store.get_turn(conn, tid)['version'],
                                                receipt={'reason': 'lost_receipt'})
            manager._active_identity = lambda *_: None
            assert asyncio.run(manager.cancel(delivery['session_id'], person_stop=True))['ok']
        elif case == 'forced':
            manager._settle_durable_prewrite_failure(tid, outcome='invalid_input', failure_evidence={'retire_input': True})
        elif case == 'disabled' or case.startswith('model_'):
            if case == 'disabled':
                manager.controller.config.language = 'zh'
            manager._settle_durable_prewrite_failure(tid, outcome='no_terminal_result', failure_evidence={
                'requires_explicit_retry': True, 'reason': 'model_hub_disabled' if case == 'disabled' else case,
                'terminal_error': 'private detail'})
        else:
            for attempt in range(3):
                manager._settle_durable_prewrite_failure(tid, outcome='no_terminal_result', resume_successors=False)
                if attempt < 2:
                    assert not push.called and not owner('GET', '/api/sessions/ses_main/messages').get_json()['messages']
                    assert status(owner, sid) == 'running'
                    with engine.connect() as conn:
                        batch = [store.get_delivery(conn, r['id']) for r in wakes]
                    assert all(r['state'] == 'queued' for r in batch)
                    tid = start(engine, batch, tid=f'retry_{attempt}')
    assert status(owner, sid) == 'idle'
    row = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages'][0]
    assert row['id'] == question['id'] and not row.get('delivery_pending')
    assert bool(row.get('unsent')) == (case != 'unknown')
    if case != 'unknown':
        assert [kind for kind, _ in history(engine, sid)] == ['user']
        assert any(e == 'message.updated' and r.get('unsent') for e, r in published)
    with engine.connect() as conn:
        assert store.get_delivery(conn, did)['state'] == 'retired'
    shared = management_http('member')('GET', '/api/sessions/ses_main/messages').get_json()['messages']
    if case == 'unknown':
        # Existing uncertain-write reporting is separate from a failed start.
        assert not shared and all(call.args[0]['session_id'] == sid for call in push.call_args_list)
        return
    if case in ('refused', 'forced', 'mixed'):
        assert not shared and not push.called
        return
    line, = shared
    assert line['type'] == 'notify' and line['metadata']['failure_id'] == 'turn:' + tid
    assert 'turn_id' not in line['metadata'] and '_web_push_' not in str(line)
    assert all(secret not in str(line) for secret in (sid, question['id'], 'A question', 'private detail'))
    assert line['metadata'].get('failure_next_step') == ('models' if case.startswith('model_') else None)
    if case == 'disabled':
        assert '模型网关' in line['text'] and line['text'].endswith('话题里有消息没有发出。')
    else:
        assert line['text'] == "Couldn't start. A message in a topic was not sent."
    assert [r['id'] for e, r in published if e == 'message.new' and r.get('type') == 'notify'] == [line['id']]
    assert [call.args[0]['id'] for call in push.call_args_list] == [line['id']]
    with engine.connect() as conn:
        assert messages_service.session_unread_summary(conn, 'ses_main')['unread_count'] == 1
        assert web_push_notifications._web_push_user_keys_for_message(conn, line['id']) == [
            json.loads(conn.scalar(select(messages.c.metadata_json).where(messages.c.id == question['id'])))['_web_push_user_key']]


@pytest.mark.parametrize('claimed', [False, True])
def test_retiring_an_unwritten_delivery_settles_the_topic(talk, claimed, published):
    engine, owner, wakes = talk
    sid = create(owner)
    question = send(owner, sid)
    if claimed:
        start(engine, wakes)
    with run_update_event_transaction(engine) as conn:
        current = store.get_delivery(conn, wakes[0]['id'])
        assert store.cas_delivery(conn, current['id'], expected_states=[current['state']],
                                  expected_version=current['version'], values={'state': 'retired', 'turn_id': None, 'turn_role': None, 'turn_position': None})
    assert status(owner, sid) == 'idle' and history(engine, sid)[1][0] == 'error'
    assert any(e == 'message.new' and row.get('type') == 'error' for e, row in published)
    assert any(e == 'message.updated' and row.get('id') == question['id'] and not row.get('delivery_pending')
               for e, row in published)


def test_topic_busy_survives_open_and_legacy_repairs(talk, published, monkeypatch):
    from datetime import datetime, timezone
    from core.services.who import Roster
    from tests.test_quota_episode import _manager

    engine, owner, _ = talk
    manager = _manager(engine)
    sid = create(owner)
    url = f'/api/sessions/{sid}'
    send(owner, sid)
    published.clear()

    async def controller(session_id):
        return {'body': await manager.turn_state_async(session_id)}

    probe = Mock(side_effect=controller)
    monkeypatch.setattr(internal_client, 'turn_state', probe)
    for suffix in ('/bootstrap', '/turn-state'):
        body = owner('GET', url + suffix).get_json()
        state = body.get('turn_state', body)
        assert state['foreground'] == 'running' and state['in_flight'] and state['native_turn_started']
    probe.assert_not_called()
    manager.reset_legacy_ownerless_status()
    manager.project_durable_agent_status()
    assert manager.turn_state(sid)['foreground'] == status(owner, sid) == 'running'
    assert not manager._repair_ownerless_running_projection(sid, observed_running=True)
    with engine.connect() as conn:
        assert Roster(conn, None, datetime.now(timezone.utc)).snapshot(session_id=sid)['session']['state'] == 'running'
    assert not published


def test_only_owner_keeps_a_topic_draft_and_replay_does_not_clear_the_next(talk, management_http):
    _, owner, _ = talk
    sid = create(owner)
    url = f'/api/sessions/{sid}/draft'
    assert owner('PUT', url, payload={'text': 'unsent'}).status_code == 200
    assert owner('GET', url).get_json()['text'] == 'unsent'
    sent = send(owner, sid)
    cleared = owner('GET', url).get_json()
    assert sent['draft_advanced'] and cleared == sent['draft'] and not cleared['text']
    assert owner('PUT', url, payload={'text': 'next', 'expected_updated_at': cleared['updated_at']}).status_code == 200
    replay = send(owner, sid)
    assert not replay['draft_advanced'] and replay['draft']['text'] == 'next'
    other = management_http('owner', access_source='organization_group')
    assert other('GET', url).status_code == other('PUT', url, payload={'text': 'no'}).status_code == 404




@pytest.mark.asyncio
@pytest.mark.parametrize('final', ['PrivateAnswer', '<silent>thanks</silent>', 'media'])
async def test_topic_only_turn_is_memory_not_shared_chat(talk, partner, management_http, tmp_path, final, published):
    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner)
    send(owner, sid, 'PrivateQuestion')
    tid = start(engine, wakes)
    with_file = final == 'media'
    if with_file:
        doc = tmp_path / 'PrivateAnswer.txt'
        doc.write_text('private')
        final = f'PrivateAnswer [download]({doc.as_uri()})'
    h = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(final))]], session_id=bot.session_id)
    h.controller.vibe_agent_store = bots.store
    delivery, = wakes
    context = _context('avibe', bot.session_id, turn_id=tid, delivery_id=delivery['id'])
    context.platform_specific.update(store.scheduled_delivery_provenance(store.delivery_payload(delivery))['platform_specific'])
    # A start can report failure before native acceptance. Its first emit
    # must neither publish a notice nor cache a public route for this Turn.
    await h.controller.emit_agent_message(context, 'notify', 'Private start failure', is_error=True)
    assert not h.rows('notify')
    body = delivery['dispatch_text']
    request = AgentRequest(context=context, message=body, user_message=body, working_path=str(bot.directory),
                           base_session_id=bot.session_id, composite_session_id=bot.session_id,
                           session_key='avibe::' + bot.session_id, vibe_agent_model='test-model')
    await h.agent.handle_message(_as_agent(request, bot.agent))
    with run_update_event_transaction(engine) as conn:
        assert conn.scalar(select(messages.c.context_seq).where(messages.c.id == delivery['id'])) is not None
        store.terminalize_turn(conn, tid, outcome='completed', settled_by='done', evidence_kind='result',
                               evidence=h.controller.terminal_evidence[-1])
    for role in ('member', 'viewer', 'owner'):
        read = management_http(role)
        for path in ('/messages', '/bootstrap', '/messages/find?q=Private', '/activity'):
            got = read('GET', '/api/sessions/' + bot.session_id + path)
            assert got.status_code in (200, 403, 404) and 'PrivateQuestion' not in got.text and 'PrivateAnswer' not in got.text
        assert bot.session_id not in read('GET', '/api/search/messages?q=PrivateQuestion').text
        assert 'PrivateQuestion' not in read('GET', '/api/inbox').text or role == 'owner'
    assert not [r for e, r in published if e == 'message.new' and r.get('session_id') == bot.session_id]
    assert status(owner, sid) == 'idle'
    if with_file:
        (kind, text), = history(engine, sid)[1:]
        assert kind == 'result' and text.startswith('PrivateAnswer [download](/api/media/') and text.endswith(')')
        url = text.split('](')[1][:-1]
        assert owner('GET', url).status_code == 200
        assert management_http('member')('GET', url).status_code == 404
    else:
        assert history(engine, sid)[1:] == ([] if final.startswith('<silent>') else [('result', final)])


def main_delivery(engine):
    with engine.begin() as conn:
        return store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id='ses_main',
            priority='p1', state='queued', snapshot=store.message_snapshot(
                scope_id=None, session_id='ses_main', platform='avibe', author='user', source='user', text='direct'),
            dispatch_text='direct')


@pytest.mark.asyncio
async def test_two_topics_one_explicit_answer_silent_end_and_button(talk):
    from core.message_answers import revision
    engine, owner, wakes = talk
    sid, forgotten = create(owner, 'main'), create(owner, 'main')
    for room in (sid, forgotten):
        send(owner, room)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    assert (await reply(engine, 'avibe::channel::' + sid, 'Pick one\n\n---\n[yes] | [no]', turn=tid))['ok']
    with run_update_event_transaction(engine) as conn:
        store.terminalize_turn(conn, tid, outcome='completed', settled_by='done', evidence_kind='result',
                               evidence={'intentional_silence': True, 'result_text': ''})
        mid, body = conn.execute(select(messages.c.id, messages.c.content_json).where(
            messages.c.session_id == sid, messages.c.type == 'result')).one()
        assert json.loads(body)['quick_replies'] == ['yes', 'no']
    assert history(engine, forgotten)[1][0] == 'error'
    payload = {'text': 'yes', 'metadata': {'quick_reply_for': mid}, 'revision': revision(['yes', 'no']),
               'operation_id': 'press'}
    url = f'/api/sessions/{sid}/messages'
    first = owner('POST', url, payload=payload)
    assert first.status_code == 200, first.text
    assert first.get_json()['id'] == owner('POST', url, payload=payload).get_json()['id']
    assert history(engine, sid) == [('user', 'A question'), ('result', 'Pick one'), ('user', 'yes')]
    with engine.connect() as conn:
        from storage import messages_service
        assert messages_service.get_quick_reply_chosen(conn, sid, mid) == 'yes'


def test_project_removal_keeps_both_halves(talk, tmp_path):
    from storage import projects_service
    from storage.models import scopes
    engine, owner, wakes = talk
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))['id']
    sid = owner('POST', '/api/sessions', payload={'partner': 'research', 'project_id': pid}).get_json()['id']
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    end(engine, tid)
    with engine.begin() as conn:
        scope = conn.scalar(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == sid))
        assert scope and conn.execute(scopes.delete().where(scopes.c.id == scope)).rowcount == 1
    assert history(engine, sid) == [('user', 'A question'), ('result', 'final')]


async def consume_topic(engine, did):
    from storage.agent_transcript import SQLiteTranscriptStore
    with engine.connect() as conn:
        mid = store.get_delivery(conn, did)['message_id']
    await SQLiteTranscriptStore(engine).consume_input('ses_main', mid, user('topic question'))


@pytest.mark.asyncio
async def test_reply_does_not_settle_same_topic_steer_still_outside_context(talk):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    send(owner, sid, 'Another question', 'two')
    second = wakes[1]
    with run_update_event_transaction(engine) as conn:
        assert store.open_steer_attempt(conn, second['id'], expected_version=second['version'], turn_id=tid,
                                        attempt_id='steer', expected_native_turn_id='native')
        assert store.materialize_acceptance(conn, delivery_id=second['id'], expected_attempt_id='steer', turn_id=tid,
                                            evidence={'kind': 'accepted'})
    assert (await reply(engine, 'avibe::channel::' + sid, 'First answer', turn=tid))['ok']
    assert status(owner, sid) == 'running'
    await consume_topic(engine, second['id'])
    assert end(engine, tid, text='Second answer')
    assert history(engine, sid)[-2:] == [('result', 'First answer'), ('result', 'Second answer')]


@pytest.mark.asyncio
@pytest.mark.parametrize('read', [False, True])
async def test_mixed_turn_check_returns_its_connection_without_an_old_snapshot(talk, read):
    """The check stops at the first shared input. Its unread rows must not follow the connection into the pool."""
    from storage.agent_session_rows import reserve_write_lock
    from storage.agent_transcript import SQLiteTranscriptStore

    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    direct = main_delivery(engine)
    with run_update_event_transaction(engine) as conn:
        accept(conn, tid)
        assert store.open_steer_attempt(conn, direct['id'], expected_version=direct['version'], turn_id=tid,
                                        attempt_id='steer', expected_native_turn_id='native')
        assert store.materialize_acceptance(conn, delivery_id=direct['id'], expected_attempt_id='steer', turn_id=tid,
                                            evidence={'kind': 'accepted'})
    await consume_topic(engine, wakes[0]['id'])
    with engine.connect() as conn:
        shared = store.get_delivery(conn, direct['id'])['message_id']
    await SQLiteTranscriptStore(engine).consume_input('ses_main', shared, user('direct'))
    one = create_engine(engine.url, pool_size=1, max_overflow=0)
    collecting = gc.isenabled()
    gc.disable()  # The service collects cycles rarely; reference counting alone must release the read.
    try:
        with one.connect() as conn:
            assert not store.topic_only(conn, tid, read=read)
        with engine.begin() as other:
            other.execute(text("INSERT INTO state_meta(key, value_json, updated_at) VALUES ('later', '1', 'now')"))
        with one.begin() as conn:
            assert conn.scalar(text("SELECT 1 FROM state_meta WHERE key = 'later'")) == 1
            reserve_write_lock(conn)
    finally:
        if collecting:
            gc.enable()
        one.dispose()


@pytest.mark.asyncio
async def test_direct_input_joining_topic_turn_keeps_the_main_reply(talk, management_http, published):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    direct = main_delivery(engine)
    with run_update_event_transaction(engine) as conn:
        accept(conn, tid)
        assert store.topic_only(conn, tid)
        assert store.open_steer_attempt(conn, direct['id'], expected_version=direct['version'], turn_id=tid,
                                        attempt_id='steer', expected_native_turn_id='native')
        assert store.materialize_acceptance(conn, delivery_id=direct['id'], expected_attempt_id='steer', turn_id=tid,
                                            evidence={'kind': 'accepted'})
        assert not store.topic_only(conn, tid)
    assert 'wake_topic_id' not in definition_facts()
    from core.message_dispatcher import ConsolidatedMessageDispatcher
    from core.message_output import MessageOutput
    from core.tool_activity import SOURCE_KEY, source_link
    from storage.agent_transcript import SQLiteTranscriptStore
    transcript = SQLiteTranscriptStore(engine)
    await consume_topic(engine, wakes[0]['id'])
    private = await transcript.append_response('ses_main', assistant('narration', calls=(ToolCallBlock('x', 'echo', {}),)),
                                               final=False, turn_id=tid)
    dispatcher = ConsolidatedMessageDispatcher(Mock())
    context = _context('avibe', 'ses_main', turn_id=tid, delivery_id=wakes[0]['id'])
    tool = MessageOutput(metadata={SOURCE_KEY: source_link(private.row_id, 'x')})
    assert dispatcher._topic_private(context, tool)
    assert (await reply(engine, 'avibe::channel::' + sid, 'PrivateAnswer', turn=tid))['ok']
    await transcript.consume_input('ses_main', direct['id'], user('direct'))
    await transcript.append_response('ses_main', assistant('DirectAnswer'), final=True, turn_id=tid)
    assert end(engine, tid)
    assert history(engine, sid)[1] == ('result', 'PrivateAnswer')
    for read in (owner, management_http('member')):
        rows = read('GET', '/api/sessions/ses_main/messages').get_json()['messages']
        assert [r['text'] for r in rows] == ['direct', 'DirectAnswer']
        assert 'PrivateAnswer' not in read('GET', '/api/sessions/ses_main/activity').text


@pytest.mark.asyncio
async def test_first_input_only_invites_its_partner_to_title_once(talk, partner, monkeypatch):
    from types import SimpleNamespace
    from core.agent_input import harness_hints
    from vibe import cli
    engine, owner, wakes = talk
    bot, _ = partner
    sid = create(owner)
    url = '/api/sessions/' + sid
    send(owner, sid, 'How does it work?')
    send(owner, sid, 'Second', key='two')
    sources = [store.scheduled_delivery_provenance(store.delivery_payload(row))['platform_specific'] for row in wakes]
    expected = f"Once the subject is clear, title this topic: vibe session update --session-id {sid} --title 'short title' --if-untitled"
    assert harness_hints(sources[0]) == (expected,) and not harness_hints(sources[1])
    assert expected not in owner('GET', url + '/messages').text
    assert not owner('GET', url).get_json()['metadata'].get('title_source')
    posted = Mock()
    monkeypatch.setattr(cli, '_post_session_activity_to_live_ui', posted)

    def title(caller):
        invocation = cli._ServiceInvocation({'AVIBE_SESSION_ID': caller}, '.', SimpleNamespace(session_engine=engine))
        return cli._session_update(SimpleNamespace(session_id=sid, title='Short', if_untitled=True), invocation)

    with pytest.raises(cli.TaskCliError):
        title('ses_main')
    result = await title(bot.session_id)()
    assert result['updated'] and result['session']['title'] == 'Short'
    assert not title(bot.session_id)['updated'] and posted.call_count == 1
    chosen = create(owner)
    assert owner('PATCH', '/api/sessions/' + chosen, payload={'title': 'Mine'}).status_code == 200
    send(owner, chosen)
    assert not harness_hints(store.scheduled_delivery_provenance(store.delivery_payload(wakes[-1]))['platform_specific'])


@pytest.mark.parametrize('from_phone', [True, False])
def test_topic_take_back_across_owner_devices(talk, from_phone):
    """MESSAGE-DELIVERY-022: strict author ids differ between the owner's two authenticated entry points."""
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import ui_server

    engine, phone, _ = talk
    client = ui_server.app.test_client()
    base = 'http://127.0.0.1:5123'
    headers = csrf_headers(client, base_url=base)

    def local(method, route, *, payload=None):
        return client.request(method, route, json=payload, headers=headers, base_url=base,
                              environ_base={'REMOTE_ADDR': '127.0.0.1'})

    sender, other = (phone, local) if from_phone else (local, phone)
    sid = create(phone)
    row = send(sender, sid)
    route = f"/api/sessions/{sid}/queue/{row['id']}"
    with engine.begin() as conn:
        m = messages.c
        author = conn.scalar(select(m.author_id).where(m.id == row['id']))
        assert author == ('remote:owner' if from_phone else 'local')
        conn.execute(messages.update().where(m.id == row['id']).values(author_id='remote:someone-else'))
    assert other('DELETE', route).status_code == 404
    with engine.begin() as conn:
        conn.execute(messages.update().where(m.id == row['id']).values(author_id=author))
    resend = 'resend:' + row['id']
    sent = [send(device, sid, key=resend) for device in (sender, other)]
    assert sent[0]['id'] == sent[1]['id'] and sent[0]['delivery_id'] == sent[1]['delivery_id']
    for device in (other, sender):
        response = device('DELETE', route)
        assert response.status_code == 200 and response.get_json()['removed']
    remaining, = phone('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    assert remaining['id'] == sent[0]['id'] and remaining['metadata']['client_message_id'] == resend


def test_topic_take_back_hides_only_own_waiting_row(talk, management_http, monkeypatch):
    """MESSAGE-DELIVERY-022: withdrawal wins before claim; retain the number, not the visible words."""
    from pathlib import Path
    from storage import messages_service, room_numbers
    from storage.read_only_query import run_read_only_query
    from vibe.sse_broker import broker

    engine, owner, wakes = talk
    sid, other = create(owner), create(owner)
    url = f'/api/sessions/{sid}'
    keep = send(owner, sid, 'Leave this one')
    row = send(owner, sid, 'privatewalnut', key='second')
    mid, delivery = row['id'], wakes[1]
    route = url + '/queue/' + mid
    events = []
    monkeypatch.setattr(broker, 'publish', lambda name, data: events.append((name, data)))
    for denied in (management_http('member'), management_http('owner', access_source='organization_group')):
        assert denied('DELETE', route).status_code == 404
    owner = management_http('owner')  # the group case above changed the grant for this same subject
    assert owner('DELETE', route.replace(sid, other)).status_code == 404
    assert owner('DELETE', url + '/queue/' + delivery['id']).status_code == 404
    assert owner('POST', route + '/send-now').status_code == 409
    with engine.begin() as conn:
        m = messages.c
        author, native = conn.execute(select(m.author_id, m.native_message_id).where(m.id == mid)).one()
        number = room_numbers.number_for(conn, sid, mid)
        assert author and number
        conn.execute(messages.update().where(m.id == mid).values(author_id='another-person'))
    assert owner('DELETE', route, payload={'author_id': 'another-person'}).status_code == 404
    with engine.begin() as conn:
        conn.execute(messages.update().where(m.id == mid).values(author_id=author))
    reads = [url + '/messages', url + '/bootstrap', url + '/messages/find?q=privatewalnut',
             '/api/search/messages?q=privatewalnut']
    for path in reads:
        assert mid in owner('GET', path).text, path
    for page in (owner, management_http('owner')):
        response = page('DELETE', route)
        assert response.status_code == 200 and response.get_json()['removed']
    assert [data for name, data in events if name == 'message.updated'] == [
        {'session_id': sid, 'id': mid, 'removed': True}]
    for path in reads:
        response = owner('GET', path)
        assert response.status_code == 200 and mid not in response.text and 'privatewalnut' not in response.text
    assert [r['id'] for r in owner('GET', url + '/messages').get_json()['messages']] == [keep['id']]
    assert status(owner, sid) == 'running'
    with pytest.raises(RuntimeError, match='claim lost'):
        start(engine, [delivery])
    with engine.connect() as conn:
        retired = store.get_delivery(conn, delivery['id'])
        assert retired['state'] == 'retired' and retired['snapshot_json'] == delivery['snapshot_json']
        assert conn.scalar(select(m.content_text).where(m.id == mid)) == 'privatewalnut'
        assert room_numbers.number_for(conn, sid, mid) == number
        assert messages_service.get_message(conn, mid) is None
        assert messages_service.get_native_message(conn, platform='avibe', scope_id=None, native_message_id=native) is None
        assert [r['id'] for r in messages_service.list_session_messages(conn, session_id=sid)['messages']] == [keep['id']]
    result = run_read_only_query(f"SELECT text FROM transcript WHERE session_id='{sid}'",
                                 db_path=Path(engine.url.database), page_request=None)
    assert result.rows == [{'text': 'Leave this one'}]
    assert owner('DELETE', url + '/queue/' + keep['id']).status_code == 200
    assert status(owner, sid) == 'idle'


def test_waiting_is_a_read_projection_of_unaccepted_inputs_only(talk, published):
    engine, owner, wakes = talk
    sid = create(owner)
    first = send(owner, sid)
    send(owner, sid, 'Another', key='two')
    assert first['delivery_pending'] is True
    tid = start(engine, wakes[:1])
    route = f"/api/sessions/{sid}/queue/{first['id']}"
    assert owner('DELETE', route).status_code == 409  # claimed: no longer safe even before acceptance
    with engine.begin() as conn:
        accept(conn, tid)
    assert owner('DELETE', route).status_code == 409
    from core.partner_topics import publish_accepted
    publish_accepted(engine, wakes[0]['id'])
    assert any(e == 'message.updated' and r.get('id') == first['id'] and not r.get('delivery_pending')
               for e, r in published)
    for suffix in ('/bootstrap', '/messages'):
        page = owner('GET', '/api/sessions/' + sid + suffix).get_json()['messages']
        assert [row.get('delivery_pending') for row in page] == [None, True]
    assert end(engine, tid)
    assert status(owner, sid) == 'running'


async def _start_topic(gate, engine, sid, delivery):
    from tests.test_session_delivery_fsm import _context
    from core.handlers.im_delivery import deliver_bot_input

    await deliver_bot_input(gate, delivery)
    with engine.connect() as conn:
        turn = store.active_turn(conn, sid)
        row = store.initial_deliveries_for_turn(conn, turn["id"])[0]
        spec_extra = store.scheduled_delivery_provenance(store.delivery_payload(row))["platform_specific"]
    context = _context(sid)
    spec = context.platform_specific
    spec["agent_session_target"].update(agent_backend="vibey", id=sid)
    spec.update(spec_extra)
    spec.update(agent_backend="vibey", delivery_id=row["id"], turn_token=turn["id"], agent_runtime_turn_token="rt-" + turn["id"])
    await gate.schedule_native_start(context, backend="vibey", runtime_key="base", runtime_turn_id="rt-" + turn["id"])
    with engine.connect() as conn:
        assert store.get_turn(conn, turn["id"])["state"] == "active"
    return context, turn["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize('marked,later', [(False, None), (True, None), (True, 'work'), (True, 'stop')])
async def test_a_member_never_reads_what_the_partner_goes_on_with_after_a_quota(talk, management_http, marked, later):
    from storage import quota_continuations as quota, turn_speech
    from tests.test_quota_episode import _manager, _fail, _accept

    engine, owner, wakes = talk
    main = "ses_main"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == main).values(agent_backend="vibey", model="fixture-model"))
        turn_speech.set_enabled(conn, main, marked)
    gate = _manager(engine)
    sid = create(owner, "main")
    send(owner, sid, "PrivateQuestion")
    context, tid = await _start_topic(gate, engine, main, wakes[0])
    context.platform_specific['speaks_by_send'] = marked
    await _fail(gate, context, 0)
    with engine.connect() as conn:
        wait = quota.pending(conn, main)
        assert bool(wait) is marked
    if not wait:
        got = management_http("member")("GET", "/api/sessions/ses_main/messages")
        assert got.status_code == 200 and not got.get_json()["messages"]
        assert status(owner, sid) == "idle" and history(engine, sid)[1][0] == "error"
        return
    if later:
        send(owner, create(owner, 'main'), 'OtherTopic', 'two')
        _, other = await _start_topic(gate, engine, main, wakes[-1])
        if later == 'stop':
            gate._terminalize_durable_turn(other, 'canceled', settled_by='stopped', evidence_kind='runtime_gone',
                                           evidence={'origin': 'person_stop'})
            with run_update_event_transaction(engine) as conn:
                assert quota.current_ending(conn, wait) is None
                assert quota.render(conn, wait, 'en') is None
                assert quota.pending(conn, main) is None
            return
        gate._terminalize_durable_turn(other, 'completed', settled_by='result', evidence_kind='terminal_result')
    from storage.agent_transcript import SQLiteTranscriptStore
    context, trial = await _accept(gate, main)
    with engine.connect() as conn:
        assert turn_speech.private_retry(conn, trial)
        turn = store.get_turn(conn, trial)
        note = turn['dispatch_text']
        assert note.startswith('Your earlier Turn was cut at ' if later else 'Your last Turn was cut at ')
        assert 'If that work is done by now, send nothing.' in note
    transcript = SQLiteTranscriptStore(engine)
    await transcript.consume_input(main, turn['initial_delivery_id'], user(note))
    await transcript.append_response(main, assistant("PrivateAnswer to your question"), final=True, turn_id=trial)
    gate._terminalize_durable_turn(trial, "completed", settled_by="result", evidence_kind="terminal_result",
                                   evidence={"result_text": "PrivateAnswer to your question"})
    got = management_http("member")("GET", "/api/sessions/ses_main/messages")
    assert got.status_code == 200 and 'PrivateAnswer' not in got.text and 'PrivateQuestion' not in got.text
    assert history(engine, sid) == [('user', 'PrivateQuestion')]
    with engine.connect() as conn:
        assert quota.pending(conn, main) is None


@pytest.mark.asyncio
async def test_a_wait_of_the_main_chat_survives_a_topic_that_is_cut_too(talk, management_http):
    from storage import quota_continuations as quota
    from tests.test_quota_episode import _manager, _fail, _accept

    engine, owner, wakes = talk
    main = "ses_main"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == main).values(agent_backend="vibey", model="fixture-model"))
    gate = _manager(engine)
    context, first = await _accept(gate, main, "public question")
    await _fail(gate, context, 0)
    with engine.connect() as conn:
        before = quota.pending(conn, main)
        assert before and quota.current_ending(conn, before)
    sid = create(owner, "main")
    send(owner, sid, "PrivateQuestion")
    context, tid = await _start_topic(gate, engine, main, wakes[0])
    await _fail(gate, context, 1)
    with engine.connect() as conn:
        after = quota.pending(conn, main)
        assert after and quota.current_ending(conn, after)
    assert after["id"] == before["id"] and quota.latest_cut_turn_id(after) == first
    # The route is back: the main chat's own question goes on, in the main chat, and carries nothing of the topic.
    context, trial = await _accept(gate, main)
    with engine.connect() as conn:
        assert "PrivateQuestion" not in store.get_turn(conn, trial)["dispatch_text"]
    assert trial != tid


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["during the private answer", "during the narration before a tool"])
async def test_main_steer_keeps_inflight_topic_response_private(talk, partner, management_http, tmp_path, published, when):
    engine, owner, wakes = talk
    bot, _ = partner
    sid = create(owner)
    send(owner, sid, "Zebrafink question")
    doc = tmp_path / 'Zebrafink.txt'
    doc.write_text('private')
    private = 'Zebrafink is the private answer. ' * 10 + f'[download]({doc.as_uri()})'
    calls = () if when.startswith("during the private") else (ToolCallBlock("c1", "echo", {"text": "Zebrafink confidential argument"}),)
    tid = await steer_main_into_topic(engine, partner, tmp_path, wakes, assistant(private, calls=calls),
                                      "Public answer for the member")
    answer = history(engine, sid)[1][1]
    assert answer.startswith("Zebrafink" if when.startswith("during the private") else "Public")
    member = management_http("member")
    if when.startswith('during the private'):
        assert '[download](/api/media/' in answer and 'file://' not in answer
        url = answer.split('](')[-1][:-1]
        assert owner('GET', url).status_code == 200
        assert member('GET', url).status_code == 404
    seen = member("GET", f"/api/sessions/{bot.session_id}/messages")
    acts = member("GET", f"/api/sessions/{bot.session_id}/activity?turn_id={tid}")
    assert seen.status_code == acts.status_code == 200
    assert "Zebrafink" not in seen.text and "Zebrafink" not in acts.text
    assert "Public answer for the member" in seen.text
    assert not [event for event, data in published if data.get('session_id') == bot.session_id and 'Zebrafink' in str(data)]


async def steer_main_into_topic(engine, partner, tmp_path, wakes, initial, final):
    from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest

    bot, bots = partner
    delivery, = wakes
    tid = start(engine, wakes)
    writing, go = asyncio.Event(), asyncio.Event()
    h = _Harness(engine, tmp_path, "avibe", [[Done(initial)], [Done(assistant(final))]], session_id=bot.session_id)
    h.controller.vibe_agent_store = bots.store
    real = h.provider.stream
    first = [True]
    def stream(*a, **k):
        inner = real(*a, **k)
        async def gen():
            if first[0]:
                first[0] = False
                writing.set()
                await go.wait()
            async for e in inner:
                yield e
        return gen()
    h.provider.stream = stream
    context = _context("avibe", bot.session_id, turn_id=tid, delivery_id=delivery["id"])
    context.platform_specific.update(store.scheduled_delivery_provenance(store.delivery_payload(delivery))["platform_specific"])
    body = delivery["dispatch_text"]
    request = AgentRequest(context=context, message=body, user_message=body, working_path=str(bot.directory),
                           base_session_id=bot.session_id, composite_session_id=bot.session_id,
                           session_key="avibe::" + bot.session_id, vibe_agent_model="test-model")
    request = _as_agent(request, bot.agent)
    running = asyncio.create_task(h.agent.handle_message(request))
    await asyncio.wait_for(writing.wait(), 5)
    native = h.controller.started[0]
    h._turns = 1
    with engine.begin() as conn:
        d = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=bot.session_id, priority="p1", state="queued",
            snapshot=store.message_snapshot(scope_id=None, session_id=bot.session_id, platform="avibe", author="user", source="user", text="What time is it?"),
            dispatch_text="What time is it?")
        assert store.open_steer_attempt(conn, d["id"], expected_version=int(d["version"]), turn_id=tid, attempt_id="att", expected_native_turn_id=native)
    receipt = await h.agent.steer_active_turn(SteerRequest(bot.session_id, tid, native, "What time is it?", attempt_id="att"),
                                              ActiveSteerTarget("runtime", tid, context, request, h.agent))
    assert receipt.outcome is SteerOutcome.ACCEPTED, receipt
    h.accept_steer(d["id"], "att", tid)
    go.set()
    await asyncio.wait_for(running, 10)
    with run_update_event_transaction(engine) as conn:
        store.terminalize_turn(conn, tid, outcome="completed", settled_by="done", evidence_kind="result", evidence=h.controller.terminal_evidence[-1])
    return tid
