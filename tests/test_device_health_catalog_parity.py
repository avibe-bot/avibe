"""Focused catalogue controls: lookup ordering off, optional Health projection on."""
import json
import sqlite3
import time
from pathlib import Path
from contextlib import contextmanager

import pytest

from core import device_channel_release
from core.handlers import mobile_health
from storage import device_activity, device_activity_feed as feed, device_cutover as cut
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_device_cutover import main_seal, service, verified  # noqa: F401
from tests.test_device_health_cleanup import pair_health_install, phone, code_for
from tests.test_instance_device_registry import install, client, ORIGIN  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server


def assert_route_calls(route, local, calls):
    """Compare the candidate to recorded master data; no master checkout needed."""
    baseline = json.loads((Path(__file__).parent / 'fixtures/device_issuer_call_baseline.json').read_text())
    delta = baseline['intentional delta to zero (Amendment 18)']
    assert set(delta) == {'GET /api/devices', 'GET /api/devices/activity', 'Health status'}
    before = (delta if route in delta else baseline["parity with master's switched code"])[route]
    assert isinstance(before, list), (route, 'no measured baseline')
    expected = [0, 0] if route in delta else before[int(local)]
    # 'owner' is a call to a local helper; its permissions request is the issuer call.
    assert set(calls) <= {'owner', *baseline['call_order']}
    assert [calls.count(kind) for kind in baseline['call_order']] == expected, (route, local, calls, before)


def test_off_unmatched_activity_never_constructs_private_store(install,monkeypatch):
    assert not device_channel_release.SHIPS_V1
    pair_health_install(install,monkeypatch)
    cookie,_,_ = phone(install,'signed')
    assert MobileStore().path.is_file()
    monkeypatch.setattr(feed,'MobileStore',lambda *a,**kw:pytest.fail('private constructor for unmatched feed'))
    response = client(cookie).get('/api/devices/activity?device_id=no-such-device',base_url=ORIGIN)
    assert response.status_code == 200 and response.get_json()['items'] == []


@pytest.mark.parametrize('valid',[False,True])
def test_off_put_observes_scope_then_identity_even_on_invalid_input(install,monkeypatch,valid):
    assert not device_channel_release.SHIPS_V1
    pair_health_install(install,monkeypatch)
    cookie,_,did = phone(install,'signed')
    browser = client(cookie)
    seen = []
    def observe(name, fn):
        def wrapped(*a,**kw):
            seen.append(name)
            return fn(*a,**kw)
        return wrapped
    for name in ('_device_owner_scope','_device_health_identity'):
        monkeypatch.setattr(ui_server,name,observe(name,getattr(ui_server,name)))
    response = browser.put(f'/api/devices/{did}/schedule',base_url=ORIGIN,headers=csrf_headers(browser,ORIGIN),
                           json={'on': False} if valid else {'on':1})
    assert response.status_code == (200 if valid else 400)
    assert seen == ['_device_owner_scope','_device_health_identity']


