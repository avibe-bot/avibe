"""A topic is a private transcript; its Bot's one Session owns every Turn."""
import asyncio
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select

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


def test_task_origin_requires_only_one_accepted_topic(talk):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    send(owner, sid, key='again')
    tid = start(engine, wakes)
    assert 'wake_topic_id' not in definition_facts()
    with engine.begin() as conn:
        assert accept(conn, tid)
    assert definition_facts()['wake_topic_id'] == sid
    assert end(engine, tid)
    assert 'wake_topic_id' not in definition_facts()
    wakes.clear()
    send(owner, sid, key='third')
    send(owner, create(owner, 'main'))
    tid = start(engine, wakes, 'mixed')
    with engine.begin() as conn:
        assert accept(conn, tid)
    assert 'wake_topic_id' not in definition_facts()


async def queue_wake(talk, trigger='scheduled', *, disabled=False, target='ses_main'):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, [wakes[-1]], 'setup_' + sid)
    with engine.begin() as conn:
        assert accept(conn, tid)
    metadata = definition_facts()
    row, manager, context = await submit_wake(engine, trigger, target, metadata, disabled)
    assert end(engine, tid, text='set up')
    return sid, row, manager, context


async def submit_wake(engine, trigger, target, metadata, disabled=False):
    from unittest.mock import MagicMock
    from core import internal_server
    from core.scheduled_tasks import ScheduledTaskStore, TaskExecutionStore
    from modules.im import MessageContext

    tasks = ScheduledTaskStore()
    requests = TaskExecutionStore()
    if trigger == 'scheduled':
        task = tasks.add_task(session_key='', prompt='wake', schedule_type='cron', cron='* * * * *',
                              timezone_name='UTC', session_id=target, session_policy='existing', metadata=metadata)
        run = requests.enqueue_task_run(task.id, task=task)
    elif trigger == 'agent_run':
        run = requests.enqueue_agent_run(session_id=target, session_policy='existing', message='wake',
            source_kind='harness_failure_report', source_actor='delivery_action', metadata=metadata)
    else:
        run = requests.enqueue_hook_send(session_key='', session_id=target, post_to=None, deliver_key=None,
            prompt='wake', agent_name=None, session_policy='existing', run_type='watch' if trigger == 'watch' else 'task_escalation',
            definition_id='watch', source_kind='watch', metadata=metadata)
    assert requests.claim(run.id)
    if disabled:
        with engine.begin() as conn:
            topic_list_setting.update_settings(conn, {'enabled': False})
    controller = MagicMock(computer_script_sessions=None, computer_script_interactions=None)
    internal_server.create_app(controller)
    context = MessageContext(user_id='workbench', channel_id=target, platform='avibe',
        message_id=f'{trigger}:wake:{run.id}', platform_specific={'agent_session_id': target,
            'task_trigger_kind': trigger, 'task_execution_id': run.id, 'task_definition_id': run.task_id,
            'source_kind': run.source_kind, 'agent_session_target': {'agent_backend': 'vibey'}})
    await controller.session_turn_gate.submit_scheduled(target, context, 'wake')
    with engine.connect() as conn:
        row = store.get_delivery(conn, context.platform_specific['delivery_id'])
    assert row['state'] == 'queued'
    assert store.initial_delivery_event(row)['priority'] == ('p1' if disabled else 'p3')
    return row, controller.session_turns, context


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['final', 'reply', 'archive', 'silent', 'failed', 'disabled', 'off_after', 'hook'])
async def test_wake_routes_from_admission_through_restart(talk, case, monkeypatch):
    from core import partner_topics

    engine, owner, _ = talk
    trigger = 'watch' if case in ('reply', 'archive', 'disabled') else 'hook' if case == 'hook' else 'scheduled'
    sid, row, manager, context = await queue_wake(talk, trigger, disabled=case == 'disabled')
    manager._hydrate_delivery_batch_context(context, [row])
    spec = context.platform_specific
    header, = spec['harness_sources']
    assert not spec['bot_im_origins'] and not any(spec['harness_hints'])
    if case == 'disabled':
        assert 'room=' not in header and not row['id'].startswith('topic:')
        return
    assert f'room=avibe::channel::{sid} topic="A question" audience=owner-only' in header
    owner('POST', f'/api/sessions/{sid}/mark-read', payload={})
    if case == 'archive':
        assert owner('DELETE', f'/api/sessions/{sid}').status_code == 200
    if case == 'off_after':
        with engine.begin() as conn:
            topic_list_setting.update_settings(conn, {'enabled': False})
    tid = start(engine, [row], 'wake')
    with engine.begin() as conn:
        assert accept(conn, tid)
    with engine.connect() as conn:
        accepted, = store.deliveries_for_turn(conn, tid)
        assert partner_topics.wake_topic([accepted]) == sid and store.topic_only(conn, tid)
        assert not store.admitted_by_policy_reason(accepted, store.OWNER_TOPIC_REASON)
        assert not partner_topics.wake_topic([accepted, talk[2][0]])
        assert not json.loads(conn.scalar(select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == sid))).get('pending_inputs')
    await consume_topic(engine, row['id'])
    if case == 'final':
        from storage.agent_transcript import SQLiteTranscriptStore

        assert status(owner, sid) == 'idle' and definition_facts()['wake_topic_id'] == sid
        await SQLiteTranscriptStore(engine).append_response('ses_main', assistant('news'), final=True, turn_id=tid)
        assert owner('GET', '/api/sessions/ses_main/messages').get_json()['messages'] == []
    push = Mock()
    monkeypatch.setattr(web_push_notifications, 'maybe_notify_inbox_message', push)
    if case == 'reply':
        assert (await reply(engine, 'avibe::channel::' + sid, 'answered', turn=tid))['ok']
    assert end(engine, tid, 'failed' if case == 'failed' else 'completed', '' if case == 'silent' else 'news')
    assert not end(engine, tid)
    expected = [] if case in ('silent', 'failed') else [('result', 'answered' if case == 'reply' else 'news')]
    assert history(engine, sid)[2:] == expected
    assert push.call_count == int(case in ('reply', 'final', 'hook'))
    if case in ('archive', 'final'):
        with engine.connect() as conn:
            read = conn.scalar(select(messages.c.read_at).where(messages.c.session_id == sid, messages.c.content_text == 'news'))
        assert bool(read) == (case == 'archive')


