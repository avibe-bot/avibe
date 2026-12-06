"""A refused Web send must not reserve input or wake the controller."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from core.vibe_agents import VibeAgentStore, instance_owner_context
from storage import configured_assistants as registry
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import message_deliveries, messages, session_turns
from storage.projects_service import create_project
from tests.ui_server_test_helpers import csrf_headers
from vibe import internal_client, ui_server


@pytest.mark.parametrize('state', ['pinned-disabled', 'pinned-removed', 'default-disabled', 'removed-after-read', 'enabled'])
def test_configured_message_admission(tmp_path, monkeypatch, state):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    folder = tmp_path / 'project'
    folder.mkdir()
    with engine.begin() as conn:
        project = create_project(conn, str(folder), display_name='Project')
        route = registry.create(conn, name='Walk assistant', verified=registry.CheckedCommand('private-peer', False, []))
    store = VibeAgentStore()
    try:
        store.set_default_agent_name(route, user_context=instance_owner_context())
    finally:
        store.close()
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    selection = {} if state == 'default-disabled' else {'agent_id': route}
    session = client.post('/api/sessions', headers=headers, json={'project_id': project['id'], **selection})
    assert session.status_code == 201
    sid = session.get_json()['id']
    if state == 'removed-after-read':
        load_target = ui_server._load_workbench_send_target

        def remove_between_checks(*args, **kwargs):
            target = load_target(*args, **kwargs)
            with engine.begin() as conn:
                registry.remove(conn, route)
            return target

        monkeypatch.setattr(ui_server, '_load_workbench_send_target', remove_between_checks)
    elif state != 'enabled':
        with engine.begin() as conn:
            if state == 'pinned-removed':
                registry.remove(conn, route)
            else:
                registry.change(conn, route, enabled=False)
    dispatch = AsyncMock(return_value={'status_code': 202, 'body': {}})
    monkeypatch.setattr(internal_client, 'dispatch_async', dispatch)
    result = client.post(f'/api/sessions/{sid}/messages', headers=headers, json={'text': 'private input'})
    if state == 'enabled':
        assert result.status_code in (201, 202)
        dispatch.assert_awaited_once()
        return
    assert result.status_code == 409
    error = result.get_json()['error']
    if 'removed' in state:
        assert error == {'code': 'assistant_removed', 'message': "The assistant this session used was removed, so it can't continue. Start a new session or pick another assistant."}
    else:
        assert error == {'code': 'assistant_disabled', 'message': "Walk assistant is turned off, so this session can't continue on it."}
    assert all(private not in str(result.get_json()) for private in (route, 'private-peer', 'private input'))
    dispatch.assert_not_awaited()
    with engine.connect() as conn:
        for table in (messages, message_deliveries, session_turns):
            assert conn.scalar(select(func.count()).select_from(table).where(table.c.session_id == sid)) == 0
