"""Cloud deletion itself does not touch this home. Exercise the subsequent real publication and worker."""
import asyncio
from datetime import datetime, timezone
import ipaddress
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from core.scheduled_tasks import ScheduledTaskService
from storage.db import get_cached_sqlite_engine
from tests.test_device_health_consent import install, phones  # noqa: F401
from tests.test_mail_identity import synthetic_slots  # noqa: F401
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mobile_health import upload_payload
from tests.test_pairing_recovery import _response
from vibe import permissions, remote_access


def tick():
    service = ScheduledTaskService.__new__(ScheduledTaskService)
    service.controller = SimpleNamespace()
    service._run_runtime_sync = asyncio.to_thread
    asyncio.run(service._retry_retired_device_cleanup())


def days(store):
    with store.transaction(read_only=True) as db:
        return [tuple(row) for row in db.execute('SELECT * FROM health_days ORDER BY device_id, day')]


@pytest.fixture
def home(phones, install, monkeypatch, tmp_path):
    store, add = phones
    phone = add('owner', 'alpha').enroll()
    grant = phone.setup(['steps'])[2]
    day = datetime.now(timezone.utc).date().isoformat()
    with phone.writer() as w:
        body = dict(upload_payload(seq=1, day=day, names=['steps']), stream='recent', grant_id=grant)
        assert w.upload(phone.token, body)['accepted_seq'] == 1
    before = days(store)
    assert len(before) == 1 and '987654321' in str(before)
    member = add('member', 'beta').enroll()
    member.upload(member.setup(['steps'])[2], 1, ['steps'])
    before = days(store)
    assert len(before) == 2
    parent = paths.get_state_dir().resolve()
    assert parent.is_relative_to(tmp_path.resolve()) and store.path.is_relative_to(parent / 'mobile')
    result = SimpleNamespace(store=store, parent=parent, before=before, subject='other', source='live', calls=[])

    def issuer(cfg):
        instance = cfg.remote_access.vibe_cloud.instance_id
        result.calls.append(instance)
        owner = {'user_id': result.subject, 'email': 'renamed@example.test'}
        return SimpleNamespace(source=result.source, projection={'instance': {'id': instance}, 'access': {'owner': owner}})

    monkeypatch.setattr(permissions, '_get_current_permissions', issuer)
    monkeypatch.setattr(remote_access, '_resolve_pairing_backend_addresses',
                        lambda *_: (ipaddress.ip_address('93.184.216.34'),))
    from tests.test_instance_device_registry import ORIGIN
    monkeypatch.setattr(remote_access, '_json_request', lambda *a, **kw: dict(
        _response('inst_B'), public_url=ORIGIN, redirect_uri=ORIGIN + '/auth/callback'))
    monkeypatch.setattr(remote_access, 'start', lambda config: {'ok': True, 'running': True})
    monkeypatch.setattr(remote_access, 'status', lambda *a, **kw: {'ok': True, 'paired': True, 'running': True})
    monkeypatch.setattr(remote_access, 'connector_connects', lambda **kw: True)
    monkeypatch.setattr(remote_access, 'address_opens', lambda **kw: True)
    monkeypatch.setattr(remote_access, 'avibe_state', lambda **kw: 'running')
    monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
    return result


def rebind(home):
    result = remote_access.pair('new-key', 'https://avibe.bot')
    assert result['ok'], result.get('error')
    assert V2Config.load().remote_access.vibe_cloud.instance_id == 'inst_B'
    assert days(home.store) == home.before


@pytest.mark.parametrize('road', ['normal', 'absent', 'off'])
def test_same_person_keeps_every_day_under_new_name_key_and_instance(home, road):
    home.subject = 'owner'
    if road == 'absent':
        paths.get_config_path().unlink()
    elif road == 'off':
        cfg = V2Config.load()
        cfg.remote_access.vibe_cloud.enabled = False
        cfg.save()
        remote_access.rotate_session_secret(cfg)
    rebind(home)
    if road == 'off':
        cfg = V2Config.load()
        cfg.remote_access.vibe_cloud.enabled = True
        cfg.save()
    home.calls.clear()
    tick()
    assert 'inst_B' in home.calls
    assert days(home.store) == home.before


