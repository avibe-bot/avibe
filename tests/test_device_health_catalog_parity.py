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
from tests.fixtures.device_serving_origin import serving_paired_origin, serving_prepared_origin
from tests.fixtures.device_test_helpers import measure_device_boundary, start_until_ready
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_device_health_clear import moved_clear_seed as _moved_clear_seed  # noqa: F401
from tests.test_device_health_cleanup import pair_health_install
from tests.test_instance_device_registry import install, client, ORIGIN  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server


@pytest.fixture
def moved_clear_seed(install, monkeypatch, _moved_clear_seed):
    from contextlib import ExitStack

    with ExitStack() as stack:
        def prepare(phase='clear-enrollment'):
            store, cookie, target = _moved_clear_seed(phase)
            stack.enter_context(serving_paired_origin(monkeypatch, install))
            return store, cookie, target

        yield prepare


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


@pytest.mark.parametrize('failure',['offline','email-only','private'])
def test_optional_health_never_hides_an_admitted_activity_event(install, monkeypatch, failure, moved_clear_seed):
    from vibe.remote_access import device_binding

    pair_health_install(install, monkeypatch)
    store, _, did = moved_clear_seed()
    assert store.active_device() is not None
    with get_cached_sqlite_engine().begin() as reg:
        device_activity.record(reg, kind='remoteAccessOn', binding=device_binding(install), subject='owner',
                               device=did, now=int(time.time()))
    with monkeypatch.context() as proof:
        guard_released_calls(proof)
        if failure == 'offline':
            def missing(*_):
                raise mobile_health.LiveOwnerUnavailable()
            monkeypatch.setattr(mobile_health,'live_owner',missing)
        elif failure == 'email-only':
            monkeypatch.setattr(mobile_health,'live_owner',lambda *_:{'id':install.remote_access.vibe_cloud.instance_id,'owner':'owner@test.invalid','owner_subject':None})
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
def test_general_activity_keeps_main_events_and_types_unavailable_audits(install, monkeypatch, layout, moved_clear_seed):
    from tests.test_device_health_clear import remember_owner, issuer_calls, grant_rows
    from tests.test_device_health_cleanup import swept
    pair_health_install(install, monkeypatch)
    store, cookie, device_id = moved_clear_seed()
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='synthetic-agent')
    remember_owner(install)
    with monkeypatch.context() as proof:
        assert store.source.private == store.path
        guard_released_calls(proof)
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
def test_signed_offline_signout_commits_main_independently_of_health(install, monkeypatch, bulk, available, moved_clear_seed):
    from contextlib import closing
    from sqlalchemy import select
    from storage.models import device_health_links, remote_device_sessions, state_meta
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
    from tests.test_device_health_clear import grant_rows
    from tests.test_device_health_cleanup import swept
    from tests.test_instance_device_registry import login, sign_out
    from vibe import permissions, remote_access

    pair_health_install(install, monkeypatch)
    store, target_cookie, target = moved_clear_seed()
    swept(store)
    caller_cookie = login(install, 'owner', 'owner', installation='keeper-phone')
    caller = client(caller_cookie)
    def sid(cookie):
        return remote_access.parse_session_identity(install, cookie)['browser_session_id']
    target_sid, keeper_sid = sid(target_cookie), sid(caller_cookie)
    source = store.source
    with monkeypatch.context() as proof:
        guard_released_calls(proof)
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
def test_main_settings_survive_private_loss_without_creating_health(install, monkeypatch, missing, local, moved_clear_seed):
    from tests.test_device_health_clear import issuer_calls
    from storage import device_catalog
    from storage.models import device_function_settings as prefs
    from sqlalchemy import select
    pair_health_install(install, monkeypatch)
    store, cookie, did = moved_clear_seed()
    browser = client(cookie)
    payload = {'device_id':'fixture-notification', 'subscription':{'endpoint':'https://example.invalid/unused',
                                                                  'keys':{'auth':'test','p256dh':'test'}}}
    assert browser.post('/api/web-push/subscriptions', json=payload, base_url=ORIGIN,
                        headers=csrf_headers(browser, ORIGIN)).status_code == 200
    assert store.source.private == store.path
    with monkeypatch.context() as proof:
        root = store.path.parent
        if missing:
            root.rename(root.with_name(root.name + '-removed'))
        def forbidden(*args, **kwargs):
            pytest.fail('ordinary settings consulted Health storage')
        proof.setattr(device_catalog, 'MobileStore', forbidden)
        proof.setattr(device_catalog, 'mobile_store_path', forbidden)
        proof.setattr(cut.SealedSource, 'existing_store', forbidden)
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
def test_removal_checks_caller_before_changing_paired_health(install, monkeypatch, operation, actor, moved_clear_seed):
    from storage import device_health_retirement as retire
    from storage.models import remote_device_sessions as sessions
    from tests.test_device_health_clear import clear, remember_owner, issuer_calls
    from tests.test_device_health_cleanup import swept
    from tests.test_instance_device_registry import login, mock_device_access, sign_out
    from vibe import remote_access

    pair_health_install(install, monkeypatch)
    store, cookie, did = moved_clear_seed()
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
    source = store.source
    with monkeypatch.context() as proof:
        guard_released_calls(proof, root_erase=operation == 'clear')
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
@pytest.mark.parametrize('route', ['catalog', 'storage/clear', 'health/clear'])
def test_controller_probe_runs_without_config_or_registry_writer(install, monkeypatch, moved_clear_seed, route):
    from contextlib import closing
    from config import paths, v2_config
    from tests.test_device_health_clear import remember_owner
    from tests.test_instance_device_registry import sign_out
    from vibe import internal_client

    from tests.test_device_health_cleanup import swept
    pair_health_install(install, monkeypatch)
    store, cookie, target = moved_clear_seed()
    swept(store)
    remember_owner(install)
    browser = client(cookie)
    observed = []

    def probe():
        with closing(sqlite3.connect(paths.get_sqlite_state_path(), timeout=0)) as writer:
            try:
                writer.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                if 'locked' not in str(exc):
                    raise
                writer_free = False
            else:
                writer.rollback()
                writer_free = True
        observed.append((v2_config.CONFIG_LOCK._is_owned(), writer_free))
        return {'device_storage': 'ready', 'device_staged_generation': 'fixture'}

    monkeypatch.setattr(internal_client, 'health_identity_sync', probe)
    if route == 'catalog':
        reply = browser.get(f'/api/devices/{target}/health', base_url=ORIGIN)
    else:
        reply = sign_out(browser, route)
    assert observed and all(pair == (False, True) for pair in observed), observed
    assert reply.status_code == (409 if route == 'storage/clear' else 200), reply.text


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(('route', 'status'), [('catalog', 503), ('storage/clear', 409), ('health/clear', 503)])
def test_restage_between_controller_sample_and_local_transaction_refuses(install, monkeypatch, moved_clear_seed, route, status):
    from contextlib import closing
    from config import paths
    from tests.test_device_health_cleanup import swept
    from tests.test_device_health_clear import remember_owner
    from tests.test_instance_device_registry import sign_out
    from vibe import device_storage_state as state

    pair_health_install(install, monkeypatch)
    store, cookie, target = moved_clear_seed()
    swept(store)
    remember_owner(install)
    browser = client(cookie)
    samples = []
    def stale_sample():
        sampled = state.UNUSABLE if route == 'storage/clear' else state.READY
        with closing(sqlite3.connect(paths.get_sqlite_state_path(), timeout=0)) as db, db:
            db.execute('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)',
                       (state.RESTAGE_KEY, 'true'))
        samples.append(sampled)
        return sampled
    monkeypatch.setattr(state, 'current_state', stale_sample)
    reply = browser.get(f'/api/devices/{target}/health', base_url=ORIGIN) if route == 'catalog' else sign_out(browser, route)
    assert samples and reply.status_code == status, reply.text
    assert store.path.is_file()
    with store.transaction(read_only=True) as private:
        assert private.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('proof', ['current', 'owner-changed', 'issuer-offline', 'foreign-store'])
