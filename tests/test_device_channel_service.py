"""Enrollment exercises the real registry and ingress, replacing only the signed identity and Cloud observer."""
import base64
import hashlib
import secrets
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core.handlers import devices
from core.mobile_health_contract import MobileError
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import remote_device_sessions
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401
from vibe import ui_server
from vibe import ui_device_channel_routes as routes


def candidate():
    raw = secrets.token_urlsafe(32)
    return raw, base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()).decode().rstrip('=')


@pytest.fixture
def enrollment(monkeypatch, request):
    from tests.device_channel_fixture import enable_channel
    if getattr(request, 'param', None) == 'guarded':
        from core import device_channel_release
        with monkeypatch.context() as prior:
            prior.setattr(device_channel_release, 'SHIPS_V1', False)
            ensure_sqlite_state()
        request.getfixturevalue('released_device_data')()
    enable_channel(monkeypatch)
    ensure_sqlite_state()
    now = int(time.time())
    with get_cached_sqlite_engine().begin() as db:
        db.execute(remote_device_sessions.insert().values(session_id='signed', binding='binding', subject='person',
            email='fixture@example.invalid',login_role='owner',device_id='phone',identity_source='installation',
            kind='iphone_app',signed_in_at=now,last_active_at=now,cookie_exp=now+900,expires_at=now+900))
    # Keep all lookups and both transactions; do not invoke real Cloud credentials or networking.
    config = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(instance_id='instance', instance_kind='personal',
                                runtime_credentials=lambda: ('fixture',)*3)))
    monkeypatch.setattr(devices, 'V2Config', SimpleNamespace(load=lambda:config))
    monkeypatch.setattr(devices, 'device_binding', lambda c: 'binding')
    monkeypatch.setattr(devices, 'pairing_epoch', lambda c: 'epoch')
    monkeypatch.setattr(devices, 'live_owner', lambda c: {'id':'instance','owner_subject':'person'})
    return ('binding','person',True,'signed')


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('enrollment', ['guarded'], indirect=True)
def test_signed_issue_native_redeem_manifest_and_retire(enrollment, monkeypatch, request):
    token, challenge = candidate()
    client = ui_server.app.test_client()
    # The signed endpoint never inherits the native origin/CSRF exemption.
    assert client.post(routes.SIGNED_LINK_PATH,json={'challenge':challenge}).status_code == 403
    csrf = client.get('/api/csrf-token')
    headers = {'Origin':'http://127.0.0.1',ui_server.CSRF_HEADER_NAME:csrf.cookies[ui_server.CSRF_COOKIE_NAME]}
    assert client.post(routes.SIGNED_LINK_PATH, json={'challenge':challenge},headers=headers).status_code == 403
    # Supply the products of signed-session authentication at the local boundary.
    monkeypatch.setattr(ui_server, '_device_viewer',lambda: enrollment)
    context = SimpleNamespace(instance_id='instance')
    original = ui_server._request_authorization_context
    monkeypatch.setattr(ui_server, '_request_authorization_context',lambda *a,**kw: original(*a,**kw) if a or kw else context)
    # The earlier additive fixture stops before the cut. A signed request
    # cannot issue against that main; the same caller can issue after pairing.
    refused = client.post(routes.SIGNED_LINK_PATH, json={'challenge':challenge},headers=headers)
    assert refused.status_code == 503 and refused.json()['code'] == 'device_channel_not_ready'
    assert refused.json()['device_channel'] == 0
    from core.handlers.devices import registry
    with get_cached_sqlite_engine().connect() as reg:
        assert reg.execute(registry.codes.select()).first() is None
    # The actual service preparation now moves this same guarded registry.
    from config.v2_config import V2Config
    from contextlib import ExitStack
    import httpx
    from tests.fixtures.device_serving_origin import serving_paired_origin
    stack = ExitStack()
    request.addfinalizer(stack.close)
    config = V2Config.default()
    config.save()
    origin, controller = stack.enter_context(serving_paired_origin(monkeypatch, config))
    assert controller.device_storage.state == 'ready' and controller.device_staged_generation
    client = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=40))
    csrf = client.get('/api/csrf-token')
    headers = {'Origin': str(client.base_url).rstrip('/'), ui_server.CSRF_HEADER_NAME: csrf.cookies[ui_server.CSRF_COOKIE_NAME]}
    issue = client.post(routes.SIGNED_LINK_PATH, json={'challenge':challenge},headers=headers)
    assert issue.status_code == 200, issue.text
    redeem = client.post(routes.REDEEM_PATH,json={'code':issue.json()['code'],'credential':token})
    assert redeem.status_code == 200 and redeem.json()['device_id']=='phone' and redeem.json()['device_channel'] == 1
    manifest = {'contract':1,'app_version':'1','os_version':'1','timezone':'UTC','capabilities':{'alarm':'authorized'}}
    auth = {'Authorization':'Bearer '+token}
    reply = client.put(routes.MANIFEST_PATH,headers=auth,json=manifest)
    assert reply.status_code == 200 and reply.json()['link_epoch']==redeem.json()['link_epoch']
    assert reply.json()['device_channel'] == 1 and 'grant_id' not in reply.json()
    closed = client.delete(routes.LINK_PATH,headers=auth)
    assert closed.status_code == 204 and closed.headers['cache-control'] == 'no-store' and not closed.content
    retired = client.put(routes.MANIFEST_PATH,headers=auth,json=manifest)
    assert retired.status_code == 403 and retired.json() == {'ok':False,'code':'link_revoked','device_channel':1}