@pytest.mark.parametrize('failure',['offline','email-only','private'])
def test_optional_health_never_hides_an_admitted_activity_event(install, request, monkeypatch, failure):
    from storage import device_health_registry as registry
    pair_health_install(install,monkeypatch)
    _,viewer,did = phone(install,'signed')
    store = MobileStore()
    identity,payload = code_for(store,viewer)
    assert registry.pair(store,payload,identity)['device_id']
    with get_cached_sqlite_engine().begin() as reg:
        device_activity.record(reg,kind='remoteAccessOn',binding=viewer[0],subject=viewer[1],device=did,now=int(time.time()))
    with request.getfixturevalue('service'):
        main_seal(); verified()
        monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
        guard_released_calls(monkeypatch)
        if failure == 'offline':
            def missing(*_):
                raise mobile_health.LiveOwnerUnavailable()
            monkeypatch.setattr(mobile_health,'live_owner',missing)
        elif failure == 'email-only':
            monkeypatch.setattr(mobile_health,'live_owner',lambda *_:{'id':identity['id'],'owner':identity['owner'],'owner_subject':None})
        else:
            def missing(*_):
                raise sqlite3.OperationalError('private snapshot unavailable')
            monkeypatch.setattr(cut.SealedSource,'existing_store',missing)
        local, origin = ui_server.app.test_client(),'http://127.0.0.1:5123'
        response = local.get('/api/devices/activity',base_url=origin)
        assert response.status_code == 200
        events = response.get_json()['items']
        assert any(r['kind']=='remoteAccessOn' and r['device_id']==did for r in events)
        assert not any(r['kind']=='healthRead' for r in events)
        assert local.get(f'/api/devices/{did}/health/reads',base_url=origin).status_code in (403,503)
        @contextmanager
        def denied(*_,**__):
            from storage.device_functions import DeviceError
            raise DeviceError('device_access_forbidden',403)
            yield
        monkeypatch.setattr(ui_server,'_paired_device_read',denied)
        assert local.get('/api/devices/activity',base_url=origin).status_code == 403