@pytest.mark.asyncio
async def test_consumed_task_wake_replays_in_its_topic_after_transient_failure(talk):
    from core import partner_topics
    from modules.im import MessageContext
    from storage.agent_transcript import SQLiteTranscriptStore

    engine, _, _ = talk
    sid, row, manager, _ = await queue_wake(talk)
    tid = start(engine, [row], 'wake')
    with engine.begin() as conn:
        assert accept(conn, tid)
        mid = store.get_delivery(conn, row['id'])['message_id']
    await SQLiteTranscriptStore(engine).consume_input('ses_main', mid, user('wake'))
    with run_update_event_transaction(engine) as conn:
        store.terminalize_turn(conn, tid, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result',
                               evidence={'output_provenance': {'error_kind': 'stalled'}, 'settles_run': True})
    with engine.begin() as conn:
        with manager._runtime_start_owner_in_transaction(conn, 'ses_main', 'vibey') as owner:
            replay = manager._claim_fifo_batch_in_transaction(conn, owner=owner, session_id='ses_main', backend='vibey')
        assert replay and replay != tid
        turn = store.get_turn(conn, replay)
        rows = store.initial_deliveries_for_turn(conn, replay)
    assert partner_topics.wake_topic(rows) == sid and not store.continues_context(rows[0])
    context = MessageContext(user_id='workbench', channel_id='ses_main', platform='avibe',
                             platform_specific={'agent_session_id': 'ses_main'})
    _, text = manager._prepare_turn_dispatch(context, turn, rows)
    assert text == 'wake'
    header, = context.platform_specific['harness_sources']
    assert f'room=avibe::channel::{sid} topic="A question" audience=owner-only' in header


@pytest.mark.asyncio
async def test_task_made_from_topic_and_its_own_wake(talk):
    engine, owner, wakes = talk
    sid, row, _, _ = await queue_wake(talk)
    wakes.clear()
    send(owner, sid, 'and add one more', key='two')
    tid = start(engine, [row], 'both')
    with engine.begin() as conn:
        assert accept(conn, tid)
    steer, = wakes
    with engine.begin() as conn:
        assert store.open_steer_attempt(conn, steer['id'], expected_version=steer['version'], turn_id=tid,
                                        attempt_id='steer', expected_native_turn_id='native')
        assert store.materialize_acceptance(conn, delivery_id=steer['id'], expected_attempt_id='steer', turn_id=tid,
                                            evidence={'kind': 'accepted'})
    assert definition_facts().get('wake_topic_id') == sid


