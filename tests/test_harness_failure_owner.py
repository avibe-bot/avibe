"""Task failure delivery is an existing-Session handoff, not an outbound notification."""
import asyncio

import pytest

from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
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
