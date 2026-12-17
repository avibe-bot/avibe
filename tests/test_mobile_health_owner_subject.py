"""Owner continuity uses synthetic private stores and registry links only."""
from types import SimpleNamespace

import pytest
from sqlalchemy import insert

from core.handlers import devices, mobile_health
from core.mobile_health_contract import MobileError
from storage.db import get_cached_sqlite_engine
from storage.models import device_health_links
from tests.fixtures.device_storage.released_health_days import seed_day
from tests.test_mobile_health import (  # noqa: F401
    IDENTITY, channel_owner, clock, device_for, mobile_http, pair_device, store, upload_days, upload_payload,
)
from vibe import cli, permissions
from vibe.remote_access import device_binding
from config.v2_config import V2Config

SUBJECT = "owner-SUBJECT"


def subject_identity(email=IDENTITY['owner'], subject=SUBJECT):
    return {**IDENTITY, 'owner': email, 'owner_subject': subject}


def new_pair(store, identity):
    req, _ = store.create_request('health.connect', identity)
    code = store.issue_pairing(req['id'], identity)
    paired = store.pair(dict(pairing_code=code['pairing_code'], device_name='Synthetic',
                             platform='ios', app_version='1', metrics=['steps', 'sleep']), identity)
    return paired, req


def link_device(mid, *, subject=SUBJECT, cleanup=None, binding=None):
    from storage.importer import ensure_sqlite_state
    ensure_sqlite_state()
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(insert(device_health_links).values(
            mobile_id=mid, binding=binding or device_binding(V2Config.load()), subject=subject,
            device_id='synthetic-phone', linked_at='2026-11-18T00:00:00+00:00', cleanup_pending=cleanup))


def counts(store):
    with store.transaction() as conn:
        return tuple(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                     for table in ('health_days', 'metric_sync', 'pairings'))


def _live_owner(monkeypatch, config, subject, email):
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda *_: SimpleNamespace(source='live', projection={
        'instance': {'id': config.remote_access.vibe_cloud.instance_id},
        'access': {'owner': {'user_id': subject, 'email': email}},
    }))


def test_subject_survives_changed_or_absent_email(channel_owner, monkeypatch):
    from tests.test_device_health_service import connect
    phone, ctx, config, _ = channel_owner()
    grant = connect(phone, ctx, ['steps'])
    for seq, email in enumerate(('changed@example.test', None), 2):
        _live_owner(monkeypatch, config, 'owner', email)
        upload_days(phone, ctx, grant, upload_payload(seq=seq, names=['steps']))
        result = devices.health_read(ctx, ['steps'], start='2026-11-18', end='2026-11-18')
        assert result['metrics']['steps']['items'][0]['value'] == {'count': 987654321}
        assert devices.health_status(ctx)['device']['id'] == phone.device


def test_subject_change_with_identical_email_revokes(channel_owner, monkeypatch):
    from tests.test_device_health_service import connect, values
    from storage.device_health_source import transfer_pending

    phone, ctx, config, source = channel_owner()
    grant = connect(phone, ctx, ['steps'])
    upload_days(phone, ctx, grant)
    store = source.mobile_store()
    before = values(store)
    assert before
    _live_owner(monkeypatch, config, 'successor', 'owner@test.invalid')
    with pytest.raises(MobileError) as refused:
        upload_days(phone, ctx, grant, upload_payload(seq=3, names=['steps']))
    assert refused.value.status == 403
    with get_cached_sqlite_engine().connect() as reg:
        assert transfer_pending(reg)
    assert values(store) == before  # Refusing an old credential is not permission to erase.


def test_new_instance_id_for_the_same_subject_keeps_history_isolated(prepare_moved_device, monkeypatch):
    from tests.fixtures.device_owner_history import owner_phones, upload
    from tests.test_device_health_service import values

    store, ctx, add = owner_phones(prepare_moved_device, monkeypatch)
    first, first_grant = add('first')
    upload(ctx, first, first_grant, '2026-11-16', 16, 2)
    second, second_grant = add('replacement')
    upload(ctx, second, second_grant, '2026-11-17', 17, 2)
    before = values(store)
    assert len({device for device, _, _ in before}) == 2
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_id = 'inst_new'
    config.save()
    _live_owner(monkeypatch, config, 'owner', 'owner@test.invalid')
    with pytest.raises(MobileError, match='not_connected'):
        devices.health_read(ctx, ['steps'], start='2026-11-16', end='2026-11-17')
    assert store.active_device() is None
    with pytest.raises(MobileError) as denied:
        upload(ctx, second, second_grant, '2026-11-17', 99, 3)
    assert denied.value.status == 403
    assert values(store) == before


@pytest.fixture
def moved_empty_owner_store(prepare_moved_device):
    def configure():
        config = V2Config.default()
        config.save()
        return config
    return prepare_moved_device('empty-file', configure=configure).mobile_store()


def test_unchanged_owner_check_does_not_walk_ended_devices(moved_empty_owner_store):
    """Tombstones of the same owner add no steady-state work to the owner check."""
    store = moved_empty_owner_store
    with store.transaction() as conn:
        conn.executemany(
            "INSERT INTO devices(id,credential_hash,instance_id,owner,owner_subject,name,app_version,metrics,"
            "created_at,last_seen,revoked_at) VALUES(?,?,?,?,?,'old','1','[]','2026-01-01','2026-01-01','2026-01-02')",
            [(f'old-{i}', f'hash-{i}', IDENTITY['id'], IDENTITY['owner'], SUBJECT, ) for i in range(1000)])
    kwargs = dict(instance=IDENTITY['id'], owner=IDENTITY['owner'], owner_subject=SUBJECT, expected_device=None)
    store.retire_other_identities(**kwargs)
    original = store.transaction
    statements = []

    from contextlib import contextmanager

    @contextmanager
    def traced():
        with original() as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    store.transaction = traced
    store.retire_other_identities(**kwargs)
    assert statements and not any('revoked_at IS NOT NULL' in sql or 'health_days' in sql for sql in statements)


def test_recorded_history_owner_fences_an_old_cloud_on_an_empty_store(moved_empty_owner_store):
    store = moved_empty_owner_store
    kwargs = dict(instance=IDENTITY['id'], owner=IDENTITY['owner'], expected_device=None)
    store.retire_other_identities(**kwargs, owner_subject=SUBJECT)
    with pytest.raises(MobileError) as exc:
        store.retire_other_identities(**kwargs)
    assert exc.value.details == {'reason': 'cloud_owner_subject_unsupported'}
    with store.transaction() as conn:
        assert conn.execute('SELECT owner_subject FROM history_owner').fetchone()[0] == SUBJECT