def test_member_can_clear_retained_days_after_the_same_owner_binds_again(home):
    # Preservation alone cannot tell whether the member can still erase the
    # previous instance's days. Check the actual rows, not a current read.
    import json
    from core.handlers import devices
    from storage.device_cutover import open_paired_source
    from storage import device_health_personal as personal, device_health_retirement as retire
    home.subject = 'owner'
    with home.store.transaction(read_only=True) as db:
        grants = [json.loads(r[0]) for r in db.execute('SELECT identity FROM channel_health_proposals')]
        member, = [g for g in grants if g['account'] == 'member']
    rebind(home)
    tick()
    with devices._live_transaction() as (reg, owner, _, _):
        assert owner.subject == member['owner'] and owner.instance != member['instance']
        order = personal.order(reg, owner, 'member', retire.paired(reg, open_paired_source), caller='devices')
    personal.finish(order, open_source=open_paired_source)
    assert days(home.store) == [r for r in home.before if r[0] != member['mobile']]
    with home.store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM devices WHERE id=?', (member['mobile'],)).fetchone()
        assert not db.execute('SELECT 1 FROM channel_health_proposals WHERE id=?', (member['id'],)).fetchone()


def test_enrollment_with_no_days_is_still_a_pool(home):
    with home.store.transaction() as db:
        db.execute('DELETE FROM health_days')
        assert db.execute('SELECT 1 FROM devices').fetchone()
    home.before = []
    rebind(home)
    tick()
    assert not home.store.path.exists()


def test_new_schedule_before_first_pass_keeps_the_pool_and_logs_once(home, caplog):
    from storage.device_health_handover import RETAINED

    rebind(home)
    binding = remote_access.device_binding(V2Config.load())
    with get_cached_sqlite_engine().begin() as reg:
        reg.exec_driver_sql('INSERT INTO device_schedule_links(operation_id,registry_binding) VALUES(?,?)',
                            ('new-operation', binding))
    with caplog.at_level('INFO', logger='storage.device_health_handover'):
        tick()
        tick()
    assert days(home.store) == home.before
    assert [r.message for r in caplog.records if r.name == 'storage.device_health_handover'] == [
        'Health handover: mixed or unattributed pool retained']
    with get_cached_sqlite_engine().connect() as reg:
        assert reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=?', (RETAINED,)).first()


def test_change_of_issuer_cannot_authorize_erasure(home):
    for key in ('new-key', 'again'):
        assert remote_access.pair(key, 'https://backend.test')['ok']
        tick()
        assert days(home.store) == home.before


def test_new_owner_loses_the_previous_pool_not_just_its_link(home, monkeypatch, tmp_path):
    rebind(home)
    tick()
    assert not home.store.path.exists() or not days(home.store)
    with get_cached_sqlite_engine().connect() as reg:
        assert not reg.exec_driver_sql('SELECT 1 FROM device_channel_links').first()
    assert not home.store.path.exists()
    assert not list(home.parent.glob('.device-retired-*'))
    restart_and_link(monkeypatch, tmp_path)


def restart_and_link(monkeypatch, tmp_path):
    from tests.fixtures.device_fresh_paired import started_pair
    from tests.test_device_health_consent import Phone
    from tests.test_instance_device_registry import login, mock_device_access
    from vibe.authorization import AuthorizationContext

    config = V2Config.load()
    mock_device_access(monkeypatch, {'other': ('owner', 'owner')})
    with started_pair(monkeypatch, config, test_root=tmp_path) as source:
        assert source.existing_store() is None
        cookie = login(config, 'other', 'owner', installation='second-phone')
        sid = remote_access.parse_session_identity(config, cookie)['browser_session_id']
        with get_cached_sqlite_engine().connect() as reg:
            device = reg.exec_driver_sql('SELECT device_id FROM remote_device_sessions WHERE session_id=?',
                                         (sid,)).scalar_one()
        ctx = AuthorizationContext(is_remote=True, subject='other', instance_id='inst_B', instance_role='owner',
                                   instance_kind='personal')
        phone = Phone((remote_access.device_binding(config), 'other', True, sid), device, ctx, paired=True).enroll()
        from core.handlers import devices
        from tests.test_device_health_service import connect
        grant = connect(phone, devices.invocation(), ['steps'])
        with phone.writer() as writer:
            day = datetime.now(timezone.utc).date().isoformat()
            payload = dict(upload_payload(seq=2, day=day, names=['steps']), stream='recent', grant_id=grant)
            assert writer.upload(phone.token, payload)['accepted_seq'] == 2
        assert len(days(source.mobile_store())) == 1