def test_ineligible_observation_and_repair_during_get_do_not_issue(enrollment, monkeypatch):
    _, challenge = candidate()
    monkeypatch.setattr(devices,'live_owner',lambda c: {'id':'another-instance','owner_subject':'person'})
    with pytest.raises(MobileError,match='instance_not_eligible'):
        devices.issue_link(enrollment,'instance',{'challenge':challenge})
    epoch = ['first']
    monkeypatch.setattr(devices,'pairing_epoch',lambda c:epoch[0])
    def repair(_):
        epoch[0] = 'next'
        return {'id':'instance','owner_subject':'person'}
    monkeypatch.setattr(devices,'live_owner',repair)
    with pytest.raises(MobileError,match='instance_eligibility_unavailable'):
        devices.issue_link(enrollment,'instance',{'challenge':challenge})


def test_transfer_ends_old_credentials_but_an_accepted_sid_can_enroll_again(enrollment, monkeypatch):
    token, challenge = candidate()
    code = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
    devices.redeem_link({'code': code, 'credential': token}, None)
    replacement, challenge = candidate()
    pending = devices.issue_link(enrollment, 'instance', {'challenge': challenge, 'mode': 'rotate'})['code']
    monkeypatch.setattr(devices, 'live_owner', lambda _: {'id': 'instance', 'owner_subject': 'successor'})
    # The precheck succeeds; the live observation then retires the old pool. Refusing
    # this redemption must not roll back that retirement or require SID invalidation.
    with pytest.raises(MobileError, match='device_unauthorized'):
        devices.redeem_link({'code': pending, 'credential': replacement}, token)
    with pytest.raises(MobileError, match='link_revoked'):
        devices.report_manifest(token, {})
    fresh, challenge = candidate()
    code = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
    devices.redeem_link({'code': code, 'credential': fresh}, None)


def test_older_observation_cannot_authorize_after_newer_transfer(enrollment, monkeypatch):
    def observe_newer(_):
        monkeypatch.setattr(devices, 'live_owner', lambda _: {'id': 'instance', 'owner_subject': 'successor'})
        devices.issue_link(enrollment, 'instance', {'challenge': candidate()[1]})
        return {'id': 'instance', 'owner_subject': 'person'}

    monkeypatch.setattr(devices, 'live_owner', observe_newer)
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        devices.issue_link(enrollment, 'instance', {'challenge': candidate()[1]})


def test_delayed_contrary_observation_commits_retirement_without_replacing_owner(enrollment, monkeypatch):
    token, challenge = candidate()
    admission = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
    devices.redeem_link({'code': admission, 'credential': token}, None)
    replacement, challenge = candidate()
    pending = devices.issue_link(enrollment, 'instance', {'challenge': challenge, 'mode': 'rotate'})['code']

    def earlier_get(_):
        monkeypatch.setattr(devices, 'live_owner', lambda _: {'id': 'instance', 'owner_subject': 'person'})
        # A newer GET for the recorded owner finishes before this older observation.
        with devices._live_transaction() as (_, current, _now, _started):
            assert current.subject == 'person'
        return {'id': 'instance', 'owner_subject': 'other'}

    monkeypatch.setattr(devices, 'live_owner', earlier_get)
    with pytest.raises(MobileError, match='instance_eligibility_unavailable'):
        with devices._live_transaction():
            pytest.fail('a stale observation authorized a caller')
    from sqlalchemy import select
    from storage import device_channel_registry as registry
    with get_cached_sqlite_engine().connect() as db:
        assert db.scalar(select(registry.observations.c.subject)) == 'person'
        with pytest.raises(MobileError, match='link_revoked'):
            registry.known_device(db, token, int(time.time()))
        with pytest.raises(MobileError, match='device_unauthorized'):
            registry.precheck_redeem(db, pending, replacement, token, int(time.time()))