def test_owner_change_purges_history_kept_from_ended_links(prepare_moved_device, monkeypatch):
    from storage import device_health_owner_checks as checks, mobile_read_proof
    from tests.test_device_health_service import signed_phones, values
    from tests.test_instance_device_registry import mock_device_access
    from vibe import runtime

    config, store, prior, before, pending = _pending_released_signout(prepare_moved_device, legacy=False)
    _live_owner(monkeypatch, config, 'owner', 'changed@example.test')
    checks.run_once(lambda: config, open_source=devices.invocation().open_source)
    assert pending() is None and store.active_device() is None
    assert {row[0] for row in before} == {prior['id']} and values(store) == before

    # The scheduled sweep needs a live channel witness, not a Health grant.
    # Sign in a phone without connecting Health; all Health enrollments stay ended.
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
    signed_phones(config).add('channel-only')
    runtime.acquire_service_instance_lock()
    try:
        _live_owner(monkeypatch, config, 'owner', 'changed@example.test')
        assert mobile_read_proof.refresh_service_proof(store, periodic=True)
        assert store.active_device() is None and values(store) == before
        _live_owner(monkeypatch, config, 'successor', 'changed@example.test')
        assert not mobile_read_proof.refresh_service_proof(store, periodic=True)
        assert store.active_device() is None and values(store) == []
        with store.transaction(read_only=True) as db:
            assert [tuple(r) for r in db.execute('SELECT operation,caller FROM accesses')] == [
                ('health.revoke', 'owner-transfer')]
    finally:
        runtime.release_service_instance_lock()