@pytest.mark.parametrize('second', [None, 'other'])
def test_mixed_pool_is_kept_and_logged_once(home, second, caplog):
    from storage.device_health_history_owner import HistoryOwner

    with home.store.transaction() as db:
        db.execute("INSERT INTO devices(id,credential_hash,instance_id,owner,owner_subject,name,app_version,metrics,"
                   "created_at,last_seen,revoked_at) SELECT 'second','second',instance_id,owner,?,name,app_version,"
                   "metrics,created_at,last_seen,last_seen FROM devices LIMIT 1", (second,))
        db.execute("INSERT INTO health_days SELECT 'second',metric,day,item,received_at FROM health_days LIMIT 1")
    home.before = days(home.store)
    assert len(home.before) == 3
    rebind(home)
    with caplog.at_level('INFO', logger='storage.device_health_handover'):
        tick()
        tick()
    assert [r.message for r in caplog.records if r.name == 'storage.device_health_handover'] == [
        'Health handover: mixed or unattributed pool retained']
    assert days(home.store) == home.before
    with get_cached_sqlite_engine().connect() as reg, home.store.transaction(read_only=True) as db:
        owner = HistoryOwner.capture(reg, 'inst_B', 'other', 'renamed@example.test')
        eligible, params = owner.predicate(db)
        assert not db.execute('SELECT h.item FROM health_days h JOIN devices d ON d.id=h.device_id '
                              f'WHERE {eligible}', params).fetchall()


@pytest.mark.parametrize('stage', ['detach', 'purge'])
def test_failed_cleanup_is_durable_and_a_new_scheduler_finishes(home, monkeypatch, stage, tmp_path):
    from storage import device_pool_erase as pool
    from storage.device_detach import Detachment
    from storage.device_cutover import CutoverNotReady, open_paired_source

    def denied(*args):
        raise PermissionError('busy')

    with monkeypatch.context() as blocked:
        blocked.setattr(Detachment, stage, denied)
        rebind(home)
        tick()
    with get_cached_sqlite_engine().connect() as reg:
        reg.exec_driver_sql('BEGIN')
        with pytest.raises(CutoverNotReady):
            open_paired_source(reg)
        retired = reg.exec_driver_sql('SELECT key FROM state_meta WHERE key GLOB ?', (pool.RETIRED + '*',)).all()
        assert len(retired) == int(stage == 'purge')
        assert (pool._get(reg, pool.INTENT) is not None) == (stage == 'detach')
    assert bool(list(home.parent.glob('.device-retired-*'))) == (stage == 'purge')
    if stage == 'detach':
        import os
        from vibe import device_cutover_handoff as handoff, runtime
        with monkeypatch.context() as census:
            census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
            runtime.acquire_service_instance_lock()
            try:
                assert handoff.prepare_device_storage() == handoff.UNUSABLE
            finally:
                runtime.release_service_instance_lock()
    tick()
    assert not home.store.path.exists() and not list(home.parent.glob('.device-retired-*'))
    with get_cached_sqlite_engine().connect() as reg:
        assert not reg.exec_driver_sql('SELECT key FROM state_meta WHERE key GLOB ?', (pool.RETIRED + '*',)).first()
    if stage == 'detach':
        restart_and_link(monkeypatch, tmp_path)


def test_recovery_publishes_order_with_credentials_and_off_preserves_it(home, monkeypatch):
    from queue import Queue
    from core import inbox_events
    from tests.test_pairing_recovery import _fail_config_publication_once
    from vibe import api, internal_client

    # Stop at the transport boundary: a recovery must also wake the service,
    # and the published settings must already be readable when it does.
    hints = Queue()

    def send(event, payload, **kwargs):
        if event == inbox_events.DEFINITIONS_UPDATED_EVENT and payload == {'definition_type': 'binding-handover'}:
            hints.put((V2Config.load(recover=False).remote_access.vibe_cloud._health_handover,
                       remote_access.pending_pairing_record_exists()))

    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: False)
    monkeypatch.setattr(internal_client, 'publish_event_sync', send)
    before = V2Config.load().remote_access.vibe_cloud
    _fail_config_publication_once(monkeypatch)
    assert not remote_access.pair('new-key', 'https://avibe.bot')['ok']
    after = V2Config.load().remote_access.vibe_cloud
    assert (after.instance_id, after._health_handover) == (before.instance_id, before._health_handover)
    tick()
    assert days(home.store) == home.before
    assert remote_access.pair('', 'https://avibe.bot')['ok']
    order = V2Config.load().remote_access.vibe_cloud._health_handover
    assert order and order != before._health_handover
    assert hints.get(timeout=5) == (order, False)
    api.save_config({'remote_access': {'vibe_cloud': {'_health_handover': ''}}}, validate_remote_access_network=False)
    remote_access.rotate_session_secret(V2Config.load())
    assert V2Config.load().remote_access.vibe_cloud._health_handover == order
    tick()
    assert not home.store.path.exists()


