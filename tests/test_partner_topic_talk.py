"""A topic is a private transcript; its Bot's one Session owns every Turn."""
import asyncio
import gc
import json

import pytest
from sqlalchemy import create_engine, select, text

from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.messages import ToolCallBlock
from modules.agents.base import AgentRequest
from storage import message_deliveries as store
from storage.background import run_update_event_transaction
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, messages, message_deliveries
from tests.agent_core.fakes import assistant, user
from tests.test_partner_topics import partner, management_http, _assert_inert  # noqa: F401
from tests.test_vibey_agent import _Harness, _as_agent, _context, published  # noqa: F401
from vibe import internal_client


@pytest.fixture
def talk(partner, management_http, monkeypatch):
    engine = get_cached_sqlite_engine()
    owner = management_http('owner')
    wakes = []

    async def wake(payload, **kwargs):
        with engine.connect() as conn:
            row = store.get_delivery(conn, payload['user_message_id'])
            assert row['session_id'] == payload['session_id']
            wakes.append(row)
        return {'status_code': 202, 'body': {'ok': True}}

    monkeypatch.setattr(internal_client, 'dispatch_async', wake)
    return engine, owner, wakes


def local_owner():
    """The owner at this machine. A remote page's authority is rechecked at the real start of a Turn."""
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import ui_server

    client = ui_server.app.test_client()
    base = 'http://127.0.0.1:5123'
    headers = csrf_headers(client, base_url=base)

    def request(method, route, *, payload=None):
        return client.request(method, route, json=payload, headers=headers, base_url=base,
                              environ_base={'REMOTE_ADDR': '127.0.0.1'})
    return request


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


def end(engine, tid, outcome='completed', text='final', settled_by='done'):
    with run_update_event_transaction(engine) as conn:
        return store.terminalize_turn(conn, tid, outcome=outcome, settled_by=settled_by, evidence_kind='result',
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
async def test_marked_private_failure_and_retry_belong_to_the_main_chat(talk, partner, management_http, tmp_path, published, monkeypatch):
    from core.backend_failure_retry import RetryUnavailable, _private_retry, admission_denial
    from storage import turn_speech

    engine, owner, wakes = talk
    bot, bots = partner
    sid = create(owner)
    other = create(owner)
    send(owner, sid, 'PrivateQuestion')
    [delivery] = wakes
    tid = start(engine, wakes)
    h = _Harness(engine, tmp_path, 'avibe', [[ProviderError('invalid_request', 'private diagnostic', False)]],
                 session_id=bot.session_id)
    h.controller.vibe_agent_store = bots.store
    context = _context('avibe', bot.session_id, turn_id=tid, delivery_id=delivery['id'])
    from core.backend_failure import backend_failure_notification_output

    context.platform_specific['speaks_by_send'] = True
    await h.controller.emit_agent_message(context, 'notify', 'unaccepted start diagnostic',
        output=backend_failure_notification_output(context, 'vibey', failure_id='preaccept'))
    assert not [r for r in h.rows('notify') if json.loads(r['metadata_json'] or '{}').get('event') != 'topic_opened']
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
    reader = management_http('viewer')
    rows = reader('GET', url).get_json()['messages']
    [notice] = [row for row in rows if row['type'] == 'notify' and (row.get('metadata') or {}).get('event') != 'topic_opened']
    assert notice['metadata']['retry_owner_only'] is True
    assert 'PrivateQuestion' not in repr(rows) and 'private diagnostic' not in repr(rows)
    press = {'retry_for': notice['id']}
    assert reader('POST', url, payload=press).status_code == 403
    assert len(wakes) == 1
    assert management_http('member')('POST', url, payload=press).status_code in (200, 202)
    assert reader('POST', url, payload=press).status_code == 403
    retry = wakes[-1]
    with engine.begin() as conn:
        assert store.failure_retry_binding(retry)['retry_owner_only'] is True
        assert admission_denial(conn, retry) is None
    # It is an ordinary chat again, and those speak with ``vibe send`` too: neither pressed nor waiting it goes on there.
    with engine.connect() as conn, monkeypatch.context() as patch:
        patch.setattr(turn_speech, 'is_bot_session', lambda *_: False)
        turn_speech.set_every_session(conn, True)
        assert turn_speech.speaks(conn, bot.session_id)
        assert admission_denial(conn, retry) == 'retry_not_available'
        with pytest.raises(RetryUnavailable):
            _private_retry(conn, {'session_id': bot.session_id, 'metadata': notice['metadata']})
        conn.rollback()
    again = start(engine, [retry], tid='private_retry')
    with engine.begin() as conn:
        claimed = store.get_delivery(conn, retry['id'])
        assert not store.failure_retry_binding(claimed, unclaimed_only=True)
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
        carried = store.get_delivery(conn, 'letter~carry')
        binding = store.failure_retry_binding(carried)
        assert binding['carry_wake'] and binding['retry_owner_only']
        assert admission_denial(conn, carried) is None
    again = start(engine, [carried], tid='letter_after_switch')
    with engine.begin() as conn:
        assert accept(conn, again)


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
    assert not other('GET', url).get_json()['text'] and other('PUT', url, payload={'text': 'no'}).status_code == 200
    assert management_http('owner')('GET', url).get_json()['text'] == 'next'




def main_delivery(engine):
    with engine.begin() as conn:
        return store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id='ses_main',
            priority='p1', state='queued', snapshot=store.message_snapshot(
                scope_id=None, session_id='ses_main', platform='avibe', author='user', source='user', text='direct'),
            dispatch_text='direct')