def test_linked_legacy_migration_preserves_all_tables(prepare_moved_device, tagged_device_seed, monkeypatch):
    from contextlib import closing
    import json
    import sqlite3
    from storage import device_cutover as cut
    from tests.test_device_channel_service import candidate
    from tests.test_device_health_cleanup import phone
    from tests.test_instance_device_registry import mock_device_access

    phase = 'pair-signed-null-pending'
    seed = tagged_device_seed(phase)
    old = json.loads((seed.parent / 'phone.json').read_text())
    def retained(db):
        return tuple([tuple(row) for row in db.execute(sql)] for sql in (
            'SELECT * FROM health_days ORDER BY device_id,metric,day', 'SELECT * FROM metric_sync ORDER BY device_id,metric',
            'SELECT * FROM accesses ORDER BY id', 'SELECT id,operation FROM requests ORDER BY id',
            'SELECT code_hash,request_id FROM pairings ORDER BY code_hash'))
    with closing(sqlite3.connect((seed / 'state/mobile/mobile.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
        before = retained(db)
        assert all(before) and old['pending'] in {row[1] for row in before[-1]}
        assert db.execute('SELECT state FROM requests WHERE id=?', (old['pending'],)).fetchone() == ('queued',)
    source = prepare_moved_device(phase)
    cfg = V2Config.load()
    _live_owner(monkeypatch, cfg, 'owner', None)
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
    _, viewer, did = phone(cfg, 'test-iphone')
    raw, challenge = candidate()
    code = devices.issue_paired_link(viewer, cfg.remote_access.vibe_cloud.instance_id, {'challenge': challenge})['code']
    linked = devices.redeem_link({'code': code, 'credential': raw}, old['credential'], open_source=cut.open_paired_source)
    assert linked['device_id'] == did
    with source.mobile_store().transaction(read_only=True) as db:
        assert retained(db) == before
        assert db.execute('SELECT state FROM requests WHERE id=?', (old['pending'],)).fetchone()[0] == 'expired'


@pytest.mark.parametrize('proof', ['absent', 'different', 'cleanup', 'binding'])
def test_unproven_migration_pauses_without_deletion(prepare_moved_device, tagged_device_seed, monkeypatch, proof):
    import json
    from sqlalchemy import select
    from storage import device_health_source, device_legacy_health
    from tests.test_device_health_service import values

    # Configure the independent pre-cut copy; never edit frozen evidence or an
    # already-admitted association. Use an actual local-only enrollment for absence.
    phase = 'pair-local' if proof == 'absent' else 'pair-signed-null'
    mid = json.loads((tagged_device_seed(phase).parent / 'phone.json').read_text())['device_id']
    def configure():
        config = V2Config.load()
        if proof != 'absent':
            # The main registry still has the released schema at this point.
            from contextlib import closing
            import sqlite3
            from config import paths
            with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=rw', uri=True)) as db, db:
                column, value = {'different': ('subject', 'different'), 'cleanup': ('cleanup_pending', 1),
                                 'binding': ('binding', 'wrong')}[proof]
                assert db.execute(f'UPDATE device_health_links SET {column}=? WHERE mobile_id=?', (value, mid)).rowcount == 1
        return config
    source = prepare_moved_device(phase, configure=configure)
    _live_owner(monkeypatch, V2Config.load(), 'owner', None)
    store = source.mobile_store()
    before = values(store)
    assert before and store.active_device()['id'] == mid
    with device_legacy_health.prepared_health_index(source) as index, devices._live_transaction() as (reg, owner, now, _):
        assert not index(reg, owner)
        assert device_health_source.current(reg, owner, now).legacy is None
        assert not reg.scalar(select(device_health_source.registry.links.c.grant_id))
    assert values(store) == before and store.active_device()['id'] == mid


def test_bound_store_never_downgrades_to_old_cloud(channel_owner, monkeypatch):
    from tests.test_device_health_service import connect, values
    phone, ctx, config, source = channel_owner()
    grant = connect(phone, ctx, ['steps'])
    upload_days(phone, ctx, grant)
    store = source.mobile_store()
    before = values(store)
    assert before
    with monkeypatch.context() as old_cloud:
        old_cloud.setattr(permissions, '_get_current_permissions', lambda *_: SimpleNamespace(source='live', projection={
            'instance': {'id': config.remote_access.vibe_cloud.instance_id},
            'access': {'owner': {'email': 'owner@test.invalid'}},
        }))
        with pytest.raises(MobileError) as error:
            upload_days(phone, ctx, grant, upload_payload(seq=3, names=['steps']))
        assert (error.value.code, error.value.status) == ('instance_not_eligible', 403)
    assert values(store) == before
    upload_days(phone, ctx, grant, upload_payload(seq=3, names=['steps']))


def test_unavailable_status_does_not_open_private_store(moved_empty_owner_store):
    from dataclasses import replace
    # This home has moved, but no owner observation authorizes Health metadata.
    def unexpected(_registry):
        pytest.fail('status resolved private storage before owner admission')
    result = devices.health_status(replace(devices.invocation(), open_source=unexpected))
    assert result['read_allowed'] is False and result['sync_state'] == 'unknown'
    assert 'device' not in result and 'metrics' not in result


def test_live_subject_status_after_upload_without_read(channel_owner, monkeypatch):
    from tests.test_device_health_service import connect
    phone, ctx, config, source = channel_owner()
    _live_owner(monkeypatch, config, 'owner', None)
    grant = connect(phone, ctx, ['steps'])
    upload_days(phone, ctx, grant)
    result = devices.health_status(ctx)
    assert result['read_allowed'] and result['connected'] and result['device']['id'] == phone.device
    assert result['metrics']['steps']['synced_at']
    with source.mobile_store().transaction(read_only=True) as db:
        assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()


def test_browser_and_push_owner_checks_use_subject_with_null_email():
    context = SimpleNamespace(is_instance_owner=True, is_remote=True, instance_id=IDENTITY['id'],
                              subject=SUBJECT, email=None)
    assert mobile_health.context_is_owner(context, subject_identity(''))
    assert not mobile_health.context_is_owner(context, subject_identity(subject='other'))


def _signed_owner_on_moved_store(prepare, monkeypatch, *, email):
    from tests.test_device_health_cleanup import pair_health_install
    from tests.test_device_health_service import signed_phones
    from tests.test_remote_access_vibe_cloud import _config

    config = _config()
    source = prepare('empty-file', configure=lambda: config)
    pair_health_install(config, monkeypatch)
    _live_owner(monkeypatch, config, 'owner', email)
    env = signed_phones(config)
    phone, browser = env.add('subject-phone')
    return config, source, env.ctx, phone, browser


def test_signed_enrollment_matches_subject_with_null_email(prepare_moved_device, monkeypatch):
    from tests.test_device_health_service import connect

    _, source, ctx, phone, _ = _signed_owner_on_moved_store(prepare_moved_device, monkeypatch, email=None)
    grant = connect(phone, ctx, ['steps'])
    upload_days(phone, ctx, grant)
    active = source.mobile_store().active_device()
    # Channel attribution is the applied grant for this exact private enrollment,
    # not a requirement to rewrite the released devices.owner_subject column.
    from sqlalchemy import select
    from storage import device_channel_registry as registry
    links = registry.links.c
    with get_cached_sqlite_engine().connect() as reg:
        assert reg.execute(select(links.subject, links.device_id, links.epoch, links.health_device_id)
                           .where(links.grant_id == grant)).one() == ('owner', phone.device, phone.epoch, active['id'])
    assert devices.health_status(ctx)['device']['id'] == phone.device


def test_catalog_subject_scope_survives_email_change(prepare_moved_device, monkeypatch):
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from tests.test_device_health_service import connect
    from tests.test_instance_device_registry import listing

    config, _, ctx, phone, browser = _signed_owner_on_moved_store(prepare_moved_device, monkeypatch,
                                                                 email='old@example.test')
    connect(phone, ctx, ['steps'])
    with serving_paired_origin(monkeypatch, config):
        def health_function():
            page = listing(browser)
            assert page['device_storage']['state'] == 'ready'
            row, = [r for r in page['mine'] if r['id'] == phone.device]
            feature, = [f for f in row['functions'] if f['kind'] == 'health']
            return feature
        before = health_function()
        assert before['on']
        _live_owner(monkeypatch, config, 'owner', 'new@example.test')
        assert devices.health_read(ctx, ['steps'], period='today')['metrics']
        assert health_function() == before


from tests.test_instance_device_registry import install  # noqa: F401, E402


def test_migration_transaction_rolls_back_and_retries(prepare_moved_device, tagged_device_seed, monkeypatch):
    import json
    from sqlalchemy import select
    from storage import device_channel_registry as links, device_cutover as cut, device_health_source as sources
    from tests.test_device_channel_service import candidate
    from tests.test_device_health_cleanup import phone
    from tests.test_device_sealed_health_adopt import evidence, private_digest
    from tests.test_instance_device_registry import mock_device_access

    phase = 'pair-signed-null'
    released = json.loads((tagged_device_seed(phase).parent / 'phone.json').read_text())
    moved = prepare_moved_device(phase)
    store, mid = moved.mobile_store(), released['device_id']
    config = V2Config.load()
    _live_owner(monkeypatch, config, 'owner', None)
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
    _, viewer, did = phone(config, 'test-iphone')
    raw, challenge = candidate()
    code = devices.issue_paired_link(viewer, config.remote_access.vibe_cloud.instance_id, {'challenge': challenge})['code']
    def redeem():
        return devices.redeem_link({'code': code, 'credential': raw}, released['credential'], open_source=cut.open_paired_source)
    engine = get_cached_sqlite_engine()
    def registry_rows():
        with engine.connect() as reg:
            return [list(reg.execute(select(table))) for table in (links.links, links.codes, links.digests)]
    with store.transaction(read_only=True) as db:
        prior = evidence(db, mid)
        assert prior[0][1] is None and prior[1]
    before = (private_digest(store), registry_rows())
    publish = sources.publish
    class Interrupted(Exception):
        pass
    def interrupt(reg, owner, link, src, grant, now):
        publish(reg, owner, link, src, grant, now)
        assert reg.scalar(select(links.links.c.health_device_id).where(links.links.c.grant_id == grant.id)) == mid
        raise Interrupted
    with monkeypatch.context() as fault:
        fault.setattr(sources, 'publish', interrupt)
        with pytest.raises(Interrupted):
            redeem()
    assert (private_digest(store), registry_rows()) == before
    # Neither a replacement code nor a fresh enrollment: retry the exact signed link.
    assert redeem()['device_id'] == did
    with engine.connect() as reg:
        gid = reg.scalar(select(links.links.c.grant_id).where(links.links.c.health_device_id == mid,
                                                               links.links.c.subject == 'owner', links.links.c.device_id == did))
        assert gid
    with store.transaction(read_only=True) as db:
        assert evidence(db, mid) == prior
        assert db.execute("SELECT previous_mobile FROM channel_health_proposals WHERE id=? AND mode='adopt'", (gid,)).fetchone()[0] == mid


def test_pending_released_code_is_not_a_completed_enrollment(prepare_moved_device, monkeypatch):
    from sqlalchemy import select
    from storage import device_health_source, device_legacy_health

    source = prepare_moved_device('index-reserved')
    config = V2Config.load()
    _live_owner(monkeypatch, config, 'owner', None)
    store = source.mobile_store()
    with get_cached_sqlite_engine().connect() as reg:
        assoc = reg.execute(select(device_health_links)).mappings().one()
    assert assoc['subject'] == 'owner' and assoc['binding'] == device_binding(config)
    with store.transaction(read_only=True) as db:
        request, = db.execute('SELECT r.id FROM requests r JOIN pairings p ON p.request_id=r.id '
                              'WHERE p.code_hash=?', (assoc['code_hash'],)).fetchone()
        assert request and not db.execute('SELECT 1 FROM devices').fetchone()
    with device_legacy_health.prepared_health_index(source) as index, devices._live_transaction() as (reg, owner, now, _):
        assert not index(reg, owner)
        assert device_health_source.current(reg, owner, now).legacy is None
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM devices').fetchone()
        assert db.execute('SELECT 1 FROM pairings WHERE request_id=? AND code_hash=?',
                          (request, assoc['code_hash'])).fetchone()


@pytest.mark.parametrize('renew_health_consent', [False, True], ids=['relink-only', 'relink-and-health-consent'])
def test_concurrent_enrollment_fences_delayed_subject_answer(prepare_moved_device, monkeypatch, renew_health_consent):
    from sqlalchemy import select
    from storage import device_channel_registry as registry
    from tests.fixtures.device_owner_history import owner_phones, read, upload
    from tests.test_device_health_service import signed_phones, values

    store, ctx, enroll = owner_phones(prepare_moved_device, monkeypatch)
    latest = devices.live_owner
    enrolled = {}
    def delayed(config):
        # The outer GET has reserved its sequence, but has not returned an owner.
        # Complete the newer enrollment and upload while that answer is outstanding.
        with monkeypatch.context() as inner:
            inner.setattr(devices, 'live_owner', latest)
            phone, grant = enroll('race-phone')
            upload(ctx, phone, grant, '2026-11-17', 73, 2)
            enrolled.update(phone=phone, mid=store.active_device()['id'], days=values(store))
        return {'id': config.remote_access.vibe_cloud.instance_id, 'owner_subject': 'prior'}

    with monkeypatch.context() as race:
        race.setattr(devices, 'live_owner', delayed)
        with pytest.raises(MobileError) as stale:
            devices._live_observation()
    assert (stale.value.status, stale.value.code) == (503, 'instance_eligibility_unavailable')
    phone = enrolled['phone']
    with get_cached_sqlite_engine().connect() as db:
        assert db.execute(select(registry.observations.c.subject)).scalars().all() == ['owner']
        assert db.execute(select(registry.links.c.subject, registry.links.c.device_id)).all() == [('owner', phone.device)]
    assert store.active_device()['id'] == enrolled['mid'] and values(store) == enrolled['days']
    with pytest.raises(MobileError, match='link_revoked'):
        devices.report_manifest(phone.token, {}, open_source=ctx.open_source)
    # A contrary answer fences the bearer. The new link does not itself renew Health consent.
    new, _ = signed_phones(V2Config.load()).add('race-phone')
    assert new.device == phone.device and new.epoch != phone.epoch
    if renew_health_consent:
        new.setup(['steps'])  # Explicit consent, not a day upload.
        assert read(ctx, '2026-11-17', '2026-11-17')[0]['value'] == {'count': 73}
    else:
        with pytest.raises(MobileError) as denied:
            read(ctx, '2026-11-17', '2026-11-17')
        assert (denied.value.status, denied.value.code) == (409, 'not_connected')
    assert values(store) == enrolled['days']


@pytest.mark.parametrize('value', [None, '', ' ', 1, ' padded '])
def test_malformed_subject_never_falls_back_to_matching_email(channel_owner, monkeypatch, value):
    from tests.test_device_health_service import connect, values
    phone, ctx, config, source = channel_owner()
    grant = connect(phone, ctx, ['steps'])
    upload_days(phone, ctx, grant)
    before = values(source.mobile_store())
    assert before
    with monkeypatch.context() as bad:
        _live_owner(bad, config, value, 'owner@test.invalid')
        with pytest.raises(MobileError) as exc:
            upload_days(phone, ctx, grant, upload_payload(seq=3, names=['steps']))
        assert (exc.value.code, exc.value.status) == ('instance_eligibility_unavailable', 503)
        assert exc.value.details['reason'] == 'owner_record_missing'
    assert values(source.mobile_store()) == before
    upload_days(phone, ctx, grant, upload_payload(seq=3, names=['steps']))


def _pending_released_signout(prepare_moved_device, legacy):
    import time
    from sqlalchemy import select
    from storage import device_registry
    from storage.models import device_health_owner_checks as debt
    from tests.test_device_health_service import values
    from vibe.account_session_revoke import pairing_epoch

    source = prepare_moved_device('auth-personal-email' if legacy else 'auth-personal-subject')
    store, config = source.mobile_store(), V2Config.load()
    prior = store.active_device()
    assert prior['owner_subject'] == (None if legacy else 'owner')
    before = values(store)
    assert before
    with get_cached_sqlite_engine().connect() as reg:
        link = reg.execute(select(device_health_links).where(device_health_links.c.mobile_id == prior['id'])).mappings().one()
    device_registry.sign_out(link['binding'], None, owner=True, caller=None, device_id=link['device_id'],
                             now=int(time.time()), lifetime=3600, host_epoch=pairing_epoch(config),
                             open_source=devices.invocation().open_source)
    def pending():
        with get_cached_sqlite_engine().connect() as reg:
            return reg.scalar(select(debt.c.mobile_id))
    assert pending() == prior['id'] and store.active_device()['id'] == prior['id']
    return config, store, prior, before, pending


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('answer', ['same', 'other', 'old-cloud', 'offline'])
def test_deferred_signout_owner_proof_preserves_or_revokes_exact_pairing(
    prepare_moved_device, tagged_device_seed, monkeypatch, legacy, answer,
):
    from storage import device_health_owner_checks as checks
    from tests.test_device_health_service import connect, signed_phones, values
    from tests.test_instance_device_registry import mock_device_access
    config, store, prior, before, pending = _pending_released_signout(prepare_moved_device, legacy)
    with monkeypatch.context() as proof:
        record = {'email': 'owner@test.invalid'}
        if answer in ('same', 'other'):
            record = {'user_id': 'owner' if answer == 'same' else 'other', 'email': None}
        proof.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(
            source='cache' if answer == 'offline' else 'live',
            projection={'instance': {'id': cfg.remote_access.vibe_cloud.instance_id}, 'access': {'owner': record}}))
        checks.run_once(lambda: config, open_source=devices.invocation().open_source)
    assert (store.active_device() is None) == (answer == 'same')
    assert values(store) == before
    assert pending() == (prior['id'] if answer in ('offline','old-cloud') else None)
    if answer == 'same':
        _live_owner(monkeypatch, config, 'owner', 'owner@test.invalid')
        mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
        with get_cached_sqlite_engine().begin() as reg:
            reg.execute(device_health_links.delete().where(device_health_links.c.mobile_id == prior['id']))
        phones = signed_phones(config)
        successor, _ = phones.add('successor')
        connect(successor, phones.ctx, ['steps'])
        day = seed_day(tagged_device_seed('auth-personal-email' if legacy else 'auth-personal-subject'))
        item, = devices.health_read(phones.ctx, ['steps'], start=day, end=day)['metrics']['steps']['items']
        assert item['value'] == {'count': 987654321}


def test_native_notification_uses_authorization_subject_not_claim_email(channel_owner, monkeypatch):
    import json
    from core import web_push
    from storage import device_push_registry as pushes, web_push_service

    phone, ctx, _, _ = channel_owner()
    binding, subject, _, sid = phone.viewer
    with get_cached_sqlite_engine().begin() as conn:
        for marker, account in [('a', subject), ('b', 'other')]:
            sub = web_push_service.upsert_subscription(conn, user_key=f'remote:{account}', device_id=marker,
                payload={'endpoint': 'https://avibe.bot/api/push/apns/' + marker * 43,
                         'keys': {'p256dh': 'fixture', 'auth': 'fixture'}})
            pushes.attest(conn, sub, sid if account == subject else 'other-session', binding, account,
                          phone.device, 'same@example.test', 'owner')
    sent = []
    def transport(*, subscription, payload, admit_payload):
        assert payload is None
        encoded, ttl = admit_payload()
        assert ttl > 0
        sent.append((subscription['user_key'], subscription['endpoint'], json.loads(encoded)))
    monkeypatch.setattr(web_push, 'send_web_push', transport)
    req = devices.create_request(ctx, 'health.connect', {}, device=phone.device)['request']
    assert req['notified']
    (recipient, endpoint, notice), = sent
    assert recipient == f'remote:{subject}' and endpoint.endswith('a' * 43)
    assert (notice['device_id'], notice['request_id'], notice['operation']) == (phone.device, req['id'], 'health.connect')


def test_stale_connect_cannot_expand_another_subjects_device(channel_owner, monkeypatch):
    from tests.test_device_health_service import connect, values

    phone, ctx, config, source = channel_owner()
    grant = connect(phone, ctx, ['steps'])
    upload_days(phone, ctx, grant)
    store = source.mobile_store()
    def requests():
        with store.transaction(read_only=True) as db:
            return [tuple(r) for r in db.execute('SELECT id,operation,state FROM channel_requests ORDER BY id')]
    before = values(store), requests()
    assert all(before)
    live = devices.live_owner
    def delayed(config):
        # The connect call has reserved its observation. Finish a newer owner
        # observation before the earlier issuer answer comes back.
        with monkeypatch.context() as current:
            current.setattr(devices, 'live_owner', live)
            devices._live_observation()
        return {'id': config.remote_access.vibe_cloud.instance_id, 'owner_subject': 'prior'}
    monkeypatch.setattr(devices, 'live_owner', delayed)
    with pytest.raises(MobileError) as exc:
        devices.create_request(ctx, 'health.connect', {}, device=phone.device)
    assert (exc.value.status, exc.value.code) == (503, 'instance_eligibility_unavailable')
    assert (values(store), requests()) == before


@pytest.mark.parametrize('new_cloud', [False, True])
@pytest.mark.parametrize('new_instance', [False, True])
def test_cloud_instance_version_matrix(tmp_path, prepare_moved_device, monkeypatch, new_cloud, new_instance):
    from tests.test_device_health_release_compat import run_phone, source
    from tests.test_device_health_cleanup import phone
    from tests.test_device_channel_service import candidate
    from tests.test_instance_device_registry import mock_device_access

    if not new_instance:
        tree, home = tmp_path / 'tag', tmp_path / 'control'
        tree.mkdir(); home.mkdir(mode=0o700)
        source('v3.2.10', tree, 'tests/fixtures/health_owner_v1.py',
               required_sha='d65d94d61e15d8dc06d8971f85c49be150318d04')
        run_phone(tree, home, 'v1-owner-subject' if new_cloud else 'v1-owner-email')
        return

    from tests.test_device_sealed_health_adopt import private_digest
    from tests.test_device_health_service import values
    from sqlalchemy import select
    from storage import device_channel_registry as registry
    phase = 'pair' if new_cloud else 'pair-signed-null'
    moved = prepare_moved_device(phase)
    cfg = V2Config.load()
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
    projection = {'instance': {'id': cfg.remote_access.vibe_cloud.instance_id},
                  'access': {'owner': {'email': 'owner@test.invalid'}}}
    if new_cloud:
        projection['access']['owner']['user_id'] = 'owner'
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda *_: SimpleNamespace(source='live', projection=projection))
    _, viewer, did = phone(cfg, 'test-iphone')
    raw, challenge = candidate()
    store = moved.mobile_store()
    before = values(store)
    assert before
    def issue():
        return devices.issue_paired_link(viewer, cfg.remote_access.vibe_cloud.instance_id, {'challenge': challenge})['code']
    if new_cloud:
        from storage import device_cutover as cut
        reply = devices.redeem_link({'code': issue(), 'credential': raw}, None, open_source=cut.open_paired_source)
        assert reply['device_id'] == did
    else:
        digest = private_digest(store)
        with pytest.raises(MobileError) as refused:
            issue()
        assert (refused.value.status, refused.value.code) == (403, 'instance_not_eligible')
        with get_cached_sqlite_engine().connect() as db:
            assert not db.execute(select(registry.codes)).first()
        assert private_digest(store) == digest
    assert values(store) == before


def test_released_projection_parser_accepts_additive_owner_subject_and_null_email():
    from tests.test_permissions import _complete_projection
    projection = _complete_projection()
    projection['access']['owner'].update(user_id=SUBJECT, email=None)
    parsed = permissions._validated_projection(projection, projection['instance']['id'])
    assert parsed['access']['owner']['user_id'] == SUBJECT
    assert parsed['access']['owner']['email'] is None


def test_native_upload_status_and_signed_devices_share_subject(prepare_moved_device, monkeypatch):
    from tests.fixtures.device_serving_origin import paired_http_client
    from tests.test_device_health_service import connect, values
    from tests.test_instance_device_registry import listing
    from vibe.ui_device_channel_routes import DAYS_PATH

    config, source, ctx, phone, browser = _signed_owner_on_moved_store(prepare_moved_device, monkeypatch, email=None)
    grant = connect(phone, ctx, ['steps'])
    with paired_http_client(monkeypatch, config) as client:
        def upload(seq):
            return client.put(DAYS_PATH, headers={'Authorization': 'Bearer ' + phone.token},
                json=dict(upload_payload(seq=seq, names=['steps']), stream='recent', grant_id=grant))
        assert upload(2).status_code == 200
        status = devices.health_status(ctx)
        assert status['read_allowed'] and status['device']['id'] == phone.device and status['connected']
        _live_owner(monkeypatch, config, 'owner', 'changed@example.test')
        row, = [r for r in listing(browser)['mine'] if r['id'] == phone.device]
        assert any(f['kind'] == 'health' and f['on'] for f in row['functions'])
        store = source.mobile_store()
        with store.transaction(read_only=True) as db:
            assert not db.execute("SELECT 1 FROM accesses WHERE operation='health.read'").fetchone()
        before = values(store)
        assert before
        _live_owner(monkeypatch, config, 'next-owner', 'changed@example.test')
        assert upload(3).status_code == 403
        assert values(store) == before


@pytest.mark.parametrize('command', ['read', 'connect', 'status', 'upload'])
def test_unproven_owner_blocks_consumers_and_status_hides_metadata(prepare_moved_device, tagged_device_seed, monkeypatch, command):
    import json
    from tests.test_device_health_cleanup import pair_health_install
    from tests.test_device_sealed_health_adopt import evidence
    from tests.fixtures.device_serving_origin import paired_http_client

    old = json.loads((tagged_device_seed('pair-signed-null').parent / 'phone.json').read_text())
    source = prepare_moved_device('pair-signed-null')
    store, config = source.mobile_store(), V2Config.load()
    pair_health_install(config, monkeypatch)
    mid = old['device_id']
    with store.transaction(read_only=True) as db:
        before = evidence(db, mid)
    assert before[0][1] is None and before[1] and before[2]
    ctx = devices.invocation()
    if command == 'status':
        monkeypatch.setattr(devices, 'live_owner', lambda *_: pytest.fail('local status contacted issuer'))
        result = devices.health_status(ctx)
        assert result['read_allowed'] is False and result['sync_state'] == 'unknown'
        assert set(result) == {'read_allowed', 'sync_state', 'diagnostic'}
        assert mid not in str(result) and before[1][0][1] not in str(result)
    elif command == 'upload':
        with paired_http_client(monkeypatch, config) as native:
            result = native.put('/api/mobile/device/v1/health/days', json=upload_payload(seq=2),
                                headers={'Authorization': 'Bearer ' + old['credential']})
            assert (result.status_code, result.json()) == (426, {'ok': False, 'code': 'contract_unsupported'})
            assert result.headers['Cache-Control'] == 'no-store'
    else:
        from tests.test_device_health_cleanup import phone
        from tests.test_device_channel_service import candidate
        # Publishing a link code indexes the predecessor. It does not adopt it.
        _live_owner(monkeypatch, config, 'owner', None)
        _, viewer, did = phone(config, 'test-iphone')
        _, challenge = candidate()
        devices.issue_paired_link(viewer, config.remote_access.vibe_cloud.instance_id, {'challenge': challenge})
        with pytest.raises(MobileError) as exc:
            if command == 'read':
                day = old['days'][0]
                devices.health_read(ctx, ['steps'], start=day, end=day)
            else:
                devices.create_request(ctx, 'health.connect', {}, device=did)
        expected = ('device_unavailable', 409) if command == 'connect' else ('instance_eligibility_unavailable', 503)
        assert (exc.value.code, exc.value.status) == expected
    with store.transaction(read_only=True) as db:
        assert evidence(db, mid) == before
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='channel_requests'").fetchone():
            assert not db.execute("SELECT 1 FROM channel_requests WHERE operation='health.connect'").fetchone()


def test_read_audit_projection_matches_subject_after_email_change(prepare_moved_device, monkeypatch):
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from tests.test_device_health_service import connect
    from tests.test_instance_device_registry import ORIGIN

    from tests.test_permissions import _projection
    get_permissions = permissions._get_current_permissions
    config, _, ctx, phone, browser = _signed_owner_on_moved_store(prepare_moved_device, monkeypatch,
                                                                 email='prior@example.test')
    connect(phone, ctx, ['steps'])
    # The activity feed includes agent reads, not the owner's local reads.
    monkeypatch.setenv('AVIBE_AGENT_NAME', 'synthetic-agent')
    devices.health_read(ctx, ['steps'], period='today')
    with serving_paired_origin(monkeypatch, config):
        # No remembered projection yet: the ordinary feed must not disclose the
        # agent's audit, even though the read itself succeeded.
        cold = browser.get('/api/devices/activity', base_url=ORIGIN)
        assert cold.status_code == 200
        assert not any(r['kind'] == 'healthRead' for r in cold.get_json()['items'])
        owner = {'user_id': 'owner', 'email': 'new@example.test'}
        def issuer(cfg, _reload, method, suffix):
            assert (method, suffix) == ('GET', '')
            projection = _projection(cfg.remote_access.vibe_cloud.instance_id)
            projection['access']['owner'].update(owner)
            return projection, {}
        monkeypatch.setattr(permissions, '_backend_request', issuer)
        monkeypatch.setattr(permissions, '_get_current_permissions', get_permissions)
        path = f'/api/devices/{phone.device}/health/reads'
        response = browser.get(path, base_url=ORIGIN)
        assert response.status_code == 200
        assert [(r['kind'], r['device_id']) for r in response.get_json()['items']] == [('healthRead', phone.device)]
        activity = browser.get('/api/devices/activity', base_url=ORIGIN)
        assert activity.status_code == 200
        assert any(r['kind'] == 'healthRead' and r['device_id'] == phone.device for r in activity.get_json()['items'])

        # Device-scoped audits require live authority. The general activity feed
        # has a different cached policy; do not infer its denial from this request.
        owner['user_id'] = 'different-owner'
        denied = browser.get(path, base_url=ORIGIN)
        assert (denied.status_code, denied.get_json()) == (403, {'error': 'device_access_forbidden'})


def test_verified_status_never_queries_health_value_rows(channel_owner, monkeypatch):
    import sqlite3
    from tests.test_device_health_service import connect
    phone, ctx, _, source = channel_owner()
    grant = connect(phone, ctx, ['steps'])
    upload_days(phone, ctx, grant)
    opened = []
    connect_sqlite = sqlite3.connect
    def trace(filename, *args, **kw):
        db = connect_sqlite(filename, *args, **kw)
        if str(filename).startswith(source.private.as_uri() + '?'):
            statements = []
            db.set_trace_callback(statements.append)
            opened.append(statements)
        return db
    with monkeypatch.context() as probe:
        probe.setattr(sqlite3, 'connect', trace)
        result = devices.health_status(ctx)
    sql = [s.lower() for statements in opened for s in statements]
    assert any('from device_private_metric_sync' in s for s in sql)
    assert not any('from device_private_health_days' in s for s in sql)
    assert result['read_allowed'] and result['metrics']['steps']['synced_at']


@pytest.mark.parametrize('live_email', [None, 'changed@example.test'])
def test_local_host_health_attribution_and_revoke_use_subject(prepare_moved_device, monkeypatch, live_email):
    import time
    from storage import device_catalog
    from tests.test_device_health_service import connect, values

    config, source, ctx, phone, _ = _signed_owner_on_moved_store(prepare_moved_device, monkeypatch, email='old@example.test')
    grant = connect(phone, ctx, ['steps'])
    _live_owner(monkeypatch, config, 'owner', live_email)
    store = source.mobile_store()
    mid = store.active_device()['id']
    before = values(store)
    assert before
    target = phone.device
    identity = subject_identity(live_email or '', 'owner')
    local = (device_binding(config), None, True, None)
    with get_cached_sqlite_engine().begin() as conn:
        rows, active, unlinked = device_catalog.snapshot(conn, local, identity['id'], live_email,
            int(time.time()), health_identity=identity, paired_store=source.existing_store())
        assert active[target] == [mid] and unlinked == []
        funcs = {f['kind']: f for f in rows[target]['functions']}
        assert funcs['health']['can_change']
        assert not funcs['schedule']['can_change']
        result = device_catalog.change(conn, local, identity['id'], live_email, target, 'health', False,
                                       int(time.time()), health_identity=identity, source=source)
        assert result['function']['on'] is False
        from storage import device_health_retirement as retire
        obligation = retire.pending_withdrawal(conn)
        assert obligation
    retire.finish_withdrawal(obligation, open_source=ctx.open_source)
    assert store.active_device() is None
    with pytest.raises(MobileError) as denied:
        upload_days(phone, ctx, grant, upload_payload(seq=2, names=['steps']))
    assert (denied.value.status, denied.value.code) == (409, 'grant_retired')
    assert values(store) == before


def test_deferred_signout_retries_subject_absence_until_live_proof_returns(prepare_moved_device, monkeypatch):
    from storage import device_health_owner_checks as worker
    from tests.test_device_health_service import values
    config, store, prior, before, pending = _pending_released_signout(prepare_moved_device, legacy=False)
    now = int(worker.time.time())
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
        'instance': {'id': cfg.remote_access.vibe_cloud.instance_id}, 'access': {'owner': {'email': 'owner@test.invalid'}}}))
    assert not worker.run_once(lambda: config, open_source=devices.invocation().open_source)
    assert pending() == prior['id'] and store.active_device()['id'] == prior['id']
    _live_owner(monkeypatch, config, 'owner', None)
    monkeypatch.setattr(worker, 'time', SimpleNamespace(time=lambda: now + 31))
    assert worker.run_once(lambda: config, open_source=devices.invocation().open_source)
    assert pending() is None and store.active_device() is None
    assert values(store) == before