@pytest.mark.parametrize('layout', ['original', 'absent', 'foreign', 'generation-name', 'named-in-main', 'read-error'])
def test_general_activity_keeps_main_events_and_types_unavailable_audits(install, request, monkeypatch, layout):
    from tests.test_device_health_clear import seed, remember_owner, issuer_calls, grant_rows
    from tests.test_device_health_cleanup import swept
    pair_health_install(install, monkeypatch)
    store, cookie, device_id = seed(install)
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='synthetic-agent')
    remember_owner(install)
    with request.getfixturevalue('service'):
        main_seal(); verified()
        monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
        guard_released_calls(monkeypatch)
        path = store.path
        if layout not in ('original', 'read-error'):
            target = path.with_name('device-' + 'a'*32 + '.sqlite3')
            path.rename(target)
            if layout == 'foreign':
                path.write_bytes(b'foreign; do not open')
            if layout == 'named-in-main':
                with get_cached_sqlite_engine().begin() as reg:
                    reg.exec_driver_sql('INSERT INTO state_meta VALUES (?,?,?)',
                                        ('fixture.untrusted.private_filename', '"'+target.name+'"', '0'))
        opened = []
        reader = cut.SealedMobileStore.open_reader
        def read_only(store, timeout):
            assert layout in ('original','read-error')
            opened.append(store.path)
            if layout == 'read-error':
                raise sqlite3.OperationalError('fixture private read failed')
            return reader(store, timeout)
        monkeypatch.setattr(cut.SealedMobileStore, 'open_reader', read_only)
        monkeypatch.setattr(cut.SealedMobileStore, 'transaction', lambda *a, **kw: pytest.fail('used writer-capable private handle'))
        monkeypatch.setattr(feed, 'MobileStore', lambda *a, **kw: pytest.fail('released fallback'))
        before, asked = grant_rows(), issuer_calls(monkeypatch)
        reply = client(cookie).get('/api/devices/activity', base_url=ORIGIN)
        assert reply.status_code == 200, reply.text
        data = reply.get_json()
        assert asked == [] and grant_rows() == before
        kinds = [row['kind'] for row in data['items']]
        assert 'signedIn' in kinds
        if layout == 'original':
            assert 'healthRead' in kinds and 'health_activity' not in data and opened == [path]
        else:
            assert 'healthRead' not in kinds and data['health_activity'] == 'unavailable'
            assert opened == ([path] if layout == 'read-error' else [])

        # Listing the phone uses the same admitted main even if the optional
        # Health read fails. An unknown history must not look like no history.
        from storage import mobile_store
        monkeypatch.setattr(mobile_store, 'has_health_history', lambda: pytest.fail('released history probe'))
        opened.clear()
        listing = client(cookie).get('/api/devices', base_url=ORIGIN)
        assert listing.status_code == 200, listing.text
        catalog = listing.get_json()
        assert device_id in {row['id'] for row in catalog['mine']}
        assert asked == [] and grant_rows() == before
        if layout == 'original':
            assert catalog['health_history'] is True and set(opened) == {path}
        else:
            assert catalog['health_history'] is None
            assert opened == ([path] if layout == 'read-error' else [])


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('bulk', [False, True], ids=['single', 'others'])
@pytest.mark.parametrize('available', [True, False], ids=['verified-private', 'private-unavailable'])
def test_signed_offline_signout_commits_main_independently_of_health(install, tmp_path, monkeypatch, bulk, available):
    from contextlib import closing
    from sqlalchemy import select
    from storage.models import device_health_links, remote_device_sessions, state_meta
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_clear import seed, grant_rows
    from tests.test_device_health_cleanup import swept
    from tests.test_instance_device_registry import login, sign_out
    from vibe import permissions, remote_access

    pair_health_install(install, monkeypatch)
    store, target_cookie, target = seed(install)
    swept(store)
    caller_cookie = login(install, 'owner', 'owner', installation='keeper-phone')
    caller = client(caller_cookie)
    def sid(cookie):
        return remote_access.parse_session_identity(install, cookie)['browser_session_id']
    target_sid, keeper_sid = sid(target_cookie), sid(caller_cookie)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        guard_released_calls(monkeypatch)
        def health_state():
            with closing(source.mobile_store().open_reader(5)) as db:
                mid, revoked = db.execute('SELECT id,revoked_at FROM devices').fetchone()
                days = tuple(db.execute('SELECT device_id,metric,day,item FROM health_days ORDER BY 1,2,3'))
                return mid, revoked, days
        mid, revoked, days = health_state()
        assert revoked is None and days
        root = store.path.parent
        if not available:
            root.rename(root.with_name(root.name + '-held'))
        calls = []
        def offline(*args, **kwargs):
            calls.append('issuer')
            raise OSError('issuer unavailable')
        monkeypatch.setattr(remote_access, '_device_json_request', offline)
        monkeypatch.setattr(permissions, '_get_current_permissions', offline)
        before = grant_rows()
        reply = sign_out(caller, 'sign-out-others' if bulk else target + '/sign-out')
        assert reply.status_code == 200, reply.text
        answer = reply.get_json()
        assert answer['revoked_sessions'] == 1 and not calls and grant_rows() == before
        with get_cached_sqlite_engine().connect() as reg:
            sessions = remote_device_sessions.c
            assert reg.scalar(select(sessions.session_id).where(sessions.session_id == keeper_sid)) == keeper_sid
            assert reg.scalar(select(sessions.session_id).where(sessions.session_id == target_sid)) is None
            assert reg.scalar(select(state_meta.c.key).where(state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + target_sid))
            pending = reg.scalar(select(device_health_links.c.cleanup_pending).where(device_health_links.c.mobile_id == mid))
        if available:
            assert 'health_cleanup_pending' not in answer and pending is None
            same_mid, ended, remaining = health_state()
            assert same_mid == mid and ended and remaining == days
        else:
            assert answer['health_cleanup_pending'] is True and pending == 1 and not root.exists()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('missing', [False, True], ids=['intact', 'private-generation-absent'])
