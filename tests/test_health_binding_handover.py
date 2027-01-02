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
    monkeypatch.setattr(remote_access, '_json_request', lambda *a, **kw: _response('inst_B'))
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


def test_same_person_keeps_every_day_under_new_name_key_and_instance(home):
    home.subject = 'owner'
    rebind(home)
    tick()
    assert days(home.store) == home.before


def test_new_owner_loses_the_previous_pool_not_just_its_link(home):
    rebind(home)
    tick()
    assert not home.store.path.exists() or not days(home.store)
    with get_cached_sqlite_engine().connect() as reg:
        assert not reg.exec_driver_sql('SELECT 1 FROM device_channel_links').first()
    assert not home.store.path.exists()
    assert not list(home.parent.glob('.device-retired-*'))


@pytest.mark.parametrize('second', [None, 'other'])
def test_mixed_pool_is_kept_and_logged_once(home, second, caplog):
    from storage.device_health_history_owner import HistoryOwner

    with home.store.transaction() as db:
        db.execute("INSERT INTO devices(id,credential_hash,instance_id,owner,owner_subject,name,app_version,metrics,"
                   "created_at,last_seen,revoked_at) SELECT 'second','second',instance_id,owner,?,name,app_version,"
                   "metrics,created_at,last_seen,last_seen FROM devices", (second,))
        db.execute("INSERT INTO health_days SELECT 'second',metric,day,item,received_at FROM health_days")
    home.before = days(home.store)
    assert len(home.before) == 2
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
def test_failed_cleanup_is_durable_and_a_new_scheduler_finishes(home, monkeypatch, stage):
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
    tick()
    assert not home.store.path.exists() and not list(home.parent.glob('.device-retired-*'))
    with get_cached_sqlite_engine().connect() as reg:
        assert not reg.exec_driver_sql('SELECT key FROM state_meta WHERE key GLOB ?', (pool.RETIRED + '*',)).first()


def test_recovery_publishes_order_with_credentials_and_off_preserves_it(home, monkeypatch):
    from tests.test_pairing_recovery import _fail_config_publication_once
    from vibe import api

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


@pytest.mark.parametrize('case', ['different', 'same', 'unverified', 'interrupted', 'superseded', 'returning'])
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
    home.subject = 'owner' if case == 'same' else 'other'
    rebind(home)
    if case in ('returning', 'superseded'):
        def denied(*args):
            raise OSError('interrupted before publication')

        with monkeypatch.context() as patch:
            patch.setattr(identity, '_publish', denied)
            tick()
        with engine.connect() as reg:
            assert reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=?', (identity._HANDOVER,)).first()
        home.subject = 'owner' if case == 'returning' else 'third'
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
    if case in ('same', 'unverified', 'returning'):
        with pytest.raises(identity.MailForeignSlotError) as exc:
            identity.read_snapshot()
        assert exc.value.key_id == key
        with engine.connect() as reg:
            assert reg.scalar(select(mail_decisions.c.recipient_key_id)) == key
            assert not reg.exec_driver_sql('SELECT 1 FROM state_meta WHERE key=?', (identity._HANDOVER,)).first()
        return
    new = identity.install_candidate(identity.create_candidate())
    assert new.scope.instance_id == ('inst_C' if case == 'superseded' else 'inst_B')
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