def test_unswept_expired_legacy_request_does_not_block_subject_status(prepare_moved_device, monkeypatch):
    import sqlite3
    from contextlib import closing
    from config import paths
    from tests.test_device_health_cleanup import pair_health_install
    from tests.test_remote_access_vibe_cloud import _config

    config = _config()
    def configure():
        # Age the real tagged request on this test's independent pre-cut copy.
        path = paths.get_sqlite_state_path().parent / 'mobile/mobile.sqlite3'
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
            assert db.execute("UPDATE requests SET created_at='2000-01-01T00:00:00+00:00', "
                              "expires_at='2000-01-02T00:00:00+00:00' WHERE state='queued'").rowcount == 1
        return config
    source = prepare_moved_device('callback-request', configure=configure)
    pair_health_install(config, monkeypatch)
    _live_owner(monkeypatch, config, 'owner', None)
    with devices._live_transaction() as (_, owner, _, _):
        assert owner.subject == 'owner'
    store = source.mobile_store()
    def pending():
        with store.transaction(read_only=True) as db:
            return db.execute('SELECT id,state,expires_at FROM requests').fetchall()
    before = [tuple(r) for r in pending()]
    # Shipping startup ends legacy work at the cut, before status can be served.
    # The expired but unswept pre-cut request above must not deny the owner's status.
    assert len(before) == 1 and before[0][1:] == ('expired', '2000-01-02T00:00:00+00:00')
    assert devices.health_status(devices.invocation()) == {'read_allowed': True, 'connected': False, 'metrics': {}}
    assert [tuple(r) for r in pending()] == before  # Status does not run expiry maintenance.


