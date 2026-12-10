"""The live owner, proof witness and acting account are independent."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from core import inbox_events, scheduled_tasks, web_push
from core.handlers import device_schedule as schedule, device_schedule_recovery as recovery, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_push_registry as pushes, mobile_read_proof as proof
from storage import project_access_service as acl, projects_service, resource_access_service as access, web_push_service
from storage.db import get_cached_sqlite_engine
from storage.models import agent_runs, agent_sessions, remote_access_authorizations as authorizations
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_paired_origin
from tests.device_channel_fixture import accept_instance_account
from tests.test_device_link_read_proof import channel as channel, enroll, validated
from tests.test_projects_service import _restrict_project_to
from vibe import permissions
from vibe.authorization import AuthorizationContext


pytestmark = [pytest.mark.no_sqlite_template, pytest.mark.parametrize('channel', ['started'], indirect=True)]

MANIFEST = {'contract': 1, 'app_version': '1', 'os_version': '1', 'timezone': 'UTC',
            'capabilities': {'alarm': 'authorized'}}
POLL = {'wait_seconds': 0, 'allow_create': True, 'exclude': []}


def args(title):
    return {'title': title, 'at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}


def installation(channel, subject, device, role='viewer'):
    cfg, viewer, calls = channel
    sid = 'signed-' + device
    with get_cached_sqlite_engine().begin() as db:
        original = db.execute(registry.sessions.select().where(registry.sessions.c.session_id == viewer[3])).mappings().one()
        db.execute(registry.sessions.insert().values({**original, 'subject': subject, 'session_id': sid, 'device_id': device,
            'login_role': role, 'email': subject + '@example.invalid', 'display_name': device}))
    return cfg, (viewer[0], subject, role == 'owner', sid), calls


def newest_witness(device):
    now = int(time.time())
    with get_cached_sqlite_engine().begin() as db:
        db.execute(registry.links.update().values(last_seen=now-10))
        db.execute(registry.links.update().where(registry.links.c.device_id == device).values(last_seen=now))


@pytest.mark.parametrize('owner_linked', [True, False])
def test_empty_slot_member_witness_is_not_the_cloud_owner(channel, monkeypatch, owner_linked):
    cfg, owner, _ = channel
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    if owner_linked:
        token, _ = enroll(channel)
        devices.report_manifest(token, MANIFEST)
    member, epoch = enroll(installation(channel, 'A', 'witness'))
    newest_witness('witness')
    assert not proof._slot() and proof.prepare_schedule_proof()
    observed = validated(cfg)
    assert (observed.owner_subject, observed.witness_subject, observed.witness_device, observed.witness_epoch) == (
        owner[1], 'A', 'witness', epoch)
    if owner_linked:
        req = devices.create_request(devices.invocation(), 'alarm.create', args('Owner work'))['request']
        assert req['device_id'] == 'phone'
        assert schedule.claim_once(member, {**POLL, 'request_id': req['id']}, open_source=devices.invocation().open_source) == {'requests': []}
        assert schedule.claim_once(token, POLL, open_source=devices.invocation().open_source)['requests'][0]['args']['title'] == 'Owner work'


def test_disclosure_and_callback_use_target_and_initiator_not_witness(channel, tmp_path, monkeypatch):
    cfg, owner, _ = channel
    instance = cfg.remote_access.vibe_cloud.instance_id
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    from core import computer_use
    monkeypatch.setattr(computer_use, 'desktop_computer_use_shell_is_live', lambda: False)
    with serving_paired_origin(monkeypatch, cfg):
        witness, _ = enroll(installation(channel, 'A', 'witness'))
        target, epoch = enroll(installation(channel, 'B', 'target'))
        same_account, _ = enroll(installation(channel, 'B', 'second-target'))
        devices.report_manifest(witness, MANIFEST)
        devices.report_manifest(target, MANIFEST)
        devices.report_manifest(same_account, MANIFEST)
        installation(channel, owner[1], 'never-linked', 'owner')
        newest_witness('witness')
        assert proof.prepare_schedule_proof() and validated(cfg).witness_subject == 'A'
        caller = replace(devices.invocation(), session_id='origin', authority=AuthorizationContext(instance_role='member', instance_id=instance,
            subject='B', email='invoker@example.invalid', instance_kind='personal', instance_access_source='email', is_remote=True))
        engine = get_cached_sqlite_engine()
        with engine.begin() as db:
            project = projects_service.create_project(db, str(tmp_path))['id']
            stamp = '2026-01-01T00:00:00Z'
            db.execute(agent_sessions.insert().values(id='origin', agent_backend='fixture', agent_variant='default',
                session_anchor='origin', native_session_id='origin', status='active', metadata_json='{}',
                scope_id=acl.project_scope_id(project), created_at=stamp, updated_at=stamp))
            endpoint = 'https://avibe.bot/api/push/apns/' + 'b' * 43
            sub = web_push_service.upsert_subscription(db, user_key='remote:B', device_id='target-push',
                payload={'endpoint': endpoint, 'keys': {'p256dh': 'fixture', 'auth': 'fixture'}})
            pushes.attest(db, sub, 'signed-target', owner[0], 'B', 'target', 'B@example.invalid', 'viewer')
        phones = {d['id']: d for d in devices.list_devices(caller)['devices'] if d['kind'] != 'host'}
        assert set(phones) == {'target', 'second-target'} and phones['target']['reach'] == 'push'
        with pytest.raises(MobileError, match='device_required') as choice:
            devices.create_request(caller, 'alarm.create', args('Ambiguous'))
        assert {d['id'] for d in choice.value.details['candidates']} == set(phones)

        handoffs, deliveries = [], []
        accept_instance_account(instance, 'B', 'viewer')
        def transport(*, subscription, payload, admit_payload):
            assert subscription['endpoint'] == endpoint and payload is None
            handoffs.append(True)
            with engine.begin() as db:
                _restrict_project_to(db, project, caller.authority.email)  # Only the invoking email still matches.
            deliveries.append(admit_payload())
        monkeypatch.setattr(web_push, 'send_web_push', transport)
        req = devices.create_request(caller, 'alarm.create', args('Only the target may see this'), device='target')['request']
        assert handoffs == [True] and not deliveries and not req['notified']
        assert schedule.claim_once(target, POLL, open_source=devices.invocation().open_source) == {'requests': []}
        assert devices.show_request(caller, req['id'])['request']['state'] == 'waiting_for_device'

        # End only the witness. B is still the same phone, but a new proof is required.
        with engine.begin() as db:
            registry.end_signed_scope(db, owner[0], 'A', owner=False, caller='signed-witness', device_id='witness',
                                      keeper_device=None, now=int(time.time()))
            assert registry.known_device(db, target, int(time.time()))['epoch'] == epoch
        assert validated(cfg) is None and proof.prepare_schedule_proof() and validated(cfg).witness_subject == 'B'
        with engine.begin() as db:
            assert acl.apply_project_access_intent(db, {'project_id': project, 'revision': 2, 'mode': 'inherit',
                                                        'bindings': []}).outcome == 'applied'
        assert schedule.claim_once(target, POLL, open_source=devices.invocation().open_source)['requests'][0]['args']['title'] == 'Only the target may see this'
        other = replace(caller, session_id=None)
        devices.cancel_request(other, req['id'])
        recovery.recover_paired(scheduled_tasks.TaskExecutionStore())
        with engine.connect() as db:
            run = db.execute(agent_runs.select().where(agent_runs.c.source_actor == 'device:' + req['id'])).mappings().one()
            saved = json.loads(run['metadata_json'])[access.RESOURCE_USER_CONTEXT_METADATA_KEY]
            assert (saved['sub'], saved['email'], saved['vibe_instance_role']) == ('B', 'invoker@example.invalid', 'member')


@pytest.mark.parametrize('bad', ['missing', 'revoked', 'wrong_scope', 'malformed_claims', 'wrong_claim_instance',
                                 'kindless', 'unreadable_time'])
def test_no_title_lease_without_accepted_target_account(channel, monkeypatch, bad):
    cfg, _, _ = channel
    instance = cfg.remote_access.vibe_cloud.instance_id
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    target, _ = enroll(installation(channel, 'B', 'target'))
    devices.report_manifest(target, MANIFEST)
    caller = replace(devices.invocation(), authority=AuthorizationContext(instance_role='member', instance_id=instance,
        subject='B', email='B@example.invalid', instance_kind='personal', instance_access_source='email', is_remote=True))
    req = devices.create_request(caller, 'alarm.create', args('Scoped title'))['request']
    if bad != 'missing':
        ref = accept_instance_account(instance, 'B', 'viewer')
        with get_cached_sqlite_engine().begin() as db:
            key = authorizations.c.id == ref
            if bad in ('wrong_claim_instance', 'kindless', 'unreadable_time'):
                claims = json.loads(db.scalar(authorizations.select().with_only_columns(authorizations.c.claims_json).where(key)))
                if bad == 'wrong_claim_instance':
                    claims['vibe_instance_id'] = 'another-instance'
                elif bad == 'kindless':
                    claims.pop('vibe_instance_kind')
                else:
                    claims['claims_issued_at'] = float('inf')
                values = {'claims_json': json.dumps(claims)}
            else:
                values = {'revoked': {'authorization_state': 'revoked'}, 'wrong_scope': {'scope_kind': 'show_page'},
                          'malformed_claims': {'claims_json': '{'}}[bad]
            db.execute(authorizations.update().where(key).values(**values))
    assert schedule.claim_once(target, POLL, open_source=devices.invocation().open_source) == {'requests': []}
    accept_instance_account(instance, 'B', 'viewer')
    assert schedule.claim_once(target, POLL, open_source=devices.invocation().open_source)['requests'][0]['id'] == req['id']


def test_contrary_get_fences_whole_pool_even_after_slot_veto(channel, monkeypatch):
    cfg, _, _ = channel
    credentials = [enroll(installation(channel, account, account))[0] for account in ('A', 'B')]
    assert proof.prepare_schedule_proof()
    get = permissions._get_current_permissions
    def transfer(config):
        proof.observe(None)  # In flight; neither deleting the slot nor keeping it can undo the observation.
        result = get(config)
        result.projection['access']['owner']['user_id'] = 'A'  # An old-pool member becomes the owner.
        return result
    monkeypatch.setattr(permissions, '_get_current_permissions', transfer)
    assert not proof.refresh_service_proof(periodic=True) and not validated(cfg)
    with get_cached_sqlite_engine().connect() as db:
        for token in credentials:
            with pytest.raises(MobileError, match='link_revoked'):
                registry.known_device(db, token, int(time.time()))
