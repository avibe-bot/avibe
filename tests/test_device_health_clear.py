"""Devices Health admission: direct human, original session, current instance access."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

import pytest
from sqlalchemy import update

from storage import device_catalog, device_health_registry as registry, mobile_store
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, mobile_store_path
from storage.models import remote_access_authorizations, remote_device_sessions
from tests.fixtures.device_serving_origin import serving_paired_origin
from tests.test_device_health_cleanup import code_for, pair_health_install, phone, swept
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


@pytest.fixture
def moved_clear_seed(install, tagged_device_seed, prepare_moved_device):
    def prepare(phase='clear-enrollment'):
        assert phase in ('clear-enrollment', 'audited-enrollment')
        released = tagged_device_seed(phase)
        identity = json.loads((released.parent / 'phone.json').read_text())
        source = prepare_moved_device(phase, configure=lambda: install)
        store = source.mobile_store()
        cookie, target = identity['cookie'], identity['target']
        sid = remote_access.parse_session_identity(install, cookie)['browser_session_id']
        with get_cached_sqlite_engine().connect() as db:
            assert db.scalar(remote_device_sessions.select().with_only_columns(remote_device_sessions.c.device_id)
                             .where(remote_device_sessions.c.session_id == sid)) == target
        return store, cookie, target

    return prepare


def remember_owner(install, *, seconds_ago=0):
    """An issuer answer from before, as every instance that was ever read live has on disk."""
    import json
    from tests.test_permissions import _projection
    from vibe import permissions
    instance = install.remote_access.vibe_cloud.instance_id
    projection = _projection(instance)
    projection['access']['owner'] = {'email': 'owner@test.invalid', 'role': 'owner', 'user_id': 'owner'}
    permissions._cache_projection(instance, projection)
    if seconds_ago:
        path = permissions._cache_path()
        envelope = json.loads(path.read_text(encoding='utf-8'))
        envelope['cached_at'] -= seconds_ago
        path.write_text(json.dumps(envelope), encoding='utf-8')


def issuer_calls(monkeypatch):
    """Every way a Devices request reaches the issuer, recorded and still answered."""
    from core.handlers import mobile_health
    from vibe import permissions
    asked = []

    def recorded(name, call):
        def run(*args, **kwargs):
            asked.append(name)
            return call(*args, **kwargs)
        return run

    monkeypatch.setattr(remote_access, '_device_json_request', recorded('authorization-context', remote_access._device_json_request))
    monkeypatch.setattr(permissions, '_get_current_permissions', recorded('permissions', permissions._get_current_permissions))
    monkeypatch.setattr(mobile_health, 'live_owner', recorded('owner', mobile_health.live_owner))
    return asked


def grant_rows():
    with get_cached_sqlite_engine().connect() as conn:
        return [tuple(row) for row in conn.execute(remote_access_authorizations.select().order_by(remote_access_authorizations.c.id))]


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
def test_only_the_owner_can_erase(install, monkeypatch, role, source, moved_clear_seed):
    """Not a member or a viewer, and not an administrator put there: one clear takes the whole Avibe's Health."""
    from core.handlers import device_health_transaction, mobile_health

    store, owner_cookie, target = moved_clear_seed()
    owner = source == 'owner'
    subject = 'owner' if owner else 'grantee'
    calls = mock_device_access(monkeypatch, {subject: (role, source)})
    browser = client(owner_cookie if owner else login(install, subject, role))
    published = []
    monkeypatch.setattr(device_health_transaction, 'changed', lambda: published.append(True))
    swept(store)
    with serving_paired_origin(monkeypatch, install):
        monkeypatch.setattr(mobile_health, 'live_owner', forbidden)  # The list never asks who owns the instance.
        grants = grant_rows()
        data = listing(browser)
        assert calls == [] and grant_rows() == grants
        assert data['health_history'] is owner
        rows = data['mine'] + data['others'] + data['unattributed']
        assert any(f['kind'] == 'health' for r in rows for f in r['functions']) is owner
        assert not data['unlinked_health']
        if role != 'owner':
            assert all(r['account']['subject'] == subject for r in rows) and rows
            assert not data['others'] and not data['unattributed'] and 'unbind' not in data
            assert sign_out(browser, target + '/health/revoke').status_code == 403
        before = counts(store)
        response = clear(browser)  # Even the owner's POST does not ask who owns it.
        if not owner:
            assert response.status_code == 403 and counts(store) == before and published == []
            # Below the owner's role the door is shut before anybody is asked; above it the live answer decides.
            assert calls == ([{'sub': subject, 'email': subject + '@test.invalid'}] if role == 'owner' else [])
            return
        assert response.status_code == 200 and response.get_json() == {'ok': True, 'purged': True}
        assert response.headers['Cache-Control'] == 'no-store' and published == [True]
        assert counts(store) == (0, 0, 0, 0, 0, 1)
        assert calls == [{'sub': subject, 'email': subject + '@test.invalid'}]  # the clear's own proof