async def consume_topic(engine, did):
    from storage.agent_transcript import SQLiteTranscriptStore
    with engine.connect() as conn:
        mid = store.get_delivery(conn, did)['message_id']
    await SQLiteTranscriptStore(engine).consume_input('ses_main', mid, user('topic question'))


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


async def _start_topic(gate, engine, sid, delivery):
    from tests.test_session_delivery_fsm import _context
    from core.handlers.im_delivery import deliver_bot_input

    await deliver_bot_input(gate, delivery)
    with engine.connect() as conn:
        turn = store.active_turn(conn, sid)
        row = store.initial_deliveries_for_turn(conn, turn["id"])[0]
    context = _context(sid)
    spec = context.platform_specific
    spec["agent_session_target"].update(agent_backend="vibey", id=sid)
    spec.update(agent_backend="vibey", delivery_id=row["id"], turn_token=turn["id"], agent_runtime_turn_token="rt-" + turn["id"])
    await gate.schedule_native_start(context, backend="vibey", runtime_key="base", runtime_turn_id="rt-" + turn["id"])
    with engine.connect() as conn:
        assert store.get_turn(conn, turn["id"])["state"] == "active"
    return context, turn["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize('later', [None, 'work', 'stop'])
async def test_a_member_never_reads_what_the_partner_goes_on_with_after_a_quota(talk, management_http, later):
    from storage import quota_continuations as quota, turn_speech
    from tests.test_quota_episode import _manager, _fail, _accept

    engine, owner, wakes = talk
    main = "ses_main"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == main).values(agent_backend="vibey", model="fixture-model"))
    owner = local_owner()
    gate = _manager(engine)
    sid = create(owner, "main")
    send(owner, sid, "PrivateQuestion")
    context, tid = await _start_topic(gate, engine, main, wakes[0])
    context.platform_specific['speaks_by_send'] = True
    await _fail(gate, context, 0)
    with engine.connect() as conn:
        wait = quota.pending(conn, main)
        assert wait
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
    viewer_got = management_http("viewer")("GET", "/api/sessions/ses_main/messages")
    assert got.status_code == 200 and 'PrivateAnswer' not in got.text
    assert viewer_got.status_code == 200 and 'PrivateAnswer' not in viewer_got.text and 'PrivateQuestion' not in viewer_got.text
    assert history(engine, sid) == [('user', 'PrivateQuestion')]
    with engine.connect() as conn:
        assert quota.pending(conn, main) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["during the private answer", "during the narration before a tool"])
async def test_main_steer_keeps_inflight_topic_response_private(
    talk, partner, management_http, tmp_path, published, when, monkeypatch,
):
    from vibe.authorization import AuthorizationContext
    from vibe.ui_server import _workbench_payload_for_delivery

    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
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
    member = management_http("member")
    viewer = management_http("viewer")
    seen = member("GET", f"/api/sessions/{bot.session_id}/messages")
    viewer_seen = viewer("GET", f"/api/sessions/{bot.session_id}/messages")
    acts = member("GET", f"/api/sessions/{bot.session_id}/activity?turn_id={tid}")
    assert seen.status_code == viewer_seen.status_code == acts.status_code == 200
    assert "private answer" not in seen.text and "confidential argument" not in seen.text and "Zebrafink" not in acts.text
    assert "Zebrafink" not in viewer_seen.text
    # He was told nothing, and nothing came of the line about it, so he is shown the last words, and they alone. They can answer both
    # rooms, so they stand in the topic (``core.closing_slip``). In the main chat, the owner sees every step of the Turn.
    assert "Public answer" not in seen.text + viewer_seen.text
    assert history(engine, sid) == [("user", "Zebrafink question"), ("result", "Public answer for the member")]
    groups = owner("GET", f"/api/sessions/{bot.session_id}/activity").get_json()["groups"]
    assert bool(groups) == bool(calls)
    # Live, too: in the main chat, for its owner alone.
    live = [json.dumps({'type': event, 'data': data}) for event, data in published
            if event == 'message.new' and data.get('type') in ('assistant', 'tool_call') and 'Zebrafink' in str(data)]
    told = {role: [json.loads(told)['data']['session_id'] for payload in live if (told := _workbench_payload_for_delivery(
        AuthorizationContext(instance_role=role), 'message.new', payload))] for role in ('owner', 'viewer')}
    assert set(told['owner']) == ({bot.session_id} if calls else set()) and told['viewer'] == []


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