def test_unproven_legacy_phone_disconnect_is_blocked_but_cli_revoke_recovers(prepare_moved_device, tagged_device_seed, monkeypatch):
    import json
    from tests.fixtures.device_serving_origin import paired_http_client
    from tests.test_device_health_service import signed_phones, values
    from tests.test_instance_device_registry import mock_device_access

    phase = 'pair-signed-null'
    old = json.loads((tagged_device_seed(phase).parent / 'phone.json').read_text())
    moved = prepare_moved_device(phase)
    store, cfg = moved.mobile_store(), V2Config.load()
    _live_owner(monkeypatch, cfg, 'owner', None)
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
    ctx = devices.invocation()
    before = values(store)
    assert before and store.active_device()['id'] == old['device_id']
    with paired_http_client(monkeypatch, cfg) as client:
        response = client.delete('/api/mobile/device/v1/', headers={'Authorization': 'Bearer ' + old['credential']})
        assert (response.status_code, response.json()) == (426, {'ok': False, 'code': 'contract_unsupported'})
    with pytest.raises(MobileError) as error:
        devices.create_request(ctx, 'health.connect', {})
    assert (error.value.status, error.value.code) == (409, 'device_unavailable')
    assert values(store) == before and store.active_device()['id'] == old['device_id']
    assert devices.erase_health(ctx)['purged']
    assert not values(store) and store.active_device() is None
    phone, _ = signed_phones(cfg).add('recovered-phone')
    rid = devices.create_request(ctx, 'health.connect', {}, device=phone.device)['request']['id']
    claim = phone.claim(rid)
    grant = phone.consume(claim, ['steps'], phone.approve(claim, ['steps']))
    from tests.test_mobile_health_history import window
    start, end = '2026-10-20', '2026-11-18'
    recent = window('2026-11-11', 8, seq=2, names=['steps'], stream='recent')
    upload_days(phone, ctx, grant, recent)
    backfill = window(start, 22, seq=3, names=['steps'], stream='history', complete=True)
    ack = devices.upload_health_days(phone.token, dict(backfill, grant_id=grant), open_source=ctx.open_source)
    assert ack['accepted_seq'] == 3
    status = devices.health_status(ctx)
    assert status['read_allowed'] and status['connected']
    items = devices.health_read(ctx, ['steps'], start=start, end=end)['metrics']['steps']['items']
    assert len(items) == 30 and all(item['availability'] == 'ok' for item in items)