def test_targeted_revoke_keeps_history_and_old_owner_is_not_an_erasure_fence(install, monkeypatch, moved_clear_seed):
    store, cookie, target = moved_clear_seed()
    swept(store)  # Establish the original owner before asking for targeted withdrawal.
    with serving_paired_origin(monkeypatch, install):
        owner = client(cookie)
        assert sign_out(owner, target + '/health/revoke').status_code == 200
        assert counts(store)[0] == 0 and counts(store)[1] > 0
        assert listing(owner)['health_history'] is True
        successor = client(login(install, 'successor', 'owner'))
        mock_device_access(monkeypatch, {'successor': ('owner', 'owner')})
        assert clear(successor).status_code == 200
        assert counts(store)[1] == 0


def test_absent_store_reports_false_and_is_not_created(install, monkeypatch, tmp_path):
    from tests.fixtures.device_fresh_paired import started_pair

    browser = client(login(install, 'owner', 'owner'))
    assert not mobile_store_path().exists()
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        assert source.private is None and source.existing_store() is None
    with serving_paired_origin(monkeypatch, install):
        assert listing(browser)['health_history'] is False
        assert clear(browser).get_json() == {'ok': True, 'purged': True}
        assert source.existing_store() is None
        assert not mobile_store_path().with_name('device-v1.sqlite3').exists()


@pytest.mark.parametrize('observed', [False, True], ids=['owner-unknown', 'owner-remembered'])
def test_loopback_remains_usable_offline(install, monkeypatch, moved_clear_seed, observed):
    from vibe import permissions

    store, _, _ = moved_clear_seed()
    with serving_paired_origin(monkeypatch, install):
        monkeypatch.setattr(remote_access, '_device_json_request', forbidden)
        def offline(*_):
            raise permissions.PermissionsError('offline')
        monkeypatch.setattr(permissions, 'get_current_permissions', offline)
        if observed:
            remember_owner(install)
        browser = ui_server.app.test_client()
        assert counts(store)[1] > 0
        grants = grant_rows()
        assert listing(browser, LOCAL_ORIGIN)['health_history'] is observed
        assert grant_rows() == grants
        assert clear(browser, LOCAL_ORIGIN).status_code == 200
        assert listing(browser, LOCAL_ORIGIN)['health_history'] is False
        assert counts(store) == (0, 0, 0, 0, 0, 1)


@pytest.mark.parametrize('read', ['/api/devices', '/api/devices/activity'])
@pytest.mark.parametrize('who', ['owner', 'member', 'this-computer'])
def test_a_devices_read_asks_the_issuer_nothing_and_writes_no_grant(install, monkeypatch, who, read, moved_clear_seed):
    """The device list and its activity are reads like any other: the admitted session decides.

    In 3.2.10 every list read by a signed-in user asked the issuer again and re-stamped the
    account's grant row, which ended that account's other streams and took 2-3 s."""
    store, cookie, _ = moved_clear_seed()
    swept(store)
    remember_owner(install)
    with serving_paired_origin(monkeypatch, install):
        browser = {'owner': lambda: client(cookie), 'member': lambda: client(login(install, 'member', 'member')),
                   'this-computer': ui_server.app.test_client}[who]()
        origin = LOCAL_ORIGIN if who == 'this-computer' else ORIGIN
        grants, asked = grant_rows(), issuer_calls(monkeypatch)

        response = browser.get(read, base_url=origin)
        assert response.status_code == 200, response.get_json()
        assert asked == [] and grant_rows() == grants
        if read == '/api/devices':
            data = response.get_json()
            rows = data['mine'] + data['others'] + data['unattributed']
            assert data['health_history'] is (who != 'member')
            # The owner still sees the Health link on the phone it belongs to; nobody else does.
            assert any(f['kind'] == 'health' for r in rows for f in r['functions']) is (who != 'member')
            assert (data['device_clear_action'] is None) is (who == 'member')


@pytest.mark.parametrize('told', ['a moment ago', 'ten minutes ago', 'never'])
def test_what_health_was_read_for_is_listed_only_on_a_recent_issuer_answer(install, monkeypatch, told, moved_clear_seed):
    """The activity read asks nothing, so the entries that say what the owner's Health data was
    read for ride on the issuer's own last word about the owner: listed while that is recent
    (the service renews it every minute while a phone is linked), left out when it is not."""
    store, cookie, _ = moved_clear_seed()
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='synthetic-agent')
    if told != 'never':
        remember_owner(install, seconds_ago=0 if told == 'a moment ago' else 600)
    asked = issuer_calls(monkeypatch)
    kinds = [item['kind'] for item in client(cookie).get('/api/devices/activity', base_url=ORIGIN).get_json()['items']]
    assert asked == []
    assert ('healthRead' in kinds) is (told == 'a moment ago')
    assert 'signedIn' in kinds  # the ordinary activity is listed either way


