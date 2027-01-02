"""Task failure delivery is an existing-Session handoff, not an outbound notification."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.background import COMMAND_SNAPSHOT_METADATA_KEY
from storage.db import get_cached_sqlite_engine
from storage.messages_service import get_message
from tests.test_harness_failure_visibility import (
    _drain_service, _live_turn_dispatcher, _migrated_state_db, _persisted_messages,
    _real_translator, _store, _task, _watch, _workbench_session,
)


@pytest.mark.parametrize('case', ['explicit', 'creator', 'absent', 'archived', 'deleted', 'refused'])
def test_definition_failure_handoff_or_single_plain_notice(tmp_path, case):
    """A delivery address is not an owner; archived/refused targets do not get a second try."""
    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    controller, _, _ = _live_turn_dispatcher()
    creator = None if case == 'absent' else 'sesCreator'
    if creator:
        _workbench_session(creator, project='proj-origin', visibility='background')
    target = 'sesExplicit' if case != 'absent' else None
    if case not in ('deleted', 'absent'):
        _workbench_session(target, project='proj-run', status='archived' if case == 'archived' else 'active')
    metadata = {'created_by': {'caller': {'session_id': creator}}} if creator else {}
    if case == 'explicit':
        # Stored by rc20; a fresh failure report must not inherit a room.
        metadata['wake_topic_id'] = 'topabcdefghij'
    _task(sqlite, 'daily', name='Digest', session_id=target,
          session_policy='create_once' if case == 'creator' else 'existing', metadata=metadata,
          deliver_key='slack::channel::must-not-report-here')
    service = _real_translator(_drain_service(tmp_path, controller, sqlite, requests), 'zh')
    fire = requests.enqueue_task_run('daily', task=service.store.get_task('daily'))
    requests.complete(requests.claim(fire.id), ok=False, error='private stderr: exit code 42', task_id='daily')
    asyncio.run(service._drain_failure_notices())
    pending = requests.list_pending()
    if case in ('creator', 'explicit', 'refused'):
        assert len(pending) == 1
        report = pending[0]
        assert report.session_id == (creator if case == 'creator' else target)
        assert report.parent_run_id == fire.id and report.session_policy == 'existing'
        assert 'private stderr' in report.prompt
        assert 'wake_topic_id' not in (report.metadata or {})
        assert not _persisted_messages()
        if case != 'refused':
            asyncio.run(service._drain_failure_notices())
            assert [r.id for r in requests.list_pending()] == [report.id]
            return
        # Admission can still refuse an enqueued report. Its failed Run must
        # fall back exactly once, with the original name/creator, not recurse.
        requests.complete(requests.claim(report.id), ok=False, error='session refused')
        asyncio.run(service._drain_failure_notices())
    assert not requests.list_pending()
    [message] = _persisted_messages()
    assert message['session_id'] == WORKSPACE_NOTICE_SESSION_ID
    with get_cached_sqlite_engine().connect() as conn:
        public = get_message(conn, message['id'])
    assert public['text'] == ('定时任务「Digest」执行失败，没有会话接手处理。\n'
                              'Avibe 因内部错误而停止。可以重试；如果再次出现，服务日志里记录了原因。')
    assert public['content'].get('failure_source') == ({'session_id': creator, 'retry': False} if creator else None)


@pytest.mark.parametrize('kind', ['watch', 'scheduled', 'task_run', 'task_escalation',
                                  'agent_run', 'hook_send', 'callback', 'bot'])
@pytest.mark.parametrize('language, provider', [('en', False), ('en', True), ('zh', True)])
def test_failure_reason_in_the_owner_notice(tmp_path, kind, language, provider):
    """Neither the owner nor a retained local notice gets the diagnostic Agent reports need."""
    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    service = _real_translator(_drain_service(tmp_path, _live_turn_dispatcher()[0], sqlite, requests), language)
    definition = None
    if kind.startswith('watch'):
        definition = 'monitor'
        _watch(sqlite, definition, name='Digest')
    elif kind in {'scheduled', 'task_run', 'task_escalation'}:
        definition = 'daily'
        _task(sqlite, definition, name='Digest')
    service.store.load()
    target = 'ses_main' if kind == 'bot' else 'sesChat'
    if not definition:
        _workbench_session(target, project='proj-chat')
    if kind in {'agent_run', 'callback', 'bot'}:
        run = requests.enqueue_agent_run(session_id=target, message='work',
                                         source_kind='callback' if kind == 'callback' else 'cli')
    else:
        run = requests.enqueue_hook_send(session_id=None if definition else target, session_key='', session_policy='existing',
                                         run_type=kind, definition_id=definition, prompt='work')
    error = 'Individual quota reached. Please upgrade …' if provider else '(sqlite3.OperationalError) database is locked\n[SQL: BEGIN IMMEDIATE]'
    claimed = requests.claim(run.id)
    if provider:
        requests.settle_without_result(run.id, error=error, metadata={'turn_id': 'provider-turn'})
    else:
        requests.complete(claimed, ok=False, error=error, task_id=definition)
    asyncio.run(service._drain_failure_notices())
    rows = _persisted_messages()
    owner = 'sesChat' if kind in {'agent_run', 'hook_send'} else WORKSPACE_NOTICE_SESSION_ID
    [message] = [row for row in rows if row['session_id'] == owner]
    assert requests.get_run(run.id)['error'] == error
    if provider:
        from vibe.i18n import t

        if definition:
            key = 'watchFailedFallback' if kind == 'watch' else 'taskFailedFallback'
            headline = t(f'harness.notice.{key}', language, name='Digest')
        else:
            headline = t('harness.notice.botSessionFailedFallback', language, session=target)
        for row in rows:
            assert row['content_text'] == headline
            metadata = json.loads(row['metadata_json'])
            assert 'local_error_detail' not in metadata and 'error_kind' not in metadata
        return
    reason = 'Avibe was too busy just now, so this stopped.'
    if definition:
        headline = ('Watch "Digest" failed, and no session handled it.' if kind.startswith('watch')
                    else 'Scheduled task "Digest" failed, and no session handled it.')
        assert message['content_text'] == headline + '\n' + reason
    for row in rows:
        assert row['content_text'].splitlines()[-1] == reason and 'SQL' not in row['content_text']
        metadata = json.loads(row['metadata_json'])
        assert metadata['local_error_detail'] == reason and metadata['error_kind'] == 'database_busy'


@pytest.mark.parametrize('kind', ['watch', 'scheduled', 'agent_run'])
def test_deadline_action_reaches_only_its_owner_once_without_queueing(tmp_path, kind):
    """Normal definition reports queue; a deadline report would wait behind the same fence."""
    from storage.background_turn_runs import run_update_event_transaction, settle_agent_runs_for_turn_in_connection

    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    controller, _, _ = _live_turn_dispatcher()
    _workbench_session('sesOwner', project='proj-owner')
    _workbench_session('sesSender', project='proj-owner')
    service = _real_translator(_drain_service(tmp_path, controller, sqlite, requests), 'en')
    if kind == 'watch':
        _watch(sqlite, 'signal', session_id='sesOwner')
        fire = requests.enqueue_hook_send(session_id='sesOwner', session_key='', session_policy='existing',
                                          run_type='watch', definition_id='signal', prompt='event text')
    elif kind == 'agent_run':
        fire = requests.enqueue_agent_run(message='event text', session_id='sesOwner', source_kind='agent',
                                          callback_session_id='sesSender')
    else:
        _task(sqlite, 'daily', name='Digest', session_id='sesOwner', prompt='Summarize yesterday’s orders.')
        service.store.load()
        fire = requests.enqueue_task_run('daily', task=service.store.get_task('daily'))
        # A later edit may keep the name but change the work. Report only this fire.
        _task(sqlite, 'daily', name='Digest', session_id='sesOwner', prompt='Summarize returns instead.')
        service.store.load()
    assert requests.claim(fire.id)
    reason = 'scheduled_input_expired' if kind == 'scheduled' else 'steer_unconfirmed'
    with run_update_event_transaction(sqlite.engine) as conn:
        settle_agent_runs_for_turn_in_connection(conn, [fire.id], ok=False, error=reason,
            delivery_failure={'reason': reason, 'sent_time': '2026-01-01T11:30:00Z'})
    for _ in range(2):
        asyncio.run(service._drain_callbacks())
        asyncio.run(service._drain_failure_notices())
    [report] = requests.list_pending()
    assert report.session_id == ('sesSender' if kind == 'agent_run' else 'sesOwner')
    assert report.parent_run_id == fire.id
    assert report.metadata['delivery_intent'] == 'steer'
    if kind == 'scheduled':
        assert 'Task "Digest" was due at ' in report.prompt
        assert 'did not start within 5 minutes, although this Session was idle.' in report.prompt
        assert 'Its next run is at ' in report.prompt
        assert report.prompt.endswith('\n\nSummarize yesterday’s orders.')
        assert 'Summarize returns instead.' not in report.prompt
    else:
        assert ('Your message to sesOwner' if kind == 'agent_run' else 'An input for this Session') in report.prompt
        assert 'at 2026-01-01T11:30:00Z could not be confirmed as delivered' in report.prompt
        assert 'event text' in report.prompt
    # Action reports use P1 but still go through the existing outage gate.
    from storage.message_deliveries import is_failure_notice_run

    assert is_failure_notice_run(report.source_kind, report.source_actor)


@pytest.mark.parametrize('outcome', ['waiter_failure', 'failure_retry'])
def test_watch_owner_report_restarts_before_admission_and_retries_fallback(tmp_path, outcome, monkeypatch):
    """A crash before transfer keeps this exact hook; a failed fallback must survive the normal attempt cap."""
    from core.failure_notices import MAX_ATTEMPTS
    from core.task_execution_store import TaskExecutionStore

    _migrated_state_db()
    store, requests = _store(tmp_path)
    _workbench_session('sesOwner', project='proj-owner')
    _watch(store, 'monitor', session_id='sesOwner')
    hook = requests.enqueue_hook_send(session_id='sesOwner', session_key='', session_policy='existing',
        run_type='watch', definition_id='monitor', prompt='owner notice', metadata={'watch_hook_outcome': outcome})
    assert requests.claim(hook.id) and requests.mark_execution_started(hook.id)
    requests.recover_processing(interruption_error='interrupted', cancellation_error='canceled')
    assert [r.id for r in requests.list_pending()] == [hook.id]
    requests.complete(requests.claim(hook.id), ok=False, error='delivery_target_missing')
    service = _drain_service(tmp_path, _live_turn_dispatcher()[0], store, requests)
    monkeypatch.setattr(service, '_emit_failure_notice', AsyncMock(return_value=False))
    store.update_owed_failure_notice(hook.id, attempts=MAX_ATTEMPTS - 1)
    asyncio.run(service._drain_failure_notices())
    assert store.owed_failure_notice(hook.id)['state'] == 'pending'
    store.update_owed_failure_notice(hook.id, next_attempt_at=None)
    service = _drain_service(tmp_path, _live_turn_dispatcher()[0], store, requests)
    for _ in range(2):
        asyncio.run(service._drain_failure_notices())
    assert store.owed_failure_notice(hook.id)['ack_evidence'] == 'receipt'
    [message] = _persisted_messages()
    assert message['session_id'] == WORKSPACE_NOTICE_SESSION_ID
    assert not requests.list_pending()


def test_failure_after_the_agent_accepted_a_report_notifies_workspace(tmp_path):
    from core.scheduled_tasks import TaskExecutionStore
    from storage import message_deliveries as deliveries
    from storage.background import attach_agent_run_delivery_in_connection
    from tests.test_harness_failure_visibility import _execution_service
    from tests.test_watches import _bare_watch_session_row

    requests = TaskExecutionStore()
    store = requests.sqlite_backend
    owner = _bare_watch_session_row(workdir=tmp_path, anchor='owner')
    report = requests.enqueue_hook_send(session_id=owner, session_key='', session_policy='existing',
                                        run_type='watch', prompt='handle waiter failure',
                                        metadata={'watch_hook_outcome': 'waiter_failure'})
    claimed = requests.claim(report.id)
    with store.engine.begin() as conn:
        delivery = deliveries.enqueue_queued(conn, scope_id=None, session_id=owner, text=report.prompt)
        assert attach_agent_run_delivery_in_connection(conn, report.id, session_id=owner, delivery_id=delivery['id'])
        deliveries.claim_start_batch(conn, turn_id='report-turn', session_id=owner, backend='codex',
                                     deliveries=[delivery], dispatch_text=report.prompt)
        turn = deliveries.get_turn(conn, 'report-turn')
        assert deliveries.bind_native_start(conn, 'report-turn', expected_version=int(turn['version']),
                                            runtime_key='key', runtime_turn_id='runtime-turn', native_turn_id='native')
        assert deliveries.materialize_start_acceptance(conn, turn_id='report-turn', evidence={'kind': 'native_start'})
    requests.complete(claimed, ok=False, error='backend disconnected after accepting the report')
    service = _execution_service(tmp_path, _live_turn_dispatcher()[0], store, requests)
    asyncio.run(service._drain_failure_notices())
    assert store.owed_failure_notice(report.id)['ack_evidence'] == 'receipt'
    rows = _persisted_messages()
    assert any(m['session_id'] == WORKSPACE_NOTICE_SESSION_ID and m['type'] == 'notify' for m in rows)
    assert any(m['session_id'] == owner and m['type'] == 'notify' for m in rows)
    assert not requests.list_pending()


@pytest.mark.parametrize(('source', 'remote', 'after'), [
    ('scheduler', True, 'edit'),
    ('scheduler', False, 'edit'),
    ('manual-id', True, 'delete'),
    ('manual-id', False, 'delete'),
])
def test_handoff_uses_owner_and_authority_of_executed_definition(tmp_path, source, remote, after):
    """Neither the queued definition nor a later edit can grant authority for this failure."""
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot

    _migrated_state_db()
    _pair_instance()
    auth = _snapshot('editor') if remote else None
    sqlite, requests = _store(tmp_path)
    controller, _, _ = _live_turn_dispatcher()
    _workbench_session('sesOwner', project='proj-owner', visibility='background')
    _workbench_session('sesOther', project='proj-other')
    _task(sqlite, 'daily', session_id='sesOther', session_policy='existing',
          metadata={'resource_user_context': {'sub': 'prior-editor'}})
    service = _drain_service(tmp_path, controller, sqlite, requests)
    queued = (requests.enqueue_task_run('daily', source_kind='scheduler', task=service.store.get_task('daily'))
              if source == 'scheduler' else requests.enqueue_task_run('daily'))
    metadata = {'created_by': {'caller': {'session_id': 'sesOwner'}}}
    if auth is not None:
        metadata['resource_user_context'] = auth
    _task(sqlite, 'daily', session_id='sesOther', session_policy='create_once', metadata=metadata)
    service.store.load()
    service._execute_request = AsyncMock(return_value='backend failure')
    service._reconcile_jobs_off_loop = AsyncMock()
    asyncio.run(service._execute_claimed_request(requests.claim(queued.id)))
    service._execute_request.assert_awaited_once()
    user_context = service._execute_request.await_args.kwargs['user_context']
    assert (user_context.subject if user_context else None) == (auth['sub'] if auth else None)
    assert sqlite.get_run(queued.id)['error'] == 'backend failure'
    if after == 'delete':
        assert sqlite.remove_task('daily')
    else:
        later_metadata = {} if remote else {'resource_user_context': _snapshot('editor')}
        _task(sqlite, 'daily', session_id='sesOther', session_policy='existing', metadata=later_metadata)
    service.store.load()
    asyncio.run(service._drain_failure_notices())
    [report] = requests.list_pending()
    assert report.parent_run_id == queued.id and report.session_id == 'sesOwner'
    assert report.metadata.get('resource_user_context') == auth
    assert not _persisted_messages()


def test_raw_manual_command_uses_executed_policy_and_a_stored_none_owes_a_notice(tmp_path):
    sqlite, requests = _store(tmp_path)
    controller, _, _ = _live_turn_dispatcher()
    _task(sqlite, 'quiet', shell_command='false', metadata={'on_failure': 'none'})
    service = _drain_service(tmp_path, controller, sqlite, requests)
    queued = requests.enqueue_task_run('quiet')
    service._execute_task = AsyncMock(side_effect=RuntimeError('before spawn'))
    asyncio.run(service._execute_claimed_request(requests.claim(queued.id)))
    run = sqlite.get_run(queued.id)
    assert run['error'] == 'before spawn'
    assert run['metadata'][COMMAND_SNAPSHOT_METADATA_KEY]['shell'] == 'false'
    assert run['metadata']['on_failure'] == 'auto'
    assert sqlite.owed_failure_notice(queued.id)


def test_watch_handoff_keeps_the_immutable_request_authority(tmp_path):
    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    controller, _, _ = _live_turn_dispatcher()
    _workbench_session('sesOwner', project='proj-watch')
    _watch(sqlite, 'watch', session_id='sesOwner')
    auth = {'sub': 'watch-editor'}
    hook = requests.enqueue_hook_send(session_id='sesOwner', session_key='', session_policy='existing',
                                      run_type='watch', definition_id='watch', prompt='event',
                                      metadata={'resource_user_context': auth})
    requests.complete(requests.claim(hook.id), ok=False, error='backend failure')
    assert sqlite.remove_task('watch')  # The definition-table soft delete is shared by Tasks and Watches.
    service = _drain_service(tmp_path, controller, sqlite, requests)
    asyncio.run(service._drain_failure_notices())
    [report] = requests.list_pending()
    assert report.session_id == 'sesOwner' and report.metadata['resource_user_context'] == auth


def test_pre_snapshot_task_cannot_borrow_a_local_definition_at_drain(tmp_path):
    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    controller, _, _ = _live_turn_dispatcher()
    _workbench_session('sesOwner', project='proj-owner')
    _task(sqlite, 'daily', session_id='sesOwner', session_policy='existing', metadata={})
    service = _drain_service(tmp_path, controller, sqlite, requests)
    # Released scheduler rows carried the target, but stripped origin authority.
    queued = requests.enqueue_task_run('daily')
    requests.complete(requests.claim(queued.id), ok=False, error='legacy failure', session_id='sesOwner')
    asyncio.run(service._drain_failure_notices())
    assert not requests.list_pending()
    [notice] = _persisted_messages()
    assert notice['session_id'] == WORKSPACE_NOTICE_SESSION_ID


def test_steered_callback_does_not_substitute_for_independent_origin_watch_notice(tmp_path):
    """The fallback election decides who delivers, not which Session owns the failure."""
    from tests.test_harness_failure_visibility import _callback_session, _persist_callback_receipt

    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    controller, _, _ = _live_turn_dispatcher()
    _workbench_session('sesWatchOwner', project='proj-watch', visibility='background')
    _callback_session(sqlite)
    _watch(sqlite, 'watch', session_id='sesWatchOwner')
    im_target = 'slack::channel::not-the-failure-owner'
    origin = requests.enqueue_hook_send(session_id='sesWatchOwner', session_key='', session_policy='existing',
                                        run_type='watch', definition_id='watch', prompt='event', deliver_key=im_target)
    steered = requests.enqueue_agent_run(message='extra work', session_id='sesWatchOwner',
                                         source_kind='agent', callback_session_id='ses-callback-target', deliver_key=im_target)
    participants = [origin.id, steered.id]
    for run_id in participants:
        assert requests.claim(run_id)
    sqlite.record_turn_run_outputs(participants, output_id='terminal', text='', terminal_status='failed',
                                   error='event processor disconnected', provenance={
                                       'turn_id': 'shared-turn', 'turn_failure_notification': {
                                           'failure_id': 'turn:shared-turn', 'delivered': False,
                                           'fallback_run_id': steered.id, 'harness_failure_origin_run_id': origin.id,
                                       },
                                   })
    notice = sqlite.owed_failure_notice(steered.id)
    assert notice['turn_fallback_run_id'] == steered.id and notice['harness_failure_origin_run_id'] == origin.id

    callback = requests.enqueue_agent_run(message='report to sender', session_id='ses-callback-target',
                                          source_kind='callback', parent_run_id=steered.id)
    sqlite.update_callback_status(steered.id, status='sent', callback_run_id=callback.id)
    requests.complete(requests.claim(callback.id), ok=True)
    _persist_callback_receipt(sqlite, callback.id, text='delivered to the delegated sender')
    assert sqlite.turn_callback_state('shared-turn', participant_run_ids=participants) == 'sent'

    service = _real_translator(_drain_service(tmp_path, controller, sqlite, requests), 'en')
    asyncio.run(service._drain_failure_notices())
    asyncio.run(service._drain_failure_notices())
    assert not requests.list_pending()
    assert sqlite.owed_failure_notice(steered.id)['ack_evidence'] == 'receipt'
    assert all(sent[0] == WORKSPACE_NOTICE_SESSION_ID for sent in controller.im_client.sent)
    rows = _persisted_messages()
    assert any(m['session_id'] == 'sesWatchOwner' and 'watch' in m['content_text'] for m in rows)
    assert all('event processor disconnected' not in m['content_text'] for m in rows)
    [owner_notice] = [m for m in rows if m['session_id'] == WORKSPACE_NOTICE_SESSION_ID]
    with get_cached_sqlite_engine().connect() as conn:
        assert get_message(conn, owner_notice['id'])['content']['failure_source']['session_id'] == 'sesWatchOwner'
    assert 'event processor disconnected' not in owner_notice['content_text']


def test_failed_main_bot_reports_outside_itself_and_deduplicates_receipts(tmp_path):
    """HFR-507: a failed Bot retains its history and shares a recent Owner receipt."""
    from sqlalchemy import update
    from storage.models import messages

    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    _workbench_session('ses_main', project='proj-main')
    service = _real_translator(_drain_service(tmp_path, _live_turn_dispatcher()[0], sqlite, requests), 'en')

    def fail(error):
        request = requests.enqueue_agent_run(session_id='ses_main', message='work', source_kind='agent')
        requests.complete(requests.claim(request.id), ok=False, error=error)
        asyncio.run(service._drain_failure_notices())
        assert sqlite.owed_failure_notice(request.id)['ack_evidence'] == 'receipt'
        assert not requests.list_pending()
        return request.id

    def owner_notices():
        return [m for m in _persisted_messages() if m['session_id'] == WORKSPACE_NOTICE_SESSION_ID]

    first = fail('Upstream error: 400')
    second = fail('Upstream error: 400')
    assert len(owner_notices()) == 1
    assert sqlite.owed_failure_notice(first)['owner_notice_message_id'] == owner_notices()[0]['id']
    assert sqlite.owed_failure_notice(second)['owner_notice_message_id'] == owner_notices()[0]['id']
    assert len([m for m in _persisted_messages() if m['session_id'] == 'ses_main']) == 2
    fail('thread recovery failed: invalid_request')
    assert len(owner_notices()) == 2
    # A prior visible receipt has a time bound, while every Run keeps its own history.
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(update(messages).where(messages.c.session_id == WORKSPACE_NOTICE_SESSION_ID)
                     .values(created_at='2026-01-01T00:00:00+00:00'))
    fail('Upstream error: 400')
    assert len(owner_notices()) == 3


def test_self_bound_task_failure_reaches_owner_and_policy_change_closes_old_incident(tmp_path):
    """HFR-508: a self-bound task redirects failure, and changed incidents report again."""
    from storage.background import OWED_FAILURE_NOTICE_KEY

    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    _workbench_session('ses_main', project='proj-main')
    _workbench_session('sesOwner', project='proj-owner')
    _workbench_session('sesCreator', project='proj-creator')
    _task(sqlite, 'daily', name='Digest', session_id='sesOwner', session_policy='existing',
          metadata={'created_by': {'caller': {'session_id': 'sesCreator'}}})
    service = _real_translator(_drain_service(tmp_path, _live_turn_dispatcher()[0], sqlite, requests), 'en')
    fire = requests.enqueue_task_run('daily', task=service.store.get_task('daily'))
    assert requests.claim(fire.id)
    sqlite.record_turn_run_outputs([fire.id], output_id='terminal', text='', terminal_status='failed',
                                    error='Upstream error: 400', provenance={
                                        'turn_id': 'old-turn', 'turn_failure_notification': {
                                            'failure_id': 'turn:old-turn', 'delivered': False,
                                            'fallback_run_id': fire.id,
                                        },
                                    })
    asyncio.run(service._drain_failure_notices())
    assert sqlite.owed_failure_notice(fire.id)['ack_evidence'] == 'receipt'
    assert not requests.list_pending()
    rows = _persisted_messages()
    assert not any(m['session_id'] == 'ses_main' for m in rows)
    [owner_notice] = [m for m in rows if m['session_id'] == WORKSPACE_NOTICE_SESSION_ID]
    with get_cached_sqlite_engine().connect() as conn:
        assert get_message(conn, owner_notice['id'])['content']['failure_source']['session_id'] == 'sesOwner'
    assert any(m['session_id'] == 'sesOwner' for m in rows)

    # A released row could have called its own enqueue a sent notice; it must
    # not suppress a newly bound per-run task with a different failure class.
    sqlite.update_owed_failure_notice(fire.id, state='sent', ack_evidence='session_run')
    _task(sqlite, 'daily', name='Digest', session_policy='create_per_run',
          metadata={'created_by': {'caller': {'session_id': 'sesCreator'}}})
    service.store.load()
    next_fire = requests.enqueue_task_run('daily', task=service.store.get_task('daily'))
    requests.complete(requests.claim(next_fire.id), ok=False, error='Agent Run Delivery binding was refused', task_id='daily')
    assert not sqlite.failure_streak_decision('daily', next_fire.id, match_incident=True)['has_sent_elsewhere']
    asyncio.run(service._drain_failure_notices())
    [report] = requests.list_pending()
    assert report.session_id == 'sesCreator' and report.parent_run_id == next_fire.id
    assert sqlite.get_run(next_fire.id)['metadata'][OWED_FAILURE_NOTICE_KEY]['ack_evidence'] == 'session_run'


@pytest.mark.parametrize('ending', ['interrupted', 'quota', 'safety', 'refusal', 'mixed', 'other'])
def test_a_callback_has_its_own_reason_not_the_letters(tmp_path, ending):
    """HFR-509: the callback failed for a different reason. Retained history and owner copy must agree."""
    from vibe.i18n import t

    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    _workbench_session('sesAuthor', project='proj-callback')
    service = _real_translator(_drain_service(tmp_path, _live_turn_dispatcher()[0], sqlite, requests), 'en')
    if ending == 'interrupted':
        run = requests.enqueue_agent_run(session_id='sesAuthor', message='work')
        requests.claim(run.id)
        requests.settle_without_result(run.id, error='private reason', metadata={'interrupt_reason': 'evicted'})
        asyncio.run(service._drain_failure_notices())
        [row] = _persisted_messages()
        assert row['content_text'] == t('harness.notice.interrupted', 'en', name='sesAuthor', reason='its session was evicted')
        return
    parent = requests.enqueue_agent_run(session_id='sesWorker', message='result', source_kind='agent',
                                        source_actor='sesAuthor', callback_session_id='sesAuthor')
    requests.complete(requests.claim(parent.id), ok=False, error='database is locked')
    callback = requests.enqueue_agent_run(session_id='sesAuthor', message='deliver result',
                                          source_kind='callback', parent_run_id=parent.id)
    sqlite.update_callback_status(parent.id, status='sent', callback_run_id=callback.id)
    requests.claim(callback.id)
    refusal = t('vibeyAgent.error.refusal', 'en')
    safety = t('vibeyAgent.error.safetyForSender', 'en')
    error = {'quota': 'Individual quota reached', 'safety': safety, 'refusal': refusal}.get(ending)
    if not error:
        error = t(f'vibeyAgent.refusalNotice.{ending}', 'en', provider='/private/path', who='private sender')
    requests.settle_without_result(callback.id, error=error, metadata={'turn_id': 'callback-turn'})
    asyncio.run(service._drain_failure_notices())
    rows = _persisted_messages()
    assert {row['session_id'] for row in rows} == {'sesAuthor', WORKSPACE_NOTICE_SESSION_ID}
    headline = t('harness.notice.botSessionFailedFallback', 'en', session='sesAuthor')
    for row in rows:
        expected = headline if ending == 'quota' else safety if ending == 'safety' else refusal
        if row['session_id'] == WORKSPACE_NOTICE_SESSION_ID and ending != 'quota':
            expected = headline + '\n' + expected
        assert row['content_text'] == expected
        assert 'local_error_detail' not in json.loads(row['metadata_json'])


def test_failed_callback_target_has_a_separate_owner_receipt(tmp_path):
    """HFR-509: a failed callback does not require another model Turn to report it."""
    _migrated_state_db()
    sqlite, requests = _store(tmp_path)
    _workbench_session('ses_main', project='proj-main')
    _workbench_session('sesCallback', project='proj-callback')
    parent = requests.enqueue_agent_run(session_id='sesCallback', message='result', callback_session_id='sesCallback')
    requests.complete(requests.claim(parent.id), ok=True)
    callback = requests.enqueue_agent_run(session_id='sesCallback', message='deliver result',
                                          source_kind='callback', parent_run_id=parent.id)
    sqlite.update_callback_status(parent.id, status='sent', callback_run_id=callback.id)
    requests.complete(requests.claim(callback.id), ok=False, error='private callback diagnostic')
    service = _real_translator(_drain_service(tmp_path, _live_turn_dispatcher()[0], sqlite, requests), 'en')
    asyncio.run(service._drain_failure_notices())
    assert not requests.list_pending()
    assert sqlite.owed_failure_notice(callback.id)['ack_evidence'] == 'receipt'
    rows = _persisted_messages()
    assert any(m['session_id'] == 'sesCallback' for m in rows)
    assert not any(m['session_id'] == 'ses_main' for m in rows)
    [owner_notice] = [m for m in rows if m['session_id'] == WORKSPACE_NOTICE_SESSION_ID]
    with get_cached_sqlite_engine().connect() as conn:
        assert get_message(conn, owner_notice['id'])['content']['failure_source']['session_id'] == 'sesCallback'
    assert 'private callback diagnostic' not in owner_notice['content_text']


def test_visible_bot_failure_reaches_main_without_a_model_turn(tmp_path):
    """HFR-510: only a public Bot is named in the public main conversation."""
    from core.bots import BotService

    _migrated_state_db()
    with BotService() as bots:
        bots.ensure_main_bot()
        bot = bots.create_bot(display_name='Worker', handle='worker')
    sqlite, requests = _store(tmp_path)
    request = requests.enqueue_agent_run(session_id=bot.session_id, message='work', source_kind='agent')
    requests.complete(requests.claim(request.id), ok=False, error='private provider diagnostic')
    service = _real_translator(_drain_service(tmp_path, _live_turn_dispatcher()[0], sqlite, requests), 'en')
    asyncio.run(service._drain_failure_notices())
    assert not requests.list_pending()
    rows = _persisted_messages()
    [owner_notice] = [m for m in rows if m['session_id'] == 'ses_main']
    assert bot.display_name in owner_notice['content_text']
    assert 'private provider diagnostic' not in owner_notice['content_text']
    assert any(m['session_id'] == bot.session_id for m in rows)
    assert sqlite.owed_failure_notice(request.id)['owner_notice_message_id'] == owner_notice['id']