def test_delayed_owner_lookup_cannot_retire_a_changed_pool(home, monkeypatch):
    from storage import device_health_handover as worker

    rebind(home)
    original = worker.live_owner

    def changed(cfg):
        answer = original(cfg)
        with home.store.transaction() as db:
            db.execute("UPDATE devices SET owner_subject='other'")
        return answer

    monkeypatch.setattr(worker, 'live_owner', changed)
    tick()
    assert days(home.store) == home.before


def test_interrupted_rename_resumes_the_same_directory(home, monkeypatch):
    from storage.device_detach import Detachment
    from storage import device_pool_erase as pool

    rebind(home)
    original = Detachment.detach

    def interrupted(item, parent):
        original(item, parent)
        raise OSError('interrupted after rename')

    with monkeypatch.context() as patch:
        patch.setattr(Detachment, 'detach', interrupted)
        tick()
    with get_cached_sqlite_engine().connect() as reg:
        item = Detachment.from_record(pool._get(reg, pool.INTENT))
    retired = home.parent / ('.device-retired-' + item.token)
    assert retired.is_dir() and not home.store.path.exists()
    tick()
    assert not retired.exists()


def test_no_deletion_on_cached_or_missing_owner_proof(home):
    rebind(home)
    home.source = 'cache'
    tick()
    assert days(home.store) == home.before
    home.source, home.subject = 'live', None
    tick()
    assert days(home.store) == home.before
    home.subject = 'other'
    tick()
    assert not home.store.path.exists()


@pytest.mark.parametrize('case', ['different', 'same', 'unverified', 'interrupted', 'superseded', 'returning',
                                   'rapid', 'preserved', 'rapid_return'])
def test_foreign_receive_key_with_held_mail(home, synthetic_slots, caplog, monkeypatch, case):
    from core import mail as letters, mail_handover, mail_notice
    from tests.test_agent_mailbox import box, read
    from tests.test_mail import _seed
    from core.mail import MailStore
    from core.mail_peer import PeerMailStore, Binding
    from storage.models import mail_decisions, mail_held
    from sqlalchemy import select
    from vibe import mail_identity as identity

    old = identity.install_candidate(identity.create_candidate())
    key = old.current.key_id
    home.subject = 'owner'
    engine = get_cached_sqlite_engine()
    values = dict(backend_origin=old.scope.backend_origin, local_instance_id=old.scope.instance_id,
                  recipient_key_id=key, letter_id='old-letter', sender_id='sender')
    with engine.begin() as reg:
        _seed(reg)
        reg.execute(mail_held.insert().values(**values, sealed=b'held for A', change_json='{}',
                                              state='pending', arrived_at=datetime.now(timezone.utc).isoformat()))
        reg.execute(mail_decisions.insert().values(**values, kind=1, sender_key_id='sender-key', action='held'))
    mail = MailStore(engine)
    peer = PeerMailStore(mail, Binding(old.scope.backend_origin, old.scope.instance_id), 'a')
    assert peer.has_held(key)
    if case != 'unverified':
        mail_handover.remember(SimpleNamespace(
            snapshot=old, scope=old.scope, binding=peer.binding, engine=engine, store=peer, config=V2Config.load(),
            exchange=SimpleNamespace(owner_at=0), commit=lambda write: write(),
            relay=SimpleNamespace(get=lambda: SimpleNamespace(on=True, key_id=key))))
    home.subject = 'owner' if case in ('same', 'preserved') else 'other'
    rebind(home)
    if case == 'preserved':
        tick()
        with pytest.raises(identity.MailForeignSlotError):
            identity.read_snapshot()
    if case in ('returning', 'superseded'):
        def denied(*args):
            raise OSError('interrupted before publication')

        with monkeypatch.context() as patch:
            patch.setattr(identity, '_publish', denied)
            tick()
        with engine.connect() as reg:
            assert reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=?', (identity._HANDOVER,)).first()
    third = case in ('superseded', 'returning', 'rapid', 'preserved', 'rapid_return')
    if third:
        home.subject = 'owner' if case in ('returning', 'rapid_return') else 'third'
        monkeypatch.setattr(remote_access, '_json_request', lambda *a, **kw: _response('inst_C'))
        assert remote_access.pair('third-key', 'https://avibe.bot')['ok']
    if case == 'interrupted':
        publish = identity._publish

        def interrupted(*args):
            publish(*args)
            raise OSError('interrupted after publication')

        with monkeypatch.context() as patch:
            patch.setattr(identity, '_publish', interrupted)
            tick()
        assert identity.read_snapshot().current is None
        with engine.connect() as reg:
            assert reg.scalar(select(mail_decisions.c.recipient_key_id)) == key
    caplog.clear()
    tick()
    if case in ('same', 'unverified', 'returning', 'rapid_return'):
        with pytest.raises(identity.MailForeignSlotError) as exc:
            identity.read_snapshot()
        assert exc.value.key_id == key
        with engine.connect() as reg:
            assert reg.scalar(select(mail_decisions.c.recipient_key_id)) == key
            assert not reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=?', (identity._HANDOVER,)).first()
        return
    new = identity.install_candidate(identity.create_candidate())
    assert new.scope.instance_id == ('inst_C' if third else 'inst_B')
    assert new.current.key_id != key
    assert not PeerMailStore(mail, Binding(new.scope.backend_origin, new.scope.instance_id), 'b').has_held(key)
    tick()
    assert identity.read_snapshot() == new
    assert not [r.message for r in caplog.records if r.levelno >= 30]
    assert box(engine, 'ses_alice', all=True)['items'] == []
    assert read(engine, sid='ses_alice')['items'] == []
    with engine.connect() as reg:
        assert letters._unread_count(reg, 'alice') == 0
        assert mail_notice._next_notice(reg, 'alice') is None
        assert not reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=?', (identity._HANDOVER,)).first()
        assert not reg.execute(select(mail_decisions).where(mail_decisions.c.recipient_key_id == key)).first()
        assert reg.scalar(select(mail_held.c.sealed)) == b'held for A'