@pytest.mark.parametrize('instance,binding', [('foreign', 'binding'), ('instance', 'foreign')])
def test_foreign_signed_scope_cannot_issue(enrollment, instance, binding, monkeypatch):
    viewer = (binding, *enrollment[1:])
    monkeypatch.setattr(devices, 'live_owner', lambda _: pytest.fail('unexpected Cloud call'))
    with pytest.raises(MobileError, match='instance_not_eligible'):
        devices.issue_link(viewer, instance, {'challenge': candidate()[1]})


def test_pairing_change_invalidates_pending_issuance(enrollment, monkeypatch):
    token, challenge = candidate()
    code = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
    monkeypatch.setattr(devices, 'pairing_epoch', lambda _: 'next')
    with pytest.raises(MobileError, match='device_unauthorized'):
        devices.redeem_link({'code': code, 'credential': token}, None)


def test_two_accounts_linking_one_installation_keep_independent_credentials(enrollment, monkeypatch):
    from storage import device_channel_registry as registry, device_registry

    now = int(time.time())
    report = {'installation_id': 'same-hardware', 'kind': 'iphone_app', 'display_name': 'One phone'}
    viewers = []
    for subject in ['a', 'b']:
        sid = 'signed-' + subject
        with get_cached_sqlite_engine().begin() as db:
            db.execute(remote_device_sessions.insert().values(session_id=sid, binding='binding', subject=subject,
                email='fixture@example.invalid', login_role='member', device_id=sid, identity_source='session',
                kind='browser', signed_in_at=now, last_active_at=now, cookie_exp=now+900, expires_at=now+900))
        assert device_registry.describe_self('binding', subject, sid, report, now) == 200
        viewers.append(('binding', subject, False, sid))

    def issue_for(viewer, *, rotate=False):
        token, challenge = candidate()
        data = {'challenge': challenge, **({'mode': 'rotate'} if rotate else {})}
        return token, devices.issue_link(viewer, 'instance', data)['code']

    a, b = viewers
    token_a, code_a = issue_for(a)
    token_b, code_b = issue_for(b)  # A different issuer is not an instance transfer.
    link_a = devices.redeem_link({'code': code_a, 'credential': token_a}, None)
    # A's bearer is not adoption authority for B's signed installation.
    with pytest.raises(MobileError, match='device_unauthorized'):
        devices.redeem_link({'code': code_b, 'credential': token_b}, token_a)
    link_b = devices.redeem_link({'code': code_b, 'credential': token_b}, None)
    assert link_a['device_id'] != link_b['device_id'] and link_a['link_epoch'] != link_b['link_epoch']
    # A grant on the other installation is not a reason to open Health storage for this candidate.
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().where(registry.links.c.subject == a[1]).values(grant_id='foreign-grant'))
    monkeypatch.setattr(devices, '_existing_store', lambda: pytest.fail('opened another account’s Health store'))
    recovered = devices.report_manifest(token_b, {'contract': 1, 'app_version': '1', 'os_version': '1',
                                                 'timezone': 'UTC', 'capabilities': {}})
    assert (recovered['device_id'], recovered['link_epoch']) == (link_b['device_id'], link_b['link_epoch'])
    assert 'grant_id' not in recovered and 'history' not in recovered
    replacement, admission = issue_for(b, rotate=True)
    rotation = {'code': admission, 'credential': replacement}
    with pytest.raises(MobileError, match='link_exists'):
        devices.redeem_link(rotation, token_a)
    assert devices.redeem_link(rotation, token_b) == link_b
    with get_cached_sqlite_engine().begin() as db:
        db.exec_driver_sql('BEGIN IMMEDIATE')
        now = int(time.time())  # Check activity after enrollment and rotation, not at installation time.
        assert registry.close_admission(db, token_a, now, code=admission) == []
        assert registry.known_device(db, token_a, now)['subject'] == 'a'
        assert registry.known_device(db, replacement, now)['subject'] == 'b'
        registry.close_admission(db, replacement, now)
        assert registry.known_device(db, token_a, now)['epoch'] == link_a['link_epoch']


def test_invalid_prior_never_prepares_proof_or_opens_private_store(enrollment, monkeypatch):
    token, challenge = candidate()
    code = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
    data = {'credential': token, 'code': code}
    with monkeypatch.context() as guard:
        guard.setattr(devices, 'live_owner', lambda _: pytest.fail('owner lookup'))
        guard.setattr(devices, '_existing_store', lambda: pytest.fail('private lookup'))
        with pytest.raises(MobileError, match='device_unauthorized'):
            devices.redeem_link(data, candidate()[0])
    devices.redeem_link(data, None)
    rotated, challenge = candidate()
    code = devices.issue_link(enrollment, 'instance', {'challenge': challenge, 'mode': 'rotate'})['code']
    monkeypatch.setattr(devices, 'live_owner', lambda _: pytest.fail('owner lookup'))
    monkeypatch.setattr(devices, '_existing_store', lambda: pytest.fail('private lookup'))
    for prior in (None, candidate()[0]):
        with pytest.raises(MobileError, match='link_exists'):
            devices.redeem_link({'code': code, 'credential': rotated}, prior)


