"""Walk the catch-up routes through the real remote door, not a made-up caller context."""
import time

import pytest

from storage import messages_service, project_access_service
from storage.db import create_sqlite_engine
from tests.test_device_health_consent import install, phones  # noqa: F401
from tests.test_device_relogin import browser, held, sign_in
from tests.test_remote_access_vibe_cloud import _pin_clock
from tests.test_room_sync import _pull, _since, _visible
from tests.test_ui_project_access import REMOTE_ORIGIN, REMOTE_PEER, _get, _intent, _setup_state
from vibe import remote_access, ui_server


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(ui_server, '_auth_rate_limited', lambda: False)
    cfg, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            project_access_service.apply_project_access_intent(conn, {**_intent(ids['project_a'], 'reader@test.invalid'), 'revision': 2})
        yield cfg, ids, engine
    finally:
        engine.dispose()


def _enter(monkeypatch, cfg, role='viewer', *, subject='reader'):
    client = browser()
    answer = sign_in(client, monkeypatch, cfg, subject=subject, role=role)
    assert answer.status_code == 302 and held(client)
    assert _get(client, '/api/session').get_json()['authenticated']
    return client


@pytest.mark.parametrize(('role', 'effective'), [('owner', 'owner'), ('member', 'member'),
                                                 ('editor', 'member'), ('viewer', 'viewer')])
def test_LSYNC_001_003_009_real_login_sees_only_the_current_authorized_words(home, monkeypatch, role, effective):
    """LSYNC-001, LSYNC-003, LSYNC-009: real login sees only the current authorized words."""
    # The manager role is 'member'; 'editor' on an older session also means 'member'.
    cfg, ids, engine = home
    client = _enter(monkeypatch, cfg, role)
    sid, other = ids['session_a'], ids['session_b']
    check = _visible(client, [sid, other], csrf=False)
    assert check.status_code == 403
    before = _pull(client)
    assert before['instance_role'] == effective and before['reader'] == _get(client, '/api/session').get_json()['author_id']
    cursor = before['next_cursor']
    with engine.begin() as conn:
        for room, words in [(sid, 'once readable'), (other, 'words for the second project')]:
            messages_service.append(conn, session_id=room, scope_id=None, platform='avibe', message_type='result',
                                    author='agent', text=words)
            conn.exec_driver_sql('UPDATE agent_sessions SET title=? WHERE id=?', (words, room))
    assert 'once readable' in _since(client, sid, cursor).text
    if effective != 'viewer':
        assert _visible(client, [sid, other]).get_json()['session_ids'] == [sid, other]
        assert 'words for the second project' in _since(client, other, cursor).text
        return
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(conn, {**_intent(ids['project_a'], 'someone@test.invalid'), 'revision': 3})
    missing = _since(client, 'unassigned-id', cursor)
    assert missing.status_code == 404
    for room in [sid, other]:
        denied = _since(client, room, cursor)
        assert denied.status_code == 404 and denied.content == missing.content
    for response in [_get(client, '/api/sync/sessions'), _get(client, '/api/sync/sessions?cursor=' + cursor),
                     _visible(client, [sid, other])]:
        assert response.status_code == 200
        for secret in (sid, other, 'once readable', 'words for the second project'):
            assert secret not in response.text


@pytest.mark.parametrize('refusal', ['signed-out', 'foreign', 'expired'])
def test_LSYNC_006_012_sync_refuses_an_invalidated_login(home, monkeypatch, refusal):
    """LSYNC-006, LSYNC-012: sync refuses an invalidated login."""
    cfg, ids, _ = home
    client = _enter(monkeypatch, cfg)
    before = _pull(client)
    session = remote_access.parse_session_identity(cfg, held(client))
    if refusal == 'signed-out':
        assert remote_access.revoke_browser_session(session)
    elif refusal == 'foreign':
        cfg.remote_access.vibe_cloud.session_secret = 'another-test-home'
        cfg.remote_access.vibe_cloud.instance_id = 'another-instance'
        cfg.save()
    else:
        _pin_clock(monkeypatch, session['exp'] + 1)
    sid = ids['session_a']
    for response in [_get(client, '/api/sync/sessions'), _since(client, sid, before['next_cursor']), _visible(client, [sid])]:
        assert response.status_code in (401, 403)
        assert sid not in response.text


def test_LSYNC_009_phone_link_is_not_its_owners_browser_session(phones, install, monkeypatch):  # noqa: F811
    """LSYNC-009: phone link is not its owners browser session."""
    # An App shows conversations with its WebView cookie. The native link is
    # for device operations, not a second way to read the same person's words.
    _, add = phones
    phone = add('owner', 'linked-reader').enroll()
    client = _enter(monkeypatch, install, 'owner', subject='owner')
    assert _pull(client)['reader'] == _get(client, '/api/session').get_json()['author_id']
    response = browser().get('/api/sync/sessions', base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
                             headers={'Authorization': 'Bearer ' + phone.token})
    assert response.status_code == 401 and 'changes' not in response.get_json()


def test_LSYNC_013_only_real_activity_extends_the_cookie(home, monkeypatch):
    """LSYNC-013: only real activity extends the cookie."""
    cfg, ids, _ = home
    clock = _pin_clock(monkeypatch, int(time.time()))
    client = _enter(monkeypatch, cfg)
    before = _pull(client)
    sid = ids['session_a']
    old = held(client)
    deadline = remote_access.parse_session_identity(cfg, old)['exp']
    clock['now'] += 86401
    assert _get(client, '/api/sync/sessions').status_code == 200
    assert _since(client, sid, before['next_cursor']).status_code == 200
    assert _visible(client, [sid]).status_code == 200
    path = f'/api/sessions/{sid}/messages?tail=1'
    assert client.get(path, base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
                      headers={'X-Avibe-Prefetch': '1'}).status_code == 200
    assert held(client) == old
    assert _get(client, path).status_code == 200
    assert remote_access.parse_session_identity(cfg, held(client))['exp'] > deadline
    clock['now'] = deadline + 1
    assert _get(client, path).status_code == 200