@pytest.mark.parametrize('same', [True, False])
def test_mail_exchange_after_publication_with_a_hold(homes, monkeypatch, same):
    from core import mail_names
    from core.mail_exchange import State
    from tests.test_mail_exchange import _hold_after_rotation, uid
    from vibe import mail_identity as identity
    from vibe.account_session_revoke import pairing_epoch

    _hold_after_rotation(homes)
    homes.use('Two')
    before = identity.mail_key_path().read_bytes()
    config = V2Config.load()
    prior = pairing_epoch(config)
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = 'Third'
    cloud.instance_kind = 'personal'
    cloud.instance_secret = homes.relay.devices['Third'] = uid()
    cloud.public_url = 'https://third-app.example.test'
    cloud._health_handover = f'{prior}:{pairing_epoch(config)}:' + 'a' * 64
    config.save()
    monkeypatch.setattr('core.handlers.mobile_health.live_owner',
                        lambda config: {'owner_subject': 'owner' if same else 'another'})
    # The relay fixture creates a mail-only metadata DB, not a migrated
    # service registry. The paired-home cases exercise writer admission.
    service = homes.use('Two')
    monkeypatch.setattr('storage.db.try_admitted_sqlite_writer', service.engine.begin)
    assert homes.tick('Two') == State.RETRY
    assert mail_names.waiting(service.engine) == ('later', None)
    assert not service.retry_at and not homes.relay.live('Third')
    assert identity.mail_key_path().read_bytes() == before
    wakes = []
    scheduler = ScheduledTaskService.__new__(ScheduledTaskService)
    scheduler.controller = SimpleNamespace(mail_exchange=SimpleNamespace(wake=lambda: wakes.append(True)))
    scheduler._run_runtime_sync = asyncio.to_thread
    # Keep the mail-only home out of unrelated device maintenance.
    monkeypatch.setattr('storage.device_health_handover.reconcile', lambda: None)
    monkeypatch.setattr('storage.device_pool_erase.cleanup', lambda: None)
    asyncio.run(scheduler._retry_retired_device_cleanup())
    assert wakes == [True]
    if same:
        assert homes.tick('Two') == State.OWNER
        assert identity.mail_key_path().read_bytes() == before
        assert not homes.relay.live('Third')
    else:
        assert homes.tick('Two') == State.READY
        assert mail_names.waiting(service.engine) == (None, None)
        assert homes.relay.live('Third')
        assert identity.read_snapshot().current.instance_id == 'Third'
        assert len(homes.received()) == 1