def test_unknown_bootstrap_neither_prepares_proof_nor_opens_private_store(enrollment, monkeypatch):
    monkeypatch.setattr(devices,'live_owner',lambda c:pytest.fail('unexpected owner call'))
    monkeypatch.setattr(devices,'_existing_store',lambda:pytest.fail('unexpected private store'))
    token, _ = candidate()
    with pytest.raises(MobileError,match='device_unauthorized'):
        devices.redeem_link({'code':secrets.token_urlsafe(32),'credential':token},None)
    with pytest.raises(MobileError,match='unknown_credential'):
        devices.report_manifest(token,{})


@pytest.mark.asyncio
@pytest.mark.parametrize('secure_issue, enforce_on_rotation', [(False, True), (True, False)])
async def test_redemption_records_ingress_for_each_credential(enrollment, monkeypatch, secure_issue, enforce_on_rotation):
    import httpx
    from core import device_channel_release
    from vibe.direct_ingress import DirectIngressGuard
    from vibe.ui_compat import CompatApp

    async def ticket():
        return 'fixture'

    monkeypatch.setattr(ui_server, 'device_listener_ticket', ticket)
    app = CompatApp()
    routes.register_device_channel_routes(app)
    guard = DirectIngressGuard(app, hostname='instance.example.invalid')
    registry = devices.registry

    def issuance(token):
        with get_cached_sqlite_engine().connect() as db:
            return db.execute(select(registry.digests.c.state, registry.digests.c.secure_issued_at).where(
                registry.digests.c.digest == registry.digest(token),
            )).one()

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://instance.example.invalid') as ordinary,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=guard), base_url='https://instance.example.invalid') as direct,
    ):
        old, challenge = candidate()
        code = devices.issue_link(enrollment, 'instance', {'challenge': challenge})['code']
        assert issuance(old) == ('open', None)
        issued = await (direct if secure_issue else ordinary).post(
            routes.REDEEM_PATH, headers={'vibe-direct-ingress': 'true'},
            json={'code': code, 'credential': old},
        )
        assert issued.status_code == 200, issued.text
        linked = issued.json()
        state, issued_at = issuance(old)
        assert state == 'installed'
        assert (issued_at is not None) is secure_issue

        new, challenge = candidate()
        code = devices.issue_link(enrollment, 'instance', {'challenge': challenge, 'mode': 'rotate'})['code']
        monkeypatch.setattr(device_channel_release, 'REQUIRE_DIRECT_INGRESS_FOR_NATIVE_DEVICE_CHANNEL', enforce_on_rotation)
        rotated = await direct.post(routes.REDEEM_PATH, headers={'Authorization': 'Bearer ' + old},
                                    json={'code': code, 'credential': new})
        assert rotated.status_code == 200, rotated.text
        assert rotated.json() == linked
        assert issuance(old)[0] == 'retired'
        state, rotated_at = issuance(new)
        assert state == 'installed' and rotated_at > 0

        monkeypatch.setattr(device_channel_release, 'REQUIRE_DIRECT_INGRESS_FOR_NATIVE_DEVICE_CHANNEL', False)
        manifest = {'contract': 1, 'app_version': '1', 'os_version': '1', 'timezone': 'UTC', 'capabilities': {}}
        reported = await ordinary.put(routes.MANIFEST_PATH, headers={'Authorization': 'Bearer ' + new}, json=manifest)
        assert reported.status_code == 200, reported.text
        assert issuance(new) == ('installed', rotated_at)

        replacement, challenge = candidate()
        code = devices.issue_link(enrollment, 'instance', {'challenge': challenge, 'mode': 'rotate'})['code']
        rotated = await ordinary.post(routes.REDEEM_PATH, headers={'Authorization': 'Bearer ' + new},
                                      json={'code': code, 'credential': replacement})
        assert rotated.status_code == 200, rotated.text
        assert rotated.json() == linked
        assert issuance(replacement) == ('installed', None)
        with get_cached_sqlite_engine().connect() as db:
            for retired in (old, new):
                with pytest.raises(MobileError, match='link_revoked'):
                    registry.known_device(db, retired, int(time.time()))
            assert registry.known_device(db, replacement, int(time.time()))['epoch'] == linked['link_epoch']
