"""Archived rows and their count follow the reader, not a global archive."""
import pytest

from storage import projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, show_pages
from storage.settings_service import upsert_scope
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_partner_topics import partner, topic  # noqa: F401
from tests.test_session_archive import NOW, _insert_def, _insert_run
from tests.test_topic_list import _chat, _create, _restrict
from vibe.authorization import instance_owner_context


URL = '/api/archived-chats'


@pytest.mark.parametrize('enabled', [True, False])
def test_archive_page_and_count_agree_for_each_reader(management_http, tmp_path, enabled):
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': enabled})
        closed, private, shared = [_create(conn, tmp_path / name) for name in ('closed', 'private', 'shared')]
        _restrict(conn, private, ['someone'])
        _chat(conn, shared)  # still open
        live, stopped, hidden = _chat(conn, shared), _chat(conn, closed), _chat(conn, private)
        root = _chat(conn, title='at home')
        background = _chat(conn, visibility='background')
        im = _chat(conn)
        room = upsert_scope(conn, platform='slack', scope_type='channel', native_id='C1', now=NOW)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == im).values(scope_id=room))
        _insert_run(conn, session_id=live, run_id='running', status='running')
        for i, sid in enumerate((live, stopped, hidden, root, background, im)):
            sessions.archive_session(conn, sid)
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(updated_at=f'2026-11-0{i+1}'))
        for reserved in ('ses_main', WORKSPACE_NOTICE_SESSION_ID):
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == _chat(conn)).values(
                id=reserved, status='archived', session_anchor='archived:' + reserved))
        projects_service.archive_project(conn, closed['id'])
    owner, viewer = management_http('owner'), management_http('viewer')
    assert owner('GET', URL + '?limit=0').get_json() == {'total': 4, 'rows': [], 'next': None}
    assert viewer('GET', URL + '?limit=0').get_json()['total'] == 1
    [seen] = viewer('GET', URL).get_json()['rows']
    assert seen['id'] == live and seen['code'] == 'forbidden' and not seen['restorable']
    first = owner('GET', URL + '?limit=2&cursor=').get_json()
    assert first['total'] == 4 and first['next']
    assert [r['id'] for r in first['rows']] == [root, hidden]
    assert first['rows'][0] == dict(id=root, project_id=None, project_name=None, title='at home',
                                    archived_at='2026-11-04', restorable=True, code=None)
    assert owner('POST', f'/api/sessions/{hidden}/restore').status_code == 200
    last = owner('GET', URL + '?limit=2&cursor=' + first['next']).get_json()
    assert last['next'] is None and last['total'] == 3
    assert [(r['id'], r['project_name'], r['code']) for r in last['rows']] == [
        (stopped, closed['display_name'], 'project_archived'), (live, shared['display_name'], 'archive_unfinished')]
    for row in last['rows']:
        assert not row['restorable']
        assert owner('POST', f"/api/sessions/{row['id']}/restore").get_json()['code'] == row['code']
    assert owner('GET', URL + '?cursor=no').status_code == 400
    assert owner('GET', URL + '?limit=-1').status_code == 400


def test_owner_archive_count_and_page_exclude_partner_topics(management_http, topic):
    # The live list includes partner topics for the owner, but the archive is for chats only.
    with get_cached_sqlite_engine().begin() as conn:
        sessions.set_partner_topic_archived(conn, topic[0], True, authorization_context=instance_owner_context())
        chat = _chat(conn)
        sessions.archive_session(conn, chat)
    owner = management_http('owner')
    assert owner('GET', URL + '?limit=0').get_json()['total'] == 1
    page = owner('GET', URL).get_json()
    assert page['total'] == 1 and [row['id'] for row in page['rows']] == [chat]


def test_archive_preview_distinguishes_live_offline_and_absent_pages(management_http):
    owner = management_http('member')
    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn)
        _insert_def(conn, def_id='one', session_id=sid, definition_type='scheduled')
        _insert_def(conn, def_id='two', session_id=sid, definition_type='watch')
    path = f'/api/sessions/{sid}/archive-preview'
    assert owner('GET', path).get_json()['show_page_online'] is False
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(show_pages.insert().values(session_id=sid, access_mode='public', access_revision=0,
                                                 share_id='link', created_at=NOW, updated_at=NOW))
    assert owner('GET', path).get_json() == {'tasks': 1, 'watches': 1, 'queued': 0, 'runs': 0, 'show_page_online': True}
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(show_pages.update().where(show_pages.c.session_id == sid).values(offline_at=NOW))
    assert owner('GET', path).get_json()['show_page_online'] is False
