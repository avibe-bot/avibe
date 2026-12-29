"""Archive is reversible for the conversation, not for what it ended."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from storage import messages_service, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, messages, scopes
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_topic_list import _answer, _chat, _event
from vibe.sse_broker import broker


def test_only_a_transition_is_announced_and_unread_returns(management_http, tmp_path, monkeypatch):
    client = management_http('member')
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path))
        sid = _chat(conn, project, title='Preserved')
        original = sessions.get_session(conn, sid)
        answer = _answer(conn, sid, 'before')
        answer_at = conn.scalar(select(messages.c.created_at).where(messages.c.id == answer))
        sessions.archive_session(conn, sid)
        other = _chat(conn, project)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == other).values(session_anchor=sid))
        assert sid not in messages_service.unread_counts_by_session(conn, platform='avibe')
    events = []
    monkeypatch.setattr(broker, 'publish', lambda kind, data: events.append((kind, data)))
    path = f'/api/sessions/{sid}/restore'
    assert management_http('viewer')('POST', path).status_code == 403
    result = client('POST', path)
    assert result.status_code == 200
    restored = result.get_json()['session']
    assert restored['status'] == 'active'
    assert restored['session_anchor'] not in {sid, f'archived:{sid}'}
    for field in ('id', 'title', 'scope_id', 'project_id', 'agent_name', 'model', 'agent_backend', 'workdir'):
        assert restored[field] == original[field]
    assert client('POST', path).get_json()['session'] == restored
    [(kind, data)] = events
    assert kind == 'session.activity'
    assert data['event'] == 'restored' and data['project_id'] == project['id']
    assert data['visibility'] == 'foreground' and data['session_id'] == sid
    assert _event(kind, data)['sorted_at'] == answer_at
    with engine.begin() as conn:
        assert messages_service.unread_counts_by_session(conn, platform='avibe')[sid] == 1
        assert sessions.get_session(conn, other)['session_anchor'] == sid
        assert sessions.archive_session(conn, sid)['status'] == 'archived'
        projects_service.archive_project(conn, project['id'])
    assert client('POST', path).get_json()['code'] == 'project_archived'
    with engine.begin() as conn:
        conn.execute(scopes.delete().where(scopes.c.id == project['scope_id']))
    assert client('POST', path).get_json()['session']['scope_id'] is None


def test_restore_probes_only_this_sessions_work(management_http):
    query = select(sessions.archive_unfinished()).where(agent_sessions.c.id == 'one')
    with get_cached_sqlite_engine().connect() as conn:
        sql = str(query.compile(conn, compile_kwargs={'literal_binds': True}))
        plan = [r[3] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql)]
    for table in ('session_turns', 'message_deliveries', 'agent_runs'):
        probes = [line for line in plan if table in line]
        assert probes and all('SEARCH' in line and 'session_id=?' in line for line in probes), plan


def test_two_writers_restore_a_root_chat_once(management_http):
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        sid = _chat(conn)
        sessions.archive_session(conn, sid)
    ready = Barrier(2)

    def restore(_):
        with engine.begin() as conn:
            ready.wait(timeout=5)
            return sessions.restore_session(conn, sid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(restore, range(2))
    assert bool(first.get('restored')) != bool(second.get('restored'))
    assert first['session_anchor'] == second['session_anchor']
    assert first['status'] == second['status'] == 'active'
    assert first['scope_id'] is second['scope_id'] is None


def test_restore_rejects_non_chats_and_unknown_ids(management_http):
    from tests.test_vibey_agent import _insert_session, upsert_scope, NOW

    client = management_http('owner')
    with get_cached_sqlite_engine().begin() as conn:
        channel = upsert_scope(conn, platform='telegram', scope_type='channel', native_id='abc', now=NOW)
        _insert_session(conn, 'foreign', channel)
        sessions.archive_session(conn, 'foreign')
        background = _chat(conn, visibility='background')
        sessions.archive_session(conn, background)
    for sid, code in [(background, 'not_chat'), ('foreign', 'not_chat'), (WORKSPACE_NOTICE_SESSION_ID, 'reserved_session'),
                      ('ses_main', 'reserved_session'), ('absent', 'not_found')]:
        response = client('POST', f'/api/sessions/{sid}/restore')
        assert response.status_code in (403, 404, 409)
        assert response.get_json()['code'] == code


def test_codex_routes_the_next_turn_in_the_same_process(management_http):
    from modules.agents.codex.session import CodexSessionManager
    from modules.agents.codex.turn_state import CodexTurnRegistry
    from tests.codex_generation_support import codex_agent_shell

    agent = codex_agent_shell()
    agent._session_mgr = CodexSessionManager()
    agent._turn_registry = CodexTurnRegistry()
    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn)
        original = sessions.get_session(conn, sid)['session_anchor']
        agent._session_mgr.set_thread_id(original, 'thread')
        sessions.archive_session(conn, sid)
        restored = sessions.restore_session(conn, sid)
    request = SimpleNamespace(base_session_id=restored['session_anchor'], composite_session_id=sid,
                              context=SimpleNamespace(platform_specific={}))
    agent._session_mgr.set_thread_id(request.base_session_id, 'thread')
    agent._prompt_state_agent_session_id = Mock(return_value=sid)
    agent._resolve_codex_agent_settings = Mock(return_value=(None, None, None, None))
    agent._write_caller_env_script = Mock()
    agent._build_input = Mock(return_value=[{'type': 'text', 'text': 'continue'}])

    async def send(method, params):
        assert method == 'turn/start' and params['threadId'] == 'thread'
        started = {'threadId': 'thread', 'turn': {'id': 'new'}}
        assert agent._find_request_for_notification('turn/started', started) is request
        return started

    asyncio.run(agent._start_turn(SimpleNamespace(send_request=send), request, 'thread'))
    assert agent._find_request_for_thread('thread') is request


def test_opencode_validates_the_old_native_id_on_the_next_request(management_http):
    from pathlib import Path
    from config.v2_sessions import SessionsStore
    from modules.agents.opencode.session import OpenCodeSessionManager
    from modules.sessions_facade import SessionsFacade
    from tests.test_opencode_session_manager import _request

    with get_cached_sqlite_engine().begin() as conn:
        sid = sessions.create_session(conn, scope_id=None, agent_backend='opencode')['id']
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(native_session_id='native-old'))
        sessions.archive_session(conn, sid)
        sessions.restore_session(conn, sid)
        target = sessions.get_active_session(conn, sid)
    request = _request()
    request.context.platform_specific = {'agent_session_id': sid, 'agent_session_target': target}
    server = SimpleNamespace(get_session=AsyncMock(return_value={'id': 'native-old'}))
    store = SessionsStore(Path(get_cached_sqlite_engine().url.database).with_name('sessions.json'))
    try:
        manager = OpenCodeSessionManager(SessionsFacade(store), 'opencode')
        assert asyncio.run(manager.get_or_create_session_id(request, server)) == 'native-old'
    finally:
        store.close()
    server.get_session.assert_awaited_once_with('native-old', '/repo', raise_on_error=True)