@pytest.mark.asyncio
@pytest.mark.parametrize('recovery', ['startup', 'sweep', 'startup_file'])
async def test_late_settlement_keeps_the_private_answer_out(talk, management_http, tmp_path, recovery):
    from types import SimpleNamespace
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
    from core.workbench_media import prepare_reply_media
    from storage.models import agent_runs

    engine, owner, _ = talk
    sid, row, gate, context = await queue_wake(talk)
    rid = context.platform_specific['task_execution_id']
    tid = start(engine, [row], 'wake')
    with engine.begin() as conn:
        assert accept(conn, tid)
    await consume_topic(engine, row['id'])
    answer = 'Zebrafink answer'
    evidence = {'result_text': answer, 'settles_run': True}
    if recovery == 'startup_file':
        doc = tmp_path / 'private-wake.txt'
        doc.write_text('private file')
        text = f'{answer} [download]({doc.as_uri()})'
        evidence.update(topic_media_text=text, topic_media=prepare_reply_media(text))
    with run_update_event_transaction(engine) as conn:
        assert store.terminalize_turn(conn, tid, outcome='completed', settled_by='done', evidence_kind='result',
                                      evidence=evidence)['changed']
    # The service dies here: the Turn is terminal but the Run is still running.
    gate.controller.scheduled_task_service = ScheduledTaskService(
        controller=SimpleNamespace(platform_settings_managers={}, agent_service=None),
        store=ScheduledTaskStore(), request_store=TaskExecutionStore())
    if recovery == 'sweep':
        gate._reconcile_terminal_agent_runs()
    else:
        await gate.recover_durable_delivery_state(service_restart=True)
    with engine.connect() as conn:
        state, result, metadata = conn.execute(select(agent_runs.c.status, agent_runs.c.result_text,
            agent_runs.c.metadata_json).where(agent_runs.c.id == rid)).one()
    assert state == 'succeeded' and not result
    member = management_http('member')
    response = member('GET', f'/api/harness/runs/{rid}')
    assert response.status_code == 200
    shared = (metadata or '') + response.text
    assert answer not in shared
    if recovery == 'startup_file':
        (kind, body), = history(engine, sid)[2:]
        assert kind == 'result' and body.startswith(f'{answer} [download](/api/media/') and body.endswith(')')
        url = body.split('](')[1][:-1]
        assert owner('GET', url).status_code == 200 and member('GET', url).status_code == 404
        assert doc.name not in shared and url not in shared
    else:
        assert history(engine, sid)[2:] == [('result', answer)]


@pytest.mark.asyncio
async def test_failure_reports_for_distinct_topics_cannot_merge(talk):
    from core.session_turns import _collect_delivery_segment

    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    first = definition_facts()
    assert end(engine, tid)
    other = create(owner, 'main')
    send(owner, other)
    tid = start(engine, [wakes[-1]], 'other')
    with engine.begin() as conn:
        assert accept(conn, tid)
    second = definition_facts()
    for facts in (first, first, second):
        await submit_wake(engine, 'agent_run', 'ses_main', facts)
    assert end(engine, tid)
    with engine.connect() as conn:
        queued = store.claimable_fifo_prefix(conn, 'ses_main')
    assert len(queued) == 3 and _collect_delivery_segment(queued) == queued[:2]
    assert _collect_delivery_segment(queued[1:]) == queued[1:2]


@pytest.mark.asyncio
async def test_finished_private_wake_answer_survives_main_steer(talk):
    from storage.agent_transcript import SQLiteTranscriptStore

    engine, owner, _ = talk
    sid, row, _, _ = await queue_wake(talk)
    tid = start(engine, [row], 'superseded')
    with engine.begin() as conn:
        assert accept(conn, tid)
    await consume_topic(engine, row['id'])
    direct = main_delivery(engine)
    with engine.begin() as conn:
        assert store.open_steer_attempt(conn, direct['id'], expected_version=direct['version'], turn_id=tid,
                                        attempt_id='steer', expected_native_turn_id='native')
        assert store.materialize_acceptance(conn, delivery_id=direct['id'], expected_attempt_id='steer', turn_id=tid,
                                            evidence={'kind': 'accepted'})
    transcript = SQLiteTranscriptStore(engine)
    await transcript.append_response('ses_main', assistant('private news'), final=True, superseded=True, turn_id=tid)
    await transcript.consume_input('ses_main', direct['id'], user('direct'))
    await transcript.append_response('ses_main', assistant('public answer'), final=True, turn_id=tid)
    assert end(engine, tid, text='public answer')
    assert history(engine, sid)[2:] == [('result', 'private news')]
    public = owner('GET', '/api/sessions/ses_main/messages').get_json()['messages']
    assert [message['text'] for message in public] == ['direct', 'public answer']