@pytest.mark.parametrize('actor', ['signed', 'loopback'])
def test_detail_and_audits_bind_live_authority_to_started_pair(install, monkeypatch, proof, actor, moved_clear_seed):
    from types import SimpleNamespace
    from tests.test_device_health_clear import remember_owner, issuer_calls
    from tests.test_device_health_cleanup import swept
    from vibe import permissions

    pair_health_install(install, monkeypatch)
    store, cookie, did = moved_clear_seed()
    swept(store)
    store.read(['steps'], '2026-11-18', '2026-11-18', caller='scoped-audit')
    remember_owner(install)
    browser = client(cookie)
    source = store.source
    with monkeypatch.context() as guards:
        guard_released_calls(guards)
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
def test_real_start_preserves_displayed_health_details(install, monkeypatch, linked, tagged_device_seed, prepare_moved_device):
    from tests.test_device_health_clear import remember_owner, issuer_calls, grant_rows
    from tests.test_instance_device_registry import listing

    phase = 'catalog-current' if linked else 'catalog-expired'
    released = tagged_device_seed(phase)
    observed = json.loads((released.parent / 'phone.json').read_text())
    device = observed['target']

    def details(page):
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

    before = details(observed['page'])
    pair_health_install(install, monkeypatch)
    from storage.mobile_store import mobile_store_path
    original = []

    def before_start():
        path = mobile_store_path()
        original.append((path, path.stat()))
        return install

    source = prepare_moved_device(phase, configure=before_start)
    (path, original_stat), = original
    assert source.private == path
    assert (path.stat().st_dev, path.stat().st_ino) == (original_stat.st_dev, original_stat.st_ino)
    with serving_paired_origin(monkeypatch, install):
        assert (path.stat().st_dev, path.stat().st_ino) == (original_stat.st_dev, original_stat.st_ino)
        remember_owner(install)
        with monkeypatch.context() as proof:
            guard_released_calls(proof)
            grants, asked = grant_rows(), issuer_calls(monkeypatch)
            assert details(listing(client(observed['cookie']))) == before
            assert asked == [] and grant_rows() == grants


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('subject', ['owner', 'successor'])
def test_first_observation_must_match_retained_health_enrollment(install, monkeypatch, subject, moved_clear_seed):
    from contextlib import closing
    from types import SimpleNamespace
    from core.handlers import devices
    from core.mobile_health_contract import MobileError
    from storage import device_health_retirement as retire, device_health_source as sources
    from tests.test_instance_device_registry import login, mock_device_access
    from vibe import permissions

    pair_health_install(install, monkeypatch)
    store, _, _ = moved_clear_seed('audited-enrollment')
    source = store.source
    with monkeypatch.context() as observation:
        scope = devices._scope(install)
        def retained():
            with closing(source.mobile_store().open_reader(5)) as db:
                assert db.execute("SELECT 1 FROM devices WHERE owner_subject='owner'").fetchone()
                assert db.execute("SELECT 1 FROM accesses WHERE caller='original-reader'").fetchone()
                return [tuple(r) for r in db.execute("SELECT h.* FROM health_days h JOIN devices d ON h.device_id=d.id "
                                                     "WHERE d.owner_subject='owner' ORDER BY h.rowid")]
        before = retained()
        assert before
        with get_cached_sqlite_engine().connect() as reg:
            assert retire.observed_owner(reg, scope) is None
        mock_device_access(observation, {subject: ('owner', 'owner')})
        observation.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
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
            from tests.test_device_health_cleanup import phone
            from tests.test_device_health_consent import Phone
            from tests.test_instance_device_registry import listing
            from tests.test_mobile_health import upload_payload
            from vibe.authorization import AuthorizationContext
            cookie, viewer, did = phone(install, 'successor-phone', subject=subject)
            signed = client(cookie)
            who = AuthorizationContext(is_remote=True, subject=subject, instance_id=scope[0],
                                       instance_role='owner', instance_kind='personal')
            p = Phone(viewer, did, who, paired=True).enroll()
            req = devices.create_request(ctx, 'health.connect', {}, device=did)['request']
            claim = p.claim(req['id'])
            grant = p.consume(claim, ['steps'], p.approve(claim, ['steps']))
            assert listing(signed)['health_history'] is False
            with p.writer() as writer:
                from datetime import datetime, timezone
                today = datetime.fromtimestamp(writer.now, timezone.utc).date().isoformat()
                assert today != '2026-11-18'
                body = dict(upload_payload(day=today, names=['steps']), stream='recent', grant_id=grant)
                body['items'][0]['value'] = {'count': 4321}
                assert writer.upload(p.token, body)['accepted_seq'] == 1
            assert listing(signed)['health_history'] is True
            own = devices.health_read(ctx, ['steps'], start=today, end=today)['metrics']['steps']['items']
            assert [r['value'] for r in own] == [{'count': 4321}]
            foreign = devices.health_read(ctx, ['steps'], start='2026-11-18', end='2026-11-18')['metrics']['steps']['items']
            assert not any(r.get('value') is not None for r in foreign)
        assert retained() == before


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('layout', ['waiting', 'unusable', 'paired', 'empty'])
def test_device_list_reports_live_storage_state_without_opening_unstaged_health(
    tmp_path, monkeypatch, layout, released_device_data
):
    from contextlib import ExitStack
    import main
    import os
    from config import paths
    from storage import mobile_store
    from storage.importer import repair_sqlite_state
    from storage.lock import MigrationFileLock
    from tests.test_instance_device_registry import listing, login
    from tests.test_remote_access_vibe_cloud import _config
    from vibe import device_cutover_processes, runtime

    instance = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])

    cfg = _config()
    cfg.save()
    with monkeypatch.context() as released:
        released.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(include_counts=False)
        pair_health_install(cfg, monkeypatch)
        if layout in ('waiting', 'unusable', 'paired'):
            released_device_data()

    private = paths.get_mobile_sqlite_path()
    assert private.resolve().is_relative_to(tmp_path.resolve())
    if layout == 'unusable':
        private.write_bytes(b'not a Health database')
    before_private = private.read_bytes() if layout in ('waiting', 'unusable') else None

    assert device_channel_release.SHIPS_V1
    expected_state = 'ready' if layout in ('paired', 'empty') else layout
    with ExitStack() as stack:
        if layout == 'waiting':
            stack.enter_context(MigrationFileLock(private.with_suffix('.migration.lock'), timeout_seconds=0))
        stack.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        if expected_state == 'ready':
            def _run_ready(n: int):
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
                with measure_device_boundary(label=f'catalog_parity[{layout}][{n}]') as t:
                    with main._shipping_preparation() as p:
                        p(cfg)
                return p, t

            prepare, _ = start_until_ready(
                _run_ready,
                label=f'catalog_parity[{layout}]',
                registry=paths.get_sqlite_state_path(),
                private_path=private,
                on_budget_exhausted=lambda _p, _t, _n: runtime.release_service_instance_lock(),
            )
        else:
            with measure_device_boundary(label=f'catalog_parity[{layout}]') as timing:
                with main._shipping_preparation() as prepare:
                    prepare(cfg)
            timing.assert_within_budget(context=f'catalog_parity[{layout}]')
        assert prepare.device_storage.state == expected_state
        assert bool(getattr(prepare, 'device_staged_generation', None)) is (expected_state == 'ready')
        runtime.mark_service_instance_started()
        stack.enter_context(serving_prepared_origin(monkeypatch, prepare))

        signed_owner = client(login(cfg, 'owner', 'owner'))
        signed_viewer = client(login(cfg, 'viewer', 'viewer'))
        local = ui_server.app.test_client()

        with monkeypatch.context() as guard:
            if expected_state != 'ready':
                def forbidden(*args, **kwargs):
                    pytest.fail('unstaged device list opened Health storage')

                guard.setattr(mobile_store, 'MobileStore', forbidden)
                guard.setattr(mobile_store, 'has_health_history', forbidden)
                guard.setattr(cut.SealedMobileStore, 'open_reader', forbidden)
                guard.setattr(cut.SealedMobileStore, 'transaction', forbidden)
                guard.setattr(cut, 'open_paired_source', forbidden)

            for actor, origin, can_clear_storage in (
                (signed_owner, ORIGIN, True),
                (signed_viewer, ORIGIN, False),
                (local, 'http://127.0.0.1:5123', True),
            ):
                response = listing(actor, origin)
                assert response['mine']
                assert 'device_channel_wait' not in response
                assert response['device_storage'] == prepare.device_storage.localized('en')
                if expected_state == 'waiting':
                    assert response['device_storage'] == {
                        'state': 'waiting',
                        'next': 'Restart Avibe once to use phone features.',
                        'key': 'device.storageWaiting',
                    }
                    assert response['device_clear_action'] is None
                    assert response['health_history'] is None and response['unlinked_health'] == []
                elif expected_state == 'unusable':
                    assert response['device_storage'] == {
                        'state': 'unusable',
                        'next': "The device data on this Avibe can't be used. Clear it, then link your phone again.",
                    }
                    expected_clear = (
                        {'method': 'POST', 'path': '/api/devices/storage/clear'} if can_clear_storage else None
                    )
                    assert response['device_clear_action'] == expected_clear
                    assert response['health_history'] is None and response['unlinked_health'] == []
                else:
                    assert response['device_storage'] == {'state': 'ready'}
                    assert response['device_clear_action'] == (
                        {'method': 'POST', 'path': '/api/devices/health/clear'} if can_clear_storage else None)
                    assert response['health_history'] is False

    if before_private is not None:
        assert private.read_bytes() == before_private
    if layout == 'empty':
        assert private.is_dir() and not private.with_name('device-v1.sqlite3').exists()


