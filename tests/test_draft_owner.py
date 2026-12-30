"""A Session stores one unsent text. The server keeps it for the Owner alone."""
import pytest

from storage import message_deliveries as store, messages_service, project_access_service, projects_service
from storage.db import get_cached_sqlite_engine
from storage.workbench_sessions_service import create_session
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_partner_topics import partner  # noqa: F401
from tests.test_ui_project_access import _intent
from vibe import internal_client

EMPTY = {'text': '', 'updated_at': None}


@pytest.fixture(params=['ordinary', 'partner'])
def chat(request, partner, tmp_path, monkeypatch):  # noqa: F811
    async def wake(*_, **__):
        return {'status_code': 202, 'body': {'ok': True}}

    monkeypatch.setattr(internal_client, 'dispatch_async', wake)
    if request.param == 'partner':
        return partner[0].session_id
    with get_cached_sqlite_engine().begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path))
        intent = _intent(project['id'], 'member@example.com')
        intent['bindings'] += _intent(project['id'], 'viewer@example.com', 'viewer')['bindings']
        project_access_service.apply_project_access_intent(conn, intent)
        return create_session(conn, scope_id=project['scope_id'], agent_backend='vibey')['id']


def state(sid):
    with get_cached_sqlite_engine().connect() as conn:
        return store.get_draft_state(conn, sid)


@pytest.mark.parametrize('reader', [('member', None), ('owner', 'organization_group')])
def test_only_the_owner_reads_writes_and_clears_the_stored_draft(chat, management_http, reader):  # noqa: F811
    role, source = reader
    owner = management_http('owner')
    url = f'/api/sessions/{chat}'
    with get_cached_sqlite_engine().begin() as conn:
        mid = messages_service.append(conn, scope_id=None, session_id=chat, platform='avibe', author='agent',
                                      message_type='result', text='Quoted words')['id']
    saved = owner('PUT', url + '/draft', payload={'text': 'half a thought', 'expected_updated_at': None,
                                                  'quote': {'message_id': mid}})
    assert saved.status_code == 200 and saved.get_json()['draft']['quote']['text'] == 'Quoted words'
    stored = state(chat)

    other = management_http(role, access_source=source)
    assert other('GET', url + '/draft').get_json() == EMPTY
    assert other('GET', url + '/bootstrap').get_json()['draft'] == EMPTY
    for base in ({}, {'expected_updated_at': None}, {'expected_updated_at': stored['updated_at']}):
        for text in ('mine', ''):
            kept = other('PUT', url + '/draft', payload={'text': text, **base})
            assert (kept.status_code, kept.get_json()) == (200, {'ok': True, 'stored': False, 'draft': EMPTY})
    for _ in range(2):  # the second is a repeated send
        sent = other('POST', url + '/messages', payload={'text': 'A question', 'metadata': {'client_message_id': 'one'}})
        assert sent.status_code in (200, 202) and sent.get_json()['draft'] == EMPTY, sent.text
        assert 'half a thought' not in sent.text
    assert state(chat) == stored and stored['text'] == 'half a thought' and stored['quote']

    # The Owner's pages and this machine keep one draft, cleared by the Owner's own send.
    owner = management_http('owner')
    assert owner('GET', url + '/draft').get_json() == stored
    assert owner('GET', url + '/bootstrap').get_json()['draft'] == stored
    sent = owner('POST', url + '/messages', payload={'text': 'half a thought', 'metadata': {'client_message_id': 'two'}}).get_json()
    assert sent['draft_advanced'] and sent['draft']['text'] == '' and sent['draft']['updated_at'] > stored['updated_at']
    assert state(chat)['text'] == ''


def test_a_viewer_gets_no_draft(chat, management_http):  # noqa: F811
    viewer = management_http('viewer')
    with get_cached_sqlite_engine().begin() as conn:
        store.set_draft(conn, chat, 'half a thought')
    assert 'half a thought' not in viewer('GET', f'/api/sessions/{chat}/bootstrap').text
    assert viewer('GET', f'/api/sessions/{chat}/draft').status_code in (403, 404)
    assert viewer('PUT', f'/api/sessions/{chat}/draft', payload={'text': ''}).status_code in (403, 404)
    assert state(chat)['text'] == 'half a thought'
