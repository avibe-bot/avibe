"""D1: a schedule witness proves the instance, not authority over every phone."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from core import inbox_events
from core.handlers import device_discovery, device_schedule as schedule, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_link_read_proof, mobile_read_proof as proof
from storage.db import get_cached_sqlite_engine
from storage.device_cutover import open_paired_source
from storage.models import agent_sessions
from storage.remote_access_authorization_service import load_scoped_in_transaction
from storage.resource_access_service import metadata_with_resource_user_context
from tests.device_channel_fixture import accept_instance_account
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_paired_origin
from tests.test_device_health_consent import Phone
from tests.test_device_link_read_proof import channel as channel, enroll, validated  # noqa: F401
from tests.test_mobile_health_owner_subject import SUBJECT
from vibe import device_storage_state, permissions, ui_device_channel_routes as routes
from vibe.authorization import context_from_session_payload
from vibe.cli_device_channel import present_devices
from vibe.remote_access import accepted_link_account_context


@pytest.fixture(params=['personal', 'organization'])
def instance(fresh_paired_home, channel, monkeypatch, request):
    cfg, viewer, calls = channel
    kind = request.param
    cfg.remote_access.vibe_cloud.instance_kind = kind
    cfg.save()
    instance_id = cfg.remote_access.vibe_cloud.instance_id
    accept_instance_account(instance_id, SUBJECT, 'owner', kind=kind)
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_storage_state, 'current_state', lambda: device_storage_state.READY)
    return cfg, viewer, calls


def _phone(instance, monkeypatch, *, member=False):
    cfg, owner, calls = instance
    if member:
        sid, subject, device = 'member-sid', 'member-account', 'member-phone'
        with get_cached_sqlite_engine().begin() as db:
            record = db.execute(registry.sessions.select().where(registry.sessions.c.session_id == owner[3])).mappings().one()
            db.execute(registry.sessions.insert().values(
                {**record, 'subject': subject, 'session_id': sid, 'device_id': device,
                 'display_name': 'Member phone', 'login_role': 'member'}))
        viewer = (owner[0], subject, False, sid)
    else:
        viewer, subject, device = owner, SUBJECT, 'phone'
    kind = cfg.remote_access.vibe_cloud.instance_kind
    instance_id = cfg.remote_access.vibe_cloud.instance_id
    accept_instance_account(instance_id, subject, 'member' if member else 'owner', kind=kind)
    with get_cached_sqlite_engine().connect() as db:
        accepted = load_scoped_in_transaction(db, instance_id=instance_id, subject=subject,
                                              scope_kind='instance', scope_ref=instance_id)
    auth = context_from_session_payload({**accepted['claims'], 'sub': subject, 'email': accepted['email']})
    if member:
        assert accepted_link_account_context(cfg, accepted, binding_gate=True) == auth
        assert accepted_link_account_context(cfg, accepted, binding_gate=False) is None
        with get_cached_sqlite_engine().begin() as db:
            db.execute(agent_sessions.insert().values(
                id='member-session', agent_backend='fixture', agent_variant='default', session_anchor='member-session',
                native_session_id='member-session', status='active',
                metadata_json=json.dumps(metadata_with_resource_user_context(None, auth)),
                created_at='2026-01-01T00:00:00Z', updated_at='2026-01-01T00:00:00Z'))
    token, _ = enroll((cfg, viewer, calls))
    devices.report_manifest(token, {'contract': 1, 'app_version': '1', 'os_version': '1', 'timezone': 'UTC',
                                    'capabilities': {'alarm': 'authorized', 'reminder': 'authorized', 'health': 'available'}})
    return schedule.Invocation('member-session' if member else None, auth, open_paired_source), device, token


def _args(title):
    return {'title': title, 'at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}


def _claim(token, rid, *, post=None):
    data = {'wait_seconds': 0, 'allow_create': True, 'exclude': [], 'request_id': rid}
    if post:
        response = post(routes.CLAIM_PATH, data, token)
        assert response.status_code == 200, response.text
        return response.json()['requests']
    return schedule.claim_once(token, data, open_source=open_paired_source)['requests']


def _finish(token, claim, *, post=None):
    data = {k: claim[k] for k in ('id', 'item_id', 'generation', 'lease_token', 'operation')}
    canceled = claim['operation'] == 'alarm.cancel'
    data['receipt'] = dict(contract=1, requestId=claim['id'], operationId=claim['item_id'], kind='alarm',
                           state='cancelled' if canceled else 'scheduled', systemIdentifier='test-id',
                           fireAt=None if canceled else claim['args']['fire_at'], timeZone='UTC',
                           authorization='authorized', error=None)
    if post:
        response = post(routes.RESULT_PATH, data, token)
        assert response.status_code == 200, response.text
        return response.json()['state']
    return schedule.result(token, data, open_source=open_paired_source)['state']


def _expire_proof():
    record = proof._slot()
    assert record
    proof.write_atomic(proof._path(), json.dumps({**record, 'verified': record['verified'] - 181}))


def _ids(ctx):
    return [row['id'] for row in devices.list_devices(ctx)['devices']]


def _refusal(fn, *args, **kwargs):
    with pytest.raises(MobileError) as raised:
        fn(*args, **kwargs)
    err = raised.value
    return err.code, err.status, err.details


def test_no_link_needs_neither_issuer_nor_private_store(instance, monkeypatch):
    cfg, _, calls = instance
    assert not calls
    monkeypatch.setattr(schedule, 'MobileStore', lambda *a, **k: pytest.fail('opened private store'))
    monkeypatch.setattr(proof, 'MobileStore', lambda *a, **k: pytest.fail('opened proof private store'))
    assert _ids(devices.invocation()) == ['host']
    assert calls == [] and validated(cfg) is None
    with devices._preflight_read() as reg:
        assert open_paired_source(reg).existing_store() is None


def test_account_owned_member_phone_claims_and_settles_on_real_native_routes(instance, monkeypatch):
    import httpx

    cfg, _, calls = instance
    member, target, token = _phone(instance, monkeypatch, member=True)
    with serving_paired_origin(monkeypatch, cfg) as (origin, _):
        with httpx.Client(base_url=origin, trust_env=False, timeout=10) as client:
            def post(route, body, phone):
                return client.post(route, json=body, headers={'Authorization': 'Bearer ' + phone})

            calls.clear()
            assert _ids(member) == ['host', target]
            assert validated(cfg).owner_subject == SUBJECT and len(calls) == 1
            assert ('health' in devices.list_devices(member)['devices'][1]['capabilities']) is (
                cfg.remote_access.vibe_cloud.instance_kind == 'personal')
            req = devices.create_request(member, 'alarm.create', _args('Réveil du membre'))['request']
            claim, = _claim(token, req['id'], post=post)
            assert claim['args']['title'] == 'Réveil du membre'
            assert _finish(token, claim, post=post) == 'done'
            item, = devices.list_items(member, 'alarm')['items']
            assert item['id'] == req['id'] and item['state'] == 'set'
            cancel = devices.cancel_item(member, 'alarm', item['id'])['request']
            removal, = _claim(token, cancel['id'], post=post)
            assert removal['operation'] == 'alarm.cancel'
            assert _finish(token, removal, post=post) == 'done'


@pytest.mark.parametrize('member', [False, True])
def test_deferred_push_exempts_only_personal_owner(instance, monkeypatch, member):
    """A schedule proof can outlive a cut that arrives after title selection."""
    from core import web_push
    from storage import device_push_registry
    from vibe import binding_cut, binding_health

    cfg = instance[0]
    ctx, phone, _ = _phone(instance, monkeypatch, member=member)
    monkeypatch.setattr(binding_cut, 'latest', None)
    target = dict(id=1, _delivery_generation=1, user_key='remote:' + ctx.authority.subject,
                  endpoint='https://example.invalid', auth='test', p256dh='key')
    monkeypatch.setattr(device_push_registry, 'exact_native_target', lambda *_: target)
    sent = []

    def deliver(*, subscription, payload, admit_payload):
        assert payload is None
        if not sent:
            binding_health.observe_answer(cfg, binding_health.before_question(), ending=True)
        encoded, _ = admit_payload()
        sent.append(json.loads(encoded)['intent']['title'])

    monkeypatch.setattr(web_push, 'send_web_push', deliver)
    req = devices.create_request(ctx, 'alarm.create', _args('After cut'), device=phone)['request']
    assert binding_health.member_push_held(cfg)
    exempt = not member and cfg.remote_access.vibe_cloud.instance_kind == 'personal'
    assert req['notified'] is exempt
    assert sent == (['After cut'] if exempt else [])


def test_expired_proof_degrades_list_and_refuses_create(instance, monkeypatch):
    _phone(instance, monkeypatch)
    ctx = devices.invocation()
    assert _ids(ctx) == ['host', 'phone']
    _expire_proof()
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda _: SimpleNamespace(source='cache'))
    result = devices.list_devices(ctx)
    assert [row['id'] for row in result['devices']] == ['host']
    assert result['phones'] == {'state': 'unavailable', 'reason': 'instance_eligibility_unavailable'}
    assert 'could not check iPhones' in present_devices(result)['next']
    assert _refusal(devices.create_request, ctx, 'alarm.create', _args('Not sent'))[:2] == (
        'instance_eligibility_unavailable', 503)
    assert validated(instance[0]) is None


def test_discovery_propagates_other_phone_errors(instance, monkeypatch):
    _phone(instance, monkeypatch)

    def unrelated(*_):
        raise MobileError('instance_access_forbidden', 403)

    monkeypatch.setattr(device_discovery, '_linked_phones', unrelated)
    assert _refusal(devices.list_devices, devices.invocation())[:2] == ('instance_access_forbidden', 403)


def test_account_isolation_applies_before_target_evidence_and_to_immutable_records(instance, monkeypatch):
    _, _, token = _phone(instance, monkeypatch)
    member, member_device, _ = _phone(instance, monkeypatch, member=True)
    local = devices.invocation()
    assert _ids(member) == ['host', member_device]
    assert _ids(local) == ['host', 'phone']
    owner_req = devices.create_request(local, 'alarm.create', _args('Owner only'))['request']
    claim, = _claim(token, owner_req['id'])
    assert _finish(token, claim) == 'done'
    member_req = devices.create_request(member, 'alarm.create', _args('Member only'))['request']
    assert devices.show_request(member, member_req['id'])['request']['id'] == member_req['id']
    assert [item['id'] for item in devices.list_items(member, 'alarm')['items']] == [member_req['id']]
    assert devices.list_items(member, 'alarm', device='phone') == devices.list_items(member, 'alarm', device='missing')
    assert devices.list_items(local, 'alarm')['items'][0]['id'] == owner_req['id']
    for device in ['phone', 'missing']:
        assert _refusal(devices.create_request, member, 'alarm.create', _args('Not sent'), device=device) == (
            'device_unavailable', 409, None)
    for caller, foreign_req in [(member, owner_req), (local, member_req)]:
        for fn, args, code in [
            (devices.show_request, (), 'request_not_found'),
            (devices.wait_request, (0,), 'request_not_found'),
            (devices.cancel_request, (), 'request_not_found'),
        ]:
            assert _refusal(fn, caller, foreign_req['id'], *args) == _refusal(fn, caller, 'missing', *args) == (
                code, 404, None)
    for device in [None, 'phone', 'missing']:
        for item in [owner_req['id'], 'missing']:
            assert _refusal(devices.cancel_item, member, 'alarm', item, device=device) == ('item_not_found', 404, None)
    # An indeterminate foreign row must not take an ID-specific error path.
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().where(registry.links.c.subject == SUBJECT).values(last_seen=2**60))
    assert _refusal(devices.create_request, member, 'alarm.create', _args('Not sent'), device='phone') == (
        'device_unavailable', 409, None)


@pytest.mark.parametrize('change', ['sign-out', 'revoke'])
def test_held_poll_rechecks_link_after_revocation(instance, monkeypatch, change):
    _phone(instance, monkeypatch)
    member, _, token = _phone(instance, monkeypatch, member=True)
    parked, wake = Event(), Event()

    def wait(*_):
        parked.set()
        assert wake.wait(10)

    monkeypatch.setattr(schedule.device_poll_wake, 'wait', wait)
    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(schedule.claim_once, token, {'wait_seconds': 20, 'allow_create': True, 'exclude': []},
                               open_source=open_paired_source)
        try:
            assert parked.wait(10)
            devices.create_request(member, 'alarm.create', _args('Never released'))
            now = int(time.time())
            if change == 'sign-out':
                from storage import device_registry
                device_registry.sign_out(instance[1][0], member.authority.subject, owner=False, caller='member-sid',
                                         device_id='member-phone', now=now, lifetime=3600)
            else:
                with get_cached_sqlite_engine().begin() as db:
                    registry.revoke(db, registry.links.c.subject == member.authority.subject, now)
        finally:
            wake.set()
        with pytest.raises(MobileError, match='link_revoked'):
            future.result(timeout=10)


def test_live_owner_transfer_fences_both_accounts(instance, monkeypatch):
    _, _, token = _phone(instance, monkeypatch)
    member, _, member_token = _phone(instance, monkeypatch, member=True)
    local = devices.invocation()
    assert _ids(local) == ['host', 'phone']
    _expire_proof()
    cfg, _, _ = instance
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda _: SimpleNamespace(
        source='live', projection={'instance': {'id': cfg.remote_access.vibe_cloud.instance_id},
                                   'access': {'owner': {'user_id': 'successor', 'email': 'new@example.invalid'}}}))
    assert _ids(member) == ['host']
    assert validated(cfg) is None
    for credential in (token, member_token):
        assert _refusal(_claim, credential, 'missing')[:2] == ('link_revoked', 403)


@pytest.mark.parametrize('instance', ['organization'], indirect=True)
def test_organization_health_refuses_before_storage_or_cloud_and_allows_cleanup(instance, monkeypatch):
    from core.handlers import device_health_service as health

    _, _, token = _phone(instance, monkeypatch)
    ctx = devices.invocation()
    with monkeypatch.context() as guard:
        def unexpected(*a, **k):
            pytest.fail('opened Health store, resolved producer, or called issuer')

        guard.setattr(health, 'MobileStore', unexpected)
        guard.setattr(devices, '_existing_store', unexpected)
        guard.setattr(permissions, '_get_current_permissions', unexpected)
        guarded = schedule.Invocation(ctx.session_id, ctx.authority, unexpected)
        for fn, args in [
            (devices.create_request, (guarded, 'health.connect', {})),
            (devices.create_request, (guarded, 'health.refresh', {'metrics': ['steps']})),
            (devices.health_read, (guarded, ['steps'])),
            (devices.health_status, (guarded,)),
            (devices.issue_health_approval, (ctx.authority, instance[1], {})),
            (devices.consume_health_consent, (token, {})),
            (devices.upload_health_days, (token, {})),
        ]:
            assert _refusal(fn, *args) == ('health_unavailable_on_organization', 409, None)
    assert devices.disconnect_health(ctx)['disconnected'] is False
    assert devices.erase_health(ctx) == {'purged': True}


@pytest.mark.parametrize('instance', ['personal'], indirect=True)
def test_organization_cleanup_can_remove_preexisting_health_grant_and_days(instance, monkeypatch):
    signed, device, token = _phone(instance, monkeypatch)
    with devices._preflight_read() as reg:
        row = registry.known_device(reg, token, int(time.time()))
    ctx = devices.invocation()
    devices.create_request(ctx, 'health.connect', {}, device=device)
    phone = Phone(instance[1], device, signed.authority, token=token, epoch=row['epoch'], paired=True)
    _, _, grant = phone.setup(['steps'])
    phone.upload(grant, 1, ['steps'])
    with devices._preflight_read() as reg:
        private = open_paired_source(reg).mobile_store()
    with private.transaction(read_only=True) as db:
        assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0

    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.instance_kind = 'organization'
    cfg.save()
    assert _refusal(devices.health_status, ctx)[:2] == ('health_unavailable_on_organization', 409)
    assert 'grant_id' not in devices.report_manifest(token, json.loads(row['manifest']))
    assert devices.disconnect_health(ctx)['disconnected'] is True
    with private.transaction(read_only=True) as db:
        assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
    assert devices.erase_health(ctx) == {'purged': True}
    with private.transaction(read_only=True) as db:
        assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] == 0


@pytest.mark.parametrize('instance', ['organization'], indirect=True)
def test_organization_service_and_cli_subprocess_report_phone_availability(instance, fresh_paired_home, monkeypatch):
    cfg, _, calls = instance
    _phone(instance, monkeypatch)
    with serving_paired_origin(monkeypatch, cfg):
        calls.clear()
        assert device_link_read_proof.coordinated_refresh(
            None, periodic=True, open_source=lambda _: pytest.fail('resolved a Health producer'))
        assert len(calls) == 1 and proof._slot()['health'] is None
        root = Path(__file__).resolve().parents[1]
        assert fresh_paired_home != Path.home() / '.avibe'

        def run(*argv):
            result = subprocess.run(
                [sys.executable, '-c', 'from vibe.cli import main; main()', 'device', *argv],
                cwd=root, capture_output=True, text=True, timeout=20, check=False)
            output = json.loads(result.stdout if result.returncode == 0 else result.stderr)
            return result.returncode, output

        rc, body = run('list')
        assert rc == 0 and body['ok']
        assert [row['id'] for row in body['devices']] == ['host', 'phone']
        assert 'health' not in body['devices'][1]['capabilities']
        print(json.dumps({**body, 'devices': [{**body['devices'][0], 'name': '<isolated host>'}, body['devices'][1]]}))
        _expire_proof()
        monkeypatch.setattr(permissions, '_get_current_permissions', lambda _: SimpleNamespace(source='cache'))
        rc, body = run('list')
        assert rc == 0 and body['ok']
        assert [row['id'] for row in body['devices']] == ['host']
        assert body['phones'] == {'state': 'unavailable', 'reason': 'instance_eligibility_unavailable'}
        assert 'could not check iPhones' in body['next']
        # Record the sanitized, actual CLI output when run with pytest -s.
        print(json.dumps({**body, 'devices': [{**body['devices'][0], 'name': '<isolated host>'}]}))
        rc, body = run('alarm', 'create', '--at', _args('Not sent')['at'], '--title', 'Not sent')
        assert rc == 1 and body['code'] == 'instance_eligibility_unavailable' and body['next']
        rc, body = run('health', 'status')
        assert rc == 1 and body['code'] == 'health_unavailable_on_organization'
        assert 'personal Avibe instance' in body['next']