@pytest.mark.asyncio
async def test_task_failure_receipt_survives_retry_and_switch_off(talk):
    from types import SimpleNamespace
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
    from core.delivery_evidence import DeliveryEvidence

    engine, owner, _ = talk
    sid, row, _, context = await queue_wake(talk)
    tid = start(engine, [row], 'failure')
    with engine.begin() as conn:
        assert accept(conn, tid)
        topic_list_setting.update_settings(conn, {'enabled': False})
    assert end(engine, tid, 'failed', 'private failure')
    requests = TaskExecutionStore()
    service = ScheduledTaskService(controller=SimpleNamespace(platform_settings_managers={}),
                                   store=ScheduledTaskStore(), request_store=requests)
    service.store.load()
    run = requests.get_run(context.platform_specific['task_execution_id'])
    notice = {'independent_failure_source': 'ses_main', 'failure_id': 'failure'}
    receipts = []
    for _ in range(2):
        evidence = DeliveryEvidence()
        assert await service._emit_failure_notice(run, notice, evidence)
        assert evidence.delivered
        receipts.append(evidence.persisted_row['id'])
    assert receipts[0] == receipts[1]
    failure, = history(engine, sid)[2:]
    assert failure[0] == 'error' and failure[1]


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


def test_waiting_is_a_read_projection_of_unaccepted_inputs_only(talk, published):
    engine, owner, wakes = talk
    sid = create(owner)
    first = send(owner, sid)
    send(owner, sid, 'Another', key='two')
    assert first['delivery_pending'] is True
    tid = start(engine, wakes[:1])
    with engine.begin() as conn:
        accept(conn, tid)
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
async def test_a_member_never_reads_what_the_partner_goes_on_with_after_a_quota(talk, management_http):
    from storage import quota_continuations as quota
    from tests.test_quota_episode import _manager, _fail, _accept

    engine, owner, wakes = talk
    main = "ses_main"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == main).values(agent_backend="vibey", model="fixture-model"))
    gate = _manager(engine)
    sid = create(owner, "main")
    send(owner, sid, "PrivateQuestion")
    context, tid = await _start_topic(gate, engine, main, wakes[0])
    await _fail(gate, context, 0)
    with engine.connect() as conn:
        wait = quota.pending(conn, main)
    if not wait:
        got = management_http("member")("GET", "/api/sessions/ses_main/messages")
        assert got.status_code == 200 and not got.get_json()["messages"]
        assert status(owner, sid) == "idle" and history(engine, sid)[1][0] == "error"
        return
    from storage.agent_transcript import SQLiteTranscriptStore
    context, trial = await _accept(gate, main)
    await SQLiteTranscriptStore(engine).append_response(main, assistant("PrivateAnswer to your question"), final=True, turn_id=trial)
    gate._terminalize_durable_turn(trial, "completed", settled_by="result", evidence_kind="terminal_result",
                                   evidence={"result_text": "PrivateAnswer to your question"})
    got = management_http("member")("GET", "/api/sessions/ses_main/messages")
    assert got.status_code == 200 and "PrivateAnswer" not in got.text
    assert wait is None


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
    from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest

    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner)
    send(owner, sid, "Zebrafink question")
    delivery, = wakes
    tid = start(engine, wakes)
    writing, go = asyncio.Event(), asyncio.Event()
    doc = tmp_path / 'Zebrafink.txt'
    doc.write_text('private')
    private = 'Zebrafink is the private answer. ' * 10 + f'[download]({doc.as_uri()})'
    calls = () if when.startswith("during the private") else (ToolCallBlock("c1", "echo", {"text": "Zebrafink confidential argument"}),)
    h = _Harness(engine, tmp_path, "avibe", [[Done(assistant(private, calls=calls))], [Done(assistant("Public answer for the member"))]], session_id=bot.session_id)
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
