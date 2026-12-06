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


@pytest.mark.parametrize(('removed', 'named', 'starting', 'en', 'zh'), [
    (True, True, False, 'Reviewer runs on an assistant that was removed. Choose another Agent.',
     'Reviewer 用的助手已被移除。请换一个 Agent。'),
    (False, True, False, 'Reviewer runs on Peer, which is turned off. Choose another Agent.',
     'Reviewer 用的助手「Peer」已停用。请换一个 Agent。'),
    (False, False, True, 'Peer is turned off. Choose another assistant.', 'Peer 已停用，请换一个助手。'),
    (True, False, True, 'That assistant was removed. Choose another assistant.', '这个助手已被移除，请换一个助手。'),
    (False, False, False, "Peer is turned off, so this session can't continue on it. Start a new session with another assistant.",
     'Peer 已停用，这个会话没法继续。可以新开一个会话，换一个助手。'),
    (True, False, False, "The assistant for this session was removed, so it can't continue. Start a new session with another assistant.",
     '这个会话的助手已被移除，没法继续。可以新开一个会话，换一个助手。'),
])
def test_refusal_copy_for_each_surface(tmp_path, monkeypatch, removed, named, starting, en, zh):
    from vibe.i18n import t

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            route = registry.create(conn, name='Peer', enabled=False, verified=registry.CheckedCommand('unused', False, []))
            if removed:
                registry.remove(conn, route)
            refusal = registry.assistant_refusal(conn, route, agent_name='Reviewer' if named else route)
            for language, sentence in [('en', en), ('zh', zh)]:
                for at_creation in ((False, True) if named else (starting,)):
                    assert refusal.render(lambda key, **fields: t(key, language, **fields), starting=at_creation) == sentence
    finally:
        engine.dispose()


def test_permission_refusal_is_send_specific(tmp_path, monkeypatch):
    from vibe import api

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    ensure_sqlite_state()
    client = ui_server.app.test_client()
    headers = csrf_headers(client)

    def deny(*args, **kwargs):
        raise PermissionError('Access denied')

    monkeypatch.setattr(ui_server, '_load_workbench_send_target', deny)
    monkeypatch.setattr(api, 'update_vibe_agent', deny)
    send = client.post('/api/sessions/ses_private/messages', headers=headers, json={'text': 'hello'})
    reset = client.post('/api/sessions/ses_private/reset', headers=headers, json={})
    edit = client.patch('/api/agents/reviewer', headers=headers, json={'description': 'updated'})
    assert (send.status_code, reset.status_code, edit.status_code) == (403, 403, 403)
    assert send.get_json()['error']['code'] == 'session_send_forbidden'
    assert reset.get_json()['error']['code'] == 'agent_access_forbidden'
    assert edit.get_json() == {'ok': False, 'code': 'agent_access_forbidden', 'message': 'Access denied'}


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
        if state in ('pinned-removed', 'removed-after-read'):
            # Deleting the explicit default requires a replacement. The Session
            # must still refuse its removed pin instead of sending to that Agent.
            store.ensure_builtin_default_agent(backend='codex')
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
        assert error == {'code': 'assistant_removed', 'message': "The assistant for this session was removed, so it can't continue. Start a new session with another assistant."}
    else:
        assert error == {'code': 'assistant_disabled', 'message': "Walk assistant is turned off, so this session can't continue on it. Start a new session with another assistant."}
    assert all(private not in str(result.get_json()) for private in (route, 'private-peer', 'private input'))
    dispatch.assert_not_awaited()
    if state in ('pinned-disabled', 'pinned-removed'):
        reset = AsyncMock()
        monkeypatch.setattr(internal_client, 'reset_bot_conversation', reset)
        reset_result = client.post(f'/api/sessions/{sid}/reset', headers=headers, json={})
        assert reset_result.status_code == 409
        assert reset_result.get_json()['error'] == error
        reset.assert_not_awaited()
        start = client.post('/api/sessions', headers=headers, json={'project_id': project['id'], 'agent_id': route})
        assert start.status_code == 409
        assert start.get_json()['error'] == {
            'code': error['code'],
            'message': 'Walk assistant is turned off. Choose another assistant.' if state == 'pinned-disabled'
            else 'That assistant was removed. Choose another assistant.',
        }
    with engine.connect() as conn:
        for table in (messages, message_deliveries, session_turns):
            assert conn.scalar(select(func.count()).select_from(table).where(table.c.session_id == sid)) == 0