@pytest.mark.parametrize('local', [False, True], ids=['signed', 'loopback'])
def test_main_settings_survive_private_loss_without_creating_health(install, tmp_path, monkeypatch, missing, local):
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_clear import issuer_calls, seed
    from storage import device_catalog
    from storage.models import device_function_settings as prefs
    from sqlalchemy import select
    pair_health_install(install, monkeypatch)
    store, cookie, did = seed(install)
    browser = client(cookie)
    payload = {'device_id':'fixture-notification', 'subscription':{'endpoint':'https://example.invalid/unused',
                                                                  'keys':{'auth':'test','p256dh':'test'}}}
    assert browser.post('/api/web-push/subscriptions', json=payload, base_url=ORIGIN,
                        headers=csrf_headers(browser, ORIGIN)).status_code == 200
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        assert source.private == store.path
        root = store.path.parent
        if missing:
            root.rename(root.with_name(root.name + '-removed'))
        def forbidden(*args, **kwargs):
            pytest.fail('ordinary settings consulted Health storage')
        monkeypatch.setattr(device_catalog, 'MobileStore', forbidden)
        monkeypatch.setattr(device_catalog, 'mobile_store_path', forbidden)
        monkeypatch.setattr(cut.SealedSource, 'existing_store', forbidden)
        origin = 'http://127.0.0.1:5123' if local else ORIGIN
        actor = ui_server.app.test_client() if local else browser
        asked = issuer_calls(monkeypatch)
        for on in (False, True):
            for kind in ('notifications', 'schedule'):
                asked.clear()
                reply = actor.put(f'/api/devices/{did}/{kind}', json={'on':on}, base_url=origin,
                                  headers=csrf_headers(actor, origin))
                assert_route_calls('PUT /api/devices/<id>/' + kind, local, asked)
                assert reply.status_code == 200, reply.text
                assert reply.get_json()['function'] == {'kind':kind, 'on':on, 'can_change':True}
            with get_cached_sqlite_engine().connect() as reg:
                assert reg.execute(select(prefs.c.notifications_on, prefs.c.schedule_on).where(
                    prefs.c.device_id == did, prefs.c.subject == 'owner')).one() == (int(on), int(on))
            if missing:
                assert not root.exists()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('operation', ['clear', 'revoke', 'unlinked-revoke'])