@pytest.mark.no_sqlite_template
def test_recorded_transfer_hides_retained_health_on_every_read(install, monkeypatch, moved_clear_seed):
    from contextlib import closing
    from types import SimpleNamespace
    from core.handlers import devices
    from core.mobile_health_contract import MobileError
    from storage import device_health_source as sources
    from tests.test_device_health_clear import remember_owner
    from tests.test_instance_device_registry import login, mock_device_access
    from vibe import permissions

    pair_health_install(install, monkeypatch)
    store, cookie, did = moved_clear_seed('audited-enrollment')
    remember_owner(install)  # leave a real former-owner cache in place
    source = store.source
    with monkeypatch.context() as transfer:
        before = client(cookie).get('/api/devices/activity', base_url=ORIGIN)
        assert any(r['kind'] == 'healthRead' for r in before.get_json()['items'])
        assert devices._live_observation()[0].subject == 'owner'
        mock_device_access(transfer, {'successor': ('owner', 'owner')})
        transfer.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
            'instance': {'id': cfg.remote_access.vibe_cloud.instance_id},
            'access': {'owner': {'user_id': 'successor', 'email': 'successor@test.invalid'}}}))
        assert devices._live_observation()[0].subject == 'successor'

        def retained():
            with get_cached_sqlite_engine().connect() as reg:
                assert sources.transfer_pending(reg)
            with closing(source.mobile_store().open_reader(5)) as db:
                assert db.execute('SELECT 1 FROM health_days WHERE metric=?', ('steps',)).fetchone()
                assert db.execute('SELECT 1 FROM accesses WHERE caller=?', ('original-reader',)).fetchone()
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