@pytest.mark.parametrize('history', [0, 3000])
def test_owner_migration_work_is_bounded_by_live_records(prepare_moved_device, monkeypatch, history, record_property):
    """Measure indexing and repeat lookup under the live registry writer, not startup time."""
    from contextlib import closing, contextmanager
    import sqlite3
    from config import paths
    from storage import device_cutover as cut, device_legacy_health as legacy
    from sqlalchemy import event

    def configure():
        cfg = V2Config.load()
        main = paths.get_sqlite_state_path()
        with closing(sqlite3.connect((main.parent / 'mobile/mobile.sqlite3').as_uri() + '?mode=rw', uri=True)) as db, db:
            db.executemany("INSERT INTO requests(id,operation,instance_id,owner,owner_subject,metrics,state,created_at,"
                           "expires_at,ended_at,caller) VALUES(?,'health.connect',?,?,?,?, 'canceled',?,?,?,'fixture')",
                           [(f'mreq_{i:032x}', cfg.remote_access.vibe_cloud.instance_id, IDENTITY['owner'],
                             'owner' if i % 2 else None, '[]', '2026-11-01', '2026-11-02', '2026-11-02')
                            for i in range(history)])
            db.executemany('INSERT INTO pairings(code_hash,request_id,instance_id,owner,expires_at) VALUES(?,?,?,?,?)',
                           [(f'{i:064x}', f'mreq_{i:032x}', cfg.remote_access.vibe_cloud.instance_id,
                             IDENTITY['owner'], '2026-11-02') for i in range(history)])
        with closing(sqlite3.connect(main.as_uri() + '?mode=rw', uri=True)) as db, db:
            db.executemany('INSERT INTO device_health_links(mobile_id,binding,subject,device_id,linked_at) VALUES(?,?,?,?,?)',
                           [(f'old-registry-{i}', device_binding(cfg), 'owner', 'retired-phone', '2026-11-01')
                            for i in range(history)])
        return cfg

    moved = prepare_moved_device('pair-signed-null', configure=configure)
    _live_owner(monkeypatch, V2Config.load(), 'owner', None)
    original_transaction = cut.SealedMobileStore.transaction
    vm_steps = [0]
    statements = []
    registry_statements = []

    def progress():
        vm_steps[0] += 100
        # Stop pathological old code promptly; a per-call budget does not grow with history.
        return int(vm_steps[0] > 12000)

    @contextmanager
    def measured(store, **kwargs):
        with original_transaction(store, **kwargs) as conn:
            conn.set_progress_handler(progress, 100)
            conn.set_trace_callback(statements.append)
            try:
                yield conn
            finally:
                conn.set_progress_handler(None, 0)
                conn.set_trace_callback(None)

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if 'device_health_links' in statement and statement.lstrip().upper().startswith('SELECT'):
            registry_statements.append((statement, parameters))

    monkeypatch.setattr(cut.SealedMobileStore, 'transaction', measured)
    engine = get_cached_sqlite_engine()
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        with legacy.prepared_health_index(moved) as index, devices._live_transaction() as (reg, owner, _, _):
            assert index(reg, owner)
        first_steps = vm_steps[0]
        assert statements and registry_statements
        with engine.connect() as conn:
            for sql, parameters in registry_statements:
                plan = [r[3] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, parameters)]
                assert any('SEARCH device_health_links' in detail and 'mobile_id=?' in detail
                           for detail in plan), plan
        vm_steps[0] = 0
        statements.clear()
        registry_statements.clear()
        with legacy.prepared_health_index(moved) as index, devices._live_transaction() as (reg, owner, _, _):
            assert not index(reg, owner)
        assert statements == []  # The indexed owner no longer opens the live private store.
        assert first_steps < 12000 and vm_steps[0] < 2500
        assert registry_statements == []
        record_property('migration_vm_steps', first_steps)
        record_property('steady_vm_steps', vm_steps[0])
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