@pytest.mark.parametrize('actor', ['signed', 'loopback', 'revoked-signed'])
def test_removal_checks_caller_before_changing_paired_health(install, tmp_path, monkeypatch, operation, actor):
    from storage import device_health_retirement as retire
    from storage.models import remote_device_sessions as sessions
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_clear import seed, clear, remember_owner, issuer_calls
    from tests.test_device_health_cleanup import swept
    from tests.test_instance_device_registry import login, mock_device_access, sign_out
    from vibe import remote_access

    pair_health_install(install, monkeypatch)
    store, cookie, did = seed(install)
    swept(store)
    remember_owner(install)
    with store.transaction(read_only=True) as db:
        mid, = db.execute('SELECT id FROM devices WHERE revoked_at IS NULL').fetchone()
    if operation == 'unlinked-revoke':
        old_sid = remote_access.parse_session_identity(install, cookie)['browser_session_id']
        with get_cached_sqlite_engine().begin() as reg:
            reg.execute(sessions.update().where(sessions.c.session_id == old_sid).values(cookie_exp=int(time.time()) - 1))
        cookie = login(install, 'owner', 'owner')
    browser = client(cookie)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        guard_released_calls(monkeypatch, root_erase=operation == 'clear')
        def health_state():
            from contextlib import closing
            with closing(source.mobile_store().open_reader(5)) as db:
                enrollment = tuple(db.execute('SELECT id,revoked_at FROM devices ORDER BY id'))
                days = tuple(db.execute('SELECT device_id,metric,day,item FROM health_days ORDER BY 1,2,3'))
                return enrollment, days
        before = health_state()
        assert before[0] == ((mid,None),) and before[1]
        local = actor == 'loopback'
        authorized = actor != 'revoked-signed'
        if not authorized:
            mock_device_access(monkeypatch, {})
        origin = 'http://127.0.0.1:5123' if local else ORIGIN
        browser = ui_server.app.test_client() if local else browser
        asked = issuer_calls(monkeypatch)
        if operation == 'clear':
            reply = clear(browser, origin)
        else:
            route = did + '/health/revoke' if operation == 'revoke' else 'unlinked-health/' + mid + '/revoke'
            reply = sign_out(browser, route, origin)
        if authorized or operation == 'clear':
            path = {'clear':'health/clear','revoke':'<id>/health/revoke','unlinked-revoke':'unlinked-health/<id>/revoke'}[operation]
            assert_route_calls('POST /api/devices/' + path, local, asked)
        else:
            # A denied caller does not join the concurrent owner lookup.
            assert asked.count('authorization-context') == 1
        after = health_state()
        if authorized:
            assert reply.status_code == 200, reply.text
            assert after[0][0][0] == mid and after[0][0][1] is not None
            assert after[1] == (() if operation == 'clear' else before[1])
            if operation != 'clear':
                assert 'permissions' in asked
        else:
            assert reply.status_code == 403 and reply.get_json()['error'] == 'remote_access_revoked'
            assert after == before
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.pending(reg) is None and retire.pending_withdrawal(reg) is None


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('proof', ['current', 'owner-changed', 'issuer-offline', 'foreign-store'])
@pytest.mark.parametrize('actor', ['signed', 'loopback'])
def test_detail_and_audits_bind_live_authority_to_started_pair(install, tmp_path, monkeypatch, proof, actor):
    from types import SimpleNamespace
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_clear import seed, remember_owner, issuer_calls
    from tests.test_device_health_cleanup import swept
    from vibe import permissions

    pair_health_install(install, monkeypatch)
    store, cookie, did = seed(install)
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='scoped-audit')
    remember_owner(install)
    browser = client(cookie)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        guard_released_calls(monkeypatch)
        if proof == 'owner-changed':
            monkeypatch.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
                'instance':{'id':cfg.remote_access.vibe_cloud.instance_id},
                'access':{'owner':{'user_id':'successor','email':'successor@test.invalid'}}}))
        elif proof == 'issuer-offline':
            def offline(*_):
                raise permissions.PermissionsUnavailableError('fixture offline')
            monkeypatch.setattr(permissions, '_get_current_permissions', offline)
        elif proof == 'foreign-store':
            assert source.private == store.path
            store.path.rename(store.path.with_suffix('.held'))
            store.path.write_bytes(b'foreign; preserve')
        asked = issuer_calls(monkeypatch)
        for suffix in ('', '/reads'):
            asked.clear()
            local = actor == 'loopback'
            reader = ui_server.app.test_client() if local else browser
            reply = reader.get(f'/api/devices/{did}/health' + suffix, base_url='http://127.0.0.1:5123' if local else ORIGIN)
            assert_route_calls('GET /api/devices/<id>/health' + suffix, local, asked)
            if proof == 'current':
                assert reply.status_code == 200, reply.text
                body = reply.get_json()
                if suffix:
                    assert [(r['kind'],r['device_id']) for r in body['items']] == [('healthRead',did)]
                else:
                    assert body['function']['data'] == ['steps']
            elif proof == 'foreign-store':
                assert (reply.status_code, reply.get_json()) == (503, {'error':'private_storage_unavailable'})
            elif local and proof == 'issuer-offline':
                assert (reply.status_code, reply.get_json()) == (503, {'error':'instance_eligibility_unavailable'})
            elif local and proof == 'owner-changed':
                # The host may inspect the new owner's scope, never the former owner's data.
                if suffix:
                    assert reply.status_code == 200 and reply.get_json()['items'] == []
                else:
                    assert (reply.status_code, reply.get_json()) == (404, {'error':'device_not_found'})
            else:
                assert (reply.status_code, reply.get_json()) == (403, {'error':'device_access_forbidden'})
        if proof == 'foreign-store':
            assert store.path.read_bytes() == b'foreign; preserve'


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('linked', [True, False], ids=['current-phone', 'expired-phone-session'])
def test_real_start_preserves_displayed_health_details(install, tmp_path, monkeypatch, linked):
    from storage.models import remote_device_sessions as sessions
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_clear import seed, remember_owner, issuer_calls, grant_rows
    from tests.test_device_health_cleanup import swept
    from tests.test_instance_device_registry import listing, login
    from vibe import remote_access

    pair_health_install(install, monkeypatch)
    store, cookie, device = seed(install)
    swept(store)
    remember_owner(install)
    if not linked:
        sid = remote_access.parse_session_identity(install, cookie)['browser_session_id']
        with get_cached_sqlite_engine().begin() as reg:
            reg.execute(sessions.update().where(sessions.c.session_id == sid).values(cookie_exp=int(time.time()) - 1))
        cookie = login(install, 'owner', 'owner')
    browser = client(cookie)

    def details():
        page = listing(browser)
        assert page['health_history'] is True
        if not linked:
            row, = page['unlinked_health']
            assert row['device_name'] == 'Fixture' and row['data'] == ['steps'] and row['pairing_id']
            return row
        assert page['unlinked_health'] == []
        phone, = [r for r in page['mine'] if r['id'] == device]
        health, = [f for f in phone['functions'] if f['kind'] == 'health']
        assert health['data'] == ['steps'] and health['syncedAt']
        return health

    before = details()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        assert source.private == store.path
        guard_released_calls(monkeypatch)
        grants, asked = grant_rows(), issuer_calls(monkeypatch)
        assert details() == before
        assert asked == [] and grant_rows() == grants


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('subject', ['owner', 'successor'])
def test_first_observation_must_match_retained_health_enrollment(install, tmp_path, monkeypatch, subject):
    from contextlib import closing
    from types import SimpleNamespace
    from core.handlers import devices
    from core.mobile_health_contract import MobileError
    from storage import device_health_retirement as retire, device_health_source as sources
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_clear import seed
    from tests.test_device_health_cleanup import swept
    from tests.test_instance_device_registry import login, mock_device_access
    from vibe import permissions

    pair_health_install(install, monkeypatch)
    store, _, _ = seed(install)
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='original-reader')
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        scope = devices._scope(install)
        def retained():
            with closing(source.mobile_store().open_reader(5)) as db:
                assert db.execute('SELECT owner_subject FROM devices WHERE revoked_at IS NULL').fetchone()[0] == 'owner'
                assert db.execute("SELECT 1 FROM accesses WHERE caller='original-reader'").fetchone()
                return [tuple(r) for r in db.execute('SELECT * FROM health_days ORDER BY rowid')]
        before = retained()
        assert before
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.observed_owner(reg, scope) is None
        mock_device_access(monkeypatch, {subject: ('owner', 'owner')})
        monkeypatch.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
            'instance': {'id': scope[0]}, 'access': {'owner': {'user_id': subject, 'email': subject+'@test.invalid'}}}))
        assert devices._live_observation()[0].subject == subject
        with get_cached_sqlite_engine().connect() as reg:
            assert not sources.transfer_pending(reg)
        ctx = devices.invocation()
        status = devices.health_status(ctx)
        catalog = client(login(install, subject, 'owner')).get('/api/devices', base_url=ORIGIN)
        assert catalog.status_code == 200
        if subject == 'owner':
            assert status['connected'] and 'steps' in status['metrics'] and 'steps' in catalog.text
            result = devices.health_read(ctx, ['steps'], start='2026-11-18', end='2026-11-18')
            assert result['metrics']['steps']['items']
        else:
            assert not status.get('connected') and not status.get('metrics') and 'steps' not in catalog.text
            with pytest.raises(MobileError):
                devices.health_read(ctx, ['steps'], start='2026-11-18', end='2026-11-18')
        assert retained() == before


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['named-hold', 'paired', 'empty'])
def test_signed_device_list_wait_uses_the_named_hold_observation(install, tmp_path, monkeypatch, layout):
    import os
    from datetime import datetime
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_instance_device_registry import listing, login
    from vibe import device_cutover_handoff as handoff, runtime

    pair_health_install(install, monkeypatch)
    signed = client(login(install, 'owner', 'owner'))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    if layout == 'paired':
        with started_pair(monkeypatch, install, test_root=tmp_path):
            pass
    pid = os.getpid()
    if layout != 'empty':
        observed = handoff.processes.Generation(pid, runtime.process_start_token(pid), 'service', 'python main.py')
        handoff._status('waiting_for_previous_service', observed)
        stamp = handoff.local_status()['recorded_at']
    reads = []
    original = handoff.local_status
    def local_status():
        reads.append(True)
        return original()
    monkeypatch.setattr(handoff, 'local_status', local_status)
    response = listing(signed)
    assert reads == [True]
    if layout == 'named-hold':
        wait = response['device_channel_wait']
        assert wait['pid'] == pid and wait['label'] == 'python main.py'
        assert abs(datetime.fromisoformat(wait['since']).timestamp() - stamp) < 1e-6
    else:
        assert 'device_channel_wait' not in response
    reads.clear()
    assert 'device_channel_wait' not in listing(ui_server.app.test_client(), 'http://127.0.0.1:5123')
    assert not reads