def test_this_computer_does_not_ask_the_issuer_on_its_first_device_list(install, monkeypatch, moved_clear_seed):
    moved_clear_seed()
    grants, asked = grant_rows(), issuer_calls(monkeypatch)
    listing(ui_server.app.test_client(), LOCAL_ORIGIN)
    assert asked == [] and grant_rows() == grants


@pytest.mark.parametrize('lapse', ['revoked', 'offline', 'another-owner'])
@pytest.mark.parametrize('route', ['clear', 'health', 'health-reads', 'health-revoke'])
def test_health_data_and_its_removal_still_ask_the_issuer_on_the_request(install, monkeypatch, route, lapse, moved_clear_seed):
    """The session still says owner; the issuer no longer does. What reads or removes Health data
    asks on the request and is refused. The list above is not such a route.

    Clear asks for the caller's current authorization. Detail, audit and revoke
    also request the owner projection. A revoked caller is denied before that
    projection can authorize access to the paired store."""
    from threading import Event
    from vibe import permissions

    store, cookie, target = moved_clear_seed()
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='synthetic-agent')  # there is a Health read to leak
    remember_owner(install)
    browser, before, asked = client(cookie), counts(store), []
    projection_requested = Event()

    def lapsed_proof(cfg, method, suffix, payload=None, **kwargs):
        asked.append(suffix)
        if lapse == 'offline':
            raise OSError('offline')
        raise remote_access.BackendRequestError(403, {'error': 'access_denied'})

    def lapsed_projection(cfg):
        asked.append('permissions')
        projection_requested.set()
        if lapse == 'offline':
            raise permissions.PermissionsUnavailableError('offline')
        from types import SimpleNamespace
        return SimpleNamespace(source='live', projection={
            'instance': {'id': cfg.remote_access.vibe_cloud.instance_id},
            'access': {'owner': {'user_id': 'another', 'email': 'another@test.invalid'}}})

    monkeypatch.setattr(remote_access, '_device_json_request', lapsed_proof)
    monkeypatch.setattr(permissions, '_get_current_permissions', lapsed_projection)
    response = {
        'clear': lambda: clear(browser),
        'health': lambda: browser.get(f'/api/devices/{target}/health', base_url=ORIGIN),
        'health-reads': lambda: browser.get(f'/api/devices/{target}/health/reads', base_url=ORIGIN),
        'health-revoke': lambda: sign_out(browser, target + '/health/revoke'),
    }[route]()
    # Asked on this request, and what comes back holds no Health data and changed nothing.
    if route != 'clear':
        # The two issuer requests run concurrently; a refusal need not join the owner lookup.
        assert projection_requested.wait(5)
    assert sorted(asked) == (['authorization-context'] if route == 'clear' else ['authorization-context', 'permissions'])
    body = response.get_json()
    # Both non-offline inputs deny the caller's authorization request, irrespective
    # of whom the independent projection names. Transport failure is not revocation.
    code = 'device_access_forbidden' if lapse == 'offline' else 'remote_access_revoked'
    assert response.status_code == 403 and body == {'error': code}
    assert counts(store) == before


@pytest.mark.parametrize('kind,role', [('personal', 'owner'), ('personal', 'member'), ('organization', 'viewer')])
def test_every_remote_action_requires_this_requests_answer_despite_current_cache(install, monkeypatch, kind, role, moved_clear_seed):
    from storage.remote_access_authorization_service import reconcile_instance_binding

    store, _, _ = moved_clear_seed()
    install.remote_access.vibe_cloud.instance_kind = kind
    install.save()
    assert reconcile_instance_binding(instance_id=install.remote_access.vibe_cloud.instance_id, instance_kind=kind)['ready']
    cookie = login(install, 'person', role)
    browser = client(cookie)
    mock_device_access(monkeypatch, {'person': (role, 'email')})
    identity = remote_access.parse_session_identity(install, cookie)
    # Populate a recent success, not just login claims.
    assert remote_access.resolve_current_authorization(install, identity, require_live=True).current
    before = counts(store)
    calls = []
    def offline(cfg, method, suffix, payload, **kwargs):
        assert (method, suffix) == ('POST', 'authorization-context')
        calls.append(payload['sub'])
        raise OSError('fixture offline')
    monkeypatch.setattr(remote_access, '_device_json_request', offline)
    monkeypatch.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
    assert clear(browser).status_code == 403
    assert calls == (['person'] if role == 'owner' else []) and counts(store) == before


