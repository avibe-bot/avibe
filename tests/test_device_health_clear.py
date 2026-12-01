"""Devices Health admission: direct human, original session, current instance access."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing

import pytest
from sqlalchemy import update

from storage import device_catalog, device_health_registry as registry, mobile_store
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, mobile_store_path
from storage.models import remote_access_authorizations, remote_device_sessions
from tests.test_device_health_cleanup import code_for, pair_health_install, phone
from tests.test_instance_device_registry import ORIGIN, client, install, listing, login, mock_device_access, sign_out  # noqa: F401
from tests.test_mobile_health import upload_payload
from tests.ui_server_test_helpers import csrf_headers
from vibe import authorization, remote_access, ui_server

LOCAL_ORIGIN = 'http://127.0.0.1:5123'
CLEAR = '/api/devices/health/clear'


@pytest.fixture(autouse=True)
def ready_binding(install, monkeypatch):
    pair_health_install(install, monkeypatch)


def seed(install):
    store = MobileStore()
    cookie, viewer, target = phone(install, 'owner-iphone')
    identity, payload = code_for(store, viewer)
    paired = registry.pair(store, payload, identity)
    device = store.authenticate(paired['credential'], identity)
    store.upload(device, upload_payload(names=('steps',)))
    with store.transaction() as conn:
        setup = conn.execute('SELECT id FROM requests WHERE device_id=?', (paired['device_id'],)).fetchone()[0]
    store.cancel_request(setup)
    store.create_request('health.refresh', identity, names=['steps'])
    return store, cookie, target


def counts(store):
    with store.transaction() as conn:
        return tuple(conn.execute(q).fetchone()[0] for q in (
            'SELECT count(*) FROM devices WHERE revoked_at IS NULL', 'SELECT count(*) FROM health_days',
            'SELECT count(*) FROM metric_sync', "SELECT count(*) FROM requests WHERE state IN ('queued','claimed')",
            'SELECT count(*) FROM pairings', "SELECT count(*) FROM accesses WHERE operation='health.revoke' AND caller='devices'",
        ))


def clear(browser, origin=ORIGIN, headers=None):
    return browser.post(CLEAR, base_url=origin, headers=csrf_headers(browser, origin) if headers is None else headers, json={})


def forbidden(*args, **kwargs):
    pytest.fail('request reached a boundary it must not touch')


@pytest.mark.parametrize('role,source', [('viewer', 'email'), ('editor', 'email'), ('member', 'email'),
                                          ('owner', 'email'), ('owner', 'owner')])
def test_current_instance_user_can_erase_but_gains_no_other_device_rights(install, monkeypatch, role, source):
    from core.handlers import mobile_health

    store, owner_cookie, target = seed(install)
    owner = source == 'owner'
    subject = 'owner' if owner else 'grantee'
    calls = mock_device_access(monkeypatch, {subject: (role, source)})
    browser = client(owner_cookie if owner else login(install, subject, role))
    published = []
    monkeypatch.setattr(mobile_store, 'publish_mobile_schedule_changed', lambda: published.append(True))
    if not owner:
        monkeypatch.setattr(mobile_health, 'live_owner', forbidden)
    data = listing(browser)
    assert data['health_history'] is True
    rows = data['mine'] + data['others'] + data['unattributed']
    assert any(f['kind'] == 'health' for r in rows for f in r['functions']) is owner
    assert not data['unlinked_health']
    if role != 'owner':
        assert all(r['account']['subject'] == subject for r in rows) and rows
        assert not data['others'] and not data['unattributed'] and 'unbind' not in data
        assert sign_out(browser, target + '/health/revoke').status_code == 403
    monkeypatch.setattr(mobile_health, 'live_owner', forbidden)  # Even the owner's POST does not ask who owns it.
    response = clear(browser)
    assert response.status_code == 200 and response.get_json() == {'ok': True, 'purged': True}
    assert response.headers['Cache-Control'] == 'no-store' and published == [True]
    assert counts(store) == (0, 0, 0, 0, 0, 1)
    assert calls == [{'sub': subject, 'email': subject + '@test.invalid'}] * 2


def test_fresh_role_downgrade_cannot_project_host_or_other_accounts(install, monkeypatch):
    _, cookie, _ = seed(install)
    login(install, 'other', 'member')
    mock_device_access(monkeypatch, {'owner': ('viewer', 'email')})
    data = listing(client(cookie))
    assert data['health_history'] is True
    assert data['mine'] and all(r['kind'] != 'host' for r in data['mine'])
    assert data['others'] == [] and data['unattributed'] == [] and data['unlinked_health'] == []
    assert all(f['kind'] != 'health' for r in data['mine'] for f in r['functions'])


def test_registry_failure_after_live_downgrade_cannot_restore_ingress_owner(install, monkeypatch):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    _, cookie, _ = seed(install)
    login(install, 'other', 'member')
    browser = client(cookie)
    mock_device_access(monkeypatch, {'owner': ('viewer', 'email')})
    engine = get_cached_sqlite_engine()
    resolve = remote_access.resolve_current_authorization
    proof = []
    failures = []

    def observe_answer(cfg, identity, **kwargs):
        answer = resolve(cfg, identity, **kwargs)
        if kwargs.get('require_live'):
            assert answer.current and answer.payload['vibe_instance_role'] == 'viewer'
            proof.append(True)
        return answer

    def unavailable(conn, cursor, statement, parameters, context, executemany):
        if proof and statement == 'BEGIN IMMEDIATE':
            failures.append(True)
            raise OperationalError(statement, parameters, sqlite3.OperationalError('database is locked'))

    monkeypatch.setattr(remote_access, 'resolve_current_authorization', observe_answer)
    monkeypatch.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
    event.listen(engine, 'before_cursor_execute', unavailable)
    try:
        response = browser.get('/api/devices', base_url=ORIGIN)
    finally:
        event.remove(engine, 'before_cursor_execute', unavailable)
    assert proof == failures == [True]
    assert response.status_code == 403 and response.get_json() == {'error': 'device_access_forbidden'}


def test_targeted_revoke_keeps_history_and_old_owner_is_not_an_erasure_fence(install, monkeypatch):
    store, cookie, target = seed(install)
    owner = client(cookie)
    assert sign_out(owner, target + '/health/revoke').status_code == 200
    assert counts(store)[0] == 0 and counts(store)[1] > 0
    assert listing(owner)['health_history'] is True
    successor = client(login(install, 'successor', 'member'))
    mock_device_access(monkeypatch, {'successor': ('member', 'email')})
    assert clear(successor).status_code == 200
    assert listing(successor)['health_history'] is False


def test_absent_store_reports_false_and_is_not_created(install):
    browser = client(login(install, 'owner', 'owner'))
    assert not mobile_store_path().exists()
    assert listing(browser)['health_history'] is False
    assert clear(browser).get_json() == {'ok': True, 'purged': True}
    assert not mobile_store_path().exists()


def test_loopback_remains_usable_offline(install, monkeypatch):
    from vibe import permissions

    store, _, _ = seed(install)
    monkeypatch.setattr(remote_access, '_device_json_request', forbidden)
    def offline(*_):
        raise permissions.PermissionsError('offline')
    monkeypatch.setattr(permissions, 'get_current_permissions', offline)
    browser = ui_server.app.test_client()
    assert listing(browser, LOCAL_ORIGIN)['health_history'] is True
    assert clear(browser, LOCAL_ORIGIN).status_code == 200
    assert listing(browser, LOCAL_ORIGIN)['health_history'] is False
    assert counts(store) == (0, 0, 0, 0, 0, 1)


@pytest.mark.parametrize('origin', ['remote', 'this-computer'])
def test_owner_list_waits_for_one_issuer_round_trip_not_two(install, monkeypatch, origin):
    """An owner's list asks the issuer twice (remote: the caller's proof and the owner projection;
    at this computer: the owner scope and the Health identity). Asked one after the other, every
    Devices read cost two round trips; they are asked side by side, and both still on this request.
    """
    import threading
    from vibe import permissions

    _, cookie, _ = seed(install)
    out, peak, met, guard = [0], [0], threading.Event(), threading.Lock()

    def round_trip(call):
        def asked(*args, **kwargs):
            with guard:
                out[0] += 1
                peak[0] = max(peak[0], out[0])
                if out[0] == 2:
                    met.set()
            met.wait(1)  # an issuer that takes a while: long enough for the other question to leave
            with guard:
                out[0] -= 1
            return call(*args, **kwargs)
        return asked

    monkeypatch.setattr(remote_access, '_device_json_request', round_trip(remote_access._device_json_request))
    monkeypatch.setattr(permissions, '_get_current_permissions', round_trip(permissions._get_current_permissions))
    data = listing(client(cookie)) if origin == 'remote' else listing(ui_server.app.test_client(), LOCAL_ORIGIN)
    assert peak[0] == 2
    assert any(f['kind'] == 'health' for r in data['mine'] for f in r['functions'])  # both answers were used


@pytest.mark.parametrize('kind,role', [('personal', 'owner'), ('personal', 'member'), ('organization', 'viewer')])
def test_every_remote_action_requires_this_requests_answer_despite_current_cache(install, monkeypatch, kind, role):
    from storage.remote_access_authorization_service import reconcile_instance_binding

    store, _, _ = seed(install)
    install.remote_access.vibe_cloud.instance_kind = kind
    install.save()
    assert reconcile_instance_binding(instance_id=install.remote_access.vibe_cloud.instance_id, instance_kind=kind)['ready']
    browser = client(login(install, 'person', role))
    mock_device_access(monkeypatch, {'person': (role, 'email')})
    assert listing(browser)['health_history'] is True  # Populate recent success, not just login claims.
    before = counts(store)
    calls = []
    def offline(cfg, method, suffix, payload, **kwargs):
        assert (method, suffix) == ('POST', 'authorization-context')
        calls.append(payload['sub'])
        raise OSError('fixture offline')
    monkeypatch.setattr(remote_access, '_device_json_request', offline)
    monkeypatch.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
    assert 'health_history' not in listing(browser)
    assert clear(browser).status_code == 403
    assert calls == ['person', 'person'] and counts(store) == before


@pytest.mark.parametrize('proof', ['offline', 'wrong-subject', 'wrong-email', 'wrong-instance', 'revoked'])
def test_unproven_remote_refusal_is_independent_of_private_database(install, monkeypatch, proof):
    from core import mobile_health_authority

    def cloud(cfg, method, suffix, payload, **kwargs):
        if proof == 'offline':
            raise OSError('offline')
        if proof == 'revoked':
            raise remote_access.BackendRequestError(403, {'error': 'access_denied'})
        from tests.test_remote_access_vibe_cloud import _session_claims
        claims = {**_session_claims(cfg), **payload, 'instance_kind': 'personal'}
        claims[{'wrong-subject': 'sub', 'wrong-email': 'email', 'wrong-instance': 'vibe_instance_id'}[proof]] = 'another'
        return claims

    refusals = []
    for seeded in (False, True):
        if seeded:
            store, _, _ = seed(install)
            before = counts(store)
        # Separate subjects keep the issuer's first denial distinct from already-persisted revocation.
        bros = [client(login(install, f'user-{seeded}-{method}', 'member')) for method in ('get', 'post')]
        with monkeypatch.context() as m:
            m.setattr(remote_access, '_device_json_request', cloud)
            m.setattr(mobile_health_authority, 'require_health_authority', forbidden)
            m.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
            m.setattr(device_catalog, 'mobile_store_path', forbidden)
            response = bros[0].get('/api/devices', base_url=ORIGIN)
            assert 'health_history' not in response.get_json()
            assert response.status_code == (403 if proof == 'revoked' else 200)
            denied = clear(bros[1])
            assert denied.status_code == 403
            refusals.append(denied.content)
        if seeded:
            assert counts(store) == before
        else:
            assert not mobile_store_path().exists()
    assert refusals[0] == refusals[1]


@pytest.mark.parametrize('actor', ['guest', 'invocation', 'delegated', 'delegated-change', 'csrf', 'origin', 'proxy'])
def test_invalid_actor_or_browser_write_cannot_probe_storage(install, monkeypatch, actor):
    refusals = []
    for seeded in (False, True):
        if seeded:
            store, _, _ = seed(install)
            before = counts(store)
        browser = ui_server.app.test_client()
        origin = ORIGIN if actor == 'guest' else LOCAL_ORIGIN
        headers = {'Origin': origin} if actor == 'guest' else csrf_headers(browser, origin)
        extra = {'delegated': {'X-Avibe-Delegated-Caller': '1'}, 'delegated-change': {'X-Vibe-Delegated-Change': '1'},
                 'csrf': {ui_server.CSRF_HEADER_NAME: 'bad'}, 'proxy': {'X-Forwarded-For': '192.0.2.40'}}.get(actor, {})
        if actor == 'origin':
            headers.pop('Origin', None)
        with monkeypatch.context() as m:
            if actor == 'invocation':
                m.setattr(authorization, 'current_invocation_authority', lambda: object())
            m.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
            if actor not in ('csrf', 'origin'):
                assert 'health_history' not in browser.get('/api/devices', base_url=origin, headers=extra).get_json()
            denied = clear(browser, origin, {**headers, **extra})
            assert denied.status_code in (401, 403, 503)
            refusals.append((denied.status_code, denied.content))
        if seeded:
            assert counts(store) == before
    assert refusals[0] == refusals[1]


def test_missing_request_context_fails_before_admission(install, monkeypatch):
    local = ui_server.app.test_client()
    headers = csrf_headers(local, LOCAL_ORIGIN)
    monkeypatch.setattr(ui_server, '_request_authorization_context', lambda: None)
    monkeypatch.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
    assert clear(local, LOCAL_ORIGIN, headers).status_code == 403


@pytest.mark.parametrize('transition', ['logout', 're-pair', 'revoked-record', 'expired-sid', 'other-subject'])
def test_changed_session_or_binding_between_cloud_proof_and_clear(install, monkeypatch, transition):
    from storage import device_registry

    store, cookie, _ = seed(install)
    before = counts(store)
    browser = client(cookie)
    sid = remote_access.parse_session_identity(install, cookie)['browser_session_id']
    resolve = remote_access.resolve_current_authorization

    def resolve_then_change(cfg, identity, **kwargs):
        answer = resolve(cfg, identity, **kwargs)
        if not kwargs.get('require_live'):
            return answer
        assert answer.current
        if transition == 're-pair':
            install.remote_access.vibe_cloud.instance_secret = 'replacement-test-pairing'
            install.save()
        else:
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
                if transition == 'logout':
                    device_registry.revoke_sid(conn, sid, int(time.time()) + 300, int(time.time()))
                elif transition == 'revoked-record':
                    conn.execute(update(remote_access_authorizations).where(remote_access_authorizations.c.id == answer.payload['authorization_ref'])
                                 .values(authorization_state='revoked'))
                else:
                    changes = {'cookie_exp': 0} if transition == 'expired-sid' else {'subject': 'another'}
                    conn.execute(update(remote_device_sessions).where(remote_device_sessions.c.session_id == sid).values(**changes))
        return answer

    monkeypatch.setattr(remote_access, 'resolve_current_authorization', resolve_then_change)
    monkeypatch.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
    assert clear(browser).status_code == 403
    assert counts(store) == before


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_newly_synced_revision_invalidates_live_proof_before_private_io(install, monkeypatch, method):
    from storage import remote_access_authorization_service as grants

    store, cookie, _ = seed(install)
    browser = client(cookie)
    before = counts(store)
    request = remote_access._device_json_request
    resolve = remote_access.resolve_current_authorization
    observations = []

    def issuer(cfg, verb, suffix, payload=None, **kwargs):
        observations.append((verb, suffix))
        if (verb, suffix) == ('GET', 'authorization-revision'):
            return {'authorization_revision': 2}
        return request(cfg, verb, suffix, payload, **kwargs)

    def resolve_then_sync(cfg, identity, **kwargs):
        answer = resolve(cfg, identity, **kwargs)
        if kwargs.get('require_live'):
            assert answer.current and answer.payload['vibe_instance_authorization_revision'] == 1
            assert remote_access.sync_authorization_revision_once(cfg) == {'ok': True, 'authorization_revision': 2}
            row = grants.load_reference_record(reference=answer.payload['authorization_ref'],
                                               instance_id=identity['instance_id'], subject=identity['sub'], now=int(time.time()))
            # Sync advances the instance watermark; the old per-account grant still looks current.
            assert row['authorization_state'] == 'current' and row['claims']['vibe_instance_authorization_revision'] == 1
        return answer

    monkeypatch.setattr(remote_access, '_device_json_request', issuer)
    monkeypatch.setattr(remote_access, 'resolve_current_authorization', resolve_then_sync)
    monkeypatch.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
    response = browser.get('/api/devices', base_url=ORIGIN) if method == 'GET' else clear(browser)
    assert response.status_code == 403 and response.get_json() == {'error': 'remote_access_authorization_changed'}
    assert counts(store) == before
    assert observations == [('POST', 'authorization-context'), ('GET', 'authorization-revision')]


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_device_health_does_not_use_cached_revision_if_another_process_updates_disk(install, monkeypatch, tmp_path, method):
    import subprocess
    import sys

    store, cookie, _ = seed(install)
    before = counts(store)
    browser = client(cookie)
    resolve = remote_access.resolve_current_authorization
    path = remote_access._authorization_revision_state_path()
    assert path.resolve().is_relative_to(tmp_path.resolve())
    read = remote_access.runtime.read_json
    failed_reads = []

    def resolve_then_publish(cfg, identity, **kwargs):
        answer = resolve(cfg, identity, **kwargs)
        if not kwargs.get('require_live'):
            return answer
        assert answer.current and remote_access.current_authorization_revision(cfg) == 1
        # A separate process publishes under the production config lock. It cannot update the
        # request process's cache. Both use only the pytest installation checked above.
        subprocess.run([sys.executable, '-c',
                        'from pathlib import Path\nimport sys\nfrom config.v2_config import V2Config\n'
                        'from vibe import remote_access as ra\n'
                        'assert ra._authorization_revision_state_path() == Path(sys.argv[1])\n'
                        'ra._replace_authorization_revision(V2Config.load(), 2)', str(path)], check=True, timeout=20)
        assert read(path)['authorization_revision'] == 2
        assert remote_access._AUTHORIZATION_REVISION_CACHE.revision == 1

        def read_with_one_fault(file):
            if file == path and not failed_reads:
                failed_reads.append(file)
                raise OSError('fixture watermark read unavailable')
            return read(file)
        monkeypatch.setattr(remote_access.runtime, 'read_json', read_with_one_fault)
        return answer

    monkeypatch.setattr(remote_access, 'resolve_current_authorization', resolve_then_publish)
    monkeypatch.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
    response = browser.get('/api/devices', base_url=ORIGIN) if method == 'GET' else clear(browser)
    assert failed_reads == [path]
    assert response.status_code == 403 and response.get_json() == {'error': 'remote_access_authorization_changed'}
    assert 'health_history' not in response.get_json() and counts(store) == before


def test_registry_writer_is_excluded_during_revoke_but_not_cloud_or_notification(install, monkeypatch):
    from config.paths import get_sqlite_state_path

    store, cookie, _ = seed(install)
    original = MobileStore.revoke
    request = remote_access._device_json_request
    ordering = []
    def begin_signout():
        with closing(sqlite3.connect(get_sqlite_state_path(), timeout=0)) as conn:
            conn.execute('BEGIN IMMEDIATE')
    def issuer(*args, **kwargs):
        begin_signout()
        ordering.append('unlocked proof')
        return request(*args, **kwargs)
    def revoke(store, **kwargs):
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            begin_signout()
        ordering.append('guarded revoke')
        return original(store, **kwargs)
    def notify():
        begin_signout()
        ordering.append('unlocked notification')
    monkeypatch.setattr(remote_access, '_device_json_request', issuer)
    monkeypatch.setattr(MobileStore, 'revoke', revoke)
    monkeypatch.setattr(mobile_store, 'publish_mobile_schedule_changed', notify)
    assert clear(client(cookie)).status_code == 200
    assert ordering == ['unlocked proof', 'guarded revoke', 'unlocked notification'] and not counts(store)[1]


def test_history_probe_is_read_only(install):
    path = mobile_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE health_days (day TEXT)')
        conn.execute("INSERT INTO health_days VALUES ('2026-01-01')")
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        assert mobile_store.has_health_history() is True
        assert conn.execute('SELECT name FROM sqlite_master').fetchall() == [('health_days',)]
        conn.rollback()
        conn.execute('BEGIN EXCLUSIVE')
        assert mobile_store.has_health_history() is None


@pytest.mark.parametrize('via', ['loopback', 'remote-member'])
def test_unreadable_store_is_unknown_not_absent_and_does_not_break_catalog(install, monkeypatch, via):
    path = mobile_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'not a sqlite database')
    browser, origin = ui_server.app.test_client(), LOCAL_ORIGIN
    if via == 'remote-member':
        mock_device_access(monkeypatch, {'person': ('viewer', 'email')})
        browser, origin = client(login(install, 'person', 'viewer')), ORIGIN
    data = listing(browser, origin)
    assert data['mine'] and data['health_history'] is None
    response = clear(browser, origin)
    assert response.status_code == 503 and response.get_json() == {'error': 'private_storage_unavailable'}
    assert path.read_bytes() == b'not a sqlite database'