@pytest.mark.no_sqlite_template
def test_recorded_transfer_hides_retained_health_on_every_read(install, tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace
    from core.handlers import devices
    from core.mobile_health_contract import MobileError
    from storage import device_health_source as sources
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_clear import seed, remember_owner
    from tests.test_device_health_cleanup import swept
    from tests.test_instance_device_registry import login, mock_device_access
    from vibe import permissions

    pair_health_install(install, monkeypatch)
    store, cookie, did = seed(install)
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='former-reader')
    remember_owner(install)  # leave a real former-owner cache in place
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, install, test_root=tmp_path) as source:
        before = client(cookie).get('/api/devices/activity', base_url=ORIGIN)
        assert any(r['kind'] == 'healthRead' for r in before.get_json()['items'])
        assert devices._live_observation()[0].subject == 'owner'
        mock_device_access(monkeypatch, {'successor': ('owner', 'owner')})
        monkeypatch.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
            'instance': {'id': cfg.remote_access.vibe_cloud.instance_id},
            'access': {'owner': {'user_id': 'successor', 'email': 'successor@test.invalid'}}}))
        assert devices._live_observation()[0].subject == 'successor'

        def retained():
            with get_cached_sqlite_engine().connect() as reg:
                assert sources.transfer_pending(reg)
            with closing(source.mobile_store().open_reader(5)) as db:
                assert db.execute('SELECT 1 FROM health_days WHERE metric=?', ('steps',)).fetchone()
                assert db.execute('SELECT 1 FROM accesses WHERE caller=?', ('former-reader',)).fetchone()
        retained()
        for reader, origin in ((client(login(install, 'successor', 'owner')), ORIGIN),
                               (ui_server.app.test_client(), 'http://127.0.0.1:5123')):
            response = reader.get('/api/devices', base_url=origin)
            assert response.status_code == 200, response.text
            catalog = response.get_json()
            assert catalog['health_history'] is None and not catalog.get('unlinked_health')
            assert 'steps' not in response.text
            response = reader.get('/api/devices/activity', base_url=origin)
            assert response.status_code == 200, response.text
            activity = response.get_json()
            assert activity['health_activity'] == 'unavailable'
            assert not any(r['kind'] == 'healthRead' for r in activity['items'])
            for suffix in ('health', 'health/reads'):
                response = reader.get(f'/api/devices/{did}/{suffix}', base_url=origin)
                assert (response.status_code, response.get_json()) == (503, {'error': 'private_storage_unavailable'})
        ctx = devices.invocation()
        assert devices.health_status(ctx) == {'read_allowed': False, 'sync_state': 'unknown',
                                              'diagnostic': {'code': 'private_storage_unavailable'}}
        with pytest.raises(MobileError) as denied:
            devices.health_read(ctx, ['steps'], start='2026-11-18', end='2026-11-18')
        assert denied.value.code == 'private_storage_unavailable'
        retained()