@pytest.mark.parametrize('proof', ['offline', 'wrong-subject', 'wrong-email', 'wrong-instance', 'revoked'])
def test_unproven_remote_refusal_is_independent_of_private_database(install, monkeypatch, proof, moved_clear_seed):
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
            store, _, _ = moved_clear_seed()
            before = counts(store)
        # Separate subjects keep the issuer's first denial distinct from already-persisted revocation.
        browser = client(login(install, f'user-{seeded}', 'owner'))
        with monkeypatch.context() as m:
            m.setattr(remote_access, '_device_json_request', cloud)
            m.setattr(mobile_health_authority, 'require_health_authority', forbidden)
            m.setattr(mobile_store, 'existing_mobile_store_path', forbidden)
            m.setattr(device_catalog, 'mobile_store_path', forbidden)
            denied = clear(browser)
            assert denied.status_code == 403
            refusals.append(denied.content)
        if seeded:
            assert counts(store) == before
        else:
            assert not mobile_store_path().exists()
    assert refusals[0] == refusals[1]


@pytest.mark.parametrize('actor', ['guest', 'invocation', 'delegated', 'delegated-change', 'csrf', 'origin', 'proxy'])
def test_invalid_actor_or_browser_write_cannot_probe_storage(install, monkeypatch, actor, moved_clear_seed):
    refusals = []
    for seeded in (False, True):
        if seeded:
            store, _, _ = moved_clear_seed()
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
def test_changed_session_or_binding_between_cloud_proof_and_clear(install, monkeypatch, transition, moved_clear_seed):
    from storage import device_registry

    store, cookie, _ = moved_clear_seed()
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
    response = clear(browser)
    assert response.status_code == 403
    if transition == 're-pair':
        assert response.get_json() == {'error': 'remote_access_authorization_changed'}
    assert counts(store) == before


def test_newly_synced_revision_invalidates_live_proof_before_private_io(install, monkeypatch, moved_clear_seed):
    from storage import remote_access_authorization_service as grants

    store, cookie, _ = moved_clear_seed()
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
    response = clear(browser)
    assert response.status_code == 403 and response.get_json() == {'error': 'remote_access_authorization_changed'}
    assert counts(store) == before
    assert observations == [('POST', 'authorization-context'), ('GET', 'authorization-revision')]


def test_device_health_does_not_use_cached_revision_if_another_process_updates_disk(install, monkeypatch, tmp_path, moved_clear_seed):
    import subprocess
    import sys

    store, cookie, _ = moved_clear_seed()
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
    response = clear(browser)
    assert failed_reads == [path]
    assert response.status_code == 403 and response.get_json() == {'error': 'remote_access_authorization_changed'}
    assert 'health_history' not in response.get_json() and counts(store) == before


def test_registry_writer_is_excluded_during_revoke_but_not_cloud_or_notification(install, monkeypatch, moved_clear_seed):
    from config.paths import get_sqlite_state_path
    from core.handlers import device_health_transaction

    store, cookie, _ = moved_clear_seed()
    original = MobileStore.revoke_locked
    request = remote_access._device_json_request
    ordering = []
    def begin_signout():
        with closing(sqlite3.connect(get_sqlite_state_path(), timeout=0)) as conn:
            conn.execute('BEGIN IMMEDIATE')
    def issuer(*args, **kwargs):
        begin_signout()
        ordering.append('unlocked proof')
        return request(*args, **kwargs)
    def revoke(store, conn, **kwargs):
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            begin_signout()
        ordering.append('guarded revoke')
        return original(store, conn, **kwargs)
    def notify():
        begin_signout()
        ordering.append('unlocked notification')
    with serving_paired_origin(monkeypatch, install):
        monkeypatch.setattr(remote_access, '_device_json_request', issuer)
        monkeypatch.setattr(MobileStore, 'revoke_locked', revoke)
        monkeypatch.setattr(device_health_transaction, 'changed', notify)
        assert clear(client(cookie)).status_code == 200
        assert ordering == ['unlocked proof', 'guarded revoke', 'unlocked notification'] and not counts(store)[1]


@pytest.mark.parametrize('via', ['loopback', 'remote-owner'])
def test_unreadable_store_is_unknown_not_absent_and_does_not_break_catalog(install, monkeypatch, via):
    path = mobile_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'not a sqlite database')
    browser, origin = ui_server.app.test_client(), LOCAL_ORIGIN
    if via == 'remote-owner':
        mock_device_access(monkeypatch, {'person': ('owner', 'owner')})
        browser, origin = client(login(install, 'person', 'owner')), ORIGIN
    data = listing(browser, origin)
    assert data['mine'] and data['health_history'] is None
    response = clear(browser, origin)
    assert response.status_code == 503 and response.get_json() == {'error': 'private_storage_unavailable'}
    assert path.read_bytes() == b'not a sqlite database'
