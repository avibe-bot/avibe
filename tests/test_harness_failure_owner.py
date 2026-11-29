"""Task failure delivery is an existing-Session handoff, not an outbound notification."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.background import COMMAND_SNAPSHOT_METADATA_KEY
from storage.db import get_cached_sqlite_engine
from storage.messages_service import get_message
from tests.test_harness_failure_visibility import (
    _drain_service, _live_turn_dispatcher, _migrated_state_db, _persisted_messages,
    _real_translator, _store, _task, _workbench_session,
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
    _task(sqlite, 'daily', name='Digest', session_id=target,
          session_policy='create_once' if case == 'creator' else 'existing',
          metadata={'created_by': {'caller': {'session_id': creator}}} if creator else {},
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
    assert 'Digest' in public['text'] and '。' in public['text']
    assert all(x not in public['text'] for x in ('private stderr', '42', 'vibe ', '\n', 'session refused'))
    assert public['content'].get('failure_source') == ({'session_id': creator, 'retry': False} if creator else None)


def test_failure_after_the_agent_accepted_a_report_does_not_notify_workspace(tmp_path):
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
    assert store.owed_failure_notice(report.id)['skip_reason'] == 'owner_accepted'
    assert not any(m['session_id'] == WORKSPACE_NOTICE_SESSION_ID for m in _persisted_messages())


@pytest.mark.parametrize(('source', 'auth', 'after'), [
    ('scheduler', {'sub': 'remote-editor'}, 'edit'),
    ('scheduler', None, 'delete'),
    ('manual-id', {'sub': 'remote-editor'}, 'delete'),
])
def test_handoff_uses_owner_and_authority_of_executed_definition(tmp_path, source, auth, after):
    """Neither the queued definition nor a later edit can grant authority for this failure."""
    _migrated_state_db()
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
    # Only the backend work is stubbed; the claim, run snapshot, terminal write,
    # delayed drain and resulting queued handoff go through their real stores.
    service._execute_task = AsyncMock(side_effect=RuntimeError('backend failure'))
    asyncio.run(service._execute_claimed_request(requests.claim(queued.id)))
    service._execute_task.assert_awaited_once()
    assert sqlite.get_run(queued.id)['error'] == 'backend failure'
    if after == 'delete':
        assert sqlite.remove_task('daily')
    else:
        _task(sqlite, 'daily', session_id='sesOther', session_policy='existing', metadata={})
    service.store.load()
    asyncio.run(service._drain_failure_notices())
    [report] = requests.list_pending()
    assert report.parent_run_id == queued.id and report.session_id == 'sesOwner'
    assert report.metadata.get('resource_user_context') == auth
    assert not _persisted_messages()


def test_raw_manual_command_uses_executed_record_only_policy(tmp_path):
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
    assert run['metadata']['on_failure'] == 'none'
    assert sqlite.owed_failure_notice(queued.id) is None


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
